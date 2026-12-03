#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_bridge_watchdog.py — 看门狗判据的回归闸（PLAN-931 · S6.1）。

只测**纯函数**：判据、闸、选号、交接包组装。面板 I/O 与网络全部打桩，
不起真会话、不发真消息 —— 这样它能在任何机器上秒级跑完、且不打扰任何人。

⚠️ 这些用例守的是三道**踩过 livelock 才有的闸**（防误判 / 防抢跑 / 防自激）。
改判据之前先读懂它们为什么在这儿；改完必须让这里全绿。
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "feishu"))

import bridge_watchdog as w          # noqa: E402
import agent_quota as q              # noqa: E402


# ─────────────────────── R1 · API/网络错的判据 ───────────────────────

def test_r1_认得出claude渲染的错误签名():
    assert w.find_pane_error("● API Error: Connection lost mid-response") is not None
    assert w.find_pane_error("API Error (overloaded_error)") is not None
    assert w.find_pane_error("... overloaded_error ...") is not None


def test_r1_防误判_正文里提到这些词不算错():
    """2026-06-18 xhs 实证：worker 正在写 AI 内容、正文含这些词 → 旧版误判卡死、注「继续」打断。
    读屏无法区分「正文提到」和「真报错」，所以只认 Claude 自己的**结构化错误渲染**。"""
    正文 = "这篇帖子讲的是大模型被 rate limited 之后怎么办，以及 overloaded 时的降级策略。"
    assert w.find_pane_error(正文) is None
    assert w.find_pane_error("我们讨论一下 api error 这个话题") is None   # 没有 : 或 ( 就不算签名


def test_r1_防抢跑_它自己在retry就别碰():
    屏 = "● API Error: 529 Overloaded\n  Retrying in 3s… (attempt 2/10)"
    assert w.find_pane_error(屏) is None, "屏上有 retry 迹象时必须放手，让它自愈"
    assert w.find_pane_error("API Error: boom\nesc to interrupt") is None


def test_r1_防自激_注入文本本身不能命中错误判据():
    """否则下一轮读回屏幕会把自己的注入当成错误 → 无限循环。这是最危险的失效模式。"""
    assert w.find_pane_error(w.NUDGE_TEXT) is None


def test_r1_自己的面板不参与判定():
    assert w.is_self_pane("[watchdog 19:30:00] 心跳 · 看护 9 个面板") is True
    assert w.is_self_pane("● API Error: boom") is False


# ─────────────────────── R2 · 限流的双源判据 ───────────────────────

限流屏 = ("  ⎿  You've hit your weekly limit · resets Aug 21, 6pm (Asia/Shanghai) · progress saved\n"
          "     /usage-credits to finish what you're working on.")


def test_r2_屏能认出限流():
    assert w.find_pane_limit(限流屏) is not None
    assert w.find_pane_limit("一切正常，正在渲染第 3 帧") is None


def test_r2_四格真值表():
    """屏 × 账号 两把尺子，**只有都成立才动手**。这是为了避开本仓反复吃亏的「尺子坏了但输出正常」。"""
    满 = {"verdict": "满", "weekly_percent": 100}
    够 = {"verdict": "够用", "weekly_percent": 13}
    assert w.is_limited(限流屏, 满)[0] is True,  "屏命中 + 账号满 → 判限流"
    assert w.is_limited(限流屏, 够)[0] is False, "屏命中但账号没满 → 可能是历史残留文字，不动手"
    assert w.is_limited("正常输出", 满)[0] is False, "账号满但这块屏没在用它 → 不动手"
    assert w.is_limited("正常输出", 够)[0] is False
    assert w.is_limited(限流屏, None)[0] is False, "查不到额度 → 绝不据此动手"


def test_r2_api错和限流是两回事_不能互相误伤():
    api错屏 = "● API Error: Connection lost mid-response"
    assert w.find_pane_limit(api错屏) is None, "API 错不能被当成限流去换号"
    assert w.find_pane_error(限流屏) is None, "限流不能被当成 API 错去注「继续」"


# ─────────────────────── R3 · picker ───────────────────────

def test_r3_picker认不出时退化成不识别而不是崩():
    """结构化那路要的 bot 名可能拿不到（比如 worker 面板）——此时必须安全退化。"""
    assert w.at_picker("普通输出", None) in (True, False)   # 不抛异常即可
    assert w.at_picker("", None) is False


# ─────────────────────── 选号规则 ───────────────────────

def _row(p, runtime, weekly, verdict):
    return {"profile": p, "runtime": runtime, "session_percent": 0.0,
            "weekly_percent": weekly, "verdict": verdict, "status": "ok", "severity": "normal"}


def test_选号_排除刚撞的号(monkeypatch):
    monkeypatch.setattr(q, "auto_failover_profiles", lambda: None)
    rows = [_row("ccp2", "claude", 100, "满"), _row("ccp", "claude", 13, "够用")]
    assert q.pick(rows, exclude=["ccp2"], prefer_runtime="claude")["profile"] == "ccp"


def test_选号_同runtime优先(monkeypatch):
    monkeypatch.setattr(q, "auto_failover_profiles", lambda: None)
    rows = [_row("ccp", "claude", 40, "够用"), _row("cxp", "codex", 0, "够用")]
    # cxp 余量更大，但同 runtime 的 ccp 优先（能续同一份 transcript）
    assert q.pick(rows, exclude=[], prefer_runtime="claude")["profile"] == "ccp"


def test_选号_同runtime无可用号就不跨到codex(monkeypatch):
    """2026-10-02 新规则：Claude 额度到顶也不能自动跨到 Codex。"""
    monkeypatch.setattr(q, "auto_failover_profiles", lambda: None)
    rows = [_row("ccp", "claude", 100, "满"), _row("ccp2", "claude", 100, "满"),
            _row("cxp", "codex", 0, "够用")]
    assert q.pick(rows, exclude=[], prefer_runtime="claude") is None


def test_自动候选范围_额度再高也不切到被排除的cx或kimi(monkeypatch):
    monkeypatch.setattr(q, "auto_failover_profiles", lambda: frozenset({"ccp", "cxp"}))
    rows = [_row("cx", "codex", 0, "够用"), _row("kp", "kimi", 0, "够用"),
            _row("cxp", "codex", 70, "够用")]
    assert q.pick(rows, prefer_runtime="codex")["profile"] == "cxp"
    assert q.pick(rows, exclude=["cxp"], prefer_runtime="codex") is None


def test_每profile开关_优先于迁移期旧名单且缺席账号不报错(monkeypatch):
    document = {"profiles": {
        "ccp": {"auto_failover_target": True},
        "cx": {"auto_failover_target": False},
        "cxp": {"auto_failover_target": True},
    }, "auto_failover_profiles": ["cx"]}
    monkeypatch.setattr(q.agent_runtime, "_profile_document", lambda path=None: document)
    assert q.auto_failover_profiles() == frozenset({"ccp", "cxp"})
    rows = [_row("cx", "codex", 0, "够用"), _row("cxp", "codex", 20, "够用")]
    assert q.pick(rows, prefer_runtime="codex")["profile"] == "cxp"


def test_每profile开关_新机器未配置时不自动选任何号(monkeypatch):
    monkeypatch.setattr(q.agent_runtime, "_profile_document",
                        lambda path=None: {"profiles": {"cx": {}, "cxp": {}}})
    assert q.auto_failover_profiles() == frozenset()


def test_每profile开关_只接受布尔值(monkeypatch):
    monkeypatch.setattr(q.agent_runtime, "_profile_document",
                        lambda path=None: {"profiles": {"cx": {"auto_failover_target": "false"}}})
    with pytest.raises(ValueError, match="必须是布尔值"):
        q.auto_failover_profiles()


def test_自动候选范围_拼错profile时拒绝选号(monkeypatch):
    known = q.agent_runtime.profile_specs()
    monkeypatch.setattr(q.agent_runtime, "profile_specs", lambda: known)
    monkeypatch.setattr(q.agent_runtime, "_profile_document",
                        lambda path=None: {"profiles": {}, "auto_failover_profiles": ["cxpr"]})
    with pytest.raises(ValueError, match="未知 profile"):
        q.auto_failover_profiles()


def test_选号_问不到的绝不选(monkeypatch):
    """宁可不换，也不换到一个不知深浅的号 —— 换过去再撞一次比不换更糟。"""
    monkeypatch.setattr(q, "auto_failover_profiles", lambda: None)
    rows = [_row("ccp2", "claude", 100, "满"),
            {"profile": "cc", "runtime": "claude", "session_percent": None,
             "weekly_percent": None, "verdict": "问不到", "status": "unknown"}]
    assert q.pick(rows, exclude=["ccp2"], prefer_runtime="claude") is None


def test_选号_全满时返回None():
    rows = [_row("ccp", "claude", 100, "满"), _row("cxp", "codex", 100, "满")]
    assert q.pick(rows, exclude=[], prefer_runtime="claude") is None


# ─────────────────────── 额度判定阈值 ───────────────────────

def test_判定四档():
    assert q._verdict(_row("x", "claude", 0, None)) == "够用"
    assert q._verdict(_row("x", "claude", 85, None)) == "紧张"
    assert q._verdict(_row("x", "claude", 99, None)) == "满"
    assert q._verdict({"status": "unknown", "session_percent": None, "weekly_percent": None}) == "问不到"


def test_判定_severity_critical直接算满():
    r = _row("x", "claude", 10, None)
    r["severity"] = "critical"
    assert q._verdict(r) == "满"


def _code_only(src: str) -> str:
    """剥掉 docstring 与 # 注释 —— 判「代码里有没有」时必须用这个。

    ⚠️ 这个辅助函数是被打脸打出来的：本文件第一版只剥了 `#` 注释，
    于是 `test_绝不读本地缓存` 把 `agent_quota.py` **docstring 里那条禁令本身**
    当成了「它在读缓存」而判红。同一天内 `tests/eval_plan931.py` 的 C3 维度
    也栽在一模一样的地方。**判据必须落在代码上，不能落在注释上** —— 记三遍。"""
    import re
    src = re.sub(r'"""[\s\S]*?"""', "", src)
    src = re.sub(r"'''[\s\S]*?'''", "", src)
    return "\n".join(line.split("#")[0] for line in src.splitlines())


def test_绝不读本地缓存():
    """2026-08-20 实证：缓存停在 8-16，会把 weekly=100% 的号报成 0%。
    这条守的是「取数路径」本身 —— 源码里不许出现那个缓存键。"""
    src = (HERE.parent / "feishu" / "agent_quota.py").read_text(encoding="utf-8")
    assert "cachedUsageUtilization" not in _code_only(src), "绝不能从本地缓存取额度"
    assert "oauth/usage" in _code_only(src), "必须打实时接口"


# ─────────────────────── 交接包 ───────────────────────

def test_交接包_prompt必须禁止通读transcript():
    """voiceover 那份 145MB / 750k tokens —— 通读会把新号也撑爆 = 用一次限流换来另一次限流。"""
    pack = {"old_profile": "ccp2", "transcript": "C:/x/y.jsonl", "session_id": "y",
            "cwd": "E:/p", "at": "2026-08-20 19:27", "background": {"procs": [], "files": []}}
    p = w.build_handoff_prompt(pack, "ccp")
    assert "禁止一次性通读" in p
    assert "不需要跟我确认" in p and "不需要跟我对齐" in p
    assert "C:/x/y.jsonl" in p


def test_交接包_必须说明后台句柄拿不到():
    pack = {"old_profile": "ccp2", "transcript": "t", "session_id": "s", "cwd": "c",
            "at": "now", "background": {"procs": [], "files": [], "note": "n"}}
    p = w.build_handoff_prompt(pack, "ccp")
    assert "bash_id" in p, "必须告诉新会话：旧会话的后台句柄它拿不到，只能用进程表 + 文件 mtime 认领"


def test_自动换号也先读有界祖先链但仍直接推进():
    pack = {
        "old_profile": "ccp", "transcript": "C:/current.jsonl", "session_id": "current",
        "cwd": "D:/work", "at": "now", "context_excerpt": "C:/handoff-context.md",
        "transcript_chain": [
            {"runtime": "claude", "profile": "ccp", "session_id": "current",
             "transcript": "C:/current.jsonl"},
            {"runtime": "codex", "profile": "cxp", "session_id": "parent",
             "transcript": "C:/parent.jsonl"},
        ],
        "background": {"procs": [], "files": [], "note": "n"},
    }
    p = w.build_handoff_prompt(pack, "cxp")
    for expected in ("C:/handoff-context.md", "C:/current.jsonl", "C:/parent.jsonl",
                     "先完整读有界上下文文件", "禁止一次性通读", "直接接着推进"):
        assert expected in p


# ─────────────────────── 闸 ───────────────────────

def test_换号次数闸(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "ALERTS_PATH", tmp_path / "a.json")
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    ok, _ = w._failover_gate("bot-x")
    assert ok is True
    for _ in range(w.FAILOVER_MAX_PER_DAY):
        w._record_failover("bot-x")
    ok, why = w._failover_gate("bot-x")
    assert ok is False and "上限" in why


def test_告警冷却_状态类会冷却_动作类必发(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "ALERTS_PATH", tmp_path / "a.json")
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    sent = []
    monkeypatch.setattr(w.subprocess, "run",
                        lambda *a, **k: sent.append(1) or type("R", (), {"returncode": 0, "stderr": ""})())
    w.notify("bot-x", "limit", "第一条")
    w.notify("bot-x", "limit", "第二条")      # 冷却内 → 应被吞
    assert len(sent) == 1, "状态类告警必须冷却，否则每 2 分钟轰炸一次"
    w.notify("bot-x", "handed", "换号成功")   # 动作类 → 必发
    assert len(sent) == 2, "动作类告警绝不能被冷却吞掉"


def test_告警只走DM_不许再有任何改投别处的通道():
    """本 plan 的立项起因就是「告警发去了 webhook，主人在 DM 里什么都看不到」。
    2026-08-30 主人拍板把 webhook 整条拆除（连「桥挂了」那条也走 DM ——
    实测停掉 tb24-notes-3 的桥后 send_feishu_msg 仍能发出，所谓「双通道冗余的唯一理由」是错的）。
    这是【反向闸】：谁再想加第二条通道，这条必须先红。"""
    src = (HERE.parent / "feishu" / "bridge_watchdog.py").read_text(encoding="utf-8")
    body = src[src.index("def notify("):src.index("def _notify_bridge_down")]
    assert "send_feishu_msg.py" in body, "会话级告警必须走 bot 自己的 DM"
    assert "notify_webhook" not in body, "DM 失败不许改投 webhook"
    for banned in ("def notify_webhook", "def _webhook_url", "FEISHU_XHS_WEBHOOK_URL",
                   "FEISHU_WATCHDOG_WEBHOOK_URL"):
        assert banned not in src, f"{banned} 已随兜底一起拆除，不许复活"
    # 用 tokenize 剥掉注释和字符串（含 docstring）再判 —— 只按行首 # 过滤会把
    # 文档里的历史说明误判成活代码，那种尺子会一直红、久了就被人注释掉。
    import io as _io, tokenize as _tk
    code = []
    for tok in _tk.generate_tokens(_io.StringIO(src).readline):
        if tok.type not in (_tk.COMMENT, _tk.STRING):
            code.append(tok.string)
    live = [t for t in code if "webhook" in t.lower()]
    assert live == [], f"出现了活的 webhook 代码符号：{live}"



def test_陈旧检测_源码比进程新就必须报警(monkeypatch, tmp_path):
    """🩸 tb25-link16 2026-08-20 实测的操作坑：git pull 后先跑 status 看到绿灯就差点收工，
    而**跑着的守护进程还是拉取前的旧字节码** —— status 是当场新起的解释器（新代码），
    常驻进程是旧的，两者给出不一致的能力判断，那个绿灯是骗人的。
    与「改得了名册文件、改不了跑着的桥进程内存」同族：**外部看着对、进程里还是旧的**。
    光靠 SOP 写「记得重启」挡不住，所以做成机械检测 —— 这条用例守它别被改坏。

    🩸 2026-08-30 这条用例自己也是把【会腐坏的尺子】：它原来直接拿【真实源码文件】的 mtime
    当「现在」，于是只有刚编辑过 bridge_watchdog.py 的那一小时内才是绿的，平时必红
    —— 一条时红时绿的断言，久了就会被人当噪音注释掉。改成测试自己造假源文件、
    并把进程时间相对【它们的真实 mtime】来算（patch HERE），判据不变、结果不再随「上次改代码是多久以前」漂移。"""
    import datetime as _dt

    class _R:
        def __init__(self, o):
            self.stdout = o
    # 不依赖真实 checkout 的 mtime：仓库放超过一小时后，原测试会把“进程起于一小时前”
    # 错当成比源码新并自红。临时文件明确代表“刚更新的源码”，才是本用例要测的前提。
    (tmp_path / "bridge_watchdog.py").touch()
    (tmp_path / "agent_quota.py").touch()
    # 进程启动时间一律相对【这两个假源文件的真实 mtime】来算，不再相对「墙上时钟的现在」
    src_mtime = _dt.datetime.fromtimestamp(
        (tmp_path / "bridge_watchdog.py").stat().st_mtime, _dt.timezone.utc)
    monkeypatch.setattr(w, "HERE", tmp_path)
    monkeypatch.setattr(w, "_pids", lambda: [12345])

    def _at(delta_h):
        return (src_mtime + _dt.timedelta(hours=delta_h)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 进程起于源码之前 ⇒ 跑着的是旧字节码 ⇒ 必须报
    monkeypatch.setattr(w.subprocess, "run", lambda *a, **k: _R(_at(-1) + chr(10)))
    stale, why = w._running_stale()
    assert stale is True and "旧代码" in why

    # 进程起于源码之后 ⇒ 已经是新代码 ⇒ 不该报
    monkeypatch.setattr(w.subprocess, "run", lambda *a, **k: _R(_at(+1) + chr(10)))
    assert w._running_stale()[0] is False


def test_陈旧检测_查不出启动时间时不误报(monkeypatch):
    """宁可漏报也别误报 —— 查不到就闭嘴。"""
    monkeypatch.setattr(w, "_pids", lambda: [12345])
    monkeypatch.setattr(w.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("ps 挂了")))
    assert w._running_stale()[0] is False


def test_陈旧检测_没进程在跑就不报():
    """没跑就无所谓新旧。"""
    import unittest.mock as _m
    with _m.patch.object(w, "_pids", lambda: []):
        assert w._running_stale()[0] is False


# ─────────────── 告警送达（唯一面向人的出口 · 不许静默失败）───────────────

def test_告警目标_三级兜底(tmp_path, monkeypatch):
    """🩸 tb25-link16 2026-08-20 在 TB25 第一次真实换号时抓到的自噬 bug：
    告警目标只认 bridge-session-<bot>.json 的 chat_id，而**冷启的会话文件没有这个字段**。
    更糟的是 failover 自己会关旧会话再冷启 ⇒ 第二条 handed 告警**必然**没 chat_id
    ⇒ **换号越成功，越发不出告警**。TB25 20 个 session 里 7 个缺 chat_id；
    本机 21 个全都有 —— 所以这个 bug 在 TB24 永远暴露不出来。"""
    import json as _j
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    b = "botx"
    # ① session 有 chat_id → 用它
    (tmp_path / f"bridge-session-{b}.json").write_text(_j.dumps({"chat_id": "oc_AAA"}), encoding="utf-8")
    assert w._alert_target(b) == "oc_AAA"
    # ② session 没 chat_id、但有 owner → 退 owner 的 open_id
    (tmp_path / f"bridge-session-{b}.json").write_text(_j.dumps({"pty": "x"}), encoding="utf-8")
    (tmp_path / f"bridge-owner-{b}.json").write_text(_j.dumps({"open_id": "ou_BBB"}), encoding="utf-8")
    assert w._alert_target(b) == "ou_BBB", "冷启会话必须能退到 owner 文件，否则换号成功=没人知道"
    # ③ 两者都没有 → None（交给调用方退 webhook，**不许静默**）
    (tmp_path / f"bridge-owner-{b}.json").unlink()
    assert w._alert_target(b) is None


def test_告警目标_必须用那个bot自己的owner文件(tmp_path, monkeypatch):
    """⚠️ open_id 按 app 隔离：同一个人在不同 bot 眼里 id 不同
    （tb25 实测主人在 tb25-ccp 是 ou_8b05…、在 tb25-link16 是 ou_9284…；
    本机 22 个 owner 文件有 16 个不同 open_id）。拿错 bot 的 id 去发 = 发给不存在的对象。"""
    import json as _j
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    for bot, oid in (("a", "ou_A"), ("b", "ou_B")):
        (tmp_path / f"bridge-session-{bot}.json").write_text(_j.dumps({"pty": "x"}), encoding="utf-8")
        (tmp_path / f"bridge-owner-{bot}.json").write_text(_j.dumps({"open_id": oid}), encoding="utf-8")
    assert w._alert_target("a") == "ou_A"
    assert w._alert_target("b") == "ou_B", "绝不能串到别的 bot 的 open_id"


def test_告警_DM失败必须如实报False而不是改投别处(tmp_path, monkeypatch):
    """告警是整套设计里【唯一面向人的出口】，它静默失败 = 干成了但没人知道。

    2026-08-30 主人拍板拆掉 webhook 退路（契约反转）：以前 DM 失败要退回群喇叭，
    现在**不许改投任何地方**。理由是当天亲眼见到的——兜底给失败开了条特殊通道，
    让「没送到」长得像「送到了」：那个群机器人 2026-07 被加了关键词校验，748 次全被拒，
    洪水时医生朝它喊「需人工」，主人 42 分钟一无所知。
    发不到主人自己会察觉（bot 不吭声就是信号）。所以这里锁死：DM 失败 → 如实 False。"""
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    monkeypatch.setattr(w, "ALERTS_PATH", tmp_path / "a.json")
    monkeypatch.setattr(w, "_alert_target", lambda b: None)
    monkeypatch.setattr(w.subprocess, "run",
                        lambda *a, **k: type("R", (), {"returncode": 1, "stderr": "没有可发目标", "stdout": ""})())
    assert w.notify("botx", "handed", "换号成功") is False, "DM 发不出就必须如实报 False"
    assert not hasattr(w, "notify_webhook"), "webhook 通道已拍板拆除·不许复活"
    assert not hasattr(w, "_webhook_url"), "webhook URL 解析已随之退休"


def test_换号配额_不因告警送达与否而改变():
    """🩸 tb25-link16 2026-08-20 的反论，采纳并锁死：
    「告警没送达」和「切没切」是两件独立的事 —— 一次真发生的换号，**不管主人听没听见，
    它都真的消耗了一个号、真的动了一个会话**，所以必须计入 24h 配额。

    若改成「通知成功才计数」，就会长出**和刚修完的告警自噬一模一样的结构**：
      告警链路越坏 → 越多换号不计数 → 越能无限切
      = **故障把自己的刹车也一起关掉了。**

    这条守的是【顺序】：`_record_failover()` 必须在 `notify(handed)` **之前**、且不受其返回值影响。
    配额属于「动作」那一侧（客观事实），可信度标 ⚠️ 属于「结论」那一侧（主观判断），两者分开。"""
    src = (HERE.parent / "feishu" / "bridge_watchdog.py").read_text(encoding="utf-8")
    body = src[src.index("def failover("):]
    i_rec = body.index("_record_failover(bot_name)")
    i_notify = body.index('notify(bot_name, "handed"')
    assert i_rec < i_notify, "配额必须在发 handed 告警【之前】就记下，不能等通知成功再记"
    seg = body[i_rec:i_notify]
    assert "if " not in seg.replace(chr(10), " ")[:120], "配额记账不许被任何条件包住"


# ───── 「屏在动」的卡死必须救得了（tuf19 现场逮到的真洞 · 2026-08-20）─────

def test_屏在动但信号一直在_必须能累加到触发():
    """🩸 tuf19 现场：那只 bot 挂着每分钟一次的 scheduled task、轮询 120s
    ⇒ 每轮必进 2 条新记录 ⇒ **结构上不可能整屏 static**。
    旧判据 `if (信号在 and 整屏hash没变)` 会让计数器永远归零 ⇒ 撞了限流也永远救不了。
    **「屏死的会被救、屏在动的救不了」—— 而屏在动恰恰因为它在一遍遍白撞。**"""
    banner = "  ⎿  You've hit your weekly limit · resets Aug 21, 6pm · progress saved"
    st = {"lim_sig": None, "lim_stuck": 0}
    for r in range(w.STUCK_CONFIRM):
        text = banner + chr(10) + f"[scheduled] tick {r} 20:0{r}:00"   # 每轮都变 → 旧判据必归零
        st["lim_stuck"] = w._bump(st, "lim", w.find_pane_limit(text))
    assert st["lim_stuck"] >= w.STUCK_CONFIRM, "屏在动但横幅一直在 → 必须能累加到触发"


def test_真跑起来了_信号消失后计数器自己归零():
    """这条守的是「去掉整屏 static 之后，防误判还在不在」——
    原顾虑「它其实还在用 usage-credits 跑」由**结构**覆盖：真跑起来新输出会把横幅顶出读窗。"""
    st = {"lim_sig": None, "lim_stuck": 3}
    running = chr(10).join(f"● 正在处理第 {i} 步…" for i in range(1, 45))
    assert w.find_pane_limit(running) is None, "新输出应把横幅顶出读窗"
    assert w._bump(st, "lim", w.find_pane_limit(running)) == 0


def test_换成另一条错误_计数重新开始而不是接着累加():
    """两次【不同】的故障不能被混算成「持续同一个故障」。"""
    st = {"err_sig": None, "err_stuck": 0}
    a = w.find_pane_error("● API Error: Connection lost")
    b = w.find_pane_error("● API Error: 529 Overloaded")
    st["err_stuck"] = w._bump(st, "err", a)
    st["err_stuck"] = w._bump(st, "err", a)
    assert st["err_stuck"] == 2
    st["err_stuck"] = w._bump(st, "err", b)
    assert st["err_stuck"] == 1, "换了一条不同的错误 = 新事件，重新从 1 开始"


def test_R1和R2用的是同一套计数_别只修一个():
    """tb25-link16 提醒：R1 有同一个洞。只修 R2 会留下
    「限流能救、API 错救不了」的怪状态。这条守两边共用 `_bump`。"""
    src = (HERE.parent / "feishu" / "bridge_watchdog.py").read_text(encoding="utf-8")
    body = src[src.index("def cmd_run("):]
    assert body.count("_bump(st,") >= 2, "R1 与 R2 必须共用同一套信号计数"
    assert "and static" not in body, "整屏 static 判据必须已被彻底移除"


# ───── /handoff 的对齐版 prompt（与看门狗那版刻意相反）─────

def test_align_prompt_必须要求先汇报再停下而不是接着干():
    """主人 2026-08-21 定：`/handoff` 用于「context 快满、要开一条全新的重要线」。
    这时主人**在场**，新会话还不知道他要什么 ⇒ **自作主张接着干是最坏的行为**。
    与 `build_handoff_prompt`（看门狗半夜自动换号用·「别问我直接干」）刻意相反。"""
    pack = {"transcript": "C:/x/y.jsonl", "session_id": "y", "cwd": "E:/p",
            "at": "now", "background": {"procs": [], "files": []}}
    p = w.build_align_prompt(pack)
    for must in ("禁止一次性通读", "最后那几轮", "调研 code base", "停下来，等主人", "不要自作主张"):
        assert must in p, f"align prompt 必须包含：{must}"
    for must_not in ("不需要跟我确认", "不需要跟我对齐", "直接接着推进"):
        assert must_not not in p, f"align prompt 绝不能包含：{must_not}（那是自动换号那版的口径）"


def test_两版prompt口径必须相反():
    """守住这两版别被后人「统一」成一个 —— 它们服务的是两种相反的处境。"""
    pack = {"transcript": "t", "session_id": "s", "cwd": "c", "at": "now",
            "old_profile": "ccp", "background": {"procs": [], "files": []}}
    auto = w.build_handoff_prompt(pack, "ccp")
    align = w.build_align_prompt(pack)
    assert "不需要跟我确认" in auto and "不需要跟我确认" not in align
    assert "停下来，等主人" in align and "停下来，等主人" not in auto


def test_handoff_命令支持显式目标profile且无参数仍保持账号():
    assert w.HANDOFF_PUBLIC_MESSAGES_PER_SESSION == 20
    import feishu_bridge as fb
    assert fb._handoff_target("", "ccp", ["ccp", "cxp"]) == "ccp"
    assert fb._handoff_target(" CXP ", "ccp", ["ccp", "cxp"]) == "cxp"
    assert fb._handoff_target("cxp", "ccp", ["CCP", "CXP"]) == "cxp"
    with pytest.raises(KeyError):
        fb._handoff_target("cxpr", "ccp", ["ccp", "cxp"])
    with pytest.raises(ValueError):
        fb._handoff_target("cxp extra", "ccp", ["ccp", "cxp"])


def test_handoff_命令先快照再关旧会话并在指定时切账号():
    """/handoff 与 /close 的边界：先快照；只有显式目标才切账号；目录保留。"""
    src = (HERE.parent / "feishu" / "feishu_bridge.py").read_text(encoding="utf-8")
    i = src.index('if cmd in ("/handoff"')
    body = src[i:src.index('if cmd == "/new"', i)]
    assert "reset_account" not in body, "/handoff 不得回默认账号"
    assert "persist_account" in body and "apply_account" in body
    assert "target_profile != current_profile" in body, "无参数/同 profile 必须保持旧行为"
    assert "snapshot_handoff" in body, "必须在关会话【之前】快照交接包"
    assert body.index("snapshot_handoff") < body.index("close_session_runtime"), "快照必须在回收旧会话之前"
    assert "build_align_prompt" in body, "必须注入对齐版 prompt"
    assert "ensure_session" in body, "必须主动起新会话（不像 /close 那样懒启动）"


def test_handoff_额度闸必须先于快照持久化和关闭旧会话():
    src = (HERE.parent / "feishu" / "feishu_bridge.py").read_text(encoding="utf-8")
    i = src.index('if cmd in ("/handoff"')
    body = src[i:src.index('if cmd == "/new"', i)]
    quota = body.index("agent_quota.collect")
    assert quota < body.index("snapshot_handoff")
    assert quota < body.index("persist_handoff_pack")
    assert quota < body.index("persist_account")
    assert quota < body.index("close_session_runtime")
    assert "agent_quota.is_usable(target_row)" in body
    assert body.index("agent_quota.is_usable(target_row)") < body.index("agent_quota.pick")


def test_handoff_显式目标有额度就放行且不看自动候选开关(monkeypatch):
    target = {"profile": "cx", "runtime": "codex", "status": "ok",
              "session_percent": 12, "weekly_percent": 22, "verdict": "够用"}
    monkeypatch.setattr(q, "auto_failover_profiles", lambda: frozenset({"cxp"}))
    assert q.is_usable(target) is True
    assert q.pick([target]) is None, "cx 不应成为自动候选"


def test_quota_collect_空名单就是不查而不是退回全量(monkeypatch, tmp_path):
    specs = [
        SimpleNamespace(name="kp", runtime="kimi", home_path=tmp_path / "kp", label=""),
        SimpleNamespace(name="kp2", runtime="kimi", home_path=tmp_path / "kp2", label=""),
    ]
    for spec in specs:
        spec.home_path.mkdir()
    monkeypatch.setattr(q.agent_runtime, "profile_specs", lambda: specs)
    assert q.collect([]) == []
    assert [row["profile"] for row in q.collect(["kp2"])] == ["kp2"]


def test_handoff_目标满额时列可用账号并给推荐且不泄露note():
    import feishu_bridge as fb
    target = {"profile": "ccp", "runtime": "claude", "status": "ok",
              "session_percent": 100, "weekly_percent": 100, "verdict": "满",
              "note": "SECRET_TARGET_NOTE"}
    cxp = {"profile": "cxp", "runtime": "codex", "status": "ok",
           "session_percent": 9, "weekly_percent": 22, "verdict": "够用",
           "note": "SECRET_CANDIDATE_NOTE"}
    msg = fb._handoff_quota_block_message("ccp", target, [cxp], cxp)
    assert "未关闭当前会话，也没有切换 profile" in msg
    assert "`cxp`（codex，5h 9% / 周 22%，够用）" in msg
    assert "推荐：`/handoff cxp`" in msg
    assert "SECRET_TARGET_NOTE" not in msg and "SECRET_CANDIDATE_NOTE" not in msg


def test_handoff_额度问不到且无自动推荐时仍列显式可选账号():
    import feishu_bridge as fb
    target = {"profile": "cxp", "runtime": "codex", "status": "unknown",
              "session_percent": None, "weekly_percent": None, "verdict": "问不到"}
    cx = {"profile": "cx", "runtime": "codex", "status": "ok",
          "session_percent": 10, "weekly_percent": 20, "verdict": "够用"}
    msg = fb._handoff_quota_block_message("cxp", target, [cx], None)
    assert "实时额度无法确认" in msg
    assert "`cx`" in msg
    assert "仍可显式选择" in msg


def _jsonl(path, rows):
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                    encoding="utf-8")
    return path


def test_handoff有界上下文_三平台只取公开对话且不带推理工具或developer():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        claude = _jsonl(root / "claude.jsonl", [
            {"type": "user", "message": {"content": [{"type": "text", "text": "CLAUDE_USER"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "CLAUDE_TOOL_SECRET"}]}},
            {"type": "assistant", "message": {"content": [
                {"type": "thinking", "thinking": "CLAUDE_THOUGHT_SECRET"},
                {"type": "text", "text": "CLAUDE_ANSWER"},
            ]}},
        ])
        codex = _jsonl(root / "codex.jsonl", [
            {"type": "response_item", "payload": {"type": "message", "role": "developer",
                                                       "content": [{"type": "input_text", "text": "CODEX_DEV_SECRET"}]}},
            {"type": "response_item", "payload": {"type": "reasoning", "summary": ["CODEX_REASON_SECRET"]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                       "content": [{"type": "input_text", "text": "CODEX_USER"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                       "content": [{"type": "output_text", "text": "CODEX_ANSWER"}]}},
        ])
        kimi = _jsonl(root / "kimi.jsonl", [
            {"type": "turn.prompt", "agentId": "main", "input": [{"type": "text", "text": "KIMI_USER"}]},
            {"type": "context.append_loop_event", "agentId": "main", "event": {
                "type": "content.part", "part": {"type": "think", "think": "KIMI_THOUGHT_SECRET"}}},
            {"type": "context.append_loop_event", "agentId": "child", "event": {
                "type": "content.part", "part": {"type": "text", "text": "KIMI_CHILD_SECRET"}}},
            {"type": "context.append_loop_event", "agentId": "main", "event": {
                "type": "content.part", "part": {"type": "text", "text": "KIMI_ANSWER"}}},
        ])
        text, sessions = w.render_handoff_context([
            {"transcript": str(claude), "runtime": "claude", "profile": "ccp", "session_id": "c"},
            {"transcript": str(codex), "runtime": "codex", "profile": "cxp", "session_id": "x"},
            {"transcript": str(kimi), "runtime": "kimi", "profile": "kp", "session_id": "k"},
        ])
    for public in ("CLAUDE_USER", "CLAUDE_ANSWER", "CODEX_USER", "CODEX_ANSWER", "KIMI_USER", "KIMI_ANSWER"):
        assert public in text
    for private in ("CLAUDE_TOOL_SECRET", "CLAUDE_THOUGHT_SECRET", "CODEX_DEV_SECRET",
                    "CODEX_REASON_SECRET", "KIMI_THOUGHT_SECRET", "KIMI_CHILD_SECRET"):
        assert private not in text
    assert len(sessions) == 3


def test_handoff有界上下文_每个session最近20条且祖先最多三个():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        chain = []
        for session in range(4):
            path = _jsonl(root / f"s{session}.jsonl", [
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": f"S{session}_M{i}"}]}}
                for i in range(25)
            ])
            chain.append({"transcript": str(path), "runtime": "codex", "profile": "cxp",
                          "session_id": f"s{session}"})
        text, sessions = w.render_handoff_context(chain)
    assert len(sessions) == 3
    assert all(row["included_messages"] == 20 for row in sessions)
    assert "S0_M4" not in text and "S0_M5" in text
    assert "S2_M24" in text and "S3_M24" not in text


def test_handoff祖先链_当前session在前且只继承同一workspace链():
    pack = {"transcript": "current.jsonl", "session_id": "current", "old_profile": "cxp", "at": "now"}
    rec = {"workspace_id": "ws-new", "handoff_chain_workspace_id": "ws-new", "handoff_chain": [
        {"transcript": "parent.jsonl", "session_id": "parent", "runtime": "claude", "profile": "ccp"},
        {"transcript": "grand.jsonl", "session_id": "grand", "runtime": "codex", "profile": "cxp"},
        {"transcript": "too-old.jsonl", "session_id": "old", "runtime": "claude", "profile": "ccp"},
    ]}
    chain = w._handoff_chain(rec, pack)
    assert [row["session_id"] for row in chain] == ["current", "parent", "grand"]
    rec["handoff_chain_workspace_id"] = "stale-workspace"
    assert [row["session_id"] for row in w._handoff_chain(rec, pack)] == ["current"]


def test_codex_handoff只认当前bot绑定的精确thread(monkeypatch):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        home = root / "cxp"
        rollout = home / "sessions" / "2026" / "09" / "27" / "rollout-x-thread-1.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text("{}\n", encoding="utf-8")
        (root / "bridge-codex-app-ready-bot.json").write_text(json.dumps({
            "thread_id": "thread-1", "profile": "cxp", "cwd": str(root / "repo"),
        }), encoding="utf-8")
        monkeypatch.setattr(w, "STATE_DIR", root)
        monkeypatch.setattr(w.agent_runtime, "profile_spec",
                            lambda name: SimpleNamespace(name=name, runtime="codex", home_path=home))
        w._ROLLOUT_CACHE.clear()
        source = w.codex_handoff_source("bot", "cxp", root / "repo")
        assert source == {"transcript": str(rollout), "session_id": "thread-1",
                          "transcript_runtime": "codex"}
        with pytest.raises(ValueError, match="不一致"):
            w.codex_handoff_source("bot", "cx", root / "repo")


def test_claude_handoff必须先拿到当前session精确transcript(monkeypatch):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        transcript = _jsonl(root / "exact-session.jsonl", [
            {"type": "user", "message": {"content": "hello"}},
        ])
        rec = {
            "profile": "ccp", "jsonl": str(transcript), "cwd": str(root),
            "workspace_id": "ws", "pty": None,
        }
        monkeypatch.setattr(w, "STATE_DIR", root)
        monkeypatch.setattr(w, "session_record", lambda _bot: dict(rec))
        monkeypatch.setattr(w, "scan_background", lambda _cwd: {"procs": [], "files": []})
        monkeypatch.setattr(w.agent_runtime, "profile_spec",
                            lambda _profile: SimpleNamespace(runtime="claude"))
        pack = w.snapshot_handoff("bot", "主人手动 /handoff")
        assert pack["transcript"] == str(transcript)
        assert pack["session_id"] == "exact-session"
        assert pack["transcript_runtime"] == "claude"
        rec["jsonl"] = str(root / "missing.jsonl")
        with pytest.raises(ValueError, match="精确 transcript"):
            w.snapshot_handoff("bot", "主人手动 /handoff")


def test_r2_第三态_屏命中但额度问不到_必须告警而不是静默():
    """🩸 tuf19-link16 2026-08-21 发现：账号那一路有第三种结果 —— **「问不到」**
    （实测 ccp2：额度查询接口自己被 429 限流），**不是「没满」，是答不上来**。
    旧代码把它和「没满」并成一档 ⇒ 屏上明明写着撞限流，整套**什么都不做也不告警**。
    ⇒ 判据的一路哑了、整体就沉默 —— 与「屏在动就永远救不了」同族：不报错、看着正常、什么都没发生。"""
    满   = {"verdict": "满", "weekly_percent": 100}
    问不到 = {"verdict": "问不到", "weekly_percent": None}
    够用 = {"verdict": "够用", "weekly_percent": 13}

    ok, why, unc = w.is_limited(限流屏, 满)
    assert (ok, unc) == (True, False), "两把尺子同向 → 换号"

    ok, why, unc = w.is_limited(限流屏, 问不到)
    assert ok is False and unc is True, "屏命中但额度问不到 → 不换号，但必须标成【说不准】"
    assert "问不到" in why and "历史残留" not in why, "理由不能再说成『历史残留文字』——那个解释在这一档是错的"

    ok, why, unc = w.is_limited(限流屏, None)
    assert ok is False and unc is True, "压根查不到该 profile 也算【说不准】"

    ok, why, unc = w.is_limited(限流屏, 够用)
    assert (ok, unc) == (False, False), "账号确实够用 → 才是真的历史残留文字"
    assert "历史残留" in why


def test_说不准必须走告警而不是被忽略():
    """守住「说不准」这一档在循环里真的会发 DM —— 不是只在判据里标了个位就完事。"""
    src = (HERE.parent / "feishu" / "bridge_watchdog.py").read_text(encoding="utf-8")
    body = src[src.index("def cmd_run("):]
    i = body.index("uncertain and bot_name")
    seg = body[i:i + 400]
    assert "notify(" in seg, "「说不准」必须发告警，绝不能静默跳过"
    assert "failover" not in seg, "「说不准」绝不能触发换号（不知道切到哪安全）"

# ─────────── R5 · Codex 回合被服务端掐断（2026-08-25 tb24-voiceover 静默 17 小时那次）───────────
#
# 现场：Codex 已经把答复写完，紧接着的续跑请求被 OpenAI 判成 invalid_prompt，
# 这一轮以 task_complete{error, last_agent_message: null} 收尾 ⇒ 桥没有 final 可回传（主人零通知）、
# 自主推进的 loop 就地断掉（没有任何东西会再踢它）。R1 只认 "API Error:"、R2 只认限流横幅，都不认它。

import json as _json


def _rollout(*events):
    """拼一段假 rollout：每个 event 是 (类型, 额外字段)。真文件里键的空格风格不统一，这里故意两种都掺。"""
    out = []
    for i, (typ, extra) in enumerate(events):
        payload = {"type": typ, "turn_id": f"turn-{i}", **extra}
        line = _json.dumps({"timestamp": f"2026-08-25T07:5{i}:00.000Z",
                            "type": "event_msg", "payload": payload}, ensure_ascii=False)
        out.append(line if i % 2 else line.replace('", "', '","'))
    return "\n".join(out)


_POLICY_ERR = {"error": {"message":
               "Invalid prompt: your prompt was flagged as potentially violating our usage policy. "
               "Please try again with a different prompt: "
               "https://platform.openai.com/docs/guides/reasoning#advice-on-prompting"},
               "last_agent_message": None}


def test_r5_认得出被安全分类器掐断的回合():
    dead = w.find_dead_turn(_rollout(("task_started", {}), ("task_complete", _POLICY_ERR)))
    assert dead is not None, "这正是看门狗当天全程 0 动作的那个洞"
    assert dead["policy"] is True
    assert "flagged as potentially violating" in dead["error"]


def test_r5_防抢跑_新回合已经起来了就绝不动手():
    """比 R1 的 retry 标记更硬：后面出现更新的 task_started = 它已经在跑，注入只会打断它。"""
    屏 = _rollout(("task_started", {}), ("task_complete", _POLICY_ERR), ("task_started", {}))
    assert w.find_dead_turn(屏) is None


def test_r5_主人自己按了中断不算故障():
    assert w.find_dead_turn(_rollout(("task_started", {}), ("turn_aborted", {}))) is None


def test_r5_正常收尾不算():
    好 = {"error": None, "last_agent_message": "干完了"}
    assert w.find_dead_turn(_rollout(("task_started", {}), ("task_complete", 好))) is None


def test_r5_限流是R2的活_绝不抢():
    """限流有双源判定 + 换号一整套（R2）。R5 抢过来只会白注一句「继续」，还把 R2 的计数打乱。"""
    限流 = {"error": {"message": "You've hit your weekly limit · resets Aug 27, 6pm"}}
    assert w.find_dead_turn(_rollout(("task_started", {}), ("task_complete", 限流))) is None


def test_r5_防误判_正文原样贴了这句话也不算():
    """**这就是 R5 不读屏的全部理由。**

    这个错的屏幕文本是一句大白话，正文可以原样出现 —— 写下这条规则的当天，
    主人就把这句话原文贴进了另一个 bot 的会话里。判据只认 Codex 自己写的
    task_complete.error 结构化字段，所以正文里出现多少次都伪造不出来。
    （这里故意让假正文把 task_complete 这个词也一起贴进去，把预筛那一层也压上。）"""
    正文 = _json.dumps({"timestamp": "2026-08-26T00:00:00.000Z", "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text",
                        "text": "帮我查一下：task_complete 里报 Invalid prompt: your prompt was flagged "
                                "as potentially violating our usage policy 是什么原因？"}]}},
                       ensure_ascii=False)
    好 = _rollout(("task_started", {}), ("task_complete", {"last_agent_message": "查完了"}))
    assert w.find_dead_turn(好 + "\n" + 正文) is None


def test_r5_防自激_注入文本本身不能命中任何判据():
    """和 R1 同款闸：注进去的话如果自己命中判据，下一轮读回来就是无限循环。"""
    assert w.find_pane_error(w.POLICY_NUDGE_TEXT) is None
    assert w._POLICY_RE.search(w.POLICY_NUDGE_TEXT) is None
    assert w._LIMIT_RE.search(w.POLICY_NUDGE_TEXT) is None


def test_r5_认不出thread就明说认不出_而不是当没事(monkeypatch):
    """「尺子坏了但输出正常」是本仓最常见的故障形状 —— 认不出 thread 必须能被看见（进心跳行）。"""
    monkeypatch.setattr(w, "_is_codex", lambda _b: True)
    monkeypatch.setattr(w, "codex_thread_id", lambda _b: None)
    assert w.codex_dead_turn("某个codex bot", {}) == (None, None), "读不到最后回合事件，必须明确返回未知"

    src = (HERE.parent / "feishu" / "bridge_watchdog.py").read_text(encoding="utf-8")
    body = src[src.index("def cmd_run("):]
    assert "r5_blind" in body and "R5 覆盖" in body, "认不出的数量必须打进心跳行，别只在函数里返回就完事"


def test_r5_尾巴读不到回合事件就算认不出_而不是报一切正常(monkeypatch):
    """单个回合的输出撑爆 ROLLOUT_TAIL_BYTES 时，尾巴里可能一条回合事件都没有。
    这时这把尺子**对它没有读数** —— 必须算「认不出」进心跳账，绝不能返回「一切正常」。"""
    monkeypatch.setattr(w, "_is_codex", lambda _b: True)
    monkeypatch.setattr(w, "codex_thread_id", lambda _b: "t-1")
    monkeypatch.setattr(w, "codex_rollout_tail", lambda *a, **k: '{"payload": {"type": "reasoning"}}')
    assert w.codex_dead_turn("某bot", {}) == (None, None)


def test_r5_端到端_跑一轮真循环_确认真的会注入并告警(monkeypatch, tmp_path):
    """把 cmd_run 的**真循环**跑一轮（靠 time.sleep 抛异常收尾），面板 I/O 与网络全部打桩。

    单测判据全绿 ≠ 接线是通的 —— 本仓最贵的一课就是「尺子对、但那根线早断了」
    （xhs 那版看门狗 bot 名恒为 None，照常报警、只是标注一直是错的，烂了两个月）。
    所以这里守的是**从判据到动手**这一整条：读到掐断 → 注 POLICY_NUDGE_TEXT → 发 policy_nudged。"""
    class _一轮就够(Exception):
        pass

    注了, 喊了 = [], []
    monkeypatch.setattr(w, 'STATE_DIR', tmp_path)
    import network_route
    monkeypatch.setattr(network_route, "ensure_agent_proxy", lambda **kw: {"status": "unmanaged"})
    monkeypatch.setattr(w, "revive_dead_bridges", lambda: 0)
    monkeypatch.setattr(w, "scan_topology", lambda: ({"pty-1": "ws-voiceover"}, ["pty-1"]))
    monkeypatch.setattr(w, "read_pane", lambda *a, **k: "• Ran node scripts/audit.mjs\n› Ask Codex to do anything\n\nstatus")
    monkeypatch.setattr(w, 'session_record', lambda *a: {'workspace_id': 'ws-voiceover', 'pty': 'pty-1'})
    monkeypatch.setattr(w.bridge_activity, 'read_activity', lambda *a: {'state': 'idle'})
    monkeypatch.setattr(w, "live_bot_by_pty", lambda: {"pty-1": "假codex-bot"})
    monkeypatch.setattr(w, "_iter_bots", lambda: [{"name": "假codex-bot"}])
    monkeypatch.setattr(w, "_profile_of", lambda *a, **k: "cxp")
    monkeypatch.setattr(w, "at_picker", lambda *a, **k: False)
    monkeypatch.setattr(w, "bridge_alive", lambda: True)
    monkeypatch.setattr(w, "_heartbeat_write", lambda *a, **k: None)
    monkeypatch.setattr(q, "collect", lambda *a, **k: [])
    monkeypatch.setattr(w, "_is_codex", lambda _b: True)
    monkeypatch.setattr(w, "codex_dead_turn", lambda *a, **k: (
        {"turn": "turn-掐断", "error": "Connection failed: error sending request", "policy": False},
        {'type': 'task_complete', '_thread_id': 'thread', 'turn_id': 'turn-掐断',
         'error': {'message': 'Connection failed: error sending request'}}))
    monkeypatch.setattr(w, 'codex_thread_id', lambda *a, **kw: 'thread')
    monkeypatch.setattr(w, "nudge_pane", lambda pty, text=None: 注了.append((pty, text)) or True)
    monkeypatch.setattr(w, "notify", lambda bot, kind, text, **kw: 喊了.append((bot, kind)) or True)

    def _炸(_s):
        raise _一轮就够
    monkeypatch.setattr(w.time, "sleep", _炸)

    with pytest.raises(_一轮就够):
        w.cmd_run(auto=False)

    assert 注了 == [("pty-1", w.POLICY_NUDGE_TEXT)], f"应当往面板注 R5 那句，实际 {注了}"
    assert ("假codex-bot", "policy_nudged") in 喊了, f"必须发 DM，绝不静默地救；实际 {喊了}"


def test_r5_只在回合收尾时动手_结构上不会打断正在跑的活(monkeypatch, tmp_path):
    """Assert behavior, not the spelling/order of the loop's implementation."""
    monkeypatch.setattr(w, 'STATE_DIR', tmp_path)
    def forbidden(*a, **kw):
        raise AssertionError('active turn must not be interrupted')
    monkeypatch.setattr(w, 'nudge_pane', forbidden)
    monkeypatch.setattr(w, 'recover_failed_session', forbidden)
    assert not w.handle_failed_turn({'name': 'bot'}, None, {'_thread_id': 'thread', 'type': 'task_started'})


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


# ─────────── R6 · 水位书签损坏（2026-08-30 洪水事故的读取方）───────────
# 事故形状：断电 → NTFS 把没落盘的 HWM 书签还成全 NUL → load_hwm 旧实现回 0（=一条没发过）
# → drainer 重放 800MB 历史 → 医生每 97 秒重启它一次 → 42 分钟 3667 条轰炸。
# 修复后 load_hwm 改 fail-closed 并追加一行损坏日志，但那条日志【只有写入方、没有读取方】
# —— 又一个静默的留痕。R6 就是补上的那个读取方。

def _write_corrupt_log(tmp_path, bot, n):
    p = tmp_path / f"bridge-hwm-corrupt-{bot}.log"
    p.write_text("".join(f"17880600{i:02d} HWM 损坏 → fail-closed 退到 outbox 末尾 {i}\n"
                         for i in range(n)), encoding="utf-8")
    return p


def test_R6_没有损坏日志时什么都不报(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    assert w.hwm_corrupt_unseen("botx", 0) == (0, "")


def test_R6_首次发现要报出全部条数和最后一条(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    _write_corrupt_log(tmp_path, "botx", 3)
    n, last = w.hwm_corrupt_unseen("botx", 0)
    assert n == 3
    assert "fail-closed" in last and last.endswith("2"), "要给出最近的那一条"


def test_R6_报过就不再重复报(tmp_path, monkeypatch):
    """日志是 append-only、永远不会变短 —— 不记 seen 就会每 30 分钟重报一次，直到主人烦死。"""
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    _write_corrupt_log(tmp_path, "botx", 3)
    assert w.hwm_corrupt_unseen("botx", 3) == (0, "")


def test_R6_只报新增的那几条(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    _write_corrupt_log(tmp_path, "botx", 5)
    n, _ = w.hwm_corrupt_unseen("botx", 3)
    assert n == 2, "报过 3 条、现在 5 条 → 只该报新增的 2 条"


def test_R6_日志坏掉或读不了也绝不抛(tmp_path, monkeypatch):
    """巡检里的任何一步抛异常都会掐掉整轮看护 —— 这是本仓反复踩过的形状。"""
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    p = tmp_path / "bridge-hwm-corrupt-botx.log"
    p.write_bytes(bytes([0, 255, 254]) + "半个字".encode("utf-8")[:4] + b"!")  # 二进制垃圾 + 截断的多字节
    assert w.hwm_corrupt_unseen("botx", 0)[0] >= 0        # 不抛就算过
    monkeypatch.setattr(w, "STATE_DIR", tmp_path / "根本不存在")
    assert w.hwm_corrupt_unseen("botx", 0) == (0, "")


def test_R6_归入状态类告警_走冷却不刷屏():
    """损坏日志不会自己消失，若当成动作类必发，就会每轮都发一条。"""
    assert "hwm_corrupt" in w._STATEFUL_KINDS


def test_R6_已接进巡检主循环():
    """反向闸：判据函数写好了却没挂进 cmd_run，就还是个没人看的日志（正是它要治的病）。"""
    import inspect
    src = inspect.getsource(w.cmd_run)
    assert "hwm_corrupt_unseen" in src, "R6 必须真的在每轮巡检里被调用"
    assert "_alerts_save" in src, "seen 水位必须落盘，否则重启后重复报"


# ─────────── 陈旧检测 · 全部常驻进程（2026-08-30 · tuf19-link16 报的两层盲区）───────────
# 第一层：_running_stale() 只查看门狗自己 → 桥 / codex worker / cron 天生看不见。
# 第二层（更值钱）：「该盯哪几类」这份清单本身也会漏 —— tuf19 的点名表打印了 cron，
#   写建议时却把它漏了。所以实现【不许】维护类型清单，必须从进程实际在跑的脚本反推。

def _proc(pid, started, cmd):
    return (pid, started, cmd)


def test_陈旧_从进程实际在跑的脚本反推(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "HERE", tmp_path)
    (tmp_path / "feishu_bridge.py").write_text("# x", encoding="utf-8")
    procs = [_proc(1, 100.0, f"python {tmp_path}/feishu_bridge.py --bot botA")]
    rows = w.stale_processes(procs=procs, mtime_of=lambda e: 200.0)   # 源码比进程新
    assert len(rows) == 1 and rows[0]["script"] == "feishu_bridge.py"
    assert rows[0]["bot"] == "botA"


def test_陈旧_进程比源码新就不报(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "HERE", tmp_path)
    (tmp_path / "feishu_bridge.py").write_text("# x", encoding="utf-8")
    procs = [_proc(1, 300.0, f"python {tmp_path}/feishu_bridge.py")]
    assert w.stale_processes(procs=procs, mtime_of=lambda e: 200.0) == []


def test_陈旧_没见过的脚本类型也能被覆盖(tmp_path, monkeypatch):
    """核心：第五类常驻进程出现时【不需要有人回来加一行】。
    2026-08-30 就是栽在这 —— 硬编码清单里没有 cron，于是没人发现它在跑旧代码。"""
    monkeypatch.setattr(w, "HERE", tmp_path)
    (tmp_path / "某个还没发明的常驻件.py").write_text("# x", encoding="utf-8")
    procs = [_proc(9, 100.0, f"python {tmp_path}/某个还没发明的常驻件.py --bot botZ")]
    rows = w.stale_processes(procs=procs, mtime_of=lambda e: 200.0)
    assert len(rows) == 1, "从进程反推 ⇒ 新类型天然被覆盖，不该依赖任何预置清单"


def test_陈旧_不许再出现硬编码的类型清单():
    """反向闸：谁把实现改回「列几类 + 各自源码集」，这条必须先红。
    那正是 tuf19 亲手示范会漏的那一层 —— 漏的不是检测，是清单。"""
    import inspect
    src = inspect.getsource(w.stale_processes) + inspect.getsource(w._entry_script)
    assert "_STALE_GROUPS" not in src, "类型清单会腐坏，实现必须从进程反推"
    assert not hasattr(w, "_STALE_GROUPS")


def test_陈旧_只认模块级import_懒加载不算(tmp_path, monkeypatch):
    """feishu_bridge 的 /handoff 路径里有一句函数内 `import bridge_watchdog`。
    若把它也算依赖，每改一次看门狗就会把 16 只桥全标成「旧」——
    天天喊狼来了的尺子最后一定被人无视（今天已经修过一条这样的测试）。"""
    monkeypatch.setattr(w, "HERE", tmp_path)
    entry = tmp_path / "feishu_bridge.py"
    entry.write_text("import bridge_outbox\n\ndef f():\n    import bridge_watchdog\n", encoding="utf-8")
    (tmp_path / "bridge_outbox.py").write_text("# dep", encoding="utf-8")
    lazy = tmp_path / "bridge_watchdog.py"
    lazy.write_text("# lazy", encoding="utf-8")
    os.utime(tmp_path / "bridge_outbox.py", (100, 100))
    os.utime(entry, (100, 100))
    os.utime(lazy, (9_999_999_999, 9_999_999_999))     # 懒加载的那个「刚改过」
    assert w._entry_mtime(entry.resolve()) == 100, "只有模块级 import 才算依赖"


def test_陈旧_外部脚本不管_读不到启动时间不误报(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "HERE", tmp_path)
    procs = [_proc(1, 100.0, r"python C:\别的项目\whatever.py")]
    assert w.stale_processes(procs=procs, mtime_of=lambda e: 200.0) == [], "非本仓脚本不该被点名"
    assert w._python_procs.__doc__ and "不等于" in w._python_procs.__doc__, \
        "查不到进程 ≠ 没陈旧，这个语义必须写在文档里别被后人当成『全新』"


def test_陈旧_报出它现在管着什么(tmp_path, monkeypatch):
    """tuf19 的第二点：同样是旧字节码，手上有没有活决定后果完全不同
    （他那台旧 cron 无害；tb24 那台手上有 00:00/00:05 两条巡航）。"""
    monkeypatch.setattr(w, "HERE", tmp_path)
    (tmp_path / "feishu_bridge.py").write_text("# x", encoding="utf-8")
    procs = [_proc(1, 100.0, f"python {tmp_path}/feishu_bridge.py --bot tb24-voiceover")]
    assert w.stale_processes(procs=procs, mtime_of=lambda e: 200.0)[0]["holds"] == "tb24-voiceover"


def test_陈旧_任何一步抛异常都不许掐掉巡检(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "HERE", tmp_path)
    (tmp_path / "feishu_bridge.py").write_text("# x", encoding="utf-8")
    procs = [_proc(1, 100.0, f"python {tmp_path}/feishu_bridge.py")]
    def boom(_e): raise RuntimeError("mtime 读不了")
    try:
        w.stale_processes(procs=procs, mtime_of=boom)
    except RuntimeError:
        pytest.fail("stale_processes 绝不能抛 —— 它跑在巡检主循环里")


def test_陈旧_已接进status():
    """反向闸：写好了却没接进 status，就还是没人看（正是它要治的病）。"""
    import inspect
    assert "stale_processes()" in inspect.getsource(w.cmd_status)


def test_holds_必须套roster过滤_别机的定时器不算本机的活(monkeypatch):
    """🩸 2026-08-31 tuf19-link16 报的失真：他那台 status 显示
    「bridge_cron.py 管着 2 条已启用定时器（最近：tennis-post-daily）」——
    但那两条是 tb24 的，在他那标 ●别机、根本不会触发。

    根因：cron-jobs/ 是多机共读的一份目录，守护进程【只真触发本机名册里的 bot】
    （bridge_cron.py:322 的 roster 过滤），而 _holds 直接用了没过滤的 load_jobs()。
    这一栏存在的全部意义是「让人一眼判出要不要现在动手」，把别机的活算进来恰好把判断带偏
    ——看着有活、其实空手。
    """
    import bridge_cron
    jobs = [{"bot": "别机的bot", "name": "别机任务", "enabled": True},
            {"bot": "本机的bot", "name": "本机任务", "enabled": True},
            {"bot": "本机的bot", "name": "停用的", "enabled": False}]
    monkeypatch.setattr(bridge_cron, "load_jobs", lambda: jobs)
    monkeypatch.setattr(bridge_cron, "_roster_bots", lambda: {"本机的bot"})
    got = w._holds("bridge_cron.py", "python bridge_cron.py run")
    assert got.startswith("1 条"), f"只该算本机那 1 条，实际：{got}"
    assert "本机任务" in got and "别机任务" not in got


def test_holds_roster取不到时不误伤(monkeypatch):
    """名册读不出来（新机器/文件损坏）→ 宁可多报也别把本机的活漏掉。"""
    import bridge_cron
    monkeypatch.setattr(bridge_cron, "load_jobs",
                        lambda: [{"bot": "x", "name": "任务", "enabled": True}])
    monkeypatch.setattr(bridge_cron, "_roster_bots", lambda: set())
    assert w._holds("bridge_cron.py", "python bridge_cron.py run").startswith("1 条")


# ─────────────────────── R4 · 单只 bot 的桥意外退出 → 单独重启 ───────────────────────

def _revive_env(monkeypatch, tmp_path, states, running=()):
    import bridge_control as bc
    for pid, (bot, state) in enumerate(states, start=1000):
        (tmp_path / f"bridge-control-{pid}.json").write_text(
            f'{{"contract": "{bc.CONTRACT}", "pid": {pid}, "bot": "{bot}", "state": "{state}", "at": {pid}}}',
            encoding="utf-8")
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    monkeypatch.setattr(w, "ALERTS_PATH", tmp_path / "alerts.json")
    monkeypatch.setattr(w, "_iter_bots", lambda: [{"name": b} for b in ("crashed", "stopped", "alive", "never")])
    monkeypatch.setattr(w.bridge_process, "query_processes", lambda: [{"ProcessId": 1}])
    monkeypatch.setattr(w.bridge_process, "select_pids", lambda rows, script, bot: ["1"] if bot in running else [])
    started, told = [], []
    monkeypatch.setattr(w.subprocess, "run", lambda cmd, **kw: started.append(cmd[-1]))
    monkeypatch.setattr(w, "notify", lambda bot, kind, text, **kw: told.append((bot, text)) or True)
    return started, told


def test_r4_只重启意外退出的bot_不碰stop停的和从没跑过的(monkeypatch, tmp_path):
    started, told = _revive_env(monkeypatch, tmp_path,
                                [("crashed", "failed"), ("stopped", "stopped"), ("alive", "ready")],
                                running=("alive",))
    assert w.revive_dead_bridges() == 1
    assert started == ["crashed"]
    assert len(told) == 1 and "已自动重启" in told[0][1]


def test_r4_冷却内不重复重启_连续起不来就停手只说一次(monkeypatch, tmp_path):
    started, told = _revive_env(monkeypatch, tmp_path, [("crashed", "failed")])
    w.revive_dead_bridges()
    w.revive_dead_bridges()                        # 冷却内：不动
    assert started == ["crashed"]
    for _ in range(w.REVIVE_MAX + 2):              # 每次跳过冷却，模拟反复崩
        data = w._alerts_load()
        data["crashed:revive"]["last"] = 0
        w._alerts_save(data)
        w.revive_dead_bridges()
    assert started == ["crashed"] * w.REVIVE_MAX
    assert sum("已停止自动重启" in t for _, t in told) == 1


def test_r6_及各巡检用到fb的函数都自带惰性import():
    """历史故障：R6 每轮报 `name 'fb' is not defined`。守住：凡用 `fb.` 的函数自己 import。"""
    import ast
    tree = ast.parse(Path(w.__file__).read_text(encoding="utf-8"))
    for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        uses = any(isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "fb"
                   for n in ast.walk(fn))
        imports = any(isinstance(n, ast.Import) and any(a.asname == "fb" for a in n.names)
                      for n in ast.walk(fn))
        assert not uses or imports, f"{fn.name} 用了 fb 却没有 import feishu_bridge as fb"


def test_同一额度事故跨轮询跨告警类型也只通知一次(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "ALERTS_PATH", tmp_path / "a.json")
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    sent = []
    clock = [10000.0]
    monkeypatch.setattr(w.time, "time", lambda: clock[0])
    monkeypatch.setattr(w.subprocess, "run",
                        lambda *a, **k: sent.append(k.get("env")) or type(
                            "R", (), {"returncode": 0, "stderr": "", "stdout": ""})())
    w.notify("bot-x", "limit", "第一次发现", incident="session-a|weekly")
    clock[0] += 7200
    w.notify("bot-x", "no_target", "轮询后的重复事故", incident="session-a|weekly")
    assert len(sent) == 1
    assert w._alerts_load()["bot-x:quota_notice"]["last_notice_ok"] is True
    w.notify("bot-x", "no_target", "新的额度周期", incident="session-a|weekly-next")
    assert len(sent) == 2


def test_handoff_额度判定_仅证实满额拦截_查不到或异常不卡死():
    import feishu_bridge as fb
    ok_row = {"profile": "agy", "runtime": "agy", "status": "ok",
              "session_percent": 4, "weekly_percent": 82, "verdict": "紧张"}
    full_row = {"profile": "agy", "runtime": "agy", "status": "ok",
                "session_percent": 100, "weekly_percent": 82, "verdict": "满"}
    unknown_row = {"profile": "agy", "runtime": "agy", "status": "unknown",
                   "session_percent": None, "weekly_percent": None, "verdict": "问不到"}
    assert fb._handoff_quota_decision("agy", ok_row) == ("allow", "")
    assert fb._handoff_quota_decision("agy", full_row) == ("block_full", "")
    dec_unknown, warn_unknown = fb._handoff_quota_decision("agy", unknown_row)
    assert dec_unknown == "allow_unverified" and "agy" in warn_unknown
    dec_none, warn_none = fb._handoff_quota_decision("agy", None)
    assert dec_none == "allow_unverified" and "agy" in warn_none
    dec_err, warn_err = fb._handoff_quota_decision("agy", None, error=TimeoutError("slow"))
    assert dec_err == "allow_unverified" and "TimeoutError" in warn_err


def test_handoff_注入对齐提示词走安全终端编码且查不到额度不拦截():
    src = (HERE.parent / "feishu" / "feishu_bridge.py").read_text(encoding="utf-8")
    i = src.index('if cmd in ("/handoff"')
    body = src[i:src.index('if cmd == "/new"', i)]
    assert "_handoff_quota_decision(" in body
    assert 'quota_decision == "block_full"' in body
    assert "_prepare_tui_text(" in body
    assert body.index("build_align_prompt") < body.index("_prepare_tui_text(") < body.index("_inject")


def test_agy_usage_json_各分组匹配与非法输入兜底(tmp_path):
    (tmp_path / "antigravity-cli").mkdir()
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini 4 Neon, Orchestrator (Neon)",
                        "buckets": [
                            {"window": "weekly", "remaining_fraction": 0.2, "reset_time": "2026-12-08T06:04:30Z"},
                            {"window": "5h", "remaining_fraction": 0.9, "reset_time": "2026-12-02T21:00:27Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5",
                        "buckets": [
                            {"window": "weekly", "remaining_fraction": 0.02, "reset_time": "2026-12-08T06:04:30Z"},
                            {"window": "5h", "remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
                        ],
                    },
                ]
            },
        },
    }
    res_claude = q._parse_agy_usage(payload, active_model="Claude Opus 5.5")
    assert res_claude["status"] == "ok" and res_claude["active_group"] == "Claude and GPT models"
    assert res_claude["weekly_percent"] == 98.0 and q._verdict(res_claude) == "满"
    assert res_claude["session_reset"] == "—" and res_claude["session_reset_at"] is None
    res_gemini = q._parse_agy_usage(payload, active_model="Gemini 4 Neon (XHigh)")
    assert res_gemini["active_group"] == "Gemini Models"
    assert res_gemini["weekly_percent"] == 80.0 and res_gemini["session_percent"] == 10.0
    assert q._verdict(res_gemini) == "紧张"
    res_unknown_model = q._parse_agy_usage(payload, active_model="")
    assert res_unknown_model["active_group"] == "all-groups-max"
    assert res_unknown_model["weekly_percent"] == 98.0 and q._verdict(res_unknown_model) == "满"
    for bad in ({}, {"status": "ERROR"}, {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}}):
        parsed = q._parse_agy_usage(bad)
        assert parsed["status"] == "unknown" and q._verdict(parsed) == "问不到"


def test_handoff有界上下文_四平台还原桥转交原文且限制在state目录内(tmp_path, monkeypatch):
    state_dir = tmp_path / "_state"
    state_dir.mkdir()
    monkeypatch.setattr(w, "STATE_DIR", state_dir)

    inbox_a = state_dir / "bridge-inbox-bot-aaaa1111.txt"
    inbox_a.write_text("第一段主人真实原话\n包含多行决定", encoding="utf-8")
    inbox_b = state_dir / "bridge-inbox-bot-bbbb2222.txt"
    inbox_b.write_text("第二段合批原话", encoding="utf-8")
    inbox_legacy = state_dir / "bridge-inbox-bot-legacy3333.txt"
    inbox_legacy.write_text("旧版桥转交原话", encoding="utf-8")
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")
    non_inbox_in_state = state_dir / "bridge-session-bot.json"
    non_inbox_in_state.write_text("SESSION_SECRET", encoding="utf-8")

    ptr_a = f"[桥转交] 请先读取 UTF-8 文件 {inbox_a.as_posix()} 中的完整用户原文（15 字），按原文处理本条消息。 [飞书 from=host route=p2a]"
    ptr_batch = (
        f"[桥转交] 请先读取 UTF-8 文件 {inbox_a.as_posix()} 中的完整用户原文（15 字），按原文处理本条消息。 [飞书 from=host mid=m1]\n"
        f"[桥转交] 请先读取 UTF-8 文件 {inbox_b.as_posix()} 中的完整用户原文（7 字），按原文处理本条消息。 [飞书 from=host mid=m2]"
    )
    ptr_legacy = (
        f"[桥转交·含制表符 TAB] 已 byte-exact 存到：{inbox_legacy.as_posix()}"
        "——请 Read 它拿完整原文（约 7 字）。首行：旧版… [飞书 from=host route=p2a]"
    )
    ptr_missing = f"[桥转交] 请先读取 UTF-8 文件 {(state_dir / 'bridge-inbox-bot-missing.txt').as_posix()} 中的完整用户原文（5 字），按原文处理本条消息。"
    ptr_outside = f"[桥转交] 请先读取 UTF-8 文件 {outside_secret.as_posix()} 中的完整用户原文（5 字），按原文处理本条消息。"
    ptr_non_inbox = f"[桥转交] 请先读取 UTF-8 文件 {non_inbox_in_state.as_posix()} 中的完整用户原文（5 字），按原文处理本条消息。"

    claude = _jsonl(tmp_path / "claude.jsonl", [
        {"type": "user", "message": {"content": [{"type": "text", "text": ptr_legacy}]}},
    ])
    codex = _jsonl(tmp_path / "codex.jsonl", [
        {"type": "response_item", "payload": {"type": "message", "role": "user",
                                               "content": [{"type": "input_text", "text": ptr_batch}]}},
    ])
    kimi = _jsonl(tmp_path / "kimi.jsonl", [
        {"type": "turn.prompt", "agentId": "main", "input": [{"type": "text", "text": ptr_a}]},
    ])
    agy = _jsonl(tmp_path / "agy.jsonl", [
        {"step_index": 0, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{ptr_a}\n</USER_REQUEST>"},
        {"step_index": 1, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{ptr_missing}\n</USER_REQUEST>"},
        {"step_index": 2, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{ptr_outside}\n</USER_REQUEST>"},
        {"step_index": 3, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{ptr_non_inbox}\n</USER_REQUEST>"},
    ])

    text_1, _ = w.render_handoff_context([
        {"transcript": str(claude), "runtime": "claude", "profile": "ccp", "session_id": "c"},
        {"transcript": str(codex), "runtime": "codex", "profile": "cxp", "session_id": "x"},
        {"transcript": str(kimi), "runtime": "kimi", "profile": "kp", "session_id": "k"},
    ])
    text_2, _ = w.render_handoff_context([
        {"transcript": str(agy), "runtime": "agy", "profile": "agy", "session_id": "a"},
    ])
    assert "旧版桥转交原话" in text_1 and "[飞书 from=host route=p2a]" in text_1
    assert "第一段主人真实原话\n包含多行决定" in text_1 and "第二段合批原话" in text_1
    assert "[桥转交]" not in text_1
    assert "第一段主人真实原话\n包含多行决定" in text_2
    assert "bridge-inbox-bot-missing.txt" in text_2
    assert "TOP_SECRET_OUTSIDE" not in text_2
    assert "SESSION_SECRET" not in text_2
