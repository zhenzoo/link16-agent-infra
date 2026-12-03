#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bridge_watchdog.py — Link16 看门狗：短时限额等恢复，周限额按授权接管。

形态与 `feishu/bridge_cron.py` 完全一致：**单文件 + run/start/stop/status 子命令**，起它就完了。
（主人 2026-08-19 / 2026-08-20 两次拍板：别搞复杂，原来什么形态就什么形态；
  且看门狗必须是 Link16 底下的一等公民，**不再寄生在 xhs-card-gen**——
  它要管的是「很多个 session agent」，不是只管写帖那条线。）

它解决的事（2026-08-20 立项 · PLAN-930）：
  某个 bot 的会话撞 `You've hit your weekly limit` 就死在那儿，
  **主人在飞书上零通知**，只能自己去 terminal 看才发现。
  现在：看得见 → 发 DM 说清楚 → 换一个有额度的号 → 把原任务原样接着推下去。

为什么它能「代替主人发 /close 和 /account」——其实不能，也不需要：
  `/close` `/account` 是**桥的** slash 命令，只有从飞书消息进来才被桥认识，外部进程发不了。
  但它们背后调的是普通函数（`agent_runtime.persist_account` / `wmux_session.close`），
  外部进程直接调即可。这条路 `bridge_cron.py` 已经走通（`import feishu_bridge` + `ensure_session`
  + `_inject`），本文件完全复用，**不发明新的控制通道**。

⚠️ 与 xhs `_autopilot/watchdog.py` 的关系：**职责互斥、可并存**。
  那个管「API 错 / 静止 → 注继续」+ 写帖巡航；本文件**只管限流接管**（那个对限流完全失明，
  2026-08-20 实测 `find_pane_error()` 对 `hit your weekly limit` 返回 None）。两者不会撞车。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
sys.path.insert(0, str(HERE))

import bridge_process
import bridge_env          # noqa: E402
import agent_runtime       # noqa: E402
import agent_quota         # noqa: E402
import bridge_activity
import quota_recovery
import turn_recovery

bridge_env.force_utf8_std()

TZ = ZoneInfo("Asia/Shanghai")
STATE_DIR = HERE / "_state"
LOGS_DIR = HERE / "_logs"
ALERTS_PATH = STATE_DIR / "watchdog-alerts.json"
SHORT_WAIT_PATH = STATE_DIR / "watchdog-short-waits.json"
PID_NAME = "bridge_watchdog.py"

POLL_SECONDS = 120           # 与 xhs 看门狗同频，别更密（读屏是有成本的）
STUCK_CONFIRM = 2            # 面板「限流 + 静止」连续这么多轮才动手（防它其实还在用 usage-credits 跑）
ALERT_COOLDOWN = 1800        # 非额度状态类告警每 bot 30min 最多一条；额度事故按 incident 去重
FAILOVER_MAX_PER_DAY = 2     # 同一 bot 24h 内最多自动换号次数
HEARTBEAT_EVERY = 15         # 每这么多轮打一行心跳（约 30min · 减噪）
TAIL_LINES = 40
HANDOFF_CHAIN_MAX_SESSIONS = 3
HANDOFF_PUBLIC_MESSAGES_PER_SESSION = 20
HANDOFF_CONTEXT_CHARS_PER_SESSION = 24_000
HEARTBEAT_PATH_NAME = "watchdog-heartbeat.json"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # 别闪黑窗抢焦点（4956aae 同款 bug 类）

# ---- 限流的屏幕签名 ----
# 识别 Claude/Codex/Kimi 的具体限额提示，不认正文里的 "limit" 等话题词。
# （沿用 xhs 看门狗 2026-06-18 的教训：广义话题词会把正在写 AI 内容的会话误判成卡死）。
_WEEKLY_LIMIT = r"weekly(?:\s+\(7-day\))?(?:\s+usage)?\s+limit"
_OTHER_LIMIT = r"(?:monthly(?: (?:code|total))?|daily|5-hour) usage limit"
_EXPLICIT_LIMIT_RE = re.compile(rf"{_WEEKLY_LIMIT}|session limit|{_OTHER_LIMIT}", re.I)
_LIMIT_RE = re.compile(
    r"(hit your (weekly|usage|session) limit"
    r"|usage limit reached"
    r"|you've reached your (usage )?limit"
    rf"|you['’]ve reached your {_WEEKLY_LIMIT}"
    rf"|you['’]ve reached your {_OTHER_LIMIT}"
    r"|/usage-credits"
    r"|rate limit(ed)? · resets"
    r"|weekly limit · resets)",
    re.I,
)


def _ts():
    return datetime.now(TZ).strftime("%H:%M:%S")


def log(msg):
    print(f"[watchdog {_ts()}] {msg}", flush=True)


# ---------- wmux ----------

def _wmux_rpc():
    return bridge_env.resolve_wmux_rpc(PROJECT)


def rpc(args, timeout=25):
    try:
        r = subprocess.run(["node", str(_wmux_rpc())] + args, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, cwd=str(PROJECT), creationflags=NO_WINDOW)
        if r.returncode != 0:
            return f"__RPC_FAIL__ exit={r.returncode}: {r.stderr or r.stdout}"
        return r.stdout or ""
    except Exception as e:                             # noqa: BLE001
        return f"__RPC_FAIL__ {type(e).__name__}: {e}"


def read_pane(pty, tail=TAIL_LINES):
    out = rpc(["read", pty, str(tail)])
    if out.startswith("__RPC_FAIL__"):
        return None
    try:
        return json.loads(out).get("text", "")
    except Exception:                                  # noqa: BLE001
        return out


# ---------- 判据（纯函数 · 可单测）----------

def find_pane_limit(text):
    """屏上有【限流渲染】就返回那一行，否则 None。纯函数。"""
    if not text:
        return None
    if not _LIMIT_RE.search(text):
        return None
    for line in text.splitlines():
        if _LIMIT_RE.search(line):
            return line.strip()[:160]
    return None


def is_limited(pane_text, quota_row):
    """**双源判定**：屏答「是哪个面板撞的」，API 答「这个号是不是真满了」，两个都成立才算。

    为什么非要两把尺子（2026-08-20 立项时定死）：
      · 只读屏不够 —— 屏是滚动的，那句 limit 提示会被后续输出挤出读窗；
      · 只读 API 不够 —— API 只知道「这个号满了」，不知道哪个面板正卡着，
        而一个号可能同时挂着好几个 bot、有的在跑有的闲着。
    返回 **(要不要换号, 理由, 是不是「说不准」)** —— 三态，不是两态。

    🩸 为什么必须有第三态「说不准」（tuf19-link16 2026-08-21 发现 · 我复现属实）：
      双源判定要求「屏命中 AND 账号=满」。但账号那一路还有第三种结果：**「问不到」**
      —— 不是「没满」，是**答不上来**（实测 ccp2：额度查询接口自己被 429 限流了）。
      旧代码把「问不到」和「没满」并成一档 ⇒ **屏上明明写着撞限流，整套什么都不做、也不告警。**
      理由文案还写着「可能是历史残留文字」，**在这种情况下这个解释本身就是错的**。
      ⇒ **判据的一路哑了，整体就沉默** —— 与刚修的「屏在动就永远救不了」是同一族：
        **不报错、看着正常、什么都没发生。**

    三态各自怎么办：
      · 屏命中 + 账号=满     → **先分短时/周窗口**；短时等恢复，周限额才换号
      · 屏命中 + 账号=问不到 → **告警但不换号**：不知道切到哪安全，宁可不动手，
                              但**绝不静默** —— 让主人看得见「这儿可能出事了，而我不敢动」
      · 屏命中 + 账号=够用   → 不动（大概率真是屏上的历史残留文字）
    """
    hit = find_pane_limit(pane_text)
    verdict = (quota_row or {}).get("verdict")
    full = verdict == "满"
    unknown = (quota_row is None) or verdict == "问不到"
    if hit and full:
        return True, f"屏命中『{hit[:60]}』+ 账号判定=满", False
    if hit and unknown:
        return False, (f"⚠️ 屏命中『{hit[:60]}』，但账号额度**问不到**"
                       f"（{'查不到该 profile' if quota_row is None else '接口答不上来'}）"
                       f" —— 不敢自动换号，需要你看一眼"), True
    if hit:
        return False, f"屏命中但账号判定={verdict}（大概率是屏上的历史残留文字）", False
    if full:
        return False, "账号满但该面板屏上没有限流渲染（这条会话可能压根没在用它）", False
    return False, "屏与账号都没有限流迹象", False


def limit_kind(pane_text, quota_row):
    """Identify the blocked quota window; a generic/full verdict alone cannot authorise failover."""
    if not find_pane_limit(pane_text) or not quota_row or quota_row.get("verdict") != "满":
        return None
    short = float(quota_row.get("session_percent") or 0) >= agent_quota.CRIT_PERCENT
    weekly = float(quota_row.get("weekly_percent") or 0) >= agent_quota.CRIT_PERCENT
    # Multiple old limit lines may remain on screen; only the last explicit one is relevant.
    explicit = next((line for line in reversed((pane_text or "").splitlines())
                     if _EXPLICIT_LIMIT_RE.search(line)), "")
    if re.search(_OTHER_LIMIT, explicit, re.I):
        return None  # recognised quota error, but no validated recovery policy for this window
    if re.search(_WEEKLY_LIMIT, explicit, re.I):
        return "weekly" if weekly else None
    if re.search(r"session limit", explicit, re.I):
        return "short" if short else None
    if short and not weekly:
        return "short"
    if weekly and not short:
        return "weekly"
    # A generic banner with both windows full cannot prove which window stopped the turn.
    if short and weekly:
        return None
    return None


def _weekly_balance(row):
    used = row.get("weekly_percent")
    monthly = row.get("monthly_percent")
    month_text = (f"月额度已用 {monthly:.0f}%，剩余 {max(0, 100 - monthly):.0f}%"
                  if monthly is not None else "")
    if used is None:
        return month_text or "周额度占用未知"
    return f"周额度已用 {used:.0f}%，剩余 {max(0, 100 - used):.0f}%" + (f"；{month_text}" if month_text else "")


def _quota_alert_line(row):
    hint = agent_quota.login_hint(row)
    detail = hint or f"{row['verdict']} · {_weekly_balance(row)}"
    return f"· {row['profile']} · {detail}"


def _screen_short_reset(pane_text, now):
    """An explicit session-limit banner can schedule a safe wait when quota API is blind."""
    lines = (pane_text or "").splitlines()[-12:]
    explicit = next((i for i in range(len(lines) - 1, -1, -1)
                     if _EXPLICIT_LIMIT_RE.search(lines[i])), None)
    if explicit is None or not re.search(r"session limit", lines[explicit], re.I):
        return None
    match = re.search(r"\bresets?\s+(\d{1,2}):(\d{2})\s*(am|pm)\b",
                      " ".join(lines[explicit:explicit + 3]), re.I)
    if not match:
        return {"session_reset_at": None, "session_reset": "—"}
    hour = int(match.group(1)) % 12 + (12 if match.group(3).lower() == "pm" else 0)
    minute = int(match.group(2))
    if minute >= 60:
        return {"session_reset_at": None, "session_reset": "—"}
    local = datetime.fromtimestamp(now, TZ)
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()
    if candidate < now:
        candidate = (candidate + 86400) if now - candidate > 6 * 3600 else now + POLL_SECONDS
    return {"session_reset_at": candidate,
            "session_reset": datetime.fromtimestamp(candidate, TZ).strftime("%m-%d %H:%M")}


# ---------- R1 · API/网络错的判据（2026-08-20 从 xhs _autopilot/watchdog.py 原样搬来）----------
#
# ⚠️ 下面这三样是踩过坑才有的，**搬的时候一行不改**，改动前先读懂为什么：
#
#  ① 防误判：只认 Claude 【自己渲染】的错误签名 "API Error:" / "API Error ("，
#     **不认正文里的话题词**。2026-06-18 xhs 实证（_test_watchdog_judge.py）：旧版用
#     "rate limited"/"overloaded"/"api error" 这类广义词扫屏，正在写 AI 内容的 worker
#     正文里含这些词就被误判成卡死、被注「继续」打断 —— 读屏无法区分「正文提到」和「真报错」。
#  ② 防抢跑：屏上有 retrying / esc to interrupt 等 = Claude 自己在重试、会自愈 → 绝不碰。
#  ③ 防自激：注入的文本**本身不含错误签名**（见 NUDGE_TEXT），否则下一轮读回来会把
#     自己的注入当成错误，无限循环。
_CLAUDE_ERR_RE = re.compile(r"api error\s*[:(]", re.I)
_ERR_TYPE_MARKERS = ("overloaded_error", "rate_limit_error", "internal_server_error", "api_error")
RETRY_MARKERS = ("retrying", "attempt ", "/10", "重试", "esc to interrupt")
NUDGE_TEXT = "继续（刚才被限流/网络抖了一下，从上次停的地方接着做）"   # ← 不含任何错误签名（防自激）
SHORT_WAKE_TEXT = ("短时额度已恢复。请从中断处继续此前已授权的任务；"
                   "若主人已暂停或取消，就保持等待并说明状态。")
NUDGE_COOLDOWN = 600         # 同一面板两次注入至少隔 10min（防 spam · 给它时间真恢复）
SELF_MARKER = "[watchdog "   # 自己面板上的日志前缀 → 绝不把自己当成卡住的会话


def find_pane_error(text):
    """可恢复的 API/网络错且未重试才返回；额度错误统一由 R2 处理。"""
    if not text or find_pane_limit(text):
        return None
    low = text.lower()
    if any(r in low for r in RETRY_MARKERS):
        return None                       # Claude 自己在 retry → 别抢
    if not (_CLAUDE_ERR_RE.search(low) or any(t in low for t in _ERR_TYPE_MARKERS)):
        return None
    for line in text.splitlines():
        ll = line.lower()
        if _CLAUDE_ERR_RE.search(ll) or any(t in ll for t in _ERR_TYPE_MARKERS):
            return line.strip()[:120]
    return None


def is_self_pane(text):
    """这块屏是不是看门狗自己的面板（自己的日志里有错误字样，不能当成卡住的会话）。"""
    return SELF_MARKER in (text or "")


# ---------- R3 · 交互 picker 的判据 ----------
# 停在 AskUserQuestion 上【等主人回答】≠ 卡死；往那儿注回车会替主人乱选一个答案。
# 两条路：结构化（桥落的 bridge-picker-<bot>.json·不读屏·免疫「高 picker 把页脚挤出读窗」）
#        + 读屏兜底。两者导入失败都退化成「永不识别」（零回归·宁可不 nudge 也别乱选）。
try:
    from jsonl_reply_extract import find_ask_picker      # noqa: E402
    from bridge_outbox import picker_load                # noqa: E402
except Exception:                                        # noqa: BLE001
    def find_ask_picker(_t):
        return None

    def picker_load(_d, _b, **_k):
        return None


def at_picker(pane_text, bot_name):
    """该面板是否停在交互 picker。

    ⚠️ **这里正是 xhs 那版烂掉两个月的地方**：它的 bot 名来自
    `xhs-card-gen/_autopilot/bridge-session-*.json`，那份名册 2026-06-27 起就冻结了
    （2026-08-20 实测命中活面板 **0/7**）⇒ `bot_name` 恒为 None ⇒ **结构化那条路永久短路**，
    只剩读屏兜底。而结构化那路存在的唯一理由就是「免疫高 picker 把页脚挤出 25 行读窗」。
    本实现直接用 Link16 真名册的 bot 名（调用方从 `feishu/_state/` 取），接缝自然消失。"""
    if bot_name:
        try:
            if picker_load(str(STATE_DIR), bot_name):
                return True
        except Exception:                                # noqa: BLE001
            pass
    return bool(find_ask_picker(pane_text))


# ---------- R6 · 水位书签损坏（断电后已自动修好，但主人必须知道）----------
# bridge_outbox.load_hwm 读到损坏的书签时会 fail-closed 退到 outbox 末尾、并追加一行日志。
# 那个动作【本身是对的】（不重放历史），但它同时意味着两件主人该知道的事：
#   ① 这台机崩过一次（断电/蓝屏，不是正常关机）；
#   ② 崩溃前最后一批还没送达的消息被跳过了 —— 它们仍在 outbox 里，可人工捞回。
# 2026-08-30 洪水那次就是这个形状，而当时这条日志还不存在，42 分钟里没有任何人知道发生了什么。
# 加这条规则的唯一理由：那个日志此前【只有写入方、没有读取方】—— 又一个静默的留痕。
def hwm_corrupt_unseen(bot_name, seen):
    """返回 (新增条数, 最后一行)。读不到/没有 → (0, "")。绝不抛。"""
    try:
        p = STATE_DIR / f"bridge-hwm-corrupt-{bot_name}.log"
        lines = [ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except (OSError, ValueError):
        return 0, ""
    n = len(lines) - int(seen or 0)
    return (n, lines[-1]) if n > 0 else (0, "")


# ---------- R4 · 飞书桥看护 ----------

def bridge_alive():
    """None=unknown; never confuse query failure with bridge death."""
    pids = bridge_process.service_pids(HERE / 'feishu_bridge.py', exclude_self=False)
    return None if pids is None else bool(pids)


REVIVE_COOLDOWN = 300        # 同一只 bot 两次自动重启至少间隔 5 分钟
REVIVE_MAX = 3               # 30 分钟内重启这么多次还起不来 → 停手，只告诉主人一次
REVIVE_WINDOW = 1800


def revive_dead_bridges():
    """R4 单 bot 看护：某只 bot 的桥意外退出（不是 stop 停的）→ 单独重启它，并告诉主人。

    只认结构信号：本机名册里的 bot 没有桥进程，且它最新的控制记录不是 stopped
    （stop 会显式记 stopped；从没在本机跑过的 bot 没有记录，一律不碰）。
    """
    import bridge_control
    rows = bridge_process.query_processes()
    if rows is None:
        return 0
    revived = 0
    for spec in _iter_bots():
        name = spec.get("name")
        if not name or bridge_process.select_pids(rows, HERE / "feishu_bridge.py", name):
            continue
        last = bridge_control.latest_state(STATE_DIR, name)
        if not last or last.get("state") == "stopped":
            continue
        alerts = _alerts_load()
        rec = alerts.get(f"{name}:revive", {})
        now = time.time()
        if now - float(rec.get("first", 0)) > REVIVE_WINDOW:
            rec = {"first": now, "count": 0}
        if now - float(rec.get("last", 0)) < REVIVE_COOLDOWN or rec.get("gave_up"):
            continue
        why = last.get("error") or bridge_control.STATE_LABELS.get(last.get("state"), "未知状态")
        manual = f"请在 link16-agent-infra 跑 python feishu/feishu_bridge.py start --bot {name}"
        if rec["count"] >= REVIVE_MAX:
            rec["gave_up"] = True
            alerts[f"{name}:revive"] = rec
            _alerts_save(alerts)
            log(f"[R4] {name} 30 分钟内已自动重启 {REVIVE_MAX} 次仍退出 → 停止自动重启")
            notify(name, "bridge_revive", f"❌ {name} 的桥 30 分钟内自动重启 {REVIVE_MAX} 次仍退出（{why}），"
                                          f"已停止自动重启。{manual}")
            continue
        rec.update(last=now, count=rec["count"] + 1)
        alerts[f"{name}:revive"] = rec
        _alerts_save(alerts)
        try:
            subprocess.run([sys.executable, str(HERE / "feishu_bridge.py"), "start", "--bot", name],
                           cwd=str(PROJECT), timeout=150, check=True, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            result = "已自动重启 ✅"
        except (OSError, subprocess.SubprocessError) as exc:
            result = f"自动重启失败 ❌（{str(exc)[:120]}）；{manual}"
        log(f"[R4] {name} 桥意外退出（{why}）→ {result}")
        notify(name, "bridge_revive", f"🔁 {name} 的桥意外退出（{why[:120]}），{result}")
        revived += 1
    return revived


def _allow(pty):
    """注入时带 --allow-ws：wmux-rpc 守卫默认只放行 workspace.list[0]，多 bot 环境不带会被 DENIED。"""
    out = rpc(["rpc", "workspace.list", "{}"])
    if out.startswith("__RPC_FAIL__"):
        return []
    try:
        for w in json.loads(out or "[]"):
            if pty in (w.get("ptyIds") or []):
                return ["--allow-ws", w["id"]] if w.get("id") else []
    except Exception:                                    # noqa: BLE001
        pass
    return []


def nudge_pane(pty, text=None):
    """往卡住的面板注一句话（默认 NUDGE_TEXT）。返回 True=注了。"""
    allow = _allow(pty)
    if rpc(["send", pty, text or NUDGE_TEXT] + allow).startswith("__RPC_FAIL__"):
        return False
    return not rpc(["key", pty, "enter"] + allow).startswith("__RPC_FAIL__")


# ---------- R5 · Codex 回合被服务端掐断（含 OpenAI 安全分类器 invalid_prompt）----------
#
# 🩸 2026-08-25 tb24-voiceover 实证（这条规则的立项现场，别删这段）：
#   07:51:02 Codex 已经把答复写完了（rollout 里躺着完整的 agent_message），
#   07:51:04 紧接着的续跑请求被 OpenAI 判成 `invalid_prompt`：
#     "Invalid prompt: your prompt was flagged as potentially violating our usage policy."
#   于是这一轮以 `task_complete{error, last_agent_message: null}` 收尾 ⇒ 两处同时断：
#     ① 桥只在 `final` 事件上回传 → **主人在飞书一个字都没收到**；
#     ② 自主推进的 loop 被就地掐死 → **没有任何东西会再踢它一脚**。
#   主人当天三次手动追问（15:43 / 15:45 / 15:47）被同一个分类器逐条拦下，
#   到 08-26 01:12 才自己恢复 —— 单这一天静默烧掉 **17 小时 18 分**。
#   而看门狗全程 0 动作：R1 只认 "API Error:"、R2 只认限流横幅，**这个错谁都不认**。
#   安全/权限类拒绝只能停下并报告；不能把其他同形报告当作绕过的依据。
#
# ⚠️ 为什么这条**不读屏**（和 R1/R2 反着来，不是随手换了个实现）：
#   这个错的屏幕文本是一句大白话（"your prompt was flagged…"），**正文可以原样出现**
#   —— 写下这条规则的当天，主人就把这句话原文贴进了另一个 bot 的会话里。
#   2026-06-18 那条老教训（读屏分不清「正文提到」和「真报错」）在这儿是**加倍**成立的。
#   Codex 自己写的 rollout JSONL 里的 `task_complete.error` 是结构化字段、**只有 Codex 自己会写**，
#   正文再怎么提也伪造不出来 ⇒ 这才是站得住的判据。顺带白拿两样：
#   「现在到底有没有在跑」（后面有没有更新的 task_started）+ 精确到秒的断点时间。
_POLICY_RE = re.compile(r"invalid_prompt|flagged as potentially violating", re.I)
_TURN_EVENTS = ("task_started", "task_complete", "turn_aborted")
POLICY_NUDGE_TEXT = "继续推进（上一轮在服务端被掐断了，从上次停的地方接着做）"
POLICY_NUDGE_MAX = 3         # 同一事故最多三次连接错误续跑；预算跨守护重启保留
ROLLOUT_TAIL_BYTES = 4 * 1024 * 1024
_ROLLOUT_CACHE = {}          # {(bot, thread): Path} —— sessions/ 递归 glob 不便宜，解析一次就存住


def last_turn_event(tail_text, with_timestamp=False):
    """Return the latest structured turn event, including running and manual stop."""
    last = None
    for line in (tail_text or "").splitlines():
        if not any(k in line for k in _TURN_EVENTS):
            continue                      # 便宜的预筛（rollout 绝大多数行是 reasoning / tool 输出）
        try:
            event = json.loads(line)
            payload = event.get("payload") or {}
        except Exception:                 # noqa: BLE001
            continue                      # 尾部截断出来的半行 → 跳过
        if payload.get("type") in _TURN_EVENTS:
            last = payload
            if with_timestamp:
                last = dict(payload, _event_timestamp=event.get("timestamp"))
    return last


def find_dead_turn(tail_text):
    """Return an unhandled failed turn; running, manual stop, success and quota are excluded."""
    last = last_turn_event(tail_text)
    if not last or last.get("type") != "task_complete":
        return None
    err = str(((last.get("error") or {}).get("message") or "")).strip()
    if not err or _LIMIT_RE.search(err):
        return None
    return {"turn": str(last.get("turn_id") or ""), "error": err[:200],
            "policy": bool(_POLICY_RE.search(err))}


def codex_thread_id(bot_name, *, state_dir=None):
    """这个 bot 当前挂在哪个 Codex thread 上。读桥自己落的状态文件，**读不到就返 None、绝不猜**。"""
    for name in (f"bridge-codex-app-thread-{bot_name}.json",
                 f"bridge-codex-app-ready-{bot_name}.json"):
        try:
            tid = json.loads((Path(state_dir or STATE_DIR) / name).read_text(encoding="utf-8")).get("thread_id")
        except Exception:                 # noqa: BLE001
            continue
        if tid:
            return str(tid)
    return None


def codex_rollout_path(bot_obj, thread_id, bot_name=None):
    """Resolve the exact rollout bound to one Codex thread; never pick newest."""
    key = (bot_name, thread_id)
    path = _ROLLOUT_CACHE.get(key)
    if path is None or not path.exists():
        try:
            root = agent_runtime._codex_home(bot_obj) / "sessions"
        except Exception:                 # noqa: BLE001
            return None
        hits = sorted(root.glob(f"**/rollout-*-{thread_id}.jsonl"))
        if len(hits) != 1:
            return None
        path = hits[0]
        _ROLLOUT_CACHE[key] = path
    return path


def codex_rollout_tail(bot_obj, thread_id, bot_name=None, tail=ROLLOUT_TAIL_BYTES):
    """`<codex_home>/sessions/**/rollout-*-<thread>.jsonl` 的尾巴。找不到返 None（不退而求其次找别的文件——
    同一个 cwd 上可能挂着好几个 bot，猜错文件就是给别人的故障记在这个 bot 头上）。"""
    path = codex_rollout_path(bot_obj, thread_id, bot_name=bot_name)
    if path is None:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - tail))
            return f.read().decode("utf-8", "replace")
    except Exception:                     # noqa: BLE001
        return None


def codex_handoff_source(bot_name, profile, cwd):
    """Resolve Codex history from the exact live app-server binding."""
    ready_path = STATE_DIR / f"bridge-codex-app-ready-{bot_name}.json"
    try:
        ready = json.loads(ready_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError("Codex handoff 缺精确 app-server binding") from exc
    thread = str(ready.get("thread_id") or "")
    if (not thread or str(ready.get("profile") or "") != str(profile or "")
            or Path(str(ready.get("cwd") or "")).resolve() != Path(str(cwd or "")).resolve()):
        raise ValueError("Codex handoff binding 与当前 profile/workspace 不一致")
    bot_obj = {"name": bot_name, "profile": profile}
    path = codex_rollout_path(bot_obj, thread, bot_name=bot_name)
    if path is None:
        raise ValueError("Codex handoff 找不到该 thread 的唯一 rollout")
    return {"transcript": str(path), "session_id": thread, "transcript_runtime": "codex"}


def _is_codex(bot_obj):
    """这个 bot 是不是 Codex runtime。认不出就当不是（宁可 R5 对它失明，也别对 Claude 面板乱动手）。"""
    try:
        return agent_runtime.runtime_name(bot_obj) == "codex"
    except Exception:                     # noqa: BLE001
        return False


def codex_dead_turn(bot_name, bot_obj, *, state_dir=None):
    """R5 的对外入口：这个 bot 是不是「最后一个回合被掐断、现在谁都不会再踢它」。

    返回 (错误结果, 最后回合事件)。读不到事件返回 None，进心跳的失明计数。
    保留事件类型，才能区分「正在重试」和「已成功/手动停止」，正确维护连续失败次数。
    """
    if not _is_codex(bot_obj):
        return None, None
    thread = codex_thread_id(bot_name, state_dir=state_dir) if state_dir is not None else codex_thread_id(bot_name)
    if not thread:
        return None, None
    tail = codex_rollout_tail(bot_obj, thread, bot_name=bot_name)
    if tail is None:
        return None, None
    if not any(k in tail for k in _TURN_EVENTS):
        # 尾巴里一条回合事件都没有（单个回合的输出超过 ROLLOUT_TAIL_BYTES 时会这样）——
        # 这把尺子**对它没有读数**，绝不能返回「一切正常」：那就又是一条「尺子坏了但输出正常」。
        return None, None
    last = last_turn_event(tail, with_timestamp=True)
    if last:
        last["_thread_id"] = thread
    return find_dead_turn(tail), last


def recover_failed_session(bot, dead, last, incident):
    """One fresh same-profile session, only after exact idle/empty revalidation.

    Reserve the restart durably before close. A crash or ambiguous delivery
    never authorizes another close/start. The old transcript and Inbox survive.
    """
    import feishu_bridge as fb
    import cron_delivery
    name = bot['name']
    with fb.bridge_injection.injection_lock(STATE_DIR, 'ensure-session', name):
        rec = fb.load_session(name) or {}
        profile = agent_runtime.profile_name(bot, required=True)
        if rec.get('profile') != profile or not rec.get('workspace_id') or not rec.get('pty'):
            raise RuntimeError('故障会话身份不完整或已切换；不关闭')
        with fb.bridge_injection.injection_lock(STATE_DIR, 'tui-inject', rec['workspace_id']):
            current_dead, current_last = codex_dead_turn(name, bot)
            if (not current_dead or current_dead['turn'] != dead['turn']
                    or current_last.get('_thread_id') != last.get('_thread_id')):
                return False  # New user input/native progress wins over recovery.
            activity = bridge_activity.read_activity(STATE_DIR, bot)
            if not (activity.get('state') == 'idle' or (
                    activity.get('state') == 'failed'
                    and activity.get('key') == (last.get('_thread_id'), dead['turn']))):
                return False
            if not cron_delivery.empty_composer(fb.read_screen(rec['pty'], None)):
                raise RuntimeError('输入框仍有草稿；保留现场，不关闭')
            pack = snapshot_handoff(name, reason='回合请求失败后的同账号恢复')
            if pack.get('session_id') != last.get('_thread_id'):
                raise RuntimeError('交接历史与故障 thread 不一致；不关闭')
            saved = persist_handoff_pack(pack)  # Saving must succeed before close.
            if not turn_recovery.reserve(STATE_DIR, name, incident, 'fresh', time.time()):
                return False
            try:
                fb._close_session_runtime_unlocked(bot)
                ws, pty, _, _ = fb._ensure_session_unlocked(bot)
                new_thread = codex_thread_id(name)
                current = fb.load_session(name) or {}
                if (not new_thread or new_thread == last.get('_thread_id')
                        or current.get('profile') != profile or current.get('cwd') != rec.get('cwd')):
                    raise RuntimeError('新会话身份/目录未核实，未交接任务')
                turn_recovery.patch(STATE_DIR, name, incident, phase='recovering',
                                    thread=new_thread, handoff=str(saved))
                prompt = (f'[故障恢复] 保持账号 {profile} 与工作目录，接续已授权的任务。\n'
                          f'{turn_recovery.RESUME_PROMPT}\n'
                          f'交接包：{saved}（含原会话与后台任务线索；先核后台是否仍运行）。\n'
                          f'{_handoff_history_hint(pack)}\n'
                          '先读有界上下文，再按需回查精确历史；禁止整份灌入旧会话。')
                job = dict(name='watchdog-recovery', bot=name, prompt=prompt,
                           _turn_recovery=incident, _scheduled_stamp=incident)
                marker = f'{prompt} [飞书 from=watchdog:{name} to={name} via=故障恢复 · route=p2a]'
                cron_delivery.submit(fb, bot, job, ws, pty, marker)
                # submit requires the native receipt, not a successful paste RPC.
                return True
            except Exception as exc:
                turn_recovery.patch(STATE_DIR, name, incident, phase='stopped',
                                    binding_unknown=True, recovery_error=str(exc)[:300])
                raise


def handle_failed_turn(bot, dead, last, *, auto=True):
    """Persistent R5 budget; Cron consults the same incident before each write."""
    name = bot['name']
    row = turn_recovery.observe(STATE_DIR, name, dead, last, current_thread=lambda: codex_thread_id(name))
    if not row or (not dead and row.get('phase') not in ('stopped', 'restarting')):
        return False
    incident, now = row['incident'], time.time()
    if row['phase'] == 'failed' and row['kind'] == 'fresh' and auto:
        try:
            if recover_failed_session(bot, dead, last, incident):
                turn_recovery.notice_once(STATE_DIR, name, incident, 'recovered', lambda: notify(
                    name, 'turn_recovered', f'✅ {name} 原会话请求失败；已保留历史并新建同账号会话。'
                    '恢复指令已获原生接收回执，将按原规则继续中断任务并核验补做，避免重复发布。'))
                return True
            return False
        except Exception as exc:
            row = turn_recovery.patch(STATE_DIR, name, incident, phase='stopped', recovery_error=str(exc)[:300])
    elif row['phase'] == 'failed' and row['kind'] == 'retry':
        if (row['turn'] not in row['attempts'] and len(row['attempts']) < POLICY_NUDGE_MAX
                and now - row.get('last_action', 0) >= NUDGE_COOLDOWN):
            ok = retry_failed_turn(bot, dead, last, incident, now)
            if ok is None:
                return False
            if not ok:
                row = turn_recovery.patch(STATE_DIR, name, incident, phase='stopped',
                                          recovery_error='续跑发送失败或结果未知，不重复发送')
            else:
                turn_recovery.notice_once(STATE_DIR, name, incident, 'retrying', lambda: notify(
                    name, 'policy_nudged', f'{name} 回合因连接错误中断，已发送有界续跑请求，等待原生回合结果；'
                    '期间定时任务保留，不向失败会话追加。'))
                return True
        else:
            if (len(row['attempts']) < POLICY_NUDGE_MAX
                    and (row['turn'] not in row['attempts'] or now - row.get('last_action', now) < NUDGE_COOLDOWN)):
                return False
            row = turn_recovery.patch(STATE_DIR, name, incident, phase='stopped')
    elif row['phase'] == 'failed':
        row = turn_recovery.patch(STATE_DIR, name, incident, phase='stopped')
    # Never repeat a stopped notification every 30 minutes or after restart.
    if row['phase'] in ('stopped', 'restarting'):
        turn_recovery.notice_once(STATE_DIR, name, incident, 'stopped', lambda: notify(
            name, 'turn_stopped', f'❌ {name} 自动恢复已停止；本次故障只提醒一次。'
            '定时任务和原记录保留，Cron 不再向故障会话投递。\n'
            f'错误：{row.get("recovery_error") or row.get("error", "")[:200]}'))
    return False


def retry_failed_turn(bot, dead, last, incident, now):
    """Check the native state again under both writer locks before one nudge."""
    import bridge_injection
    name = bot['name']
    with bridge_injection.injection_lock(STATE_DIR, 'ensure-session', name):
        rec = session_record(name)
        if not rec.get('workspace_id') or not rec.get('pty'):
            return False
        with bridge_injection.injection_lock(STATE_DIR, 'tui-inject', rec['workspace_id']):
            current_dead, current_last = codex_dead_turn(name, bot)
            activity = bridge_activity.read_activity(STATE_DIR, bot)
            if (not current_dead or current_dead['turn'] != dead['turn']
                    or current_last.get('_thread_id') != last.get('_thread_id')
                    or not (activity.get('state') == 'idle' or (
                        activity.get('state') == 'failed'
                        and activity.get('key') == (last.get('_thread_id'), dead['turn'])))):
                return None
            import cron_delivery
            if not cron_delivery.empty_composer(read_pane(rec['pty'])):
                return False
            if not turn_recovery.reserve(STATE_DIR, name, incident, 'retry', now,
                                         cooldown=NUDGE_COOLDOWN, retries=POLICY_NUDGE_MAX):
                return None
            return nudge_pane(rec['pty'], POLICY_NUDGE_TEXT)


# ---------- R8 · 回合进行中静默：屏上在跑、但很久没有任何回传（请求发出去了、响应永不回来）----------
#
# 🩸 2026-09-09 tb26-baseball-5 实证（这条规则的立项现场）：
#   19:55:46 Codex 把一个 6.9 MB 的 /responses 请求经本机代理发出，响应头再也没回来。
#   Codex 0.153.4 发这个请求时 timeout=None（codex-api/src/provider.rs），`stream_idle_timeout_ms`
#   只包在「响应头到达之后」的正文流上，`request_max_retries` 只在「返回了错误」时触发。
#   于是它既不报错也不重试：屏上 Working 计时一直走，飞书零回传，直到主人第二天 09:52
#   在终端按 Esc 才醒（Codex 日志里就是一条 op: Interrupt）。R5 只认「回合以错误收尾」，
#   看到回合进行中就跳过 → 落在盲区；桥的「回程静默」卡只在主人刚发过一条没回的消息时才查，
#   主人不发消息它一次都不看（主人 2026-09-11 原话：「必须让我发消息给他，他才会检测」）。
#
# 2026-09-14 baseball-zhen：回合已 completed，TUI 仍显示 Working、wmux 仍报 running。
# 两者只能作诊断，不能授权打断。改读该 bot 平台自己的结构化记录（bridge_activity._READERS：
# Codex 问 app-server、Claude 读钉住的 transcript、Kimi 读 Wire 日志；2026-09-26 起三平台一视同仁），
# 与桥共用 SilenceClock：只有同一回合连续确认 active 才计时；等待/结束/未知都清零；未知只在原因变化时记日志。
# 满一小时后复查回合与未完成工具；未知不打断，长工具只提醒，同一回合最多打断一次。
STALL_MIN = bridge_activity.SILENT_MINUTES
STALL_NUDGE_TEXT = ("⚠️ 看门狗确认本回合执行中连续 {mins} 分钟无回传，按了一下 Esc。"
                    "先核对当前任务授权：若正在等主人答复、查看或已暂停，说明等待原因并保持等待；"
                    "否则检查停住原因，继续此前已授权的任务并回一条进度。自动提醒不代表主人批准恢复暂停任务。")


def interrupt_pane(pty):
    """= 主人在那个面板按一下 Esc。返回 True=键发出去了（wmux 只保证送达，TUI 理不理会看下一轮）。"""
    out = rpc(["key", pty, "escape"] + _allow(pty))
    return not out.startswith("__RPC_FAIL__")


# ---------- 告警 ----------

def _alerts_load():
    try:
        return json.loads(ALERTS_PATH.read_text(encoding="utf-8"))
    except Exception:                                  # noqa: BLE001
        return {}


def _alerts_save(data):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        ALERTS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:                             # noqa: BLE001
        log(f"告警状态写入失败（忽略）：{e}")


# 状态类（会持续成立）→ 冷却；动作类（一次性）→ 必发不吞。
_STATEFUL_KINDS = {"limit", "no_target", "short_wait_failed", "policy_stuck", "hwm_corrupt", "stall_stuck"}


def _alert_target(bot_name):
    """告警发给谁 —— 三级兜底，**别只认 session 的 chat_id**。

    🩸 2026-08-20 tb25-link16 抓到的自噬 bug（TB25 第一次真实换号时暴露）：
      `send_feishu_msg` 不给 `--to` 时默认取 `bridge-session-<bot>.json` 的 `chat_id`，
      而**冷启的会话文件压根没有这个字段**。于是：
        21:27:52 [tb25-ccp] DM 告警 limit  → ❌ 没有可发目标
        21:28:27 [tb25-ccp] DM 告警 handed → ❌ 没有可发目标
        21:28:27 ✅ tb25-ccp ccp2 → ccp 换号 + 接手完成
      **换号成功了，主人一个字都没收到。**
      更糟的是它是个**自噬结构**：failover 自己会关掉旧会话再冷启，
      所以第二条 `handed` 告警**必然**没有 chat_id ⇒ **换号越成功，越发不出告警**。
      （TB25 实测 20 个 session 文件里 7 个缺 chat_id；本机 21 个全都有 —— 所以这个 bug
      在 TB24 永远暴露不出来，又一条只有跨机才验得出的失效。）

    ⚠️ **open_id 是按 app 隔离的**：同一个人在不同 bot 眼里 id 不同
      （tb25 实测：主人在 tb25-ccp 眼里是 ou_xxxxxxx16…、在 tb25-link16 眼里是 ou_xxxxxxx17…；
      本机 22 个 owner 文件有 16 个不同 open_id）。
      ⇒ **必须读那个 bot 自己的 owner 文件**，绝不能拿别的 bot 的 open_id 去发。
    """
    rec = session_record(bot_name)
    if rec.get("chat_id"):
        return rec["chat_id"]
    owner = STATE_DIR / f"bridge-owner-{bot_name}.json"
    try:
        oid = json.loads(owner.read_text(encoding="utf-8")).get("open_id")
        if oid:
            return oid                      # 该 bot 视角下的主人 open_id（DM 直达）
    except Exception:                       # noqa: BLE001
        pass
    return None                             # 交给调用方如实报失败，别静默


def notify(bot_name, kind, text, *, incident=None):
    """发到【主人与这个 bot 的 DM】。用哪个 bot 发就等于说明是哪条线，主人不用猜。

    这是本 plan 相对旧看门狗最重要的一处改动：旧的调 xhs `scripts/notify.py`，
    走的是**飞书自定义机器人 webhook**（另一个群）——所以主人在 DM 里永远看不到（实测）。

    返回 True = **DM 确认送出去了**。调用方必须认这个返回值：
    告警是整套设计里唯一面向人的出口，它失败而流程照打 ✅，就是又一个假绿灯。

    2026-08-30 主人拍板拆掉 webhook 退路：兜底给失败开了一条特殊通道，让「没送到」
    长得像「送到了」。发不到主人自己会察觉（bot 不吭声就是信号），届时他直接找 link16
    或上机器看。所以这里 DM 失败就是失败，不改投任何地方。"""
    alerts = _alerts_load()
    if incident is not None:
        key = f"{bot_name}:quota_notice"
        previous = alerts.get(key) or {}
        if previous.get("incident") == incident:
            log(f"[{bot_name}] 同一额度事故已通知，不再重复发")
            return False
        alerts[key] = {"incident": incident, "kind": kind, "claimed": time.time()}
        _alerts_save(alerts)
    elif kind in _STATEFUL_KINDS:
        key = f"{bot_name}:{kind}"
        last = float(alerts.get(key, {}).get("last", 0))
        if time.time() - last < ALERT_COOLDOWN:
            log(f"[{bot_name}] {kind} 在冷却内，不重复发")
            return False
    # ⚠️ 必须洗掉 FEISHU_BRIDGE_SESSION 再起子进程 —— 不是绕闸，是【让闸看到正确的身份】：
    #   PLAN-920 的发送者闸拦的是「agent 会话冒用别的 bot 发消息」，它的可信锚点是
    #   FEISHU_BRIDGE_SESSION（桥 spawn 会话时焊死）。`bridge_env.assert_sender_identity` 的注释
    #   明写：「me 未设 → 纯 terminal / 操作者手动 / **cron 守护进程本身** → 无锚可校验 → 放行」。
    #   看门狗守护进程与 cron 同属基础设施，正常起（bridge_watchdog.py start = detached 子进程）
    #   本来就没有这个变量。只有【从某个 bot 的会话里手动跑 failover】时才会继承到别人的身份，
    #   于是被闸挡下（2026-08-20 首次真跑实测：我从 tb24-link16 会话里跑，被正确拦住）。
    #   这里显式清掉，让手动跑和守护进程跑走同一条路径。
    #   安全边界：它只发本文件里写死的告警模板、且只发关于【那个 bot 自己】的状态，不转发任意文本。
    env = {k: v for k, v in os.environ.items() if k != "FEISHU_BRIDGE_SESSION"}
    target = _alert_target(bot_name)
    args = [sys.executable, str(HERE / "send_feishu_msg.py"), "--bot", bot_name, "--text", text]
    if target:
        args += ["--to", target]
    try:
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=90, cwd=str(PROJECT),
                           env=env, creationflags=NO_WINDOW)
        ok = r.returncode == 0
        if incident is not None:
            alerts = _alerts_load()
            key = f"{bot_name}:quota_notice"
            if (alerts.get(key) or {}).get("incident") == incident:
                alerts[key].update(last=time.time(), last_notice_ok=ok)
                _alerts_save(alerts)
        elif ok and kind in _STATEFUL_KINDS:
            alerts = _alerts_load()
            alerts.setdefault(f'{bot_name}:{kind}', {})['last'] = time.time()
            _alerts_save(alerts)
        if not ok:
            # 2026-08-30 起不再改投任何通道：喊清楚、如实返回 False，让调用方把「没通知到」
            # 记进心跳账（见下面 failover 的 undelivered 记录），主人上机器时一眼看得见。
            log(f"[{bot_name}] ❌ DM 告警发不出（{(r.stderr or r.stdout or '')[:100]}）"
                f"·不改投别处（兜底已拆除）")
        log(f"[{bot_name}] DM 告警 {kind} → {'✅' if ok else '❌ ' + (r.stderr or '')[:120]}")
        return ok
    except Exception as e:                             # noqa: BLE001
        log(f"[{bot_name}] DM 告警失败：{e}")
        return False


# ---------- R2 · 短时额度的一次性恢复点（由现有 watchdog 轮询，无第二个计划任务）----------

def _quota_incident(bot_name, profile, pane_text, row=None):
    rec = session_record(bot_name)
    session = rec.get("session_id") or rec.get("jsonl") or rec.get("pty") or "unknown-session"
    reset = (row or {}).get("weekly_reset") or "unknown-reset"
    return f"{session}|{profile}|{find_pane_limit(pane_text) or 'quota'}|{reset}"


def _short_waits_load():
    if not SHORT_WAIT_PATH.exists():
        return {}
    try:
        jobs = json.loads(SHORT_WAIT_PATH.read_text(encoding="utf-8"))
        if isinstance(jobs, dict):
            return {name: job for name, job in jobs.items()
                    if isinstance(name, str) and isinstance(job, dict)}
    except (OSError, ValueError) as exc:
        log(f"短时恢复点读取失败，保留原文件并继续巡检：{exc}")
    return {}


def _short_waits_save(jobs):
    """Atomic replacement keeps scheduled one-shot wakeups across watchdog restarts."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        temporary = SHORT_WAIT_PATH.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(jobs, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temporary, SHORT_WAIT_PATH)
        return True
    except OSError as exc:
        log(f"短时恢复点写入失败：{exc}")
        return False


def _short_identity(rec):
    return {key: rec.get(key) for key in ("profile", "pty", "workspace_id", "jsonl")}


def _inbound_size(bot_name):
    """A later owner/peer message takes control away from this automatic wakeup."""
    try:
        return (STATE_DIR / f"bridge-inbound-{bot_name}.jsonl").stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def _short_due(row, now):
    stamp = row.get("session_reset_at")
    return float(stamp) if isinstance(stamp, (int, float)) and stamp > now else now + POLL_SECONDS


def _arm_short_wait(bot_name, rec, row, jobs, now, *, incident=None):
    identity = _short_identity(rec)
    if not all(identity.get(key) for key in ("profile", "pty", "workspace_id")):
        notify(bot_name, "short_wait_failed",
               f"⚠️ {bot_name} 被短时限额挡住，但会话身份不完整，无法安全安排到点唤醒；"
               f"{_weekly_balance(row)}。看门狗不会切账号。", incident=incident)
        return False
    inbound_size = _inbound_size(bot_name)
    if inbound_size is None:
        notify(bot_name, "short_wait_failed",
               f"⚠️ {bot_name} 被短时限额挡住，但无法读取后续消息记录，"
               "不能安全安排自动唤醒；看门狗不会切账号。", incident=incident)
        return False
    due = _short_due(row, now)
    job = jobs.get(bot_name)
    if not isinstance(job, dict) or job.get("identity") != identity:
        job = {"identity": identity, "due_at": due, "notified": False,
               "status": "scheduled", "inbound_size": inbound_size}
        jobs[bot_name] = job
        if not _short_waits_save(jobs):
            jobs.pop(bot_name, None)
            return False
    elif abs(job.get("due_at", 0) - due) > POLL_SECONDS and row.get("session_reset_at", 0) > now:
        job["due_at"] = due
        _short_waits_save(jobs)
    if not job["notified"]:
        reset = row.get("session_reset") or "—"
        time_note = (f"预计 {reset} 恢复" if row.get("session_reset_at")
                     else "接口未给恢复时间；每 2 分钟复查")
        notify(bot_name, "short_wait",
               f"🟡 {bot_name} 的 {rec['profile']} **短时会话限额**挡住了当前任务；"
               f"{time_note}。{_weekly_balance(row)}。"
               "看门狗保留原会话，恢复后只唤醒一次，不切账号。", incident=incident)
        job["notified"] = True
        _short_waits_save(jobs)
    return True


def _active_limit_footer(screen):
    """Only a current TUI limit footer authorises a wakeup, not old text in a transcript."""
    tail = (screen or "").splitlines()[-12:]
    hits = [i for i, line in enumerate(tail)
            if re.search(r"usage limit reached|hit your session limit|rate limit(?:ed)? · resets", line, re.I)]
    if not hits or hits[-1] < len(tail) - 5:
        return False
    # Claude may resume by itself at the reset minute while the old banner is still visible.
    return not any(re.search(r"^\s*[●✻✶]\s*(?:Working|Thinking|Running|Generating)\b", line, re.I)
                   for line in tail[hits[-1] + 1:])


def _resume_short_waits(jobs, quota, bot_by_pty, bots, now):
    """Fire and remove due one-shot jobs; a changed session or active work is never nudged."""
    changed = False
    resumed = set()
    for bot_name, job in list(jobs.items()):
        if job.get("status") == "firing":
            notify(bot_name, "short_resume_failed",
                   f"⚠️ {bot_name} 的一次性唤醒在看门狗重启前进入提交阶段，结果未能确认；"
                   "已销毁任务，避免重复注入，请查看原面板。")
            jobs.pop(bot_name, None)
            changed = True
            continue
        if bot_name not in bots or bots[bot_name].get("profile") != (job.get("identity") or {}).get("profile"):
            jobs.pop(bot_name, None)
            changed = True
            continue
        identity = job.get("identity") or {}
        rec = session_record(bot_name)
        if identity != _short_identity(rec):
            jobs.pop(bot_name, None)
            changed = True
            log(f"[{bot_name}] 原会话已变化，销毁短时恢复点")
            continue
        inbound_size = _inbound_size(bot_name)
        if inbound_size is None:
            job["due_at"] = now + POLL_SECONDS
            changed = True
            continue
        if (inbound_size is not None and job.get("inbound_size") is not None
                and inbound_size != job["inbound_size"]):
            jobs.pop(bot_name, None)
            changed = True
            log(f"[{bot_name}] 等待期间有新输入，交由当前会话处理；销毁自动恢复点")
            continue
        if now < float(job.get("due_at") or 0):
            continue
        row = quota.get(identity.get("profile"))
        if not row or row.get("status") != "ok":
            job["due_at"] = now + POLL_SECONDS
            changed = True
            continue
        if float(row.get("session_percent") or 0) >= agent_quota.CRIT_PERCENT:
            job["due_at"] = _short_due(row, now)
            changed = True
            continue
        if float(row.get("weekly_percent") or 0) >= agent_quota.CRIT_PERCENT:
            jobs.pop(bot_name, None)  # 周额度已挡住，交给下一轮 R2 周额度分支
            changed = True
            continue
        pty = identity["pty"]
        if bot_by_pty.get(pty) != bot_name:
            job["due_at"] = now + POLL_SECONDS
            changed = True
            continue
        screen = read_pane(pty)
        if screen is None:
            job["due_at"] = now + POLL_SECONDS
            changed = True
            continue
        if at_picker(screen, bot_name):
            jobs.pop(bot_name, None)
            changed = True
            log(f"[{bot_name}] 当前在等用户选择，销毁短时恢复点，不注入")
            continue
        if _active_limit_footer(screen):
            import feishu_bridge as fb  # 惰性加载；复用桥的串行注入及提交校验
            job["status"] = "firing"
            if not _short_waits_save(jobs):
                job["status"] = "scheduled"
                continue  # 未持久化“将要注入”，不能执行可能在重启后重复的动作
            try:
                submitted = fb._inject(pty, identity["workspace_id"], SHORT_WAKE_TEXT, runtime_bot=bots[bot_name])
            except Exception as exc:  # noqa: BLE001
                submitted = False
                log(f"[{bot_name}] 短时恢复注入异常：{exc}")
            if submitted:
                notify(bot_name, "short_resumed",
                       f"✅ {bot_name} 的 {identity['profile']} 短时额度已恢复，原会话已收到一次继续指令。"
                       f"{_weekly_balance(row)}。")
                resumed.add(bot_name)
            else:
                notify(bot_name, "short_resume_failed",
                       f"⚠️ {bot_name} 短时额度已恢复，但原会话的继续指令没有确认提交；"
                       "请到原面板检查输入框。不会重复注入或切账号。")
        else:
            log(f"[{bot_name}] 限额横幅已消失，原生自动恢复或人为取消；不额外注入")
        jobs.pop(bot_name, None)  # 成功、失败或已自愈都只触发一次
        changed = True
    if changed:
        _short_waits_save(jobs)
    return resumed


def _notify_bridge_down():
    """「桥进程挂了」不属于任何单个 bot，但仍然走 DM —— 不需要第二条通道。

    这里原本发群喇叭 webhook，理由写着「桥挂了就发不出 DM」。**那句是错的**：
    notify() 是 shell 出 send_feishu_msg.py，它直连飞书 REST、不经过桥进程。
    2026-08-30 实测：停掉 tb24-notes-3 的桥进程后用它发 DM 仍然 ✅ 已发。
    于是 webhook 的最后一条存在理由也没了，随全部兜底一起拆除。

    挑名册里第一个能解析出告警目标的 bot 代为播报 —— 选的是【发信人】，
    不是第二条通道：消息仍然只进主人那一个 DM。
    """
    text = ("⚠️ 看门狗：飞书桥进程挂了（之前在线）· "
            "恢复：在 link16-agent-infra 仓跑 python feishu/feishu_bridge.py start")
    for spec in _iter_bots():
        name = spec.get("name")
        if name and _alert_target(name):
            return notify(name, "bridge_down", text)
    log("⚠️ 桥挂了，但名册里没有任何 bot 能解析出告警目标 → 只进日志")
    return False


def _heartbeat_write(panes, acted, checks=None):
    """把「上次巡检时间 / 在看护几个面板 / 本轮动作数」落盘 —— status 要报的三样之一。"""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        prev = {}
        hp = STATE_DIR / HEARTBEAT_PATH_NAME
        if hp.exists():
            try:
                prev = json.loads(hp.read_text(encoding="utf-8"))
            except Exception:                            # noqa: BLE001
                prev = {}
        hp.write_text(json.dumps({
            "at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "epoch": int(time.time()),
            "panes": panes,
            "checks": checks or {},
            "acted_this_round": acted,
            "acted_total": int(prev.get("acted_total") or 0) + acted,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:                                    # noqa: BLE001
        pass


# ---------- 会话记录 / 交接包 ----------

def session_record(bot_name):
    p = STATE_DIR / f"bridge-session-{bot_name}.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:                                  # noqa: BLE001
        return {}


# 扫描时要滤掉的【自己造成的噪音】—— 2026-08-20 首跑实测教训：
# 第一版拿项目名去 match 命令行，结果列出来的 6 个里有 3 个是【扫描这一刻我自己起的】
# （执行查询的 powershell、包着它的两个 bash），而真正的 4 对 render shell 一个没抓到
# —— 它们的命令行是相对路径 `scripts/render-p002.sh`，压根不含项目名。
# 典型的「尺子坏了但输出正常」：输出看着挺像样（6 条！），但那 6 条全是错的。
_SELF_NOISE = ("bridge_watchdog", "feishu_bridge", "Win32_Process", "ConvertTo-Json",
               "wmux", "agent_quota")
_SELF_AGE_SEC = 180          # 比我启动还晚的进程，几乎必然是我自己拉起来的


def scan_background(cwd):
    """交接给新会话的「上个会话留下了什么在跑」。**两个互补探针，都不完整，所以都报。**

    为什么要两个：
      · **进程探针**只能匹配命令行。Windows 的 WMI 拿不到进程的工作目录，而后台任务常常是
        `nohup bash scripts/xxx.sh &` 这种**相对路径**起的 —— 命令行里没有项目名，匹配不到；
        它们还是**孤儿**（父进程已死，2026-08-20 实测祖先链断在自己身上），树遍历也找不到。
      · **文件探针**补上这块：项目目录下最近被改过的日志/产物，直接回答「有没有活还在动」，
        而且**天然通用**（不认识任何具体项目）。

    为什么必须带 CPU 和 mtime 两个佐证，而不能只列「进程还在」：
      2026-08-20 voiceover 实测，4 对 render shell 都还在，**光看进程会以为它们在干活**；
      但每个只烧了 5-28 秒 CPU，而一次真渲染要烧 ~1669 秒、日志两小时没长
      ⇒ 它们其实是**卡死的孤儿**。结论完全相反。

    另一个必须写进 prompt 的坑：Claude Code 的后台任务句柄（bash_id）是**会话私有**的，
      新会话拿不到也 kill 不掉；而 nohup 起的进程关掉面板照样活着。只能让它用进程表 + 文件 mtime 去认领。"""
    if not cwd:
        return {"procs": [], "files": [], "note": "没有 cwd，没法扫"}
    root = Path(str(cwd).replace("\\", "/"))
    leaf = root.name
    now = time.time()

    # ---- 探针 1：进程（命令行匹配 · 会漏相对路径起的，已在 note 里明说）----
    procs = []
    ps = (
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match '"
        + leaf.replace("'", "''")
        + "' } | ForEach-Object { [pscustomobject]@{ pid=$_.ProcessId; name=$_.Name;"
        " started=$_.CreationDate.ToString('yyyy-MM-dd HH:mm:ss');"
        " cpu_s=[int]($_.KernelModeTime/10000000 + $_.UserModeTime/10000000);"
        " cmd=$_.CommandLine } } | ConvertTo-Json -Compress -Depth 3"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60, creationflags=NO_WINDOW)
        data = json.loads(r.stdout or "[]")
        if isinstance(data, dict):
            data = [data]
        for p in data:
            cmd = (p.get("cmd") or "")[:200]
            if any(n in cmd for n in _SELF_NOISE):
                continue
            try:
                started = datetime.strptime(p.get("started", ""), "%Y-%m-%d %H:%M:%S")
                if now - started.timestamp() < _SELF_AGE_SEC:
                    continue                            # 刚起的 = 我自己扫描时拉起来的
            except Exception:                           # noqa: BLE001
                pass
            procs.append({"pid": p.get("pid"), "name": p.get("name"),
                          "started": p.get("started"), "cpu_s": p.get("cpu_s"), "cmd": cmd})
    except Exception as e:                              # noqa: BLE001
        log(f"后台进程扫描失败（不致命）：{e}")

    # ---- 探针 2：文件活动（通用 · 不认识任何具体项目）----
    files = []
    try:
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            parts = set(p.parts)
            if parts & {".git", "node_modules", "__pycache__", ".venv"}:
                continue
            if p.suffix.lower() not in (".log", ".json", ".jsonl", ".txt", ".mp4"):
                continue
            try:
                age = (now - p.stat().st_mtime) / 60.0
            except OSError:
                continue
            if age <= 360:                              # 最近 6 小时
                files.append({"path": str(p.relative_to(root)).replace("\\", "/"),
                              "age_min": round(age, 1),
                              "size": p.stat().st_size})
    except Exception as e:                              # noqa: BLE001
        log(f"文件活动扫描失败（不致命）：{e}")
    files.sort(key=lambda f: f["age_min"])

    return {"procs": procs, "files": files[:15],
            "note": "进程探针只匹配命令行，会漏掉 nohup + 相对路径起的脚本；文件探针补这块。两个都不完整。"}


_NON_CONVERSATION_USER_PREFIXES = (
    "<task-notification>", "<system-reminder>", "<command-message>",
    "<local-command", "<bash-",
)

_BRIDGE_INBOX_POINTER_RE = re.compile(
    r"\[桥转交\]\s*请先读取\s*UTF-8\s*文件\s*(?P<path>[^\s]+?)\s*中的完整用户原文（\d+\s*字），按原文处理本条消息。"
    r"|\[桥转交·[^\]\r\n]*\]\s*已\s*byte-exact\s*存到：(?P<legacy_path>[^\s—（]+)(?:[^\r\n]*?(?=\s+\[飞书\s|\r?\n|$))"
)


def _read_bridge_inbox_file(raw_path, state_dir=None):
    base = Path(state_dir or STATE_DIR).resolve()
    try:
        candidate = Path(str(raw_path or "").strip()).resolve()
    except OSError:
        return None
    if not candidate.name.startswith("bridge-inbox-") or candidate.suffix.lower() != ".txt":
        return None
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    try:
        content = candidate.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return content or None


def _expand_bridge_inbox_pointers(text, state_dir=None):
    if not text or "[桥转交" not in text:
        return text

    def _replace(match):
        raw_path = match.group("path") or match.group("legacy_path")
        expanded = _read_bridge_inbox_file(raw_path, state_dir=state_dir)
        return expanded if expanded is not None else match.group(0)

    return _BRIDGE_INBOX_POINTER_RE.sub(_replace, text)


def _text_blocks(content, kinds):
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [str(block.get("text") or "") for block in content
            if isinstance(block, dict) and block.get("type") in kinds and block.get("text")]


def _public_transcript_messages(path, runtime):
    """Extract only public user/assistant prose from one provider transcript.

    Tool arguments/results, reasoning, system/developer prompts and child-agent
    records stay out of the handoff excerpt.  Full provider history remains at
    ``path`` for on-demand local inspection.
    """
    messages = []
    try:
        lines = Path(path).open(encoding="utf-8-sig")
    except OSError:
        return messages
    with lines:
        for line_number, line in enumerate(lines, 1):
            try:
                record = json.loads(line)
            except (TypeError, ValueError):
                continue
            role = text = None
            if runtime == "claude":
                if record.get("isSidechain") or record.get("isMeta") or record.get("isCompactSummary"):
                    continue
                role = record.get("type")
                if role not in {"user", "assistant"}:
                    continue
                content = (record.get("message") or {}).get("content")
                if role == "user" and isinstance(content, list) and any(
                        isinstance(block, dict) and block.get("type") == "tool_result"
                        for block in content):
                    continue
                text = "\n".join(_text_blocks(content, {"text"})).strip()
            elif runtime == "codex":
                if record.get("type") != "response_item":
                    continue
                payload = record.get("payload") or {}
                if payload.get("type") != "message" or payload.get("role") not in {"user", "assistant"}:
                    continue
                role = payload["role"]
                text = "\n".join(_text_blocks(
                    payload.get("content"), {"input_text", "output_text", "text"}
                )).strip()
            elif runtime == "kimi":
                if record.get("agentId") != "main":
                    continue
                if record.get("type") == "turn.prompt":
                    role = "user"
                    text = "\n".join(_text_blocks(record.get("input"), {"text"})).strip()
                elif record.get("type") == "context.append_loop_event":
                    event = record.get("event") or {}
                    part = event.get("part") or {}
                    if event.get("type") != "content.part" or part.get("type") != "text":
                        continue
                    role, text = "assistant", str(part.get("text") or "").strip()
                else:
                    continue
            elif runtime == "agy":
                import agy_events
                rows = []
                for row in agy_events.public_transcript_messages(path):
                    if row["role"] == "user" and row["text"].lstrip().startswith(_NON_CONVERSATION_USER_PREFIXES):
                        continue
                    if row["role"] == "user":
                        row = {**row, "text": _expand_bridge_inbox_pointers(row["text"])}
                    rows.append(row)
                return rows
            if not text:
                continue
            if role == "user" and text.lstrip().startswith(_NON_CONVERSATION_USER_PREFIXES):
                continue
            if role == "user":
                text = _expand_bridge_inbox_pointers(text)
            messages.append({"line": line_number, "role": role, "text": text})
    return messages


def _bounded_public_tail(path, runtime):
    all_messages = _public_transcript_messages(path, runtime)
    selected = list(all_messages[-HANDOFF_PUBLIC_MESSAGES_PER_SESSION:])
    while len(selected) > 1 and sum(len(row["text"]) for row in selected) > HANDOFF_CONTEXT_CHARS_PER_SESSION:
        selected.pop(0)
    if selected and len(selected[0]["text"]) > HANDOFF_CONTEXT_CHARS_PER_SESSION:
        text = selected[0]["text"]
        half = HANDOFF_CONTEXT_CHARS_PER_SESSION // 2
        selected[0] = {**selected[0], "text": text[:half] + "\n…（单条消息中段省略）…\n" + text[-half:]}
    return selected, len(all_messages)


def render_handoff_context(chain):
    """Build a bounded, provider-neutral context file for up to three sessions."""
    parts = [
        "# Link16 handoff context",
        "",
        ("只含各 session 最近的公开 user/assistant 文字；不含 reasoning、system/developer prompt、"
         "工具参数或工具输出。完整记录路径仍列在每节，需更早证据时再按需回查。"),
    ]
    sessions = []
    for index, entry in enumerate((chain or [])[:HANDOFF_CHAIN_MAX_SESSIONS], 1):
        path = str(entry.get("transcript") or "")
        runtime = str(entry.get("runtime") or "")
        selected, available = _bounded_public_tail(path, runtime) if path else ([], 0)
        parts += [
            "",
            f"## Session {index}（{'当前上一轮' if index == 1 else '更早祖先'}）",
            f"- runtime/profile: {runtime or 'unknown'} / {entry.get('profile') or 'unknown'}",
            f"- session: {entry.get('session_id') or 'unknown'}",
            f"- full transcript: {path or 'unavailable'}",
            (f"- excerpt: 最近 {len(selected)} 条公开消息 / 该记录共 {available} 条公开消息"
             f"（每 session 上限 {HANDOFF_PUBLIC_MESSAGES_PER_SESSION} 条、"
             f"{HANDOFF_CONTEXT_CHARS_PER_SESSION} 字符）"),
        ]
        for row in selected:
            parts += ["", f"### {row['role'].upper()} · line {row['line']}", "", row["text"]]
        sessions.append({
            "session_id": entry.get("session_id"), "runtime": runtime,
            "available_messages": available, "included_messages": len(selected),
            "included_chars": sum(len(row["text"]) for row in selected),
        })
    return "\n".join(parts).rstrip() + "\n", sessions


def _handoff_chain(rec, pack):
    current_profile = str(pack.get("old_profile") or "")
    try:
        current_runtime = str(pack.get("transcript_runtime")
                              or agent_runtime.profile_spec(current_profile).runtime)
    except Exception:  # noqa: BLE001 — 缺 profile 元数据时仍保留路径供人工回查
        current_runtime = str(pack.get("transcript_runtime") or "unknown")
    chain = []
    if pack.get("transcript"):
        chain.append({
            "transcript": str(pack["transcript"]), "session_id": pack.get("session_id"),
            "runtime": current_runtime, "profile": current_profile, "at": pack.get("at"),
        })
    if rec.get("handoff_chain_workspace_id") == rec.get("workspace_id"):
        chain.extend(row for row in (rec.get("handoff_chain") or []) if isinstance(row, dict))
    result, seen = [], set()
    for row in chain:
        identity = str(row.get("transcript") or row.get("session_id") or "").lower()
        if not identity or identity in seen:
            continue
        seen.add(identity)
        result.append(dict(row))
        if len(result) >= HANDOFF_CHAIN_MAX_SESSIONS:
            break
    return result


def _write_handoff_context(bot_name, chain):
    if not chain:
        return None, []
    text, sessions = render_handoff_context(chain)
    path = STATE_DIR / f"watchdog-handoff-context-{bot_name}.md"
    path.write_text(text, encoding="utf-8")
    return str(path), sessions


def persist_handoff_pack(pack):
    """Persist the retry source after target/profile metadata is finalized."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / f"watchdog-handoff-{pack['bot']}.json"
    path.write_text(json.dumps(pack, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def snapshot_handoff(bot_name, reason=""):
    """**必须在关掉旧会话之前调** —— 关了 session 记录就没了。"""
    rec = session_record(bot_name)
    pty = rec.get("pty")
    tail = read_pane(pty, TAIL_LINES) if pty else ""
    pack = {
        "bot": bot_name,
        "at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "reason": reason,
        "old_profile": rec.get("profile"),
        "transcript": rec.get("jsonl"),
        "session_id": Path(rec["jsonl"]).stem if rec.get("jsonl") else None,
        "cwd": rec.get("cwd"),
        "pty": pty,
        "workspace_id": rec.get("workspace_id"),
        "screen_tail": tail or "",
        "background": scan_background(rec.get("cwd")),
    }
    runtime = agent_runtime.profile_spec(rec["profile"]).runtime if rec.get("profile") else None
    if runtime == "claude":
        transcript = Path(str(rec.get("jsonl") or ""))
        if not rec.get("jsonl") or not transcript.is_file():
            raise ValueError("Claude handoff 缺当前 session 绑定的精确 transcript")
        pack.update({
            "transcript": str(transcript),
            "session_id": transcript.stem,
            "transcript_runtime": "claude",
        })
    elif runtime == "kimi":
        from kimi_native_worker import handoff_source
        # Fail before closing a pane if its exact history cannot be identified.
        pack.update(handoff_source(bot_name, rec["profile"], rec.get("cwd"), STATE_DIR))
    elif runtime == "codex":
        # Codex does not pin `jsonl` in bridge-session; resolve its exact app-server
        # thread instead.  A newest-file guess could hand another bot's chat to this one.
        pack.update(codex_handoff_source(bot_name, rec["profile"], rec.get("cwd")))
    elif runtime == "agy":
        binding_path = STATE_DIR / f"bridge-agy-session-{bot_name}.json"
        if not binding_path.is_file():
            raise ValueError("Antigravity handoff 缺当前 session 绑定的精确 transcript")
        binding = json.loads(binding_path.read_text(encoding="utf-8"))
        transcript = Path(str(binding.get("transcript_path") or ""))
        if binding.get("closed") or not binding.get("transcript_path") or not transcript.is_file():
            raise ValueError("Antigravity handoff 绑定的 transcript 不存在或已关闭")
        pack.update({
            "transcript": str(transcript),
            "session_id": binding.get("conversation_id") or transcript.parent.parent.parent.name,
            "transcript_runtime": "agy",
        })
    else:
        raise ValueError(f"handoff 不支持当前 runtime：{runtime or 'unknown'}")
    pack["transcript_chain"] = _handoff_chain(rec, pack)
    try:
        pack["context_excerpt"], pack["context_sessions"] = _write_handoff_context(
            bot_name, pack["transcript_chain"]
        )
    except Exception as e:                             # noqa: BLE001
        pack["context_excerpt"], pack["context_sessions"] = None, []
        log(f"交接公开上下文生成失败（仍保留完整 transcript 路径）：{e}")
    try:
        persist_handoff_pack(pack)
    except Exception as e:                             # noqa: BLE001
        log(f"交接包落盘失败（不致命）：{e}")
    return pack


def _transcript_format_hint(pack):
    if pack.get("transcript_runtime") == "kimi":
        return ("这是 Kimi Wire 1.5 主 agent 日志，不是 Claude/Codex transcript。"
                "只按 turn.prompt、context.append_loop_event 和 turn.ended 定位用户输入、公开文字与结果；"
                "思考、系统提示、工具参数/输出只留本地，不转发。\n")
    return ""


def _handoff_history_hint(pack):
    chain = pack.get("transcript_chain") or []
    rows = []
    if pack.get("context_excerpt"):
        rows.append(
            f"机械整理的有界上下文：{pack['context_excerpt']}\n"
            f"（最多 {HANDOFF_CHAIN_MAX_SESSIONS} 个 session；每个取最近 "
            f"{HANDOFF_PUBLIC_MESSAGES_PER_SESSION} 条公开 user/assistant 消息，"
            f"上限 {HANDOFF_CONTEXT_CHARS_PER_SESSION} 字符；不含 reasoning/工具内容）"
        )
    if chain:
        rows.append("完整记录链（当前上一轮 → 更早祖先；需要更早证据时按需搜索，不要整份灌进 context）：")
        for index, entry in enumerate(chain, 1):
            rows.append(
                f"  {index}. {entry.get('runtime')}/{entry.get('profile')} "
                f"session {entry.get('session_id')} · {entry.get('transcript')}"
            )
    elif pack.get("transcript"):
        rows.append(f"完整聊天记录：{pack.get('transcript')}")
    return "\n".join(rows)


def build_handoff_prompt(pack, new_profile):
    """接手 prompt。主人原话固化：搞清楚做到哪、自己接着推、**不用跟他确认、不用对齐**。

    ⚠️ 必须规定读法：voiceover 那份 transcript 实测 145 MB / 14140 行 / 750k tokens，
      叫新会话「认真读完」会当场把新号的上下文也撑爆 —— 用一次限流换来另一次限流。"""
    bg = pack.get("background") or {}
    procs, files = bg.get("procs") or [], bg.get("files") or []
    seg = ["\n【上个会话可能留下的在途工作】",
           "⚠️ 它的后台任务句柄（bash_id）你【拿不到】——那是会话私有的，也 kill 不掉；",
           "   而 nohup 起的进程关掉面板照样活着。**先判死活，再决定接着等还是重起。**",
           f"⚠️ 下面两份清单都【不完整】：{bg.get('note', '')}"]
    if procs:
        seg.append("· 还挂着的相关进程：")
        for b in procs[:12]:
            cpu = b.get("cpu_s")
            flag = "  ← CPU 极低，疑似卡死或早已完成" if isinstance(cpu, int) and cpu < 60 else ""
            seg.append(f"    pid {b.get('pid')} {b.get('name')} 起于 {b.get('started')}·已烧 CPU {cpu}s{flag}")
            seg.append(f"      {(b.get('cmd') or '')[:140]}")
    else:
        seg.append("· 相关进程：命令行匹配没扫到（不代表没有——相对路径起的孤儿进程匹配不到）")
    if files:
        seg.append("· 最近 6 小时被改过的文件（这个更能说明「活还在不在动」）：")
        for f in files[:10]:
            seg.append(f"    {f['age_min']:>6.1f} 分钟前  {f['path']}  ({f['size']} B)")
    else:
        seg.append("· 最近 6 小时项目目录下没有文件被改过 ⇒ 大概率没有在途工作")
    bg_text = "\n".join(seg)

    history = _handoff_history_hint(pack)
    if pack.get("context_excerpt"):
        read_steps = (
            "1. **先完整读有界上下文文件**。它已机械串起当前上一轮和最多两个祖先 session，\n"
            "   并只保留公开 user/assistant 文字；不要猜固定 40/50 行。\n"
            "2. **再按需回查完整 transcript 链** —— 原文件可能上百 MB，**禁止一次性通读**。\n"
            "   有界上下文缺决定、引用到更早内容或产物对不上时，才在列出的精确路径里定向搜索。\n"
        )
    else:
        read_steps = (
            "1. 读上面列出的精确 transcript 搞清楚：原任务是什么、已经做到哪、当时正在做什么、卡在哪一步。\n"
            "   ⚠️ 那份文件可能有上百 MB —— **禁止一次性通读**。先读【尾部】最近的内容定位「停在哪」，\n"
            "   再按需往回翻。把它整个读进上下文会当场撑爆，等于用一次限流换来另一次限流。\n"
            "2. 若记录引用到更早 session 但没有祖先链，只做定向搜索，不猜另一份最新文件。\n"
        )

    return (
        f"[接管] 上一个会话（账号 {pack.get('old_profile')}）撞了额度上限中断了，现在换成 {new_profile} 由你接手。\n"
        f"{history}\n"
        f"{_transcript_format_hint(pack)}"
        f"（session {pack.get('session_id')} · 工作目录 {pack.get('cwd')} · 中断于 {pack.get('at')}）\n"
        f"{bg_text}\n\n"
        "请你按这个顺序做，**全程不需要跟我确认、不需要跟我对齐**：\n"
        f"{read_steps}"
        "3. 确认上面列的后台进程是活的、卡死的、还是已完成的（看 CPU + 日志 mtime），决定接着等还是重起。\n"
        "4. 梳理成一段：原任务 / 已完成的进度 / 中断点 / 你打算怎么接着推。\n"
        "5. 然后【直接接着推进】，按它原来的工作方式和纪律继续做下去。\n"
    )


def build_align_prompt(pack):
    """**`/handoff` 用的接手 prompt —— 与 `build_handoff_prompt` 刻意相反。**

    两者的差别只有一条，但它是全部：
      · `build_handoff_prompt`（看门狗自动换号用）→ 「**别问我，直接接着干**」
        场景：半夜撞限流、主人不在，会话必须自己活下去。
      · 本函数（`/handoff` 主人手动触发）→ 「**先搞懂、汇报、然后停下等我**」
        场景：主人**在场**，而且他要开的是**一个全新的重大任务**，
        新会话现在还不知道他要什么 —— 这时候「自作主张接着干」正是最坏的行为。

    主人的原话（2026-08-21）：「先让它快速调研了解历史内容，然后**等着我**跟它说，
    等我提新的内容、想法、需求、架构设计，然后跟我 align。」

    典型用法：**当前会话 context 快满了，但要开一条全新的重要线**。
    既要 fresh context，又不能丢掉前面聊出来的结论（尤其是**最后几轮**——
    那里往往躺着一份还没打磨完的方案/架构，主人接下来就要接着它谈）。
    """
    bg = pack.get("background") or {}
    procs, files = bg.get("procs") or [], bg.get("files") or []
    seg = []
    if procs or files:
        seg.append("\n【上一个会话可能留下的在途工作】（先判死活，别急着重起或 kill）")
        for b in procs[:8]:
            cpu = b.get("cpu_s")
            flag = "  ← CPU 极低，疑似卡死或早已完成" if isinstance(cpu, int) and cpu < 60 else ""
            seg.append(f"    pid {b.get('pid')} {b.get('name')} 起于 {b.get('started')}·CPU {cpu}s{flag}")
        for f in files[:8]:
            seg.append(f"    {f['age_min']:>6.1f} 分钟前改过  {f['path']}")
    bg_text = "\n".join(seg)

    history = _handoff_history_hint(pack)
    old_profile = pack.get("old_profile") or "unknown"
    target_profile = pack.get("target_profile") or old_profile
    if pack.get("context_excerpt"):
        read_steps = (
            f"1. **先完整读有界上下文文件**。它已机械串起当前上一轮和最多两个祖先 session，\n"
            f"   并只保留公开 user/assistant 文字；不要先猜固定 40/50 行。\n"
            f"2. **再按需回查完整 transcript 链** —— ⚠️ 原文件可能上百 MB，**禁止一次性通读**。\n"
            f"   有界上下文缺决定、引用到更早内容或产物对不上时，才在列出的完整路径里定向搜索。\n"
        )
    else:
        read_steps = (
            f"1. **这次没能生成有界上下文文件**，先用上面列出的精确 transcript 路径定向读尾部。\n"
            f"2. **按需往前搜索** —— ⚠️ 原文件可能上百 MB，**禁止一次性通读**；不要猜固定 40/50 行。\n"
        )
    return (
        f"[接手·对齐模式] 你是这条线的新会话（**全新上下文**）。上一个会话的 context 快满了，"
        f"主人要在这里开一条**新的重要线**，但**不能丢掉前面已经聊出来的结论**。\n\n"
        f"本次账号：{old_profile} → {target_profile}。\n"
        f"{history}\n"
        f"{_transcript_format_hint(pack)}"
        f"（session {pack.get('session_id')} · 工作目录 {pack.get('cwd')} · 交接于 {pack.get('at')}）"
        f"{bg_text}\n\n"
        f"请按这个顺序做：\n"
        f"{read_steps}"
        f"3. **重点看最后那几轮。** 那里通常躺着一份**刚聊出来、还没打磨完的方案 / 架构 / 结论**，\n"
        f"   主人接下来大概率就是要接着它谈。**别只看「做了什么」，要看「最后聊到哪、有哪些还没定」。**\n"
        f"4. **不要只读聊天记录 —— 去调研 code base。** 聊天记录说的是「打算怎么做」，\n"
        f"   代码和文档才是「实际做成了什么」。两者对不上的地方，正是最值得报给主人的。\n"
        f"5. **梳理成一份汇报**，至少讲清四样：\n"
        f"   · 上一条线原本在做什么（任务 / 目标）\n"
        f"   · 已经做完了什么（有代码 / 文档 / 产物为证的那些）\n"
        f"   · **当前进度停在哪、为什么停**\n"
        f"   · **哪些还没定 / 还在讨论中**（尤其最后几轮提出但没敲定的方案）\n\n"
        f"⛔ **然后就停下来，等主人。**\n"
        f"   **不要自作主张继续推进上一条线的活，也不要开始动手做任何新东西。**\n"
        f"   主人接下来会给你新的想法 / 需求 / 架构设计 —— 你的任务是先跟他**对齐**，\n"
        f"   在他说清楚要做什么之前，你唯一该做的就是**把历史搞懂并汇报**。\n"
        f"   （这条跟看门狗自动换号那种「直接接着干」是**刻意相反**的：那时候主人不在场，\n"
        f"    现在他在场、而且他要开的是新东西 —— 猜他要什么是最坏的选择。）\n"
    )


# ---------- 换号 ----------

def _failover_gate(bot_name):
    """24h 内自动换号次数闸。返回 (放行?, 理由)。"""
    alerts = _alerts_load()
    hist = [t for t in alerts.get(f"{bot_name}:failover_times", []) if time.time() - t < 86400]
    if len(hist) >= FAILOVER_MAX_PER_DAY:
        return False, f"该 bot 24h 内已自动换号 {len(hist)} 次（上限 {FAILOVER_MAX_PER_DAY}）"
    return True, f"24h 内已换 {len(hist)} 次"


def _record_failover(bot_name):
    alerts = _alerts_load()
    key = f"{bot_name}:failover_times"
    hist = [t for t in alerts.get(key, []) if time.time() - t < 86400]
    hist.append(time.time())
    alerts[key] = hist
    _alerts_save(alerts)


def _bridge_cmd(args, timeout=180):
    return subprocess.run([sys.executable, str(HERE / "feishu_bridge.py")] + args,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, cwd=str(PROJECT),
                          creationflags=NO_WINDOW)


def _failover_accounts_exhausted(curr, rows):
    targets = []
    for row in rows:
        if row.get("profile") == curr.get("profile"):
            continue
        try:
            if agent_quota.failover_priority(curr, row) is not None:
                targets.append(row)
        except ValueError:
            return False
    return all(row.get("status") == "ok"
               and float(row.get("weekly_percent") or 0) >= agent_quota.CRIT_PERCENT
               for row in targets)


def _terminate_exhausted_session(bot_name, bot, curr, incident):
    try:
        if quota_recovery.get(STATE_DIR, bot_name).get("incident") == incident:
            return False
        pack = snapshot_handoff(bot_name, reason="所有获准接手的账号周额度均已耗尽")
        saved = persist_handoff_pack(pack)
        quota_recovery.stop(STATE_DIR, bot_name, curr["profile"], incident, handoff=saved)
    except Exception as exc:
        notify(bot_name, "no_target",
               f"🔴 {bot_name} 的所有可接手账号周额度均已耗尽，但终止前保存交接状态失败：{exc}。"
               "原会话保留，本次事故不再重复提醒。", incident=incident)
        return False
    try:
        import feishu_bridge as fb
        fb.close_session_runtime(bot)
    except Exception as exc:
        notify(bot_name, "no_target",
               f"🔴 {bot_name} 的所有可接手账号周额度均已耗尽；会话关闭未确认：{exc}。"
               f"交接包已保存到 {saved}，Cron 已停止自动投递，本次事故不再重复提醒。", incident=incident)
        return False
    notify(bot_name, "no_target",
           f"🔴 {bot_name} 的 {curr['profile']} 及所有可接手账号周额度均已耗尽，当前会话已终止。"
           f"交接包：{saved}\nCron 不再自动重启这个满额账号；额度恢复或换号后可继续。"
           "本次事故只提醒这一次。", incident=incident)
    return True


def failover(bot_name, target=None, dry_run=False, reason="撞额度上限", *, incident=None):
    """把 bot_name 从当前号换到有额度的号，并把原任务交接给新会话。

    八步，③ 之后每一步失败都要播报，绝不静默。"""
    import feishu_bridge as fb                          # 惰性 import（同 bridge_cron）

    bots = {b["name"]: b for b in fb.load_bots()}
    bot = bots.get(bot_name)
    if not bot:
        log(f"❌ {bot_name} 不在名册"); return False
    rec = session_record(bot_name)
    cur = rec.get("profile") or agent_runtime.current_account(bot)

    # ① 选号
    rows = agent_quota.collect()
    by = {r["profile"]: r for r in rows}
    allowed = agent_quota.auto_failover_profiles()
    candidate_rows = [r for r in rows if allowed is None or r["profile"] in allowed]
    curr = by.get(cur)
    if not curr:
        log(f"❌ 当前号 {cur} 的 runtime 无法确认，拒绝自动换号")
        return False
    if (curr.get("status") != "ok"
            or float(curr.get("weekly_percent") or 0) < agent_quota.CRIT_PERCENT):
        log(f"❌ {cur} 的周额度未确认到限额；短时限额只能等待恢复，拒绝换号")
        return False
    if target:
        if allowed is not None and target not in allowed:
            log(f"❌ 指定的目标号 {target} 不在本机自动换号候选范围"); return False
        chosen = by.get(target)
        if not chosen:
            log(f"❌ 指定的目标号 {target} 不在 profile 表"); return False
        if chosen.get("verdict") not in {"够用", "紧张"}:
            log(f"❌ 指定的目标号 {target} 当前不可切：{chosen.get('verdict')}")
            return False
        if target == cur:
            log(f"❌ 目标号 {target} 就是当前号，拒绝无意义的换号")
            return False
        if agent_quota.failover_priority(curr, chosen) is None:
            log(f"❌ {cur} → {target} 不同系列且未配置获准 fallback，看门狗拒绝换号")
            return False
    else:
        chosen = agent_quota.pick(candidate_rows, exclude=[cur], source=curr)
    if not chosen:
        incident = incident or f"{cur}|{curr.get('weekly_reset') or 'unknown-reset'}"
        if dry_run:
            print(json.dumps({"bot": bot_name, "from": cur, "to": None,
                              "all_accounts_exhausted": _failover_accounts_exhausted(curr, rows)},
                             ensure_ascii=False, indent=1))
            return False
        if _failover_accounts_exhausted(curr, rows):
            return _terminate_exhausted_session(bot_name, bot, curr, incident)
        notify(bot_name, "no_target",
               f"🔴 {bot_name} 的 {cur} 周额度到限额，但**同系列及明确获准的备用账号**"
               "没有可用且获准自动接手的号；额度未全部确认耗尽，原会话保留。本次事故只提醒一次。\n"
               + "\n".join(_quota_alert_line(r)
                           for r in candidate_rows if agent_quota.failover_priority(curr, r) is not None),
               incident=incident)
        return False
    incident = incident or f"{cur}|{curr.get('weekly_reset') or 'unknown-reset'}"
    tgt = chosen["profile"]
    log(f"选号：{cur}（{curr.get('verdict')}）→ {tgt}（{chosen['verdict']}·周{chosen['weekly_percent']}%"
        f"·{chosen.get('route') and '经' + chosen['route'] or ''}）")

    # ② 闸
    ok, why = _failover_gate(bot_name)
    if not ok:
        notify(bot_name, "gate_blocked",
               f"🟡 {bot_name} 撞额度上限但**没自动换号**：{why}。要换请回 `/account {tgt}`。",
               incident=incident)
        return False

    # ③ 交接包（必须在关会话之前）
    pack = snapshot_handoff(bot_name, reason=reason)
    prompt = build_handoff_prompt(pack, tgt)

    if dry_run:
        print(json.dumps({"bot": bot_name, "from": cur, "to": tgt, "gate": why,
                          "transcript": pack.get("transcript"),
                          "session_id": pack.get("session_id"),
                          "bg_procs": len((pack.get("background") or {}).get("procs") or []),
                          "bg_files": len((pack.get("background") or {}).get("files") or [])},
                         ensure_ascii=False, indent=1))
        print("\n---- 将注入的接手 prompt ----\n" + prompt)
        return True

    selection = ("同系列" if agent_quota.same_failover_series(curr, chosen)
                 else f"已获准的备用账号（{curr['runtime']} → {chosen['runtime']}）")
    notify(bot_name, "limit",
           f"🔴 {bot_name} 的 {cur} **周额度**挡住了当前会话；"
           f"{_weekly_balance(curr)}，预计 {curr.get('weekly_reset')} 重置。\n"
           f"→ 切到{selection} {tgt}（{_weekly_balance(chosen)}），"
           "并把原任务交给新会话接手。", incident=incident)

    # ④ 写名册
    try:
        agent_runtime.persist_account(bot_name, tgt, why=f"看门狗自动换号：{cur} {reason}")
    except Exception as e:                             # noqa: BLE001
        notify(bot_name, "failed", f"⛔ {bot_name} 换号失败（写名册这步）：{e}。**没动你的会话**，请手动 `/account {tgt}`。")
        return False

    # ⑤ 先停旧桥消费者，避免清指针后它按内存中的旧账号又创建会话。
    #    显式换号复用 /account、/cd 的生命周期，不能只关窗口留恢复指针。
    try:
        stopped = _bridge_cmd(["stop", "--bot", bot_name])
        if stopped.returncode:
            raise RuntimeError(f"旧桥停止失败 exit={stopped.returncode}")
        fb.close_session_runtime(bot)
        log(f"已关闭旧会话并清除恢复指针 workspace={rec.get('workspace_id')}")
    except Exception as e:                             # noqa: BLE001
        notify(bot_name, "failed", f"⛔ {bot_name} 名册已选 {tgt}，但旧桥/会话关闭未确认：{e}。"
               "旧会话身份与历史保留，未启动或注入新会话。")
        return False

    # ⑥ 重启【这一个】bot 的桥进程 —— 让它重读名册拿到新 profile。
    #    为什么非要重启：`/account` 的处理里有一步是改桥进程【内存里】的 bot 字典；
    #    外部进程改得了名册文件，改不了别人进程的内存。不重启的话，
    #    桥下次冷启仍会用旧 profile —— 当时看着是好的，等会话一死就静默切回老号。
    try:
        started = _bridge_cmd(["start", "--bot", bot_name])
        if started.returncode:
            raise RuntimeError(f"新桥启动失败 exit={started.returncode}")
        time.sleep(5)
        log(f"已重启 {bot_name} 的桥进程")
    except Exception as e:                             # noqa: BLE001
        notify(bot_name, "failed", f"⛔ {bot_name} 名册已改成 {tgt}，但**重启它的桥进程失败**：{e}。请手动 stop/start。")
        return False

    # ⑦ 在新号上冷启会话 + 注入接手 prompt
    bot = {b["name"]: b for b in fb.load_bots()}.get(bot_name)   # 重读，拿到新 profile
    try:
        ws, pty, created, _ = fb.ensure_session(bot)
    except Exception as e:                             # noqa: BLE001
        notify(bot_name, "failed", f"⛔ {bot_name} 已切到 {tgt}，但**新会话起不来**：{e}。发条消息给它试试。")
        return False
    marker = f"{prompt} [飞书 from=watchdog:{bot_name} to={bot_name} via=限流接管 · route=p2a]"
    # _inject 自带闭环校验：回车被吞会重按，N 次仍卡在输入框则返回 False。
    # 它的 docstring 明写「调用方 DM 喊主人·绝不静默」——所以这个返回值必须认，
    # 否则会出现「日志说接手完成、实际 prompt 还躺在输入框里」的假成功（2026-08-20 首跑差点踩到）。
    try:
        submitted = fb._inject(pty, ws, marker, runtime_bot=bot)
    except Exception as e:                             # noqa: BLE001
        notify(bot_name, "failed", f"⛔ {bot_name} 已切到 {tgt}、新会话已起，但**接手 prompt 注入失败**：{e}。")
        return False
    if submitted is False:
        notify(bot_name, "failed",
               f"⚠️ {bot_name} 已切到 {tgt}、新会话已起，但**接手 prompt 卡在输入框没提交**（回车被吞）。\n"
               f"去那个面板按一下回车就行；或者直接跟它说「继续」。")
        return False

    _record_failover(bot_name)
    try:
        quota_recovery.clear(STATE_DIR, bot_name)
    except (OSError, ValueError) as exc:
        log(f"[{bot_name}] 换号已完成，旧额度终止状态无法清理：{exc}")
    _bg = pack.get("background") or {}
    bgn = len(_bg.get("procs") or []) + len(_bg.get("files") or [])
    told = notify(bot_name, "handed",
                  f"✅ {bot_name} 已切到 {tgt}，新会话已接手。\n"
                  f"· 原会话 session {pack.get('session_id')}（账号 {cur}）\n"
                  f"· 它已拿到那份 transcript，正在自己梳理进度并继续推进\n"
                  f"· 上个会话留下 {bgn} 条在途工作线索，已一并交接（要它先判死活）\n"
                  f"· {cur} 的周额度预计 {curr.get('weekly_reset')} 重置；{_weekly_balance(curr)}")
    # 🩸 告警送没送到，必须体现在最终结论里（tb25-link16 2026-08-20 提出 · 采纳）：
    #   TB25 第一次真实换号时两条 DM 全失败，而最后一行照样打「✅ 换号 + 接手完成」——
    #   **那个 ✅ 和刚干掉的「跑着旧代码却全绿」是同一类假绿灯**：
    #   动作成了，但「唯一面向人的出口」断了，主人到那一刻都不知道自己的 bot 被换了号。
    #   ⇒ 换号本身仍算成功（会话确实切过去了、活确实在推进，回滚它反而有害），
    #     但结论必须**降级**成「成了，但没人被通知到」，并把它记进心跳账，
    #     让 status / 评分器看得见。
    if told:
        log(f"✅ {bot_name} {cur} → {tgt} 换号 + 接手完成（已通知主人）")
    else:
        log(f"⚠️ {bot_name} {cur} → {tgt} 换号 + 接手【动作成功，但主人没被通知到】"
            f" —— DM 没送出去（已无兜底通道·这是刻意的）。去 {bot_name} 的面板看一眼确认。")
        try:
            alerts = _alerts_load()
            alerts.setdefault("undelivered", []).append(
                {"bot": bot_name, "at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
                 "from": cur, "to": tgt})
            _alerts_save(alerts)
        except Exception:                              # noqa: BLE001
            pass
    return True


# ---------- 守护循环 ----------

def _iter_bots():
    import feishu_bridge as fb
    try:
        return fb.load_bots()
    except Exception as e:                             # noqa: BLE001
        log(f"读名册失败：{e}")
        return []


def scan_topology():
    """一次 RPC 拿回全机拓扑：({pty: workspace 名}, [pty…])。RPC 失败返 (None, None) → 本轮跳过。

    SSOT = wmux `workspace.list` 实时拓扑：**bot 增减自动跟随、零硬编码名单**。
    扫【全部 workspace 的全部面板】而不是只扫「有会话记录的 bot」——
    因为 worker 面板（bot workspace 里 split 出来的那些）也会卡，它们没有自己的会话记录。"""
    out = rpc(["rpc", "workspace.list", "{}"])
    if out.startswith("__RPC_FAIL__"):
        return None, None
    ws_by_pty, ptys = {}, []
    try:
        for w in json.loads(out or "[]"):
            wname = w.get("name") or (w.get("id", "") or "?")[:12]
            for p in (w.get("ptyIds") or []):
                ptys.append(p)
                ws_by_pty[p] = wname
    except Exception:                                    # noqa: BLE001
        return None, None
    return ws_by_pty, ptys


def live_bot_by_pty():
    """{pty: bot 名} —— 读 **Link16 真名册** `feishu/_state/bridge-session-*.json`。

    ⚠️ 这一个函数就是 xhs 那版烂掉两个月的根：它读的是 `xhs-card-gen/_autopilot/` 下
    2026-06-27 冻结的 7 个文件，实测命中活面板 **0/7**。桥搬进 Link16 那天这个接缝就断了，
    而它**照常报警、只是标注是错的**——本仓「尺子坏了但输出正常」的典型。
    这里直接读桥真正在写的那份，并且**读不到就明说读不到**，不静默降级。"""
    out = {}
    try:
        for f in STATE_DIR.glob("bridge-session-*.json"):
            bot = f.name[len("bridge-session-"):-len(".json")]
            try:
                pty = json.loads(f.read_text(encoding="utf-8")).get("pty")
            except Exception:                            # noqa: BLE001
                pty = None
            if pty:
                out[pty] = bot
    except Exception as e:                               # noqa: BLE001
        log(f"读名册失败：{e}")
    return out


def _profile_of(bot_name, bot_obj=None):
    rec = session_record(bot_name) if bot_name else {}
    if rec.get("profile"):
        return rec["profile"]
    if bot_obj is not None:
        try:
            return agent_runtime.current_account(bot_obj)
        except Exception:                                # noqa: BLE001
            pass
    return None


def _bump(st, kind, sig):
    """「同一条信号连续出现了几轮」计数器。返回新的计数。纯函数（只改传进来的 st）。

    🩸 2026-08-20 tuf19 现场逮到、tb25-link16 读码独立确认的真洞（这段是修法，别改回去）：
      原来的判据是 `if (信号在 and static)`，而 `static = (整屏 hash 没变)`。
      ⇒ **屏上任何一行变了，计数器就归零，永远到不了 STUCK_CONFIRM。**
      tuf19 那只 bot 挂着每分钟一次的 scheduled task、轮询 120s ⇒ 每轮必进 2 条新记录
      ⇒ **结构上不可能 static** ⇒ 撞了限流也永远救不了。
      **「屏死的会被救、屏在动的救不了」—— 而屏在动恰恰是因为它在一遍遍白撞。**
      判据把「空转烧重试」当成了「在干活」。

    为什么整屏 static 是【冗余】的（不是我少加一道闸，是它本就不该在）：
      · R2 已经是**双源**（屏命中限流横幅 AND 账号 API 判定=满），API 那一路天生不受屏抖动影响；
      · STUCK_CONFIRM 的原意是「防它其实还在用 usage-credits 跑」——**这个顾虑结构上已经被覆盖**：
        真跑起来了，新输出会把限流横幅顶出读窗 ⇒ `find_pane_limit` 不再命中 ⇒ 计数器自己归零。
        （2026-08-20 实测：44 行新输出之后横幅确实不再命中。）
        ⇒ **「同一条横幅连续 N 轮还在」这件事本身就携带了「它没在推进」的信息。**
      · R1 那边「它其实在自愈」的顾虑另有 `RETRY_MARKERS` 单独兜着，static 在那儿同样冗余。

    改成盯【信号本身】而不是【整屏】，比单纯删掉 static 更准：
      · 无关行怎么变都不影响（治好 tuf19 那种「屏在动」的情形）
      · 但**换了一条不同的错误/横幅 = 新事件**，计数重新从 1 开始，不会把两次不同的故障混算成"持续"
    """
    prev = st.get(f"{kind}_sig")
    if not sig:
        st[f"{kind}_sig"] = None
        return 0
    st[f"{kind}_sig"] = sig
    return (st.get(f"{kind}_stuck", 0) + 1) if sig == prev else 1


def cmd_run(auto=True):
    """守护循环 —— **一个循环 + 一张规则表**（主人 2026-08-20 定的形状）。

    主人原话：「看门狗只有一个作用，就是检测到任何类型的中断消息就去推送，
    只是根据情况不同进行正则匹配，然后选择注入不同的消息。」

    规则按顺序匹配，先命中先处理：
      R3 停在交互 picker           → **什么都不做**（在等主人回答，注回车会替他乱选）
      R2 短时限额→原会话到点恢复；周限额→同系列优先、获准备用号接管
      R1 API/网络错 + 静止 2 轮     → 注「继续」
      R8 确认执行中连续静默 ≥60min → 复核工具/回合后按 Esc；等待不计时，同回合只动一次
      R5 Codex 错误收尾             → Cron 停投；连接错有界续跑 / 通用400一次新会话；停止只通知一次
      R4 桥进程 活→死              → 告警（每轮一次·不针对面板）
    要支持一种新的中断类型，就在这张表里加一行。"""
    log(f"看门狗上岗 · 轮询 {POLL_SECONDS}s · 规则表 R1 API错 / R2 短时等待·周限额按授权换号 / R3 picker跳过 / "
        f"R8 执行静默{STALL_MIN}min后台复核 / R5 Codex回合被掐断 / R6 水位损坏 / R4 桥看护 · "
        f"覆盖【全部 workspace 的全部面板】· 一视同仁")
    try:
        import desktop_open_service
        desktop_open_service.start_background_worker(STATE_DIR)
    except Exception as exc:
        log(f"桌面打开代理线程未启动（不影响看门狗）：{exc}")
    states = {}                      # {pty: {"hash","err_stuck","lim_stuck","last_nudge"}}
    short_waits = _short_waits_load()
    silence = bridge_activity.SilenceClock()
    r8_unknown = {}                  # {bot: 上次记下的「无法确认」原因}·同一原因只记一次
    bridge_seen_alive = False
    bridge_alerted = False
    last_proxy_notice = None
    tick = 0
    while True:
        try:
            tick += 1
            # Local recovery works without an available model. Its persistent
            # budgets forbid repeated launches/port toggles across watchdog ticks.
            import network_route
            try:
                network = network_route.ensure_agent_proxy(apply=auto)
                proxy_notice = network.get("detail") if network.get("status") == "recovered" else None
            except Exception as exc:
                proxy_notice = getattr(exc, "user_message", None) or f"代理检查未完成：{type(exc).__name__}"
            if proxy_notice and proxy_notice != last_proxy_notice:
                log(proxy_notice)
            last_proxy_notice = proxy_notice
            ws_by_pty, ptys = scan_topology()
            if ptys is None:
                silence.active.clear()
                log("wmux RPC 不通 → 本轮跳过（绝不据此动手）")
                time.sleep(POLL_SECONDS)
                continue
            bot_by_pty = live_bot_by_pty()
            bots = {b["name"]: b for b in _iter_bots()}
            quota = {r["profile"]: r for r in agent_quota.collect()}
            now = time.time()
            acted = 0
            resumed = _resume_short_waits(short_waits, quota, bot_by_pty, bots, now)
            acted += len(resumed)
            activity_checks = {}
            r5_seen = r5_blind = 0        # R5 覆盖账：扫到几个 codex bot / 其中几个认不出 thread

            for pty in ptys:
                text = read_pane(pty)
                if text is None:
                    silence.reset(bot_by_pty.get(pty))
                    continue                             # 读不到 → 跳过这块屏
                if is_self_pane(text):
                    continue                             # 自己的日志里有错误字样，不是卡住的会话
                ws = (ws_by_pty or {}).get(pty) or "?workspace"
                bot_name = bot_by_pty.get(pty)
                if bot_name in resumed:
                    continue  # 刚注入继续，本轮不能再让 R8 按 Esc
                st = states.setdefault(pty, {"err_sig": None, "err_stuck": 0,
                                            "lim_sig": None, "lim_stuck": 0, "last_nudge": 0.0,
                                            "stall_ep": None, "stall_alert_at": 0.0})

                # ---- R3 · picker → 什么都不做 ----
                if at_picker(text, bot_name):
                    silence.reset(bot_name)
                    if bot_name:
                        activity_checks[bot_name] = {"state": "waiting", "minutes": None}
                    st["err_stuck"] = st["lim_stuck"] = 0
                    continue

                # ---- R2 · 短时限额等恢复；周限额按 registry 授权换号 ----
                prof = _profile_of(bot_name, bots.get(bot_name)) if bot_name else None
                limited, why, uncertain = (is_limited(text, quota.get(prof)) if prof
                                           else (False, "认不出是哪个 bot", False))
                kind = limit_kind(text, quota.get(prof)) if limited else None
                row = quota.get(prof) or {}
                incident = (_quota_incident(bot_name, prof, text, row)
                            if bot_name and prof and find_pane_limit(text) else None)
                screen_short = _screen_short_reset(text, now) if prof else None
                if kind is None and screen_short is not None and (
                        row.get("status") != "ok" or row.get("session_percent") is None):
                    kind = "short"  # only schedules a wait; API must recover before any injection
                # 「说不准」= 屏上明明写着撞限流、但账号那一路答不上来（额度接口自己被限流等）。
                # **不敢换号（不知道切到哪安全），但绝不静默** —— 静默正是这套东西要根治的病。
                # 按额度事故只告警一次，且不进 lim_stuck 计数、不触发 failover。
                if uncertain and bot_name and kind != "short":
                    hint = agent_quota.login_hint(row)
                    detail = (f"· 账号 `{prof}` {hint}" if hint else
                              f"· 账号 `{prof}` 的额度查询失败。\n"
                              "· 运行 `python feishu/agent_quota.py` 查看查询错误")
                    notify(bot_name, "limit",
                           f"⚠️ {bot_name} 的面板 {ws} 出现限流提示，原会话保留。\n{detail}",
                           incident=incident)
                    log(f"⚠️ {ws}/{bot_name} 屏命中限流但额度问不到（{prof}）→ 只告警不换号")
                elif uncertain and kind == "short":
                    log(f"⚠️ {ws}/{bot_name} 短时限额屏可读、额度接口问不到 → 等恢复点，绝不换号")
                signature = f"{kind}:{find_pane_limit(text)}" if kind and (limited or uncertain) else None
                st["lim_stuck"] = _bump(st, "lim", signature)
                if st["lim_stuck"] >= STUCK_CONFIRM:
                    log(f"⚡ {ws}/{bot_name} {kind} 限额（{prof}）：{why}")
                    if kind == "short":
                        wait_row = dict(row)
                        if screen_short is not None and row.get("status") != "ok":
                            wait_row.update(screen_short)
                        _arm_short_wait(bot_name, session_record(bot_name), wait_row, short_waits, now,
                                        incident=incident)
                    elif auto:
                        failover(bot_name, reason="周额度到限额", incident=incident)
                    else:
                        notify(bot_name, "limit",
                               f"🔴 {bot_name} 的 {prof} 周额度到限额，{_weekly_balance(row)}；"
                               "自动换号已关，原会话未关闭。", incident=incident)
                    st["lim_stuck"] = 0
                    acted += 1
                    continue

                if find_pane_limit(text):
                    # 限额屏无论额度接口是否可读，都不能被 R1/R8/R5 当成普通卡顿去重推。
                    if limited and kind is None and bot_name:
                        notify(bot_name, "limit",
                               f"⚠️ {bot_name} 屏上有限额提示，但短时/周额度与提示未能对上；"
                               "不切账号，继续复查。本次事故不再重复提醒。", incident=incident)
                    continue

                bot_obj = bots.get(bot_name) if bot_name else None
                codex_bot = bool(bot_obj and _is_codex(bot_obj))
                dead, last_turn = codex_dead_turn(bot_name, bot_obj) if codex_bot else (None, None)
                recovery = turn_recovery.observe(
                    STATE_DIR, bot_name, dead, last_turn,
                    current_thread=lambda: codex_thread_id(bot_name)) if codex_bot else {}

                # ---- R1 · Claude/Kimi 屏签名；Codex 只走结构化 R5 ----
                err = find_pane_error(text)
                st["err_stuck"] = _bump(st, "err", err)
                if (not codex_bot and st["err_stuck"] >= STUCK_CONFIRM
                        and (now - st["last_nudge"]) >= NUDGE_COOLDOWN and nudge_pane(pty)):
                    st["last_nudge"] = now
                    st["err_stuck"] = 0
                    acted += 1
                    log(f"⚡ {ws}/{bot_name or 'worker 面板'} [{pty}] 卡在『{err[:46]}』"
                        f"（没在 retry + 静止 {STUCK_CONFIRM} 轮）→ 已注「继续」")
                    if bot_name:
                        notify(bot_name, "nudged",
                               f"🔧 {bot_name} 卡在『{err[:60]}』（API/网络错·没在自己重试）· 已自动注「继续」\n"
                               f"面板 {ws} / {pty}｜还卡就去看一眼")

                now = time.time()  # a new prompt may arrive while the pane/rollout scan runs

                # ---- R8 · 回合进行中静默 ≥ STALL_MIN → 按 Esc + 注「查原因·继续推进」+ DM ----
                activity = silence.sample(STATE_DIR, bot_obj) if bot_obj else {}
                sm = activity.get("minutes")
                if bot_obj:
                    activity_checks[bot_name] = {"state": activity["state"],
                                                 "minutes": round(sm, 1) if sm is not None else None}
                    # Log a state change, not every 2-minute patrol of the same unknown.
                    unknown = activity["reason"] if activity["state"] == "unknown" else None
                    if unknown != r8_unknown.get(bot_name):
                        log(f"[R8] {bot_name} {unknown} → 不自动打断" if unknown
                            else f"[R8] {bot_name} 状态恢复可判定：{activity['state']}")
                        r8_unknown[bot_name] = unknown
                if sm is not None and sm >= STALL_MIN and not recovery:
                    mins = int(sm)
                    ep = activity["key"]                    # 按真实回合去重，不把新回传当成新故障
                    confirmed, current = bridge_activity.confirm_stall(STATE_DIR, bot_obj, activity)
                    if not confirmed:
                        if current["state"] != "active" or current["key"] != ep:
                            silence.reset(bot_name)
                        if current.get("tool_running") and now - st["stall_alert_at"] >= STALL_MIN * 60:
                            st["stall_alert_at"] = now
                            notify(bot_name, "stall_stuck",
                                   f"⏱️ {bot_name} 执行中已 {mins} 分钟无回传，但后台工具尚未结束。只提醒，不自动打断。")
                        continue
                    if st.get("stall_ep") != ep:
                        st["stall_ep"] = ep
                        st["stall_alert_at"] = now
                        st["last_nudge"] = now
                        acted += 1
                        esc_ok = interrupt_pane(pty)
                        nudged = False
                        if esc_ok:
                            time.sleep(3)
                            nudged = nudge_pane(pty, STALL_NUDGE_TEXT.format(mins=mins))
                        action = ("已按 Esc 并注入任务授权核对与恢复指令" if nudged else
                                  "Esc 或恢复指令投递失败，需要检查面板")
                        log(f"[R8] {ws}/{bot_name} 确认执行中静默 {mins} 分钟 → {action}")
                        notify(bot_name, "stall_nudged",
                               f"⏱️ {bot_name} 后台确认执行中，连续 {mins} 分钟无回传\n"
                               f"· 看门狗{action}；暂停或等你答复的任务不得自动恢复\n"
                               f"· 面板 {ws} / {pty}｜几分钟内还没回传就去看一眼")
                        continue
                    elif (now - st.get("stall_alert_at", 0)) >= STALL_MIN * 60:
                        st["stall_alert_at"] = now
                        log(f"[R8] {ws}/{bot_name} 按过 Esc 后仍静默 {mins} 分钟 → 只告警不再动手")
                        notify(bot_name, "stall_stuck",
                               f"🔴 {bot_name} 恢复后仍确认执行中，连续 {mins} 分钟无回传\n"
                               f"· 我不再自动打断了，需要你去面板 {ws} / {pty} 看一眼（Ctrl+C 或 /close 重开）")
                    continue                                   # R8 已认定这只 bot 卡住并处理过 → 不再让 R5 对它动手
                elif activity.get("key") != st.get("stall_ep"):
                    st["stall_ep"] = None

                # ---- R5 · 同一持久预算；Cron 停投，故障通知一次 ----
                if codex_bot:
                    r5_seen += 1
                    if not last_turn:
                        r5_blind += 1
                    if handle_failed_turn(bot_obj, dead, last_turn, auto=auto):
                        acted += 1

            checks = {"r6": "ok", "r7": "ok", "r4": "ok",
                      "r8": {"threshold_minutes": STALL_MIN, "bots": activity_checks}}
            # ---- R6 · 水位书签损坏（每轮扫一遍名册·新增才喊）----
            try:
                _al = _alerts_load()
                for _spec in _iter_bots():
                    _bn = _spec.get("name")
                    if not _bn:
                        continue
                    _key = f"{_bn}:hwm_corrupt"
                    _n, _last = hwm_corrupt_unseen(_bn, _al.get(_key, {}).get("seen", 0))
                    if _n <= 0:
                        continue
                    delivered = notify(_bn, "hwm_corrupt",
                           f"⚠️ 检测到 {_n} 次水位书签损坏（多为断电/非正常关机）。已 fail-closed "
                           f"自动修复、未重放历史，但崩溃前最后一批未送达的消息被跳过了"
                           f"（仍在 outbox 里可人工捞回）。最近一条：{_last[:120]}")
                    if delivered:
                        # notify updated cooldown state: re-read before advancing seen.
                        _al = _alerts_load()
                        _al.setdefault(_key, {})["seen"] = int(_al.get(_key, {}).get("seen", 0)) + _n
                        _alerts_save(_al)
                        acted += 1
                    else:
                        checks["r6"] = "pending_notification"
            except Exception as _e:                       # noqa: BLE001 —— 巡检绝不因它崩
                checks["r6"] = f"error: {_e}"
                log(f"R6 水位损坏扫描失败（不致命）：{_e}")

            # ---- R4 · 单只 bot 的桥意外退出 → 单独重启 ----
            try:
                acted += revive_dead_bridges()
            except Exception as _e:                       # noqa: BLE001 —— 巡检绝不因它崩
                checks["r4"] = f"error: {_e}"
                log(f"R4 单 bot 看护失败（不致命）：{_e}")

            # ---- R4 · 桥进程活→死（每轮一次·不针对面板）----
            ba = bridge_alive()
            if ba is True:
                if not bridge_seen_alive:
                    log("飞书桥在线 · 开始看护")
                bridge_seen_alive = True
                if bridge_alerted:
                    log("飞书桥已恢复在线 ✅")
                    bridge_alerted = False
            elif ba is False and bridge_seen_alive and not bridge_alerted:
                log("⚠️ 飞书桥进程挂了（之前在线）")
                bridge_alerted = bool(_notify_bridge_down())
                if not bridge_alerted:
                    checks["r4"] = "pending_notification"
            elif ba is None:
                checks["r4"] = "process_query_unknown"

            _heartbeat_write(len(ptys), acted, checks)
            if tick % HEARTBEAT_EVERY == 0:
                blind = f" · 其中 {r5_blind} 个认不出 thread（R5 对它们是瞎的）" if r5_blind else ""
                log(f"心跳 · 看护 {len(ptys)} 个面板 / {len(bot_by_pty)} 个有会话的 bot · "
                    f"本轮动作 {acted} · R5 覆盖 {r5_seen - r5_blind}/{r5_seen} 个 codex bot{blind}")
        except Exception as e:                           # noqa: BLE001
            log(f"loop 异常（不拖垮守护进程）：{e!r}")
        time.sleep(POLL_SECONDS)


# ---------- 进程管理（镜像 bridge_cron 的打法）----------

def _pids():
    return bridge_process.service_pids(HERE / 'bridge_watchdog.py')


def cmd_start():
    return bridge_process.start_daemon(HERE / 'bridge_watchdog.py', LOGS_DIR / 'watchdog.log', 'watchdog', PROJECT)


def cmd_stop():
    return bridge_process.stop_daemon(HERE / 'bridge_watchdog.py', 'watchdog')


def failover_readiness(rows=None):
    """**本机的换号能力到底是活的还是死的** —— 按 runtime 分别回答。

    🩸 为什么必须单独有这一维（tb25-link16 2026-08-20 提出 · 采纳）：
      TB25 名册 34 个 bot 里 25 个跑 ccp、2 个跑 ccp2、7 个跑 cxp，
      而那台机上 ccp / ccp2 的 token 对额度端点是 403（无权限，**不是过期**），
      cc/cck/ccw* 压根没登录 ⇒ **9 个 profile 有 7 个「问不到」**。
      按「问不到的绝不选」这条设计，那 27 个 Claude bot 在 TB25 **永远选不出可切的号**
      —— 也就是说限流自动换号对 Claude 会话**完全不触发，而且是静默不触发**。
      更要命的是 `status` 照样三行全绿（它只看进程 / 名册 / 桥，**不看"有没有号可切"**）。
      这正是本仓最容易翻车的形状：**不报错、看着正常、什么都没发生。**

    返回每种 runtime 的 bot 数、获准可接手号及无接手号的源 profile。"""
    rows = rows if rows is not None else agent_quota.collect()
    allowed = agent_quota.auto_failover_profiles()
    candidates = [r for r in rows if allowed is None or r["profile"] in allowed]
    by_name = {r["profile"]: r for r in rows}
    in_use = {}
    for bot in _iter_bots():
        prof = _profile_of(bot["name"], bot)
        if not prof:
            continue
        spec = by_name.get(prof)
        rt = spec["runtime"] if spec else "?"
        in_use.setdefault(rt, []).append(prof)
    out = {}
    for rt, profiles in in_use.items():
        usable, blocked = set(), set()
        for name in profiles:
            source = by_name.get(name)
            if not source or source.get("status") != "ok":
                blocked.add(name)
                continue
            targets = [r["profile"] for r in candidates if r["profile"] != name
                       and agent_quota.is_usable(r)
                       and agent_quota.failover_priority(source, r) is not None]
            if targets:
                usable.update(targets)
            else:
                blocked.add(name)
        out[rt] = {"bots": len(profiles), "usable": sorted(usable),
                   "blocked": sorted(blocked), "ok": not blocked}
    return out


# ---------- 陈旧检测 · 全部常驻进程（2026-08-30 · tuf19-link16 发现的盲区）----------
# 第一层盲区：_running_stale() 的机制是对的（源码 mtime > 进程启动时间 ⇒ 跑着的是旧字节码、
# 绿灯不算数），但【观察范围】只有看门狗自己 —— _pids() 筛 PID_NAME + " run"，watched 只两个文件。
# 于是桥、codex worker、cron 天生看不见。实证（2026-08-30 tb24）：重启了 16 只桥和看门狗、
# 自以为铺完，实际漏了 codex worker(pid 848) 和 cron(pid 28848)。
#
# 第二层盲区（tuf19 拿自己当反例证的·比第一层更值钱）：**「该盯哪几类」这份清单本身也会漏。**
# 他的点名表明明打印了 cron 那一行，写改法建议时却只写了桥和 codex worker 两类。
# 所以这里【不维护类型清单】—— 改成从进程实际在跑的脚本反推：
#   CommandLine → 入口 .py → 该文件 + 它直接 import 的本仓模块 的最新 mtime → 比进程启动时间。
# 谁在跑什么就查什么，第五类常驻进程出现时天然被覆盖，不需要有人记得回来加一行。
# 只认【模块级】import（行首无缩进）：那些在进程启动时就加载、并冻结在内存里。
# 函数内部的懒加载不算 —— feishu_bridge 的 /handoff 路径里有一句 `import bridge_watchdog`，
# 若把它也算依赖，我每改一次看门狗就会把 16 只桥全标成「旧」。那种天天喊狼来了的尺子，
# 最后一定被人无视 —— 今天已经修过一条这样的测试了，别再造第二把。
_IMPORT_RE = re.compile(r"^(?:from|import)\s+([A-Za-z_][\w.]*)", re.M)


def _entry_script(cmdline):
    """CommandLine → 它在跑的入口 .py（限本仓 feishu/ 内）。认不出返回 None。"""
    for tok in re.findall(r"[^\s\"']+\.py", cmdline or ""):
        cand = Path(tok.replace("/", os.sep))
        try:
            if not cand.is_absolute():
                cand = HERE / cand.name
            if cand.exists() and cand.resolve().parent == HERE.resolve():
                return cand.resolve()
        except OSError:
            continue
    return None


def _entry_mtime(entry):
    """入口 .py + 它【直接 import 的本仓模块】的最新 mtime。读不了就退回只看入口自己。"""
    files = {entry}
    try:
        src = entry.read_text(encoding="utf-8", errors="replace")
        for name in _IMPORT_RE.findall(src):
            dep = HERE / (name.split(".")[0] + ".py")
            if dep.exists():
                files.add(dep.resolve())
    except OSError:
        pass
    try:
        return max(f.stat().st_mtime for f in files)
    except (OSError, ValueError):
        return 0


def stale_processes(procs=None, mtime_of=None):
    """哪些常驻进程还在跑旧字节码 → [{script, pid, started, newest, bot}]。

    procs / mtime_of 可注入，便于不起真进程就测。绝不抛 —— 巡检里的任何一步抛异常
    都会掐掉整轮看护，这是本仓反复踩过的形状。
    """
    procs = _python_procs() if procs is None else procs
    rows, cache = [], {}
    for pid, started, cmd in procs or []:
        try:                                           # 单个进程算不出来就跳过它，别掐掉整轮
            entry = _entry_script(cmd)
            if not entry:
                continue                               # 不是本仓的常驻进程 → 不管
            if entry not in cache:
                cache[entry] = (mtime_of or _entry_mtime)(entry)
            newest = cache[entry]
            if not newest or started >= newest:
                continue
            bot = re.search(r"--bot\s+(\S+)", cmd)
        except Exception:                              # noqa: BLE001 —— 巡检主循环里，绝不抛
            continue
        rows.append({"script": entry.name, "pid": pid, "started": started, "newest": newest,
                     "bot": bot.group(1) if bot else "", "holds": _holds(entry.name, cmd)})
    return rows


def _holds(script, cmd):
    """这个进程【现在管着什么】—— tuf19 2026-08-30 的点：同样是旧字节码，
    手上有没有活决定后果完全不同（他那台旧 cron 无害，我这台旧 cron 手上有 00:00/00:05 两条巡航）。
    只报「旧」不够，得让人一眼判出要不要现在动手。绝不抛。"""
    m = re.search(r"--bot\s+(\S+)", cmd or "")
    if m:
        return m.group(1)
    if script == "bridge_cron.py":
        try:
            import bridge_cron
            # ⚠️ 必须套 roster 过滤（2026-08-31 tuf19-link16 报的失真）：cron-jobs/ 是多机共读的
            # 一份目录，但守护进程【只真触发本机名册里的 bot】（bridge_cron.py:322）。
            # 少这道过滤，tuf19 那台就把 tb24 的两条巡航算成了自己手上的活 ——
            # 而这一栏存在的全部意义就是「让人一眼判出要不要现在动手」，把别机的活算进来
            # 恰好把这个判断带偏（看着有活、其实空手）。
            roster = bridge_cron._roster_bots()
            on = [j for j in bridge_cron.load_jobs()
                  if j.get("enabled") and (not roster or j.get("bot") in roster)]
            return f"{len(on)} 条已启用定时器" + (f"（最近：{on[0].get('name')}）" if on else "")
        except Exception:                              # noqa: BLE001
            return ""
    return ""


def _python_procs():
    """[(pid, started_epoch, cmdline)]。查不到就返回空表 —— 查不到【不等于】没陈旧，
    调用方必须把空表当「这次没测到」，不能当「全新」。绝不抛。"""
    ps = ("Get-CimInstance Win32_Process | Where-Object {$_.Name -like 'python*'} | "
          "Select-Object ProcessId,CreationDate,CommandLine | ConvertTo-Json -Depth 3")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=30, creationflags=NO_WINDOW)
        rows = json.loads(r.stdout or "[]")
    except Exception:                                  # noqa: BLE001
        return []
    if isinstance(rows, dict):
        rows = [rows]
    out = []
    for row in rows or []:
        m = re.search(r"(\d{13})", str(row.get("CreationDate") or ""))
        if not m:
            continue                                   # 读不到启动时间 → 宁可漏报也别误报
        out.append((row.get("ProcessId"), int(m.group(1)) / 1000,
                    str(row.get("CommandLine") or "")))
    return out


def _running_stale():
    """跑着的守护进程是不是【还在跑旧代码】。返回 (是否陈旧, 说明)。

    🩸 2026-08-20 tb25-link16 实测的操作坑（差点收工在一个骗人的绿灯上）：
      他 `git pull` 完先跑 `status`，看到 claude ✅ 就差点收工 ——
      但**跑着的看门狗进程还是拉取前的旧字节码**。
      `status` 是当场新起的解释器（**新代码**），常驻进程是**旧的**，
      两者会给出不一致的能力判断，而 status 那个 ✅ 是骗人的：
      真撞限流时干活的是旧进程，照样按旧逻辑失败。

    与「改得了名册文件、改不了跑着的桥进程内存」是**同一类失效**：
      **外部看着对、进程里还是旧的。** 光靠 SOP 写一句「记得重启」挡不住，
      所以这里做成机械检测：**源码 mtime 比进程启动时间新 ⇒ 当场报警。**
    """
    pids = _pids()
    if not pids:
        return False, ""
    watched = [HERE / "bridge_watchdog.py", HERE / "agent_quota.py"]
    newest = max((p.stat().st_mtime for p in watched if p.exists()), default=0)
    ps = (f"@(Get-CimInstance Win32_Process -Filter \"ProcessId={pids[0]}\")"
          ".CreationDate.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW)
        raw = (r.stdout or "").strip().splitlines()[-1].strip()
        started = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except Exception:                                    # noqa: BLE001
        return False, ""                                 # 查不了就别乱报（宁可漏报不误报）
    if newest > started:
        gap = (newest - started) / 60.0
        return True, (f"⚠️ **跑着的进程还在用旧代码**：源码比它新 {gap:.0f} 分钟"
                      f"（进程起于 {datetime.fromtimestamp(started, TZ):%H:%M:%S}，"
                      f"源码改于 {datetime.fromtimestamp(newest, TZ):%H:%M:%S}）。\n"
                      f"     下面这些判断来自【新代码】，而真正干活的是【旧进程】—— **绿灯不算数**。\n"
                      f"     先跑：python feishu/bridge_watchdog.py stop && python feishu/bridge_watchdog.py start"
                      f"（只重启这一个部件即可，不用动桥和那些 bot）")
    return False, ""


def cmd_status(verbose=False):
    """必须报出三样（PLAN-931 Q8）：**在看护几个面板 · 上次巡检什么时候 · 最近注入过谁**。
    再加一段跨机自检（本机找不找得到 wmux / 名册 / 桥）—— 换台机器一跑就知道能不能用。"""
    pids = _pids()
    if pids is None:
        print('❌ 看门狗进程状态未知，查询失败；不能判断为已停止。')
        return 1
    print(f"进程：{'✅ 在 pid=' + str(pids) if pids else '❌ 没在跑'}")

    # ⚠️ 陈旧检测放最前面 —— 后面所有绿灯的可信度都取决于它
    stale, why = _running_stale()
    if stale:
        print(why)

    # 全部常驻进程逐行点名（2026-08-30）：上面那条只查看门狗自己，另外三类它天生看不见。
    # 「重启清单漏一类」以前靠人记，2026-08-30 就漏了两个（codex worker + cron）。
    rows = stale_processes()
    if rows:
        print(f"⚠️ **{len(rows)} 个常驻进程还在跑旧字节码**（源码比进程新 ⇒ 它们的行为不是你以为的那份）：")
        for r in sorted(rows, key=lambda x: x["started"]):
            who = f"（管着 {r['holds']}）" if r.get("holds") else ""
            print(f"     · {r['script']}{who} pid={r['pid']} 起于 "
                  f"{datetime.fromtimestamp(r['started'], TZ):%m-%d %H:%M}"
                  f"（源码改于 {datetime.fromtimestamp(r['newest'], TZ):%m-%d %H:%M}）")
        print("     重启：桥 `feishu_bridge.py stop && start` · cron `bridge_cron.py stop && start` · "
              "看门狗 `bridge_watchdog.py stop && start`；**codex worker 要那只 bot 的会话重启才换代码**。")

    # ① 在看护几个面板（真拓扑，不是名册条数）
    ws_by_pty, ptys = scan_topology()
    bot_by_pty = live_bot_by_pty()
    if ptys is None:
        print("在看护：❌ wmux RPC 不通，拿不到拓扑")
    else:
        hit = len(set(bot_by_pty) & set(ptys))
        print(f"在看护：{len(ptys)} 个面板 · 其中 {hit} 个能对上 bot 名"
              f"（名册 {len(bot_by_pty)} 条 · 命中活面板 {hit}）")
        if verbose:
            for p in ptys:
                print(f"  · {(ws_by_pty or {}).get(p, '?'):26} {bot_by_pty.get(p) or '(worker 面板)':22} {p}")

    # ② 上次巡检
    hp = STATE_DIR / HEARTBEAT_PATH_NAME
    if hp.exists():
        try:
            hb = json.loads(hp.read_text(encoding="utf-8"))
            age = (time.time() - int(hb.get("epoch") or 0)) / 60
            print(f"上次巡检：{hb.get('at')}（{age:.0f} 分钟前）· 那轮看护 {hb.get('panes')} 个面板")
            checks = hb.get('checks')
            if checks:
                print('巡检功能：' + ' · '.join(f'{key}={value}' for key, value in checks.items()))
            else:
                print('巡检功能：旧心跳没有逐项结果，不能据此判定 R4/R6 健康')
        except Exception:                                # noqa: BLE001
            print("上次巡检：心跳文件读不动")
    else:
        print("上次巡检：还没巡检过（没跑起来过）")

    # ③ 最近注入过谁
    alerts = _alerts_load()
    fo = {k.split(":")[0]: len(v) for k, v in alerts.items() if k.endswith(":failover_times") and v}
    total = 0
    if hp.exists():
        try:
            total = json.loads(hp.read_text(encoding="utf-8")).get("acted_total") or 0
        except Exception:                                # noqa: BLE001
            pass
    print(f"注入记录：累计动作 {total} 次 · 近 24h 自动换号 {fo or '无'}")
    und = alerts.get("undelivered") or []
    if und:
        print(f"🔴 **有 {len(und)} 次换号【没通知到主人】**（动作成了但唯一面向人的出口断了）：")
        for u in und[-3:]:
            print(f"     {u.get('at')} {u.get('bot')} {u.get('from')}→{u.get('to')}")
        print("     查：该 bot 的 feishu/_state/bridge-owner-<bot>.json 在不在、凭据配了没")

    # ④ 跨机自检
    print("\n本机适配自检：")
    rpc_path = _wmux_rpc()
    print(f"  wmux-rpc : {'✅' if Path(rpc_path).exists() else '❌'} {rpc_path}")
    print(f"  真名册   : {'✅' if bot_by_pty else '❌'} {STATE_DIR}（{len(bot_by_pty)} 条）")
    ba = bridge_alive()
    print(f"  飞书桥   : {'✅ 在' if ba is True else ('❌ 没在' if ba is False else '⚠️ 查不了')}")

    rows = agent_quota.collect()
    print("\n各号额度：")
    agent_quota._print_table(rows)
    waits = _short_waits_load()
    print(f"\n短时恢复点：{len(waits)} 个一次性任务")
    for bot_name, job in sorted(waits.items()):
        due = datetime.fromtimestamp(float(job.get("due_at") or 0), TZ).strftime("%m-%d %H:%M")
        print(f"  · {bot_name}: {job.get('identity', {}).get('profile', '?')} · {due} 复查")

    # ④.5 换号能力自检 —— status 三行全绿 ≠ failover 是活的（tb25 2026-08-20 提出）
    print("\n周额度换号能力（短时限额只等待）：")
    ready = failover_readiness(rows)
    if not ready:
        print("  ⚠️ 名册里没有能解析出 profile 的 bot —— 无从判断")
    for rt, v in sorted(ready.items()):
        mark = "✅" if v["ok"] else "🔴"
        print(f"  {mark} {rt:7} 本机 {v['bots']:>2} 个 bot 在用 · 获准可切 {v['usable'] or '无'}"
              f" · 无接手号 {v['blocked'] or '无'}")
    if stale:
        print("\n" + why)          # 长输出会把开头刷走，结尾再提一次
    dead = [rt for rt, v in ready.items() if not v["ok"]]
    if dead:
        print(f"  🔴 **{dead} 有 profile 在周额度到限时找不到获准可用号**。")
        print("     核对目标 auto_failover_target、源 auto_failover_fallbacks 及实时额度。")
    return 0


def cmd_stall_check(stall_min=STALL_MIN):
    """只读状态快照；连续执行计时由常驻看门狗维护，不以文件年龄推断。"""
    pty_by_bot = {b: p for p, b in live_bot_by_pty().items()}
    print(f"R8 状态检查 · 连续执行静默阈值 {stall_min} 分钟 · {datetime.now(TZ):%H:%M:%S}（只读·不动手）")
    if not pty_by_bot:
        print("  名册里没有带面板的 bot")
        return 0
    bots = {b["name"]: b for b in _iter_bots()}
    for name in sorted(pty_by_bot):
        pty = pty_by_bot[name]
        text = read_pane(pty) or ""
        activity = bridge_activity.read_activity(STATE_DIR, bots.get(name))
        if at_picker(text, name):
            activity = {"state": "waiting", "reason": "等待用户回答"}
        verdict = ("由常驻看门狗连续计时，满阈值再复核" if activity["state"] == "active" else "不计时、不自动打断")
        print(f"  · {name:22} 后台={activity['state']} · {activity['reason']} → {verdict}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Link16 看门狗 · 撞限流自动接管")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run").add_argument("--service-log", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("start")
    sub.add_parser("stop")
    st = sub.add_parser("status"); st.add_argument("--verbose", "-v", action="store_true")
    sc = sub.add_parser("stall-check", help="R8 只读状态检查：执行 / 等待 / 已结束 / 未知（不动手）")
    sc.add_argument("--min", type=int, default=STALL_MIN, help=f"静默阈值（分钟·默认 {STALL_MIN}）")
    # 第 5 个动词，与 bridge_cron 的 4 动词契约有意不同 —— 书面理由：
    # 换号是【破坏性】动作，必须能被主人手动触发一次（验收 / 他自己想换时），
    # 且必须能 --dry-run 预演。塞进 status 会让语义混乱。
    fo = sub.add_parser("failover", help="手动给某个 bot 换号 + 交接（破坏性 · 建议先 --dry-run）")
    fo.add_argument("--bot", required=True)
    fo.add_argument("--to", default=None, help="指定目标 profile；不给=自动选")
    fo.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.cmd == "run":
        bridge_process.require_windows_manager()
        if args.service_log:
            bridge_process.open_service_log(LOGS_DIR / 'watchdog.log')
        with bridge_process.service('watchdog', HERE / 'bridge_watchdog.py'):
            return cmd_run()
    if args.cmd == "start":
        return cmd_start()
    if args.cmd == "stop":
        return cmd_stop()
    if args.cmd == "failover":
        from bot_names import local_name
        args.bot = local_name(args.bot)
        return 0 if failover(args.bot, target=args.to, dry_run=args.dry_run) else 1
    if args.cmd == "stall-check":
        return cmd_stall_check(args.min)
    return cmd_status(getattr(args, "verbose", False))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (bridge_process.ProcessControlError, TimeoutError) as exc:
        print(f'❌ {exc}', file=sys.stderr)
        sys.exit(1)
