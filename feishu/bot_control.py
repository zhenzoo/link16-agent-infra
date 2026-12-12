#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bot_control.py — 0 号位高层会话控制组合 CLI（查现场 / 一键换号与启停 / 任意命令链）。

复用 send_feishu_msg.py --coordination control 与本地入站账本（bridge-inbound-<bot>.jsonl），
把「串行发令 → 等待对端回执 → 失败即停 → 汇总结果」压缩进一次工具调用，消除多轮大模型往返。
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import bridge_env
import registry
import turn_delivery_guard
import zero_seat_guard

STATE_DIR = HERE / "_state"
SEND_SCRIPT = HERE / "send_feishu_msg.py"
_SEND_CTX = threading.local()

DEFAULT_CMD_TIMEOUT = 60.0
DEFAULT_NEW_TIMEOUT = 120.0
DEFAULT_HELLO_TIMEOUT = 90.0
DEFAULT_POST_DISPATCH_WAIT = 25.0
DEFAULT_VERIFY_RETRY_COLD = 1
DEFAULT_VERIFY_RETRY_WAIT = 10.0
CLOCK_SKEW_TOLERANCE_SEC = 120.0
POLL_INTERVAL = 0.4
API_CACHE_TTL = 0.8
TOKEN_CACHE_TTL = 1800.0

_API_CACHE_LOCK = threading.Lock()
_API_CACHE: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_TOKEN_CACHE: dict[str, tuple[float, str]] = {}

_ACK_PREFIXES = (
    "🔄 已收到",
)

_REFUSAL_MARKERS = (
    "已拒绝",
    "🚧",
    "⛔",
    "❌",
    "❓",
    "⏰",
    "未登记的跨 bot 控制命令",
    "无法核实",
    "没有账号别名",
)
_BUSY_MARKERS = (
    "Running command...",
    "⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏",
    "⣾", "⣽", "⣻", "⢿", "⡿", "⣟", "⣯", "⣷",
    "Working (",
    "esc to interrupt",
    "esc to cancel",
)

_LIVE_BUSY_RE = re.compile(
    r"(?:[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]|esc\s+to\s+(?:interrupt|cancel)|"
    r"ctrl\+c\s+to\s+interrupt|Working\s*\(|Running\s+command\.{2,})",
    re.IGNORECASE,
)
_FEEDBACK_BAR_RE = re.compile(
    r"(?:\[1\]\s*Good.*(?:\[2\]\s*Fine|\[0\]\s*Skip)|"
    r"How(?:'s|\s+is)\s+the\s+CLI\s+experience\s+so\s+far\?|"
    r"How\s+was\s+this\s+response\?)",
    re.IGNORECASE,
)
_TRANSIENT_NET_ERR_RE = re.compile(
    r"(?:there\s+was\s+a\s+network\s+issue\s+connecting\s+to\s+the\s+server|"
    r"tls\s+handshake\s+timeout)",
    re.IGNORECASE,
)
_BORDER_LINE_RE = re.compile(r"^[\s─━═\-=_│|]+$")
_NON_ERROR_ECHO_RE = re.compile(
    r"^(?:\s*\d+\s*[+\-│|]\s|\s*[›>❯]\s|\s*[●•]\s*(?:Ran|Explored)\b)|"
    r"\[桥转交\]|bridge-inbox-|session_work\.py",
    re.IGNORECASE,
)
_STARTUP_FAILURE_RE = re.compile(r"(?:上次启动失败|启动失败[：:])")
_FATAL_SCREEN_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "region_or_precondition",
        re.compile(
            r"(?:FAILED_PRECONDITION|User\s+location\s+is\s+not\s+supported|"
            r"location\s+is\s+not\s+supported)",
            re.IGNORECASE,
        ),
        "代理地域不受支持或服务端前置条件受阻（400 FAILED_PRECONDITION）",
    ),
    (
        "not_found",
        re.compile(
            r"(?:Requested\s+entity\s+was\s+not\s+found|model\s+not\s+found|"
            r"\bNOT_FOUND\b|\b404\s+NOT_FOUND\b|(?:status|code|http|error)\s*[:=]\s*404\b)",
            re.IGNORECASE,
        ),
        "模型或服务端接口不存在（404 NOT_FOUND）",
    ),
    (
        "auth_or_eligibility",
        re.compile(
            r"(?:Eligibility\s+check\s+failed|authentication_error|invalid_grant|"
            r"Sign\s+in\s+with\s+Google|OAuth\s+token\s+expired|not\s+logged\s+in|"
            r"\bUNAUTHENTICATED\b|401\s+Unauthorized|403\s+Forbidden|\bPERMISSION_DENIED\b)",
            re.IGNORECASE,
        ),
        "认证、登录态或资格校验失败",
    ),
    (
        "quota_or_rate_limit",
        re.compile(
            r"(?:RESOURCE_EXHAUSTED|Quota\s+exceeded|insufficient\s+quota|"
            r"rate_limit_error|Too\s+Many\s+Requests|\b429\b)",
            re.IGNORECASE,
        ),
        "额度耗尽或限流受限",
    ),
    (
        "bad_request_or_policy",
        re.compile(
            r"(?:INVALID_ARGUMENT|400\s+Bad\s+Request|policy\s+violation|"
            r"safety\s+block|context_length_exceeded|maximum\s+context\s+length)",
            re.IGNORECASE,
        ),
        "请求参数、策略或上下文超限（400）",
    ),
    (
        "startup_or_runtime_error",
        re.compile(
            r"(?:API\s+Error\b|stream\s+disconnected|ECONNREFUSED|"
            r"connection\s+refused|\bpanic:|Segmentation\s+fault|上次启动失败|启动失败[：:])",
            re.IGNORECASE,
        ),
        "启动或首调接口报错",
    ),
)


def _strip_envelope(raw_text: str) -> str:
    """Strip leading @mention / header and trailing Link16 routing stamps."""
    text = str(raw_text or "").strip()
    text = re.sub(r"\s*\[飞书_from_[^\]]+\]\s*$", "", text).strip()
    if "\n\n" in text:
        head, _, body = text.partition("\n\n")
        if "→" in head:
            text = body.strip()
    return text


def _is_error_reply(body: str) -> bool:
    stripped = (body or "").lstrip()
    if not stripped:
        return False
    return any(stripped.startswith(marker) or marker in stripped[:40] for marker in _REFUSAL_MARKERS)


def _is_ack_reply(body: str) -> bool:
    stripped = (body or "").lstrip()
    return any(stripped.startswith(prefix) for prefix in _ACK_PREFIXES)


def _extract_msg_text(msg_type: str, content_raw: str) -> str:
    if not content_raw:
        return ""
    try:
        obj = json.loads(content_raw)
    except ValueError:
        return str(content_raw)
    if msg_type == "text" and isinstance(obj, dict):
        return str(obj.get("text") or "")
    parts: list[str] = []

    def _walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("text"), str):
                parts.append(node["text"])
            if isinstance(node.get("content"), str) and node.get("tag") in ("markdown", "lark_md"):
                parts.append(node["content"])
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)

    _walk(obj)
    return "\n".join(parts)


def _cached_tenant_token(sender: str) -> str | None:
    now = time.monotonic()
    with _API_CACHE_LOCK:
        hit = _TOKEN_CACHE.get(sender)
        if hit and now - hit[0] < TOKEN_CACHE_TTL:
            return hit[1]
    try:
        import send_feishu_msg
        app_id, app_secret = send_feishu_msg._bot_creds(sender)
        token = send_feishu_msg._tenant_token(app_id, app_secret)
    except Exception:  # noqa: BLE001
        return None
    if token:
        with _API_CACHE_LOCK:
            _TOKEN_CACHE[sender] = (time.monotonic(), token)
    return token


def _tail_group_api(sender: str, chat_id: str, page_size: int = 40) -> list[dict]:
    """Read recent messages directly from Feishu group API (bypasses local bridge queue latency)."""
    if not chat_id:
        return []
    key = (sender, chat_id)
    now = time.monotonic()
    with _API_CACHE_LOCK:
        hit = _API_CACHE.get(key)
        if hit and now - hit[0] < API_CACHE_TTL:
            return hit[1]
    token = _cached_tenant_token(sender)
    if not token:
        return []
    qs = urllib.parse.urlencode({
        "container_id_type": "chat",
        "container_id": chat_id,
        "sort_type": "ByCreateTimeDesc",
        "page_size": str(page_size),
    })
    req = urllib.request.Request(
        f"https://open.feishu.cn/open-apis/im/v1/messages?{qs}",
        headers={"Authorization": f"Bearer {token}"},
    )
    rows: list[dict] = []
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("code") == 0:
            items = (data.get("data") or {}).get("items") or []
            for it in items:
                if not isinstance(it, dict):
                    continue
                ct = it.get("create_time")
                try:
                    ts = float(ct) / 1000.0 if ct is not None else 0.0
                except (TypeError, ValueError):
                    ts = 0.0
                raw = _extract_msg_text(
                    str(it.get("msg_type") or ""),
                    str((it.get("body") or {}).get("content") or ""),
                )
                rows.append({
                    "message_id": it.get("message_id"),
                    "ts": ts,
                    "raw_text": raw,
                })
    except Exception:  # noqa: BLE001
        return []
    with _API_CACHE_LOCK:
        _API_CACHE[key] = (time.monotonic(), rows)
    return rows


def _resolve_target_meta(target: str) -> dict:
    meta = {"requested": target, "canonical": target, "send_key": None, "machine": None}
    try:
        row = registry.find(target)
    except Exception:  # noqa: BLE001
        row = None
    if isinstance(row, dict):
        meta["canonical"] = row.get("name") or target
        meta["send_key"] = row.get("send_key")
        meta["machine"] = row.get("machine")
    return meta


def _extract_reply_peer(raw: str) -> str | None:
    matches = list(turn_delivery_guard.PEER_STAMP_RE.finditer(raw or ""))
    if matches:
        return matches[-1].group(1)
    return None


def _match_reply(rows: list[dict], marker: str, sent_at: float) -> dict | None:
    for row in rows:
        raw = str(row.get("raw_text") or "")
        if marker not in raw:
            continue
        ts = float(row.get("ts") or 0.0)
        if sent_at and ts and ts + CLOCK_SKEW_TOLERANCE_SEC < sent_at:
            continue
        body = _strip_envelope(raw)
        if _is_ack_reply(body):
            continue
        return {
            "reply_mid": row.get("message_id"),
            "reply_peer": _extract_reply_peer(raw),
            "ts": ts,
            "body": body,
            "raw_text": raw,
        }
    return None


def _needs_proactive(sender: str, target: str, explicit: bool) -> bool:
    if explicit:
        return True
    try:
        route = turn_delivery_guard.read_route(STATE_DIR, sender)
    except Exception:  # noqa: BLE001
        return True
    if not isinstance(route, dict):
        return True
    if not route.get("active"):
        return False
    if (route.get("kind") or "p2a") in {"p2a-ext", "a2a"}:
        return True
    peer = str(route.get("peer") or "")
    return bool(peer and peer.casefold() == target.casefold())


def _resolve_sender(bot_arg: str | None) -> str:
    sender = bot_arg or os.environ.get("FEISHU_BRIDGE_SESSION")
    if not sender:
        raise ValueError("缺少发送方 --bot，且当前环境未设置 FEISHU_BRIDGE_SESSION")
    from bot_names import local_name
    return local_name(sender)


def _tail_inbound(sender: str, max_lines: int = 80) -> list[dict]:
    path = STATE_DIR / f"bridge-inbound-{sender}.jsonl"
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines[-max_lines:]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            continue
    return rows


def _wait_reply(sender: str, request_mid: str, timeout: float, *,
                sent_at: float = 0.0, chat_id: str | None = None,
                poll_interval: float = POLL_INTERVAL) -> dict | None:
    """Wait for the peer's terminal reply_to=<request_mid> via local ledger + Feishu group API."""
    deadline = time.monotonic() + max(1.0, float(timeout))
    marker = f"reply_to={request_mid}"
    while True:
        hit = _match_reply(list(reversed(_tail_inbound(sender))), marker, sent_at)
        if hit:
            return hit
        if chat_id:
            hit = _match_reply(_tail_group_api(sender, chat_id), marker, sent_at)
            if hit:
                return hit
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_interval)


def _send_one(sender: str, target: str, text: str, *, proactive: bool = True) -> dict:
    cmd = [
        sys.executable, str(SEND_SCRIPT),
        "--bot", sender,
        "--to-agent", target,
        "--coordination", "control",
        "--text", text,
        "--json",
        "--proactive",
    ]
    emergency_reason = getattr(_SEND_CTX, "emergency_reason", "") or ""
    probe_batch_id = getattr(_SEND_CTX, "probe_batch_id", None)
    if emergency_reason:
        cmd.extend(["--emergency-probe-reason", emergency_reason])
    if probe_batch_id:
        cmd.extend(["--probe-batch-id", str(probe_batch_id)])
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    payload = {}
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
        except ValueError:
            payload = {}
    if proc.returncode != 0 or payload.get("ok") is not True or not payload.get("message_id"):
        err = payload.get("err") or proc.stderr.strip() or proc.stdout.strip() or f"exit={proc.returncode}"
        return {"ok": False, "command": text, "error": err, "send_exit": proc.returncode}
    return {
        "ok": True,
        "command": text,
        "request_mid": payload["message_id"],
        "to": payload.get("to"),
        "at": payload.get("at"),
    }


def _timeout_for(command: str, cmd_timeout: float, new_timeout: float, hello_timeout: float) -> float:
    head = command.strip().split()[0].lower() if command.strip() else ""
    if head in ("/new", "/handoff", "/交接", "/接手"):
        return new_timeout
    if not head.startswith("/"):
        return hello_timeout
    return cmd_timeout


def _blocked_result(target: str, gate: dict) -> dict:
    return {
        "ok": False,
        "blocked": True,
        "blocked_by": "zero_seat_probe_guard",
        "code": gate.get("code"),
        "retry_after_sec": int(gate.get("retry_after_sec") or 0),
        "target": target,
        "failed_step": "cooldown_gate",
        "reason": gate.get("reason") or "已受 0 号位带宽冷却门禁拦截",
        "steps": [],
        "elapsed_sec": 0.0,
    }


def _check_multi_target_burst(
    sender: str,
    targets: list[str],
    commands: list[str],
    *,
    is_verify_start: bool = False,
    emergency_reason: str = "",
) -> list[dict] | None:
    if len(targets) <= 1 or not commands:
        return None
    expanded_cmds = list(commands) * len(targets)
    gate = zero_seat_guard.check_probe_gate(
        STATE_DIR,
        sender,
        targets[0],
        expanded_cmds,
        is_verify_start=is_verify_start,
        emergency_reason=emergency_reason,
    )
    if not gate["allow"]:
        return [_blocked_result(t, gate) for t in targets]
    return None


def run_sequence(sender: str, target: str, commands: list[str], *,
                 proactive: bool = False,
                 cmd_timeout: float = DEFAULT_CMD_TIMEOUT,
                 new_timeout: float = DEFAULT_NEW_TIMEOUT,
                 hello_timeout: float = DEFAULT_HELLO_TIMEOUT,
                 wait_last_non_slash: bool = True,
                 verify_start: bool = False,
                 verify_wait: float = DEFAULT_POST_DISPATCH_WAIT,
                 emergency_reason: str = "",
                 is_verify_start: bool = False) -> dict:
    """Execute commands sequentially against one target; stop immediately on send/timeout/refusal."""
    gate = zero_seat_guard.check_probe_gate(
        STATE_DIR,
        sender,
        target,
        commands,
        is_verify_start=is_verify_start,
        emergency_reason=emergency_reason,
    )
    if not gate["allow"]:
        return _blocked_result(target, gate)
    batch_id = (
        zero_seat_guard.create_probe_batch(STATE_DIR, sender, target, commands)
        if zero_seat_guard.is_zero_seat(sender)
        else ""
    )
    steps = []
    started = time.time()
    sent_unwaited_task = False
    prev_emergency = getattr(_SEND_CTX, "emergency_reason", "")
    prev_batch = getattr(_SEND_CTX, "probe_batch_id", None)
    _SEND_CTX.emergency_reason = emergency_reason
    _SEND_CTX.probe_batch_id = batch_id or None
    try:
        for idx, text in enumerate(commands):
            is_last = idx == len(commands) - 1
            is_slash = text.lstrip().startswith("/")
            t0 = time.time()
            sent = _send_one(sender, target, text, proactive=proactive)
            if not sent["ok"]:
                steps.append({**sent, "status": "send_failed", "elapsed_sec": round(time.time() - t0, 2)})
                return {"ok": False, "target": target, "failed_step": text, "reason": sent["error"],
                        "steps": steps, "elapsed_sec": round(time.time() - started, 2)}
            if zero_seat_guard.is_zero_seat(sender):
                if is_slash:
                    zero_seat_guard.record_control_event(
                        STATE_DIR, sender, target, text,
                        message_id=sent.get("request_mid"), batch_id=batch_id or None,
                    )
                else:
                    zero_seat_guard.record_dispatch(
                        STATE_DIR, sender, target, message_id=sent.get("request_mid"),
                    )
            if not is_slash and is_last and not wait_last_non_slash:
                steps.append({**sent, "status": "sent_no_wait", "elapsed_sec": round(time.time() - t0, 2)})
                sent_unwaited_task = True
                continue
            timeout = _timeout_for(text, cmd_timeout, new_timeout, hello_timeout)
            reply = _wait_reply(sender, sent["request_mid"], timeout, sent_at=t0, chat_id=sent.get("to"))
            elapsed = round(time.time() - t0, 2)
            if not reply:
                steps.append({**sent, "status": "timeout", "timeout_sec": timeout, "elapsed_sec": elapsed})
                return {"ok": False, "target": target, "failed_step": text,
                        "reason": f"等待回执超时（{int(timeout)}s，request_mid={sent['request_mid']}）",
                        "steps": steps,
                        "elapsed_sec": round(time.time() - started, 2)}
            failed = is_slash and _is_error_reply(reply["body"])
            step = {
                **sent,
                "status": "rejected" if failed else "ok",
                "reply_mid": reply["reply_mid"],
                "reply_peer": reply.get("reply_peer"),
                "reply": reply["body"],
                "elapsed_sec": elapsed,
            }
            steps.append(step)
            if failed:
                return {"ok": False, "target": target, "failed_step": text, "reason": reply["body"],
                        "steps": steps, "elapsed_sec": round(time.time() - started, 2)}
    finally:
        _SEND_CTX.emergency_reason = prev_emergency
        _SEND_CTX.probe_batch_id = prev_batch
    out = {"ok": True, "target": target, "steps": steps, "elapsed_sec": round(time.time() - started, 2)}
    if verify_start and sent_unwaited_task:
        startup = verify_startup_target(
            sender, target, wait_sec=verify_wait,
            proactive=proactive, cmd_timeout=cmd_timeout,
            emergency_reason=emergency_reason,
        )
        out["startup_verify"] = startup
        out["elapsed_sec"] = round(time.time() - started, 2)
        if not startup["ok"]:
            out["ok"] = False
            out["failed_step"] = "verify-start"
            out["reason"] = startup.get("fatal_error") or startup.get("reason") or startup["action_hint"]
    return out


def parse_account_reply(body: str) -> dict:
    cur = re.search(r"当前账号\*{0,2}\s*`([^`]+)`", body or "")
    default = re.search(r"名册默认\*{0,2}\s*`([^`]+)`", body or "")
    avail_line = re.search(r"可切\*{0,2}[：:]\s*([^\n]+)", body or "")
    available = re.findall(r"`([^`]+)`", avail_line.group(1)) if avail_line else []
    return {
        "current_account": cur.group(1) if cur else None,
        "default_account": default.group(1) if default else None,
        "available_accounts": available,
    }


def _tail_summary(lines: list[str], max_lines: int = 8, max_chars: int = 400) -> str:
    kept = [ln.strip() for ln in lines if ln.strip() and not _BORDER_LINE_RE.match(ln)]
    summary = "\n".join(kept[-max_lines:])
    if len(summary) > max_chars:
        return summary[-max_chars:]
    return summary


def _match_fatal_screen_line(line: str) -> tuple[str, str] | None:
    if _NON_ERROR_ECHO_RE.search(line) or _TRANSIENT_NET_ERR_RE.search(line):
        return None
    for code, pattern, label in _FATAL_SCREEN_RULES:
        if pattern.search(line):
            return code, label
    return None


def parse_screen_reply(body: str) -> dict:
    text = (body or "").strip()
    if "现在没有会话" in text:
        return {
            "session_state": "cold",
            "is_busy": False,
            "fatal_error": None,
            "fatal_error_code": None,
            "fatal_error_line": None,
            "transient_network_error": False,
            "feedback_prompt": False,
            "tail_summary": text[:400],
            "tail": text,
        }
    clean = _strip_envelope(text)
    raw_lines = [
        ln for ln in clean.splitlines()
        if ln.strip() and not ln.strip().startswith("```")
    ]
    tail_lines = raw_lines[-30:]
    tail_summary = _tail_summary(tail_lines)

    last_live_busy_idx = -1
    last_feedback_idx = -1
    last_net_err_idx = -1
    last_fatal_idx = -1
    last_fatal_code: str | None = None
    last_fatal_label: str | None = None
    last_fatal_line: str | None = None
    for idx, line in enumerate(tail_lines):
        if _LIVE_BUSY_RE.search(line):
            last_live_busy_idx = idx
        if _FEEDBACK_BAR_RE.search(line):
            last_feedback_idx = idx
        if _TRANSIENT_NET_ERR_RE.search(line):
            last_net_err_idx = idx
        fatal_hit = _match_fatal_screen_line(line)
        if fatal_hit:
            last_fatal_idx = idx
            last_fatal_code, last_fatal_label = fatal_hit
            last_fatal_line = line.strip()[:200]

    last_turn_end_idx = max(last_feedback_idx, last_net_err_idx, last_fatal_idx)
    if last_live_busy_idx > last_turn_end_idx:
        return {
            "session_state": "busy",
            "is_busy": True,
            "fatal_error": None,
            "fatal_error_code": None,
            "fatal_error_line": None,
            "transient_network_error": False,
            "feedback_prompt": False,
            "tail_summary": tail_summary,
            "tail": text[-600:],
        }
    has_fatal = last_fatal_idx >= 0
    is_startup_failure = bool(_STARTUP_FAILURE_RE.search(clean))
    return {
        "session_state": "cold" if is_startup_failure else "idle",
        "is_busy": False,
        "fatal_error": last_fatal_label if has_fatal else None,
        "fatal_error_code": last_fatal_code if has_fatal else None,
        "fatal_error_line": last_fatal_line if has_fatal else None,
        "transient_network_error": last_net_err_idx >= 0 and last_fatal_idx < last_net_err_idx,
        "feedback_prompt": last_feedback_idx >= 0,
        "tail_summary": tail_summary,
        "tail": text[-600:],
    }


def classify_startup_screen(screen: dict, *, activity_state: str | None = None) -> dict:
    fatal_error = screen.get("fatal_error")
    fatal_code = screen.get("fatal_error_code")
    transient = bool(screen.get("transient_network_error"))
    state = str(screen.get("session_state") or "unknown")
    if fatal_error:
        return {
            "ok": False,
            "running": False,
            "verdict": "fatal_error",
            "action_hint": (
                f"首调命中致命报错（{fatal_error}）；"
                "勿死等，立即按错误类型切号、修代理或排障后重派"
            ),
            "fatal_error_code": fatal_code,
        }
    if transient:
        return {
            "ok": False,
            "running": False,
            "verdict": "transient_network_error",
            "action_hint": "命中瞬时网络抖动，按 SOP-150 在原会话发「继续」原位续跑，勿直接 /close",
        }
    if state == "busy" or (activity_state == "active" and state != "cold"):
        return {
            "ok": True,
            "running": True,
            "verdict": "running",
            "action_hint": "目标会话已进入运行态（busy），可按计划追踪回执",
        }
    if state == "cold":
        return {
            "ok": False,
            "running": False,
            "verdict": "cold",
            "action_hint": "冷启动等待后仍无运行会话，任务未真正开跑，需查目标桥入站与启动日志",
        }
    return {
        "ok": False,
        "running": False,
        "verdict": "idle",
        "action_hint": "会话当前为 idle（可能已极速完工，或未接住任务退回空框）；请对照尾屏摘要与原单回执确认",
    }


def inspect_target(sender: str, target: str, *, proactive: bool = False,
                   cmd_timeout: float = DEFAULT_CMD_TIMEOUT,
                   emergency_reason: str = "") -> dict:
    meta = _resolve_target_meta(target)
    res = run_sequence(
        sender,
        target,
        ["/account", "/screen"],
        proactive=proactive,
        cmd_timeout=cmd_timeout,
        emergency_reason=emergency_reason,
    )
    out = {
        "ok": res["ok"],
        "target": target,
        "resolved_target": meta["canonical"],
        "elapsed_sec": res["elapsed_sec"],
        "steps": res["steps"],
    }
    if not res["ok"]:
        out["failed_step"] = res.get("failed_step")
        out["reason"] = res.get("reason")
        if res.get("blocked"):
            out["blocked"] = True
            out["blocked_by"] = res.get("blocked_by")
            out["code"] = res.get("code")
            out["retry_after_sec"] = res.get("retry_after_sec")
        return out
    acc = parse_account_reply(res["steps"][0]["reply"])
    scr = parse_screen_reply(res["steps"][1]["reply"])
    out.update(acc)
    out.update(scr)
    return out


def verify_startup_target(
    sender: str,
    target: str,
    *,
    wait_sec: float = DEFAULT_POST_DISPATCH_WAIT,
    retry_if_cold: int = DEFAULT_VERIFY_RETRY_COLD,
    retry_interval_sec: float = DEFAULT_VERIFY_RETRY_WAIT,
    include_account: bool = False,
    proactive: bool = False,
    cmd_timeout: float = DEFAULT_CMD_TIMEOUT,
    sleep_fn=time.sleep,
    emergency_reason: str = "",
) -> dict:
    meta = _resolve_target_meta(target)
    first_cmds = ["/account", "/screen"] if include_account else ["/screen"]
    gate = zero_seat_guard.check_probe_gate(
        STATE_DIR,
        sender,
        target,
        first_cmds,
        is_verify_start=True,
        emergency_reason=emergency_reason,
    )
    if not gate["allow"]:
        return {
            "ok": False,
            "running": False,
            "blocked": True,
            "blocked_by": "zero_seat_probe_guard",
            "code": gate.get("code"),
            "retry_after_sec": int(gate.get("retry_after_sec") or 0),
            "verdict": "blocked_by_cooldown",
            "target": target,
            "resolved_target": meta["canonical"],
            "session_state": "unknown",
            "is_busy": False,
            "fatal_error": None,
            "fatal_error_code": None,
            "fatal_error_line": None,
            "transient_network_error": False,
            "feedback_prompt": False,
            "tail_summary": "",
            "tail": "",
            "failed_step": "cooldown_gate",
            "reason": gate.get("reason"),
            "action_hint": gate.get("reason"),
            "wait_sec": 0.0,
            "attempts": 0,
            "elapsed_sec": 0.0,
            "steps": [],
        }
    started = time.time()
    wait_total = max(0.0, float(wait_sec))
    if wait_total > 0:
        sleep_fn(wait_total)
    max_attempts = 1 + max(0, int(retry_if_cold))
    all_steps: list[dict] = []
    acc: dict = {}
    scr: dict = {}
    attempts = 0
    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        cmds = ["/account", "/screen"] if (include_account and attempt == 1) else ["/screen"]
        res = run_sequence(
            sender,
            target,
            cmds,
            proactive=proactive,
            cmd_timeout=cmd_timeout,
            emergency_reason=emergency_reason,
            is_verify_start=True,
        )
        all_steps.extend(res.get("steps") or [])
        if not res["ok"]:
            return {
                "ok": False,
                "running": False,
                "verdict": "probe_failed",
                "target": target,
                "resolved_target": meta["canonical"],
                "session_state": "unknown",
                "is_busy": False,
                "fatal_error": None,
                "fatal_error_code": None,
                "fatal_error_line": None,
                "transient_network_error": False,
                "feedback_prompt": False,
                "tail_summary": "",
                "tail": "",
                "failed_step": res.get("failed_step"),
                "reason": res.get("reason"),
                "action_hint": "验屏控制命令未返回回执，检查目标是否仍在冷启动或目标桥状态",
                "wait_sec": wait_total,
                "attempts": attempts,
                "elapsed_sec": round(time.time() - started, 2),
                "steps": all_steps,
            }
        if include_account and attempt == 1:
            acc = parse_account_reply(res["steps"][0]["reply"])
            scr = parse_screen_reply(res["steps"][1]["reply"])
        else:
            scr = parse_screen_reply(res["steps"][-1]["reply"])
        if scr["session_state"] == "cold" and not scr.get("fatal_error") and attempt < max_attempts:
            if retry_interval_sec > 0:
                sleep_fn(float(retry_interval_sec))
            continue
        break

    verdict_info = classify_startup_screen(scr)
    out = {
        "ok": verdict_info["ok"],
        "running": verdict_info["running"],
        "verdict": verdict_info["verdict"],
        "target": target,
        "resolved_target": meta["canonical"],
        "action_hint": verdict_info["action_hint"],
        "wait_sec": wait_total,
        "attempts": attempts,
        "elapsed_sec": round(time.time() - started, 2),
        "steps": all_steps,
    }
    if acc:
        out.update(acc)
    out.update(scr)
    return out


def switch_target(sender: str, target: str, account: str, *,
                  close_first: bool = False,
                  create_new: bool = False,
                  hello: str | None = None,
                  wait_hello: bool = True,
                  if_idle: bool = False,
                  verify_start: bool = False,
                  verify_wait: float = DEFAULT_POST_DISPATCH_WAIT,
                  proactive: bool = False,
                  cmd_timeout: float = DEFAULT_CMD_TIMEOUT,
                  new_timeout: float = DEFAULT_NEW_TIMEOUT,
                  hello_timeout: float = DEFAULT_HELLO_TIMEOUT,
                  emergency_reason: str = "") -> dict:
    if if_idle:
        pre = run_sequence(
            sender, target, ["/screen"],
            proactive=proactive, cmd_timeout=cmd_timeout,
            emergency_reason=emergency_reason,
        )
        if not pre["ok"]:
            return pre
        scr = parse_screen_reply(pre["steps"][0]["reply"])
        if scr["session_state"] == "busy":
            return {
                "ok": False, "target": target, "failed_step": "/screen",
                "reason": "目标会话当前正在运行任务（--if-idle 已中止，未关闭旧会话）",
                "session_state": "busy", "steps": pre["steps"], "elapsed_sec": pre["elapsed_sec"],
            }
    commands = []
    if close_first:
        commands.append("/close")
    commands.append(f"/account {account.strip().lower()}")
    if create_new:
        commands.append("/new")
    if hello:
        commands.append(hello)
    res = run_sequence(
        sender, target, commands,
        proactive=proactive,
        cmd_timeout=cmd_timeout,
        new_timeout=new_timeout,
        hello_timeout=hello_timeout,
        wait_last_non_slash=wait_hello,
        emergency_reason=emergency_reason,
    )
    if res["ok"] and verify_start and hello and not wait_hello:
        startup = verify_startup_target(
            sender, target, wait_sec=verify_wait,
            proactive=proactive, cmd_timeout=cmd_timeout,
            emergency_reason=emergency_reason,
        )
        res["startup_verify"] = startup
        if not startup["ok"]:
            res["ok"] = False
            res["failed_step"] = "verify-start"
            res["reason"] = startup.get("fatal_error") or startup.get("reason") or startup["action_hint"]
    return res


def parse_models_reply(body: str) -> dict | None:
    text = _strip_envelope(body or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start >= 0 and end > start:
            candidate = candidate[start : end + 1]
    try:
        parsed = json.loads(candidate)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def models_target(
    sender: str,
    target: str,
    *,
    raw_json: bool = True,
    proactive: bool = False,
    cmd_timeout: float = DEFAULT_CMD_TIMEOUT,
) -> dict:
    meta = _resolve_target_meta(target)
    cmd = "/model --json" if raw_json else "/model"
    res = run_sequence(sender, target, [cmd], proactive=proactive, cmd_timeout=cmd_timeout)
    out = {
        "ok": res["ok"],
        "target": target,
        "resolved_target": meta["canonical"],
        "elapsed_sec": res["elapsed_sec"],
        "steps": res["steps"],
    }
    if not res["ok"]:
        out["failed_step"] = res.get("failed_step")
        out["reason"] = res.get("reason")
        return out
    reply_text = res["steps"][-1].get("reply") or ""
    if raw_json:
        catalog = parse_models_reply(reply_text)
        if catalog is not None:
            out["catalog"] = catalog
    return out


def set_model_target(
    sender: str,
    target: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    is_global: bool = False,
    reset: bool = False,
    if_idle: bool = False,
    proactive: bool = False,
    cmd_timeout: float = DEFAULT_CMD_TIMEOUT,
) -> dict:
    model_val = str(model or "").strip()
    effort_val = str(effort or "").strip()
    if not reset and not model_val and not effort_val:
        raise ValueError("必须指定 --model、--effort 或 --reset 之一")
    if if_idle:
        pre = run_sequence(sender, target, ["/screen"], proactive=proactive, cmd_timeout=cmd_timeout)
        if not pre["ok"]:
            return pre
        scr = parse_screen_reply(pre["steps"][0]["reply"])
        if scr["session_state"] == "busy":
            return {
                "ok": False,
                "target": target,
                "failed_step": "/screen",
                "reason": "目标会话当前正在运行任务（--if-idle 已中止，未改动模型或档位）",
                "session_state": "busy",
                "steps": pre["steps"],
                "elapsed_sec": pre["elapsed_sec"],
            }
    if reset:
        cmd = "/model --reset"
    elif model_val:
        parts = ["/model", model_val]
        if effort_val:
            parts.append(effort_val)
        if is_global:
            parts.append("--global")
        cmd = " ".join(parts)
    else:
        parts = ["/effort", effort_val]
        if is_global:
            parts.append("--global")
        cmd = " ".join(parts)
    return run_sequence(sender, target, [cmd], proactive=proactive, cmd_timeout=cmd_timeout)


def _expand_targets(raw_targets: list[str]) -> list[str]:
    targets = []
    seen = set()
    for item in raw_targets:
        for part in str(item or "").split(","):
            name = part.strip()
            folded = name.casefold()
            if name and folded not in seen:
                seen.add(folded)
                targets.append(name)
    if not targets:
        raise ValueError("至少需要一个 --target")
    return targets


def _run_many(targets: list[str], fn, workers: int = 6) -> list[dict]:
    if len(targets) == 1:
        return [fn(targets[0])]
    with ThreadPoolExecutor(max_workers=min(workers, len(targets))) as pool:
        return list(pool.map(fn, targets))


def cmd_status(args) -> int:
    sender = _resolve_sender(args.bot)
    data = registry.load_registry()
    rows = data.get("session_controls") if isinstance(data, dict) else None
    entry = None
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and str(row.get("bot") or "").casefold() == sender.casefold():
                entry = row
                break
    controlled = []
    if entry:
        machines = entry.get("machines")
        allowed = None if (machines is None or machines == "*") else {m.casefold() for m in machines}
        for agent in data.get("agents") or []:
            if not isinstance(agent, dict) or not agent.get("verified"):
                continue
            machine = str(agent.get("machine") or "").casefold()
            if allowed is None or machine in allowed:
                controlled.append({
                    "name": agent.get("name"),
                    "machine": agent.get("machine"),
                    "send_key": agent.get("send_key"),
                    "repo": agent.get("repo"),
                })
    out = {
        "ok": bool(entry),
        "bot": sender,
        "session_control": entry,
        "controlled_count": len(controlled),
        "controlled_agents": controlled,
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        if not entry:
            print(f"❌ {sender} 未登记在 agent-registry.json 的 session_controls 中")
        else:
            print(f"✅ {sender} 为已登记 0 号位 · 群={entry.get('chat_id')} · 受管机器={entry.get('machines')} · 可控执行者 {len(controlled)} 个")
            for a in controlled:
                print(f"  - {a['name']} ({a['machine']} · {a['repo'] or '—'})")
    return 0 if entry else 1


def _print_results(results: list[dict], as_json: bool) -> int:
    all_ok = all(r.get("ok") for r in results)
    if as_json:
        payload = results[0] if len(results) == 1 else {"ok": all_ok, "results": results}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for r in results:
            mark = "✅" if r.get("ok") else "❌"
            extra = ""
            if "verdict" in r:
                extra = f" · 判定={r.get('verdict')} · 会话={r.get('session_state')}"
                if r.get("current_account"):
                    extra += f" · 账号={r.get('current_account')}"
                if r.get("fatal_error"):
                    extra += f" · 🚨首调报错={r.get('fatal_error')}"
                elif r.get("transient_network_error"):
                    extra += " · ⚠️瞬时网络抖动（可原位发「继续」）"
                elif r.get("reason"):
                    extra += f" · {r.get('reason')}"
                elif r.get("action_hint"):
                    extra += f" · {r.get('action_hint')}"
            elif "catalog" in r and isinstance(r.get("catalog"), dict):
                cat = r["catalog"]
                cur_m = cat.get("current_model") or "—"
                cur_e = cat.get("current_effort")
                cur_lbl = f"{cur_m} ({cur_e})" if cur_e else str(cur_m)
                extra = (
                    f" · 平台={cat.get('runtime')}/{cat.get('profile')} · 当前={cur_lbl} "
                    f"· 可选={len(cat.get('models') or [])}个"
                )
            elif "current_account" in r:
                extra = f" · 账号={r.get('current_account')} · 会话={r.get('session_state')}"
                if r.get("fatal_error"):
                    extra += f" · 🚨首调报错={r.get('fatal_error')}"
                elif r.get("transient_network_error"):
                    extra += " · ⚠️瞬时网络抖动（可原位发「继续」）"
            elif not r.get("ok"):
                extra = f" · 卡在 {r.get('failed_step')}: {r.get('reason')}"
            else:
                last = (r.get("steps") or [{}])[-1]
                snippet = str(last.get("reply") or last.get("status") or "").splitlines()[0][:80]
                extra = f" · {snippet}"
            print(f"{mark} {r['target']} ({r.get('elapsed_sec')}s){extra}")
    return 0 if all_ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="0 号位高层会话控制组合 CLI（查现场 / 派后验屏 / 一键换号 / 命令链）")
    ap.add_argument("--bot", default=None, help="发送方 0 号位 bot（默认读 FEISHU_BRIDGE_SESSION）")
    ap.add_argument("--proactive", action="store_true", help="强制传 --proactive 绕过同 peer 活跃回合闸")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    sub = ap.add_subparsers(dest="action", required=True)

    s = sub.add_parser("status", help="只读查看当前 bot 是否在 session_controls 名单及可控执行者")
    s.add_argument("--bot", default=None)
    s.add_argument("--json", action="store_true")

    ins = sub.add_parser("inspect", help="一键查现场：自动串行 /account + /screen（受 30 分钟冷却门禁约束）")
    ins.add_argument("--bot", default=None)
    ins.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    ins.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    ins.add_argument("--emergency-reason", default="", help="主人当轮明确紧急指令旁路说明（仍受全局滑动窗口上限约束）")
    ins.add_argument("--proactive", action="store_true")
    ins.add_argument("--json", action="store_true")

    vs = sub.add_parser("verify-start", help="派单后冷启动 /screen 验屏（0 号位默认禁用，仅紧急人工显式放行）")
    vs.add_argument("--bot", default=None)
    vs.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    vs.add_argument("--wait", type=float, default=DEFAULT_POST_DISPATCH_WAIT, help="派后冷启动等待秒数（默认 25s）")
    vs.add_argument("--retry-cold", type=int, default=DEFAULT_VERIFY_RETRY_COLD, help="若仍为 cold 时的额外补查次数（默认 1）")
    vs.add_argument("--retry-wait", type=float, default=DEFAULT_VERIFY_RETRY_WAIT, help="cold 补查间隔秒数（默认 10s）")
    vs.add_argument("--with-account", action="store_true", help="首次验屏前同时查一次 /account")
    vs.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    vs.add_argument("--emergency-reason", default="", help="主人当轮明确紧急指令旁路说明")
    vs.add_argument("--proactive", action="store_true")
    vs.add_argument("--json", action="store_true")

    sw = sub.add_parser("switch", help="一键换号（可选先 /close、后 /new 与打招呼，受群控滑动窗口上限约束）")
    sw.add_argument("--bot", default=None)
    sw.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    sw.add_argument("--account", required=True, help="目标账号（如 agy、cxp、ccp）")
    sw.add_argument("--close", action="store_true", help="先发 /close 关旧会话")
    sw.add_argument("--new", action="store_true", help="切号后立刻发 /new 冷启空会话（不传则懒启动）")
    sw.add_argument("--hello", default=None, help="切号/建会话后追加一条问候或首条任务文本")
    sw.add_argument("--no-wait-hello", action="store_true", help="发完 --hello 即返回，不等待对端终答")
    sw.add_argument("--verify-start", action="store_true", help="配合 --hello --no-wait-hello 验屏（0 号位默认禁用）")
    sw.add_argument("--verify-wait", type=float, default=DEFAULT_POST_DISPATCH_WAIT, help="派后冷启动等待秒数（默认 25s）")
    sw.add_argument("--if-idle", action="store_true", help="先 /screen 确认空闲才切（受 30 分钟探测冷却门禁约束）")
    sw.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    sw.add_argument("--new-timeout", type=float, default=DEFAULT_NEW_TIMEOUT)
    sw.add_argument("--hello-timeout", type=float, default=DEFAULT_HELLO_TIMEOUT)
    sw.add_argument("--emergency-reason", default="", help="主人当轮明确紧急指令旁路说明")
    sw.add_argument("--proactive", action="store_true")
    sw.add_argument("--json", action="store_true")

    md = sub.add_parser("models", help="通过统一 /model 通道查询目标 bot 的动态可用模型、effort 档位与当前配置")
    md.add_argument("--bot", default=None)
    md.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    md.add_argument("--raw-text", action="store_true", help="发送 /model 获取人类编号菜单而非 /model --json")
    md.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    md.add_argument("--proactive", action="store_true")
    md.add_argument("--json", action="store_true")

    sm = sub.add_parser("set-model", help="通过统一 /model /effort 通道设置目标 bot 模型或 effort 档位（默认单 bot 隔离）")
    sm.add_argument("--bot", default=None)
    sm.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    sm.add_argument("--model", default=None, help="目标模型名称、ID 或编号")
    sm.add_argument("--effort", default=None, help="目标 effort 档位或编号")
    sm.add_argument("--global", dest="is_global", action="store_true", help="显式写入该 profile 的全局默认")
    sm.add_argument("--reset", action="store_true", help="清除该 bot 的单 bot 覆盖配置")
    sm.add_argument("--if-idle", action="store_true", help="先 /screen 确认空闲才设置（受 30 分钟探测冷却门禁约束）")
    sm.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    sm.add_argument("--proactive", action="store_true")
    sm.add_argument("--json", action="store_true")

    cl = sub.add_parser("clear", help="通过统一 /clear 通路清空目标 bot 上下文（支持 --local 本机直调与 --guard-cmd 完成标志校验）")
    cl.add_argument("--bot", default=None)
    cl.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    cl.add_argument("--guard-cmd", default=None, help="清空前必须返回 0 的完成标志检查命令（如 python scripts/daily_batch.py check-clear-ready）")
    cl.add_argument("--local", action="store_true", help="本机直调统一 session_clear 原语（不经飞书群消息）")
    cl.add_argument("--allow-busy", action="store_true", help="配 --local 允许非空闲强制清空（Codex 仍要求空闲）")
    cl.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    cl.add_argument("--emergency-reason", default="", help="主人当轮明确紧急指令旁路说明")
    cl.add_argument("--proactive", action="store_true")
    cl.add_argument("--json", action="store_true")

    rn = sub.add_parser("run", help="执行任意有序命令链（受 30 分钟探测冷却与群控滑动窗口上限约束）")
    rn.add_argument("--bot", default=None)
    rn.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    rn.add_argument("--cmd", action="append", required=True, help="按顺序发送的命令或正文（可多次）")
    rn.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    rn.add_argument("--new-timeout", type=float, default=DEFAULT_NEW_TIMEOUT)
    rn.add_argument("--hello-timeout", type=float, default=DEFAULT_HELLO_TIMEOUT)
    rn.add_argument("--no-wait-last", action="store_true", help="最后一条非斜杠消息发出后不等待回执")
    rn.add_argument("--verify-start", action="store_true", help="配合 --no-wait-last 验屏（0 号位默认禁用）")
    rn.add_argument("--verify-wait", type=float, default=DEFAULT_POST_DISPATCH_WAIT, help="派后冷启动等待秒数（默认 25s）")
    rn.add_argument("--emergency-reason", default="", help="主人当轮明确紧急指令旁路说明")
    rn.add_argument("--proactive", action="store_true")
    rn.add_argument("--json", action="store_true")

    args = ap.parse_args()
    if args.action == "status":
        return cmd_status(args)
    sender = _resolve_sender(args.bot)
    targets = _expand_targets(args.target)
    if args.action == "inspect":
        blocked = _check_multi_target_burst(
            sender, targets, ["/account", "/screen"], emergency_reason=args.emergency_reason,
        )
        if blocked is not None:
            return _print_results(blocked, args.json)
        results = _run_many(targets, lambda t: inspect_target(
            sender, t, proactive=args.proactive, cmd_timeout=args.timeout,
            emergency_reason=args.emergency_reason))
        return _print_results(results, args.json)
    if args.action == "verify-start":
        vs_cmds = ["/account", "/screen"] if args.with_account else ["/screen"]
        blocked = _check_multi_target_burst(
            sender, targets, vs_cmds, is_verify_start=True, emergency_reason=args.emergency_reason,
        )
        if blocked is not None:
            return _print_results(blocked, args.json)
        results = _run_many(targets, lambda t: verify_startup_target(
            sender, t,
            wait_sec=args.wait,
            retry_if_cold=args.retry_cold,
            retry_interval_sec=args.retry_wait,
            include_account=args.with_account,
            proactive=args.proactive,
            cmd_timeout=args.timeout,
            emergency_reason=args.emergency_reason))
        return _print_results(results, args.json)
    if args.action == "switch":
        sw_cmds = (["/screen"] if args.if_idle else []) + (["/close"] if args.close else []) + [f"/account {args.account}"] + (["/new"] if args.new else [])
        blocked = _check_multi_target_burst(
            sender, targets, sw_cmds, emergency_reason=args.emergency_reason,
        )
        if blocked is not None:
            return _print_results(blocked, args.json)
        results = _run_many(targets, lambda t: switch_target(
            sender, t, args.account,
            close_first=args.close, create_new=args.new,
            hello=args.hello, wait_hello=not args.no_wait_hello,
            if_idle=args.if_idle,
            verify_start=args.verify_start, verify_wait=args.verify_wait,
            proactive=args.proactive,
            cmd_timeout=args.timeout, new_timeout=args.new_timeout,
            hello_timeout=args.hello_timeout,
            emergency_reason=args.emergency_reason))
        return _print_results(results, args.json)
    if args.action == "models":
        results = _run_many(targets, lambda t: models_target(
            sender, t, raw_json=not args.raw_text,
            proactive=args.proactive, cmd_timeout=args.timeout))
        return _print_results(results, args.json)
    if args.action == "set-model":
        results = _run_many(targets, lambda t: set_model_target(
            sender, t,
            model=args.model, effort=args.effort,
            is_global=args.is_global, reset=args.reset,
            if_idle=args.if_idle,
            proactive=args.proactive, cmd_timeout=args.timeout))
        return _print_results(results, args.json)
    if args.action == "clear":
        if args.local:
            import feishu_bridge as fb
            import session_clear
            bots_by_name = {b.get("name"): b for b in fb.load_bots()}
            results = []
            for t in targets:
                bot_spec = bots_by_name.get(t)
                if not bot_spec:
                    results.append({"ok": False, "target": t, "reason": f"本机名册未找到 {t}"})
                    continue
                try:
                    res = session_clear.clear_session_context(
                        fb,
                        bot_spec,
                        require_idle=not args.allow_busy,
                        guard_cmd=args.guard_cmd,
                        reason="bot_control:clear",
                    )
                    results.append({"ok": True, "target": t, **res})
                except session_clear.ClearDeferredError as exc:
                    results.append({"ok": False, "target": t, "deferred": True, "reason": str(exc)})
            return _print_results(results, args.json)
        blocked = _check_multi_target_burst(
            sender, targets, ["/clear"], emergency_reason=args.emergency_reason,
        )
        if blocked is not None:
            return _print_results(blocked, args.json)
        results = _run_many(targets, lambda t: run_sequence(
            sender, t, ["/clear"], proactive=args.proactive,
            cmd_timeout=args.timeout, emergency_reason=args.emergency_reason))
        return _print_results(results, args.json)
    if args.action == "run":
        blocked = _check_multi_target_burst(
            sender, targets, args.cmd, emergency_reason=args.emergency_reason,
        )
        if blocked is not None:
            return _print_results(blocked, args.json)
        results = _run_many(targets, lambda t: run_sequence(
            sender, t, args.cmd, proactive=args.proactive,
            cmd_timeout=args.timeout, new_timeout=args.new_timeout,
            hello_timeout=args.hello_timeout,
            wait_last_non_slash=not args.no_wait_last,
            verify_start=args.verify_start, verify_wait=args.verify_wait,
            emergency_reason=args.emergency_reason))
        return _print_results(results, args.json)
    return 2


if __name__ == "__main__":
    try:
        bridge_env.force_utf8_std()
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(main())
