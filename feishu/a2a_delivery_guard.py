#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Four-platform A2A anti-silent-drop guard (Vulnerabilities A, B, C).

Closes the three silent-drop gaps between a requesting 0-seat / peer bot and
worker bots running Claude Code, Codex, Kimi Code, or Antigravity CLI (agy):

  - Vulnerability A (silent paste / injection failure or stuck unstarted turn):
    Records every actionable inbound A2A request (peer + mid, without reply_to)
    in ``bridge-a2a-pending-<bot>.json`` and sends an idempotent ``@peer``
    failure receipt (with ``reply_to=<mid>``) when injection fails or the turn
    never starts within ``start_timeout_sec``.
  - Vulnerability B (cold-start / first-step runtime crash returning to an
    empty prompt without firing a Stop hook — e.g. agy ``Eligibility check
    failed: EOF``):
    Periodically inspects open pending A2A requests against 4-platform
    ``bridge_activity`` and terminal screen error/empty-prompt signals; when
    the worker is no longer active and never wrote an answer, notifies the
    requesting peer once with the sanitized failure evidence.
  - Vulnerability C (worker reply misses ``@peer`` or loses return route):
    Provides:
      1) ``resolve_open_return_route`` to rebind continuation/fallback answers
         to the single open actionable A2A request when no newer human prompt
         superseded it;
      2) ``validate_group_send_mentions`` to block un-mentioned group messages
         or dead literal ``@bot`` strings in registered collaboration groups.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import bridge_injection

CONTRACT = "a2a-pending-v1"
DEFAULT_START_TIMEOUT_SEC = 60.0
DEFAULT_RETENTION_SEC = 6 * 3600.0
MAX_PENDING_RECORDS = 64

FATAL_SCREEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("region_or_precondition", re.compile(r"(?:FAILED_PRECONDITION|User location is not supported|location is not supported)[^\r\n]*", re.IGNORECASE)),
    ("not_found_error", re.compile(r"(?:NOT_FOUND|Requested entity was not found|model not found|\b404\s+NOT_FOUND\b)[^\r\n]*", re.IGNORECASE)),
    ("oauth_or_eligibility_eof", re.compile(r"Eligibility check failed[^\r\n]*", re.IGNORECASE)),
    ("auth_error", re.compile(r"(?:authentication_error|invalid_grant|Sign in with Google|OAuth token expired|401 Unauthorized)[^\r\n]*", re.IGNORECASE)),
    ("api_or_stream_error", re.compile(r"(?:API Error|stream disconnected|unexpected EOF|ECONNREFUSED|connection refused|rate_limit_error|Quota exceeded)[^\r\n]*", re.IGNORECASE)),
)

_EMPTY_PROMPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?m)^─{4,}[ \t]*\r?\n[ \t]*>(?:[ \t]*(?:(?:Auto|Plan|Ask|Review|YOLO|Safe)\s+mode:[^\r\n]+\(shift\+tab to cycle\))?[ \t]*)\r?\n─{4,}[ \t]*$", re.IGNORECASE),
    re.compile(r"(?m)^[ \t]*❯[ \t]*(?:Try\s+\"[^\"]*\"[ \t]*)?$"),
    re.compile(r"(?m)^[ \t│║┃]*›[ \t]*(?:Ask Codex to do anything[ \t]*)?$"),
    re.compile(r"(?m)^[ \t]*│[ \t]*>[ \t]*│[ \t]*$"),
)

_LIVE_BUSY_RE = re.compile(
    r"(?:[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]|esc\s+to\s+(?:interrupt|cancel)|"
    r"ctrl\+c\s+to\s+interrupt|Working\s*\(|Running\s+command\.{2,})",
    re.IGNORECASE,
)

_LITERAL_AT_RE = re.compile(r"(?<![A-Za-z0-9_.\-])@([A-Za-z0-9][A-Za-z0-9_.-]{1,63})")


def pending_path(state_dir: str | Path, bot: str) -> Path:
    return Path(state_dir) / f"bridge-a2a-pending-{bot}.json"


def _load_store(state_dir: str | Path, bot: str) -> dict[str, Any]:
    path = pending_path(state_dir, bot)
    if not path.is_file():
        return {"contract": CONTRACT, "bot": bot, "requests": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"contract": CONTRACT, "bot": bot, "requests": []}
    if not isinstance(data, dict) or not isinstance(data.get("requests"), list):
        return {"contract": CONTRACT, "bot": bot, "requests": []}
    return data


def _save_store(state_dir: str | Path, bot: str, store: dict[str, Any], *, now: float | None = None) -> None:
    now_ts = time.time() if now is None else float(now)
    kept = []
    for row in store.get("requests") or []:
        if not isinstance(row, dict) or not row.get("mid"):
            continue
        created = float(row.get("created_at") or 0)
        if created and (now_ts - created) > DEFAULT_RETENTION_SEC and row.get("status") != "open":
            continue
        kept.append(row)
    payload = {
        "contract": CONTRACT,
        "bot": bot,
        "updated_at": now_ts,
        "requests": kept[-MAX_PENDING_RECORDS:],
    }
    bridge_injection.atomic_write_json(pending_path(state_dir, bot), payload)


def record_inbound_request(
    state_dir: str | Path,
    bot: str,
    route: dict[str, Any] | None,
    *,
    outbox_size: int = 0,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Track one actionable inbound A2A request (no reply_to) for start/crash watch."""
    if not isinstance(route, dict) or route.get("kind") != "a2a":
        return None
    if route.get("reply_to") or not route.get("peer") or not route.get("mid"):
        return None
    now_ts = time.time() if now is None else float(now)
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    with bridge_injection.injection_lock(sd, "a2a-pending", bot):
        store = _load_store(sd, bot)
        reqs = store["requests"]
        existing = next((r for r in reqs if r.get("mid") == route["mid"]), None)
        if existing is not None:
            existing["outbox_size0"] = int(outbox_size)
            existing["updated_at"] = now_ts
            if existing.get("status") not in {"answered", "notified_failure"}:
                existing["status"] = "open"
            _save_store(sd, bot, store, now=now_ts)
            return dict(existing)
        entry = {
            "mid": str(route["mid"]),
            "peer": str(route["peer"]),
            "dest": str(route.get("dest") or ""),
            "at": str(route.get("at") or ""),
            "created_at": now_ts,
            "updated_at": now_ts,
            "injected_at": None,
            "outbox_size0": int(outbox_size),
            "status": "open",
            "failure_notified": False,
            "failure_reason": None,
        }
        reqs.append(entry)
        _save_store(sd, bot, store, now=now_ts)
        return dict(entry)


def mark_injected(
    state_dir: str | Path,
    bot: str,
    mid: str,
    *,
    outbox_size: int | None = None,
    now: float | None = None,
) -> bool:
    if not mid:
        return False
    now_ts = time.time() if now is None else float(now)
    sd = Path(state_dir)
    with bridge_injection.injection_lock(sd, "a2a-pending", bot):
        store = _load_store(sd, bot)
        for row in store["requests"]:
            if row.get("mid") == mid:
                row["injected_at"] = now_ts
                row["updated_at"] = now_ts
                if outbox_size is not None:
                    row["outbox_size0"] = int(outbox_size)
                _save_store(sd, bot, store, now=now_ts)
                return True
    return False


def mark_answered(state_dir: str | Path, bot: str, mid: str, *, now: float | None = None) -> bool:
    """Close pending request tracking once a real peer_result answer is delivered."""
    if not mid:
        return False
    now_ts = time.time() if now is None else float(now)
    sd = Path(state_dir)
    with bridge_injection.injection_lock(sd, "a2a-pending", bot):
        store = _load_store(sd, bot)
        for row in store["requests"]:
            if row.get("mid") == mid:
                row["status"] = "answered"
                row["answered_at"] = now_ts
                row["updated_at"] = now_ts
                _save_store(sd, bot, store, now=now_ts)
                return True
    return False


def open_requests(state_dir: str | Path, bot: str) -> list[dict[str, Any]]:
    store = _load_store(state_dir, bot)
    return [dict(r) for r in store["requests"] if r.get("status") == "open"]


def detect_fatal_screen_error(screen: str) -> tuple[str, str] | None:
    """Extract a sanitized fatal runtime error banner from terminal screen, if any."""
    text = str(screen or "")
    if not text.strip():
        return None
    tail = "\n".join(text.splitlines()[-30:])
    for kind, pattern in FATAL_SCREEN_PATTERNS:
        matches = list(pattern.finditer(tail))
        if matches:
            snippet = re.sub(r"\s+", " ", matches[-1].group(0)).strip()
            snippet = re.sub(r"(?i)(token|secret|password|key)=[^\s&\"']+", r"\1=***", snippet)
            return kind, snippet[:180]
    return None


def screen_is_busy(screen: str) -> bool:
    """True when the terminal tail displays live execution markers on any of the 4 runtimes."""
    text = str(screen or "")
    if not text.strip():
        return False
    tail = "\n".join(text.splitlines()[-15:])
    return _LIVE_BUSY_RE.search(tail) is not None


def screen_has_empty_prompt(screen: str) -> bool:
    """True when the bottom of the screen shows an idle prompt on any of the 4 runtimes."""
    text = str(screen or "")
    if not text.strip():
        return False
    if screen_is_busy(text):
        return False
    tail = "\n".join(text.splitlines()[-12:])
    return any(pat.search(tail) is not None for pat in _EMPTY_PROMPT_PATTERNS)


def build_failure_notice(
    bot: str,
    *,
    mid: str,
    stage: str,
    detail: str,
    runtime: str = "",
) -> str:
    """Human- and peer-readable A2A failure notice (sent with real @peer + reply_to)."""
    rt = f"（{runtime}）" if runtime else ""
    clean_detail = re.sub(r"\s+", " ", str(detail or "未知原因")).strip()[:200]
    return (
        f"⚠️ **A2A 派单异常自动回执**（原单 `{mid}` · 执行者 `{bot}`{rt}）\n"
        f"- **失败阶段**：{stage}\n"
        f"- **现场证据**：{clean_detail}\n"
        "- **当前状态**：本端未产出正常业务答复，请 0 号位核对目标会话或改派/重试（无需死等）。"
    )


def notify_failure_once(
    state_dir: str | Path,
    bot: str,
    mid: str,
    *,
    stage: str,
    detail: str,
    runtime: str = "",
    sender_fn=None,
    now: float | None = None,
) -> dict[str, Any]:
    """Send exactly one @peer A2A failure receipt for ``mid`` (strictly idempotent)."""
    now_ts = time.time() if now is None else float(now)
    sd = Path(state_dir)
    with bridge_injection.injection_lock(sd, "a2a-pending", bot):
        store = _load_store(sd, bot)
        target = next((r for r in store["requests"] if r.get("mid") == mid), None)
        if not target or target.get("status") == "answered" or target.get("failure_notified"):
            return {"sent": False, "reason": "already_closed_or_notified"}
        peer = target["peer"]
        dest = target.get("dest") or None
        target["failure_notified"] = True
        target["status"] = "notified_failure"
        target["failure_reason"] = f"{stage}: {str(detail)[:160]}"
        target["notified_at"] = now_ts
        target["updated_at"] = now_ts
        _save_store(sd, bot, store, now=now_ts)

    notice = build_failure_notice(bot, mid=mid, stage=stage, detail=detail, runtime=runtime)
    if sender_fn is None:
        from send_feishu_msg import send_agent_message
        sender_fn = send_agent_message
    try:
        res = sender_fn(bot, peer, notice, reply_to=mid, in_chat=dest)
        return {"sent": bool(res.get("ok")), "peer": peer, "mid": mid, "result": res}
    except (Exception, SystemExit) as exc:
        with bridge_injection.injection_lock(sd, "a2a-pending", bot):
            store = _load_store(sd, bot)
            for row in store["requests"]:
                if row.get("mid") == mid:
                    row["failure_notified"] = False
                    row["status"] = "open"
                    row["last_notify_error"] = str(exc)[:160]
                    _save_store(sd, bot, store, now=now_ts)
                    break
        return {"sent": False, "peer": peer, "mid": mid, "error": str(exc)[:160]}


def inspect_pending_requests(
    state_dir: str | Path,
    bot: str,
    *,
    activity_state: str,
    outbox_size: int,
    screen: str = "",
    inbox_row_fn=None,
    runtime: str = "",
    start_timeout_sec: float = DEFAULT_START_TIMEOUT_SEC,
    sender_fn=None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Evaluate open A2A requests during periodic bridge doctor ticks (Vulns A & B).

    Never fires while ``activity_state == 'active'`` (long healthy turns stay quiet).
    Fires once per stuck/crashed request when:
      1) Fatal startup/API error banner appears on screen and worker is not active;
      2) Request exceeded ``start_timeout_sec`` with zero outbox progress, worker
         is idle/cold/unknown, and either the prompt is visibly empty (silent abort)
         or the durable inbox row is stuck in ``uncertain``/``failed``/``awaiting_confirmation``.
    """
    now_ts = time.time() if now is None else float(now)
    results: list[dict[str, Any]] = []
    act = str(activity_state or "unknown").lower()
    if act == "active":
        return results

    busy_screen = screen_is_busy(screen)
    if busy_screen:
        return results

    fatal = detect_fatal_screen_error(screen)
    empty_prompt = screen_has_empty_prompt(screen)

    for req in open_requests(state_dir, bot):
        mid = req["mid"]
        base_ts = float(req.get("injected_at") or req.get("created_at") or 0)
        elapsed = max(0.0, now_ts - base_ts) if base_ts else 0.0
        size0 = int(req.get("outbox_size0") or 0)
        progressed = int(outbox_size) > size0
        inbox_row = inbox_row_fn(mid) if inbox_row_fn else None
        inbox_state = str((inbox_row or {}).get("state") or "")
        inbox_err = str((inbox_row or {}).get("error") or "")

        if fatal and elapsed >= 15.0 and not progressed:
            kind, snippet = fatal
            res = notify_failure_once(
                state_dir, bot, mid,
                stage=f"启动/首步运行报错退回空闲（{kind}）",
                detail=snippet,
                runtime=runtime,
                sender_fn=sender_fn,
                now=now_ts,
            )
            results.append({"mid": mid, "trigger": kind, **res})
            continue

        if elapsed < float(start_timeout_sec):
            continue

        if inbox_state in {"failed", "uncertain"} and not progressed:
            res = notify_failure_once(
                state_dir, bot, mid,
                stage=f"桥入站交接失败（inbox={inbox_state}）",
                detail=inbox_err or f"入站 {int(elapsed)} 秒后仍处于 {inbox_state} 且无 outbox 活动",
                runtime=runtime,
                sender_fn=sender_fn,
                now=now_ts,
            )
            results.append({"mid": mid, "trigger": f"inbox_{inbox_state}", **res})
            continue

        inbox_attempts = int((inbox_row or {}).get("attempts") or 0)
        if inbox_state == "queued" and inbox_attempts >= 3 and inbox_err and not progressed:
            res = notify_failure_once(
                state_dir, bot, mid,
                stage="桥入站反复阻塞（输入框未就绪或草稿残留）",
                detail=f"已重试 {inbox_attempts} 次仍阻塞：{inbox_err}",
                runtime=runtime,
                sender_fn=sender_fn,
                now=now_ts,
            )
            results.append({"mid": mid, "trigger": "inbox_queued_blocked", **res})
            continue

        if not progressed and act in {"idle", "cold", "unknown"} and (
            empty_prompt or inbox_state == "awaiting_confirmation"
        ):
            reason = (
                f"注入 {int(elapsed)} 秒后会话处于 {act} 且终端已退回空提示符、无 Stop/outbox 回传"
                if empty_prompt
                else f"注入 {int(elapsed)} 秒后会话处于 {act}，收件箱仍为 awaiting_confirmation 且零 outbox 活动"
            )
            res = notify_failure_once(
                state_dir, bot, mid,
                stage="派单后无开跑/静默中止",
                detail=reason,
                runtime=runtime,
                sender_fn=sender_fn,
                now=now_ts,
            )
            results.append({"mid": mid, "trigger": "silent_idle_abort", **res})
    return results


def resolve_open_return_route(
    state_dir: str | Path,
    bot: str,
    current_route: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """When a continuation answer lost its route, rebind to the sole open A2A request.

    Never overrides an explicit ``p2a-ext`` or ``a2a`` route, nor an active
    owner DM turn. Only recovers a missing/stale route when there is a single
    unambiguous open A2A request waiting for its automatic reply.
    """
    if isinstance(current_route, dict) and current_route.get("kind") in {"a2a", "p2a-ext"}:
        return current_route
    if isinstance(current_route, dict) and current_route.get("active") is True and current_route.get("kind") == "p2a":
        return current_route
    opens = open_requests(state_dir, bot)
    if len(opens) != 1:
        return current_route
    req = opens[0]
    return {
        "kind": "a2a",
        "peer": req["peer"],
        "mid": req["mid"],
        **({"dest": req["dest"]} if req.get("dest") else {}),
        **({"at": req["at"]} if req.get("at") else {}),
    }


def _registered_group_ids() -> set[str]:
    try:
        import registry
        data = registry.load_registry()
    except Exception:
        return set()
    ids: set[str] = set()
    for grp in (data.get("groups") or []):
        if isinstance(grp, dict) and grp.get("chat_id"):
            ids.add(str(grp["chat_id"]))
    for ctrl in (data.get("session_controls") or []):
        if isinstance(ctrl, dict) and ctrl.get("chat_id"):
            ids.add(str(ctrl["chat_id"]))
    for tenant in (data.get("tenants") or []):
        if isinstance(tenant, dict) and tenant.get("group_chat_id"):
            ids.add(str(tenant["group_chat_id"]))
    return ids


def _registered_agent_names() -> set[str]:
    try:
        import registry
        data = registry.load_registry()
    except Exception:
        return set()
    names: set[str] = set()
    for row in (data.get("agents") or []):
        if not isinstance(row, dict):
            continue
        for key in ("name", "display_name", "send_key"):
            val = str(row.get(key) or "").strip()
            if val:
                names.add(val.casefold())
    return names


def validate_group_send_mentions(
    *,
    bot: str,
    target: str,
    text: str,
    ats: list[str] | tuple[str, ...] | None,
    allow_unmentioned: bool = False,
    registered_groups: set[str] | None = None,
    registered_agents: set[str] | None = None,
) -> None:
    """Block un-mentioned group messages or dead plain-text ``@bot`` tags (Vuln C).

    Feishu ignores plain text ``@tb26-baseball`` unless accompanied by a real
    ``<at user_id="ou_...">`` mention (``--to-agent`` or ``--at``). Without a
    real mention, the target 0-seat/peer bridge never receives a mention event
    and silently misses the worker's report.
    """
    if allow_unmentioned or not str(target or "").startswith("oc_"):
        return
    if ats:
        return
    agents = registered_agents if registered_agents is not None else _registered_agent_names()
    for match in _LITERAL_AT_RE.finditer(str(text or "")):
        token = match.group(1)
        if token.casefold() in agents:
            raise RuntimeError(
                f"检测到正文包含纯文本 `@{token}` 但未附带真实飞书 @（mentions 为空，对方桥不会收件）。"
                f"请改用 `--to-agent {token}` 或补充 `--at <open_id>`。"
            )
    groups = registered_groups if registered_groups is not None else _registered_group_ids()
    if str(target) in groups:
        raise RuntimeError(
            f"禁止向已登记智能体协作群（{target}）发送不带 @ 的纯文本消息（0 号位与对端桥均不会触发收件，易导致结果漏收）。"
            "请改用 `--to-agent <目标智能体>` 或补充 `--at <open_id>`；如确需无 @ 广播请显式加 `--allow-unmentioned`。"
        )
