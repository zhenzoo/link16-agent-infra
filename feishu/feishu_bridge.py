#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""feishu_bridge.py — 飞书智能体桥（owned-session 多 bot · 每 bot 一进程 · RESEARCH-004 / ARCH-101）。

每个 bot **自己托管一个 wmux 会话**：
  手机飞书 @bot → 飞书云 →(WebSocket)→ 该 bot 的进程
    · 没会话 → 解析 bot profile → wmux_session.spawn 新建专属 workspace + 起对应 agent + 等就绪
      → 把 workspace/pty/profile 记进 per-bot 注册表
    · 有会话 → 注入那个 pty（普通消息末尾缀 [飞书-<bot>] 标记 · slash command 原样透传不缀）→ worker 会话 hook(Stop/PostToolUse) 写 outbox → drainer 读 outbox 发回飞书（v8）
    · slash command：bridge 自己认 /clear /cd /account /screen /stop /close /handoff /new /help；其余（/resume /rename /model …）verbatim 转发进当前 agent
      （/new = 起个全新【空】会话不注入任何文本·把「起会话」和「注入内容」拆开：先 /new 起空的 → 再自己发消息喂它）
    · 会话死了（你手关 workspace）→ 下次消息自动重生

🔴 进程模型：lark_channel 一个进程只能跑【一个】WS 连接（模块级全局 ws loop · 2026-06-15 实证：
  单进程多 channel 会撞 "This event loop is already running"）。所以 **run 只跑一个 bot**；
  **start 为 bridge-bots.json 里每个 bot 各起一个 `run --bot <name>` 隐藏进程**（管理仍是一套命令）。

斜杠命令：/handoff [profile](=/交接) 换全新 context、可指定接手账号，并让它先读懂历史再跟你对齐 · /clear 清空上下文 · /cd（无参=列当前目录子目录回数字钻进 · `..` 上一级 · `<名字/路径>` 跳别处）· /account（从 agent-profiles.json 动态列出/切换 profile，原子更新该 bot 名册项并关旧会话重起）· /screen 看现场 · /stop 打断 · /close 关会话
per-bot 会话注册表：feishu/_state/bridge-session-<bot>.json（各进程自写自读 · 无多进程 race）
配置：feishu/bridge-bots.local.json（本机覆盖）或 feishu/bridge-bots.json（每 bot 只持久 profile + 传输/业务字段）
子命令：start（默认，由 Windows 后台启动所有 bot） / run [--bot X]（Windows 后台专用） / stop（停全部） / status / workspaces
安全：ALLOWED_OPEN_IDS 白名单（全 bot 共享）。
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from functools import lru_cache
from pathlib import Path
import shlex

# 让本目录可 import 兄弟模块（bridge_env 等）· 直跑脚本时 sys.path[0] 已是本目录·此行兜底子进程/再入场景
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bridge_env import (  # noqa: E402
    assert_sender_identity,
    bots_config_path,
    expand_project_path,
    resolve_env_path,
    resolve_wmux_rpc,
)
import codex_startup
import composer_draft_guard
import turn_delivery_guard

# ---------- 路径 / 常量 ----------
ENV_PATH = resolve_env_path()                             # 跨机解析(VIBECODING_ROOT / 上溯找 .env / legacy 兜底)·不写死盘符
PROJECT = Path(__file__).resolve().parent.parent          # 仓库根
WMUX_RPC = resolve_wmux_rpc(PROJECT)
BOTS_CONFIG = PROJECT / "feishu" / "bridge-bots.json"  # committed 共享名册(default)·实际用 bots_config_path() 选本地 overlay · link16: orchestrator→feishu
CD_BOOKMARKS = PROJECT / "feishu" / "bridge-cd-bookmarks.json"
STATE_DIR = PROJECT / "feishu" / "_state"   # 桥运行态(hooks/会话/outbox/收据/inbox)·link16 通用名(xhs 里曾借住 _autopilot=巡航目录·搬出后正名)
LOG_DIR = PROJECT / "feishu" / "_logs"
INBOX_ROOT = STATE_DIR / "inbox"   # 入站附件落地（你发飞书的图/文件）· 按 bot/日期分目录 · scratch（agent 收下后移到目标资产目录）

REPLY_POLL_SEC = 2
READY_TIMEOUT_SEC = 30            # legacy Codex/custom 的默认启动窗口
CLAUDE_READY_TIMEOUT_SEC = 90     # Claude Code 2.1.240 新机冷启实测约 42s；30s 会误判并把启动命令重复塞进 TUI
CODEX_APP_SERVER_READY_TIMEOUT_SEC = codex_startup.STARTUP_TIMEOUT_SEC
CODEX_ROUTE_WAIT_SEC = 360
READY_POLL_SEC = 1.5             # 轮询间隔（先读后睡·首轮不空等）
STARTUP_FAILURE_MAX_AGE_SEC = 24 * 60 * 60  # /screen 可回看最近一次已关闭失败 pane 的现场
HANDOFF_RETRY_MAX_AGE_SEC = 6 * 60 * 60     # 已快照但未完成的手动 handoff 可在无活会话时重试
CARD_SAFE_CHARS = 3000            # 答案单卡安全容量：≤ 此值 card_send 单卡 / 超了 SDK 自动分条
# 注入策略（2026-06-28 修正）：
#   入站消息一律走 paste（限速分块·bracketed-paste）注入，不再用裸 send。原因：CC 输入框是 TUI·有吞吐上限，
#   裸 send 把多千字一次性灌进去会丢字 → 截断（2026-06-28 实证：几千字真实消息走 send 被截。早前"send 4199字
#   OK / 吞吐截断是 warmup 假象"的结论是错的·已被真实截断推翻——别再据此放行裸 send）。
#   普通换行原文直发；含 TAB 或超长文本才在 on_message 上游落盘转 Read，TUI 只接收单行短指令。
INLINE_HARD_LIMIT_CHARS = 35000
INLINE_OVERFLOW_PREVIEW_CHARS = 1200
SEND_MAX_CHARS = INLINE_HARD_LIMIT_CHARS
# 注入投递保证（§2.12b · 2026-07-16）：paste 后别盲等 0.3s 就 enter——settle 按字数线性伸缩 + 回车后读屏闭环校验重按。
INJECT_SETTLE_BASE = 0.2         # settle 基线秒（短消息 1 块 ≈ 这个值·闭环兜底→可略激进）
INJECT_SETTLE_PER_CHUNK = 0.03   # 每 100 字块 + 这么多秒（长文本 TUI 消化更久·线性给）
INJECT_SETTLE_CAP = 3.0          # settle 封顶秒（再长也不无限等·剩下交闭环校验兜）
INJECT_VERIFY_TRIES = 6          # 回车后闭环校验重按上限（还卡就再按·超过=真卡→喊人）
INJECT_VERIFY_FIRST = 0.35       # 第一次校验读屏前的间隔（给提交时间清 composer·避免清框慢时白重按拖时间）
INJECT_VERIFY_POLL = 0.35        # 重按后每次校验读屏前的间隔秒（双提交无风险·enter 顺序处理·空框重按=无害）
# /stop 清输入框（§2.12c · 2026-07-18 根治「慢会话漏清」）：打断后【有界轮询】把退回 composer 的消息清掉，
# 取代旧【固定 0.8s 单次读】（慢会话里消息晚退回→那一次读到空→漏清）。单 ctrl+c 清非空框·实测安全（退出需快速连按）。
STOP_CLEAR_TRIES = 10            # 轮询次数上限（×POLL ≈ 4s 窗口·覆盖慢会话延迟退回草稿）
STOP_CLEAR_POLL = 0.4            # 每次轮询间隔秒（也天然给 ctrl+c 间距·防「快速连按 = 退会话」）
SEND_RETRY_BACKOFF = (0, 2, 5)    # channel.send 失败重试等待秒（retryable 错误码才重试）
# 单次发卡硬超时（2026-06-18 实证根因）：SDK 默认 max_attempts=5 × httpx 每阶段 30s → 单次卡死最坏 ~150s，
# 而 drainer 是【单协程顺序 await】→ 一次卡死冻结整条回传、后续 answer/progress 全队头阻塞，靠 doctor
# ~150s 检出重启才解冻（=「这一轮没回·下一轮才补」）。给发卡 await 包 asyncio.wait_for 把冻结上限钉到此值
# → drainer 自己 15s 内解冻、走既有 fallback、根本用不到 doctor 出手。取 15s：覆盖正常+偶发慢发，远早于自愈介入。
CARD_SEND_TIMEOUT = 15
# 建卡抛异常（超时/网络）时的重试次数与间隔（2026-09-20 主人定：试满 3 次才降纯文本，别一次超时就发 Markdown 源码）。
# 只对答案/追问生效、进度卡仍单发；最坏 3×15s+2×2s≈49s 才降级，仍远早于 doctor ~150s 的自愈介入。
CARD_SEND_ATTEMPTS = 3
CARD_SEND_RETRY_WAIT = 2
# 投递保证（§2.13）：注入一条消息后，该 bot outbox 这么久仍零活动(无 progress/无 answer) → 判那一轮被吃/卡
# (典型撞 auto-compact·上下文满时提交被压缩吃掉) → doctor 必达重投+通知。取 120s：远超正常轮（含纯思考），
# 又远早于"用户干等到放弃"。doctor 每 30s 巡一次 → 实际恢复在 ~timeout+30s 内。
PENDING_TIMEOUT_SEC = 120
# ⚠️ 这里**故意没有**「单 bot 回退默认」。曾经有过一个 DEFAULT_BOT，写死
# FEISHU_BRIDGE_APP_ID + @tb24-xhs-autopilot —— 而 .env 是跨机同步的，于是任何一台
# 没配名册的机器一起桥就去连【别人机器的】飞书应用。2026-08-17 实证：tuf19 首次起桥
# 劫持 tb24 七只 bot 6.5 小时（一个飞书应用只允许一条长连接，谁先连谁得）。
# 现在没名册 = `load_bots()` 直接报错停住，见那里的说明。

for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)


def _ensure_no_proxy(*domains):
    keys = ("NO_PROXY",) if os.name == "nt" else ("NO_PROXY", "no_proxy")
    for key in keys:
        if key != "NO_PROXY" and key not in os.environ:
            continue
        existing = [part.strip() for part in os.environ.get(key, "").split(",") if part.strip()]
        lowered = {part.lower() for part in existing}
        for domain in domains:
            if domain.lower() not in lowered:
                existing.append(domain)
                lowered.add(domain.lower())
        os.environ[key] = ",".join(existing)


_ensure_no_proxy("feishu.cn", "larkoffice.com")

sys.path.insert(0, str(Path(__file__).parent))
from jsonl_reply_extract import extract  # noqa: E402  (find_ask_picker 退役·答题侧改结构化 bridge-picker 状态·ARCH-101 §2.10)
import wmux_session  # noqa: E402  (spawn/close/pty_alive/workspaces)
import network_route
import bridge_outbox  # noqa: E402  (v8 回传：hook→outbox→drainer·唯一发送引擎)
import bridge_activity
import bridge_outbound  # noqa: E402 (统一自动/主动出站历史)
import bridge_doctor  # noqa: E402  (v8 机械自愈：outbox 卡→自动修·连续卡才喊人)
import bridge_process
import kimi_process
import bridge_injection  # noqa: E402  (桥/cron/watchdog/注册监督器跨进程共享注入锁)
import a2a_anti_loop  # noqa: E402
import owner_card_guard  # noqa: E402
import a2a_delivery_guard  # noqa: E402  (四平台 A2A 防漏收：注入失败/退回空框自动回源告警与回址保底)
import agy_auto_continue  # noqa: E402  (Antigravity 瞬时网络抖动有界自动原位续跑)
import bridge_inbound  # noqa: E402  (accepted inbound 先于 slash/session 持久化)
import bridge_inbox  # noqa: E402
import bridge_control  # noqa: E402
import agent_runtime  # noqa: E402  (Claude/Codex/future agent CLI 的 SSOT)
import profile_bootstrap  # noqa: E402  (按主人显式 /account 自动纳管本机已装新平台)
import agent_quota  # noqa: E402  (本机 profile 实时额度唯一真源)
import artifact_delivery  # noqa: E402  (本机全局在线产物交付策略)
import session_work  # noqa: E402  (每 bot「📌 项目 · 任务」工作行·钉在每张卡片顶部+摘要)
from outbound_links import linkify_card_markdown, sanitize_outbound_links, split_code_regions, unwrap_url_code  # noqa: E402  (飞书出站链接安全·卡片/回退/群共用)



def _ts():
    return time.strftime("%H:%M:%S")


def _force_utf8_std():
    """把 stdout/stderr 顶成 UTF-8 —— 桥的日志里全是 ✅❌⏳📌，中文 Windows 打不出来会【崩掉整条消息链】。

    根因：`cmd_start` 把日志文件句柄交给子进程当 stdout，子进程（非 tty）按 locale 编码写 = cp936(GBK)，
    于是 `blog()` 里一个 ❌ 就抛 UnicodeEncodeError。**实证不是理论风险**：tb24 的
    `_logs/bridge-tb24-xhs-autopilot.log` 里，`blog()` 第 115 行抛 gbk 编码错 → 冒泡到
    lark_channel 的 handler → 「FeishuChannel: handler for %r raised」= 那条飞书消息整个没处理。
    连带兜底记账也中招：日志抛错被外层 except 吞掉，
    **消息其实已经发出去了，却记成 delivered=False**。

    改 stdout 而不是改每一处 print：`blog()` 只是众多出口之一，飞书 SDK 自己的 logger 也写 stderr，
    逐个 print 打补丁堵不完。`reconfigure` 是**原地改**这两个流对象，所以早已持有引用的
    logging handler 也一起生效。errors="replace" 兜底：真遇到编码不了的字符就打问号，绝不再崩。
    与 `registry.py._force_utf8_stdout()` 同一套路（2026-08-17 PLAN-926 先在那边验过）。
    """
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if enc == "utf8":
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):   # 重配失败不该挡住桥启动
            pass


def blog(name, msg):
    """带时间戳的桥日志（flush · 给 bridge-<bot>.log）。**绝不因编码抛错**。

    第二层保险：`main()` 已经把 stdout 顶成 UTF-8，但本模块也会被别的工具 import（那条路不过 main），
    此时 stdout 可能仍是 GBK。日志抛错的代价太大——会被外层 except 吞掉，
    于是消息明明发出去了却记成没送达。所以这里降级成打问号，也绝不让一行日志掀翻调用方。
    """
    line = f"[{_ts()}][{name}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        enc = (getattr(sys.stdout, "encoding", "") or "utf-8")
        print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)


# a2a 消息里发信方自盖的戳 [飞书_from_<发>_to_<收>]（send_feishu_msg 盖·用【名字】非 open_id）。
# 桥事件侧 msg.sender.open_id 按 app 隔离、跨 app 认不出名字 → 这个戳才是「谁发的」的 SSOT。
_A2A_FROM_RE = turn_delivery_guard.PEER_STAMP_RE


def a2a_from_name(text, fallback):
    """从 [飞书_from_<X>_to_<Y>] 戳解出友好发信名 X；无戳（如真人在群里 @）退 fallback。
    fallback 多半是 open_id（SDK 事件 sender·跨 app 认不出名）→ 查名册换回友好名，
    根治信封『from=ou_...』（2026-07-04·registry.name_for_open_id）。查不到才退原样 fallback。"""
    matches = list(_A2A_FROM_RE.finditer(text or ""))
    if matches:
        return matches[-1].group(1)
    if fallback and str(fallback).startswith("ou_"):
        try:                                   # 守卫：名册不可用则退回原 fallback（绝不比以前更糟）
            try:
                from registry import name_for_open_id
            except ImportError:
                from feishu.registry import name_for_open_id
            return name_for_open_id(fallback, default=fallback)
        except Exception:  # noqa: BLE001
            pass
    return fallback


# ---------- .env / 配置 ----------
def load_env(*keys):
    vals = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(r"^([A-Z_][A-Z0-9_]*)=(.*)$", line.strip())
            if m and m.group(1) in keys:
                vals[m.group(1)] = m.group(2).strip()
    return vals


def _load_allowed():
    raw = os.environ.get("FEISHU_BRIDGE_ALLOWED_OPEN_IDS", "")
    if not raw:
        raw = load_env("FEISHU_BRIDGE_ALLOWED_OPEN_IDS").get("FEISHU_BRIDGE_ALLOWED_OPEN_IDS", "")
    return set(filter(None, raw.split(",")))


ALLOWED_OPEN_IDS = _load_allowed()


def _apply_roster_defaults(spec, defaults):
    """Apply per-runtime machine profile defaults without overriding bot identity.

    New shape: defaults.profiles.{claude,codex}.  Legacy defaults are accepted
    only when the bot itself has no profile/account/provider-home identity.
    """
    if not defaults:
        return spec
    identity_keys = {"profile", "account", "claude_config_dir", "codex_home"}
    runtime = str(spec.get("agent") or spec.get("runtime") or "claude").lower()
    merged = {
        k: v for k, v in defaults.items()
        if k not in identity_keys and k not in {"profiles", "project_controls"} and not k.startswith("_")
    }
    merged.update(spec)
    if any(spec.get(k) for k in identity_keys):
        return merged
    profiles = defaults.get("profiles")
    if isinstance(profiles, dict) and profiles.get(runtime):
        merged["profile"] = profiles[runtime]
        return merged
    # Compatibility with pre-ARCH-120 machine rosters.
    if runtime == "codex":
        if defaults.get("codex_home"):
            merged["codex_home"] = defaults["codex_home"]
    else:
        if defaults.get("account"):
            merged["account"] = defaults["account"]
        if defaults.get("claude_config_dir"):
            merged["claude_config_dir"] = defaults["claude_config_dir"]
    return merged


def _no_roster_error(cfg):
    """没有可运行名册时的报错文案 —— 拒绝启动是**保护**，不是故障，所以要把话说清并给出下一步。"""
    local = PROJECT / "feishu" / "bridge-bots.local.json"
    why = ("本机名册在，但里面一个 bot 都没列" if cfg == local
           else f"本机没有 {local.name}（读到的是 committed 模板，那里面永远是空的）")
    return (
        f"\n❌ 本机没有可运行的 bot 名册 —— 桥拒绝启动。\n"
        f"   读到：{cfg}\n"
        f"   原因：{why}\n\n"
        f"   为什么不兜底跑起来：每 bot = 一个飞书应用，一个应用**只允许一条长连接**，谁先连谁得。\n"
        f"   而 .env 是跨机同步的（每台机都握有全舰队的钥匙）→ 一旦让没配名册的机器\n"
        f"   「兜底也能跑」，它就会连上【别人机器的】应用、把对方的消息抢走。\n"
        f"   2026-08-17 实证：tuf19 首次起桥连上了 tb24 七只 bot 的应用，两台机各连一条 →\n"
        f"   消息被分流抢走 6.5 小时（tb24 那边并没断线，所以更难发现：只是有些消息\n"
        f"   莫名其妙没到，投到 tuf19 的那些在那边被静默拒绝了）。\n"
        f"   所以本机跑哪些 bot **只认 bridge-bots.local.json**，没有就停住。\n\n"
        f"   怎么办（两步）：\n"
        f"     1) cp feishu/bridge-bots.local.example.json feishu/bridge-bots.local.json\n"
        f"     2) 编辑它，只列【本机】要跑的 bot；本机还没有 bot 就先留 \"bots\": []，\n"
        f"        用 feishu/register_feishu_app.py 注册时会自动往里加。\n"
        f"   装前体检：python feishu/preflight.py    完整步骤：docs/SOP-100-new-machine-setup.md\n"
    )


@lru_cache(maxsize=128)
def _report_unsupported_bot(name, reason):
    # The watchdog rereads this roster every scan. Report once per bot/reason.
    print(f"跳过 {name}：{reason}", file=sys.stderr, flush=True)


def load_bots():
    """返回 bot 列表。**只认机器本地 bridge-bots.local.json**（每台机各管各名册+cwd·跨机零冲突）。

    没有它 / 里面没 bot → `_no_roster_error` 报错停住，**绝不兜底**。committed 的
    bridge-bots.json 只是模板（bots 恒为空），留着是给人看 schema 的，不是可运行名册。
    密钥按 *_env 从 .env 解析；名册顶层 `defaults`（本机统一默认·如账号）先兜底进每个 spec，
    bot 自己写的键优先。
    """
    cfg = bots_config_path(PROJECT)
    defaults = {}
    specs = []
    if cfg.exists():
        raw = json.loads(cfg.read_text(encoding="utf-8"))
        specs = raw.get("bots") or []
        defaults = raw.get("defaults") or {}
    if not specs:
        raise SystemExit(_no_roster_error(cfg))
    bots = []
    for s in specs:
        s = _apply_roster_defaults(s, defaults)
        name = s.get("name", "default")
        try:
            profile = agent_runtime.profile_name(s, required=False)
            runtime = agent_runtime.runtime_name(s)
        except agent_runtime.UnsupportedProfileRuntime as exc:
            _report_unsupported_bot(name, str(exc))
            continue
        id_env = s.get("app_id_env", "FEISHU_BRIDGE_APP_ID")
        sec_env = s.get("app_secret_env", "FEISHU_BRIDGE_APP_SECRET")
        creds = load_env(id_env, sec_env)
        # cwd 机器无关：留空 → str(PROJECT)（本仓库根·任何机/盘/有无 tools 层都自适应）；
        # 非空走 _expand_cd_path（同 /cd 跨机 token：`$PROJECT` / `$VIBECODING_ROOT` 等环境变量 / `~`）——
        # 这样别仓 bot（如 ../notes）可用 `$PROJECT/../notes`（无需 env·从仓库根算）或 `$VIBECODING_ROOT/Post/notes`（需设 env）portable 表达，不写死盘符（2026-06-20）。
        # `~/...` 与留空两种旧用法行为不变（expandvars 是 expanduser 的超集）。统一转正斜杠——git-bash 不吃反斜杠。
        raw_cwd = s.get("cwd")
        cwd = (_expand_cd_path(raw_cwd) if raw_cwd else str(PROJECT)).replace("\\", "/")
        bots.append({
            "name": name,
            "app_id": creds.get(id_env),
            "app_secret": creds.get(sec_env),
            "app_id_env": id_env,
            "app_secret_env": sec_env,
            "at_name": s.get("at_name", f"@{name}"),
            "marker": f"[飞书-{name}]",
            "cwd": cwd,
            "profile": profile,
            "agent": runtime,
            "display_name": s.get("display_name"),
            "project_controls": s.get("project_controls", {}),
            "codex_transport": s.get("codex_transport"),
            "delivery_contract": s.get("delivery_contract"),
            "agent_cmd": s.get("agent_cmd"),
            "ready_markers": s.get("ready_markers"),
            "ready_timeout_sec": s.get("ready_timeout_sec"),
            "resume_interrupted": s.get("resume_interrupted") is True,
        })
    if not bots:
        raise ValueError("本机名册中的 bot 均使用当前桥不支持的平台，请更新并重载飞书桥")
    return bots


# ---------- /cd 书签 + 模糊搜盘（手机上只记仓库名不记绝对路径）----------
def _expand_cd_path(s):
    """展开 /cd 配置里的跨机 token（绝不写死盘符/用户名·用户 CLAUDE.md 跨机铁律）：
      `$PROJECT`→本仓库根(自适应有无 tools 层) · `$VIBECODING_ROOT` 等环境变量 · `~`→各机 home。返回正斜杠路径。"""
    return expand_project_path(s, PROJECT)


def load_cd_config():
    """读 bridge-cd-bookmarks.json 并把所有路径 token 展开（bookmarks 值 + search_roots·去重）。"""
    raw = {"bookmarks": {}, "search_roots": []}
    if CD_BOOKMARKS.exists():
        try:
            raw = json.loads(CD_BOOKMARKS.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    bm = {k: _expand_cd_path(v) for k, v in (raw.get("bookmarks") or {}).items()}
    roots, seen = [], set()
    for r in (raw.get("search_roots") or []):
        e = _expand_cd_path(r)
        if e and e not in seen:
            seen.add(e)
            roots.append(e)
    return {"bookmarks": bm, "search_roots": roots}


def resolve_cd_target(arg):
    """/cd 参数 → 绝对路径。返回 (status, payload)：
      ('ok', path)=唯一确定 | ('many', [paths])=多候选 | ('none', None)=找不到。
      优先级：已存在的绝对路径 > 书签名(大小写不敏感) > 搜根下「直接子目录」名字含 arg 的模糊匹配。"""
    arg = (arg or "").strip().strip('"').strip("'")
    if not arg:
        return ("none", None)
    p = Path(arg)
    if p.is_absolute() and p.is_dir():
        return ("ok", str(p).replace("\\", "/"))
    cfg = load_cd_config()
    for k, v in (cfg.get("bookmarks") or {}).items():
        if k.lower() == arg.lower():
            return ("ok", v)
    hits = []
    for root in cfg.get("search_roots") or []:
        rp = Path(root)
        if not rp.is_dir():
            continue
        try:
            for child in rp.iterdir():
                if child.is_dir() and arg.lower() in child.name.lower():
                    hits.append(str(child).replace("\\", "/"))
        except OSError:
            continue
    hits = sorted(set(hits))
    if len(hits) == 1:
        return ("ok", hits[0])
    if len(hits) > 1:
        return ("many", hits)
    return ("none", None)


def _dir_recency(p):
    """目录的「最近活动」时间戳：目录自身 + 其【直接子项】mtime 的最大值（只浅扫一层·不递归·快）。
    比只看目录自身 mtime 更能反映「最近在改」——捕捉顶层新增文件 / 子目录直接增删 / .git 顶层变动。"""
    try:
        best = p.stat().st_mtime
    except OSError:
        return 0.0
    try:
        with os.scandir(p) as it:
            for e in it:
                try:
                    m = e.stat(follow_symlinks=False).st_mtime
                    if m > best:
                        best = m
                except OSError:
                    pass
    except OSError:
        pass
    return best


def _fmt_ago(ts, now=None):
    """紧凑中文相对时间：刚刚 / N分钟前 / N小时前 / 昨天 / N天前 / N月前 / N年前（手机一行不挤）。"""
    if not ts:
        return "—"
    now = now if now is not None else time.time()
    d = int(now - ts)
    if d < 0:
        d = 0
    if d < 60:
        return "刚刚"
    if d < 3600:
        return f"{d // 60}分钟前"
    if d < 86400:
        return f"{d // 3600}小时前"
    if d < 86400 * 2:
        return "昨天"
    if d < 86400 * 30:
        return f"{d // 86400}天前"
    if d < 86400 * 365:
        return f"{d // (86400 * 30)}月前"
    return f"{d // (86400 * 365)}年前"


def list_subdirs(parent):
    """列出 parent 的【直接子目录】——不做任何过滤（归档/docs/非 git 文件夹全列），
    按【最近活动时间】升序排（最老在上 · 最新在下 · 手机上最新的最贴近输入框·一眼看出谁在改）。
    返回 [(显示名, 绝对路径, 最近活动 ts), ...]。供 `/cd` 无参「列当前目录的子目录·回数字钻进去」用。"""
    out = []
    rp = Path(parent)
    if not rp.is_dir():
        return out
    try:
        children = [c for c in rp.iterdir() if c.is_dir()]
    except OSError:
        return out
    for child in children:
        out.append((child.name, str(child).replace("\\", "/"), _dir_recency(child)))
    out.sort(key=lambda t: t[2])  # 升序：老→新·最新沉底
    return out


def current_cwd(bot):
    """bot【当前所在目录】：会话注册表 cwd（每次 spawn / `/cd` 都写）· 没有则回 bot 默认 cwd（load_bots 必填·默认 = 本仓库根）。"""
    rec = load_session(bot["name"]) or {}
    c = rec.get("cwd")
    if c and Path(c).is_dir():
        return str(Path(c)).replace("\\", "/")
    return (bot.get("cwd") or str(PROJECT)).replace("\\", "/")


def default_cwd(bot):
    """bot【名册默认目录】（/cd 之前的起始目录·/close 后下次重开回到这里·不写死盘符=load_bots 已按机器解析）。"""
    return (bot.get("cwd") or str(PROJECT)).replace("\\", "/")


def _same_dir(a, b):
    """跨机/跨大小写比两个目录是否同一个（Windows 大小写不敏感·归一分隔符与 `..`）。用于「默认 / 已切」标注。"""
    try:
        return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))
    except Exception:  # noqa: BLE001
        return str(a) == str(b)


# ---------- /cd 编号待选态（无参/多命中列编号清单 → 你回数字即切目录起会话·手机零打字）----------
def _cd_pending_file(bot_name):
    return STATE_DIR / f"bridge-cd-pending-{bot_name}.json"


def save_cd_pending(bot_name, paths):
    """记下「编号 → 绝对路径」映射（i 号 = paths[i-1]）+ 时间戳，给下一条纯数字回复消费。"""
    try:
        _cd_pending_file(bot_name).write_text(
            json.dumps({"paths": list(paths), "ts": int(time.time())}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass


def load_cd_pending(bot_name, max_age=900):
    """返回 15min 内有效的待选路径列表；过期/不存在/损坏 → None。"""
    f = _cd_pending_file(bot_name)
    if not f.exists():
        return None
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if int(time.time()) - int(d.get("ts", 0)) > max_age:
        return None
    return d.get("paths") or None


def clear_cd_pending(bot_name):
    try:
        _cd_pending_file(bot_name).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


# ---------- per-bot 会话注册表（每 bot 一个文件 · 多进程无 race）----------
def _session_file(bot_name):
    return STATE_DIR / f"bridge-session-{bot_name}.json"


def load_session(bot_name):
    f = _session_file(bot_name)
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
    return None


def save_session(bot_name, rec):
    STATE_DIR.mkdir(exist_ok=True)
    bridge_injection.atomic_write_json(_session_file(bot_name), rec)


def _merge_session(bot_name, patch):
    """读改写会话注册表：保留已有键（pty/jsonl/chat_id/mirror…），只覆盖 patch 给的键。
    防「ensure_session/pin 自愈写 {workspace_id,pty,jsonl} 时把 chat_id/mirror 冲掉」。"""
    with bridge_injection.injection_lock(STATE_DIR, "session-state", bot_name):
        rec = load_session(bot_name) or {}
        rec.update(patch)
        save_session(bot_name, rec)
        return rec


def receipt(bot_name, rec):
    """送达回执：每发一条往 _autopilot/bridge-receipts-<bot>.jsonl 追加一行
    （机器可读 · 终端会话 Read 尾巴即知「上一条送达没 / 走第几级」）。绝不抛。"""
    try:
        STATE_DIR.mkdir(exist_ok=True)
        rec.setdefault("ts", int(time.time()))
        with open(STATE_DIR / f"bridge-receipts-{bot_name}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — 回执失败绝不影响发送主流程
        pass


def clear_session(bot_name):
    f = _session_file(bot_name)
    if f.exists():
        f.unlink()


def clear_codex_thread(bot_name):
    """删掉 codex app-server 的 thread 指针 → 下次 spawn 走 thread/start（真·全新会话）。

    显式结束/替换会话或已证 Wmux daemon 重启时调用；同 daemon 内进程退出保留恢复指针。
    ⚠️ 只删指针：Codex 本地存档 ~/.codex-personal/sessions/rollout-*.jsonl 一个字节都不动，
    只是下次不再自动接上去（要翻旧账仍可用 codex 自己的 resume）。
    """
    f = STATE_DIR / f"bridge-codex-app-thread-{bot_name}.json"
    if f.exists():
        f.unlink()
    # Tombstone only Kimi's automatic pointer. Provider
    # history and delivery cursors remain available for recovery and auditing.
    kimi = STATE_DIR / f"bridge-kimi-thread-{bot_name}.json"
    if kimi.exists():
        bridge_injection.atomic_write_json(kimi, {"closed": True})
    agy = STATE_DIR / f"bridge-agy-session-{bot_name}.json"
    if agy.exists():
        bridge_injection.atomic_write_json(agy, {"closed": True})
    turn_delivery_guard.clear_route(STATE_DIR, bot_name)


def _startup_failure_file(bot_name):
    return STATE_DIR / f"bridge-startup-failure-{bot_name}.json"


def _record_startup_failure(bot, *, workspace_id, pty, cwd, stage, reason, screen):
    """Save the failed startup screen before its throwaway pane is closed.

    The old error told the user to run ``/screen`` after the workspace had
    already been destroyed, so the evidence was guaranteed to be gone. Keep
    only a bounded screen tail and non-secret metadata; never persist the worker
    command or environment because launchers may source private credentials.
    """
    rec = {
        "ts": int(time.time()),
        "bot": bot["name"],
        "runtime": agent_runtime.runtime_name(bot),
        "profile": agent_runtime.profile_name(bot, required=False),
        "cwd": str(cwd),
        "workspace_id": str(workspace_id or ""),
        "pty": str(pty or ""),
        "stage": str(stage or "unknown"),
        "reason": str(reason or "")[:500],
        "screen_tail": str(screen or "")[-4000:],
    }
    try:
        STATE_DIR.mkdir(exist_ok=True)
        bridge_injection.atomic_write_json(_startup_failure_file(bot["name"]), rec)
        # A later successful /new clears the current warning, not the evidence.
        with (STATE_DIR / f"bridge-startup-failures-{bot['name']}.jsonl").open(
                "a", encoding="utf-8") as history:
            history.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — 诊断留痕失败不得掀翻原启动错误
        pass
    return rec


def _load_startup_failure(bot_name, max_age=STARTUP_FAILURE_MAX_AGE_SEC):
    path = _startup_failure_file(bot_name)
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rec, dict):
            return None
        if int(time.time()) - int(rec.get("ts") or 0) > int(max_age):
            return None
        return rec
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _clear_startup_failure(bot_name):
    try:
        _startup_failure_file(bot_name).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _startup_failure_markdown(bot_name):
    rec = _load_startup_failure(bot_name)
    if not rec:
        return None
    when = time.strftime("%m-%d %H:%M:%S", time.localtime(int(rec.get("ts") or 0)))
    screen = str(rec.get("screen_tail") or "")[-1500:] or "（失败前屏幕为空）"
    return (
        f"⚠️ 最近一次启动失败现场（{when} · {rec.get('runtime') or 'agent'} · "
        f"profile `{rec.get('profile') or 'unknown'}` · 阶段 `{rec.get('stage') or 'unknown'}`）\n"
        f"原因：{rec.get('reason') or '未记录'}\n```\n{screen}\n```"
    )


def _handoff_attempt_file(bot_name):
    return STATE_DIR / f"bridge-handoff-attempt-{bot_name}.json"


def _record_handoff_attempt(bot_name, pack, status, error=""):
    """Track whether a persisted manual handoff pack was actually delivered."""
    session_id = str((pack or {}).get("session_id") or "")
    previous = None
    try:
        previous = json.loads(_handoff_attempt_file(bot_name).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    attempts = 1
    if isinstance(previous, dict) and previous.get("session_id") == session_id:
        attempts = int(previous.get("attempts") or 0) + (1 if status == "pending" else 0)
    rec = {
        "ts": int(time.time()),
        "bot": bot_name,
        "session_id": session_id,
        "status": str(status),
        "attempts": attempts,
        "error": str(error or "")[:500],
    }
    try:
        STATE_DIR.mkdir(exist_ok=True)
        bridge_injection.atomic_write_json(_handoff_attempt_file(bot_name), rec)
    except Exception:  # noqa: BLE001 — 交接主链优先，状态留痕不得反向阻塞
        pass
    return rec


def _load_retryable_handoff(bot_name, max_age=HANDOFF_RETRY_MAX_AGE_SEC):
    """Return a recent manual handoff pack that has not completed delivery.

    Older bridges wrote only ``watchdog-handoff-*.json``. An absent attempt
    sidecar therefore means "unknown, allow one explicit /handoff retry" rather
    than "complete"; this is what recovers the 2026-08-26 production failure.
    """
    path = STATE_DIR / f"watchdog-handoff-{bot_name}.json"
    try:
        if time.time() - path.stat().st_mtime > float(max_age):
            return None
        pack = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    if not isinstance(pack, dict):
        return None
    if pack.get("bot") != bot_name or pack.get("reason") != "主人手动 /handoff":
        return None
    try:
        attempt = json.loads(_handoff_attempt_file(bot_name).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        attempt = None
    if (
        isinstance(attempt, dict)
        and attempt.get("session_id") == str(pack.get("session_id") or "")
        and attempt.get("status") == "complete"
    ):
        return None
    return pack


# ---------- 镜像器高水位（HWM·单独文件·只镜像器一个写者·与会话注册表零争用）----------
def _mirror_file(bot_name):
    return STATE_DIR / f"bridge-mirror-{bot_name}.json"


def load_mirror(bot_name):
    f = _mirror_file(bot_name)
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def save_mirror(bot_name, rec):
    STATE_DIR.mkdir(exist_ok=True)
    f = _mirror_file(bot_name)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)


# ---------- 主人(owner)：自动认 · 免手维护白名单 ----------
def _owner_file(bot_name):
    return STATE_DIR / f"bridge-owner-{bot_name}.json"


def load_owner_record(bot_name):
    """owner 文件全文 → dict（`{open_id, provisional?}`）。读不到/坏 → {}。"""
    f = _owner_file(bot_name)
    if f.exists():
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            return rec if isinstance(rec, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def load_owner(bot_name):
    return load_owner_record(bot_name).get("open_id")


def save_owner(bot_name, open_id, provisional=False):
    """写 owner。`provisional=True` = 【工具补写的·未经真 DM 证实】的临时 owner（2026-08-02）。

    为什么要这个标：批量补 owner 时，open_id 只能靠「群成员 API 按名字查」推出来（open_id 是 per-app 的，
    没法跨 bot 复制）。推对了当然好；**万一推错，`is_allowed` 就会拿它去比对、把真主人的 DM 挡在门外**——
    而在补写之前，第一条 DM 本来是能自动认主的。也就是说「补 owner」这个善意动作会把
    **能自愈的状态变成会锁死的状态**。加上这个标后：临时 owner 只用于【回信路由】，
    一旦主人真发来 DM，无论对不对都以那条 DM 为准（对 → 转正；错 → 当场纠正），**绝不把人锁在门外**。"""
    STATE_DIR.mkdir(exist_ok=True)
    rec = {"open_id": open_id}
    if provisional:
        rec["provisional"] = True
    _owner_file(bot_name).write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")


# ---------- per-turn 路由（回址焊进消息本体的信封·hook 从本条消息取【最末】信封解析·2026-06-30 删旁路便签）----------
#   bridge-turn-route-<bot>.json = {kind, dest?, at?} ← UserPromptSubmit hook 每轮从信封写。
# _reply_dest / bridge_stop 读 turn-route 路由本轮回复。每轮重写 → 长 turn 交错不串台。
# （旧 bridge-next-route 旁路便签已删：群消息那轮没消费就被后来的 DM 误吃·实证 21h 串台 bug → 连根拔。见 ARCH-110 §2.5.1。）
def _turn_route_path(bot_name):
    return STATE_DIR / f"bridge-turn-route-{bot_name}.json"


def _load_turn_route(bot_name):
    """读本轮 turn-route → {kind, dest?, at?} 或 None。"""
    try:
        return json.loads(_turn_route_path(bot_name).read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None


# MSYS2/Git-Bash 会把【整个就是 /xxx 的参数】当 POSIX 路径改写成 Windows 路径：
#   python send.py --text "/close"  →  进程实收 'C:/Program Files/Git/close'
# 于是斜杠命令出门就不再是斜杠命令，对端只当普通文字读 —— **静默失效、无任何报错**
# （2026-08-03 实证：taoci-3 输入框里躺着 `C:/Program Files/Git/close [飞书_from_…]`，
#  tb25-phd-taoci 之前几次 /close 打空全是这个原因）。
# 发信侧的正解是 `MSYS_NO_PATHCONV=1` 或走 PowerShell，但**发信侧有几十个调用点、还包括别的 agent
# 手敲**，靠人人记得不现实 ⇒ 在【收信侧】按已知形状复原：行首是「盘符:/…/<斜杠命令名>」就还原成 /<命令>。
# 只认我们自己认识的命令名，且必须在行首 ⇒ 正常聊天里提到 Windows 路径不会被误伤。
# ⚠️ 路径段【允许含空格】——真实形态就是 `C:/Program Files/Git/close`（Git 默认装在 Program Files）。
# 用 [^/\\]+ 而不是 [^/\\\s]+：后者遇到 "Program Files" 的空格直接不匹配（2026-08-03 被单测抓到）。
_MANGLED_SLASH_RE = re.compile(
    r"^[A-Za-z]:[/\\](?:[^/\\]+[/\\])*(close|clear|cd|account|acc|new|stop|screen|help|effort|model)(?=\s|$)")


def _unmangle_slash(text):
    """把 Git-Bash 改写坏的斜杠命令还原（不匹配则原样返回）。"""
    if not text:
        return text
    m = _MANGLED_SLASH_RE.match(text.strip())
    return ("/" + m.group(1) + text.strip()[m.end():]) if m else text


# ---------- 破坏性斜杠命令的授权闸（PLAN-930 · 2026-08-03 · 详见 feishu/agent_grant.py）----------
# 受闸命令 = 会改变对方【会话/上下文/身份/位置】的那些。/screen /help 不闸（只读·不破坏）。
_GATED_CAPS = {"close", "clear", "cd", "account", "acc", "账号", "new", "stop", "effort",
               "model", "handoff", "接手", "交接"}
_CAP_ALIAS = {"acc": "account", "账号": "account", "接手": "handoff", "交接": "handoff"}


# ---------- 飞书补发的过期控制命令（2026-09-26）----------
# 桥不在线时，飞书按 15 秒、5 分钟、1 小时、6 小时补发没送到的消息（官方最长约 7 小时）。
# 实证：09-25 20:59 重启撞上 DNS 解析失败，桥停到 22:48；主人 22:42 发的 /close 在 09-26 04:48 才补发到，
#   把 00:02 新开的会话关了，账号和目录也回了默认。桥只看「收到时间」，不看「发送时间」。
# 正常送达只差 1～2 秒；差 2 分钟以上 = 至少是第二轮补发，这时再执行改状态的命令多半已不是发送者的意思。
# 只拦会改会话/上下文/账号/目录的命令（受闸那几条 + /handoff）；普通消息与 /screen /help 照常处理。
_STALE_SLASH_AFTER = 120
_HANDOFF_CMDS = ("/handoff", "/交接", "/接手")


def _handoff_target(arg, current, aliases):
    """Resolve `/handoff [profile]`; no argument preserves legacy behavior."""
    parts = str(arg or "").strip().lower().split()
    if len(parts) > 1:
        raise ValueError("用法：/handoff [profile]，例如 /handoff cxp")
    if not parts:
        return current
    target = parts[0]
    known = {str(alias).strip().lower() for alias in (aliases or [])}
    if target not in known:
        raise KeyError(target)
    return target


def _quota_percent(value):
    if value is None:
        return "—"
    try:
        return f"{float(value):g}%"
    except (TypeError, ValueError):
        return "—"


def _handoff_quota_decision(target_profile, target_row, error=None):
    """Classify `/handoff` quota check: proven full blocks; unknown/error degrades without blocking."""
    if error is not None:
        return (
            "allow_unverified",
            f"⚠️ 未能核验 `{target_profile}` 的实时额度（{type(error).__name__}），"
            f"未阻断交接，继续使用 `{target_profile}`。",
        )
    if agent_quota.is_usable(target_row):
        return ("allow", "")
    if isinstance(target_row, dict) and target_row.get("verdict") == "满":
        return ("block_full", "")
    return (
        "allow_unverified",
        f"⚠️ 暂未能核验 `{target_profile}` 的实时额度（已跳过额度拦截，"
        f"继续使用 `{target_profile}` 交接）。",
    )


def _handoff_quota_block_message(target_profile, target_row, usable_rows, recommendation=None):
    """Render a secret-free handoff refusal with locally usable alternatives."""
    target_row = target_row if isinstance(target_row, dict) else {}
    verdict = str(target_row.get("verdict") or "问不到")
    reason = "实时额度已满" if verdict == "满" else "实时额度无法确认"
    target_usage = (
        f"5h {_quota_percent(target_row.get('session_percent'))} / "
        f"周 {_quota_percent(target_row.get('weekly_percent'))}"
    )
    lines = [
        f"⛔ profile `{target_profile}` {reason}（{target_usage}，判定：{verdict}），"
        "未关闭当前会话，也没有切换 profile。",
    ]
    rows = [row for row in (usable_rows or []) if agent_quota.is_usable(row)]
    if rows:
        available = "；".join(
            f"`{row.get('profile')}`（{row.get('runtime') or '?'}，"
            f"5h {_quota_percent(row.get('session_percent'))} / "
            f"周 {_quota_percent(row.get('weekly_percent'))}，{row.get('verdict')}）"
            for row in rows
        )
        lines.append(f"本机已登记、doctor 通过且有额度：{available}。")
    else:
        lines.append("本机暂时没有同时通过 doctor 且额度可用的其它账号。")
    if recommendation:
        lines.append(
            f"推荐：`/handoff {recommendation['profile']}`。"
            "推荐只使用本机允许自动切入的候选；你显式指定其它已登记账号时，不受该开关限制。"
        )
    elif rows:
        lines.append(
            "当前没有可切入的自动推荐项；你仍可显式选择上面任一已登记账号。"
        )
    return "\n".join(lines)


def _stale_slash_lag(cmd, created, arrived):
    """改状态的斜杠命令若是飞书补发来的，返回迟到秒数；正常送达或拿不到发送时间返回 None。"""
    if not (cmd.lstrip("/") in _GATED_CAPS or cmd in _HANDOFF_CMDS):
        return None
    if not created or not arrived:
        return None
    lag = float(arrived) - float(created)
    return lag if lag > _STALE_SLASH_AFTER else None


def _stale_slash_notice(cmd, created, lag):
    mins = int(lag // 60)
    late = f"{mins // 60} 小时 {mins % 60} 分钟" if mins >= 60 else f"{mins} 分钟"
    sent = time.strftime("%m-%d %H:%M", time.localtime(float(created)))
    return (f"⏰ 这条 `{cmd}` 是 {sent} 发的，飞书隔了 {late} 才补发过来（当时桥不在线），我没有执行。"
            f"还要执行的话，请现在再发一次。")


def _peer_slash_request(text, target):
    """Only a complete single-command request emitted by the normal peer transport."""
    if text.startswith("/"):
        legacy = re.fullmatch(
            r"(/[^\r\n]+) \[飞书_from_([\w-]+)_to_(" + re.escape(target) + r")\]",
            text,
            flags=re.IGNORECASE,
        )
        if legacy:
            text = f"{legacy[2]} → {legacy[3]}\n\n{text}"
    header, sep, body = text.partition("\n\n")
    if not sep or not body.startswith("/") or "\n" in body or "\r" in body:
        return None
    peer, arrow, recipient = header.partition(" → ")
    if not arrow or recipient.casefold() != target.casefold() or not re.fullmatch(r"[\w-]+", peer):
        return None
    tail = f" [飞书_from_{peer}_to_{recipient}]"
    if not body.endswith(tail):
        return None
    command = body[:-len(tail)]
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in command):
        return None
    return peer, command


def _verify_peer_app(bot, peer, mid, chat, expected_text):
    """Return the platform-authenticated App ID, bound to this recipient and message."""
    import agent_grant
    import feishu_rest
    import tenant_probe
    import bridge_scope_audit
    if not re.fullmatch(r"om_[a-zA-Z0-9_-]+", mid or ""):
        return False
    rule = agent_grant.project_rule(bot, peer)
    request = _peer_slash_request(expected_text, bot["name"])
    policy = agent_grant.primary_policy() if request and agent_grant.primary_command(request[1]) else None
    if policy is not None:
        app, required_chat = agent_grant.primary_binding(policy, peer) or (None, None)
        if required_chat != chat:
            return False
    elif rule is None:
        spec = tenant_probe._bot_spec(peer)
        app = bridge_scope_audit._env_val(spec["app_id_env"]) if spec else None
    else:
        app = rule.get("app_id") if rule.get("target") == bot["name"] and rule.get("chat_id") == chat else None
    if not app:
        return False
    token = _tenant_token(bot["app_id"], bot["app_secret"])
    result = feishu_rest.api("GET", f"https://open.feishu.cn/open-apis/im/v1/messages/{mid}", token=token)
    for row in (result.get("data") or {}).get("items", []):
        author = row.get("sender") or {}
        if (result.get("code") == 0 and row.get("message_id") == mid and row.get("chat_id") == chat
                and row.get("msg_type") == "text" and not row.get("deleted")
                and author.get("sender_type") == "app" and author.get("id") == app):
            # Feishu may mark a message updated after a reaction. Check its current body.
            body = json.loads(row["body"]["content"]).get("text", "").strip()
            for mention in row.get("mentions") or []:
                key = mention.get("key")
                if key and body.startswith(key + " "):
                    body = body[len(key):].lstrip()
            if (policy is not None or rule is not None) and author.get("id_type") != "app_id":
                return False
            return app if body == expected_text else False
    return False


def _gate_verdict(bot, sender, cmd, text=None, *, verified_peer=None, verified_app=None, chat=None):
    """群内破坏性命令放不放行 → (bool, 原因)。三条放行路径，其余一律拒：
      ① 主人本人在群里下的（sender == 本 bot 的 owner）——他本来就是老大。
      ② agent 关自己（解析出来就是我）——自己关自己无风险，主人 2026-08-03 拍板永远放行。
      ③ 发信 agent 持有对应授权（agent_grant·主人私聊授权后它自己 claim 的）。

    ⚠️ 发信人怎么认（2026-08-03 上线当晚自查发现并修）：**open_id 是 per-app 的**——
    `agent-registry.json` 里存的是【某一个应用视角】下的 open_id，跟「它发消息到**我这个**应用时」
    的 open_id **根本不是同一个值**（实证：名册里 tb25-phd-taoci = ou_xxxxxxx3…，它发给我时是
    ou_xxxxxxx4…）。所以 `name_for_open_id` 对 peer 恒查不到 ⇒ 初版闸会把【持有授权的 peer 也拒掉】，
    等于「谁都关不了」。标准 peer 命令从飞书原消息核对发件 App ID；文字戳只用于关联。"""
    cap = cmd.lstrip("/")
    cap = _CAP_ALIAS.get(cap, cap)
    if not verified_peer and sender and sender == load_owner(bot["name"]):
        return True, "主人本人"
    try:
        from registry import name_for_open_id
    except ImportError:
        try:
            from feishu.registry import name_for_open_id
        except ImportError:
            name_for_open_id = None
    who = verified_peer or (name_for_open_id(sender, default=None) if name_for_open_id and sender else None)
    if who and who.casefold() == str(bot["name"]).casefold():
        return True, "自己关自己（永远放行）"
    import agent_grant
    if agent_grant.primary_command(cmd):
        policy = agent_grant.primary_policy()
        if policy is not None:
            return agent_grant.review_primary(policy, verified_peer, verified_app, chat, text or cmd)
    src = "飞书发件应用" if verified_peer else "open_id"
    if who and agent_grant.project_rule(bot, who) is not None:
        return agent_grant.review_control(bot, who, verified_app, chat, text or cmd)
    if not who:
        return False, "发信应用身份未核实"
    if agent_grant.has_cap(who, cap, STATE_DIR, target=bot["name"]):
        return True, f"{who} 持有 {cap} 授权（认人来源：{src}）"
    return False, f"{who} 没有 `{cap}` 授权（主人私聊它一句、它自己 claim 即可）"


def is_allowed(bot, sender):
    """放行规则：全局白名单（.env·兼容）OR 本 bot 的 owner。
    owner 未定 → 第一个 @ 它的人自动成 owner（bot 刚建只有你知道、你会先 @ → 就是你；之后只认你）。
    这样以后建新 bot **零手动白名单**——飞书 open_id 是 per-app 的，本就无法预先写死。"""
    if not sender:
        return False
    if sender in ALLOWED_OPEN_IDS:
        return True
    rec = load_owner_record(bot["name"])
    owner = rec.get("open_id")
    if owner:
        if sender == owner:
            if rec.get("provisional"):        # 临时 owner 被真 DM 证实 → 转正
                save_owner(bot["name"], sender)
                print(f"[{bot['name']}] 临时 owner 已被真 DM 证实 → 转正 owner={sender}", flush=True)
            return True
        if rec.get("provisional"):
            # 工具补写的临时 owner 猜错了 → 以【真 DM】为准当场纠正（本分支只有私聊会走到·群消息不经 is_allowed 认主）。
            print(f"[{bot['name']}] 临时 owner 猜错({owner}) → 按真 DM 纠正为 {sender}", flush=True)
            save_owner(bot["name"], sender)
            return True
        return False
    save_owner(bot["name"], sender)
    print(f"[{bot['name']}] 自动认主人 owner={sender}（首个 @ 它的人）", flush=True)
    return True


# ---------- wmux 读写（注入用 · 写操作带 --allow-ws）----------
def _cmdline_units(s):
    """字符串占多少个 UTF-16 单元 = Windows CreateProcess 命令行真正计的单位（SEND_MAX_CHARS 按它判）。
    别用 len()：中文 1 字 = 1 单元没错，但 emoji 等星平面字符 1 字 = 2 单元，len() 会低估一半、闸放行后照炸。"""
    return len(s.encode("utf-16-le")) // 2


_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))?")
_DANGEROUS_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MENU_CURSOR_RE = re.compile(r"(?m)^([ ]*)(?:[›❯▸][ ]+|>[ ]+(?=\d+[.)]))")


def sanitize_tui_text(text):
    raw = str(text or "")
    cleaned = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _ANSI_ESCAPE_RE.sub("", cleaned)
    cleaned = _DANGEROUS_CTRL_RE.sub("", cleaned)
    cleaned = cleaned.replace("\t", "    ")
    cleaned = _MENU_CURSOR_RE.sub(r"\1· ", cleaned)
    if raw.strip() and not cleaned.strip():
        return "[已过滤终端控制字符]"
    return cleaned


def _prepare_tui_text(bot_name, message_id, text, *, runtime_bot=None):
    clean = sanitize_tui_text(text)
    if _cmdline_units(clean) <= INLINE_HARD_LIMIT_CHARS:
        return clean, ""
    try:
        STATE_DIR.mkdir(exist_ok=True)
        raw = str(text or "").encode("utf-8")
        key = hashlib.sha256(message_id.encode("utf-8") + b"\0" + raw).hexdigest()[:24]
        inbox = STATE_DIR / f"bridge-inbox-{bot_name}-{key}.txt"
        if not inbox.exists() or inbox.read_bytes() != raw:
            temp = inbox.with_suffix(f".{uuid.uuid4().hex}.tmp")
            try:
                temp.write_bytes(raw)
                temp.replace(inbox)
            finally:
                temp.unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeError("完整原文尚未保存，消息保留待办；没有截断提交") from exc
    preview = clean[:INLINE_OVERFLOW_PREVIEW_CHARS].rstrip()
    return (
        f"（消息共 {len(clean)} 字，超出 {INLINE_HARD_LIMIT_CHARS} 字终端直贴极限，完整原件已存至 {inbox.as_posix()}；前段摘要如下，需要完整细节请读取原件）\n{preview}",
        "超长消息已附前段摘要并保存原件",
    )


def wmux(*cmd_args):
    timeout = 30
    stdin_text = None
    args = list(cmd_args)
    if args and args[0] == "paste" and len(args) >= 3 and args[2] != "--stdin":
        stdin_text = str(args[2])
        args[2] = "--stdin"
        chunks = max(1, -(-len(stdin_text) // 100))
        timeout = min(240, max(45, 20 + int(chunks * 1.2)))
    r = subprocess.run(["node", str(WMUX_RPC), *args], input=stdin_text, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        # Keep the actionable server reason before guard diagnostics, so the
        # Inbox's bounded error field does not truncate it behind OVERRIDE.
        detail = next((line[5:] for line in r.stderr.splitlines() if line.startswith('ERR: ')), r.stderr.strip())
        if (cmd_args[0] == "paste"
                and any(line in r.stderr.splitlines() for line in (
                    'LINK16_HANDOFF {"state":"not_written"}',
                    'LINK16_HANDOFF {"state":"cleared_unsubmitted"}'))):
            if ('LINK16_HANDOFF {"state":"not_written"}' in r.stderr.splitlines()
                    and 'screen could not be read whole from its output' in detail
                    and 'folder-trust prompt cannot be ruled out' in detail):
                raise bridge_inbox.InputSurfaceUnavailable(
                    'Wmux后台画面暂时无法完整读取，尚不能排除目录信任框；本次未写入，保留原任务等待画面恢复。')
            raise bridge_inbox.RetryableHandoffError(f"wmux-rpc paste not submitted: {detail}")
        raise RuntimeError(f"wmux-rpc {cmd_args[0]} failed: {detail}")
    return r.stdout


def read_screen(pty, tail=30):
    raw = wmux("read", pty, *([] if tail is None else [str(tail)]))
    try:
        return json.loads(raw).get("text", raw)
    except json.JSONDecodeError:
        return raw


def _app_server_ready_signal(bot, since):
    if not agent_runtime.uses_app_server(bot):
        return False
    record = codex_startup.read_state(codex_startup.state_path(STATE_DIR, bot["name"], "ready"))
    return codex_startup.ready(record, bot=bot["name"], startup_id=bot.get("_startup_id"), since=since)


def _codex_startup_record(bot, since=0):
    if not agent_runtime.uses_app_server(bot):
        return {}
    record = codex_startup.read_state(codex_startup.state_path(STATE_DIR, bot["name"]))
    if codex_startup.matches(record, bot=bot["name"], startup_id=bot.get("_startup_id"), since=since):
        return record
    return {}


def _kimi_startup_record(bot, since=0):
    if agent_runtime.runtime_spec(bot).name != "kimi":
        return {}
    # A failed contender must not replace the live owner's receipt.
    kind = "startup" if bot.get("_startup_id") else "ready"
    path = STATE_DIR / f"bridge-kimi-{kind}-{bot['name']}.json"
    record = codex_startup.read_state(path)
    try:
        if (
            record.get("contract") == agent_runtime.KIMI_STARTUP_CONTRACT
            and record.get("bot") == bot["name"]
            and float(record.get("ts") or 0) >= since
            and str(record.get("profile") or "") == agent_runtime.profile_name(bot, required=True)
            and (not bot.get("_startup_id") or record.get("startup_id") == bot["_startup_id"])
        ):
            return record
    except (ValueError, TypeError, AttributeError, KeyError):
        pass
    return {}


def _agent_startup_record(bot, since=0):
    return _codex_startup_record(bot, since) or _kimi_startup_record(bot, since)


def _kimi_ready_signal(bot, since):
    """Did this spawn's own Kimi worker report that it started the native TUI?

    Same contract as the Codex app-server handshake: a fresh, session-matched
    record written by the worker process itself. It survives any TUI wording
    change, which the 0.41.0 status-bar rename proved a screen match cannot
    (2026-09-07: a live composer read as unready for 150s, twice).
    """
    if agent_runtime.runtime_spec(bot).name != "kimi":
        return False
    record = _kimi_startup_record(bot, since)
    try:
        return record.get("stage") == "ready" and int(record.get("native_pid") or 0) > 0
    except (ValueError, TypeError, AttributeError):
        return False


def _ready_timeout(bot, explicit=None):
    """Ready wait precedence: call override > roster override > runtime default."""
    if explicit is not None:
        return float(explicit)
    configured = bot.get("ready_timeout_sec")
    if configured is not None:
        return float(configured)
    if agent_runtime.uses_app_server(bot):
        return float(CODEX_APP_SERVER_READY_TIMEOUT_SEC)
    if agent_runtime.runtime_spec(bot).name in {"kimi", "agy"}:
        return 60.0  # Native session discovery is local; model work starts only after readiness.
    if agent_runtime.runtime_spec(bot).name == "claude":
        return float(CLAUDE_READY_TIMEOUT_SEC)
    return float(READY_TIMEOUT_SEC)


def _wait_agent_ready(bot, pty, workspace_id=None, timeout=None, since=None, require_screen_change=False):
    """spawn worker 后轮询屏幕，看到该 runtime 的 ready marker = 就绪可注入。"""
    timeout = _ready_timeout(bot, timeout)
    wait_started = float(since) if since is not None else time.time()
    deadline = time.time() + timeout
    trust_sent = False
    kimi_update_dismissed = False
    while time.time() < deadline:
        _check_startup_cancelled(bot)
        if agent_runtime.uses_app_server(bot):
            # The TUI's own correlated RPC response and the independent observer
            # prove readiness. Screen wording and historical markers prove none.
            record = _codex_startup_record(bot, wait_started)
            if record.get("stage") == "failed":
                return False
            if _app_server_ready_signal(bot, wait_started):
                return True
            if record.get("worker_pid") and not codex_startup.process_alive(record["worker_pid"]):
                return False
            time.sleep(min(.15, max(0, deadline - time.time())))
            continue
        if agent_runtime.runtime_spec(bot).name == "kimi":
            record = _kimi_startup_record(bot, wait_started)
            if record.get("stage") == "failed":
                return False
            if record.get("worker_pid") and not codex_startup.process_alive(record["worker_pid"]):
                return False
            if require_screen_change:
                native_pid = int(record.get("native_pid") or 0)
                if not native_pid or not codex_startup.process_alive(native_pid):
                    return False
                if not record.get("previous_screen_sha256"):
                    return False
        try:
            # A startup modal can be at the top of a tall terminal, above the
            # normal 30-line tail. Use the existing uncapped screen read here.
            scr = read_screen(pty, tail=None)
            if agent_runtime.needs_kimi_update_dismissal(bot, scr):
                if workspace_id and not kimi_update_dismissed:
                    # Kimi labels Escape as the non-upgrading path. One key is
                    # atomic; unlike Down+Enter it cannot accidentally install.
                    wmux("key", pty, "escape", "--allow-ws", workspace_id)
                    kimi_update_dismissed = True
                time.sleep(READY_POLL_SEC)
                continue
            if agent_runtime.claude_trust_modal(bot, scr):
                # Trust was written before launch; never answer the dialog
                # (its default is "No, exit"). Fail now with the real cause.
                return False
            if agent_runtime.agy_login_prompt(bot, scr):
                return False
            if agent_runtime.needs_trust_confirmation(bot, scr):
                if workspace_id and not trust_sent:
                    wmux("enter", pty, "--allow-ws", workspace_id)
                    trust_sent = True
                time.sleep(READY_POLL_SEC)
                continue
            is_kimi = agent_runtime.runtime_spec(bot).name == "kimi"
            if not is_kimi and agent_runtime.is_ready(bot, scr):
                return True
            screen_changed = True
            if require_screen_change:
                current_hash = hashlib.sha256(scr.encode("utf-8")).hexdigest()
                screen_changed = current_hash != record.get("previous_screen_sha256")
            if (
                is_kimi
                and screen_changed
                and _kimi_ready_signal(bot, wait_started)
                and re.search(r"(?m)^\s*│\s*>\s*│\s*$", scr) is not None
            ):
                return True
        except RuntimeError:
            pass
        time.sleep(READY_POLL_SEC)
    return False


def _agent_live(bot, pty):
    """agent 是否真在这个 pane 里跑。裸 bash 提示符收尾 = 没在跑 → False。
    **保守**：拿不准一律 True，绝不误杀忙碌中的 agent（pty_alive 看不出死壳，这个补判据）。"""
    try:
        scr = read_screen(pty, 25)
    except RuntimeError:
        return True                       # 读不到屏 ≠ 死，别误判
    return agent_runtime.is_live(bot, scr)


def _startup_retryable_shell(bot, pty, screen=None):
    """Only a proven bare shell may receive the launch command a second time.

    A slow Claude splash, a modal, an unreadable screen, or a wmux metadata
    disagreement all fail closed. Reinjecting a full launcher into any of those
    states can become a user prompt once the TUI finally appears.
    """
    try:
        alive, agent_name = wmux_session.pty_state(pty)
    except RuntimeError:
        return False
    if not alive or agent_name:
        return False
    if screen is None:
        try:
            screen = read_screen(pty, 80)
        except RuntimeError:
            return False
    return not agent_runtime.is_live(bot, screen)


def _claude_state_file(bot):
    try:
        return (agent_runtime.resolve_profile(bot, required=True).home_path / ".claude.json").as_posix()
    except Exception:  # noqa: BLE001 — 报错文案里的路径拿不到也不能挡住失败上报
        return "所选 Claude 账号的 .claude.json"


def _paste_rejected_launcher(screen, command):
    """Only the exact current launcher, Bash error and returned prompt count."""
    before, error, tail = screen.rpartition("bash: [200~bash: command not found")
    if not error or not re.fullmatch(r"\s*[^\n]*MINGW64[^\n]*\n\$\s*", tail):
        return False
    _, prompt, echoed = before.rpartition("\n$ [200~")
    return bool(prompt) and echoed.strip().replace("\n", "").replace("\r", "") in (
        command + "~", command + "[201~", command,
    )


AGY_COLD_START_SETTLE_SEC = 8.0


def _settle_agy_cold_start(bot, workspace_id, pty, since):
    deadline = time.monotonic() + AGY_COLD_START_SETTLE_SEC
    max_ticks = max(1, int(AGY_COLD_START_SETTLE_SEC / 0.25) + 4)
    for _ in range(max_ticks):
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        _check_startup_cancelled(bot)
        time.sleep(min(0.25, rem))
    _check_startup_cancelled(bot)
    return _wait_agent_ready(
        bot,
        pty,
        workspace_id,
        timeout=min(15.0, _ready_timeout(bot)),
        since=since,
    )


def _recent_agy_oauth_network_error(bot, started=None):
    if agent_runtime.runtime_name(bot) != "agy":
        return None
    try:
        profile = agent_runtime.resolve_profile(bot, required=False)
        home = profile.home_path if profile else Path.home() / ".gemini"
    except Exception:
        return None
    root = home / "antigravity-cli"
    cutoff = float(started) - 2.0 if started is not None else time.time() - 120.0
    candidates = []
    log_dir = root / "log"
    try:
        if log_dir.is_dir():
            for entry in log_dir.glob("cli-*.log"):
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if st.st_mtime >= cutoff:
                    candidates.append((st.st_mtime, entry))
    except OSError:
        pass
    cli_log = root / "cli.log"
    try:
        if cli_log.is_file():
            st = cli_log.stat()
            if st.st_mtime >= cutoff:
                candidates.append((st.st_mtime, cli_log))
    except OSError:
        pass
    candidates.sort(key=lambda item: item[0], reverse=True)
    pat = re.compile(
        r"(?:token refresh failed due to network error:\s*|token validation failed due to network error[^:]*:\s*)(.+)",
        re.IGNORECASE,
    )
    for _mtime, path in candidates[:3]:
        try:
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > 16384:
                    fh.seek(size - 16384)
                text = fh.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in reversed(text.splitlines()):
            match = pat.search(line)
            if match:
                return re.sub(r"\s+", " ", match.group(1)).strip()[:140]
    return None


def _diagnose_startup_failure(bot, stage, reason, screen, *, started=None, account_route_exhausted=False):
    if stage in {"claude-trust-modal", "bare-shell-retry-failed"}:
        return stage, reason
    runtime = agent_runtime.runtime_name(bot)
    display = agent_runtime.display_name(bot)
    agy_login = agent_runtime.agy_login_prompt(bot, screen)
    agy_oauth_net = _recent_agy_oauth_network_error(bot, started) if runtime == "agy" else None
    net_hint = agent_runtime.startup_network_error_hint(bot, screen, reason)
    should_probe_proxy = False
    if runtime in {"claude", "agy"}:
        should_probe_proxy = True
    elif runtime == "codex":
        should_probe_proxy = bool(account_route_exhausted or net_hint)
    egress = None
    if should_probe_proxy and agent_runtime.uses_overseas_proxy(bot):
        try:
            egress = network_route.diagnose_proxy_egress()
        except Exception:
            egress = None
    if isinstance(egress, dict) and egress.get("ok") is False:
        kind = egress.get("kind")
        proxy = egress.get("proxy") or "本地代理"
        err = egress.get("error") or "连接失败"
        if kind == "port_down":
            return (
                "network-proxy-unavailable",
                f"网络/代理故障：本地代理 {proxy} 未开启监听，导致 {display} 启动连网失败；请先启动 VPN 客户端后重试",
            )
        if agy_login or agy_oauth_net:
            return (
                "network-proxy-unavailable",
                f"网络/代理故障：本地代理 {proxy} 端口虽在监听，但上游 VPN 节点断流（{err}），导致 Antigravity CLI 无法刷新 Google OAuth 令牌并停在未登录页；请检查并切换 VPN 节点后重试",
            )
        return (
            "network-proxy-unavailable",
            f"网络/代理故障：本地代理 {proxy} 端口虽在监听，但上游 VPN 节点断流（{err}），导致 {display} 启动连网失败；请检查并切换 VPN 节点后重试",
        )
    if agy_oauth_net:
        return (
            "network-proxy-unavailable",
            f"网络/代理故障：Antigravity CLI 启动期间刷新 Google OAuth 令牌遇网络错误（{agy_oauth_net}）并停在未登录页；请检查 VPN 节点连通性后重试",
        )
    if agy_login:
        return (
            "agy-not-signed-in",
            "Antigravity CLI 弹出未登录页（当前代理出口连通正常）；请在本机终端重新完成 Google 登录后重试",
        )
    if net_hint:
        return (
            "network-proxy-unavailable",
            f"网络/代理故障：{display} 启动连网失败（{net_hint}）；请检查本机网络或 VPN 节点后重试",
        )
    return stage, reason


def _finish_worker_startup(bot, workspace_id, pty, cwd, started=None):
    """Wait for one worker startup and perform at most one evidence-gated retry."""
    startup_started = float(started) if started is not None else time.time()
    if _wait_agent_ready(bot, pty, workspace_id, since=startup_started):
        if (
            started is None
            or agent_runtime.runtime_spec(bot).name != "agy"
            or _settle_agy_cold_start(bot, workspace_id, pty, startup_started)
        ):
            _clear_startup_failure(bot["name"])
            return True

    if agent_runtime.uses_app_server(bot):
        record = _codex_startup_record(bot)
        try:
            screen = read_screen(pty, 100)
        except RuntimeError:
            screen = ""
        # No current worker receipt + a verified idle shell permits one retry.
        # An exact owned launcher draft needs Enter only; never paste it twice.
        retried = False
        rejected_launcher = False
        if not record and bot.get("_startup_id") and _startup_retryable_shell(bot, pty, screen):
            launcher = STATE_DIR / f"agent-launch-{bot['name']}-{bot['_startup_id']}.sh"
            command = f'bash "{launcher.as_posix()}"'
            rejected_launcher = _paste_rejected_launcher(screen, command)
            last = screen.rstrip().rsplit("\n", 1)[-1].strip()
            # A Git Bash login shell may own an interactive Bash child. Accept
            # that tree only after this attempt's exact command-not-found error.
            draft = "other"
            if last == "$":
                draft = "rejected" if rejected_launcher else "empty"
            elif last == "$ " + command:
                draft = "owned"
            if draft != "other":
                tree = "unverified"
                if wmux_session.shell_has_no_children(pty):
                    tree = "leaf"
                elif rejected_launcher and wmux_session.shell_tree_idle(pty):
                    tree = "shells"
                _check_startup_cancelled(bot)
                action = codex_startup.recovery_action(draft, tree, bool(_codex_startup_record(bot)))
                if action:
                    retried = True
                    blog(bot["name"], "已核对本次启动仍在空闲 shell，自动恢复一次；原业务消息尚未提交")
                    try:
                        if action == "enter":
                            wmux("enter", pty, "--allow-ws", workspace_id)
                        else:
                            wmux_session.send_command(pty, workspace_id, command)
                        if _wait_agent_ready(bot, pty, workspace_id, since=startup_started):
                            _clear_startup_failure(bot["name"])
                            return True
                    except bridge_inbox.StartupCancelled:
                        raise
                    except RuntimeError as exc:
                        blog(bot["name"], f"启动恢复未完成：{exc}")
                    record = _codex_startup_record(bot)
                    try:
                        screen = read_screen(pty, 100)
                    except RuntimeError:
                        pass
        detail = record.get("detail") or "启动命令已提交，但 worker 未确认开始执行"
        if rejected_launcher and not record:
            detail = "Git Bash 把粘贴起始符读成了命令名的一部分，启动脚本没有执行"
        if retried:
            detail += "；已按裸 shell 证据自动恢复一次，仍未就绪"
        if record.get("stage") != "failed":
            detail += "；未取得终端会话响应和同线程回传确认"
        stage, detail = _diagnose_startup_failure(
            bot,
            record.get("stage") or "worker-not-started",
            detail,
            screen,
            started=startup_started,
            account_route_exhausted=bool(record.get("account_route_exhausted")),
        )
        _record_startup_failure(bot, workspace_id=workspace_id, pty=pty, cwd=cwd,
                                stage=stage, reason=detail, screen=screen)
        return False

    if agent_runtime.runtime_spec(bot).name == "kimi":
        record = _kimi_startup_record(bot, startup_started)
        worker_died = bool(
            record.get("worker_pid")
            and not codex_startup.process_alive(record["worker_pid"])
        )
        if record.get("stage") == "failed" or worker_died:
            detail = record.get("detail") or "Kimi worker 未确认开始执行"
            if worker_died and record.get("stage") != "failed":
                detail += "；Kimi worker 已提前退出"
            try:
                screen = read_screen(pty, 100)
            except RuntimeError:
                screen = ""
            stage, detail = _diagnose_startup_failure(
                bot,
                record.get("stage") or "worker-exited",
                detail,
                screen,
                started=startup_started,
            )
            _record_startup_failure(
                bot, workspace_id=workspace_id, pty=pty, cwd=cwd,
                stage=stage, reason=detail, screen=screen,
            )
            return False

    try:
        screen = read_screen(pty, 100)
    except RuntimeError as exc:
        screen = ""
        screen_error = f"读屏失败：{exc}"
    else:
        screen_error = ""

    retried = _startup_retryable_shell(bot, pty, screen)
    if retried:
        blog(bot["name"], f"⏳ {pty} 明确停在裸 shell → 补发一次 {agent_runtime.display_name(bot)} 启动命令")
        try:
            wmux_session.send_command(pty, workspace_id, _worker_launcher(bot, cwd))
        except Exception as exc:  # noqa: BLE001
            screen_error = f"补发失败：{exc}"
        else:
            if _wait_agent_ready(bot, pty, workspace_id):
                if (
                    agent_runtime.runtime_spec(bot).name != "agy"
                    or _settle_agy_cold_start(bot, workspace_id, pty, time.time())
                ):
                    _clear_startup_failure(bot["name"])
                    return True
        try:
            screen = read_screen(pty, 100)
        except RuntimeError:
            pass
        stage = "bare-shell-retry-failed"
        reason = screen_error or "明确检测到裸 shell；补发一次后仍未就绪"
    elif agent_runtime.claude_trust_modal(bot, screen):
        stage = "claude-trust-modal"
        reason = (f"Claude 仍弹出目录信任框：启动前已在 {_claude_state_file(bot)} 写入 "
                  f"projects[\"{Path(cwd).resolve().as_posix()}\"].hasTrustDialogAccepted，"
                  "但 Claude 没有认；桥没有按任何键（默认选项是 No, exit）")
    else:
        stage = "agent-started-not-ready"
        reason = screen_error or "agent 已在启动或被弹窗阻塞；为防重复输入，未补发启动命令"

    stage, reason = _diagnose_startup_failure(
        bot,
        stage,
        reason,
        screen,
        started=startup_started,
    )
    _record_startup_failure(
        bot,
        workspace_id=workspace_id,
        pty=pty,
        cwd=cwd,
        stage=stage,
        reason=reason,
        screen=screen,
    )
    return False


# ---------- transcript 定位（钉死每会话自己的 jsonl · 消灭多会话串台）----------
def _project_jsonls(bot):
    """全 project 下所有 (Path, mtime)。"""
    root = agent_runtime.transcript_root(bot)
    if not root:
        return []
    out = []
    for p in root.glob("*/*.jsonl"):
        try:
            out.append((p, p.stat().st_mtime))
        except OSError:
            continue
    return out


def _detect_new_jsonl(bot, before_set, timeout=8):
    """spawn 后探测「新出现的 jsonl」= 这个会话自己的 transcript。before_set=spawn 前路径集合(str)。"""
    if not agent_runtime.pins_jsonl(bot):
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        new = [(p, mt) for (p, mt) in _project_jsonls(bot) if str(p) not in before_set]
        if new:
            new.sort(key=lambda x: x[1], reverse=True)
            return new[0][0]
        time.sleep(1)
    return None


def _resolve_jsonl(bot, marker, pinned, inject_wall, pre=None):
    """定位「本轮 bot 会话」的 transcript（核心防串台）：
      ① pinned 仍含 marker → 用 pinned（归属已确定·零歧义·钉死后永远走这条）。
      ② 否则在「注入后被写过(mtime ≥ inject_wall-2) 且 含 marker」的候选里，优先选
         **「注入前空闲、注入后才被唤醒」** 的那个（pre 快照里它老旧 < inject_wall-3，现在却新）
         —— 这把「被本次注入激活的 bot 会话」与「一直在写的旁观/被粘贴会话(如我自己的分析 session)」区分开。
      ③ 实在没有「唤醒型」候选 → 退而取含 marker 的最新一个（最弱兜底）。
    返回 Path 或 None（还没出现·调用方继续轮询）。"""
    if not agent_runtime.pins_jsonl(bot):
        return None
    if pinned:
        p = Path(pinned)
        try:
            if p.exists() and extract(p, marker)["found"]:
                return p
        except OSError:
            pass
    pre = pre or {}
    fresh, fresh_mt = None, -1.0     # 注入前空闲、注入后才被写 = 本次注入唤醒的会话
    anymark, any_mt = None, -1.0     # 兜底：注入后写过且含 marker 的最新
    for p, mt in _project_jsonls(bot):
        if mt < inject_wall - 2:
            continue
        try:
            if not extract(p, marker)["found"]:
                continue
        except OSError:
            continue
        if mt > any_mt:
            anymark, any_mt = p, mt
        if pre.get(str(p), 0.0) < inject_wall - 3 and mt > fresh_mt:
            fresh, fresh_mt = p, mt
    return fresh or anymark


# ---------- 会话生命周期 ----------
def _release_exited_session_unlocked(bot, *, release=True):
    """Forget a dead runtime, never mistake a failed query for an exited process.

    Caller holds ensure-session. Native startup receipts identify the processes;
    restored wmux windows and old transcript contents cannot prove liveness.
    """
    name = bot["name"]
    rec = load_session(name) or {}
    if (not rec.get("pty") or rec.get("pending_launch")
            or rec.get("profile") != agent_runtime.profile_name(bot, required=True)):
        return False
    start = _agent_startup_record(bot)
    runtime = agent_runtime.runtime_name(bot)
    keys = {"codex": ("worker_pid", "tui_pid", "observer_pid"),
            "kimi": ("worker_pid", "native_pid")}.get(runtime)
    if keys:
        if (start.get("profile") != rec.get("profile")
                or any(type(start.get(k)) is not int or start[k] <= 0 for k in keys)):
            return False
        pids = {start[k] for k in keys}
    else:
        identities = rec.get("runtime_processes")
        if (runtime != "claude" or rec.get("agent") != runtime
                or not isinstance(identities, list) or not identities
                or any(not isinstance(r, dict) or type(r.get("pid")) is not int
                       or r["pid"] <= 0 or not str(r.get("birth", "")).isdigit() for r in identities)):
            return False  # Legacy records without exact evidence keep existing checks.
        pids = {r["pid"] for r in identities}

    def exited():
        rows = kimi_process.inventory()  # Raises on unknown/incomplete OS observation.
        # A reboot can reuse a worker PID for an unrelated process. The native
        # startup receipt was written after its workers existed; a process born
        # later cannot be that old worker. A child can legitimately start later,
        # so exclude it only if its parent is proven reused and predates it.
        # Missing birth evidence stays conservative. Owned workers always block.
        stamp = start.get('ts')
        by_pid = {r['pid']: r for r in rows}
        def born_later(row):
            birth = str(row.get('birth', ''))
            return (isinstance(stamp, (float, int)) and stamp > 0 and birth.isdigit()
                    and int(birth) > int((stamp + 11644473600) * 10_000_000))
        def old_child(row):
            if row['ppid'] not in pids:
                return False
            parent = by_pid.get(row['ppid'])
            birth = str(row.get('birth', ''))
            return not (parent and born_later(parent) and birth.isdigit()
                        and int(birth) > int(parent['birth']))
        return not any((r['pid'] in pids and not born_later(r)) or old_child(r)
                       or kimi_process.owned(r, name, STATE_DIR) for r in rows)

    if not exited():
        return False
    windows = wmux_session.workspaces()
    ws = next((w for w in windows if w.get("id") == rec.get("workspace_id")), None)
    if ws and (ws.get("ptyIds") or []) != [rec["pty"]]:
        return False  # Never close a workspace whose terminals have changed.
    if load_session(name) != rec or _agent_startup_record(bot) != start or not exited():
        return False
    if not release:
        return True
    if ws:
        wmux_session.close(rec["workspace_id"])
        if any(w.get("id") == rec["workspace_id"] for w in wmux_session.workspaces()):
            raise RuntimeError("旧进程已结束，但旧工作区尚未关闭；保留绑定待重试")
    _merge_session(name, {"workspace_id": None, "pty": None,
                         "pending_launch": None, "runtime_processes": None})
    blog(name, "♻️ 已核实旧运行进程及其子进程退出，释放运行绑定并保留原对话")
    return True


def _invalidate_restart_resume_unlocked(bot):
    """A new daemon invalidates automatic resume, never the historical files.

    Keep the old epoch across dead-process release so a later startup can still
    distinguish an agent crash from a PC/daemon restart. Unknown is not changed.
    Caller holds the existing ensure-session lock.
    """
    name = bot['name']
    rec = load_session(name) or {}
    old, current = rec.get('daemon_fp'), wmux_session.daemon_fingerprint()
    if not old or not current or old == current:
        return False
    if rec.get('resume_invalidated_for') != current:
        clear_codex_thread(name)
        pending = rec.get('resume_handoff')
        if pending and str(pending.get('id', '')).startswith('resume:'):
            import session_recovery
            session_recovery._cancel(bridge_inbox.Inbox(STATE_DIR, name), pending['id'],
                                     'Wmux 已重启，取消旧任务自动续跑')
        _merge_session(name, {'jsonl': None, 'resume_handoff': None,
                             'pending_launch': None, 'resume_invalidated_for': current})
        blog(name, 'Wmux 已重启：旧会话不自动恢复；历史保留，下一条消息新建会话')
    return True


def _resumable_claude_jsonl(bot, cwd):
    """Resume only this bot's pinned history in the exact profile and directory."""
    if agent_runtime.runtime_name(bot) != "claude":
        return None
    rec = load_session(bot["name"]) or {}
    profile = agent_runtime.profile_name(bot, required=True)
    if (rec.get("agent") != "claude" or rec.get("profile") != profile
            or not rec.get("jsonl") or not rec.get("cwd")
            or Path(rec["cwd"]).resolve() != Path(cwd).resolve()):
        return None
    path = Path(rec["jsonl"]).resolve()
    home = agent_runtime.profile_spec(profile).home_path.resolve()
    if not path.is_file() or not path.is_relative_to(home / "projects"):
        return None
    try:
        uuid.UUID(path.stem)
    except ValueError:
        return None
    return str(path)


def _worker_cmd(bot, cwd=None):
    """起 worker 的命令。CLI/runtime 差异集中在 agent_runtime.py，桥只关心 outbox 合约。"""
    # The bridge completes the official update before starting its ready clock.
    command = agent_runtime.worker_cmd(bot, PROJECT, STATE_DIR, cwd=cwd, auto_update=False)
    if (agent_runtime.uses_app_server(bot) or agent_runtime.runtime_name(bot) == "kimi") and bot.get("_startup_id"):
        command += " --startup-id " + shlex.quote(bot["_startup_id"])
    resume = _resumable_claude_jsonl(bot, cwd or current_cwd(bot))
    if resume:
        command += " --resume " + shlex.quote(Path(resume).stem)
    return command


def _prepare_worker_update(bot):
    """Run the bounded updater before the separate native startup deadline.

    Previously an updater allowed 60s (plus version probes) lived inside the
    same 60s ready window, so the bridge could close a healthy pending launch.
    The updater's program lock, fail-open policy and profile rules are unchanged.
    """
    try:
        import agent_update
        profile = agent_runtime.profile_name(bot, required=True)
        result = agent_update.ensure(profile, on_progress=bot.get("_update_progress"),
                                     cancelled=bot.get("_startup_cancelled"))
        if bot.get("_update_progress"):
            bot["_update_progress"](result)
        if result.get("status") == "cancelled":
            raise bridge_inbox.StartupCancelled("启动已让位给待处理的控制命令")
        blog(bot["name"], f"启动前官方更新检查：{result.get('status', 'unknown')}；随后开始原生就绪检查")
    except bridge_inbox.StartupCancelled:
        raise
    except Exception as exc:
        # Match the existing agent_update CLI: update failure never blocks use.
        blog(bot["name"], f"官方更新检查失败（{type(exc).__name__}），继续使用当前版本启动")
        if bot.get("_update_progress"):
            bot["_update_progress"]({"status": "failed"})


def _startup_control_allowed(bot, row, *, include_inspect=False):
    """Read-only authorization for preemption; normal slash handling rechecks it."""
    try:
        payload = json.loads(row['payload'])
        message = payload['message']
        if message.get('message_type') != 'text':
            return False
        text = json.loads(message['content']).get('text', '')
        for mention in message.get('mentions') or []:
            key = mention.get('key')
            if key:
                text = text.replace(key, '')
        text = _unmangle_slash(text.strip())
        allowed_cmds = {'/close', '/new', '/stop'}
        if include_inspect:
            allowed_cmds |= {'/account', '/acc', '/账号', '/screen'}
        chat_type = message.get('chat_type')
        chat_id = message.get('chat_id')
        sender = payload.get('sender', {}).get('sender_id', {}).get('open_id')
        if chat_type not in {'p2p', 'private'}:
            peer_req = _peer_slash_request(text, bot['name'])
            if peer_req:
                peer, command = peer_req
                cmd = command.split()[0].lower() if command else ''
                if cmd not in allowed_cmds:
                    return False
                if _stale_slash_lag(cmd, bridge_inbound.event_ts(message.get('create_time'), 0), row['received']) is not None:
                    return False
                import agent_grant
                if agent_grant.primary_command(command):
                    policy = agent_grant.primary_policy()
                    binding = agent_grant.primary_binding(policy, peer) if policy is not None else None
                    if not (sender and binding and binding[1] == chat_id):
                        return False
                    return bool(agent_grant.review_primary(policy, peer, binding[0], chat_id, command)[0])
                rule = agent_grant.project_rule(bot, peer)
                return bool(sender and rule is not None and rule.get('target') == bot['name'] and rule.get('chat_id') == chat_id)
        cmd = text.split()[0].lower() if text else ''
        if cmd not in allowed_cmds:
            return False
        if _stale_slash_lag(cmd, bridge_inbound.event_ts(message.get('create_time'), 0), row['received']) is not None:
            return False
        if chat_type in {'p2p', 'private'}:
            return bool(sender and (sender in ALLOWED_OPEN_IDS or sender == load_owner(bot['name'])))
        return bool(sender and _gate_verdict(bot, sender, cmd, text)[0])
    except (KeyError, ValueError, TypeError):
        return False


def _check_startup_cancelled(bot):
    check = bot.get('_startup_cancelled')
    if check and check():
        raise bridge_inbox.StartupCancelled('启动已让位给待处理的控制命令')


def _update_progress_callback(channel, chat_id, bot_name):
    """Coalesce progress into one card; network reporting never holds startup."""
    import agent_update
    loop = asyncio.get_running_loop()
    pending, task, card, create_failed = None, None, None, False

    async def drain():
        nonlocal pending, card, create_failed
        while pending is not None:
            event, pending = pending, None
            try:
                result = await command_card(channel, chat_id, agent_update.status_text(event),
                                            bot_name, message_id=card)
                if card is None and not result:
                    create_failed = True  # Unknown create outcome: never create a second card.
                    pending = None
                    return
                card = result or card
            except Exception:
                if card is None:
                    create_failed = True
                    pending = None
                    return

    def enqueue(event):
        nonlocal pending, task
        if create_failed:
            return
        pending = event
        if task is None or task.done():
            task = asyncio.create_task(drain())

    return lambda event: loop.call_soon_threadsafe(enqueue, dict(event))


def _worker_launcher(bot, cwd):
    """Use the proven Codex bootstrap shape for every runtime."""
    launcher = STATE_DIR / f"agent-launch-{bot['name']}-{bot.get('_startup_id') or 'retry'}.sh"
    body = "cd -- " + shlex.quote(str(cwd).replace("\\", "/")) + " || exit $?\n" + _worker_cmd(bot, cwd)
    return wmux_session.write_launcher(launcher, body)


def _reuse_check(bot, rec):
    """这条会话记录能不能【原样复用】。返回 (reusable, ws_present, why)：
      · reusable=True             → 直接复用那个活会话。
      · reusable=False·ws_present=True  → pty 还在但不可复用(daemon 重启 / 死壳) → 先 close 再全新 spawn。
      · reusable=False·ws_present=False → pty 没了(会话被关) → 直接 spawn(无需 close)。

    四道闸全过才复用（任一不过即重生）：
      ① pty 仍在 workspace.list（pty_state alive）。
      ② 会话记录的 profile 与 bot 当前 profile 完全相同。老记录没有 profile 也 fail closed，
         防止 roster 从 cx 切到 cxp 后复用旧账号 shell。
      ③ daemon 未在本会话之后重启过（daemon_fingerprint 主闸·根治「关机重开后 wmux 把同一个 pty id
         + 屏幕 buffer 一起恢复 → pty_alive 误判活 → 注进死壳」·2026-06-18 实证根因）。
         指纹缺失(读不到 / 老记录无 daemon_fp)→ 不据此判死(跳过该闸·零回归)。
      ④ 不是 agent 死壳（agentName 软闸·辅）：agentName 非空 = 有 agent 在跑直接放行；agentName 空才
         再读一眼屏(_agent_live)双印证——空 + 屏为裸 shell 才判死壳。agentName 标签偶抖(实测会把 Claude
         误标 Codex CLI)，故只用「空 vs 非空」+ 读屏兜底，绝不靠它单独误杀活会话。
    """
    if not (rec and rec.get("pty")):
        return False, False, "无会话记录"
    alive, agent_name = wmux_session.pty_state(rec["pty"])
    if not alive:
        return False, False, "pty 已不在(会话被关)"
    expected_profile = agent_runtime.profile_name(bot, required=True)
    recorded_profile = str(rec.get("profile") or "").strip().lower()
    if recorded_profile != expected_profile:
        previous = recorded_profile or "<missing>"
        return False, True, f"profile 不一致({previous}→{expected_profile})"
    cur_fp = wmux_session.daemon_fingerprint()
    rec_fp = rec.get("daemon_fp")
    if cur_fp and rec_fp and cur_fp != rec_fp:
        return False, True, f"daemon 重启过(指纹 {rec_fp}→{cur_fp}·会话已随旧 daemon 全死)"
    if agent_name == "" and not _agent_live(bot, rec["pty"]):
        return False, True, f"{agent_runtime.display_name(bot)} 死壳(agentName 空 + 屏为裸 shell)"
    return True, True, ""


def _cleanup_failed_launch(bot, launch):
    """Retain the exact failed workspace until closure is positively confirmed."""
    name = bot['name']
    if (launch.get('profile') != agent_runtime.profile_name(bot, required=True)
            or launch.get('daemon_fp') != wmux_session.daemon_fingerprint()):
        raise RuntimeError('失败工作区身份已改变，保留现场，不创建第二个窗口')
    ws, pty = launch['workspace_id'], launch['pty']
    current = next((w for w in wmux_session.workspaces() if w.get('id') == ws), None)
    if current:
        if current.get('ptyIds') != [pty]:
            raise RuntimeError('失败工作区的面板已改变，保留现场')
        failure = _load_startup_failure(name) or {}
        if failure.get('workspace_id') != ws or failure.get('pty') != pty:
            raise RuntimeError('缺少该工作区的启动失败证据，保留现场')
        try:
            wmux_session.close(ws)
        except Exception as exc:
            blog(name, f'启动失败工作区普通关闭未确认：{exc}')
        else:
            _merge_session(name, {'workspace_id': None, 'pty': None, 'failed_launch': None,
                                  'pending_launch': None, 'runtime_processes': None})
            return
        # A failed receipt can precede the worker's finally block by a moment.
        for _ in range(12):
            if wmux_session.shell_tree_idle(pty):
                break
            time.sleep(.25)
        else:
            raise RuntimeError('启动进程尚未确认退出，保留失败工作区，不另开窗口')
        wmux_session.close(ws, force=True)  # exact failed launch, only shells remain
    _merge_session(name, {'workspace_id': None, 'pty': None, 'failed_launch': None,
                          'pending_launch': None, 'runtime_processes': None})


class _CodexRouteUnavailable(RuntimeError):
    pass


def _ensure_session_unlocked(bot):
    """返回 (workspace_id, pty, created, jsonl)。jsonl=该会话钉死的 transcript 路径(str)或 None。
    复用活会话时带出已钉的 jsonl；新 spawn 时探测新建 jsonl 钉死它（彻底绕开 marker+mtime 猜文件的串台坑）。"""
    _check_startup_cancelled(bot)
    _invalidate_restart_resume_unlocked(bot)
    failed_launch = (load_session(bot['name']) or {}).get('failed_launch')
    if failed_launch:
        _cleanup_failed_launch(bot, failed_launch)
    _release_exited_session_unlocked(bot)
    rec = load_session(bot["name"])
    pending_launch = (rec or {}).get("pending_launch")
    if pending_launch and rec.get("profile") != agent_runtime.profile_name(bot, required=True):
        raise RuntimeError("待启动工作区的账号已变化，请通过 /new 切换会话")
    reusable, ws_present, why = (False, False, "") if pending_launch else _reuse_check(bot, rec)
    if reusable:
        if agent_runtime.runtime_name(bot) == "claude" and not rec.get("runtime_processes"):
            identities = wmux_session.runtime_processes(rec["pty"], "claude")
            if identities:
                _merge_session(bot["name"], {"runtime_processes": identities})
        if not rec.get("daemon_fp"):
            # 过渡补强：老记录(本修复前建·无指纹)首次确认存活复用时补盖当前 daemon 指纹。
            # 只在【已判定可复用=确认存活】时盖 → 绝不把死壳误盖成「当前 daemon」。盖上后,
            # 下次 daemon 重启(关机重开/真重启)即能靠指纹判这会话失效——不必等它被重新 @ 才有指纹。
            _fp = wmux_session.daemon_fingerprint()
            if _fp:
                _merge_session(bot["name"], {"daemon_fp": _fp})
        return rec["workspace_id"], rec["pty"], False, rec.get("jsonl")
    if ws_present:
        # pty 还在但不可复用（daemon 重启 / 死壳）→ 关掉坏 workspace,下面全新 spawn。
        # 不 clear_session：保住 chat_id/open_id 给本条消息回传（spawn 的 _merge 只覆盖 ws/pty/jsonl/daemon_fp）。
        blog(bot["name"], f"♻️ {rec['pty']} {why} → 关掉重起")
        try:
            wmux_session.close(rec["workspace_id"])
        except Exception as exc:
            raise bridge_inbox.RetryableHandoffError('旧工作区尚未确认关闭，暂不创建第二个会话') from exc
    # 2026-09-08 机器 3050：profile 从没登录，面板开了、Claude 停在登录页，桥干等 90 秒才报未就绪。
    # spawn 前先看凭据证据：明确「没登录过」就立刻报人话，不开面板、不等 90 秒。unknown（Kimi/第三方端点）不拦。
    try:
        _login = agent_runtime.profile_login_state(
            agent_runtime.profile_spec(agent_runtime.profile_name(bot, required=True)))
    except Exception:  # noqa: BLE001 — 登录探测失败不能挡住正常启动
        _login = {"status": "unknown"}
    if _login.get("status") == "missing":
        _pname = agent_runtime.profile_name(bot, required=True)
        raise RuntimeError(
            f"账号 {_pname} 还没登录过（{_login.get('evidence')}）。请在电脑上新开一个终端，"
            f"PowerShell 里跑 `{_login['fix']['powershell'].split('   #')[0].strip()}`，"
            "走完浏览器登录、看到正常输入框后 /exit，再 @ 我一次。"
        )
    before = {str(p) for p, _ in _project_jsonls(bot)}
    cwd = current_cwd(bot)  # 沿用【当前所在目录】：/cd 过则自愈重生仍回那个目录（与账号自愈对称）·/close 清过或没 /cd 过则回名册默认
    # Permission bypass flags do not bypass either runtime's directory-trust gate.
    agent_runtime.ensure_launch_cwd_trust(bot, cwd)
    startup_bot = {**bot, "_startup_id": (pending_launch or {}).get("startup_id") or uuid.uuid4().hex}
    if agent_runtime.uses_app_server(bot):
        codex_startup.verify_recovery_contract()
    if not pending_launch:
        _prepare_worker_update(bot)
    _check_startup_cancelled(bot)
    if _invalidate_restart_resume_unlocked(bot):
        pending_launch = None  # The daemon may have restarted during a real download.
    # Codex already proved this shape: one script performs cd + worker launch,
    # and the terminal receives one short command from either default shell.
    command = (pending_launch or {}).get("command") or _worker_launcher(startup_bot, cwd)
    startup_started = time.time()
    try:
        r = wmux_session.spawn(
            f"bot-{bot['name']}", cmd=command, cwd=None, shell_init=None,
            **({"resume": pending_launch} if pending_launch else {}),
            **({'cancelled': bot['_startup_cancelled']} if bot.get('_startup_cancelled') else {}),
        )
    except wmux_session.WmuxLaunchPending as exc:
        _merge_session(bot["name"], {
            "workspace_id": exc.record["workspace_id"], "pty": exc.record.get("pty"),
            "profile": agent_runtime.profile_name(bot, required=True),
            "agent": agent_runtime.runtime_name(bot), "cwd": cwd,
            "pending_launch": {**exc.record, "startup_id": startup_bot["_startup_id"]},
            "daemon_fp": wmux_session.daemon_fingerprint(),
        })
        _check_startup_cancelled(bot)
        raise bridge_inbox.RetryableHandoffError(str(exc)) from exc
    ws, pty = r["workspace_id"], r["pty"]
    try:
        _check_startup_cancelled(bot)
        ready = _finish_worker_startup(startup_bot, ws, pty, cwd, started=startup_started)
    except bridge_inbox.StartupCancelled:
        # Leave the exact new workspace bound for /close or /new to close via
        # the normal owned-process cleanup. No business prompt was submitted.
        _merge_session(bot['name'], {'workspace_id': ws, 'pty': pty,
            'profile': agent_runtime.profile_name(bot, required=True),
            'agent': agent_runtime.runtime_name(bot), 'cwd': cwd,
            'daemon_fp': wmux_session.daemon_fingerprint(), 'pending_launch': None})
        raise
    if not ready:
        launch = {'workspace_id': ws, 'pty': pty, 'startup_id': startup_bot['_startup_id'],
                  'profile': agent_runtime.profile_name(bot, required=True),
                  'daemon_fp': wmux_session.daemon_fingerprint()}
        _merge_session(bot['name'], {**launch, 'failed_launch': launch, 'pending_launch': None,
                                     'agent': agent_runtime.runtime_name(bot), 'cwd': cwd})
        failure_type = RuntimeError
        try:
            _cleanup_failed_launch(bot, launch)
        except Exception as exc:  # noqa: BLE001
            blog(bot['name'], f'启动失败工作区保留，下一次启动先清理同一窗口：{exc}')
        else:
            record = _codex_startup_record(startup_bot)
            if (record.get("stage") == "failed" and record.get("account_route_exhausted") is True
                    and record.get("profile") == launch["profile"] and not record.get("thread_id")):
                failure_type = _CodexRouteUnavailable
            else:
                saved_failure = _load_startup_failure(bot["name"]) or {}
                if saved_failure.get("stage") == "network-proxy-unavailable":
                    raise network_route.AgentProxyUnavailable(
                        saved_failure.get("reason")
                        or f"网络/代理故障：{agent_runtime.display_name(bot)} 启动连网失败，请检查 VPN 节点后重试"
                    )
        raise failure_type(
            f"{agent_runtime.display_name(bot)} 启动未完成："
            + ((_load_startup_failure(bot["name"]) or {}).get("reason") or "未取得就绪信号") + "。"
            "失败现场已保存，请发 /screen 查看；桥没有向仍在启动的 TUI 重复塞命令。"
        )
    newj = _detect_new_jsonl(bot, before)
    jsonl = _resumable_claude_jsonl(bot, cwd) or (str(newj) if newj else None)
    _merge_session(bot["name"], {"workspace_id": ws, "pty": pty, "jsonl": jsonl,
                                 "profile": agent_runtime.profile_name(bot, required=True),
                                 "agent": agent_runtime.runtime_name(bot),
                                 "runtime_processes": (wmux_session.runtime_processes(pty, "claude")
                                                       if agent_runtime.runtime_name(bot) == "claude" else None),
                                 "daemon_fp": wmux_session.daemon_fingerprint(),  # 钉死起这会话时的 daemon 实例·下次复用前比对(变了=daemon 重启过=会话已死)
                                 "cwd": cwd, "pending_launch": None})  # 未发 launcher 的等待状态到此才结束。
    return ws, pty, True, jsonl


def stop_codex_session(bot):
    """Owner /stop cancels this turn, preserving TUI, profile and history."""
    import turn_recovery
    with bridge_injection.injection_lock(STATE_DIR, 'ensure-session', bot['name']):
        rec = load_session(bot['name']) or {}
        if rec.get('profile') != agent_runtime.profile_name(bot, required=True) or not rec.get('workspace_id'):
            raise RuntimeError('原生停止目标绑定未确认')
        with bridge_injection.injection_lock(STATE_DIR, 'tui-inject', rec['workspace_id']):
            status = bridge_activity.stop_codex_turn(STATE_DIR, bot)
            row, _ = turn_recovery.probe(sys.modules[__name__], bot)
            if row:
                turn_recovery.patch(STATE_DIR, bot['name'], row['incident'], phase='cancelled')
            return status


def ensure_session(bot, *, retry_pending=False):
    """跨进程串行地复用或创建 bot 会话，防两个外部触发器同时 spawn。"""
    with bridge_injection.injection_lock(STATE_DIR, "ensure-session", bot["name"]):
        if retry_pending:
            return _ensure_with_pending_retry_unlocked(bot)
        return _ensure_session_unlocked(bot)


def _close_session_unlocked(bot):
    """Capture old ownership before wmux can discard the parent shell."""
    agy_auto_continue.clear(STATE_DIR, bot["name"], reason="close")
    rec = load_session(bot["name"]) or {}
    is_kimi = rec.get("agent") == "kimi" or agent_runtime.runtime_name(bot) == "kimi"
    has_kimi = is_kimi or bridge_injection.lock_path(STATE_DIR, "kimi-worker", bot["name"]).exists()
    result = {"had_session": bool(rec.get("workspace_id")), "reaped_pids": []}
    if has_kimi:
        with kimi_process.KimiClose(bot["name"], STATE_DIR) as recovery:
            if rec.get("workspace_id"):
                wmux_session.close(rec["workspace_id"], force=True)
            result.update(recovery.finish(check_observer=is_kimi))
            result["had_session"] |= bool(result["reaped_pids"])
    elif rec.get("workspace_id"):
        wmux_session.close(rec["workspace_id"], force=True)
    return result


def close_session_runtime(bot):
    """End native continuity for an explicit account/directory/handoff change.

    A normal bridge restart does not call this function: it must retain the
    thread pointer. Explicit changes instead keep history and routing, but must
    not let the next worker resume the previous profile or directory.
    """
    with bridge_injection.injection_lock(STATE_DIR, "ensure-session", bot["name"]):
        return _close_session_runtime_unlocked(bot)


def _close_session_runtime_unlocked(bot):
    """Same lifecycle transaction when the caller already holds ensure-session."""
    result = _close_session_unlocked(bot)
    # Failed close retains identity; routing/profile/cwd/history are preserved.
    clear_codex_thread(bot["name"])
    _merge_session(bot["name"], {"workspace_id": None, "pty": None, "jsonl": None,
                                 "daemon_fp": None, "pending_launch": None,
                                 "runtime_processes": None})
    return result


def _wait_codex_route(bot, proxy):
    progress = bot.get("_update_progress")
    if progress:
        progress({"status": "account_route_wait", "seconds": CODEX_ROUTE_WAIT_SEC})
    deadline = time.monotonic() + CODEX_ROUTE_WAIT_SEC
    consecutive = 0
    while time.monotonic() < deadline:
        _check_startup_cancelled(bot)
        result = network_route.probe_route(
            "https://chatgpt.com/cdn-cgi/trace", "proxy", proxy,
            timeout=min(3, max(.1, deadline - time.monotonic())), sample_bytes=1)
        _check_startup_cancelled(bot)
        consecutive = consecutive + 1 if result.ok else 0
        if consecutive == 2:
            return time.monotonic() <= deadline
        pause_until = min(deadline, time.monotonic() + (2 if consecutive else 10))
        while (remaining := pause_until - time.monotonic()) > 0:
            time.sleep(min(1, remaining))
            _check_startup_cancelled(bot)
    return False


PENDING_LAUNCH_RETRY_BACKOFF = (1.5, 3.0, 4.0, 5.0)
PENDING_LAUNCH_RECREATE_AFTER = 2


def _summarize_pending_launch_reason(exc):
    text = str(exc or "").strip()
    if "Autonomy" in text:
        if "端口" in text or "powershell" in text.lower() or "超时" in text:
            return "Autonomy 端口探测超时"
        if "0 个" in text:
            return "Wmux 设置窗口暂未就绪"
        if "未唯一就绪" in text:
            return "Wmux 设置窗口尚未唯一就绪"
        return "Autonomy 设置暂未就绪"
    if "等待终端 pty" in text:
        return "终端窗口暂未就绪"
    if "shell 未就绪" in text:
        return "终端 Shell 暂未就绪"
    if "旧工作区尚未确认关闭" in text:
        return "旧工作区关闭确认中"
    return text[:80] or "启动准备暂未就绪"


def _pending_launch_retryable(exc):
    if isinstance(exc, bridge_inbox.StartupCancelled):
        return False
    text = str(exc or "")
    non_retryable = (
        "缺少原生 deck.mode",
        "Wmux Autonomy 开启未取得设置回执",
        "invalid workspace id",
        "待启动工作区的账号已变化",
    )
    return not any(mark in text for mark in non_retryable)


def _sleep_with_cancel(bot, seconds):
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        _check_startup_cancelled(bot)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.25, remaining))


def _safe_close_unlaunched_pending_workspace(bot, expected_startup_id):
    if not expected_startup_id:
        return False
    name = bot["name"]
    rec = load_session(name) or {}
    pending = rec.get("pending_launch")
    if not isinstance(pending, dict):
        return False
    ws_id = pending.get("workspace_id")
    if not ws_id or pending.get("startup_id") != expected_startup_id:
        return False
    try:
        expected_profile = agent_runtime.profile_name(bot, required=True)
    except Exception:
        return False
    if rec.get("profile") and rec.get("profile") != expected_profile:
        return False
    cur_fp = wmux_session.daemon_fingerprint()
    if rec.get("daemon_fp") and cur_fp and rec.get("daemon_fp") != cur_fp:
        return False
    ws = wmux_session._ws(ws_id)
    if ws is not None:
        try:
            wmux_session.close(ws_id)
        except Exception:
            ptys = list(ws.get("ptyIds") or [])
            if ptys and not all(wmux_session.shell_tree_idle(p) for p in ptys):
                return False
            try:
                wmux_session.close(ws_id, force=True)
            except Exception:
                return False
    _merge_session(name, {
        "workspace_id": None,
        "pty": None,
        "pending_launch": None,
        "runtime_processes": None,
    })
    return True


def _ensure_with_pending_retry_unlocked(bot):
    name = bot["name"]
    progress = bot.get("_update_progress")
    backoff = PENDING_LAUNCH_RETRY_BACKOFF
    max_retries = len(backoff)
    last_exc = None
    for attempt in range(max_retries + 1):
        _check_startup_cancelled(bot)
        try:
            return _ensure_session_unlocked(bot)
        except bridge_inbox.StartupCancelled:
            raise
        except bridge_inbox.RetryableHandoffError as exc:
            last_exc = exc
            if not _pending_launch_retryable(exc):
                raise
            rec = load_session(name) or {}
            pending = rec.get("pending_launch") if isinstance(rec.get("pending_launch"), dict) else {}
            startup_id = pending.get("startup_id")
            reason = _summarize_pending_launch_reason(exc)
            if attempt >= max_retries:
                cleaned = _safe_close_unlaunched_pending_workspace(bot, startup_id)
                tail = "已清理未启动的空工作区" if cleaned else "空工作区仍保留待后续复用或关闭"
                raise RuntimeError(
                    f"自动重试 {max_retries} 次后仍未就绪（{reason}），{tail}"
                ) from exc
            recreate = False
            if startup_id and attempt == PENDING_LAUNCH_RECREATE_AFTER:
                recreate = _safe_close_unlaunched_pending_workspace(bot, startup_id)
                if not recreate:
                    raise RuntimeError(
                        f"自动重试第 {attempt + 1} 次前无法确认关闭空工作区，已停止重试（{reason}）"
                    ) from exc
            blog(
                name,
                f"🔁 启动等待自动重试 {attempt + 1}/{max_retries}：{reason}"
                + ("（已清理空工作区重建）" if recreate else "（保留同一工作区）"),
            )
            if progress:
                progress({
                    "status": "launch_retry",
                    "attempt": attempt + 1,
                    "max_attempts": max_retries,
                    "reason": reason,
                    "recreate": recreate,
                })
            _sleep_with_cancel(bot, backoff[attempt])
            after_sleep = load_session(name) or {}
            if after_sleep.get("pty") and not after_sleep.get("pending_launch"):
                raise RuntimeError("重试等待期间会话已被其他流程接管，已停止重复启动") from exc
            if (after_sleep.get("profile")
                    and after_sleep.get("profile") != agent_runtime.profile_name(bot, required=True)):
                raise RuntimeError("重试等待期间账号已变化，已停止重复启动") from exc
    raise last_exc


def ensure_session_with_retry(bot):
    return ensure_session(bot, retry_pending=True)


def _new_session_unlocked(bot):
    try:
        return _ensure_with_pending_retry_unlocked(bot)
    except _CodexRouteUnavailable as exc:
        proxy = network_route.proxy_url()
        if not proxy or not network_route._is_loopback_proxy(proxy):
            raise
        name = bot["name"]
        before = load_session(name) or {}
        if not before.get("startup_id") or not before.get("daemon_fp"):
            raise
        blog(name, "Codex 工作区路由查询失败，正在通过原代理检查 ChatGPT 连通性")
        if not _wait_codex_route(bot, proxy):
            raise RuntimeError(f"原代理访问 ChatGPT 未稳定恢复，已停止自动新建。{exc}") from exc
        current = load_session(name) or {}
        if (current.get("startup_id") != before["startup_id"]
                or current.get("daemon_fp") != wmux_session.daemon_fingerprint()
                or current.get("daemon_fp") != before["daemon_fp"]
                or current.get("profile") != agent_runtime.profile_name(bot, required=True)
                or any(current.get(k) for k in ("pty", "workspace_id", "pending_launch", "failed_launch"))
                or codex_startup.state_path(STATE_DIR, name, "thread").exists()):
            raise
        _check_startup_cancelled(bot)
        blog(name, "ChatGPT 连续两次连通，重新启动一次 Codex 空会话")
        return _ensure_with_pending_retry_unlocked(bot)


def replace_session(bot, defaults, *, create=False):
    """/close and /new are one transaction with external session creators."""
    with bridge_injection.injection_lock(STATE_DIR, "ensure-session", bot["name"]):
        result = _close_session_unlocked(bot)
        # Never erase the identity needed to retry a failed close.
        clear_session(bot["name"])
        clear_codex_thread(bot["name"])
        agent_runtime.reset_account(bot, defaults)
        if create:
            session_work.clear(bot["name"], STATE_DIR)
            result["session"] = _new_session_unlocked(bot)
        return result


_AGY_PROMPT_RE = re.compile(r"(?m)^─{4,}[ \t]*(?:\r?\n─+[ \t]*)*\r?\n[ \t]*>(?:[ \t]|$)")
_AGY_DIVIDER_RE = re.compile(r"(?m)^─{4,}[ \t]*(?:\r?\n─+[ \t]*)*$")
_AGY_EMPTY_PLACEHOLDER_RE = agent_runtime._AGY_IDLE_PLACEHOLDER_RE
_AGY_FEEDBACK_SURVEY_RE = re.compile(
    r"(?:\[1\]\s*Good[^\r\n]*\[0\]\s*Skip|"
    r"How(?:'s|\s+is)\s+the\s+CLI\s+experience\s+so\s+far\?|"
    r"How\s+was\s+this\s+response\?)",
    re.IGNORECASE,
)
_AGY_TURN_BODY_AFTER_DIVIDER_RE = re.compile(
    r"(?m)^\s*(?:[○●▸]\s+(?:Thought|Ran|Explored|Edited)\b|⚠\s+)",
)


def _agy_feedback_survey_active(screen):
    if not screen:
        return False
    lines = [ln for ln in screen.splitlines() if ln.strip()]
    tail_block = "\n".join(lines[-12:])
    match = None
    for m in _AGY_FEEDBACK_SURVEY_RE.finditer(tail_block):
        match = m
    if not match:
        return False
    after = tail_block[match.end():]
    live_prompt = _AGY_PROMPT_RE.search(after)
    if live_prompt and _AGY_DIVIDER_RE.search(after[live_prompt.end():]):
        return False
    return True


def _agy_composer_draft(screen):
    if not screen:
        return None
    if _agy_feedback_survey_active(screen):
        return None
    starts = list(_AGY_PROMPT_RE.finditer(screen))
    if not starts:
        return None
    tail = screen[starts[-1].end():]
    end_match = _AGY_DIVIDER_RE.search(tail)
    if not end_match:
        return None
    after_divider = tail[end_match.end():]
    if _AGY_TURN_BODY_AFTER_DIVIDER_RE.search(after_divider):
        return None
    return tail[:end_match.start()].strip()


def _agy_surface_diagnosis(screen):
    if _agy_feedback_survey_active(screen):
        return False, "feedback_survey"
    draft = _agy_composer_draft(screen)
    collapsed = re.sub(r"\s+", " ", draft).strip() if draft else draft
    if collapsed == "" or bool(collapsed and agent_runtime._AGY_IDLE_PLACEHOLDER_RE.fullmatch(collapsed)):
        return True, "empty"
    if draft is None:
        non_empty = [ln.strip() for ln in (screen or "").splitlines() if ln.strip()]
        tail_line = non_empty[-1][:60] if non_empty else "空屏"
        return False, f"未识别到输入框边界（末行：{tail_line}）"
    snippet = re.sub(r"\s+", " ", draft)[:40]
    return False, f"已有未提交草稿（前40字：{snippet}）"


def _agy_empty_composer(screen):
    empty, _reason = _agy_surface_diagnosis(screen)
    return empty


def _agy_composer_matches_prompt(screen, prompt):
    draft = _agy_composer_draft(screen)
    if not draft or not prompt:
        return False
    if "".join(draft.split()) == "".join(str(prompt).split()):
        return True
    folded = re.fullmatch(r"\[Pasted text #\d+ \+(\d+) lines\]", draft.strip())
    if folded:
        expected_lines = len(str(prompt).replace("\r\n", "\n").split("\n"))
        return abs(int(folded.group(1)) - expected_lines) <= 1
    return False


def _close_bracketed_paste(pty, workspace_id, allow):
    try:
        wmux("rpc", "input.send", json.dumps({
            "text": "\x1b[201~", "raw": True, "ptyId": pty, "workspaceId": workspace_id,
        }), *allow)
    except (RuntimeError, subprocess.TimeoutExpired):
        pass


def _saved_prompt_for_inbox_row(inbox, row):
    if not row or not row.get("digest"):
        return ""
    expected_digest = row["digest"]
    candidates = []
    if row.get("submitted_prompt"):
        candidates.append(row["submitted_prompt"])
    if row.get("handoff"):
        try:
            saved_prompt = json.loads(row["handoff"]).get("prompt") or ""
            if saved_prompt:
                candidates.append(saved_prompt)
        except ValueError:
            pass
    last_prompt = inbox.last_prompt()
    if last_prompt:
        candidates.append(last_prompt)
    for text in candidates:
        if bridge_inbox.prompt_digest(text) == expected_digest:
            return text
    return ""


def _recover_stuck_agy_uncertain_prompt(pty, workspace_id, runtime_bot, screen):
    if not runtime_bot or agent_runtime.runtime_name(runtime_bot) != "agy":
        return None
    bot_name = runtime_bot.get("name")
    if not bot_name:
        return None
    if bridge_activity.read_activity(STATE_DIR, runtime_bot).get("state") != "idle":
        return None
    draft = _agy_composer_draft(screen)
    if not draft:
        return None
    collapsed = re.sub(r"\s+", " ", draft).strip()
    compact_draft = "".join(draft.split())
    try:
        inbox = bridge_inbox.Inbox(STATE_DIR, bot_name)
    except Exception:
        return None
    candidates = []
    seen_ids = set()
    envelopes = re.findall(r"\[飞书 [^\]\r\n]*\]", collapsed)
    if envelopes:
        fields = dict(re.findall(r"(?:^|\s)(to|mid|route)=([^\]\s]+)", envelopes[-1]))
        if fields.get("to") == bot_name and fields.get("route") in {"p2a", "p2a-ext", "a2a"} and fields.get("mid"):
            try:
                direct = inbox.get(fields["mid"])
            except Exception:
                direct = None
            if direct and direct.get("state") in {"submitting", "uncertain"} and direct.get("digest"):
                candidates.append(direct)
                seen_ids.add(direct["id"])
    try:
        recent = inbox.latest_uncertain_submissions(limit=3)
    except Exception:
        recent = []
    for row in recent:
        if row.get("id") and row["id"] not in seen_ids:
            candidates.append(row)
            seen_ids.add(row["id"])
    if not candidates:
        return None
    allow = ["--allow-ws", workspace_id]
    for row in candidates:
        expected_digest = row["digest"]
        saved_prompt = _saved_prompt_for_inbox_row(inbox, row)
        compact_saved = "".join(saved_prompt.split()) if saved_prompt else ""
        matched = (
            bridge_inbox.prompt_digest(draft) == expected_digest
            or bridge_inbox.prompt_digest(collapsed) == expected_digest
            or bool(compact_saved and compact_draft == compact_saved)
        )
        if not matched:
            continue
        _close_bracketed_paste(pty, workspace_id, allow)
        time.sleep(0.2)
        for i in range(INJECT_VERIFY_TRIES):
            wmux("enter", pty, *allow)
            time.sleep(INJECT_VERIFY_FIRST if i == 0 else INJECT_VERIFY_POLL)
            try:
                after = read_screen(pty, None)
            except RuntimeError:
                after = ""
            if _agy_empty_composer(after):
                blog(bot_name, f"🔧 已自动提交输入框中滞留的未提交桥消息 mid={row['id']}")
                return row["id"], "submitted"
        return None
    if len(compact_draft) < 24:
        return None
    for row in candidates:
        saved_prompt = _saved_prompt_for_inbox_row(inbox, row)
        compact_saved = "".join(saved_prompt.split()) if saved_prompt else ""
        if not compact_saved:
            continue
        is_truncated = compact_saved.startswith(compact_draft) and compact_draft != compact_saved
        is_cr_paste_polluted = compact_draft == compact_saved + "--cr-paste"
        if not (is_truncated or is_cr_paste_polluted):
            continue
        _close_bracketed_paste(pty, workspace_id, allow)
        time.sleep(0.15)
        cleared = False
        for key in ("ctrl+c", "esc"):
            try:
                wmux("key", pty, key, *allow)
            except (RuntimeError, subprocess.TimeoutExpired):
                continue
            time.sleep(0.3)
            try:
                after = read_screen(pty, None)
            except RuntimeError:
                after = ""
            if _agy_empty_composer(after):
                cleared = True
                break
        if cleared:
            requeued = inbox.requeue_cleared_uncertain(row["id"], "已清除滞留未提交残缺桥草稿并重新排队")
            blog(
                bot_name,
                f"🔧 已清除输入框中滞留的未提交残缺桥草稿 mid={row['id']}（{'已重新入队' if requeued else '已释放输入面'}）",
            )
            return row["id"], "cleared"
        return None
    return None


def _format_surface_unavailable_alert(bname, attempts, err_text, *, idle_wedged=False):
    diag_line = (
        "- 诊断：底层会话已空闲，但 wmux 终端屏面持续无法识别输入框边界（疑似 wmux 渲染缓冲卡滞或 TUI 停留在非输入层）。\n"
        if idle_wedged else ""
    )
    disposal_line = (
        "- 处置：可发 `/screen` 查看现场；若确认无进行中任务，发 `/close` 后 `/new` 重建该面板即可恢复。"
        if idle_wedged else
        "- 处置：可发 `/screen` 查看现场或在终端处理后自动续投。"
    )
    return (
        f"⚠️ **[{bname}] 终端输入框持续不可注入（第 {attempts} 次重试）**\n\n"
        f"- 原因：{err_text}\n"
        f"{diag_line}"
        "- 状态：原消息已保存在收件队列，零丢失并将继续自动重试。\n"
        f"{disposal_line}"
    )


def _composer_holds_paste(screen, marker):
    """读屏判「我注入的内容还卡在输入框(composer)里没提交吗」（§2.12b 闭环校验用）。
    composer = 屏幕【最后一个 Claude `❯`、Codex `›`、Kimi `│ >` 或 Antigravity `────\\n>` 之后】的内容。
    卡住信号（2026-07-16 真机亲验 Claude Code v2.1.211）：
      · 长消息折叠 → 含 `[Pasted text` / `[Pasted Content `
      · 短消息内联 → 含 marker 尾段（每条 marker 末尾都是信封 `… route=…]`·唯一好认）
    读不到提示符 / 空屏 → 返回 False（不据此误判卡住·交给 settle + 重按上限兜底·绝不空转）。"""
    if not screen:
        return False
    codex_prompts = list(re.finditer(r"(?m)^[ \t│║┃]*›(?:\s|$)", screen))
    agy_prompts = list(_AGY_PROMPT_RE.finditer(screen))
    agy_idx = screen.find(">", agy_prompts[-1].start()) if agy_prompts else -1
    idx = max(screen.rfind("❯"), screen.rfind("│ >"),
              screen.find("›", codex_prompts[-1].start()) if codex_prompts else -1,
              agy_idx)
    if idx >= 0 and screen.startswith("│ >", idx):
        idx += 2
    if idx < 0:
        return False
    tail = screen[idx + 1:]
    if "[Pasted text" in tail or "[Pasted Content " in tail:
        return True
    sig = marker[-24:].strip()
    if not sig:
        return False
    if sig in tail:
        return True
    sig_compact = re.sub(r"\s+", "", sig)
    return bool(sig_compact and sig_compact in re.sub(r"\s+", "", tail))


_SPINNER_CHARS = "✻✽✶✳✴✵✷✢✣✤✥⧗"


def _busy_or_queued(screen):
    """会话【正在生成(忙)】或消息【已进排队队列】= 注入已被接受·不是「卡输入框没提交」。
    给 _inject 校验区分「排队(正常·忙时你发的消息 Claude Code 会排队等这轮干完)」vs「卡死(空闲却没提交)」。
    信号(2026-07-20 真机实证 zz-busy-test)：
      ① 排队指示 `queued messages` / `Press up to edit`（明确「已接受·排队中」）；
      ② 生成中状态行：spinner 字符（✻✽✶…）或 `(Ns ·` 耗时锚（如 `✶ Ideating… (47s · ↓ 1.1k tokens)`）。
    读不到 / 空屏 → False（不据此误判·交给原 6 次重按 + 喊人兜底·绝不漏报真卡死）。"""
    if not screen:
        return False
    if "queued messages" in screen or "Press up to edit" in screen:
        return True
    if any(c in screen for c in _SPINNER_CHARS):
        return True
    return bool(re.search(r"\(\s*\d+s\s*·", screen))   # 生成中状态行的耗时锚 `(47s ·`


def _kimi_active_turn(runtime_bot):
    return bool(
        runtime_bot
        and agent_runtime.runtime_name(runtime_bot) == "kimi"
        and bridge_activity.read_activity(STATE_DIR, runtime_bot).get("state") == "active"
    )


_ACTIVE_SCREEN_SPINNER_RE = re.compile(r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]|esc\s+to\s+(?:cancel|interrupt)", re.I)


def _composer_screen_busy(screen):
    if not screen:
        return False
    return _busy_or_queued(screen) or bool(_ACTIVE_SCREEN_SPINNER_RE.search(screen))


def _ensure_clean_composer_before_paste(
    pty,
    workspace_id,
    runtime_bot,
    *,
    runtime,
    screen,
    draft,
    agy_draft_fn=None,
    agy_empty_fn=None,
    codex_draft_fn=None,
    codex_empty_fn=None,
):
    bot_name = runtime_bot.get("name") if isinstance(runtime_bot, dict) else ""
    kind, reason = composer_draft_guard.classify_composer_draft(draft, bot_name=bot_name or None)
    snippet = re.sub(r"\s+", " ", draft)[:40]
    if kind == "bridge":
        raise bridge_inbox.InputSurfaceUnavailable(
            f"输入框已有受保护的桥／A2A 未提交草稿；本次零写入（原因：{reason} · 前40字：{snippet}）"
        )

    def _is_idle(scr):
        if _composer_screen_busy(scr):
            return False
        if not runtime_bot:
            return False
        try:
            state = bridge_activity.read_activity(STATE_DIR, runtime_bot).get("state")
        except Exception:
            state = "unknown"
        if state == "idle":
            return True
        if state in {"active", "waiting"}:
            return False
        return runtime in {"agy", "claude"} and "? for shortcuts" in (scr or "")

    cleared, method, _after_screen = composer_draft_guard.clear_owner_composer_draft(
        runtime=runtime,
        pty=pty,
        workspace_id=workspace_id,
        initial_screen=screen,
        initial_draft=draft,
        wmux_fn=wmux,
        read_screen_fn=read_screen,
        sleep_fn=time.sleep,
        is_idle_fn=_is_idle,
        agy_draft_fn=agy_draft_fn,
        agy_empty_fn=agy_empty_fn,
        codex_draft_fn=codex_draft_fn,
        codex_empty_fn=codex_empty_fn,
        bot_name=bot_name or None,
    )
    if cleared:
        composer_draft_guard.record_cleared_draft_audit(
            STATE_DIR,
            bot_name,
            runtime=runtime,
            draft=draft,
            method=method,
            reason=reason,
        )
        if bot_name:
            blog(bot_name, f"🧹 已自动清空终端主人未提交草稿（{runtime} · 方式={method} · 原文={draft!r}），立即继续注入队列消息")
        return True
    raise bridge_inbox.InputSurfaceUnavailable(
        f"输入框已有未提交草稿且自动清空未确认变空；本次零写入（方式：{method} · 前40字：{snippet}）"
    )


def _inject_unlocked(pty, workspace_id, marker, *, runtime_bot=None, require_native_receipt=False, on_submitted=None):
    """把带标记的消息 paste 进 bot 会话并【确认真提交】（同步 · 给 to_thread 用）。返回 True=已提交 / False=重按上限仍卡。

    三层保证（§2.12b · 2026-07-16 根治「回车被吞·消息卡输入框」）：
      ① 线性分档 settle：paste 后按字数/块数伸缩等待（短消息 ~0.3s·长文本按需），取代旧固定 sleep(0.3) 盲赌。
      ② 回车后闭环校验：读屏看输入框还卡着我的内容没 → 卡就重按 enter，最多 INJECT_VERIFY_TRIES 次直到框空。
      ③ N 次仍卡 → 返回 False（调用方 DM 喊主人·绝不静默）。
    paste 仍走限速分块 bracketed-paste（CC 输入框有吞吐上限·裸 send 会丢字截断·2026-06-28 实证）；marker 不含 TAB（上游已拦）。
    Kimi 活跃回合直接按 Ctrl+S（增强键盘 CSI-u \\x1b[115;5u）steer，不先 Enter 入队；其他状态与平台保持原 Enter 行为。
    Kimi 以 Wire turn.prompt/turn.steer 或已清空的 composer 确认提交；活跃时不以忙屏幕代替回执、不重复提交。
    require_native_receipt 用于崩溃恢复：没有本次 Wire 回执时，空 composer 也不能冒充提交成功。"""
    allow = ["--allow-ws", workspace_id]
    rt_name = agent_runtime.runtime_name(runtime_bot) if runtime_bot else ""
    is_kimi = rt_name == "kimi"
    is_agy = rt_name == "agy"
    is_claude = rt_name == "claude"
    steer_kimi = _kimi_active_turn(runtime_bot)
    win32_input = os.name == "nt" and rt_name == "codex"
    cr_paste = os.name == "nt" and rt_name in ("agy", "kimi")
    is_codex = bool(runtime_bot and agent_runtime.uses_app_server(runtime_bot))
    if is_codex:
        import cron_delivery
        try:
            screen = read_screen(pty, None)
        except RuntimeError as exc:
            raise bridge_inbox.InputSurfaceUnavailable('输入框无法读取；本次零写入') from exc
        if not cron_delivery.empty_composer(screen):
            codex_draft = cron_delivery._draft(screen)
            if not codex_draft:
                raise bridge_inbox.InputSurfaceUnavailable('输入框不是可核实的空稿；本次零写入')
            _ensure_clean_composer_before_paste(
                pty,
                workspace_id,
                runtime_bot,
                runtime="codex",
                screen=screen,
                draft=codex_draft,
                codex_draft_fn=cron_delivery._draft,
                codex_empty_fn=cron_delivery.empty_composer,
            )
    elif is_agy:
        try:
            screen = read_screen(pty, None)
        except RuntimeError as exc:
            raise bridge_inbox.InputSurfaceUnavailable('输入框无法读取；本次零写入') from exc
        empty, diag = _agy_surface_diagnosis(screen)
        if not empty and diag == "feedback_survey":
            wmux("send", pty, "0", *allow)
            time.sleep(0.4)
            try:
                screen = read_screen(pty, None)
            except RuntimeError as exc:
                raise bridge_inbox.InputSurfaceUnavailable('输入框无法读取；本次零写入') from exc
            empty, diag = _agy_surface_diagnosis(screen)
        if not empty:
            recovered = _recover_stuck_agy_uncertain_prompt(pty, workspace_id, runtime_bot, screen)
            if recovered:
                recovered_mid, action = recovered if isinstance(recovered, tuple) else (recovered, "submitted")
                notice = (
                    f'已清除粘贴超时残留的未提交残缺桥草稿 {recovered_mid}，等待重新投递'
                    if action == "cleared" else
                    f'已自动提交滞留的未提交桥消息 {recovered_mid}，等待其接手后再投递本条'
                )
                raise bridge_inbox.InputSurfaceUnavailable(notice)
            agy_draft = _agy_composer_draft(screen)
            if agy_draft and diag != "feedback_survey":
                _ensure_clean_composer_before_paste(
                    pty,
                    workspace_id,
                    runtime_bot,
                    runtime="agy",
                    screen=screen,
                    draft=agy_draft,
                    agy_draft_fn=_agy_composer_draft,
                    agy_empty_fn=_agy_empty_composer,
                )
            else:
                detail = "AGY 评分条遮挡输入框且自动 Skip 后仍未恢复" if diag == "feedback_survey" else diag
                raise bridge_inbox.InputSurfaceUnavailable(
                    f'输入框已有未提交草稿或画面未就绪；本次零写入（{detail}）'
                )
    elif is_claude or is_kimi:
        try:
            screen = read_screen(pty, None)
        except RuntimeError:
            screen = ""
        if screen:
            pre_draft = composer_draft_guard.extract_composer_draft(rt_name, screen)
            if pre_draft:
                _ensure_clean_composer_before_paste(
                    pty,
                    workspace_id,
                    runtime_bot,
                    runtime=rt_name,
                    screen=screen,
                    draft=pre_draft,
                )
    paste_flags = ["--win32-input"] if win32_input else (["--cr-paste"] if cr_paste else [])
    try:
        wmux("paste", pty, marker, *allow, *paste_flags)
    except subprocess.TimeoutExpired:
        if not is_agy:
            raise
        try:
            landed = _agy_composer_matches_prompt(read_screen(pty, None), marker)
        except (RuntimeError, subprocess.TimeoutExpired):
            landed = False
        if not landed:
            raise
        _close_bracketed_paste(pty, workspace_id, allow)
    # ① 线性分档 settle（块数 = 字数÷100·向上取整）
    chunks = max(1, -(-len(marker) // 100))
    time.sleep(min(INJECT_SETTLE_CAP, INJECT_SETTLE_BASE + INJECT_SETTLE_PER_CHUNK * chunks))
    if is_codex:
        deadline = time.monotonic() + (min(90, max(30, 15 + len(marker) // 500)) if win32_input and len(marker) > 1000 else 3)
        while True:
            screen = read_screen(pty, None)
            if cron_delivery.initial_paste_visible(screen, marker):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('输入框尚未显示本次原稿，已保留消息等待核对')
            time.sleep(0.25)
        state = bridge_activity.read_activity(STATE_DIR, runtime_bot).get('state')
        screen = read_screen(pty, None)
        if (state not in {'idle', 'active'} or cron_delivery.is_compacting(screen)
                or not cron_delivery.initial_paste_visible(screen, marker)):
            raise RuntimeError('会话或草稿正在变化，原稿已保留')
        wmux("enter", pty, *allow)
        if on_submitted:
            on_submitted()
        return True
    if steer_kimi:
        wmux("send", pty, "\x1b[115;5u", *allow)
    else:
        wmux("enter", pty, *allow)
    # ②③ 回车后闭环校验：读屏确认输入框真空了(=已提交)·没提交就重按（第一次早读·省常态短消息延迟）
    tries = 15 if is_kimi else INJECT_VERIFY_TRIES
    for i in range(tries):
        time.sleep(INJECT_VERIFY_FIRST if i == 0 else INJECT_VERIFY_POLL)
        if is_kimi and bridge_activity.kimi_prompt_submitted(STATE_DIR, runtime_bot, marker):
            return True
        try:
            scr = read_screen(pty, 30 if is_agy else 10)
        except RuntimeError:
            scr = ""
        holds = _composer_holds_paste(scr, marker)
        if require_native_receipt:
            if is_kimi and bridge_activity.read_activity(STATE_DIR, runtime_bot).get("state") == "active":
                continue
            if holds:
                wmux("enter", pty, *allow)
            continue
        if is_kimi:
            if not holds:
                return True                      # steer 已离开 composer；长工具后的 Wire 可延迟
            if bridge_activity.read_activity(STATE_DIR, runtime_bot).get("state") == "active":
                continue                         # active 残稿不以忙屏幕冒充成功，也不 Enter 入队
            wmux("enter", pty, *allow)           # 仅 idle 卡住的初始 Enter 可有界重试
            continue
        if not holds:
            return True                          # 输入框已空 = 提交成功
        if _busy_or_queued(scr):                 # Claude/Codex 忙时排队已被接受，别重复 Enter
            return True
        wmux("enter", pty, *allow)               # 空闲却卡着 = 上次回车被吞 → 再按（顺序处理·空框重按无害·无双提交）
    return False                                 # 空闲且重按 INJECT_VERIFY_TRIES 次仍卡 = 真没提交 → 调用方喊人


def _inject(pty, workspace_id, marker, *, idle_bot=None, runtime_bot=None, require_native_receipt=False, on_submitted=None):
    """跨进程串行 TUI paste/submit，防桥消息、cron、watchdog 与监督回调互相穿插。"""
    with bridge_injection.injection_lock(STATE_DIR, "tui-inject", workspace_id):
        if idle_bot and bridge_activity.read_activity(STATE_DIR, idle_bot).get("state") != "idle":
            raise RuntimeError("会话已不空闲；一次性 effort 任务未注入，请等当前回合结束后重发")
        return _inject_unlocked(pty, workspace_id, marker, runtime_bot=runtime_bot,
                                require_native_receipt=require_native_receipt, on_submitted=on_submitted)


def _stop_clear_composer(pty, workspace_id, marker):
    """/stop 打断后：把「退回输入框的那条被打断消息」清掉。有界轮询·复用 §2.12b 的 `_composer_holds_paste`
    检测（`rfind("❯")`·rendering-robust·不像旧 `_composer_draft` 只认行首 ❯ 会漏「❯ 黏在 ─── 行尾」的渲染）。
    marker = pending 记的被打断消息原文（空 = 没有待清内容）。返回：
      'cleared'  见过残留、清掉了。
      'empty'    整个窗口没见残留 = 消息没退回框（已提交/本就空）。
      'residual' 清了仍在·顽固 → 诚实喊人去终端看。
    安全：只在【读到残留】那一下补【单】ctrl+c（实测单发永不退会话·退出需快速连按）；轮询间隔天然给足 ctrl+c 间距。
    取代旧「固定 sleep(0.8) 读一次」的时机竞态（慢会话消息晚退回 → 那次读到空 → 漏清·2026-07-18 主人实证 + 真机复验）。"""
    if not marker:
        return "empty"
    allow = ["--allow-ws", workspace_id]
    saw = False
    for i in range(STOP_CLEAR_TRIES):
        time.sleep(STOP_CLEAR_POLL)
        try:
            scr = read_screen(pty, 10)
        except RuntimeError:
            scr = ""
        if _composer_holds_paste(scr, marker):   # 残留还卡在 composer → 补单 ctrl+c 清（下一轮确认清没清）
            saw = True
            wmux("key", pty, "ctrl+c", *allow)
        elif saw:
            return "cleared"                      # 之前见过残留、现在没了 = 清掉了
    if not saw:
        return "empty"                            # 整窗没见残留 = 消息没退回框
    try:
        scr = read_screen(pty, 10)                # 窗口末再读一次定夺（末轮刚补的 ctrl+c 生效没）
    except RuntimeError:
        scr = ""
    return "residual" if _composer_holds_paste(scr, marker) else "cleared"


def _pending_reinject_blocked(ad, bname, pty):
    """『投递保证』判 stuck 后·重投前的【结构闸】= 防误报核心。返回 (blocked, reason)：blocked=True 就别重投。
    「outbox 零活动 + 超时」≠「真撞 compact 被吃」——长思考开场 / 纯文字回答 / 等你答题 都零 outbox 却在跑
    （用户最烦的误报：「明明还在 run 却说撞 compact·已重投」·2026-06-18/19 实证）。两道结构信号确认真没在处理：
      ① picker 待答(bridge-picker 在) = 正常暂停等你回答 → 不重投（根本不是卡）。
      ② wmux agentStatus != 'idle'(waiting/working) = 会话还活着在跑 → 是在想不是卡 → 不重投
         （实证 2026-06-19：活跃 turn 全程 'waiting'·哪怕长思考 115s 也不翻 idle；只有真回到空闲提示符
         /死壳才 'idle'）。读不到 agentStatus → 不据此 block（退原逻辑·不漏报真卡）。
    只有 picker 无【且】agentStatus=='idle'/读不到 → 才算真撞 compact·放行重投。给 to_thread 用(同步)。"""
    if bridge_outbox.picker_load(ad, bname) is not None:
        return True, "picker 待答(暂停等回答)"
    ast = wmux_session.pty_agent_status(pty) if pty else None
    if ast is not None and ast != "idle":
        return True, f"agentStatus={ast}(还活着在跑·多半长思考开场)"
    return False, ""


_PICKER_CONFIRM_MARKS = ("Submit answers", "Ready to submit")   # 多问提交【确认屏】特有标记(新问题屏无)


def _drive_picker(pty, workspace_id, answers, picker):
    """会话停在交互 picker → 按结构化答案驱动按键 + **闭环校验提交**（ARCH-101 §2.10 D 实测键序）。
    answers 与 questions 同序·每项 {'nums':[N,...], 'text':str|None}：
      单选普通项 → 送数字键（按编号直选·自动进下一问）；单选自由文本 → 送数字高亮 → 送字（行内）→ enter 提交该问；
      多选 → 逐个数字 toggle（按编号开关·不前进）→ Tab 进下一问/Submit。
    末尾 enter 命中「Submit answers」（单问=直接提交·无确认屏）。

    **闭环校验（2026-06-19 F2 根治生产偶发丢键/渲染竞态卡 Submit）**：发完末 enter 后读屏——多问会停在
    「Review your answers / ❯ 1. Submit answers」确认屏，偶发丢键时那一 enter 没生效就一直卡这（用户实证
    「卡 Submit answers 自己去点」）。→ 只要屏上还有确认屏标记(`Submit answers`/`Ready to submit`·新问题屏
    没有·不误触)就**重按 enter**(至多 6 次)直到它消失。返回 **True=已校验提交(确认屏消失/单问无确认屏)** ·
    **False=重按多次仍卡确认屏(真没提交)** → 调用方据此【诚实】告知·不再谎报「已提交」(根治 issue②c)。"""
    allow = ["--allow-ws", workspace_id]
    qs = (picker or {}).get("questions") or []
    try:
        for i, a in enumerate(answers or []):
            multi = qs[i].get("multiSelect") if i < len(qs) else False
            nums = a.get("nums") or ([a["num"]] if "num" in a else [])
            txt = a.get("text")
            if multi:                                      # 多选：逐个数字 toggle（按编号开关·不前进）→ Tab 进下一问/Submit
                for num in nums:
                    wmux("send", pty, str(int(num)), *allow)
                    time.sleep(0.4)
                wmux("key", pty, "tab", *allow)
                time.sleep(0.4)
            else:                                          # 单选：送数字按编号直选（普通项选+自动进下一问 / 自由项高亮）
                wmux("send", pty, str(int(nums[0])), *allow)
                time.sleep(0.45)
                if txt is not None:                        # 自由文本：行内输入 + enter 提交该问
                    wmux("send", pty, txt, *allow)
                    time.sleep(0.45)
                    wmux("key", pty, "enter", *allow)
                    time.sleep(0.45)
        time.sleep(0.3)
        wmux("key", pty, "enter", *allow)                  # 末 enter：命中 Submit answers（提交全部）/ 单问确认
        for _ in range(6):                                 # 闭环校验：还卡【提交确认屏】就重按 enter(根治丢键卡 Submit)
            time.sleep(0.5)
            scr = read_screen(pty, 16)
            if not any(m in scr for m in _PICKER_CONFIRM_MARKS):
                return True                                # 确认屏消失(或单问从未有确认屏) = 已提交·校验通过
            wmux("key", pty, "enter", *allow)              # 仍停 Submit answers = 上次 enter 丢了 → 再按
        return False                                       # 重按 6 次仍卡确认屏 = 真没提交成功
    except Exception:  # noqa: BLE001 — wmux RPC 失败等
        return False


# ---------- 必达发送：检查 SendResult · 重试 · 卡片→markdown→纯文本 三级降级（同一条 DM·不改投别处）----------
async def _send_checked(channel, chat_id, payload, name, kind):
    """单次 channel.send + 检查 SendResult.success（带 retryable 重试）。绝不抛。
    返回 (ok: bool, err|None, transient: bool)。**transient**=True 表【瞬时网络错/可重试】（DNS 解析不了 /
    ConnectionError / 或 retryable API 错——会自己恢复·该【耐心重投】）；False=【真失败】（非 retryable API 错·
    如 230013 目标非法——重试没用）。上层 guaranteed_send 据此决定「耐心重投 vs 记账放弃」。"""
    # 机械闸：所有 markdown/text 出站在此封口裸 URL（防飞书 autolink 贪婪吞 CJL·2026-06-24）。
    # 卡片路径(card_send)走 _linkify 已包 [url](url)·不经此处；此处覆盖 guaranteed_send 的 markdown/text 必达路径。
    if isinstance(payload, dict):
        for _k in ("markdown", "text"):
            if isinstance(payload.get(_k), str):
                payload[_k] = _seal_bare_urls(sanitize_outbound_links(payload[_k]))
    last = None
    transient = True                                    # 默认瞬时（除非撞到非 retryable 的真失败）
    for attempt, wait in enumerate(SEND_RETRY_BACKOFF, start=1):
        if wait:
            await asyncio.sleep(wait)
        try:
            res = await channel.send(chat_id, payload)
        except Exception as e:  # noqa: BLE001 — 网络/编码等·瞬时（DNS/连接·会恢复）
            last = f"raised:{type(e).__name__}:{str(e)[:120]}"
            transient = True
            continue
        if res and res.success:
            chunks = getattr(res, "chunk_ids", None)
            if chunks and len(chunks) > 1:
                blog(name, f"send({kind}) ✅ 自动分条 {len(chunks)} 条")
            return True, None, True
        err = getattr(res, "error", None) if res else None
        code = getattr(err, "code", None)
        raw = getattr(err, "raw_code", None)
        retryable = bool(getattr(err, "retryable", False))
        transient = retryable                           # 非 retryable API 错 = 真失败·重试没用
        last = f"code={code} raw={raw} hint={getattr(err, 'hint', None)}"
        blog(name, f"send({kind}) ❌ {last}（尝试 {attempt}/{len(SEND_RETRY_BACKOFF)}）")
        if not retryable:
            break
    return False, last, transient


def _record_undelivered(text, name, reason=None, intended=None):
    """DM 没送到 —— 只如实记录，【绝不改投别处】。

    2026-08-30 主人拍板拆掉全部兜底。理由是这一天亲眼见到的：兜底给失败开了一条
    特殊通道，让「没送到」长得像「送到了」。三次同形状事故都是它：
      · 2026-08-02 taoci-7：DM 坏了几十小时没人知道，因为兜底一直「成功」刷群 767 条；
      · 2026-07-06 主人已拍板砍掉【瞬时错】走 webhook 那半（见 guaranteed_send 注释）；
      · 2026-08-30 洪水：医生喊「需人工」喊进了早被关键词校验拒收的群喇叭（748 次失败），
        主人 42 分钟一无所知。
    主人的判断：DM 发不到他自己会察觉（bot 不吭声就是信号），届时直接找 link16 或上机器看。
    与其多一条会静默失效的通道，不如让失败就是失败。

    所以这里只做两件事：① 日志喊清楚 ② receipts 记 delivered=False + 真实报错 + 本该投的目标
    （留痕要求承自 2026-08-02，不因为拆了兜底就丢）。返回 False —— 上层据此判「没送到」。
    """
    why = str(reason or "未知原因")[:160]
    blog(name, f"❌ DM 未送达·不改投任何通道（兜底已于 2026-08-30 全部拆除）· 原因={why}"
               + (f" · 本该投给 {intended}" if intended else ""))
    receipt(name, {"tid": "fallback", "kind": "undelivered", "delivered": False,
                   "via": None, "err": why, "reason": why,
                   "intended": intended, "len": len(text or "")})
    return False


async def guaranteed_send(channel, chat_id, text, name):
    """Send fallback text for non-owner channels; never send plain text to owner."""
    text = (text or "").strip() or "（空回复）"
    if owner_card_guard.is_owner_target(name, chat_id, state_dir=STATE_DIR):
        err = "目标为主人会话，guaranteed_send 禁止降级发送纯文本"
        blog(name, f"🚫 {err}")
        await asyncio.to_thread(_record_undelivered, text, name, err, chat_id)
        return "failed"
    ok, err_md, _ = await _send_checked(channel, chat_id, {"markdown": text}, name, "markdown")
    if ok:
        return "markdown"
    ok, err_tx, transient = await _send_checked(channel, chat_id, {"text": text}, name, "text")
    if ok:
        return "text"
    # 瞬时网络错（DNS/连接·会恢复）→ 返回 'failed' → 上层 _deliver 抛 RetrySend → 桥现有耐心
    # 重投对着【正确的 DM 目标】投到恢复（2026-07-06 主人拍板砍掉这半的 webhook）。
    if transient:
        blog(name, "send 全失败·瞬时网络错 → 交耐心重投(RetrySend)投对的目标")
        return "failed"
    # 真失败（非 retryable·如 230013 目标非法·重试没用）→ 如实记账，【不改投任何通道】。
    # 2026-08-30 主人拍板把 2026-07-06 只做了一半的事做完：兜底整个拆除，理由见 _record_undelivered。
    await asyncio.to_thread(_record_undelivered, text, name, (err_tx or err_md), chat_id)
    return "failed"


# 裸 URL：到 空白/<>)] 即止，且排除 `*` 与所有非 ASCII —— 否则 `https://x**（中文…` 会把 **+后续正文整段吞进 href
# （`*`=markdown 粗/斜体标记；合法 URL 的非 ASCII 必 %-编码，裸 URL 里出现非 ASCII = 后跟的正文·2026-06-20 修）
_BARE_URL_RE = re.compile(r'(?<![\(\[\]/])\bhttps?://[^\s<>\)\]\*\u0080-\U0010ffff]+')

# \u673a\u68b0\u95f8\uff082026-06-24 \u5b9e\u8bc1\uff09\uff1a\u88f8 URL \u7d27\u8d34\u975e ASCII(CJK/\u5168\u89d2) \u2192 \u98de\u4e66\u3010\u539f\u751f autolink \u8d2a\u5a6a\u3011\u628a\u540e\u7eed\u4e2d\u6587\u6574\u6bb5\u541e\u8fdb
# href\uff08\u6e32\u6210\u4e00\u6574\u6761\u8d85\u94fe\u63a5\u00b7href \u91cc %EF%BC%88\u2026=\u5168\u89d2\u5b57\u7b26\uff09\u3002\u5728 URL \u4e0e\u7d27\u8ddf\u7684\u975e ASCII \u4e4b\u95f4\u63d2\u4e00\u4e2a\u7a7a\u683c\uff0c\u5f3a\u5236
# autolink \u5728 URL \u771f\u672b\u5c3e\u7ec8\u6b62\u3002\u53ea\u5728\u300c\u88f8 URL + \u7d27\u8ddf\u975e ASCII\u300d\u8fd9\u4e00\u7cbe\u786e\u5371\u9669\u6001\u89e6\u53d1\uff08\u5176\u4f59\u4e00\u5f8b no-op\uff09\uff1b\u5bf9 markdown
# \u548c\u7eaf\u6587\u672c payload \u90fd\u5b89\u5168\uff08\u53ea\u52a0\u7a7a\u683c\u00b7\u4e0d\u6539 URL\u00b7\u4e0d\u7834\u7eaf\u6587\u672c\u56de\u9000\uff09\u3002\u5df2 [](){} \u5305\u88f9\u7684\u94fe\u63a5\u9760\u8d1f lookbehind \u8df3\u8fc7\u00b7\u4e0d\u91cd\u590d\u5904\u7406\u3002
_URL_BEFORE_CJK_RE = re.compile(r'(?<![\(\[\]/])(\bhttps?://[^\s<>\)\]\*\u0080-\U0010ffff]+)(?=[\u0080-\U0010ffff])')


def _seal_bare_urls(text):
    """\u88f8 URL \u7d27\u8d34 CJK/\u5168\u89d2\u65f6\u63d2\u7a7a\u683c\u5c01\u53e3\uff08\u9632\u98de\u4e66 autolink \u8d2a\u5a6a\u541e\u94fe\u63a5\uff09\u3002\u7a7a/\u65e0\u547d\u4e2d \u2192 \u539f\u6837\u8fd4\u56de\u3002"""
    return _URL_BEFORE_CJK_RE.sub(r'\1 ', text) if text else text


_CODE_REGION_RE = re.compile(r"(```.*?```|`[^`\n]*`)", re.DOTALL)

# 出站清洗（2026-06-18·log+复现实证）：
_IMG_MD_RE = re.compile(r'!\[([^\]]*)\]\([^)]*\)')    # markdown 图片语法 ![alt](src)
_URL_TRAIL = ".,;:'\"。，、；：！？"                       # URL 尾随标点（不属于 URL）


def _link_one(m):
    """把裸 URL 包成 [url](url)，但把尾随标点(; ' . 。…)剥到链接【外】（否则 [url;](url;) 链接失效/指错）。"""
    url = m.group(0)
    trail = ""
    while url and url[-1] in _URL_TRAIL:
        trail = url[-1] + trail
        url = url[:-1]
    return f"[{url}]({url}){trail}" if url else m.group(0)


# 纯-URL 的行内反引号 `url` / 代码围栏 ```url``` → 在 linkify 前拆成裸 URL（2026-06-29 用户实证根因）：
# 模型给链接套了反引号 → 下面 _linkify 按「代码区原样留」跳过 → 飞书渲成不可点等宽码。这里只拆
# 【反引号内容整体就是一个 http(s) URL】的，拆后照常 linkify 成可点链接；真代码(`npm i`)/多 token/
# 非 URL 一律不动。= 把「发飞书链接别套反引号」这条规则做成代码强制执行（不靠模型记得·一处改全 bot 生效）。
_CODE_URL_ONLY_RE = re.compile(r"```[ \t\r\n]*(https?://[^\s`]+)[ \t\r\n]*```|`[ \t]*(https?://[^\s`]+)[ \t]*`")


def _unwrap_url_code(text):
    return unwrap_url_code(text)


def _linkify(text):
    return linkify_card_markdown(text)


def _forwarded_card_text(msg):
    """转发进来的【交互卡片】：真内容藏在 content.user_dsl（原 2.0 卡的 JSON 串）；外层 elements 只是
    「请升级客户端查看」占位 → SDK interactive.convert 只 walk 了占位 → 解析为空。这里挖 user_dsl 里的
    markdown/文字。（2026-06-17 实证：转发 explore 卡 → message_type=interactive · content.user_dsl 藏真 markdown）"""
    raw = getattr(msg, "raw", None) or {}
    rc = raw.get("content")
    try:
        card = json.loads(rc) if isinstance(rc, str) else (rc or {})
    except (ValueError, TypeError):
        return ""
    dsl = card.get("user_dsl") if isinstance(card, dict) else None
    if not dsl:
        return ""
    try:
        d = json.loads(dsl) if isinstance(dsl, str) else dsl
    except (ValueError, TypeError):
        return ""
    out = []

    def _walk(node):
        if isinstance(node, dict):
            if node.get("tag") in ("markdown", "lark_md", "plain_text", "text"):
                v = node.get("content") or node.get("text")
                if v:
                    out.append(str(v))
                    return
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)

    _walk(d)
    dedup = []
    for s in out:                          # 去相邻重复
        if not dedup or dedup[-1] != s:
            dedup.append(s)
    return "\n".join(dedup).strip()


# ---------- 入站附件（你发飞书的图/文件）----------
# SDK 把图片/文件渲成 content_text 的 `![image](key)` / `<file key=.. name=../>` 占位（key=飞书资源 key·非路径）。
# 必须 ① 真下载字节 ② 注入【本地路径】而非占位（占位以 `!` 开头 → Claude TUI 当 bash 模式跑 `[image](..)` 报错·2026-06-16 实证）。
_MEDIA_MARKUP_RE = re.compile(
    r'!\[image\]\([^)]*\)|<(?:file|audio|video|media)\s+[^>]*(?:key|name|src|duration)\s*=[^>]*/?>',
    re.IGNORECASE,
)
_RESOURCE_CHUNK_BYTES = 8 * 1024 * 1024
_RESOURCE_MAX_CHUNK_BYTES = 32 * 1024 * 1024
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)


def _strip_media_markup(text):
    """去掉 SDK 注入的媒体占位（`![image](key)` / `<file .../>`），只留用户真正打的文字。"""
    return _MEDIA_MARKUP_RE.sub("", text or "").strip()


def _inbox_dir(bot_name):
    """该 bot 当天的入站附件落地目录（按需创建）。路径全派生自 PROJECT·不硬编码盘符/用户名。"""
    d = INBOX_ROOT / bot_name / time.strftime("%Y%m%d")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _message_resource_type(resource_type):
    """Map SDK media names to the two values accepted by Feishu's resource API."""
    return "image" if str(resource_type or "").lower() == "image" else "file"


def _download_message_resource(app_id, app_secret, message_id, file_key, *,
                               resource_type="file", dest_dir, file_name=None,
                               chunk_size=_RESOURCE_CHUNK_BYTES, urlopen=None):
    """Download one IM message resource with Feishu's required Range requests.

    Feishu rejects a whole-file GET for files >=100 MB.  A one-byte probe returns
    the total size, then bounded chunks are checked and streamed into a temporary
    file before one atomic rename exposes the completed attachment.
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    if not 0 < chunk_size <= _RESOURCE_MAX_CHUNK_BYTES:
        raise ValueError("chunk_size must be between 1 and 32 MiB")
    api_type = _message_resource_type(resource_type)
    if api_type != "file":
        raise ValueError("Range downloader is only for file/audio/video resources")
    opener = urlopen or urllib.request.urlopen
    token = _tenant_token(app_id, app_secret)
    url = (
        "https://open.feishu.cn/open-apis/im/v1/messages/"
        f"{urllib.parse.quote(str(message_id), safe='')}/resources/"
        f"{urllib.parse.quote(str(file_key), safe='')}?"
        + urllib.parse.urlencode({"type": api_type})
    )

    def fetch(start, end):
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token}",
            "Range": f"bytes={start}-{end}",
        })
        try:
            with opener(req, timeout=30) as response:
                status = getattr(response, "status", None) or response.getcode()
                content_range = response.headers.get("Content-Range", "")
                data = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"飞书附件分片下载失败 HTTP {exc.code}: {detail}") from exc
        match = _CONTENT_RANGE_RE.fullmatch(content_range.strip())
        if status != 206 or not match:
            raise RuntimeError(
                f"飞书附件分片响应无效: HTTP {status}, Content-Range={content_range!r}"
            )
        got_start, got_end, total = map(int, match.groups())
        if got_start != start or got_end != end or len(data) != end - start + 1:
            raise RuntimeError(
                f"飞书附件分片不完整: 请求={start}-{end}, "
                f"返回={got_start}-{got_end}, 字节={len(data)}"
            )
        return data, total

    first, total = fetch(0, 0)
    if total < 1:
        raise RuntimeError(f"飞书附件大小无效: {total}")
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    safe_name = Path(str(file_name or "")).name.strip()
    if not safe_name or safe_name in (".", ".."):
        safe_name = Path(str(file_key)).name or "attachment.bin"
    final_path = dest / safe_name
    part_path = final_path.with_name(final_path.name + ".part")
    try:
        with open(part_path, "wb") as handle:
            handle.write(first)
            offset = 1
            while offset < total:
                end = min(offset + chunk_size - 1, total - 1)
                block, block_total = fetch(offset, end)
                if block_total != total:
                    raise RuntimeError(
                        f"飞书附件总大小在下载中变化: {total} -> {block_total}"
                    )
                handle.write(block)
                offset = end + 1
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part_path, final_path)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise
    return final_path


THUMBS_UP_DELAYS = (0, 2, 5, 15, 30, 60)
_BACKGROUND = set()   # 持有后台任务引用，防止被垃圾回收中途丢掉


async def _thumbs_up(channel, message_id, name, delays=THUMBS_UP_DELAYS, sleep=asyncio.sleep):
    """👍 是单独一次 HTTP 调用（要解析 open.feishu.cn），消息本身走长连接不受影响。
    DNS 抖动时在后台按 delays 重试（约 2 分钟），失败只记日志；以前失败直接吞掉、不重试（09-24 11:35 实证）。"""
    last = None
    for attempt, delay in enumerate(delays, 1):
        await sleep(delay)
        try:
            result = await channel.add_reaction(message_id, "THUMBSUP")
            if getattr(result, "success", True) is not False:
                if attempt > 1:
                    blog(name, f"👍 第 {attempt} 次才点上（前面网络失败）")
                return True
            last = getattr(result, "error", None) or getattr(result, "raw", None) or "success=False"
        except Exception as exc:  # noqa: BLE001
            last = exc
    blog(name, f"👍 点赞失败（已试 {len(delays)} 次）：{str(last)[:120]}")
    return False


def thumbs_up(channel, message_id, name):
    task = asyncio.create_task(_thumbs_up(channel, message_id, name))
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


def recover_inbound_handoffs(bot, inbox):
    """One serial recovery pass. Terminal reads/locks must never hold up notices."""
    import cron_delivery
    for row in inbox.inbound_handoffs():
        try:
            if row['state'] in {'awaiting_confirmation', 'uncertain'}:
                cron_delivery.confirm_inbound(sys.modules[__name__], bot, row)
            elif row['state'] == 'queued' and row.get('session'):
                compacting = cron_delivery.inbound_compacting(sys.modules[__name__], bot, row)
                inbox.handoff_observe(row['id'],
                    'Codex 正在压缩上下文，尚未确认接收本条消息' if compacting else
                    (row.get('error') or '等待原消息重新投递'))
        except Exception as exc:
            inbox.scheduled_error(row['id'], exc)
            inbox.handoff_observe(row['id'], '原生接收检查失败；现场与错误记录已保留')


async def settle_inbound_handoffs(bot, inbox, channel):
    """Read the durable ledger only; a hung terminal cannot silence the alarm."""
    import cron_delivery
    pending = {'queued', 'submitting', 'awaiting_confirmation', 'uncertain'}
    for row in inbox.inbound_handoffs():
        context = json.loads(row['handoff'])
        if cron_delivery.accepted(row):
            if context.get('notice') == 'unconfirmed':
                result = await card_send(channel, context['chat_id'],
                                         f'✅ 刚才提醒你还在核实的消息，现已确认 Codex 收到了这条任务。'
                                         f'不用重发。\n消息 ID：{row["id"]}', bot['name'])
                if result == 'failed':
                    continue
                inbox.handoff_notice(row['id'], 'receipt_sent')
            if await _thumbs_up(channel, row['id'], bot['name'], delays=(0,)):
                inbox.handoff_notice(row['id'], 'done')
        elif row['state'] == 'received_modified':
            result = await card_send(channel, context['chat_id'],
                                    '⚠️ Codex 收到了这条消息，但收到的文字和你发来的原文有出入。'
                                    f'原文已保存，请先核对它的回复再决定是否补充。\n消息 ID：{row["id"]}', bot['name'])
            if result != 'failed':
                inbox.handoff_notice(row['id'], 'received_modified')
        elif (row['state'] in pending
              and context.get('notice') != 'unconfirmed'
              and ('wmux-rpc enter failed:' in (row.get('error') or '')
                   or time.time() - row['received'] >= cron_delivery.INBOUND_ACK_ALERT_SEC)):
            error = row.get('error') or ''
            if 'folder-trust prompt cannot be ruled out' in error or '后台画面暂时无法完整读取' in error:
                reason = '桥看不全 Codex 的输入框，暂时无法核实提交结果。'
            elif 'wmux-rpc enter failed:' in error:
                reason = '文字已填入 Codex，提交时遇到了问题。'
            else:
                reason = ''
            if cron_delivery.accepted(inbox.get(row['id'])):
                continue  # A late receipt wins over the timeout notification.
            status = ('桥已按 Enter 提交这条消息，正在等 Codex 确认收到。' if context.get('enter_at') else
                      '这条消息还在旧版 Codex 后续队列中。' if context.get('queue_key_at') else
                      f'飞书桥已收到并保存这条消息。{reason}还在核实 Codex 有没有收到。')
            result = await card_send(channel, context['chat_id'],
                                    f'⏳ {status}'
                                    '你不用重发，确认后会通知你。\n'
                                    f'消息 ID：{row["id"]}', bot['name'])
            if result != 'failed':
                inbox.handoff_notice(row['id'], 'unconfirmed')
        elif (row['state'] in pending
              and time.time() - row['received'] >= 30 and context.get('notice') != 'compacting'):
            if context.get('notice') == 'unconfirmed':
                continue
            compacting = context.get('waiting_reason') == 'Codex 正在压缩上下文，尚未确认接收本条消息'
            # A late receipt always wins over a pending notification.
            row = inbox.get(row['id'])
            if cron_delivery.accepted(row):
                if await _thumbs_up(channel, row['id'], bot['name'], delays=(0,)):
                    inbox.handoff_notice(row['id'], 'done')
                continue
            if row['state'] not in pending:
                continue
            if not compacting and context.get('notice') == 'pending':
                continue
            if compacting:
                status = 'Codex 正在压缩对话 Compacting context。桥已保存你的消息，你不用重发。'
            elif context.get('enter_at'):
                status = '桥已按 Enter 提交这条消息，正在等 Codex 确认收到。你不用重发。'
            elif context.get('queue_key_at'):
                status = '桥已按排队键提交这条消息。Codex 读到后会在原消息上点 👍，你不用重发。'
            else:
                status = '桥已收到你的消息，正在等 Codex 确认。你不用重发。'
            result = await card_send(channel, context['chat_id'], f'⏳ {status}', bot['name'])
            if result != 'failed':
                inbox.handoff_notice(row['id'], 'compacting' if compacting else 'pending')


async def card_send(channel, target, text, name):
    """Send interactive 2.0 cards; owner targets never degrade to plain text."""
    body = (text or "").strip() or "（空）"
    owner_only = owner_card_guard.is_owner_target(name, target, state_dir=STATE_DIR)
    rit = "chat_id" if str(target).startswith("oc_") else "open_id"
    if owner_only:
        try:
            payloads = owner_card_guard.build_owner_card_payloads(
                body,
                bot_name=name,
                state_dir=STATE_DIR,
                enforce_text_lint=False,
            )
        except Exception as exc:  # noqa: BLE001
            err = f"主人交互卡片渲染失败（禁止降级纯文本）：{str(exc)[:180]}"
            blog(name, f"🚫 {err}")
            await asyncio.to_thread(_record_undelivered, body, name, err, target)
            return "failed"
        for idx, payload in enumerate(payloads, 1):
            sent_mid = None
            last_err = None
            for attempt in range(1, CARD_SEND_ATTEMPTS + 1):
                try:
                    sent_mid = await asyncio.wait_for(
                        channel._ensure_card_snapshot(
                            target,
                            rit,
                            snapshot=payload,
                            reply_to=None,
                            reply_in_thread=None,
                        ),
                        CARD_SEND_TIMEOUT,
                    )
                    if sent_mid:
                        break
                    last_err = "empty_message_id"
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)[:120] or type(exc).__name__
                if attempt < CARD_SEND_ATTEMPTS:
                    await asyncio.sleep(CARD_SEND_RETRY_WAIT)
            if not sent_mid:
                err = f"主人交互卡片第 {idx}/{len(payloads)} 张发送失败（已禁止降级纯文本）：{last_err}"
                blog(name, f"🚫 {err}")
                await asyncio.to_thread(_record_undelivered, body, name, err, target)
                return "failed"
        return "card"
    linked = _linkify(body) or "（空）"
    if len(linked) <= CARD_SAFE_CHARS:
        try:
            payload = {"schema": "2.0", "config": {"streaming_mode": False, "wide_screen_mode": True},
                       "body": {"elements": [{"tag": "markdown", "content": linked}]}}
            session_work.apply_banner(payload, name, STATE_DIR)
            mid = await asyncio.wait_for(
                channel._ensure_card_snapshot(target, rit, snapshot=payload,
                                              reply_to=None, reply_in_thread=None),
                CARD_SEND_TIMEOUT)
            if mid:
                return "card"
        except Exception as e:  # noqa: BLE001
            blog(name, f"卡片发送失败({str(e)[:120] or type(e).__name__})→ 退普通消息")
    return await guaranteed_send(channel, target, linked, name)


async def command_card(channel, target, text, name, *, message_id=None):
    """One command message: create once, then patch the same ID, never append a result card."""
    payload = _card_payload(text, bot_name=name)
    try:
        if message_id:
            # Retrying an edit of the same message cannot create duplicate cards.
            for attempt in range(3):
                try:
                    result = await asyncio.wait_for(channel.update_card(message_id, payload), CARD_SEND_TIMEOUT)
                    if bool(getattr(result, "success", False)):
                        return message_id
                except Exception:
                    if attempt == 2:
                        raise
                await asyncio.sleep(0.5)
            raise RuntimeError("update_card returned false")
        receive_type = "chat_id" if str(target).startswith("oc_") else "open_id"
        return await asyncio.wait_for(
            channel._ensure_card_snapshot(target, receive_type, snapshot=payload,
                                          reply_to=None, reply_in_thread=None), CARD_SEND_TIMEOUT)
    except Exception as exc:
        blog(name, f"命令卡片{'更新' if message_id else '创建'}未确认：{type(exc).__name__}；不另发第二张")
        return None


async def reconcile_close_cards(channel, bot_name, inbox):
    for mid, card in await asyncio.to_thread(inbox.pending_close_cards):
        text = card['result'] or '⚠️ 桥在关闭途中中断，未取得完整关闭回执。可用 /screen 查看当前会话。'
        if await command_card(channel, card['chat'], text, bot_name, message_id=card['card']):
            await asyncio.to_thread(inbox.clear_close_card, mid)


# ---------- 后台镜像器：把【终端原生轮次】也搬到飞书 DM（双向完整同步 · ARCH-101 §2.8）----------
def mirror_target(bot_name):
    """镜像 / 主动推送的 DM 目标（优先私聊 open_id）：owner open_id > 会话 open_id > 会话 chat_id。
    （白名单用户没有 owner 文件 → 靠 on_message 持久化的会话 open_id 兜底。）"""
    sess = load_session(bot_name) or {}
    return load_owner(bot_name) or sess.get("open_id") or sess.get("chat_id")


# ---------- 群【纯文字】发送（agent↔agent 必走·卡片对端只看到 "[interactive]" 读不到正文/哨兵）----------
_TOKEN_CACHE = {}   # app_id -> (token, expiry_ts)


def _tenant_token(app_id, app_secret):
    """换 tenant_access_token（缓存至过期前·stdlib urllib·feishu.cn 已绕代理）。失败 raise。"""
    import urllib.request
    tok, exp = _TOKEN_CACHE.get(app_id, (None, 0.0))
    if tok and exp > time.time():
        return tok
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
        method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        d = json.loads(r.read().decode("utf-8"))
    t = d.get("tenant_access_token")
    if not t:
        raise RuntimeError(f"tenant_token 失败 {d.get('code')} {d.get('msg')}")
    _TOKEN_CACHE[app_id] = (t, time.time() + int(d.get("expire", 6000)) - 120)
    return t


def _send_text_message(
    app_id,
    app_secret,
    target,
    text,
    at_open_id=None,
    message_uuid=None,
    *,
    bot_name=None,
    route=None,
    enforce_owner_guard=True,
):
    """Send one text message and return its real message_id (or None)."""
    import urllib.request
    if enforce_owner_guard:
        owner_card_guard.assert_text_allowed(
            bot_name,
            target,
            route=route,
            ats=[at_open_id] if at_open_id else None,
            state_dir=STATE_DIR,
        )
    content = (f'<at user_id="{at_open_id}"></at> ' if at_open_id else "") + sanitize_outbound_links(text or "")
    content = _seal_bare_urls(content)
    tok = _tenant_token(app_id, app_secret)
    data = {"receive_id": target, "msg_type": "text",
            "content": json.dumps({"text": content}, ensure_ascii=False)}
    if message_uuid:
        data["uuid"] = str(message_uuid)
    body = json.dumps(data).encode("utf-8")
    receive_id_type = "chat_id" if str(target).startswith("oc_") else "open_id"
    req = urllib.request.Request(
        f"https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type={receive_id_type}",
        data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode("utf-8"))
    return (d.get("data") or {}).get("message_id") if d.get("code") == 0 else None


def _send_group_text(app_id, app_secret, chat_id, text, at_open_id=None, message_uuid=None):
    """A2A compatibility wrapper: peer bots must receive readable text."""
    return _send_text_message(
        app_id,
        app_secret,
        chat_id,
        text,
        at_open_id,
        message_uuid,
        route={"kind": "a2a", "dest": chat_id},
    )


def _card_payload(text, at=None, mark=False, bot_name=None, workline=None):
    content = text
    if at:
        content = f"<at id={at}></at> " + content
    payload = {
        "schema": "2.0",
        "config": {"streaming_mode": False, "wide_screen_mode": True},
        "body": {"elements": [{"tag": "markdown", "content": _linkify(content)}]},
    }
    # 工作行（2026-09-19 主人定）：每张卡第一行 `📌 <项目> · <任务>` + 摘要=会话列表预览，
    # 十几个 bot 并排时不点开、不翻记录也认得出它在做哪个项目。没有 bot_name（外部调用）不加。
    return session_work.apply_banner(
        payload, bot_name, STATE_DIR, work=workline,
    ) if bot_name else payload


def _send_interactive_message(app_id, app_secret, target, payload, message_uuid=None):
    """Create one non-streaming interactive message through the public REST API."""
    import urllib.request
    tok = _tenant_token(app_id, app_secret)
    data = {
        "receive_id": target,
        "msg_type": "interactive",
        "content": json.dumps(payload, ensure_ascii=False),
    }
    if message_uuid:
        data["uuid"] = str(message_uuid)
    receive_id_type = "chat_id" if str(target).startswith("oc_") else "open_id"
    req = urllib.request.Request(
        f"https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type={receive_id_type}",
        data=json.dumps(data, ensure_ascii=False).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        result = json.loads(response.read().decode("utf-8"))
    return (result.get("data") or {}).get("message_id") if result.get("code") == 0 else None


def _send_image_message(app_id, app_secret, target, image_path, message_uuid=None):
    """Upload one local image and send it through FeishuChannel's OutboundImage path."""
    from lark_channel import FeishuChannel, MediaSource, OutboundImage, SendOpts

    resolved = str(Path(image_path).resolve())

    async def _run():
        ch = FeishuChannel(app_id=app_id, app_secret=app_secret)
        opts = SendOpts(uuid=str(message_uuid)) if message_uuid else None
        return await ch.send(
            target,
            OutboundImage(source=MediaSource(kind="file", path=resolved)),
            opts=opts,
        )

    result = asyncio.run(_run())
    if not getattr(result, "success", False):
        err = getattr(result, "error", None)
        detail = f"code={getattr(err, 'code', None)} {getattr(err, 'hint', None)}".strip() if err else "unknown"
        raise RuntimeError(f"飞书发图失败: {detail}")
    mid = getattr(result, "message_id", None)
    if not isinstance(mid, str) or not re.fullmatch(r"om_[a-zA-Z0-9_-]+", mid):
        raise RuntimeError(f"飞书发图未返回有效 message_id: {mid!r}")
    return mid


def _send_owner_card_message(app_id, app_secret, target, text, *, bot_name=None, message_uuid=None):
    payload = _card_payload(text, bot_name=bot_name)
    return _send_interactive_message(app_id, app_secret, target, payload, message_uuid=message_uuid)


def _send_owner_outage_notice(bot, target, text):
    bname = bot["name"]
    if not target:
        blog(bname, f"未能通知主人：{text}")
        return False
    try:
        sent = _send_owner_card_message(bot["app_id"], bot["app_secret"], target, f"[{bname}] {text}", bot_name=bname)
    except Exception as exc:  # noqa: BLE001
        sent = None
        blog(bname, f"通知主人失败：{str(exc)[:120] or type(exc).__name__}")
    blog(bname, f"{'已通知主人' if sent else '未能通知主人'}：{text}")
    return bool(sent)


def _is_known_owner_sender(bot_name, sender_id):
    if not sender_id:
        return False
    if sender_id in ALLOWED_OPEN_IDS:
        return True
    owner = load_owner(bot_name)
    return bool(owner and sender_id == owner)


def _resolve_owner_dm_chat_id(bot_name):
    sess = load_session(bot_name) or {}
    chat_id = str(sess.get("chat_id") or "").strip()
    if not chat_id.startswith("oc_"):
        return None
    if chat_id in owner_card_guard._registered_group_chat_ids():
        return None
    return chat_id


def _fetch_dm_messages_window(app_id, app_secret, chat_id, start_ts, end_ts, *, max_pages=5):
    import urllib.parse
    import urllib.request

    tok = _tenant_token(app_id, app_secret)
    items = []
    page_token = None
    for _ in range(max_pages):
        params = {
            "container_id_type": "chat",
            "container_id": str(chat_id),
            "start_time": str(max(0, int(start_ts))),
            "end_time": str(max(0, int(end_ts))),
            "sort_type": "ByCreateTimeAsc",
            "page_size": "50",
        }
        if page_token:
            params["page_token"] = page_token
        url = "https://open.feishu.cn/open-apis/im/v1/messages?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
        if data.get("code") != 0:
            raise RuntimeError(f"im/v1/messages code={data.get('code')} msg={data.get('msg')}")
        body = data.get("data") or {}
        items.extend(body.get("items") or [])
        if not body.get("has_more") or not body.get("page_token"):
            break
        page_token = body.get("page_token")
    return items


def _rest_item_to_ws_payload(item, dm_chat_id):
    if not isinstance(item, dict) or item.get("deleted") is True:
        return None
    mid = str(item.get("message_id") or "").strip()
    if not mid:
        return None
    sender = item.get("sender") or {}
    if sender.get("sender_type") != "user":
        return None
    id_type = str(sender.get("id_type") or "open_id").strip()
    sender_id = str(sender.get("id") or "").strip()
    if id_type != "open_id" or not sender_id.startswith("ou_"):
        return None
    message = {
        "message_id": mid,
        "create_time": str(item.get("create_time") or ""),
        "update_time": str(item.get("update_time") or item.get("create_time") or ""),
        "chat_id": str(item.get("chat_id") or dm_chat_id),
        "chat_type": "p2p",
        "message_type": str(item.get("msg_type") or "text"),
        "content": str((item.get("body") or {}).get("content") or ""),
    }
    for opt in ("root_id", "parent_id", "thread_id", "mentions"):
        if item.get(opt) is not None:
            message[opt] = item[opt]
    ws_sender = {
        "sender_id": {"open_id": sender_id},
        "sender_type": "user",
        "tenant_key": str(sender.get("tenant_key") or ""),
    }
    return {"event_id": f"catchup:{mid}", "message": message, "sender": ws_sender}


STARTUP_CATCHUP_WINDOW_SEC = 180.0


def _catchup_missed_owner_dm(
    bot,
    durable_inbox,
    since,
    reconnected_at,
    *,
    state_dir=None,
    seen_ids=None,
    wake_fn=None,
    fetch_fn=None,
    dm_chat_id=None,
    label="断连补拉",
    skip_replied_when_empty=False,
):
    bname = bot["name"]
    sd = Path(state_dir) if state_dir is not None else STATE_DIR
    seen = seen_ids if seen_ids is not None else set()
    try:
        chat_id = dm_chat_id or _resolve_owner_dm_chat_id(bname)
        if not chat_id:
            return 0
        window_start = max(0.0, float(since) - 10.0)
        window_end = float(reconnected_at) + 5.0
        fetcher = fetch_fn or _fetch_dm_messages_window
        items = fetcher(bot["app_id"], bot["app_secret"], chat_id, window_start, window_end)
        if not items:
            return 0
        inbound_ids = {
            str(r.get("message_id") or "")
            for r in bridge_inbound.read_records(sd, bname)
            if r.get("message_id")
        }
        latest_app_ms = None
        if skip_replied_when_empty and not inbound_ids and not durable_inbox.counts():
            app_times = []
            for item in items:
                if not isinstance(item, dict) or item.get("deleted") is True:
                    continue
                if (item.get("sender") or {}).get("sender_type") == "app":
                    raw_ct = str(item.get("create_time") or "").strip()
                    if raw_ct.isdigit():
                        app_times.append(int(raw_ct))
            if app_times:
                latest_app_ms = max(app_times)
        start_ms = int(window_start * 1000)
        end_ms = int(window_end * 1000)
        queued = 0
        for item in items:
            payload = _rest_item_to_ws_payload(item, chat_id)
            if not payload:
                continue
            mid = payload["message"]["message_id"]
            sender_id = payload["sender"]["sender_id"]["open_id"]
            if not _is_known_owner_sender(bname, sender_id):
                continue
            ct_raw = payload["message"]["create_time"]
            if ct_raw.isdigit():
                ct_ms = int(ct_raw)
                if ct_ms < start_ms or ct_ms > end_ms:
                    continue
                if latest_app_ms is not None and ct_ms <= latest_app_ms:
                    seen.add(mid)
                    continue
            if mid in seen or mid in inbound_ids or durable_inbox.get(mid) is not None:
                seen.add(mid)
                continue
            inserted = durable_inbox.receive(payload)
            seen.add(mid)
            if inserted:
                queued += 1
                blog(bname, f"📥 {label}漏收私聊 [{mid[-6:]}] → 已入队待处理与点赞")
        if queued > 0 and callable(wake_fn):
            wake_fn()
        return queued
    except Exception as exc:  # noqa: BLE001
        blog(bname, f"⚠️ {label}私聊失败：{type(exc).__name__}: {str(exc)[:160]}")
        return 0


def _fragment_receipt(fragment):
    return {
        key: fragment.get(key)
        for key in ("answer_id", "fragment_id", "part", "total", "content_sha256",
                    "split_policy", "render_target", "hard_budget", "guard_used",
                    "guard_chars")
        if isinstance(fragment, dict) and fragment.get(key) is not None
    }


def _provider_message_uuid(fragment):
    """Map a durable local fragment key to Feishu's standard request UUID."""
    fragment_id = (fragment or {}).get("fragment_id")
    if not fragment_id:
        return None
    return str(uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"link16:feishu:fragment:{fragment_id}",
    ))


def _record_automatic_outbound(bot_name, route, target, text, mid, fragment):
    extra = {
        key: fragment.get(key)
        for key in ("answer_id", "fragment_id", "part", "total", "content_sha256",
                    "split_policy", "render_target", "hard_budget", "guard_used",
                    "guard_chars", "session", "anchor", "source_ts")
        if isinstance(fragment, dict) and fragment.get(key) is not None
    }
    return bridge_outbound.append_delivery(
        STATE_DIR, bot_name, origin="bridge_outbox",
        route=turn_delivery_guard.public_route(route),
        target=target, text=text, message_id=mid, **extra,
    )


def _verified_same_tenant_reply_route(bot_name, route):
    """Reuse the incoming sender open_id for verified same-tenant group replies.

    Feishu delivers the sender's exact app-scoped open_id in the incoming event.
    After verifying that `mid` came from `peer`'s registered app_id via
    `GET /im/v1/messages/{mid}` (covered by `im:message:readonly`), replying
    directly avoids requiring `im:chat.members:read` / `lark-cli im +chat-members-list`
    on worker bots that only carry the SPEC-220 group `@` baseline.
    """
    dest = route.get("dest")
    at_id = route.get("at")
    mid = route.get("mid")
    peer = route.get("peer")
    if not (dest and str(dest).startswith("oc_")
            and isinstance(at_id, str) and re.fullmatch(r"ou_[A-Za-z0-9]+", at_id)
            and isinstance(mid, str) and re.fullmatch(r"om_[a-zA-Z0-9_-]+", mid)
            and peer):
        return None
    from send_feishu_msg import cross_tenant_route, _creds_for, resolve_app_id
    if cross_tenant_route(bot_name, peer) is not None:
        return None
    if route.get("verified_at") is True:
        return {"xt": None, "target": dest, "ats": [at_id]}
    creds = _creds_for(bot_name)
    expected_app = resolve_app_id(peer)
    if not expected_app:
        try:
            import registry
            expected_app = (registry.find(peer) or {}).get("app_id")
        except Exception:
            expected_app = None
    if not creds or not expected_app:
        return None
    try:
        import feishu_rest
        token = _tenant_token(*creds)
        result = feishu_rest.api("GET", f"https://open.feishu.cn/open-apis/im/v1/messages/{mid}", token=token)
        for row in (result.get("data") or {}).get("items", []):
            author = row.get("sender") or {}
            if (result.get("code") == 0 and row.get("message_id") == mid
                    and row.get("chat_id") == dest and not row.get("deleted")
                    and author.get("sender_type") == "app" and author.get("id") == expected_app):
                return {"xt": None, "target": dest, "ats": [at_id]}
    except Exception:
        return None
    return None


async def _deliver_peer_result(bot_name, text, route, purpose, fragment):
    """A2A requests return once; results are consumed without reflexive output."""
    if purpose == "progress":
        return "skip-progress"
    base = {"tid": "drain", "route": route, **_fragment_receipt(fragment)}
    if route.get("reply_to"):
        receipt(bot_name, {**base, "kind": "a2a_result_consumed", "delivered": False,
                           "suppressed": True, "reason": "peer_result_no_auto_reply"})
        return {"ok": True, "message_id": None, "suppressed": True}
    is_control_reply = bool(
        route.get("control_reply")
        or str((fragment or {}).get("fragment_id") or "").startswith("peer-command:")
    )
    if not is_control_reply:
        guard = a2a_anti_loop.check_outbound_bot_reply(
            STATE_DIR, bot_name, route, text, record_if_allowed=False,
        )
        if not guard["allow"]:
            if route.get("mid"):
                a2a_delivery_guard.mark_answered(STATE_DIR, bot_name, route["mid"])
            rkind = "group_no_reply" if guard["reason"] == "explicit_no_reply" else "a2a_loop_suppressed"
            blog(bot_name, f"🛑 已拦截 A2A 回传({guard['reason']}) peer={route.get('peer')} dest={route.get('dest')}")
            receipt(bot_name, {**base, "kind": rkind, "delivered": False,
                               "suppressed": True, "reason": guard["reason"], "len": len(text or "")})
            return {"ok": True, "message_id": None, "suppressed": True}
    if not route.get("mid"):
        receipt(bot_name, {**base, "kind": "peer_result", "delivered": False,
                           "err": "missing_request_mid"})
        return {"ok": False, "message_id": None}
    if len(text or "") < 64 and (fragment or {}).get("total", 1) == 1:
        from proactive_dispatch import is_work_ack, RESULT_ONLY
        if is_work_ack(text or ""):
            import bridge_inbound
            original = next((r for r in reversed(bridge_inbound.read_records(STATE_DIR, bot_name))
                             if r.get("message_id") == route["mid"]), {})
            prompt = original.get("text") or original.get("raw_text") or ""
            if RESULT_ONLY in prompt and re.search(r"(?m)^\s*\[Proactive [\w.-]+\]", prompt):
                receipt(bot_name, {**base, "kind": "a2a_ack_local", "delivered": False,
                                   "suppressed": True, "reason": "result_only_dispatch"})
                return {"ok": True, "message_id": None, "suppressed": True}
    try:
        from send_feishu_msg import send_agent_message
        resolved = await asyncio.to_thread(_verified_same_tenant_reply_route, bot_name, route)
        sent = await asyncio.to_thread(
            send_agent_message, bot_name, route["peer"], text or "",
            reply_to=route["mid"], in_chat=route.get("dest"),
            message_uuid=_provider_message_uuid(fragment),
            resolved=resolved,
        )
        recorded = bool(sent["ok"] and sent["message_id"]) and _record_automatic_outbound(
            bot_name, sent["route"], sent["to"], text, sent["message_id"], fragment,
        )
        if sent["ok"]:
            a2a_delivery_guard.mark_answered(STATE_DIR, bot_name, route["mid"])
            if not is_control_reply:
                a2a_anti_loop.record_outbound_bot_reply(STATE_DIR, bot_name, route, text)
        receipt(bot_name, {**base, "kind": "peer_result", "target": sent["to"],
                           "delivered": sent["ok"], "via": sent["via"],
                           "mid": sent["message_id"], "err": sent["err"],
                           "mirror": sent["mirror"], "history_recorded": recorded})
        return {"ok": sent["ok"], "message_id": sent["message_id"]}
    except (Exception, SystemExit) as exc:  # CLI helpers fail closed; never owner-DM fallback.
        receipt(bot_name, {**base, "kind": "peer_result", "delivered": False,
                           "err": str(exc)[:120]})
        return {"ok": False, "message_id": None}


async def _deliver_routed_new(bot, bot_name, text, route, purpose, fragment, route_to_dest):
    if isinstance(route, dict):
        effective = route
    else:
        loaded = _load_turn_route(bot_name)
        if purpose != "progress":
            loaded = a2a_delivery_guard.resolve_open_return_route(STATE_DIR, bot_name, loaded)
        effective = loaded or {"kind": "p2a"}
    kind = effective.get("kind") or "p2a"
    if kind == "a2a" and effective.get("peer"):
        return await _deliver_peer_result(bot_name, text, effective, purpose, fragment)
    target, at = route_to_dest(effective)
    base = {"tid": "drain", "route": effective, "target": target, **_fragment_receipt(fragment)}
    if not target:
        receipt(bot_name, {**base, "kind": "new_card", "delivered": False,
                           "via": None, "err": "no_target", "len": len(text or "")})
        return {"ok": False, "message_id": None}
    if purpose == "progress" and kind in {"p2a-ext", "a2a"}:
        return "skip-progress"
    if purpose != "progress" and kind in a2a_anti_loop.GROUP_ROUTE_KINDS:
        guard = a2a_anti_loop.check_outbound_bot_reply(
            STATE_DIR, bot_name, effective, text, record_if_allowed=False,
        )
        if not guard["allow"]:
            if isinstance(effective, dict) and effective.get("mid"):
                a2a_delivery_guard.mark_answered(STATE_DIR, bot_name, effective["mid"])
            rkind = "group_no_reply" if guard["reason"] == "explicit_no_reply" else "a2a_loop_suppressed"
            blog(bot_name, f"🛑 已拦截群回环回复({guard['reason']}) target={target} at={at}")
            receipt(bot_name, {**base, "kind": rkind, "delivered": False,
                               "suppressed": True, "reason": guard["reason"], "len": len(text or "")})
            return {"ok": True, "message_id": None, "suppressed": True}
    if purpose != "progress" and a2a_anti_loop.should_block_p2a_no_reply(text, effective):
        a2a_anti_loop.record_audit(
            STATE_DIR,
            bot_name,
            event="p2a_no_reply_blocked",
            route=effective,
            reason="p2a_literal_no_reply_blocked",
            text=str(text or ""),
        )
        blog(bot_name, f"🛑 已拦截主人私聊字面 [NO_REPLY] 卡片 target={target}")
        text = a2a_anti_loop.P2A_NO_REPLY_FALLBACK_ALERT

    message_uuid = _provider_message_uuid(fragment)
    if kind == "a2a":
        try:
            mid = await asyncio.to_thread(
                _send_group_text, bot["app_id"], bot["app_secret"], target,
                text or "", at, message_uuid,
            )
            ok = bool(mid)
            if ok:
                a2a_anti_loop.record_outbound_bot_reply(STATE_DIR, bot_name, effective, text)
            history_recorded = bool(mid) and _record_automatic_outbound(
                bot_name, effective, target, text, mid, fragment,
            )
            receipt(bot_name, {**base, "kind": "group_text", "requested": "text",
                               "delivered": ok, "via": "group_text" if ok else None,
                               "mid": mid, "err": None if ok else "empty_message_id",
                               "history_recorded": history_recorded,
                               "len": len(text or "")})
            return {"ok": ok, "message_id": mid}
        except Exception as exc:  # noqa: BLE001
            receipt(bot_name, {**base, "kind": "group_text", "requested": "text",
                               "delivered": False, "via": None,
                               "err": str(exc)[:120], "len": len(text or "")})
            return {"ok": False, "message_id": None}

    owner_only = owner_card_guard.is_owner_target(
        bot_name,
        target,
        route=effective,
        ats=[at] if at else None,
        state_dir=STATE_DIR,
    )
    attempts = CARD_SEND_ATTEMPTS if purpose != "progress" else 1
    if attempts > 1 and not message_uuid:
        message_uuid = str(uuid.uuid4())
    for attempt in range(1, attempts + 1):
        try:
            mid = await asyncio.wait_for(
                asyncio.to_thread(
                    _send_interactive_message, bot["app_id"], bot["app_secret"], target,
                    _card_payload(
                        text, at if kind == "p2a-ext" else None, bot_name=bot_name,
                        workline=(fragment or {}).get("workline"),
                    ), message_uuid,
                ), CARD_SEND_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001
            err = str(exc)[:80] or type(exc).__name__
            if attempt < attempts:
                blog(bot_name, f"🃏 new_card 第{attempt}次失败({err})·{CARD_SEND_RETRY_WAIT}s 后重试")
                await asyncio.sleep(CARD_SEND_RETRY_WAIT)
                continue
            if owner_only:
                blog(bot_name, f"🚫 主人交互卡片 new_card 失败({err})·已试 {attempts} 次，禁止降级纯文本")
            else:
                blog(bot_name, f"🃏 new_card 失败({err})·已试 {attempts} 次 → 降纯文本")
            receipt(bot_name, {**base, "kind": "new_card", "requested": "interactive",
                               "delivered": False, "via": None,
                               "fallback": None if owner_only else "text",
                               "owner_card_only": owner_only,
                               "attempts": attempt,
                               "err": str(exc)[:120] or type(exc).__name__, "len": len(text or "")})
            return {"ok": False, "message_id": None}
        ok = bool(mid)
        if ok and purpose != "progress" and kind in a2a_anti_loop.GROUP_ROUTE_KINDS:
            a2a_anti_loop.record_outbound_bot_reply(STATE_DIR, bot_name, effective, text)
        history_recorded = bool(mid) and _record_automatic_outbound(
            bot_name, effective, target, text, mid, fragment,
        )
        receipt(bot_name, {**base, "kind": "new_card", "requested": "interactive",
                           "delivered": ok, "via": "card" if ok else None, "mid": mid,
                           "history_recorded": history_recorded, "attempts": attempt,
                           "fallback": None if (ok or owner_only) else "text",
                           "owner_card_only": owner_only,
                           "err": None if ok else "empty_message_id", "len": len(text or "")})
        return {"ok": ok, "message_id": mid}


async def _deliver_routed_plain(bot, bot_name, text, route, purpose, fragment, route_to_dest):
    effective = route if isinstance(route, dict) else (_load_turn_route(bot_name) or {"kind": "p2a"})
    kind = effective.get("kind") or "p2a"
    if kind == "a2a" and effective.get("peer"):
        if effective.get("reply_to") or purpose == "progress":
            return await _deliver_peer_result(bot_name, text, effective, purpose, fragment)
        return {"ok": False, "message_id": None}
    target, at = route_to_dest(effective)
    base = {"tid": "drain", "route": effective, "target": target, **_fragment_receipt(fragment)}
    if not target:
        receipt(bot_name, {**base, "kind": "send_plain", "delivered": False,
                           "via": None, "err": "no_target", "len": len(text or "")})
        return {"ok": False, "message_id": None}
    owner_verdict = owner_card_guard.classify_owner_target(
        bot_name,
        target,
        route=effective,
        ats=[at] if at else None,
        state_dir=STATE_DIR,
    )
    if owner_verdict["is_owner"]:
        blog(bot_name, f"🚫 已拦截向主人降级纯文本({owner_verdict['reason']}) target={target}")
        receipt(bot_name, {**base, "kind": "send_plain", "requested": "interactive",
                           "delivered": False, "via": None,
                           "blocked_by": "owner_card_enforcement",
                           "owner_reason": owner_verdict["reason"],
                           "err": "owner_plain_text_forbidden", "len": len(text or "")})
        return {"ok": False, "message_id": None}
    if purpose != "progress" and kind in a2a_anti_loop.GROUP_ROUTE_KINDS:
        guard = a2a_anti_loop.check_outbound_bot_reply(
            STATE_DIR, bot_name, effective, text, record_if_allowed=False,
        )
        if not guard["allow"]:
            if isinstance(effective, dict) and effective.get("mid"):
                a2a_delivery_guard.mark_answered(STATE_DIR, bot_name, effective["mid"])
            rkind = "group_no_reply" if guard["reason"] == "explicit_no_reply" else "a2a_loop_suppressed"
            blog(bot_name, f"🛑 已拦截群纯文本回环回复({guard['reason']}) target={target} at={at}")
            receipt(bot_name, {**base, "kind": rkind, "delivered": False,
                               "suppressed": True, "reason": guard["reason"], "len": len(text or "")})
            return {"ok": True, "message_id": None, "suppressed": True}
    try:
        mid = await asyncio.to_thread(
            _send_text_message, bot["app_id"], bot["app_secret"], target, text or "", at,
            _provider_message_uuid(fragment),
        )
        ok = bool(mid)
        if ok and purpose != "progress" and kind in a2a_anti_loop.GROUP_ROUTE_KINDS:
            a2a_anti_loop.record_outbound_bot_reply(STATE_DIR, bot_name, effective, text)
        degraded = kind != "a2a"
        history_recorded = bool(mid) and _record_automatic_outbound(
            bot_name, effective, target, text, mid, fragment,
        )
        receipt(bot_name, {**base, "kind": "send_plain",
                           "requested": "text" if kind == "a2a" else "interactive",
                           "delivered": ok, "via": "group_text" if kind in {"a2a", "p2a-ext"} else "text",
                           "mid": mid, "degraded": degraded,
                           "history_recorded": history_recorded,
                           "err": None if ok else "empty_message_id", "len": len(text or "")})
        return {"ok": ok, "message_id": mid}
    except Exception as exc:  # noqa: BLE001
        receipt(bot_name, {**base, "kind": "send_plain", "delivered": False,
                           "via": None, "err": str(exc)[:120], "len": len(text or "")})
        return {"ok": False, "message_id": None}


async def _execute_agy_auto_continue_once(bot, bname, msg_lock, route_to_dest):
    """Execute one due bounded Antigravity in-place ``继续`` recovery step, if any.

    Serialized with ``msg_lock`` so auto-continue never races with incoming
    Feishu messages, ``/stop``, or ``/close``. Emits an honest error notice to
    the pinned route if the retry expired, the session closed, or injection
    failed.
    """
    if agent_runtime.runtime_name(bot) != "agy":
        return None
    if agy_auto_continue.peek_due_retry(STATE_DIR, bname) is None:
        return None
    async with msg_lock:
        if agent_runtime.runtime_name(bot) != "agy":
            agy_auto_continue.clear(STATE_DIR, bname, reason="runtime_changed")
            return None
        due = agy_auto_continue.claim_due_retry(STATE_DIR, bname)
        if not due:
            return None
        attempt = int(due.get("attempts") or 1)
        max_retries = int(due.get("max_retries") or agy_auto_continue.MAX_RETRIES)
        summary = str(due.get("error_summary") or "瞬时网络抖动")
        route = due.get("route") if isinstance(due.get("route"), dict) else {"kind": "p2a"}
        root_turn_key = str(due.get("root_turn_key") or "")
        cid = str(due.get("conversation_id") or "")

        async def _notify_abort(reason_text):
            notice = agy_auto_continue.format_dispatch_failed_notice(
                attempt=attempt, max_retries=max_retries, summary=summary, reason=reason_text,
            )
            await _deliver_routed_new(bot, bname, notice, route, "answer", None, route_to_dest)
            if root_turn_key:
                turn_delivery_guard.compare_and_clear(STATE_DIR, bname, root_turn_key)

        if due.get("kind") == "stale":
            blog(bname, f"⚠️ AGY 自动续跑已超时过期（第 {attempt}/{max_retries} 次），改发回执")
            await _notify_abort("桥重启或延迟过久，自动续跑窗口已过期")
            return "stale"

        rec = load_session(bname) or {}
        reusable, _ws_present, why = await asyncio.to_thread(_reuse_check, bot, rec)
        if not reusable:
            agy_auto_continue.mark_dispatch_failed(STATE_DIR, bname, reason=why or "会话不可复用")
            blog(bname, f"⚠️ AGY 自动续跑中止：会话不可复用（{why}）")
            await _notify_abort(why or "会话已关闭")
            return "session_dead"

        act = await asyncio.to_thread(bridge_activity.read_activity, STATE_DIR, bot)
        if act.get("state") == "active":
            agy_auto_continue.mark_superseded(STATE_DIR, bname, reason="already_active")
            blog(bname, "ℹ️ AGY 会话已恢复活跃，跳过本次自动续跑注入")
            return "superseded"

        try:
            ok = await asyncio.to_thread(
                _inject, rec["pty"], rec["workspace_id"], agy_auto_continue.CONTINUE_TEXT, runtime_bot=bot,
            )
        except bridge_inbox.InputSurfaceUnavailable as exc:
            if agy_auto_continue.requeue_surface_busy(STATE_DIR, bname, conversation_id=cid):
                blog(bname, f"⏳ AGY 输入框暂未就绪，稍后重试原位续跑（{str(exc)[:80]}）")
                return "requeued"
            agy_auto_continue.mark_dispatch_failed(STATE_DIR, bname, reason=str(exc))
            blog(bname, f"⚠️ AGY 自动续跑放弃：输入框持续不可用（{str(exc)[:100]}）")
            await _notify_abort(str(exc)[:100])
            return "failed"
        except Exception as exc:  # noqa: BLE001
            agy_auto_continue.mark_dispatch_failed(STATE_DIR, bname, reason=str(exc))
            blog(bname, f"⚠️ AGY 自动续跑注入异常：{type(exc).__name__}: {str(exc)[:100]}")
            await _notify_abort(str(exc)[:100] or type(exc).__name__)
            return "failed"

        if not ok:
            agy_auto_continue.mark_dispatch_failed(STATE_DIR, bname, reason="回车校验未确认提交")
            blog(bname, f"⚠️ AGY 第 {attempt}/{max_retries} 次自动续跑卡在输入框，已停止自动重试")
            await _notify_abort("「继续」卡在输入框未提交")
            return "failed"

        blog(
            bname,
            f"🔁 AGY 瞬时网络抖动已自动原位续跑（第 {attempt}/{max_retries} 次 · "
            f"退避 {int(float(due.get('delay_sec') or 0))}s · {summary}）",
        )
        return "dispatched"


# ---------- 外部通道：群名 / 外部真人名字（都 API 源头·绝不硬编码·ARCH-140 §7）----------
def _group_display(chat_id):
    """chat_id → 群名（名册 groups 段·`via=<群名>` 源头）。查不到回 None。"""
    if not chat_id:
        return None
    try:
        try:
            from registry import group_name
        except ImportError:
            from feishu.registry import group_name
        return group_name(chat_id)
    except Exception:  # noqa: BLE001 — 名册不可用不挡·退 None（via 退回「群」）
        return None


def _chat_members(chat_id, app_id, app_secret):
    """群成员 API → [{member_id(open_id), name}]（bot 自己 im:chat 权限·读群·不碰 owner 账号）。"""
    import urllib.request
    tok = _tenant_token(app_id, app_secret)
    req = urllib.request.Request(
        f"https://open.feishu.cn/open-apis/im/v1/chats/{chat_id}/members?page_size=100",
        headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=8) as r:
        d = json.loads(r.read().decode("utf-8"))
    return (d.get("data") or {}).get("items", []) if d.get("code") == 0 else []


def _resolve_person(open_id, chat_id, bot):
    """外部真人 open_id → 名字：本地缓存 miss 则群成员 API 现查+缓存（API 源头·ARCH-140 §7）。查不到回 None。
    ⚠️ 含阻塞网络调用 → on_message 里用 asyncio.to_thread 调，别直接 await 阻塞事件循环。"""
    if not open_id or not chat_id:
        return None
    try:
        try:
            from registry import person_name, cache_person
        except ImportError:
            from feishu.registry import person_name, cache_person
    except Exception:  # noqa: BLE001
        return None
    n = person_name(open_id)
    if n:
        return n
    try:
        for m in _chat_members(chat_id, bot["app_id"], bot["app_secret"]):
            if m.get("member_id") == open_id and m.get("name"):
                cache_person(open_id, m["name"])
                return m["name"]
    except Exception:  # noqa: BLE001 — 查不到不挡·退 None（信封退回 open_id）
        pass
    return None


# ---------- 进程管理 ----------
# 三态查询共用严格快照：查不到永远不能冒充没有。
_PIDS_QUERY_TIMEOUTS = bridge_process.QUERY_TIMEOUTS


def _bridge_pids(exclude_self=True, bot=None):
    return bridge_process.select_pids(
        bridge_process.query_processes(_PIDS_QUERY_TIMEOUTS), Path(__file__), bot, exclude_self)


def _parse_bridge_processes(items):
    """Group one WMI process snapshot by the exact `--bot` argument."""
    grouped = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        command = str(item.get("CommandLine") or "")
        if not re.search(r"feishu_bridge\.py.*\brun\b", command, re.I):
            continue
        match = re.search(r"--bot\s+(?:\"([^\"]+)\"|'([^']+)'|([^\s]+))", command)
        if not match:
            continue
        name = next((value for value in match.groups() if value), "")
        pid = str(item.get("ProcessId") or "").strip()
        if name and pid:
            grouped.setdefault(name, []).append(pid)
    return grouped


def _bridge_process_map():
    """One validated snapshot; None means unknown, {} means confirmed empty."""
    rows = bridge_process.query_processes()
    if rows is None:
        return None
    return _parse_bridge_processes([
        row for row in rows if bridge_process.service_args(row['CommandLine'], Path(__file__)) is not None])


def _kill(pids):
    bridge_process.stop_pids(pids)


def _ensure_single_instance(bot_name):
    """服务锁持有到 run 退出，run 不再自行杀掉其他实例。"""
    return bridge_process.acquire_service('bridge:' + bot_name, Path(__file__), bot_name)


# ---------- run：单个 bot（lark_channel 一进程一 WS）----------
def run(bot_name=None, *, service_log=False):
    bridge_process.require_windows_manager()
    bots = load_bots()
    name = bot_name or (bots[0]['name'] if bots else None)
    if not name or name not in {b['name'] for b in bots}:
        raise bridge_process.ProcessControlError(f'未知 bot：{name}')
    if service_log:
        bridge_process.open_service_log(LOG_DIR / f"bridge-{name}.log")
    lease = _ensure_single_instance(name)
    try:
        return _run_bot(name)
    finally:
        lease.release()


def _run_bot(bot_name=None):
    bots = load_bots()
    if bot_name:
        bots = [b for b in bots if b["name"] == bot_name]
        if not bots:
            print(f"❌ bridge-bots.json 里没有名为 '{bot_name}' 的 bot", file=sys.stderr)
            sys.exit(2)
    bot = bots[0]   # run 只跑一个；多 bot 由 start 各起一个 run --bot 进程
    if not bot["app_id"] or not bot["app_secret"]:
        print(f"❌ bot '{bot['name']}' 缺凭据：.env 没有 {bot['app_id_env']} / {bot['app_secret_env']}"
              f"——跑 register_feishu_app.py --name <名> --bot {bot['name']}", file=sys.stderr)
        sys.exit(2)


    try:
        import asyncio
        from bridge_inbox_channel import (
            DurableFeishuChannel,
            identity_cache_path,
            install_fast_ssl_cafile_loader,
        )
        from lark_channel import TransportConfig
        install_fast_ssl_cafile_loader()
    except ImportError:
        print("❌ 缺依赖: pip install lark-channel-sdk", file=sys.stderr)
        sys.exit(2)

    msg_lock = asyncio.Lock()   # 本 bot 进程内消息串行（防并发注入交错 / ensure_session race · 见 on_message）
    durable_inbox = bridge_inbox.Inbox(STATE_DIR, bot['name'])
    durable_inbox.priority = lambda row: _startup_control_allowed(bot, row, include_inspect=True)
    bot = {**bot, '_startup_cancelled': lambda: durable_inbox.pending_control(
        lambda row: _startup_control_allowed(bot, row, include_inspect=False))}
    imported = durable_inbox.import_legacy(lambda: bridge_inbound.read_records(STATE_DIR, bot['name'], strict=True))
    if imported:
        blog(bot['name'], f'迁移 {imported} 个历史接收 ID，仅用于旧事件去重，不假定旧任务完成或重新执行。')
    control = bridge_control.Control(STATE_DIR, bot['name'])

    def make_handler(bot, channel):
        account_default = agent_runtime.account_snapshot(bot)   # 名册默认账号快照（/account 临时切·/close 切回这个）

        def default_account():
            """名册默认账号 alias（/account 临时切之前·/close 切回这个）。从快照反推·不写死。"""
            return agent_runtime.current_account(
                {"name": bot["name"], **{k: v for k, v in account_default.items() if v is not None}})

        def runtime_labels(cur_dir):
            """飞书提示用：把【当前账号 + 当前目录】各自标注「（默认）/（已切·默认 X）」。
            cur_dir 由调用方先取（含一次会话注册表读）·账号/默认都是内存+路径运算·无阻塞 IO。"""
            cur_acc, def_acc = agent_runtime.current_account(bot), default_account()
            def_dir = default_cwd(bot)
            acc = f"`{cur_acc}`" + ("（默认）" if cur_acc == def_acc else f"（已切·默认 `{def_acc}`）")
            drc = f"`{cur_dir}`" + ("（默认）" if _same_dir(cur_dir, def_dir) else f"（已切·默认 `{def_dir}`）")
            return acc, drc

        async def reply(chat_id, text=None, md=None):
            # 所有短回复（斜杠命令应答 / 起会话提示 / 错误）走互动卡片（失败退 markdown→text）
            await card_send(channel, chat_id, md if md is not None else text, bot["name"])

        async def _do_cd(chat_id, target_dir, respond=reply):
            """【只选定目录·不起会话】(懒启动模型 2026-06-26)：关旧会话(若在) + 把目标目录暂存进注册表 `cwd`。
            真正起会话推迟到你发【下一条正式消息(提示词)】——那时 on_message→ensure_session 在这个目录(+ 当前账号)冷启。
            好处：`切目录`/`切账号` 可任意叠加、互不清除、也不会各自先抢起一个空会话。`/cd ..`/`/cd <名字>`/编号选中共用。"""
            await asyncio.to_thread(close_session_runtime, bot)
            # 只暂存目录(current_cwd 读 cwd)·清掉旧会话 runtime 字段(pty/ws/jsonl/daemon_fp)·保留 chat_id/open_id/account
            _merge_session(bot["name"], {"cwd": str(target_dir).replace("\\", "/"),
                                         "pty": None, "workspace_id": None, "jsonl": None, "daemon_fp": None})
            session_work.clear(bot["name"], STATE_DIR)   # 换目录=换项目·旧工作行作废（下条消息起的会话自己再写）
            _acc = agent_runtime.current_account(bot)
            await respond(chat_id, f"📂 已选目录 `{target_dir}`（账号 `{_acc}`）· **会话还没起** —— 发下一条正式消息（你的提示词）我就在这儿起会话。")

        async def _apply_model_selection(chat_id, runtime, profile, profile_home, selection, *, scope, alive, rec, respond=reply):
            import model_catalog
            model = selection["model"]
            effort = selection.get("effort")
            family_id = selection.get("family_id") or model
            display = selection.get("display_name") or model
            eff_text = f" / {effort}" if effort else ""
            if scope == "global":
                try:
                    await asyncio.to_thread(
                        model_catalog.save_global_default,
                        runtime,
                        profile_home,
                        model=model,
                        effort=effort,
                        display_name=display,
                    )
                    await asyncio.to_thread(model_catalog.clear_bot_override, STATE_DIR, bot["name"])
                except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                    await respond(chat_id, f"⛔ 全局默认保存失败：{exc}")
                    return
                saved_label = (
                    f"🎛️ 已保存 profile `{profile}`（{runtime}）全局默认：`{display}`{eff_text}。"
                    "同账号新建会话都会继承此默认值。"
                )
                if runtime == "codex" and alive and effort:
                    ready = codex_startup.read_state(STATE_DIR / f"bridge-codex-app-ready-{bot['name']}.json")
                    if (ready.get("effort_control") and ready.get("profile") == profile
                            and codex_startup.process_alive(ready.get("worker_pid"))):
                        import bridge_effort_control
                        activity = await asyncio.to_thread(bridge_activity.read_activity, STATE_DIR, bot)
                        if activity.get("state") == "idle":
                            screen = await asyncio.to_thread(read_screen, rec["pty"], None)
                            if any("› Ask Codex to do anything" in line for line in screen.splitlines()[-20:]):
                                try:
                                    verification = await asyncio.to_thread(
                                        bridge_effort_control.switch_current,
                                        model=model, effort=effort, profile_home=profile_home,
                                        read_screen=lambda: read_screen(rec["pty"], None),
                                        send=lambda value: wmux("send", rec["pty"], value, "--allow-ws", rec["workspace_id"]),
                                        key=lambda value: wmux("key", rec["pty"], value, "--allow-ws", rec["workspace_id"]),
                                        allow_model_change=True,
                                    )
                                    await respond(
                                        chat_id,
                                        saved_label
                                        + f" ✅ 当前会话也已热切为 `{model}` / `{effort}`"
                                        + f"（切换前 `{verification['before'][0]}` / `{verification['before'][1]}`，底栏与 /status 已核对）。",
                                    )
                                    return
                                except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                                    await respond(chat_id, saved_label + f" 当前会话热切未通过核验：{exc}；已保留原运行态，下次 /close + /new 生效。")
                                    return
                if not alive:
                    await respond(chat_id, saved_label + " 当前无运行中会话，下次冷启动立即生效。")
                    return
                await respond(chat_id, saved_label + " 当前运行中会话保持原状态未打断，下次 /close + /new 后生效。")
                return

            try:
                await asyncio.to_thread(
                    model_catalog.save_bot_override,
                    STATE_DIR,
                    bot["name"],
                    runtime=runtime,
                    profile=profile,
                    model=model,
                    effort=effort,
                    family_id=family_id,
                    display_name=display,
                )
            except (OSError, ValueError, RuntimeError) as exc:
                await respond(chat_id, f"⛔ 单 bot 模型配置保存失败：{exc}")
                return
            saved_label = (
                f"🎛️ 已保存单 bot 隔离配置（`{bot['name']}` · {runtime} / `{profile}`）：`{display}`{eff_text}（未改动全局默认）。"
            )
            if runtime == "claude" and alive:
                await asyncio.to_thread(wmux, "send", rec["pty"], f"/model {model}", "--allow-ws", rec["workspace_id"])
                await asyncio.to_thread(wmux, "enter", rec["pty"], "--allow-ws", rec["workspace_id"])
                if effort:
                    await asyncio.sleep(0.3)
                    await asyncio.to_thread(wmux, "send", rec["pty"], f"/effort {effort}", "--allow-ws", rec["workspace_id"])
                    await asyncio.to_thread(wmux, "enter", rec["pty"], "--allow-ws", rec["workspace_id"])
                await respond(chat_id, saved_label + " ⏎ 已向当前 Claude 会话转发原生切换命令（以 Claude 回显为准）。")
                return
            if not alive:
                await respond(chat_id, saved_label + " 当前无运行中会话，下一条消息或 /new 启动时按此配置生效。")
                return
            live = None
            try:
                live = model_catalog.live_footer_for_runtime(runtime, await asyncio.to_thread(read_screen, rec["pty"], None))
            except RuntimeError:
                live = None
            live_note = f"（当前底栏仍为 `{live[0]}` / `{live[1]}`）" if live else ""
            await respond(chat_id, saved_label + f" 当前运行中会话保持原状态未打断{live_note}，下次 /close + /new 后生效。")

        async def handle_slash(chat_id, text, sender=None, from_group=False, arrived=None, inbound_id=None,
                               created=None, verified_peer=None, verified_app=None, reply=reply):
            cmd = text.split()[0].lower()
            arg = text[len(cmd):].strip()
            if verified_peer and cmd.lstrip("/") in _GATED_CAPS and not created:
                await reply(chat_id, "无法核实原控制命令的发送时间，请重新发送。")
                return
            # ⏰ 飞书补发的过期命令不执行（见 _stale_slash_lag）：先于授权闸与任何状态改动，也不 cancel 排队消息。
            _lag = _stale_slash_lag(cmd, created, arrived)
            if _lag is not None:
                blog(bot["name"], f"⏰ 忽略飞书补发的 {cmd}：发出于 "
                                  f"{time.strftime('%m-%d %H:%M:%S', time.localtime(float(created)))}，迟到 {int(_lag)}s")
                await reply(chat_id, _stale_slash_notice(cmd, created, _lag)); return
            # 🚧 破坏性命令授权闸（PLAN-930 · 2026-08-03）。
            # 背景：群消息【完全跳过鉴权】(见 on_message 的 `not is_group and not is_allowed`)，
            #   而任何 `/` 开头文本都会走到这里 ⇒ 同群任一 bot/真人本来就能对我下 6 个破坏性命令
            #   （close 关会话 / clear 抹光我上下文 / cd 改我工作目录 / account 换我账号 / new / stop）。
            #   这不是新开的口子，是**早就大敞、今天才装闸**。私聊(非群)不受影响：私聊已过 is_allowed=只有主人。
            if from_group and (cmd.lstrip("/") in _GATED_CAPS or (verified_peer and cmd == "/screen")):
                verdict, why = _gate_verdict(bot, sender, cmd, text, verified_peer=verified_peer,
                                             verified_app=verified_app, chat=chat_id)
                if not verdict:
                    blog(bot["name"], f"🚧 拒绝群内 {cmd}：{why}")
                    receipt(bot["name"], {"tid": "gate", "kind": "slash_denied", "cmd": cmd,
                                          "sender": sender, "reason": why, "delivered": False})
                    await reply(chat_id, f"已拒绝 `{cmd}`。{why}")
                    return
                blog(bot["name"], f"🚧 放行群内 {cmd}：{why}")
                receipt(bot["name"], {"tid": "gate", "kind": "slash_allowed", "cmd": cmd,
                                      "sender": sender, "reason": why, "delivered": True})
            close_card = None
            if cmd == "/close" and not verified_peer:
                close_card = await command_card(channel, chat_id,
                                                "🔄 已收到 `/close`，正在关闭会话并释放占用……", bot["name"])
                if close_card and inbound_id:
                    await asyncio.to_thread(durable_inbox.save_close_card, inbound_id, chat_id, close_card)
            elif cmd in ("/account", "/acc", "/账号") and arg:
                await reply(chat_id, "🔄 已收到账号切换请求，正在检查账号并关闭旧会话；不会自动启动新会话……")
            rec = load_session(bot["name"])
            alive = bool(rec and rec.get("pty") and await asyncio.to_thread(wmux_session.pty_alive, rec["pty"]))
            if cmd == "/screen":
                if not alive:
                    failed = _startup_failure_markdown(bot["name"])
                    if failed:
                        await reply(chat_id, md=failed); return
                    await reply(chat_id, "🛌 你现在没有会话（发句话我就给你起一个）"); return
                shot = await asyncio.to_thread(read_screen, rec["pty"], 40)
                await reply(chat_id, md="```\n" + shot[-1500:] + "\n```"); return
            if cmd == "/delivery":
                await reply(chat_id, _inbox_status_text(durable_inbox)); return
            if cmd in ("/model", "/effort"):
                import model_catalog
                runtime = agent_runtime.runtime_name(bot)
                profile = agent_runtime.current_account(bot)
                profile_home = agent_runtime.profile_spec(profile).home_path
                parsed_cmd = model_catalog.parse_command_args(arg)
                scope = parsed_cmd["scope"]
                tokens = parsed_cmd["tokens"]
                if cmd == "/effort" and runtime == "kimi":
                    await reply(chat_id, "⛔ 当前 Kimi 会话没有经 Link16 验证的 effort 切换接口；没有修改配置。")
                    return
                if (scope == "global" and from_group
                        and sender not in ALLOWED_OPEN_IDS and sender != load_owner(bot["name"])
                        and not (verified_peer and verified_app)):
                    await reply(chat_id, "⛔ 只有主人或已认证 0 号位能修改全局默认（--global）；单 bot 隔离请去掉 --global。")
                    return
                if parsed_cmd["reset"]:
                    await asyncio.to_thread(model_catalog.clear_bot_override, STATE_DIR, bot["name"])
                    await asyncio.to_thread(model_catalog.clear_pending, STATE_DIR, bot["name"])
                    await reply(chat_id, f"♻️ 已清除 `{bot['name']}` 的单 bot 模型覆盖，恢复继承 profile `{profile}` 默认。")
                    return
                try:
                    catalog = await asyncio.to_thread(model_catalog.fetch_catalog, runtime, profile_home)
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    await reply(chat_id, f"⛔ 实时模型目录读取失败：{exc}")
                    return
                override = await asyncio.to_thread(
                    model_catalog.load_bot_override, STATE_DIR, bot["name"], runtime=runtime, profile=profile,
                )
                live = None
                if alive:
                    try:
                        live = model_catalog.live_footer_for_runtime(
                            runtime, await asyncio.to_thread(read_screen, rec["pty"], None),
                        )
                    except RuntimeError:
                        live = None
                cur_model, cur_effort, cur_scope = model_catalog.current_effective_model(catalog, override)
                if parsed_cmd["json"] and not tokens:
                    payload = {
                        "ok": True,
                        "bot": bot["name"],
                        "runtime": runtime,
                        "profile": profile,
                        "current_model": cur_model,
                        "current_effort": cur_effort,
                        "current_scope": cur_scope,
                        "live": list(live) if live else None,
                        "alive": alive,
                        "models": catalog["models"],
                    }
                    await reply(chat_id, md="```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```")
                    return
                if cmd == "/model" and not tokens:
                    await asyncio.to_thread(
                        model_catalog.save_pending,
                        STATE_DIR,
                        bot["name"],
                        {
                            "mode": "model",
                            "scope": scope,
                            "chat_id": chat_id,
                            "sender": sender,
                            "runtime": runtime,
                            "profile": profile,
                            "catalog": catalog,
                        },
                    )
                    await reply(
                        chat_id,
                        md=model_catalog.format_model_menu(
                            bot=bot["name"], profile=profile, catalog=catalog,
                            override=override, live=live, scope=scope,
                        ),
                    )
                    return
                if cmd == "/effort" and not tokens:
                    entry, _ = model_catalog._find_model_entry(catalog, cur_model)
                    if entry is None:
                        await reply(
                            chat_id,
                            md=f"❓ 当前模型 `{cur_model or '未知'}` 未在动态目录中定位，请先发 `/model` 选择模型。\n\n"
                               + model_catalog.format_model_menu(
                                   bot=bot["name"], profile=profile, catalog=catalog,
                                   override=override, live=live, scope=scope,
                               ),
                        )
                        return
                    if not entry.get("efforts"):
                        await reply(chat_id, f"ℹ️ 当前模型 **{entry['display_name']}** 不支持自定义 effort 档位；如需更换模型请发 `/model`。")
                        return
                    await asyncio.to_thread(
                        model_catalog.save_pending,
                        STATE_DIR,
                        bot["name"],
                        {
                            "mode": "effort_for_model",
                            "model_index": entry["index"],
                            "scope": scope,
                            "chat_id": chat_id,
                            "sender": sender,
                            "runtime": runtime,
                            "profile": profile,
                            "catalog": catalog,
                        },
                    )
                    await reply(
                        chat_id,
                        md=model_catalog.format_effort_menu(
                            bot=bot["name"], profile=profile, entry=entry,
                            current_effort=cur_effort, live=live, scope=scope,
                        ),
                    )
                    return
                if cmd == "/effort":
                    try:
                        selection = model_catalog.resolve_effort_only(catalog, cur_model, parsed_cmd["text"])
                    except model_catalog.SelectionError as exc:
                        entry, _ = model_catalog._find_model_entry(catalog, cur_model)
                        if entry and entry.get("efforts"):
                            await asyncio.to_thread(
                                model_catalog.save_pending,
                                STATE_DIR,
                                bot["name"],
                                {
                                    "mode": "effort_for_model",
                                    "model_index": entry["index"],
                                    "scope": scope,
                                    "chat_id": chat_id,
                                    "sender": sender,
                                    "runtime": runtime,
                                    "profile": profile,
                                    "catalog": catalog,
                                },
                            )
                            await reply(
                                chat_id,
                                md=f"❓ {exc}\n\n" + model_catalog.format_effort_menu(
                                    bot=bot["name"], profile=profile, entry=entry,
                                    current_effort=cur_effort, live=live, scope=scope,
                                ),
                            )
                            return
                        await reply(chat_id, f"❓ {exc}")
                        return
                    await asyncio.to_thread(model_catalog.clear_pending, STATE_DIR, bot["name"])
                    await _apply_model_selection(
                        chat_id, runtime, profile, profile_home, selection,
                        scope=scope, alive=alive, rec=rec, respond=reply,
                    )
                    return
                try:
                    selection = model_catalog.resolve_command_tokens(
                        catalog, tokens, allow_partial=not verified_peer
                    )
                except model_catalog.SelectionError as exc:
                    await asyncio.to_thread(
                        model_catalog.save_pending,
                        STATE_DIR,
                        bot["name"],
                        {
                            "mode": "model",
                            "scope": scope,
                            "chat_id": chat_id,
                            "sender": sender,
                            "runtime": runtime,
                            "profile": profile,
                            "catalog": catalog,
                        },
                    )
                    await reply(
                        chat_id,
                        md=f"❓ {exc}\n\n" + model_catalog.format_model_menu(
                            bot=bot["name"], profile=profile, catalog=catalog,
                            override=override, live=live, scope=scope,
                        ),
                    )
                    return
                if not selection.get("complete"):
                    entry = selection["model_entry"]
                    await asyncio.to_thread(
                        model_catalog.save_pending,
                        STATE_DIR,
                        bot["name"],
                        {
                            "mode": "effort_for_model",
                            "model_index": entry["index"],
                            "scope": scope,
                            "chat_id": chat_id,
                            "sender": sender,
                            "runtime": runtime,
                            "profile": profile,
                            "catalog": catalog,
                        },
                    )
                    await reply(
                        chat_id,
                        md=model_catalog.format_effort_menu(
                            bot=bot["name"], profile=profile, entry=entry,
                            current_effort=cur_effort if cur_model == entry["id"] else None,
                            live=live, scope=scope,
                        ),
                    )
                    return
                await asyncio.to_thread(model_catalog.clear_pending, STATE_DIR, bot["name"])
                await _apply_model_selection(
                    chat_id, runtime, profile, profile_home, selection,
                    scope=scope, alive=alive, rec=rec, respond=reply,
                )
                return
            if cmd == "/clear":
                durable_inbox.cancel_before(inbound_id)
                if not alive:
                    bridge_outbox.pending_clear(str(STATE_DIR), bot["name"])
                    agy_auto_continue.clear(STATE_DIR, bot["name"], reason="/clear")
                    session_work.clear(bot["name"], STATE_DIR)
                    turn_delivery_guard.clear_route(STATE_DIR, bot["name"])
                    await reply(chat_id, "🛌 没有会话可重置（发句话自动起）"); return
                import session_clear
                try:
                    res = await asyncio.to_thread(
                        session_clear.clear_session_context,
                        sys.modules[__name__],
                        bot,
                        require_idle=False,
                        check_inbox_blockers=False,
                        reason="/clear",
                    )
                except session_clear.ClearDeferredError as exc:
                    await reply(chat_id, f"⏳ 暂未清空上下文：{exc}（请等当前回合结束或先发 `/stop`）"); return
                if not res.get("cleared"):
                    await reply(chat_id, "🛌 没有会话可重置（发句话自动起）"); return
                rt = res.get("runtime") or agent_runtime.runtime_name(bot)
                extra = ""
                if rt == "codex" and res.get("new_thread"):
                    extra = f" · 新会话 `{res['new_thread'][:8]}`"
                await reply(chat_id, f"🧹 已重置会话上下文（`/clear` · `{rt}`{extra}）"); return
            if cmd == "/stop":
                _pend = bridge_outbox.pending_load(str(STATE_DIR), bot["name"]) or {}   # B6: 先拿被打断消息原文(给清框检测)·再清账
                _pmark = durable_inbox.last_prompt() or _pend.get("text") or ""
                durable_inbox.cancel_before(inbound_id)
                bridge_outbox.pending_clear(str(STATE_DIR), bot["name"])   # B1: /stop=撤销投递契约→清账（防 doctor 误判重投·§2.13·根治「/stop 后又乱重投」）
                agy_auto_continue.clear(STATE_DIR, bot["name"], reason="/stop")
                if not alive:
                    await reply(chat_id, "🛌 没有会话可打断"); return
                if agent_runtime.runtime_name(bot) == 'codex':
                    try:
                        stopped = await asyncio.to_thread(stop_codex_session, bot)
                        await reply(chat_id, '✋ 已请求停止当前回合，原会话保留' if stopped == 'interrupted'
                                    else '✋ 当前回合已经结束，原会话保留')
                    except Exception as exc:
                        await reply(chat_id, f'⚠️ 停止尚未确认：{exc}。原会话保留，未发送退出按键。')
                    return
                # ① ctrl+c 打断当前任务（与原行为一致·已验证能停）
                await asyncio.to_thread(wmux, "key", rec["pty"], "ctrl+c", "--allow-ws", rec["workspace_id"])
                # ② B6（§2.12c·2026-07-18）：打断后 Claude 把消息退回 composer → 【有界轮询】清掉（复用 §2.12b 检测·
                #    rendering-robust·不再赌固定 0.8s 单次读——慢会话消息晚退回会漏清·主人实证）。返回三态·措辞统一。
                status = "empty"
                try:
                    status = await asyncio.to_thread(_stop_clear_composer, rec["pty"], rec["workspace_id"], _pmark)
                except Exception as e:  # noqa: BLE001
                    status = "residual"
                    blog(bot["name"], f"/stop 清输入框异常(忽略)：{e}")
                tail = {"cleared": "（输入框已清空）",
                        "empty": "（输入框本就是空的）",
                        "residual": "（输入框仍有顽固残留·去终端瞄一眼）"}.get(status, "")
                await reply(chat_id, "✋ 已打断当前任务" + tail); return
            if cmd == "/close":
                async def finish_close_card(result):
                    if verified_peer:
                        await reply(chat_id, result)
                        return
                    if not close_card:
                        return
                    if inbound_id:
                        await asyncio.to_thread(durable_inbox.save_close_card, inbound_id, chat_id, close_card, result)
                    edited = await command_card(channel, chat_id, result, bot["name"], message_id=close_card)
                    if edited and inbound_id:
                        await asyncio.to_thread(durable_inbox.clear_close_card, inbound_id)

                try:
                    closed = await asyncio.to_thread(replace_session, bot, account_default)
                except Exception as e:
                    await finish_close_card(f"⛔ 关闭未完成：{str(e)[:200]}。未清除旧会话绑定。")
                    return
                durable_inbox.cancel_before(inbound_id)
                bridge_outbox.pending_clear(str(STATE_DIR), bot["name"])
                default_acc = default_account()
                def_dir = default_cwd(bot)
                head = "🗑 已关闭会话" if closed["had_session"] else "🛌 会话已关闭，无残留占用"
                if closed.get("locks_released"):
                    head += "，Kimi 占用已释放"
                await finish_close_card(f"{head}（下次 @ 我自动重开 · 用默认账号 `{default_acc}` · 默认目录 `{def_dir}`）")
                return
            if cmd in ("/handoff", "/交接", "/接手"):
                # `/close` 的进阶版（主人 2026-08-21 定）：**关掉当前会话 → 开一个全新 context →
                # 让新会话先读懂历史、汇报、然后停下等你**。
                #
                # 与 `/close` 的差别（三处，缺一不可）：
                #   ① **不回默认目录**；无参数保持账号，带 profile 时原子切到指定本机账号
                #   ② **关之前先快照交接包**（transcript 路径 / session id / cwd / 屏尾 / 在途后台任务）
                #      —— 关了就没了，这一步的顺序不能反
                #   ③ **主动起新会话并注入接手 prompt**（不像 /close 那样等你下条消息才懒启动）
                # 与看门狗自动换号的差别：那个是「别问我，直接接着干」（半夜撞限流、主人不在场）；
                #   这个是「搞懂 → 汇报 → **停下等你**」（你在场，而且你要开的是全新的东西，猜你要什么最糟）。
                #
                # 典型场景：当前 context 快满了，但要在这条线上开一个全新的重大任务，
                #   既要 fresh context，又不能丢掉前面聊出来的结论（尤其最后几轮那份还没定的方案）。
                try:
                    import bridge_watchdog as bw
                except Exception as _e:                                    # noqa: BLE001
                    await reply(chat_id, f"⛔ 交接失败：载不进 bridge_watchdog（{_e}）"); return
                recovering = False
                pack = None
                if not alive:
                    pack = _load_retryable_handoff(bot["name"])
                    if not pack:
                        await reply(chat_id, "🛌 当前没有会话可交接，也没有最近失败的交接包。直接发消息我就起一个新的。"); return
                    recovering = True
                    keep_dir = str(pack.get("cwd") or current_cwd(bot))
                current_profile = agent_runtime.current_account(bot)
                aliases = agent_runtime.account_aliases()
                requested = arg or ((pack or {}).get("target_profile") if recovering else "")
                try:
                    target_profile = _handoff_target(requested, current_profile, aliases)
                except ValueError as _e:
                    await reply(chat_id, f"❓ {_e}"); return
                except KeyError as _e:
                    lst = " · ".join(f"`{name}`" for name in aliases)
                    await reply(chat_id, f"❓ 没有 profile `{_e.args[0]}`。可选：{lst}"); return
                doctor = await asyncio.to_thread(
                    agent_runtime.profile_doctor, target_profile, check_execution_env=False
                )
                if not doctor["ok"]:
                    await reply(
                        chat_id,
                        f"⛔ profile `{target_profile}` 本机不可用，未关闭当前会话："
                        + "；".join(doctor["errors"]),
                    ); return
                if (doctor.get("login") or {}).get("status") == "missing":
                    await reply(
                        chat_id,
                        f"⛔ profile `{target_profile}` 还没登录，未关闭当前会话。先按 doctor 提示登录后再交接。",
                    ); return
                # 主人显式指定的 target 只受 registry + doctor + 实时额度约束；
                # auto_failover_target 只参与下方“推荐哪个”，绝不充当显式目标允许列表。
                target_row = None
                quota_error = None
                try:
                    target_rows = await asyncio.to_thread(agent_quota.collect, [target_profile])
                    target_row = next(
                        (row for row in target_rows if row.get("profile") == target_profile), None
                    )
                except Exception as _qe:                                # noqa: BLE001
                    quota_error = _qe
                quota_decision, quota_warning = _handoff_quota_decision(
                    target_profile, target_row, error=quota_error
                )
                if not agent_quota.is_usable(target_row) and quota_decision == "block_full":
                    try:
                        other_names = [name for name in aliases if name != target_profile]
                        other_rows = await asyncio.to_thread(agent_quota.collect, other_names)
                        all_rows = ([target_row] if target_row else []) + other_rows
                        usable_rows = []
                        for row in all_rows:
                            if not agent_quota.is_usable(row):
                                continue
                            candidate_doctor = await asyncio.to_thread(
                                agent_runtime.profile_doctor, row["profile"],
                                check_execution_env=False,
                            )
                            if (candidate_doctor.get("ok")
                                    and (candidate_doctor.get("login") or {}).get("status") != "missing"):
                                usable_rows.append(row)
                        try:
                            prefer_runtime = agent_runtime.profile_spec(current_profile).runtime
                        except Exception:                               # noqa: BLE001
                            prefer_runtime = None
                        recommendation = agent_quota.pick(
                            usable_rows,
                            exclude=[current_profile],
                            prefer_runtime=prefer_runtime,
                        )
                    except Exception as _qe:                            # noqa: BLE001
                        await reply(
                            chat_id,
                            f"⛔ profile `{target_profile}` 的实时额度已满；"
                            f"其它账号额度汇总失败，未关闭当前会话：{_qe}",
                        ); return
                    await reply(
                        chat_id,
                        _handoff_quota_block_message(
                            target_profile, target_row, usable_rows, recommendation
                        ),
                    ); return
                if recovering:
                    await reply(
                        chat_id,
                        f"🔁 检测到上一轮 `/handoff` 已完成快照、但新会话没有起成功。"
                        f"正在复用 session `{pack.get('session_id')}` 的交接包，改由 `{target_profile}` 重试，"
                        "不会再关一次旧会话……",
                    )
                else:
                    await reply(chat_id, "🔄 正在交接：快照上一轮 → 关会话 → 起全新 context → 让它先读懂历史……")
                    try:
                        pack = await asyncio.to_thread(
                            bw.snapshot_handoff, bot["name"], "主人手动 /handoff"
                        )
                    except Exception as _se:
                        await reply(
                            chat_id,
                            f"⛔ 无法唯一定位当前会话记录，未关闭当前会话：{_se}",
                        ); return
                if not pack.get("transcript"):
                    await reply(
                        chat_id,
                        "⛔ 交接包没有当前 session 的精确 transcript，未关闭当前会话；"
                        "请先修复 session binding 再重试。",
                    ); return
                pack["target_profile"] = target_profile
                try:
                    await asyncio.to_thread(bw.persist_handoff_pack, pack)
                except Exception as _pe:
                    await reply(
                        chat_id,
                        f"⛔ 交接包无法持久化目标 profile，未关闭当前会话：{_pe}",
                    ); return
                if target_profile != current_profile:
                    try:
                        await asyncio.to_thread(
                            agent_runtime.persist_account, bot["name"], target_profile,
                            "飞书 /handoff 显式目标 profile",
                        )
                    except Exception as _pe:
                        await reply(
                            chat_id,
                            f"⛔ profile `{target_profile}` 名册写入失败，未关闭当前会话：{_pe}",
                        ); return
                    agent_runtime.apply_account(bot, target_profile)
                    account_default.clear()
                    account_default.update(agent_runtime.account_snapshot(bot))
                if not recovering:
                    durable_inbox.cancel_before(inbound_id)
                    bridge_outbox.pending_clear(str(STATE_DIR), bot["name"])   # 结束会话 = 撤销投递契约（同 /close·§2.13）
                    keep_dir = await asyncio.to_thread(current_cwd, bot)       # ① 保持当前目录（不回名册默认）
                    await asyncio.to_thread(close_session_runtime, bot)
                clear_codex_thread(bot["name"])                            # codex：清 thread 指针，确保真·新会话
                _merge_session(bot["name"], {"cwd": keep_dir, "pty": None, "workspace_id": None,
                                             "jsonl": None, "daemon_fp": None})   # 只清 runtime 指针·留账号与目录
                _record_handoff_attempt(bot["name"], pack, "pending")
                try:
                    ws2, pty2, _created, _new_jsonl = await asyncio.to_thread(ensure_session, bot, retry_pending=True)
                except Exception as _e:                                    # noqa: BLE001
                    _record_handoff_attempt(bot["name"], pack, "failed", str(_e))
                    await reply(
                        chat_id,
                        f"⛔ 新会话起不来：{_e}\n"
                        "交接包仍保留；发 `/screen` 可看失败现场，修复后再次发 `/handoff` 会直接复用它。",
                    ); return
                _merge_session(bot["name"], {
                    "handoff_chain": pack.get("transcript_chain") or [],
                    "handoff_chain_workspace_id": ws2,
                })
                align_prompt = bw.build_align_prompt(pack)
                handoff_mid = f"handoff:{pack.get('session_id') or 'new'}:{int(time.time())}"
                handoff_text, handoff_file_reason = _prepare_tui_text(
                    bot["name"], handoff_mid, align_prompt, runtime_bot=bot
                )
                handoff_sep = " " if handoff_file_reason or agent_runtime.uses_app_server(bot) else "\n"
                env_sep = " " if handoff_file_reason or agent_runtime.uses_app_server(bot) else " · "
                marker = (
                    f"{handoff_text}{handoff_sep}"
                    f"[飞书 from=host to={bot['name']} via=handoff{env_sep}route=p2a]"
                )
                ok = await asyncio.to_thread(_inject, pty2, ws2, marker, runtime_bot=bot)
                _record_handoff_attempt(
                    bot["name"], pack, "complete" if ok else "injection-unconfirmed"
                )
                _bgn = len((pack.get("background") or {}).get("procs") or []) \
                    + len((pack.get("background") or {}).get("files") or [])
                await reply(chat_id, md=(
                    f"{'✅' if ok else '⚠️'} **{'已恢复交接并启动全新会话' if recovering else '已交接给全新会话'}**"
                    f"（账号 `{current_profile}` → `{agent_runtime.current_account(bot)}` · 目录 `{keep_dir}`）\n"
                    + (f"· {quota_warning}\n" if quota_warning else "")
                    + f"· 上一轮 session `{pack.get('session_id')}` 的记录已交给它\n"
                    f"· 已串联 {len(pack.get('transcript_chain') or [])} 个 session；每个最多最近 "
                    f"{bw.HANDOFF_PUBLIC_MESSAGES_PER_SESSION} 条公开消息\n"
                    f"· 在途工作线索 {_bgn} 条一并带过去了\n"
                    f"· 它会**先读历史 + 调研 code base → 汇报 → 停下等你**，不会自作主张往下做\n"
                    + ("· ⚠️ prompt 卡在输入框没提交，去面板按一下回车" if not ok else
                       "\n读完它会回你一份「原任务 / 已完成 / 停在哪 / 哪些还没定」，然后你再提新需求。"))); return
            if cmd == "/new":
                durable_inbox.cancel_before(inbound_id)
                bridge_outbox.pending_clear(str(STATE_DIR), bot["name"])
                await reply(chat_id, f"🆕 正在结束旧会话并释放占用，再用默认账号 `{default_account()}` · 默认目录 `{default_cwd(bot)}` 起全新空会话（**不注入任何文本**）")
                prev_ws = (load_session(bot["name"]) or {}).get("workspace_id")
                try:
                    await asyncio.to_thread(replace_session, bot, account_default, create=True)
                except bridge_inbox.StartupCancelled:
                    await reply(chat_id, "⏹️ 本次新建已让位给新的控制命令。"); return
                except Exception as e:
                    cur_ws = (load_session(bot["name"]) or {}).get("workspace_id")
                    if prev_ws and cur_ws == prev_ws:
                        await reply(chat_id, f"❌ 新建未完成：{str(e)[:200]}（旧会话未成功关闭，未继续新建；可用 /screen 查看）"); return
                    await reply(chat_id, f"❌ 新建未完成：{str(e)[:200]}（可用 /screen 查看现场，或直接重新发 /new）"); return
                await reply(chat_id, f"✅ 全新的 {agent_runtime.display_name(bot)} 已就绪·空的（没注入任何文本·账号+目录已回名册默认）——现在直接发消息就注入进去"); return
            if cmd == "/cd":
                cur = await asyncio.to_thread(current_cwd, bot)
                if not arg:
                    # 无参 = 列【当前所在目录】的子目录带编号 → 回一个数字钻进去（手机零打字）
                    subs = await asyncio.to_thread(list_subdirs, cur)
                    up = str(Path(cur).parent).replace("\\", "/")
                    if not subs:
                        await reply(chat_id, md=f"📂 当前在 `{cur}`，下面没有子目录。\n`/cd ..` 上一级（`{up}`）· `/cd <名字/路径>` 跳别处"); return
                    await asyncio.to_thread(save_cd_pending, bot["name"], [p for _, p, _ in subs])
                    lines = "\n".join(f"`{i}` · {name} · {_fmt_ago(ts)}" for i, (name, _, ts) in enumerate(subs, 1))
                    await reply(chat_id, md=(
                        f"📂 **当前在** `{cur}`\n**子目录（按最近改动升序·最新沉底·回一个数字钻进去起会话）**：\n{lines}\n\n"
                        f"`/cd ..` 上一级 · `/cd <名字/路径>` 跳别处")); return
                if arg in ("..", "../", "..\\"):
                    # 上一级
                    up = str(Path(cur).parent).replace("\\", "/")
                    await asyncio.to_thread(clear_cd_pending, bot["name"])
                    await _do_cd(chat_id, up, reply); return
                # 带参先看「当前目录的直接子目录」(相对优先·`/cd compass` 从 Yoach 直进 Yoach/compass)
                cand = Path(cur) / arg
                if cand.is_dir():
                    await asyncio.to_thread(clear_cd_pending, bot["name"])
                    await _do_cd(chat_id, str(cand).replace("\\", "/"), reply); return
                # 否则按书签 / 全局模糊搜 / 绝对路径解析（跳到别处）
                status, payload = await asyncio.to_thread(resolve_cd_target, arg)
                if status == "none":
                    await reply(chat_id, f"❓ 当前目录没有「{arg}」子目录，全局也没找到。发 `/cd`（无参）看当前目录清单，或发绝对路径。"); return
                if status == "many":
                    await asyncio.to_thread(save_cd_pending, bot["name"], payload)
                    lines = "\n".join(f"`{i}` · {h}" for i, h in enumerate(payload, 1))
                    await reply(chat_id, md=f"🔀「{arg}」匹配到 {len(payload)} 个，直接回一个数字选：\n{lines}"); return
                await asyncio.to_thread(clear_cd_pending, bot["name"])
                await _do_cd(chat_id, payload, reply); return
            if cmd == "/help":
                cfg = load_cd_config()
                bm = " / ".join((cfg.get("bookmarks") or {}).keys()) or "（无）"
                cur = await asyncio.to_thread(current_cwd, bot)
                await reply(chat_id, md=(
                    "🤖 **可用命令**\n"
                    "· `/delivery` — 查看最近消息是否落盘、目标会话接收回执及正文核对\n"
                    "· `/cd` — 列【当前目录】子目录带编号 → 回数字【选中目录】（不立刻起会话）\n"
                    "· `/cd ..` 上一级 · `/cd <名字/路径>` 选别处（子目录/书签/任意路径·同样只选不起）\n"
                    "· `/account ccw2` — 【选】登录账号（cc/ccp/ccp2/cck/ccw/ccw2/ccw3/cx/cxp·直改默认·不立刻起）\n"
                    "· `/account ccw2 <目录>` — 一条命令同时选【账号+目录】（目录写法同 `/cd`）\n"
                    "· 💡 `/cd` 选目录、`/account` 选账号都【只是选·可叠加·互不清除】——**发你下一条正式消息时才真正起会话**（在选好的目录+账号冷启）\n"
                    "· `/clear` — 清空当前会话上下文\n"
                    "· `/screen` — 看现场\n"
                    "· `/model [名称|编号] [档位] [--global|--reset]` — 实时拉取当前平台可用模型与 effort 档位；无参发编号菜单（支持 `1 3`、`1.3` 或分步选）；默认仅隔离当前 bot，加 `--global` 写 profile 默认\n"
                    "· `/effort [档位|编号] [--global]` — 调整当前模型 effort 档位（无参发编号菜单；按当前平台模型动态校验）\n"
                    "· `/stop` — 打断当前任务（顺手清空输入框）\n"
                    "· `/close` — 关会话（顺手把临时切的账号切回名册默认）\n"
                    "· `/handoff [profile]`（=`/交接`）— **`/close` 的进阶版**：关掉当前会话 → 开一个**全新 context**\n"
                    "   → 让它先读懂最近会话链 + 调研 code base → **汇报后停下等你**。无参数保持账号；如 `/handoff cxp` 会切到 cxp，目录不变。\n"
                    "   💡 用在「当前 context 快满了，但要在这条线上开一个全新的重要任务」——\n"
                    "      既拿到干净上下文，又不丢前面聊出来的结论（尤其最后几轮那份还没定的方案）。\n"
                    "· `/new` — 起一个【全新空会话】·不注入任何文本（起在名册默认账号+目录·有活会话先关旧的）→ 停在就绪态，你自己发消息注入\n"
                    "· `/help` — 本帮助\n\n"
                    f"📂 **当前在** `{cur}`\n**书签**：{bm}（如 `/cd yoach` `/cd post`）")); return
            if cmd in ("/account", "/acc", "/账号"):
                aliases = agent_runtime.account_aliases()
                cur = agent_runtime.current_account(bot)
                lst = " · ".join(f"`{a}`" for a in aliases)
                default_acc = default_account()
                if not arg:
                    unregistered = await asyncio.to_thread(agent_runtime.unregistered_installed_platforms)
                    new_platform_line = ""
                    if unregistered:
                        pending = " · ".join(f"`{row['runtime']}`" for row in unregistered)
                        new_platform_line = f"\n🆕 **本机已装未登记平台**：{pending}（发 `/account <平台名>` 可直接登记接入）"
                    await reply(chat_id, md=(
                        f"🔑 **当前账号** `{cur}`（{agent_runtime.display_name(bot)}）· **名册默认** `{default_acc}`\n"
                        f"**可切**：{lst}{new_platform_line}\n"
                        f"`/account ccw2` —— **选**新号（**直改名册默认**·关旧会话；**不立刻起新会话**）。\n"
                        f"`/account ccw2 <目录>` —— 一条命令同时**选账号 + 选目录**（目录写法同 `/cd`：子目录名/书签/`..`/绝对路径）。\n"
                        f"💡 **懒启动**：`/cd` 选目录、`/account` 选账号都只是【选·可叠加·互不清除】——**发你下一条正式消息时才真正起会话**（在选好的目录 + 账号冷启·十几秒）。\n"
                        f"整桥重启/`/close` 都落在名册默认 `{default_acc}`（`/account` 改的就是它·要换再 `/account` 一次即可）。")); return
                # 拆 `<账号> [目录]`：第二段=可选目录（解析同 /cd）→ 一次重起里同时换账号+换目录，省掉「切完账号又得切目录、各重起一次」
                parts = arg.split(None, 1)
                al = parts[0].strip().lower()
                dir_arg = parts[1].strip() if len(parts) > 1 else ""
                auto_onboarded = False
                try:
                    agent_runtime.profile_spec(al)
                except agent_runtime.UnsupportedProfileRuntime as exc:
                    await reply(chat_id, f"⛔ {exc}")
                    return
                except KeyError:
                    outcome = await asyncio.to_thread(profile_bootstrap.onboard_account_if_available, al)
                    status = outcome.get("status")
                    if status == "onboarded":
                        auto_onboarded = True
                    elif status == "not_installed":
                        await reply(
                            chat_id,
                            f"❓ 平台 `{outcome['runtime']}`（{outcome['display_name']}）已受 Link16 支持，"
                            "但本机尚未安装该 CLI；请先按 SOP-100 安装后重试。",
                        )
                        return
                    elif status == "choose_existing":
                        existing_list = " · ".join(f"`{p}`" for p in outcome["profiles"])
                        await reply(
                            chat_id,
                            f"💡 平台 `{outcome['runtime']}` 本机已有账号：{existing_list}，请直接发 `/account <账号名>` 切换。",
                        )
                        return
                    elif status == "needs_choice":
                        choice_list = " · ".join(f"`{c}`" for c in outcome["choices"])
                        await reply(
                            chat_id,
                            f"🆕 平台 `{outcome['runtime']}` 本机已安装但尚未登记账号；发 `/account <选项>` 可直接登记并切换：{choice_list}",
                        )
                        return
                    elif status == "error":
                        await reply(
                            chat_id,
                            f"⛔ 尝试登记本机新平台 `{al}` 失败，未切账号、未关闭当前会话：{outcome.get('message', '')}",
                        )
                        return
                    else:
                        await reply(chat_id, f"❓ 没有账号别名「{al}」。可选：{lst}")
                        return
                # 同 worker_cmd（agent_runtime.py）：桥只把命令写进 wmux 终端、不自己执行，
                # 所以开机计划任务那份精简 SHELL/PATH 不该否决一个静态资产完好的 profile。
                # 真正的 CLI/shell 就绪由 wmux 终端 + ready probe 验（PLAN-924 契约）。
                doctor = await asyncio.to_thread(
                    agent_runtime.profile_doctor, al, check_execution_env=False
                )
                if not doctor["ok"]:
                    await reply(
                        chat_id,
                        f"⛔ profile `{al}` 本机不可用，未切账号、未关闭当前会话："
                        + "；".join(doctor["errors"]),
                    ); return
                if al == cur and not dir_arg:
                    await reply(chat_id, f"✅ 已经在 `{al}` 账号上了，无需切换（要顺带换目录就 `/account {al} <目录>`）"); return
                cur_dir = await asyncio.to_thread(current_cwd, bot)   # 当前所在目录（可能 /cd 过）
                # ① 先把目标目录解析出来（带目录参=同时切目录·写法同 /cd；不带=留在当前目录）
                target_dir, cd_pending = cur_dir, None
                if dir_arg:
                    if dir_arg in ("..", "../", "..\\"):
                        target_dir = str(Path(cur_dir).parent).replace("\\", "/")
                    else:
                        cand = Path(cur_dir) / dir_arg                # 相对优先：当前目录的直接子目录
                        if cand.is_dir():
                            target_dir = str(cand).replace("\\", "/")
                        else:
                            status, payload = await asyncio.to_thread(resolve_cd_target, dir_arg)  # 书签/全局模糊/绝对路径
                            if status == "none":
                                await reply(chat_id, f"❓ 账号 `{al}` 没问题，但目录「{dir_arg}」当前目录下没有、全局也没找到。先 `/account {al}` 单切账号，或换个目录名/绝对路径。"); return
                            if status == "many":
                                cd_pending = payload                 # 目录歧义 → 账号先切好，列编号让你回数字定目录
                            else:
                                target_dir = payload
                else:
                    # 无目录参 + 当前有 `/cd` 编号待选 → 复用那份清单：账号切好后回数字，就用【新账号】在你选中的目录起会话。
                    # （流程：`/cd` 列编号 → `/account ccw3`【先不起会话】→ 回数字，一次重起里账号+目录一起办。
                    #  解决「又要切账号、又要走 /cd 交互选目录」——以前先输哪个哪个就立刻起会话、且 /account 会把 /cd 待选清掉。）
                    _outstanding = await asyncio.to_thread(load_cd_pending, bot["name"])
                    if _outstanding:
                        cd_pending = _outstanding
                # ② 先持久化 profile；失败则保持当前 bot/session 原样。
                try:
                    await asyncio.to_thread(agent_runtime.persist_account, bot["name"], al)
                except Exception as _pe:
                    await reply(
                        chat_id,
                        f"⛔ profile `{al}` 名册写入失败，未切账号、未关闭当前会话：{_pe}",
                    ); return
                # ③ 持久化成功后再关旧会话并切内存对象。
                await asyncio.to_thread(close_session_runtime, bot)
                label = agent_runtime.apply_account(bot, al)          # 原地改 bot dict 账号/runtime
                account_default.clear(); account_default.update(agent_runtime.account_snapshot(bot))  # /close 也切回【新】默认
                # ④ 目录歧义：profile 已切·存编号待选 → 回数字时用新 profile。
                if cd_pending is not None:
                    # 账号已选·列编号待选 → 回数字走 _do_cd 暂存目录(用新账号在选中目录懒启动)·都【不起会话】
                    _merge_session(bot["name"], {"profile": al, "pty": None, "workspace_id": None, "jsonl": None, "daemon_fp": None})
                    await asyncio.to_thread(save_cd_pending, bot["name"], cd_pending)
                    lines = "\n".join(f"`{i}` · {h}" for i, h in enumerate(cd_pending, 1))
                    _src = (f"目录「{dir_arg}」匹配到 {len(cd_pending)} 个" if dir_arg
                            else f"刚才 `/cd` 列的 {len(cd_pending)} 个子目录还在")
                    await reply(chat_id, md=(
                        f"🔑 账号已选 `{al}`（{label}）· **会话还没起**。{_src}，回一个数字选目录，再发你的正式消息就用新账号在那儿起会话：\n{lines}\n\n"
                        f"（不挑目录就直接发消息，我在当前目录用新账号 `{al}` 起）")); return
                await asyncio.to_thread(clear_cd_pending, bot["name"])   # 防旧编号待选残留误用
                # ⑤ 只暂存 profile(+ 带目录参则连目录一起)·【不起会话】。
                patch = {"profile": al, "pty": None, "workspace_id": None, "jsonl": None, "daemon_fp": None}
                if dir_arg:
                    patch["cwd"] = str(target_dir).replace("\\", "/")
                _merge_session(bot["name"], patch)
                staged_dir = str(target_dir).replace("\\", "/") if dir_arg else cur_dir
                moved = bool(dir_arg) and not _same_dir(target_dir, cur_dir)
                onboard_note = "（已自动登记本机新平台并安装桥接配置）" if auto_onboarded else ""
                await reply(chat_id, (
                    f"🔑 已选账号 `{al}`（{label}）{onboard_note}· 目录 `{staged_dir}`{'（新目录）' if moved else ''} · **会话还没起** —— "
                     f"发下一条正式消息我就用它起会话。**已写入名册 profile**（`/close`/整桥重启都落在 `{al}`）")); return
            # 非 bridge 命令 → 当 agent CLI 自己的 slash command 转发进会话。
            # Codex 兼容：只有 `/name` 确实命中一个已安装 skill 时，才转成 `$name`；
            # /resume /rename /model /compact 等 Codex 原生命令仍 verbatim。
            # Claude 一律 verbatim，绝不缀 [飞书] 标记，否则行首不是「/」→ CC 不认。
            if not alive:
                await reply(chat_id, "🛌 你还没有会话——先发句话起会话，再发 slash command"); return
            forwarded = agent_runtime.codex_skill_invocation(
                bot, text, cwd=await asyncio.to_thread(current_cwd, bot)
            ) or text
            await asyncio.to_thread(wmux, "send", rec["pty"], forwarded, "--allow-ws", rec["workspace_id"])
            await asyncio.to_thread(wmux, "enter", rec["pty"], "--allow-ws", rec["workspace_id"])
            if forwarded != text:
                await reply(chat_id, f"🧩 已把 `{cmd}` 转成 Codex skill `{forwarded.split()[0]}` 并转发"); return
            await reply(chat_id, f"⏎ 已把 `{cmd}` 原样转发给 {agent_runtime.display_name(bot)}（slash command）"); return

        async def on_message(msg):
            sender = (msg.sender.open_id or "") if msg.sender else ""
            raw_text = msg.content_text or ""
            text = raw_text.strip()
            is_group = getattr(msg, "chat_type", "") == "group"
            if is_group:
                if not getattr(msg, "mentioned_bot", False):
                    return
                for m in (msg.mentions or []):
                    text = text.replace(getattr(m, "key", "") or "", "")
                text = text.replace(bot["at_name"], "").strip()
                # Peer requests and correlated results both enter the session.
                # The pinned A2A route below returns requests to peer, while
                # reply_to results are consumed without echo or owner DM.
                #   ⇒ 反射性回复到不了 peer → 死循环【结构上】没了。删掉了整套熔断/静音/结束工具（不需要兜底）。
            resources = list(getattr(msg, "resources", []) or [])   # 入站附件（图/文件/音视频）· SDK 给 file_key+type
            # 鉴权：群 = 你建的可信空间 → 群内(你 / 同群 peer bot)放行·且【绝不】在群消息里 auto-claim owner
            #   （否则 peer @ 会夺 owner 并把回信目标改成 bot → 不可达·2026-06-18 实证 bug）；私聊 = 老规矩白名单/owner。
            if not is_group and not is_allowed(bot, sender):
                blog(bot["name"], f"拒绝 open_id={sender}（非主人/非白名单）: {text[:50]!r}")
                return
            # accepted inbound 的持久真源：在 slash / session spawn / 附件下载 / TUI 注入之前同步落盘。
            # 群未@与未授权 DM 已在上面返回，不扩大留存范围；file_key/raw payload 不进账本。
            try:
                bridge_inbound.append_message(
                    STATE_DIR, bot["name"], msg, raw_text=raw_text, text=text
                )
            except Exception as ledger_error:  # noqa: BLE001 — 处理继续，但必须把留存故障显式打进桥日志
                blog(bot["name"], f"⚠️ 入站账本写入失败 message_id={getattr(msg, 'id', '')}: "
                                  f"{type(ledger_error).__name__}: {str(ledger_error)[:180]}")
            # 交互卡片被转发进来 → 飞书只递【占位】：content_text="[interactive]" 或正文被替换成「请升级至最新版本客户端」。
            # 卡片真内容飞书【不下发给 bot】——2026-07-10 实测钉死：user_dsl 已不随转发下发(连自家卡/同会话/几十秒前都没有)、
            # 占位图 resources 下载报 14005(跨/同 app 都 Resource Deleted)、get-message 只回占位。→ 归一化成空，让它走下面
            # 「没正文」那条【可操作回执】路（截图 / 复制文字 / 让我翻历史），而不是把 "[interactive]" 干灌进会话让对端一脸懵。
            _card_placeholder = (text == "[interactive]") or ("请升级至最新版本客户端" in text)
            if _card_placeholder:
                text = ""
            if not text and not resources:
                # 没文本也没附件：多半是【转发的交互卡片 / 特殊类型】，SDK 主 content_text 解析为空。
                # 旧版在这里静默 return = 黑洞(你转发卡片那边啥都收不到·2026-06-16 实证)。改：
                # ① 先取 SDK 兜底文本 safe_content_text（卡片走 interactive 深walk / 转发走 merge_forward 抓取）；
                # ② 仍空就【回执告诉你收到了什么类型】(raw_content_type)·绝不再静默吞。
                text = (getattr(msg, "safe_content_text", "") or "").strip()
                if text == "[interactive]" or "请升级至最新版本客户端" in text:
                    text = ""                                  # SDK 兜底文本又是占位 → 同样当空，别让占位漏下去
                if not text:                                   # 转发的交互卡片 → 挖 user_dsl 真内容 → 注入终端
                    fwd = _forwarded_card_text(msg)
                    if fwd:
                        text = "📨 [转发的卡片]\n" + fwd
                        blog(bot["name"], f"[{(msg.id or '')[-6:]}] 转发卡片 user_dsl 解析成功({len(fwd)}字)→注入终端")
                if not text:
                    rct = getattr(msg, "raw_content_type", "") or "未知类型"
                    # raw_content_type 都空 = SDK 没认出类型 → 抓【原始飞书事件 payload】落盘，离线看真实
                    # message_type/content（搞清「转发卡片到底是什么」的唯一线索·2026-06-16）。
                    try:
                        with open(STATE_DIR / f"_bridge_unparsed_{bot['name']}.jsonl", "a", encoding="utf-8") as _f:
                            _f.write(json.dumps({
                                "id": msg.id, "rct": rct, "ts": int(time.time()),
                                "content_cls": type(getattr(msg, "content", None)).__name__,
                                "safe": getattr(msg, "safe_content_text", ""),
                                "raw": getattr(msg, "raw", {}),
                            }, ensure_ascii=False, default=str) + "\n")
                    except Exception:  # noqa: BLE001
                        pass
                    thumbs_up(channel, msg.id, bot["name"])
                    blog(bot["name"], f"[{(msg.id or '')[-6:]}] 收到{'卡片占位' if _card_placeholder else '无文本'}消息 type={rct} → 回执+抓raw落盘(不静默吞)")
                    if _card_placeholder:
                        await reply(msg.chat_id, (
                            "📩 我收到一张【卡片】，但飞书没把卡里的文字交给我——这是飞书对卡片消息的硬限制："
                            "卡片正文只留在飞书服务器渲染给人看，转发进来只剩占位，**跨会话 / 跨应用 / 连转发我自己发的卡都读不到**（我这边已实测钉死）。\n"
                            "要我读到内容，任选一条：\n"
                            "① 把卡片【截图】发我 —— 图片我能看（最省事，任何卡都行）；\n"
                            "② 长按卡片【复制文字】，粘贴成普通消息发我；\n"
                            "③ 如果这是我、或别的 bot 以前发的（哪怕是很久以前、已关掉的会话）——直接说「找一下你之前发我的关于 X 的那条」，"
                            "我从本地收发记录里给你翻出来（我们把每条发出去的消息都存了盘，不靠会话记忆）。"))
                    else:
                        await reply(msg.chat_id, f"📩 收到你一条「{rct}」消息，但没解析出文字（多半是没有文字的卡片/特殊格式）。我已把它的原始结构记下来分析——你把要点转成文字、或截图发我就能马上处理。")
                    return
            tid = (msg.id or "")[-6:] or str(int(time.time()))[-6:]   # 贯穿本条消息全链路的 trace id
            blog(bot["name"], f"[{tid}] 收到 {sender}: {text[:80]!r}")
            # 持久化 DM 坐标（给主动推送 send CLI + 镜像器目标用 · _merge 不覆盖 pty/jsonl/mirror）
            # 🚨 只在【私聊】里存（2026-08-02 根治 taoci-7 刷群）：群消息的 sender 是【@我的那个人/那个 peer bot】，
            #   把它当 DM 坐标存下来 = 给 mirror_target 埋雷 —— 它的兜底链是
            #   `load_owner() or sess["open_id"] or sess["chat_id"]`，新 bot 没 owner 文件时就直接取到
            #   【peer bot 的 open_id】→ bot 给 bot 发私聊 → 飞书 230013 "Bot has NO availability to this user"
            #   （非 retryable）→ 旧版 guaranteed_send 退 webhook → 消息全刷进群。实证：taoci-7/8/9/10 建号起就这样，
#   （那条 webhook 兜底已于 2026-08-30 整个拆除，现在发不到就是发不到、如实记账）
            #   57720 次 230013、767 条刷进交流水吧；而 taoci-4/5/6 在主人 DM 过它们（2026-07-30 12:51 自动认主人）
            #   之后 230013 当场归零 —— 同一份代码，差别只在「有没有 owner 文件」。
            #   is_allowed 早就【绝不在群消息里 auto-claim owner】(2026-06-18 修)，但这条 _merge_session 是同一个坑的
            #   后门：owner 文件守住了，会话 open_id 没守住，兜底链照样把 peer 当主人。这次把后门一起焊死。
            #   群坐标一律不进 DM 坐标：三个消费方(mirror_target / send CLI / 文档授权)要的都是【主人的私聊坐标】。
            if not is_group:
                _merge_session(bot["name"], {"chat_id": msg.chat_id, "open_id": sender,
                                             "chat_updated": int(time.time())})
            elif not load_owner(bot["name"]):
                # 群里被 @、却还没认过主人 → 说清楚（否则回信无处可投·只会静默降级刷群）。
                blog(bot["name"], "⚠️ 本 bot 还没认主人(无 owner 文件)且只在群里被 @ 过 —— "
                                  "普通回复(route=p2a)无处可投·请主人【私聊它一句】完成认主(SOP-125)")
            # 回信路由 per-turn：回址焊进消息末尾信封 + UserPromptSubmit hook 取【最末】信封→turn-route·不存 session 级 reply_dest（长 turn 交错会串台·见 ARCH-110 §2.5.1）
            if not agent_runtime.uses_app_server(bot) or text.startswith('/'):
                thumbs_up(channel, msg.id, bot["name"])

            # 🔒 串行化：同一 bot 同时收到多条消息时一条一条处理，防「并发注入交错 + ensure_session race」
            # （Zara 式「运行中的消息排队下一轮」· 2026-06-15 实证：连发两条，第二条的回复被冲掉没发回）。
            arrived_at = getattr(msg, 'link16_received', time.time())
            async with msg_lock:
                bot['_update_progress'] = _update_progress_callback(channel, msg.chat_id, bot['name'])
                text = _unmangle_slash(text)      # 修 Git-Bash 把 /close 改写成 C:/Program Files/Git/close
                peer_request = _peer_slash_request(text, bot["name"]) if is_group else None
                if peer_request:
                    peer, command = peer_request
                    cmd = command.split()[0].lower()
                    durable_inbox.boundary(msg.id)
                    try:
                        app_event = getattr(msg, "link16_sender_type", None)
                        is_app = app_event in {"app", "bot"} if app_event else getattr(msg.sender, "is_bot", False)
                        authenticated = (is_app and not resources and
                                         await asyncio.to_thread(_verify_peer_app, bot, peer, msg.id, msg.chat_id, text))
                    except (OSError, ValueError, RuntimeError, KeyError, SystemExit):
                        authenticated = False
                    if not authenticated:
                        receipt(bot["name"], {"tid": tid, "kind": "slash_denied", "cmd": cmd,
                                              "reason": "应用身份未核实", "mid": msg.id, "delivered": False})
                        await reply(msg.chat_id, "已拒绝控制请求，未核实发信应用。")
                        return
                    results = []

                    async def collect_result(_chat_id, text=None, md=None):
                        results.append(md if md is not None else text)

                    if cmd.lstrip("/") in _GATED_CAPS or cmd in ("/help", "/screen"):
                        await handle_slash(msg.chat_id, command, sender=sender, from_group=True,
                                           arrived=time.time(), inbound_id=msg.id, verified_peer=peer, verified_app=authenticated,
                                           created=bridge_inbound.event_ts(getattr(msg, "create_time", None), 0.0),
                                           reply=collect_result)
                    else:
                        results.append(f"未登记的跨 bot 控制命令：{cmd}")
                    route = {"kind": "a2a", "peer": peer, "mid": msg.id, "dest": msg.chat_id, "control_reply": True}
                    if sender and re.fullmatch(r"ou_[A-Za-z0-9]+", sender):
                        route["at"] = sender
                        route["verified_at"] = True
                    fragment = {"fragment_id": f"peer-command:{bot['name']}:{msg.id}"}
                    await _deliver_peer_result(bot["name"], results[-1] if results else "请在目标会话核对执行结果",
                                               route, "answer", fragment)
                    return
                if text.startswith("/"):
                    durable_inbox.boundary(msg.id)
                    await handle_slash(msg.chat_id, text, sender=sender, from_group=is_group,
                                       arrived=arrived_at, inbound_id=msg.id,
                                       created=bridge_inbound.event_ts(getattr(msg, "create_time", None), 0.0))
                    return
                import model_catalog
                _mp = await asyncio.to_thread(
                    model_catalog.load_pending, STATE_DIR, bot["name"], chat_id=msg.chat_id, sender=sender,
                )
                if _mp:
                    _picked = model_catalog.parse_picker_reply(text)
                    if _picked is None:
                        await asyncio.to_thread(model_catalog.clear_pending, STATE_DIR, bot["name"])
                    else:
                        durable_inbox.boundary(msg.id)
                        _kind, _a, _b = _picked
                        if _kind == "cancel":
                            await asyncio.to_thread(model_catalog.clear_pending, STATE_DIR, bot["name"])
                            await reply(msg.chat_id, "❎ 已取消模型/档位选择。")
                            return
                        _p_runtime = _mp.get("runtime") or agent_runtime.runtime_name(bot)
                        _p_profile = _mp.get("profile") or agent_runtime.current_account(bot)
                        _p_home = agent_runtime.profile_spec(_p_profile).home_path
                        _p_scope = _mp.get("scope") or "bot"
                        _p_cat = _mp.get("catalog") or {}
                        _p_mode = _mp.get("mode") or "model"
                        try:
                            if _p_mode == "effort_for_model" and _kind == "single":
                                _sel = model_catalog.resolve_selection(
                                    _p_cat, str(_mp.get("model_index") or ""), str(_a), allow_partial=False,
                                )
                            elif _kind == "pair":
                                _sel = model_catalog.resolve_selection(
                                    _p_cat, str(_a), str(_b), allow_partial=False,
                                )
                            else:
                                _sel = model_catalog.resolve_selection(
                                    _p_cat, str(_a), None, allow_partial=True,
                                )
                        except model_catalog.SelectionError as _exc:
                            await reply(msg.chat_id, f"❓ {_exc}；请重新回复合法编号，或回 `0` 取消。")
                            return
                        if not _sel.get("complete"):
                            _entry = _sel["model_entry"]
                            await asyncio.to_thread(
                                model_catalog.save_pending,
                                STATE_DIR,
                                bot["name"],
                                {
                                    "mode": "effort_for_model",
                                    "model_index": _entry["index"],
                                    "scope": _p_scope,
                                    "chat_id": msg.chat_id,
                                    "sender": sender,
                                    "runtime": _p_runtime,
                                    "profile": _p_profile,
                                    "catalog": _p_cat,
                                },
                            )
                            await reply(
                                msg.chat_id,
                                md=model_catalog.format_effort_menu(
                                    bot=bot["name"], profile=_p_profile, entry=_entry, scope=_p_scope,
                                ),
                            )
                            return
                        await asyncio.to_thread(model_catalog.clear_pending, STATE_DIR, bot["name"])
                        _rec = load_session(bot["name"])
                        _alive = bool(_rec and _rec.get("pty") and await asyncio.to_thread(wmux_session.pty_alive, _rec["pty"]))
                        await _apply_model_selection(
                            msg.chat_id, _p_runtime, _p_profile, _p_home, _sel,
                            scope=_p_scope, alive=_alive, rec=_rec, respond=reply,
                        )
                        return
                # /cd 编号待选：上条 `/cd` 列了编号清单 → 本条若是纯数字就切目录；非数字=改主意，清掉待选照常处理
                _cdp = await asyncio.to_thread(load_cd_pending, bot["name"])
                if _cdp:
                    _m = re.fullmatch(r"\s*(\d{1,3})\s*", text)
                    if _m:
                        durable_inbox.boundary(msg.id)
                        await asyncio.to_thread(clear_cd_pending, bot["name"])
                        _idx = int(_m.group(1))
                        if 1 <= _idx <= len(_cdp):
                            blog(bot["name"], f"[{tid}] 📂 /cd 编号 {_idx} → {_cdp[_idx-1]}")
                            await _do_cd(msg.chat_id, _cdp[_idx-1])
                        else:
                            await reply(msg.chat_id, f"🔢 编号超范围（共 {len(_cdp)} 个）。再发 `/cd` 看清单。")
                        return
                    await asyncio.to_thread(clear_cd_pending, bot["name"])
                peer_route = None
                try:
                    network = await asyncio.to_thread(
                        network_route.ensure_agent_proxy,
                        apply=True,
                        runtime=agent_runtime.runtime_name(bot),
                    )
                    if network.get("status") == "recovered":
                        blog(bot["name"], network["detail"])
                    rec = load_session(bot["name"])
                    # 预热提示：用 _reuse_check（与 ensure_session 同判据·含 daemon 重启指纹 + agentName 死壳）
                    # Rebuilding a terminal does not necessarily create a new native conversation.
                    reusable, ws_present, _ = await asyncio.to_thread(_reuse_check, bot, rec)
                    if not reusable and not (rec or {}).get("pending_launch"):
                        if network.get("status") == "listening" and agent_runtime.uses_overseas_proxy(bot):
                            egress = await asyncio.to_thread(
                                network_route.diagnose_proxy_egress, network.get("proxy")
                            )
                            if isinstance(egress, dict) and egress.get("ok") is False:
                                raise network_route.AgentProxyUnavailable(egress["detail"])
                        # 让用户一眼看出用【哪个账号 + 哪个目录】起会话·各自标「默认 / 已切」（ensure_session 实际就在 current_cwd 起）
                        _dir = await asyncio.to_thread(current_cwd, bot)
                        _acc_lbl, _dir_lbl = runtime_labels(_dir)
                        await reply(msg.chat_id,
                                    (f"♻️ 运行窗口已失效，正在用账号 {_acc_lbl} · 目录 {_dir_lbl} 重新启动 {agent_runtime.display_name(bot)}；仅同一次 Wmux 运行中的有效记录会接回原对话。"
                                     if ws_present else
                                     f"⏳ 正在用账号 {_acc_lbl} · 目录 {_dir_lbl} 启动 {agent_runtime.display_name(bot)}；仅同一次 Wmux 运行中的有效记录会接回原对话。"))
                    try:
                        ws, pty, created, pinned = await asyncio.to_thread(ensure_session, bot)
                    except Exception as exc:
                        if isinstance(exc, (bridge_inbox.RetryableHandoffError, network_route.AgentProxyUnavailable)) or wmux_session.transport_unavailable(exc):
                            raise  # Local transport is recoverable before terminal submission.
                        raise bridge_inbox.NonRetryableHandoffError(str(exc)) from exc
                    # 入站附件：真下载字节到 inbox，注入【本地路径】而非 SDK 的 `![image](key)` 占位。
                    # download_resource_to_file 带 message_id → 走 im/v1/messages/{id}/resources（入站正确端点·非 image.get）。
                    caption = _strip_media_markup(text)
                    if resources:
                        inbox = _inbox_dir(bot["name"])
                        saved = []
                        for r in resources:
                            try:
                                p = durable_inbox.resource(msg.id, r.file_key)
                                if not p:
                                    raw_type = getattr(r, "type", None) or "file"
                                    dest = durable_inbox.resource_dir(inbox, msg.id, r.file_key)
                                    if _message_resource_type(raw_type) == "image":
                                        p = await channel.download_resource_to_file(
                                            r.file_key, resource_type="image", message_id=msg.id,
                                            dest_dir=dest,
                                            file_name=(getattr(r, "file_name", None) or None))
                                    else:
                                        # Files/audio/video go through the Range-chunked downloader
                                        # (Feishu refuses whole-file GET at >=100 MB).
                                        p = await asyncio.to_thread(
                                            _download_message_resource,
                                            bot["app_id"], bot["app_secret"], msg.id, r.file_key,
                                            resource_type=raw_type, dest_dir=dest,
                                            file_name=(getattr(r, "file_name", None) or None),
                                        )
                                    durable_inbox.resource(msg.id, r.file_key, p)
                                saved.append(str(p))
                                blog(bot["name"], f"[{tid}] 📎 收下 {getattr(r, 'type', '?')} → {p}")
                            except Exception as de:  # noqa: BLE001 — 单个附件下载失败不致命
                                raise RuntimeError(f"附件尚未下载完成，消息保留待办：{type(de).__name__}") from de
                        if saved:
                            block = "📎 收到 %d 个附件（已存本地·可直接 Read·按需移到目标资产目录）：\n%s" % (
                                len(saved), "\n".join(f"· {s}" for s in saved))
                            text = (caption + "\n\n" + block).strip() if caption else block
                        else:
                            text = (caption + "\n\n[附件下载失败·见桥日志]").strip() if caption else "[收到附件但下载失败·见桥日志]"
                    else:
                        text = caption        # 纯文本：占位剥离对普通文本是 no-op·行为不变
                    # 会话停在交互 picker？→ 不读屏：读 PreToolUse 写的结构化状态(drainer 落的 bridge-picker-<bot>.json)，
                    # 把回复解析成「每问选哪项/打什么字」→ 开环驱动按键(不当普通消息注入·不钉 jsonl)·ARCH-101 §2.10。
                    _pk = bridge_outbox.picker_load(str(STATE_DIR), bot["name"])
                    # Y1 死会话残留 picker 闸（2026-06-22 catvpn 实证·ARCH-101 §2.10 B-1.5）：created=True =
                    # 旧会话已失效·上面刚重生新会话（1215 已告知你「会话已失效·起新的」）→ 这个 picker 必是
                    # 【已死会话】留下的（新会话刚生·啥都没跑过·不可能写过 picker）。绝不能驱动进新会话，否则你这条
                    # 新消息会被当成对那道【废题】的答案、被打成「选项 K+1·自己打字」劫持注入（catvpn 实证）。
                    # 作废它·本条按普通新消息处理。会话活着复用(created=False)时此闸不触发 → 正常答题路径一行不变·零回归。
                    if _pk and created:
                        bridge_outbox.picker_clear(str(STATE_DIR), bot["name"])
                        blog(bot["name"], f"[{tid}] 🗑 丢弃死会话残留 picker（旧会话已失效·已重生）·本条按新消息处理")
                        _pk = None
                    if _pk:
                        answers, perr = bridge_outbox.parse_picker_reply(text, _pk)
                        if perr:                                  # 解析不出（数字超界/题数对不上）→ 说清楚让你重回
                            await reply(msg.chat_id, "🅰️ " + perr)
                            return
                        # _drive_picker 现在【闭环校验提交】：True=确认屏消失(已真提交)·False=重按多次仍卡确认屏。
                        durable_inbox.boundary(msg.id)
                        _ok = await asyncio.to_thread(_drive_picker, pty, ws, answers, _pk)
                        blog(bot["name"], f"[{tid}] 🅰️ picker 驱动 {'✓提交校验通过' if _ok else '✗仍卡确认屏'} · {answers}")
                        if _ok:
                            await reply(msg.chat_id, "✓ 已替你选并提交")
                        else:
                            # 诚实：闭环校验没确认提交(可能卡确认屏/驱动没走完)→ 不再谎报「已提交」(2026-06-19 issue②c)。
                            await reply(msg.chat_id, "⚠️ 替你按了键但**没能确认提交成功**（可能卡在 Submit answers 确认屏）·去终端看一眼·或直接把答案重发一次")
                        return
                    # Explicit "choose your own effort" runs a separate short Codex
                    # classification turn before this task is handed to the TUI.
                    # An active turn cannot change its own effort through turn/steer.
                    temporary_effort = None
                    if agent_runtime.runtime_name(bot) == "codex":
                        import bridge_effort
                        import bridge_effort_auto
                        if bridge_effort_auto.requested(text):
                            profile = agent_runtime.current_account(bot)
                            ready = codex_startup.read_state(
                                STATE_DIR / f"bridge-codex-app-ready-{bot['name']}.json")
                            if not (ready.get("effort_contract") == bridge_effort.CONTRACT
                                    and ready.get("profile") == profile
                                    and codex_startup.ready(ready, bot=bot["name"])):
                                durable_inbox.boundary(msg.id)
                                await reply(msg.chat_id, "⛔ 当前 Codex worker 尚不支持一次性 effort。"
                                                         "这条任务没有注入；下次正常新建会话后请重发原消息。")
                                return
                            try:
                                activity = await asyncio.to_thread(bridge_activity.read_activity, STATE_DIR, bot)
                                if activity.get("state") != "idle":
                                    raise RuntimeError("当前回合未确认空闲，不能中途选档")
                                screen = await asyncio.to_thread(read_screen, pty, None)
                                if not any("› Ask Codex to do anything" in line for line in screen.splitlines()[-20:]):
                                    raise RuntimeError("当前会话不是空闲输入框，不能为正在执行的回合选档")
                                model = await asyncio.to_thread(
                                    bridge_effort.profile_model, agent_runtime.profile_spec(profile).home_path)
                                level = await asyncio.to_thread(bridge_effort_auto.choose, profile, model, text)
                                temporary_effort = await asyncio.to_thread(
                                    bridge_effort.select_next, STATE_DIR, bot["name"], profile, level,
                                    message_id=msg.id)
                            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                                durable_inbox.boundary(msg.id)
                                await reply(msg.chat_id, f"⛔ 自动选档未完成：{exc}。"
                                                         "这条任务没有注入；请检查会话空闲状态后重发。")
                                return
                            blog(bot["name"], f"[{tid}] 🧠 已为消息 {msg.id} 选择一次性 effort {level}；"
                                              "等待 turn/start 接受，profile 默认未修改")
                            await reply(msg.chat_id, f"🧠 已为这条任务选择一次性 {level}，等待新回合接受；"
                                                     "你的默认设置保持不变。")
                    # 标记 = 结构化元数据信封（2026-06-29 重构·把「回址」焊进消息本体，根治会过期的旁路便签）。
                    #   人读：from=<谁> to=<本bot> via=<DM|群>  ·  机器路由：route=<p2a|a2a>[ dest=<chat_id> at=<open_id>]
                    # hook(bridge_userprompt) 直接从【本条消息】解析 route → 每条消息自带回址、按消息原子化，
                    # 绝不再串台/过期。根因(实证 2026-06-29)：旧 next-route 便签是 per-bot 旁路文件，群消息那轮没消费
                    # 就被后来的 DM 误吃——一张 21h 前的群便签被注册 DM 踩中→回复漏进群+@错 bot。信封把回址跟消息绑死。
                    # 旧 [飞书_from_X_to_Y] 若已在 text（send_feishu_msg a2a 发信方盖章）保留它给人读，再补信封承担路由。
                    # A2A identity is independent of transport. The existing
                    # from/to stamp may carry reply_to=<original mid>: results
                    # still enter the session but never trigger automatic echo/DM.
                    env_route = "route=p2a"
                    if is_group:
                        _gid = getattr(msg, "chat_id", "") or ""
                        _gname = _group_display(_gid)                          # via=<群名>（名册·API 源头·ARCH-140 §7）
                        via_disp = f"群:{_gname}" if _gname else "群"
                        from_disp = a2a_from_name(text, sender or "agent")     # peer bot(有戳) → 戳/名册解出名字
                        peer_route = turn_delivery_guard.peer_route_from_message(
                            text, dest=_gid, at=sender, mid=msg.id,
                        )
                        sender_is_bot = a2a_anti_loop.is_bot_sender(msg, text=text)
                        is_card_inbound = bool(
                            _card_placeholder or getattr(msg, "raw_content_type", "") == "interactive"
                        )
                        if peer_route:
                            env_route = turn_delivery_guard.envelope_fields(peer_route)
                        if sender_is_bot and _gid:
                            a2a_anti_loop.record_inbound_bot_message(
                                STATE_DIR,
                                bot["name"],
                                chat_id=_gid,
                                peer_id=(peer_route.get("peer") if peer_route else sender),
                                is_card=is_card_inbound,
                                mid=msg.id or "",
                            )
                            if (not _A2A_FROM_RE.search(text or "")) and sender:
                                from_disp = a2a_from_name(text, sender) or sender
                                env_route = (
                                    f"route=p2a-ext dest={_gid} at={sender} bot=1"
                                    + (" bot_card=1" if is_card_inbound else "")
                                )
                        elif (not _A2A_FROM_RE.search(text or "")) and sender and _gid:
                            a2a_anti_loop.record_human_reset(STATE_DIR, bot["name"], chat_id=_gid)
                            from_disp = (await asyncio.to_thread(_resolve_person, sender, _gid, bot)) or sender
                            env_route = f"route=p2a-ext dest={_gid} at={sender}"
                    else:
                        from_disp, via_disp = "host", "DM"
                    # Resolve sender/route from the original before replacing it
                    # with a file pointer, so multiline A2A retains its identity.
                    text, file_reason = _prepare_tui_text(bot["name"], msg.id, text, runtime_bot=bot)
                    if file_reason:
                        blog(bot["name"], f"[{tid}] 📄 {file_reason}，原文已存入消息专属 inbox 文件")
                    # Keep the Codex envelope ASCII-delimited for exact native receipts.
                    separator = " " if file_reason or agent_runtime.uses_app_server(bot) else " · "
                    marker = f"{text} [飞书 from={from_disp} to={bot['name']} via={via_disp}{separator}{env_route} mid={msg.id}]"
                    # 注入前快照各 jsonl mtime → _resolve_jsonl 据此辨「被本次注入唤醒的会话」（防旁观会话串台）
                    pins_jsonl = bool(agent_runtime.runtime_spec(bot).pins_jsonl)
                    pre = ({str(p): mt for p, mt in await asyncio.to_thread(_project_jsonls, bot)}
                           if pins_jsonl else {})
                    inject_wall = time.time()
                    target_session = _codex_startup_record(bot).get("thread_id")
                    handoff = (dict(workspace_id=ws, pty=pty,
                                    profile=agent_runtime.profile_name(bot, required=True),
                                    chat_id=msg.chat_id)
                               if agent_runtime.uses_app_server(bot) else None)
                    _check_startup_cancelled(bot)
                    _obx_path = bridge_outbox.outbox_path(str(STATE_DIR), bot["name"])
                    _obx_size0 = os.path.getsize(_obx_path) if os.path.exists(_obx_path) else 0
                    if peer_route and not peer_route.get("reply_to"):
                        a2a_delivery_guard.record_inbound_request(
                            STATE_DIR, bot["name"], peer_route, outbox_size=_obx_size0,
                        )
                    durable_inbox.boundary(msg.id, prompt=marker, session=target_session, handoff=handoff)
                    inject_ok = await asyncio.to_thread(
                        _inject, pty, ws, marker, idle_bot=bot if temporary_effort else None,
                        runtime_bot=bot, on_submitted=lambda: durable_inbox.handoff_observe(
                            msg.id, '已按 Enter 提交，等待 Codex 接收', enter=True))
                    if not inject_ok:      # §2.12b 第三层·极兜底：闭环重按 N 次仍卡输入框 → 喊主人·绝不静默
                        blog(bot["name"], f"[{tid}] 输入框校验未通过；继续核对原生接收回执")
                    # Durable inbox owns delivery now. Absence of outbox output
                    # cannot prove non-delivery and must never trigger a replay.
                    if not inject_ok:
                        raise RuntimeError('终端交接结果不明；保留原记录，不自动重贴')
                    if peer_route and not peer_route.get("reply_to"):
                        _obx_size1 = os.path.getsize(_obx_path) if os.path.exists(_obx_path) else _obx_size0
                        a2a_delivery_guard.mark_injected(
                            STATE_DIR, bot["name"], msg.id, outbox_size=_obx_size1,
                        )
                    blog(bot["name"], f"[{tid}] 已注入 pty={pty} pinned={'有' if pinned else '无(将探测)'}")

                    # v8：on_message 只「注入」；回复由 worker 会话的 hook→outbox→drainer 发（见 runner）。
                    # ⚠️ 仅 Claude Code（pins_jsonl=True）使用 _resolve_jsonl 钉定 transcript；
                    #    Codex / Kimi / agy 均由原生事件或 hook 绑定会话，绝不空跑 10×2s=20s 轮询。
                    if not pinned and pins_jsonl:
                        for _ in range(10):
                            jl = await asyncio.to_thread(_resolve_jsonl, bot, marker, None, inject_wall, pre)
                            if jl:
                                jl = str(jl)            # _resolve_jsonl 返回 Path → 转 str(否则 json.dumps 报 WindowsPath not serializable + jl[-30:] 也崩)
                                _merge_session(bot["name"], {"workspace_id": ws, "pty": pty, "jsonl": jl})
                                blog(bot["name"], f"[{tid}] 📌 钉定 transcript …{jl[-30:]}")
                                break
                            await asyncio.sleep(REPLY_POLL_SEC)
                    blog(bot["name"], f"[{tid}] 已注入·回复走 hook→outbox→drainer（v8）{'·冷启动' if created else ''}")
                    await asyncio.to_thread(wmux_session.mark_transport_recovered)
                except Exception as e:  # noqa: BLE001
                    err = str(e)
                    blog(bot["name"], f"❌ 处理 {sender} 出错: {err[:300]}")
                    if (peer_route and not peer_route.get("reply_to")
                            and not isinstance(e, bridge_inbox.RetryableHandoffError)):
                        try:
                            await asyncio.to_thread(
                                a2a_delivery_guard.notify_failure_once,
                                STATE_DIR, bot["name"], msg.id,
                                stage="桥入站注入失败",
                                detail=f"{type(e).__name__}: {err[:200]}",
                                runtime=agent_runtime.runtime_name(bot),
                            )
                        except Exception:  # noqa: BLE001 — 告警失败不掩盖原始异常
                            pass
                    raise  # durable consumer retains preparation / submission state
        return on_message

    ch = DurableFeishuChannel(
        inbox=durable_inbox,
        allow_dm=lambda sender: is_allowed(bot, sender),
        app_id=bot["app_id"],
        app_secret=bot["app_secret"],
        bot_name=bot["name"],
        identity_cache_path=identity_cache_path(STATE_DIR, bot["name"]),
        transport=TransportConfig(
            kind="ws",
            auto_reconnect=True,
            trust_env_proxy=False,
            http_timeout_seconds=15.0,
            handshake_timeout_seconds=15.0,
        ),
        on_status=lambda msg: blog(bot["name"], msg),
    )
    inbound_handler = make_handler(bot, ch)

    async def runner():
        # v8：hook→outbox→drainer 取代 mirror_tailer 轮询。drainer=唯一发送引擎 + doctor=机械自愈。
        bname = bot["name"]
        ad = str(STATE_DIR)
        bridge_outbox.write_hooks_settings(ad, str(PROJECT / "feishu" / "hooks"))  # 生成 bridge-hooks.json · link16: orchestrator→feishu（回传 hook 路径）

        def _rit(t):
            t = str(t or "")
            return "chat_id" if t.startswith("oc_") else "open_id"

        def _route_to_dest(route):
            """route dict {kind,dest,at} → (tgt, at)。a2a(peer bot)/p2a-ext(外部真人)→原群+@发信人；p2a/None→owner DM
            （owner 文件 / 会话 open_id / .env ALLOWED 首个·都没有→None=drainer 跳过）。"""
            if route and route.get("kind") in ("a2a", "p2a-ext") and route.get("dest"):
                return route["dest"], route.get("at")   # 都是「回原群 + @发信人」·区别只在语义(bot vs 真人)
            if route and route.get("kind") == "a2a":
                # Incomplete peer metadata must never redirect an answer to owner.
                return None, route.get("at")
            # ⚠️ ALLOWED_OPEN_IDS 是 set（_load_allowed 返回 set）→ 旧写法 `ALLOWED_OPEN_IDS[0]` 必抛
            # TypeError: 'set' object is not subscriptable。这条【只在 mirror_target 为空时才走到】，
            # 之前一直被「会话 open_id 兜底恒有值(哪怕是错的 peer bot)」挡着没暴露；把群坐标污染修掉后
            # 它就是 no-owner 新 bot 的必经路 → 一并改成 next(iter(sorted(...)))（2026-08-02）。
            owner = mirror_target(bname) or next(iter(sorted(ALLOWED_OPEN_IDS)), None)
            return owner, None

        def _reply_dest():
            """本轮回信目标(per-turn·读 UserPromptSubmit 每轮写的 turn-route·2026-06-28)：
            a2a(群)→(群 chat_id, @发信人)；p2a(飞书DM/terminal)→(owner DM, None)。取代 session 级 reply_dest
            （长 turn 交错会串台）。progress 用它(turn 内 drain·无竞态)；answer 由 drainer 传【记录里钉死的 route】
            (bridge_stop 在 Stop 时读 turn-route 写进记录·不受下一轮 UserPromptSubmit 覆盖·防泄漏)。"""
            return _route_to_dest(_load_turn_route(bname))

        async def _new_card(text, route=None, purpose="answer", fragment=None):
            return await _deliver_routed_new(
                bot, bname, text, route, purpose, fragment, _route_to_dest,
            )

        async def _edit_card(mid, text):                  # 原地改卡（update_card=patch_message·非流式·True=成功）
            # mid already identifies the original DM card. A newer turn's route
            # must not suppress or redirect this resumed card's update.
            try:
                r = await asyncio.wait_for(ch.update_card(mid, _card_payload(text, bot_name=bname)), CARD_SEND_TIMEOUT)
                ok = bool(getattr(r, "success", False))
                receipt(bname, {"tid": "drain", "kind": "edit_card", "delivered": ok, "via": "edit", "len": len(text or "")})
                code = (getattr(r, "raw", None) or {}).get("code")
                return {"ok": ok, "replace": code in {230011, 230072}}  # recalled / edit count exhausted
            except Exception as e:  # noqa: BLE001（含超时·当失败·drainer 改开新卡）
                receipt(bname, {"tid": "drain", "kind": "edit_card", "delivered": False, "via": "edit-fail", "err": (str(e)[:120] or type(e).__name__)})
                return {"ok": False, "replace": False}

        async def _send_plain(text, route=None, purpose="answer", fragment=None):
            return await _deliver_routed_plain(
                bot, bname, text, route, purpose, fragment, _route_to_dest,
            )

        holder = {}

        # AskUserQuestion 检测已移到 PreToolUse hook(写 kind:"ask")→ drainer 不再需要读屏闭包(_read_screen 退役)。
        def _drainer_error(event):
            blog(
                bname,
                "❌ drainer logic error "
                f"offset={event.get('offset')} kind={event.get('kind') or '-'} "
                f"{event.get('error_type')}: {event.get('error')}",
            )

        def _drainer_text_rejected(event):
            rules = ", ".join(event.get("rules") or []) or "text-lint"
            route = event.get("route")
            route_kind = (route.get("kind") or "p2a") if isinstance(route, dict) else "p2a"
            blog(
                bname,
                "🚫 drainer text-lint 拒发 "
                f"offset={event.get('offset')} kind={event.get('kind') or '-'} "
                f"route={route_kind} turn_key={event.get('turn_key') or '-'} "
                f"rules={rules} receipt={event.get('receipt_path') or '-'}",
            )

        def _start_drainer():
            holder["d"] = asyncio.create_task(bridge_outbox.outbox_drainer(
                bname, state_dir=ad, new_card=_new_card, edit_card=_edit_card,
                send_plain=_send_plain, asleep=asyncio.sleep, on_error=_drainer_error,
                on_text_rejected=_drainer_text_rejected, coalesce_sec=10.0))

        _start_drainer()

        # 重启 drainer 只治「task 卡住/死了」。水位连续不动说明同一队头记录仍在确定性失败，
        # 继续重启只会制造抖动与重复诊断，不会修复内容或代码。所以连续 3 次水位没动就停手，
        # 保留 HWM/backlog 和一次去重后的 logic-error 事件，交给人工按 offset 精确修复。
        # 不在这里告警 —— bridge_doctor 自己会「卡 N 轮自愈无效·需人工」升级，别发两遍。
        fuse = {"off": None, "n": 0}

        async def _remediate(_b):
            off = bridge_outbox.load_hwm(ad, bname)
            if off != fuse["off"]:                     # 水位动过 = 真在推进 → 重新计数
                fuse.update(off=off, n=0)
            fuse["n"] += 1
            if fuse["n"] > 3:
                return
            blog(bname, f"🩺 doctor: outbox 卡 → 重启 drainer（{fuse['n']}/3·水位 {off}）")
            if holder.get("d"):
                holder["d"].cancel()
            _start_drainer()

        async def _notify(msg):                                # 真路绝才喊人 —— 只进日志
            # 2026-08-30 主人拍板：不再有替代通道。这里原本发群喇叭 webhook，而那个群机器人
            # 早在 2026-07 被加了关键词校验，748 次全被拒 —— 8-30 洪水时医生就是朝着这条
            # 死通道喊「需人工」，主人 42 分钟一无所知。与其留一条会静默失效的通道，
            # 不如让它就是日志：bot 不吭声本身就是主人能察觉的信号。
            blog(bname, msg)

        _silent_alerted = {"at": 0.0}                      # 上次喊人的时刻·同一场静默只喊一次
        _silence = bridge_activity.SilenceClock()

        async def _silent_escalate(why):
            """与看门狗共用状态和一小时计时；等待不算回传故障。"""
            if bridge_outbox.picker_load(ad, bname) is not None:
                _silence.reset(bname)
                return
            now = time.time()
            activity = await asyncio.to_thread(_silence.sample, ad, bot)
            mins = activity["minutes"]
            if mins is None or mins < bridge_activity.SILENT_MINUTES or now - _silent_alerted["at"] < 3600:
                return
            _silent_alerted["at"] = now
            mins = int(mins)
            blog(bname, f"🚨 投递保证：回程已静默 {mins} 分钟（{why}）→ 升级喊人")
            tgt = mirror_target(bname)
            if tgt:
                await card_send(ch, tgt, (
                    f"⚠️ 我已经 **{mins} 分钟**没有任何回传了（会话看着还在跑）。"
                    "会话没死，但**回传通道可能断了** —— 你发的消息进得去、我的回复出不来。建议查一下回程。"), bname)

        async def _recover_pending(_b):                        # 投递保证：撞 compact 被吃的消息·必达重投/通知（§2.13）
            if bot.get('resume_interrupted'):
                import session_recovery
                try:
                    async with msg_lock:
                        resumed = await asyncio.to_thread(session_recovery.recover, sys.modules[__name__], bot)
                    if resumed == 'accepted':
                        blog(bname, '中断恢复指令已获原生接收回执，原对话继续处理')
                    elif resumed == 'needs-attention':
                        pending = (load_session(bname) or {}).get('resume_handoff') or {}
                        target = mirror_target(bname)
                        if pending and not pending.get('notified') and target:
                            sent = await card_send(ch, target,
                                '⚠️ 原任务恢复尝试已达上限，尚未确认继续执行。'
                                '原对话和待办已保留，请查看 /delivery 或启动诊断。', bname)
                            if sent != 'failed':
                                await asyncio.to_thread(session_recovery.notice_delivered,
                                    sys.modules[__name__], bot, pending['id'])
                except Exception as exc:
                    blog(bname, f'中断任务恢复待核：{type(exc).__name__}: {str(exc)[:160]}')
            if agent_runtime.uses_app_server(bot):
                try:
                    recovered = await asyncio.to_thread(
                        bridge_activity.reconcile_codex_inbox, STATE_DIR, bot, durable_inbox)
                    if recovered:
                        blog(bname, f"原生会话历史确认接收 {recovered} 条消息，已补齐收件回执")
                except Exception as exc:
                    blog(bname, f"接收回执核对暂未完成，下轮继续：{type(exc).__name__}")
            if a2a_delivery_guard.open_requests(STATE_DIR, bname):
                try:
                    def _check_a2a_open():
                        if agy_auto_continue.has_active_retry(STATE_DIR, bname):
                            return []
                        act = bridge_activity.read_activity(STATE_DIR, bot).get("state") or "unknown"
                        obx = bridge_outbox.outbox_path(ad, bname)
                        sz = os.path.getsize(obx) if os.path.exists(obx) else 0
                        scr = ""
                        if act != "active":
                            rec_pin = load_session(bname) or {}
                            if rec_pin.get("pty"):
                                try:
                                    scr = read_screen(rec_pin["pty"], 25)
                                except Exception:  # noqa: BLE001
                                    scr = ""
                        return a2a_delivery_guard.inspect_pending_requests(
                            STATE_DIR, bname,
                            activity_state=act,
                            outbox_size=sz,
                            screen=scr,
                            inbox_row_fn=durable_inbox.get,
                            runtime=agent_runtime.runtime_name(bot),
                        )
                    notified_rows = await asyncio.to_thread(_check_a2a_open)
                    for item in notified_rows:
                        if item.get("sent"):
                            blog(bname, f"⚠️ A2A 防漏收告警已回源 @{item.get('peer')}（原单 {item.get('mid')[-6:]} · {item.get('trigger')}）")
                except Exception as exc:  # noqa: BLE001
                    blog(bname, f"A2A 防漏收巡检暂未完成：{type(exc).__name__}")
            st, p = bridge_outbox.pending_status(ad, bname, timeout=PENDING_TIMEOUT_SEC)
            if st in ("none", "waiting"):
                return
            if st == "active":                                 # turn 发生/进行中 → 信任 drainer 回传 → 清账
                bridge_outbox.pending_clear(ad, bname)
                return
            if agent_runtime.uses_app_server(bot):
                # Legacy / cron pending files are not proof of non-delivery.
                # The typed runtime must never re-submit merely for silence.
                await _silent_escalate('旧 pending 未取得回传确认；没有自动重投')
                return
            # st == "stuck"：outbox 零活动 + 超时。但「零 outbox」≠「真卡」——长思考开场 / 纯文字回答 /
            # 等你答题 都零 outbox 却在跑（用户最烦的误报：「明明还在 run 却说撞 compact·已重投」·2026-06-18/19 实证）。
            # 重投前用【结构信号】确认真没在处理，否则一律不报（桥本就该知道 Claude 状态·这两个信号它一直有没用上）：
            rec = load_session(bname) or {}
            pty, ws = rec.get("pty"), rec.get("workspace_id")
            # 重投前过【结构闸】：picker 待答 / agentStatus 还在跑 → 不是真卡 → 绝不误报重投(_pending_reinject_blocked)
            blocked, why = await asyncio.to_thread(_pending_reinject_blocked, ad, bname, pty)
            if blocked:
                blog(bname, f"⏳ 投递保证：outbox 零活动但 {why} → 判长任务/等答·不误报重投")
                await _silent_escalate(why)                # 「还在跑」不等于「回得来」→ 静默太久仍要喊人
                return
            txt = (p or {}).get("text") or ""
            if int((p or {}).get("attempts", 0)) < 1 and pty and ws:
                ok = True                                          # 注入结果当真·不再吞异常后谎报「已重投」（B2·2026-07-18）
                try:
                    await asyncio.to_thread(_inject, pty, ws, txt, runtime_bot=bot)  # 重投·compact 后上下文已空·正常必成
                except Exception as e:  # noqa: BLE001 — 会话已关/死壳 → 注入抛错 → 没投进去
                    ok = False
                    blog(bname, f"🔁 投递保证：重投注入失败（{str(e)[:80]}）→ 会话可能已关")
                if ok:
                    _obx = bridge_outbox.outbox_path(ad, bname)
                    _sz = os.path.getsize(_obx) if os.path.exists(_obx) else 0
                    bridge_outbox.pending_write(ad, bname, text=txt, size0=_sz, attempts=1)  # 重置计时+标记已重投1次
                    blog(bname, "🔁 投递保证：上一条撞 compact 零活动 → 已重投(attempt 1)")
                    tgt = mirror_target(bname)
                    if tgt:
                        await card_send(ch, tgt, "🔁 你上一条消息可能撞上了自动压缩没被处理——已为你**自动重投一次**，稍等回复。", bname)
                else:                                              # 没投进去（会话已关/死壳）→ 清账 + 诚实告知（绝不谎报「稍等回复」让你干等）
                    bridge_outbox.pending_clear(ad, bname)
                    tgt = mirror_target(bname)
                    if tgt:
                        await card_send(ch, tgt, "⚠️ 你上一条消息没能重投（会话可能已关）——请手动重发，或 `/close` 重开。", bname)
            else:                                              # 重投后仍零活动 → 放弃（不循环）+ 喊人
                bridge_outbox.pending_clear(ad, bname)
                blog(bname, "🔁 投递保证：重投后仍零活动 → 放弃·喊人")
                tgt = mirror_target(bname)
                if tgt:
                    await card_send(ch, tgt, "⚠️ 你上一条消息重投后仍无响应——会话可能异常·请手动重发或 /close 重开。", bname)

        asyncio.create_task(bridge_doctor.doctor_loop(
            ad, lambda: [bname], asleep=asyncio.sleep, interval=30, stale_sec=120,
            remediate=_remediate, notify=_notify, recover_pending=_recover_pending))

        loop = asyncio.get_running_loop()
        wake = asyncio.Event()
        outage_owner = f"{bname}:{os.getpid()}"
        catchup_seen_ids = set()

        def _tell_owner(text):
            target = mirror_target(bname) or next(iter(sorted(ALLOWED_OPEN_IDS)), None)
            return _send_owner_outage_notice(bot, target, text)

        def _on_outage_reconnected(since, reconnected_at, gap):
            _catchup_missed_owner_dm(
                bot,
                durable_inbox,
                since,
                reconnected_at,
                state_dir=STATE_DIR,
                seen_ids=catchup_seen_ids,
                wake_fn=lambda: (not loop.is_closed()) and loop.call_soon_threadsafe(wake.set),
            )

        outage = bridge_control.OutageAlert(
            _tell_owner,
            lambda m: blog(bname, m),
            claim=lambda: bridge_control.claim_outage_alert(STATE_DIR, owner=outage_owner),
            release=lambda: bridge_control.release_outage_alert(STATE_DIR, owner=outage_owner),
            on_reconnected=_on_outage_reconnected,
        )

        def _schedule_reconnected():
            if loop.is_closed():
                return
            task = asyncio.create_task(asyncio.to_thread(outage.reconnected))
            _BACKGROUND.add(task)
            task.add_done_callback(_BACKGROUND.discard)

        ch.on("reconnecting", outage.disconnected)
        ch.on("reconnected", lambda: (not loop.is_closed()) and loop.call_soon_threadsafe(_schedule_reconnected))

        async def _watch_outage():
            while not control.stopping():
                await asyncio.sleep(10)
                await asyncio.to_thread(outage.poll)
        asyncio.create_task(_watch_outage())

        async def _recover_close_cards():
            while not control.stopping():
                try:
                    await reconcile_close_cards(ch, bname, durable_inbox)
                except Exception as exc:
                    blog(bname, f'关闭回执恢复暂未完成：{type(exc).__name__}')
                await asyncio.sleep(30)

        async def _watch_inbound_receipts():
            while not control.stopping():
                await asyncio.sleep(2)
                try:
                    if agent_runtime.uses_app_server(bot):
                        await settle_inbound_handoffs(bot, durable_inbox, ch)
                    import cron_due
                    await asyncio.to_thread(cron_due.alert_pending, sys.modules[__name__], bot,
                                            lambda msg: blog(bname, msg))
                except Exception as exc:
                    blog(bname, f'原生接收检查暂未完成：{str(exc)[:180]}')
        asyncio.create_task(_watch_inbound_receipts())

        async def _recover_inbound_receipts():
            # Exactly one in-flight recovery per bot, even if readScreen stalls.
            # Do not cancel a thread and start a second sender behind its back.
            while not control.stopping():
                await asyncio.sleep(2)
                if not agent_runtime.uses_app_server(bot):
                    continue
                try:
                    await asyncio.to_thread(recover_inbound_handoffs, bot, durable_inbox)
                except Exception as exc:
                    blog(bname, f'原生接收恢复暂未完成：{str(exc)[:180]}')
        asyncio.create_task(_recover_inbound_receipts())

        async def _watch_agy_auto_continue():
            last_cap = 0.0
            try:
                while not control.stopping():
                    now_ts = time.time()
                    if now_ts - last_cap >= 20.0:
                        agy_auto_continue.touch_bridge_capability(STATE_DIR, bname, now=now_ts)
                        last_cap = now_ts
                    try:
                        await _execute_agy_auto_continue_once(bot, bname, msg_lock, _route_to_dest)
                    except Exception as exc:  # noqa: BLE001
                        blog(bname, f'AGY 自动续跑巡检暂未完成：{type(exc).__name__}: {str(exc)[:160]}')
                    await asyncio.sleep(2)
            finally:
                agy_auto_continue.clear_bridge_capability(STATE_DIR, bname)
        asyncio.create_task(_watch_agy_auto_continue())

        ch.bind_inbox(wake)
        await ch.start_background(timeout=None)
        asyncio.create_task(_recover_close_cards())
        control.publish('ready', inbox=durable_inbox.counts())
        blog(bname, '持久收件已就绪：落盘后确认接收；stop 立即生效，未完成的待办重启后续接。')
        connected_at = time.time()
        startup_catchup_task = asyncio.create_task(
            asyncio.to_thread(
                _catchup_missed_owner_dm,
                bot,
                durable_inbox,
                max(0.0, connected_at - STARTUP_CATCHUP_WINDOW_SEC),
                connected_at,
                state_dir=STATE_DIR,
                seen_ids=catchup_seen_ids,
                wake_fn=lambda: (not loop.is_closed()) and loop.call_soon_threadsafe(wake.set),
                label="启动补拉",
                skip_replied_when_empty=True,
            )
        )
        _BACKGROUND.add(startup_catchup_task)
        startup_catchup_task.add_done_callback(_BACKGROUND.discard)
        surface_alert_at = {}
        async def _dispatch(payload, received):
            control.publish('handling', message_id=payload['message']['message_id'])
            try:
                await ch.dispatch_saved(payload, received, inbound_handler)
                surface_alert_at.pop(bname, None)
            except bridge_inbox.NonRetryableHandoffError as exc:
                await card_send(ch, payload['message']['chat_id'],
                                f"❌ 启动失败：{exc}\n原消息已保存在收件队列，已停止自动重试；请排除故障后重新发送。", bname)
                raise
            except Exception as exc:
                row = durable_inbox.get(payload['message']['message_id']) or {}
                if isinstance(exc, bridge_inbox.RetryableHandoffError):
                    blog(bname, f"[{payload['message']['message_id'][-6:]}] 已确认未提交，原消息保留并自动重试")
                    attempts = int(row.get('attempts') or 0)
                    now_ts = time.time()
                    if (isinstance(exc, bridge_inbox.InputSurfaceUnavailable)
                            and attempts >= 4
                            and (now_ts - surface_alert_at.get(bname, 0.0)) >= 900.0):
                        sess = load_session(bname) or {}
                        owner_tgt = load_owner(bname) or sess.get('open_id') or sess.get('chat_id')
                        if owner_tgt:
                            surface_alert_at[bname] = now_ts
                            err_text = str(exc)[:180]
                            idle_wedged = False
                            if "未识别到输入框边界" in err_text:
                                try:
                                    idle_wedged = bridge_activity.read_activity(STATE_DIR, bot).get("state") == "idle"
                                except Exception:  # noqa: BLE001
                                    idle_wedged = False
                            alert_text = _format_surface_unavailable_alert(
                                bname, attempts, err_text, idle_wedged=idle_wedged,
                            )
                            try:
                                await card_send(ch, owner_tgt, alert_text, bname)
                            except Exception:  # noqa: BLE001
                                pass
                    raise
                if row.get('state') in {'submitting', 'awaiting_confirmation', 'uncertain'}:
                    if agent_runtime.uses_app_server(bot):
                        try:
                            await asyncio.to_thread(
                                bridge_activity.reconcile_codex_inbox, STATE_DIR, bot, durable_inbox)
                            row = durable_inbox.get(payload['message']['message_id']) or {}
                        except Exception:
                            pass  # The existing doctor continues the read-only check.
                    if row.get('state') in {'done', 'received_modified'}:
                        return
                    # One failed UI read is not evidence of lost delivery. Let
                    # the native hook / doctor settle it before alerting.
                    raise
                recovery = None
                if row.get('state') == 'processing':
                    recovery = await asyncio.to_thread(wmux_session.recover_transport, exc)
                    if recovery:
                        blog(bname, recovery)
                if row.get('attempts') == 1 and row.get('state') != 'done':
                    if row.get('state') == 'command':
                        notice = '❌ 控制命令执行未完成，操作结果未确认。原命令已保留，不会自动重复执行；请检查桥日志中的失败原因。'
                    elif row.get('state') == 'processing' and isinstance(exc, network_route.AgentProxyUnavailable):
                        header = '⚠️ **网络/代理故障**' if '网络/代理故障' in str(exc.user_message) else '⚠️ **VPN 代理检查未通过**'
                        notice = (f'{header}\n{exc.user_message}\n'
                                  '原消息已保存，尚未送达终端。代理恢复后会自动重试。')
                    elif row.get('state') == 'processing':
                        detail = recovery or getattr(exc, 'user_message', None) or '准备步骤失败，我会自动重试。'
                        notice = '⏳ 消息已收下并保存。尚未送达终端。' + detail
                    else:
                        notice = '⏳ 消息已收下并保存。终端交接结果暂未确认，我会保留记录等待实际接收信号，不重复提交。'
                    try:
                        await card_send(ch, payload['message']['chat_id'], notice, bname)
                    except Exception:
                        pass  # diagnostics cannot consume or invalidate input
                raise
            finally:
                control.publish('ready', inbox=durable_inbox.counts())
        await bridge_inbox.consume(durable_inbox, _dispatch, wake, control.stopping,
                                   lambda message: blog(bname, message))
        control.publish('draining', inbox=durable_inbox.counts())
        await ch.disconnect()
        control.publish('stopped', inbox=durable_inbox.counts())

    async def guarded():
        try:
            await runner()
        except Exception as exc:  # noqa: BLE001
            # 立刻退出：若让异常冒出 asyncio.run，收尾会等 SDK 线程，进程成了收不到消息的僵尸。
            # 控制状态记为 failed，看门狗据此单独重启这只 bot。
            import traceback
            traceback.print_exc()
            reason = f"{type(exc).__name__}: {str(exc)[:200]}"
            blog(bot['name'], f"❌ 桥主循环崩溃，进程退出等看门狗重启：{reason}")
            control.publish('failed', error=reason)
            sys.stdout.flush()
            os._exit(1)

    print(f"[{bot['name']}] 连接中…", flush=True)
    try:
        asyncio.run(guarded())
    except KeyboardInterrupt:
        print(f"\n[{bot['name']}] Ctrl+C → 退出", flush=True)
        os._exit(0)


# ---------- 子命令 ----------
def cmd_start(bot_filter=None, *, only_missing=False):
    if not bridge_process.in_restart_worker:
        args = ['--bot', bot_filter] if bot_filter else []
        if only_missing:
            args.append('--only-missing')
        return bridge_process.restart_in_windows(__file__, PROJECT, *args)
    with bridge_process.control_lock('bridge-fleet'):
        return _start_locked(bot_filter, only_missing=only_missing)


FLEET_NET_WAIT_SEC = 15.0
BOOT_WAVE_CONCURRENCY = 3
BOOT_WAVE_WAIT_SEC = 5.0
BOOT_LAUNCH_STAGGER_SEC = 0.15
BOOT_OFFLINE_STAGGER_SEC = 0.3


def _wait_fleet_feishu_ready(
    max_wait=FLEET_NET_WAIT_SEC,
    *,
    probe=None,
    sleep_fn=time.sleep,
    clock=time.monotonic,
):
    if probe is None:
        from bridge_inbox_channel import probe_feishu_endpoint
        probe = probe_feishu_endpoint
    if probe():
        return True
    deadline = clock() + max(0.0, float(max_wait))
    print(f"⏳ 等待飞书网络就绪（最多 {int(max_wait)}s）…", flush=True)
    while clock() < deadline:
        sleep_fn(min(1.0, max(0.05, deadline - clock())))
        if probe():
            print("✅ 飞书网络已就绪，开始分波启动各 bot。", flush=True)
            return True
    print("⏳ 飞书暂不可达，继续后台拉起各 bot 自动等待连接。", flush=True)
    return False


def _is_bridge_ready(name, pid):
    state = bridge_control.read_state(bridge_control.control_path(STATE_DIR, pid))
    return (
        bridge_process.ready_pid("bridge:" + name) == pid
        and state.get("pid") == pid
        and state.get("bot") == name
        and state.get("contract") == bridge_control.CONTRACT
        and state.get("state") in ("ready", "handling")
    )


def _start_locked(bot_filter=None, *, only_missing=False):
    """为每个 bot 各起一个脱离终端的后台进程 run --bot <name>（各自日志 · 各自单实例锁）。
    Windows 管理服务创建常驻进程，使关闭调用者的 Wmux 工作区不会终止桥和守护进程。
    bot_filter 给定（裸命令 + `--bot X`）→ 只起这一个 bot；已在跑则 start 确认退出后替换；run 持有生命周期锁。"""
    bots = load_bots()
    if bot_filter:
        bots = [b for b in bots if b["name"] == bot_filter]
        if not bots:
            print(f"❌ bridge-bots.json 里没有名为 '{bot_filter}' 的 bot", file=sys.stderr)
            sys.exit(2)
    rows = bridge_process.require_known(bridge_process.query_processes(_PIDS_QUERY_TIMEOUTS))
    if only_missing:
        bots = [b for b in bots if not bridge_process.select_pids(rows, Path(__file__), b['name'])]
    pids = bridge_process.select_pids(rows, Path(__file__), bot_filter)
    if only_missing:
        pids = []
    guardians = [] if bot_filter or only_missing else [
        (name, bridge_process.select_pids(rows, Path(__file__).parent / name))
        for name in ("bridge_watchdog.py", "bridge_cron.py")]
    if pids or any(ids for _, ids in guardians):
        print(f"♻️ 自动重启：旧 bot PID={pids}；"
              f"cron/watchdog PID={[pid for _, ids in guardians for pid in ids]}，无需另跑 stop。", flush=True)
    problems = []
    started = []
    children = []
    total = len(bots)
    try:
        for name, ids in guardians:
            _kill(ids)
            if ids:
                print(f"  已停止旧 {name}: {ids}", flush=True)
        bridge_control.stop_bridges(STATE_DIR, pids, _kill)
        if pids:
            print(f"  已确认旧 bot 退出：{pids}", flush=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        script = str(Path(__file__).resolve())
        network_ready = _wait_fleet_feishu_ready() if total > 1 else True
        print(f"⏳ 正在启动 {total} 个 bot（各自脱离终端·关终端不死）…", flush=True)
        in_flight = []
        for i, b in enumerate(bots, 1):
            if total > 1 and network_ready:
                while len(in_flight) >= BOOT_WAVE_CONCURRENCY:
                    now_mono = time.monotonic()
                    in_flight = [
                        (nm0, pid0, t0)
                        for nm0, pid0, t0 in in_flight
                        if bridge_process.process_alive(pid0)
                        and not _is_bridge_ready(nm0, pid0)
                        and (now_mono - t0) < BOOT_WAVE_WAIT_SEC
                    ]
                    if len(in_flight) >= BOOT_WAVE_CONCURRENCY:
                        time.sleep(0.1)
            nm = b["name"]
            with open(LOG_DIR / f"bridge-{nm}.log", "a", encoding="utf-8") as logf:
                logf.write(f"\n========== restart {time.strftime('%Y-%m-%d %H:%M:%S')} ==========\n")
            pid = bridge_process.launch_service(script, PROJECT, '--bot', nm)
            started.append(nm)
            children.append((nm, pid))
            in_flight.append((nm, pid, time.monotonic()))
            print(f"  [{i:>2}/{total}] ✅ {nm:<26} pid={pid}", flush=True)
            if i < total:
                time.sleep(BOOT_LAUNCH_STAGGER_SEC if network_ready else BOOT_OFFLINE_STAGGER_SEC)
    finally:
        if not bot_filter or only_missing:
            _here = Path(__file__).resolve().parent
            for _name, _hint in (("bridge_watchdog.py", "看门狗"), ("bridge_cron.py", "cron 守护进程")):
                if only_missing and bridge_process.select_pids(rows, _here / _name):
                    continue
                try:
                    subprocess.run([sys.executable, str(_here / _name), "start"],
                                   cwd=str(PROJECT), timeout=150, check=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                except (OSError, subprocess.SubprocessError) as _e:  # noqa: BLE001
                    problems.append(f"{_hint}启动未完成：{_e}")
    deadline = time.monotonic() + sum(_PIDS_QUERY_TIMEOUTS) + 15
    next_report = time.monotonic() + 5
    while children:
        for name, pid in list(children):
            if not bridge_process.process_alive(pid):
                problems.append(f'{name} 启动失败，进程已退出，请看桥日志')
                children.remove((name, pid))
                continue
            if _is_bridge_ready(name, pid):
                children.remove((name, pid))
        if not children:
            break
        if time.monotonic() >= deadline:
            print(f"⏳ 还没连上飞书，进程在自动重连：{[name for name, _ in children]}", flush=True)
            break
        if time.monotonic() >= next_report:
            print(f"⏳ 已替换旧进程，等待飞书连接：{[name for name, _ in children]}"
                  "（网络不通时各 bot 会继续后台重连）", flush=True)
            next_report = time.monotonic() + 5
        time.sleep(0.1)
    _stop_hint = f"`stop --bot {bot_filter}` 停它" if bot_filter else "`stop` 停全部"
    print(f"\n已后台启动 {len(started)} 个 bot 进程。"
          f"\n日志：{LOG_DIR}\\bridge-<bot>.log · 用 `status` 查 · {_stop_hint}。")
    if problems:
        raise bridge_process.ProcessControlError('；'.join(problems))


def cmd_stop(bot_filter=None):
    from contextlib import ExitStack
    with ExitStack() as locks:
        locks.enter_context(bridge_process.control_lock('bridge-fleet'))
        if not bot_filter:
            locks.enter_context(bridge_process.control_lock('cron'))
            locks.enter_context(bridge_process.control_lock('watchdog'))
        if bot_filter:
            # Stopping a registered process needs its identity, even on an older bridge.
            from bot_names import local_name
            try:
                bot_filter = local_name(bot_filter, required=True)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                raise SystemExit(2) from exc
        # Observe before mutation; keep guardians if stopping a bridge fails.
        rows = bridge_process.query_processes()
        bridge_process.require_known(rows)
        pids = bridge_process.select_pids(rows, Path(__file__), bot_filter)
        guardians = [] if bot_filter else [
            (name, bridge_process.select_pids(rows, Path(__file__).parent / name))
            for name in ('bridge_cron.py', 'bridge_watchdog.py')]
        bridge_control.stop_bridges(STATE_DIR, pids, _kill)
        print(f'桥已确认停止 PID={pids}')
        for name, ids in guardians:
            identity = 'cron' if name == 'bridge_cron.py' else 'watchdog'
            _kill(ids)
            print(f'{identity} 已确认停止 PID={ids}')


def cmd_status(bot_filter=None):
    live = set()
    try:
        for w in wmux_session.workspaces():
            live.update(w.get("ptyIds") or [])
    except Exception:  # noqa: BLE001
        print("（wmux 没开 / 连不上，会话活性未知）")
    running = _bridge_process_map()
    if running is None:
        print('❌ 无法查询桥进程，状态未知；不能据此判断所有 bot 已停止。', file=sys.stderr)
        raise SystemExit(1)
    bots = load_bots()
    if bot_filter:
        bots = [b for b in bots if b["name"] == bot_filter]
        if not bots:
            print(f"❌ bridge-bots.json 里没有名为 '{bot_filter}' 的 bot", file=sys.stderr)
            return
    any_run = False
    for b in bots:
        pids = running.get(b["name"], [])
        proc = ("在跑 PID=" + ",".join(pids)) if pids else "没跑"
        if pids:
            any_run = True
        cred = "✅" if (b["app_id"] and b["app_secret"]) else "❌缺凭据"
        rec = load_session(b["name"])
        if rec and rec.get("pty"):
            sess = f"{rec['pty']}（{'活' if rec['pty'] in live else '死·下次@重生'}）"
        else:
            sess = "无（下次@自动起）"
        print(f"  bot {b['name']:<10} 进程={proc:<24} 凭据{cred}  会话={sess}")
        print("    " + _inbox_status_text(bridge_inbox.Inbox(STATE_DIR, b['name'])).replace("\n", " · "))
    if not any_run:
        print("（所有 bot 进程都没在跑 · 用 `start` 起）")


def _inbox_status_text(inbox):
    row = inbox.delivery_status()
    if not row:
        return "桥还没有收到普通消息。"
    labels = {"queued": "桥已保存，正在排队。你不用重发。", "processing": "桥已保存，正在准备发送。",
              "submitting": "桥已保存，正在提交给智能体。", "awaiting_confirmation": "桥已收到，正在等智能体确认。你不用重发。",
              "uncertain": "桥已保存，正在核实智能体有没有收到。你不用重发。", "done": "智能体已收到。",
              "received_modified": "智能体已收到，但文字有出入。桥已保留原文。", "cancelled": "这条消息已按指令取消。",
              "failed": "桥已保存，发送遇到了问题，请查看这条消息的错误提醒。"}
    status = labels.get(row['state'], row['state'])
    if row['state'] in ('submitting', 'uncertain', 'awaiting_confirmation') and row.get('enter_at'):
        status = '已按 Enter 直接提交，正在等智能体确认收到。'
    elif row['state'] in ('submitting', 'uncertain', 'awaiting_confirmation') and row.get('queue_key_at'):
        status = ('消息已离开输入框，正在等智能体读取。' if row.get('queue_left_at')
                  else '桥已按排队键，正在等智能体读取。')
    result = f"最近消息 {row['id'][-6:]}：{status}"
    if row.get("received_digest"):
        result += f"\n接收会话：{row.get('session') or '未记录'}"
        comparison = "一致" if row['digest'] == row['received_digest'] else "有差异（可对照原文）"
        if row.get('formatting') == 'continued_quote':
            comparison = "正文已核对，输入框多加了行首引用符号"
        result += "\n正文核对：" + comparison
    return result


def cmd_workspaces():
    arr = wmux_session.workspaces()
    print("当前 wmux workspaces：")
    for w in arr if isinstance(arr, list) else []:
        wid = w.get("id", "")
        short = (wid[3:] if wid.startswith("ws-") else wid)[:8]
        print(f"  {w.get('name'):<16} id={wid}  wsid8={short}  ptys={len(w.get('ptyIds') or [])}")


_TEXT_DOC_SUFFIXES = {".md", ".markdown", ".mark", ".html", ".htm", ".txt"}
_NATIVE_TEXT_DOC_SUFFIXES = {".md", ".markdown", ".mark", ".txt"}
def _read_send_text(*, text=None, file_as_text=None, legacy_file=None):
    """Resolve intentional chat text and reject the old ambiguous flag."""
    if legacy_file:
        raise ValueError(
            "feishu_bridge.py send 的 --file 已移除："
            "要把文件正文当聊天文字发送，请用 --file-as-text；"
            "要发原始文件附件，请用 send_feishu_file.py --file；"
            "要发布飞书在线文档，请用 --doc。"
        )
    return Path(file_as_text).read_text(encoding="utf-8") if file_as_text else text


def _publish_online_doc(bot, path, *, grant_open_id=None, name=None,
                        update=None, overwrite=False, table_layout="auto", external_reason=""):
    """Publish verified text natively; use import only for HTML/Office.

    ``update`` names an existing docx/wiki URL: local Markdown is diffed into it in
    place (``feishu_docs.update_text_doc``) instead of creating a new document.

    The native path is the no-``drive:drive`` production path discovered in
    PLAN-980.  A returned URL is accepted only when the document was made
    owner/link/group policy and content structure have all been read back.
    """
    import feishu_docs

    errors = []
    if update:
        if Path(path).suffix.lower() not in _NATIVE_TEXT_DOC_SUFFIXES:
            raise RuntimeError("--update 只支持 Markdown/TXT 原位更新；HTML/Office 请新建")
        result = feishu_docs.update_text_doc(
            bot["app_id"], bot["app_secret"], update, path,
            table_layout=table_layout, overwrite=overwrite,
        )
        if result.get("structure_verified") is True or result.get("changed") is False:
            return result, "online_doc_updated"
        raise RuntimeError("原位更新后未通过结构核验")
    if Path(path).suffix.lower() in _NATIVE_TEXT_DOC_SUFFIXES:
        try:
            result = feishu_docs.publish_text_as_doc(
                bot["app_id"], bot["app_secret"], path,
                grant_open_id=grant_open_id, title=name,
                visibility="external" if external_reason else "tenant", external_reason=external_reason,
                table_layout=table_layout,
            )
            accessible = result.get("policy_verified") is True
            if (result.get("url") and accessible
                    and result.get("structure_verified") is True
                    and not result.get("tables_degraded")):
                return result, "online_doc_native"
            if result.get("tables_degraded"):
                # 机械闸：表格被写成纯文本不算成功交付（用户规则：禁止把 Markdown 表格当普通文字交付）
                errors.append(
                    f"native=文档 {result.get('url')} 已创建但 {result['tables_degraded']} 张表格未按原生表格落地"
                    f"({result.get('table_cells_failed', 0)} 格写失败)"
                )
            else:
                errors.append(
                    "native=文档已创建但 owner/link/group 或结构未全部核实"
                    f"(visibility={result.get('visibility')}, granted={result.get('granted')})"
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"native={str(exc)[:220]}")
        # Import would bypass the checked layout and reproduce silent flattening.
        raise RuntimeError("；".join(errors) + "；文字文档禁止未经结构核验的 import 兜底，请使用 lark-doc 专用路径")

    try:
        result = feishu_docs.publish_file_as_doc(
            bot["app_id"], bot["app_secret"], path,
            grant_open_id=grant_open_id, name=name, public=bool(external_reason), external_reason=external_reason,
        )
        if result.get("url") and result.get("policy_verified") is True:
            return result, "online_doc_import"
        errors.append("import=发布结果缺 doc URL")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"import={str(exc)[:220]}")

    raise RuntimeError("；".join(errors) or "在线文档发布失败")


def _doc_source_stats(path):
    """Return honest source size; character count exists only for text inputs."""
    if not path:
        return {"source_bytes": None, "source_chars": None}
    source = Path(path)
    try:
        source_bytes = source.stat().st_size
    except OSError:
        source_bytes = None
    source_chars = None
    if source.suffix.lower() in _TEXT_DOC_SUFFIXES:
        try:
            source_chars = len(source.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    return {"source_bytes": source_bytes, "source_chars": source_chars}


def _queue_doc_delivery(bot_name, *, explicit_to, doc_url, title, stats, direct_delivered,
                        local_path=None):
    """Queue a p2a document URL for final-answer reconciliation.

    Only a tool running inside the same bot's bridge session may enqueue.  A
    manual operator push, explicit recipient, or a2a turn must not contaminate a
    later owner-DM answer.
    """
    if not doc_url or explicit_to is not None:
        return None
    if os.environ.get("FEISHU_BRIDGE_SESSION") != bot_name:
        return None
    route = _load_turn_route(bot_name) or {"kind": "p2a"}
    if route.get("kind") != "p2a":
        return None
    return bridge_outbox.append_record(str(STATE_DIR), bot_name, {
        "kind": "doc_delivery",
        "ts": int(time.time()),
        "url": doc_url,
        "title": title,
        "route": route,
        "source_bytes": stats.get("source_bytes"),
        "source_chars": stats.get("source_chars"),
        "direct_delivered": bool(direct_delivered),
        "local_path": local_path,
    })


def _send_size_label(text, doc_stats):
    parts = []
    if text:
        parts.append(f"正文 {len(text)} 字")
    if doc_stats.get("source_chars") is not None:
        parts.append(f"文档源 {doc_stats['source_chars']} 字")
    elif doc_stats.get("source_bytes") is not None:
        parts.append(f"文档源 {doc_stats['source_bytes']} bytes")
    return " · ".join(parts) or "0 字"


def cmd_send(bot_name, text, to=None, as_json=False, image=None, doc=None, doc_name=None,
             online_override=False, update=None, overwrite=False, table_layout="auto", external_reason=""):
    """独立短进程主动推送一条到飞书 DM（REST·不依赖常驻桥进程）。
    目标优先级：--to > 会话 chat_id > owner open_id（私聊）。文字复用 guaranteed_send 四级兜底。
    --image <path>：把本地图发到 DM（封面/截图/图表/架构图直达手机·SDK upload_media→OutboundImage）。
    --doc <md/html>：Markdown/TXT 先走原生 docx，HTML/Office 走 import；在线链失败时
    如实失败并保留 receipt，绝不自动发送本地原文件附件。file-as-text 也不参与自动降级。
    给「Claude 在终端会话里主动发飞书」用——不是群喇叭 notify.py，是 bot 自己的 DM 通道。"""
    assert_sender_identity(bot_name)
    if external_reason and (not doc or update):
        raise ValueError("--external-reason 仅用于新建文档；已有权限请经 docio govern 显式修改")
    if (update or overwrite) and not doc:
        print("❌ --update/--overwrite 需要配合 --doc <本地 Markdown>", file=sys.stderr); sys.exit(2)
    # --update names an existing online URL, so it is an explicit online action by itself;
    # the global switch only governs whether new online copies get created.
    if doc and not update:
        try:
            artifact_delivery.require_online_publication(
                explicit_online=online_override
            )
        except artifact_delivery.OnlineArtifactDeliveryDisabled as exc:
            print(f"❌ {exc}", file=sys.stderr)
            raise SystemExit(3) from exc
    bot = next((b for b in load_bots() if b["name"] == bot_name), None)
    if not bot:
        print(f"❌ 没有名为 '{bot_name}' 的 bot", file=sys.stderr); sys.exit(2)
    if not bot["app_id"] or not bot["app_secret"]:
        print(f"❌ bot '{bot_name}' 缺凭据（.env {bot['app_id_env']}/{bot['app_secret_env']}）", file=sys.stderr); sys.exit(2)
    target = to or mirror_target(bot_name)
    if not target:
        print("❌ 没有可发目标（该 bot 还没人 @ 过 · 先在飞书 @/私聊它一次）", file=sys.stderr); sys.exit(2)
    text = (text or "").strip()
    if not text and not image and not doc:
        print("❌ 空内容（给 --text / --file-as-text / --image / --doc）", file=sys.stderr); sys.exit(2)
    img_path = None
    if image:
        img_path = Path(image)
        if not img_path.is_file():
            print(f"❌ 图片不存在: {image}", file=sys.stderr); sys.exit(2)
    if doc and not Path(doc).is_file():
        print(f"❌ 文档不存在: {doc}", file=sys.stderr); sys.exit(2)
    from user_text import require_text
    require_text(text)
    if doc and Path(doc).suffix.lower() in {".md", ".markdown", ".txt", ".html", ".htm"}:
        fmt = "html" if Path(doc).suffix.lower() in {".html", ".htm"} else "markdown"
        require_text(Path(doc).read_text(encoding="utf-8-sig"), fmt)
    doc_stats = _doc_source_stats(doc)
    # 文档授权对象 = 显式 open_id 目标 > owner > 会话 open_id（bot 建的文档必授权否则 owner 打不开）
    grant_oid = None
    if doc and not update:
        grant_oid = ((to if (to or "").startswith("ou_") else None)
                     or load_owner(bot_name) or (load_session(bot_name) or {}).get("open_id"))
    try:
        from lark_channel import FeishuChannel, OutboundImage, MediaSource
    except ImportError:
        print("❌ 缺依赖: pip install lark-channel-sdk", file=sys.stderr); sys.exit(2)

    async def _go():
        ch = FeishuChannel(app_id=bot["app_id"], app_secret=bot["app_secret"])
        img_ok = None
        if img_path is not None:
            try:
                await ch.send(target, OutboundImage(source=MediaSource(kind="file", path=str(img_path))))
                img_ok = True
            except Exception as e:  # noqa: BLE001
                img_ok = False
                blog(bot_name, f"send --image 失败: {str(e)[:200]}")
        doc_ok, doc_url, doc_error = None, None, None
        attachment_ok, attachment_error = None, None
        doc_delivery_mode = None
        doc_tables = {}
        if doc:
            try:
                res, doc_delivery_mode = await asyncio.to_thread(
                    _publish_online_doc, bot, doc, grant_open_id=grant_oid, name=doc_name,
                    update=update, overwrite=overwrite, table_layout=table_layout,
                    external_reason=external_reason,
                )
                doc_url, doc_ok = res.get("url"), True
                if doc_delivery_mode == "online_doc_updated":
                    blog(bot_name, f"send --doc --update 原位更新（{res.get('mode')}）：保留 {res.get('kept_roots')} "
                                   f"/ 删 {res.get('deleted_roots')} / 插 {res.get('inserted_roots')} 个顶层块，"
                                   f"revision {res.get('revision_before')}→{res.get('revision_after', '未变')}")
                if doc_delivery_mode == "online_doc_native":
                    blog(bot_name, "send --doc 已由同 bot 原生 docx 链发布"
                                   f"（真表格 {res.get('tables_real', 0)} / 降级 {res.get('tables_degraded', 0)}）")
                    if res.get("tables_degraded"):
                        # 表格被写成纯文本 = 违反「禁止把 Markdown 表格当普通文字交付」，必须显式暴露
                        blog(bot_name, f"⚠️ send --doc 有 {res['tables_degraded']} 张表格降级成纯文本"
                                       f"（{res.get('table_cells_failed', 0)} 格写失败）·交付前必须回读核对")
                doc_tables = {k: res.get(k) for k in ("tables_real", "tables_degraded",
                                                      "table_cells_filled", "table_cells_failed")}
                if grant_oid and not res.get("granted", True):
                    blog(bot_name, f"⚠️ send --doc 授权 owner 失败({res.get('grant_error')})·改用链接可见范围")
                if res.get("public") is False:
                    blog(bot_name, f"⚠️ send --doc 外部分享设置失败({res.get('public_error')})·"
                                   "访问者至少需要登录飞书")
            except Exception as e:  # noqa: BLE001
                doc_ok = False
                doc_error = str(e)[:500]
                blog(bot_name, f"send --doc 两条在线链均失败: {doc_error}")
                doc_delivery_mode = "online_doc_failed"
        body = text
        if doc_url:
            title = (doc_name or Path(doc).name).strip()
            # SPEC-210 固定三行回执：标题行 / URL 行 / 本机绝对路径行（缺行用括号说明，永不只发两行）
            link_line = artifact_delivery.render_artifact_receipt(
                title, url=doc_url, local_paths=[doc],
            )
            body = (text + "\n\n" + link_line) if text else link_line
        via = await card_send(ch, target, body, bot_name) if body else None
        return (img_ok, via, doc_ok, doc_url, doc_error,
                attachment_ok, attachment_error, doc_delivery_mode, doc_tables)

    (img_ok, via, doc_ok, doc_url, doc_error,
     attachment_ok, attachment_error, doc_delivery_mode, doc_tables) = asyncio.run(_go())
    delivered = (((via != "failed") if via is not None else True)
                 and (img_ok is not False) and (doc_ok is not False)
                 and (attachment_ok is not False))
    reconcile_queued = None
    if doc_url:
        reconcile_queued = _queue_doc_delivery(
            bot_name, explicit_to=to, doc_url=doc_url,
            title=(doc_name or Path(doc).name).strip(), stats=doc_stats,
            direct_delivered=(via != "failed"),
            local_path=str(Path(doc).resolve()),
        )
        if reconcile_queued is False:
            blog(bot_name, "⚠️ 在线文档已创建，但 final 对账记录写入 outbox 失败")
    receipt(bot_name, {"tid": "push", "kind": "push", "chat_id": target, "delivered": delivered,
                        "via": via, "image": (bool(img_ok) if image else None),
                        "doc": (bool(doc_ok) if doc else None), "doc_url": doc_url,
                        "doc_delivery_mode": doc_delivery_mode,
                        "doc_error": doc_error,
                        "attachment": attachment_ok,
                        "attachment_error": attachment_error,
                        "reconcile_queued": reconcile_queued,
                       "len": len(text), "text_chars": len(text), **doc_stats, **doc_tables})
    if as_json:
        print(json.dumps({"delivered": delivered, "via": via, "image_ok": img_ok,
                          "doc_ok": doc_ok, "doc_url": doc_url,
                          "doc_delivery_mode": doc_delivery_mode,
                          "doc_error": doc_error,
                          "attachment_ok": attachment_ok,
                          "attachment_error": attachment_error,
                          "reconcile_queued": reconcile_queued,
                          "bot": bot_name, "to": target, "len": len(text),
                          "text_chars": len(text), **doc_stats, **doc_tables}, ensure_ascii=False))
    else:
        artifact = ""
        if (doc_delivery_mode or "").startswith("online_doc"):
            artifact = f" 在线文档{'✅' if doc_ok else '❌'}{('·'+doc_url) if doc_url else ''}"
        extra = (f" 图片{'✅' if img_ok else '❌'}" if image else "") + artifact + \
                (" 对账⚠️未登记" if reconcile_queued is False else "")
        print(f"{'✅ 已送达' if delivered else '❌ 未送达'} via={via}{extra} → {target}（{_send_size_label(text, doc_stats)}）")
    sys.exit(0 if delivered else 1)


def cmd_doctor(bot_filter=None):
    """一眼健康（机械闸·不用 grep 日志）：每 bot 的 进程 / 会话活性 / jsonl 钉没钉 / DM 目标 / 最近一条 receipt。"""
    live = set()
    try:
        for w in wmux_session.workspaces():
            live.update(w.get("ptyIds") or [])
    except Exception:  # noqa: BLE001
        pass
    print("飞书桥健康（v8 · hook→outbox→drainer · doctor 自愈 · 详细 outbox 健康跑 bridge_doctor.py）：")
    running = _bridge_process_map()
    if running is None:
        print('❌ 无法查询桥进程，状态未知；不能据此判断所有 bot 已停止。', file=sys.stderr)
        raise SystemExit(1)
    bots = load_bots()
    if bot_filter:
        bots = [b for b in bots if b["name"] == bot_filter]
        if not bots:
            print(f"❌ bridge-bots.json 里没有名为 '{bot_filter}' 的 bot", file=sys.stderr)
            return
    for b in bots:
        name = b["name"]
        proc = "✅跑" if running.get(name) else "❌停"
        rec = load_session(name) or {}
        pty = rec.get("pty")
        sess = ("活" if pty in live else "死·下次@重生") if pty else "无"
        pin = "✅" if rec.get("jsonl") else "—(v8 不依赖·仅/screen·doctor)"
        dm = "✅" if (rec.get("chat_id") or rec.get("open_id") or load_owner(name)) else "❌无目标(先@一次)"
        last = "—"
        rf = STATE_DIR / f"bridge-receipts-{name}.jsonl"
        if rf.exists():
            try:
                lines = [ln for ln in rf.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if lines:
                    j = json.loads(lines[-1])
                    last = (f"{j.get('kind', '?')}/via={j.get('via', '?')}/"
                            f"{'✅送达' if j.get('delivered') else '❌未达'}{'·超时' if j.get('timed_out') else ''} len={j.get('len', '?')}")
            except Exception:  # noqa: BLE001
                last = "(读回执失败)"
        print(f"  {name:<8} 进程{proc} 会话{sess} jsonl{pin} DM{dm}\n           最近发送: {last}")
    print("  回执: feishu/_state/bridge-receipts-<bot>.jsonl · 日志: feishu/_logs/bridge-<bot>.log")


def main():
    _force_utf8_std()          # 必须在任何输出 / SDK logger 建起来之前（见函数注释：tb24 真崩过）
    ap = argparse.ArgumentParser(description="飞书智能体桥（owned-session 多 bot · 每 bot 一进程 · ARCH-101）")
    ap.add_argument("--service-log", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("cmd", nargs="?", default="start",
                    choices=["run", "start", "stop", "status", "workspaces", "send", "doctor"],
                    help="(默认)start / run[--bot X] / stop / status / workspaces / send=主动推DM / doctor=一眼健康")
    ap.add_argument("--bot", default=None, help="指定单个 bot：start/stop/run/send 都认它（裸命令 --bot X=只起它·stop --bot X=只停它·不给=全部）")
    ap.add_argument("--only-missing", action="store_true",
                    help="start：只补起缺失进程及守护，不替换任何现有桥；首次注册自动续跑使用")
    ap.add_argument("--text", default=None, help="send：要推送的文本")
    ap.add_argument("--file-as-text", default=None,
                    help="send：明确把文件正文作为聊天文字发送（不是附件；长文可能拆成多条）")
    ap.add_argument("--file", dest="legacy_file", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--image", default=None, help="send：把本地图片发到 DM（可与 --text 同用·封面/截图/图表直达手机）")
    ap.add_argument("--doc", default=None, help="send：本地 md/HTML 转飞书云文档发链接（在线查看·可复制可改存·ARCH-101 §2.11）")
    ap.add_argument("--name", default=None, help="send：--doc 的飞书文档标题（不给=取文件名）")
    ap.add_argument("--external-reason", default="", help="仅用户明确 external 时填写其要求；默认组织内链接可读")
    ap.add_argument("--explicit-online", action="store_true",
                    help="send --doc：用户本轮明确要求在线副本时，单次覆盖关闭的全局开关；不修改全局值")
    ap.add_argument("--update", default=None,
                    help="send --doc：把本地 Markdown 原位更新到这篇已有飞书文档（docx/wiki 链接），只改有变化的块")
    ap.add_argument("--overwrite", action="store_true",
                    help="send --doc --update：线上有本地没有的图片等非文字块时，确认以本地为准整篇重写")
    ap.add_argument("--table-layout", default="auto", choices=("auto", "native", "vertical"),
                    help="send --doc：表格形态；auto=PRD 原生表格、其余字段列表；--update 时 auto 沿用线上已有形态")
    ap.add_argument("--to", default=None, help="send：目标 chat_id/open_id（不给=会话 chat_id → owner open_id）")
    ap.add_argument("--json", action="store_true", help="send：机器可读 JSON 输出")
    args = ap.parse_args()
    if args.bot:
        from bot_names import local_name
        args.bot = local_name(args.bot)
    if args.cmd == "run":
        run(args.bot, service_log=args.service_log)
    elif args.cmd == "start":
        try:
            cmd_start(args.bot, only_missing=args.only_missing)
        except KeyboardInterrupt:
            print("\n已结束本地等待。已交给 Windows 的重启会继续，用 `status` 查看结果。", file=sys.stderr)
            raise SystemExit(130) from None
    elif args.cmd == "stop":
        cmd_stop(args.bot)
    elif args.cmd == "status":
        cmd_status(args.bot)
    elif args.cmd == "workspaces":
        cmd_workspaces()
    elif args.cmd == "send":
        try:
            body = _read_send_text(
                text=args.text, file_as_text=args.file_as_text, legacy_file=args.legacy_file,
            )
        except ValueError as exc:
            ap.error(str(exc))
        _bots = load_bots()
        bot_name = args.bot or (_bots[0]["name"] if _bots else "default")
        cmd_send(bot_name, body, args.to, args.json, args.image, args.doc, args.name,
                 args.explicit_online, args.update, args.overwrite, args.table_layout, args.external_reason)
    elif args.cmd == "doctor":
        cmd_doctor(args.bot)


if __name__ == "__main__":
    main()
