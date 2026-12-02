#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bounded in-place auto-continue state machine for Antigravity CLI (agy).

When Antigravity CLI aborts a turn due to a classified transient upstream
network blip (e.g. TLS handshake timeout, streamGenerateContent EOF, or
``There was a network issue connecting to the server``), the session context
remains intact. Instead of aborting/closing or disturbing the owner, Link16:

  1. Records a bounded retry budget in ``bridge-agy-net-retry-<bot>.json``
     (max 2 retries per incident with 5s -> 15s backoff) and keeps the
     original Feishu return route pinned.
  2. Lets ``feishu_bridge.py`` inject ``继续`` in-place once the backoff
     elapses, provided the session is still alive and neither the owner nor
     0-seat already resumed/stopped/closed it.
  3. Immediately aborts and reports honestly when the error is non-recoverable
     (OAuth/auth/eligibility, quota/429, permission, policy, crash) or when
     the 2-retry budget is exhausted.

Every transition is appended to ``bridge-agy-net-retry-audit-<bot>.jsonl``
for post-hoc auditing without leaking secrets or raw payloads.
"""
from __future__ import annotations

import json
import os
import re
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

import bridge_injection

CONTRACT = "agy-net-retry-v1"
CAP_CONTRACT = "agy-autocontinue-cap-v1"
MAX_RETRIES = 2
BACKOFF_SECONDS: tuple[float, ...] = (5.0, 15.0)
CONTINUE_TEXT = "继续"
CAP_TTL_SEC = 90.0
STALE_PENDING_SEC = 180.0
DISPATCHED_TTL_SEC = 45.0
SURFACE_RETRY_DELAY_SEC = 3.0
MAX_SURFACE_WAITS = 3

_CONTINUE_PROMPT_RE = re.compile(
    r"^\s*(?:继续|继续执行|continue)(?:[。！!.,，\s]*)$",
    re.IGNORECASE,
)


def state_path(state_dir: str | Path, bot: str) -> Path:
    return Path(state_dir) / f"bridge-agy-net-retry-{bot}.json"


def audit_path(state_dir: str | Path, bot: str) -> Path:
    return Path(state_dir) / f"bridge-agy-net-retry-audit-{bot}.jsonl"


def capability_path(state_dir: str | Path, bot: str) -> Path:
    return Path(state_dir) / f"bridge-agy-autocontinue-cap-{bot}.json"


def is_continue_prompt(text: str | None) -> bool:
    """True only for a bare in-place continuation prompt without new instructions."""
    raw = str(text or "").strip()
    if not raw or "[飞书" in raw:
        return False
    return _CONTINUE_PROMPT_RE.fullmatch(raw) is not None


def touch_bridge_capability(state_dir: str | Path, bot: str, *, now: float | None = None) -> None:
    """Advertise that the live bridge process polls and executes AGY auto-continue."""
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    payload = {
        "contract": CAP_CONTRACT,
        "bot": bot,
        "pid": os.getpid(),
        "ts": time.time() if now is None else float(now),
        "max_retries": MAX_RETRIES,
        "backoff_seconds": list(BACKOFF_SECONDS),
    }
    try:
        bridge_injection.atomic_write_json(capability_path(sd, bot), payload)
    except OSError:
        pass


def clear_bridge_capability(state_dir: str | Path, bot: str) -> None:
    try:
        capability_path(state_dir, bot).unlink(missing_ok=True)
    except OSError:
        pass


def bridge_supports_auto_continue(
    state_dir: str | Path,
    bot: str,
    *,
    now: float | None = None,
    ttl_sec: float = CAP_TTL_SEC,
) -> bool:
    """True when an updated bridge process recently refreshed its capability heartbeat.

    Uses a heartbeat timestamp rather than cross-process PID probing so hooks
    running at Medium Integrity work reliably with High Integrity bridges on
    Windows UAC.
    """
    path = capability_path(state_dir, bot)
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("contract") != CAP_CONTRACT:
        return False
    ts = float(data.get("ts") or 0.0)
    now_ts = time.time() if now is None else float(now)
    return ts > 0 and (now_ts - ts) <= float(ttl_sec)


def _read_state_unlocked(state_dir: str | Path, bot: str) -> dict[str, Any] | None:
    path = state_path(state_dir, bot)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("contract") != CONTRACT:
        return None
    return data


def _write_state_unlocked(state_dir: str | Path, bot: str, data: dict[str, Any]) -> None:
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    bridge_injection.atomic_write_json(state_path(sd, bot), data)


def _remove_state_unlocked(state_dir: str | Path, bot: str) -> None:
    try:
        state_path(state_dir, bot).unlink(missing_ok=True)
    except OSError:
        pass


def _append_audit(state_dir: str | Path, bot: str, event: str, **fields: Any) -> None:
    path = audit_path(state_dir, bot)
    row = {
        "ts": round(time.time(), 3),
        "bot": bot,
        "event": event,
        **{k: v for k, v in fields.items() if v is not None},
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_state(state_dir: str | Path, bot: str) -> dict[str, Any] | None:
    return _read_state_unlocked(state_dir, bot)


def has_active_retry(state_dir: str | Path, bot: str, *, now: float | None = None) -> bool:
    """True while a bounded auto-continue is waiting for backoff or actively dispatching."""
    st = _read_state_unlocked(state_dir, bot)
    if not st:
        return False
    status = str(st.get("status") or "")
    now_ts = time.time() if now is None else float(now)
    if status == "pending":
        next_at = float(st.get("next_retry_at") or 0.0)
        return next_at > 0 and (now_ts - next_at) <= STALE_PENDING_SEC
    if status == "dispatched":
        disp_at = float(st.get("dispatched_at") or st.get("updated_at") or 0.0)
        return disp_at > 0 and (now_ts - disp_at) <= DISPATCHED_TTL_SEC
    return False


def on_transient_error(
    state_dir: str | Path,
    bot: str,
    *,
    conversation_id: str,
    user_step: int,
    route: dict[str, Any] | None,
    turn_key: str | None = None,
    workline_gate: str | None = None,
    error_code: str = "",
    error_summary: str = "",
    max_retries: int = MAX_RETRIES,
    backoff_seconds: tuple[float, ...] = BACKOFF_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """Advance retry budget for a classified transient network error on Stop.

    Returns ``{"action": "retry" | "exhausted" | "duplicate", ...}``.
    Budget accumulates across in-place ``继续`` retries within the same
    incident (same ``conversation_id``) and only resets on a clean success
    or a brand-new non-``继续`` user turn.
    """
    now_ts = time.time() if now is None else float(now)
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    cid = str(conversation_id or "")

    with bridge_injection.injection_lock(sd, "agy-net-retry", bot):
        cur = _read_state_unlocked(sd, bot)
        same_incident = bool(
            cur
            and str(cur.get("conversation_id") or "") == cid
            and cur.get("status") in {"pending", "dispatched", "in_progress", "in_progress_manual"}
        )
        if same_incident and cur.get("last_error_user_step") == user_step:
            return {
                "action": "duplicate",
                "attempt": int(cur.get("attempts") or 0),
                "max_retries": int(cur.get("max_retries") or max_retries),
                "route": deepcopy(cur.get("route")),
                "error_summary": str(cur.get("error_summary") or error_summary),
            }

        prev_attempts = int(cur.get("attempts") or 0) if same_incident else 0
        preserved_route = (
            deepcopy(cur.get("route"))
            if (same_incident and isinstance(cur.get("route"), dict))
            else (deepcopy(route) if isinstance(route, dict) else {"kind": "p2a"})
        )
        root_turn_key = (
            str(cur.get("root_turn_key") or turn_key or "")
            if same_incident
            else str(turn_key or "")
        )
        root_user_step = (
            int(cur.get("root_user_step"))
            if (same_incident and isinstance(cur.get("root_user_step"), int))
            else int(user_step)
        )
        preserved_gate = (
            cur.get("workline_gate") if same_incident else workline_gate
        )

        eff_max = (
            min(int(cur.get("max_retries") or max_retries), int(max_retries))
            if same_incident
            else int(max_retries)
        )
        if prev_attempts >= eff_max:
            _remove_state_unlocked(sd, bot)
            _append_audit(
                sd, bot, "exhausted",
                conversation_id=cid,
                root_user_step=root_user_step,
                user_step=user_step,
                attempts=prev_attempts,
                max_retries=eff_max,
                error_code=error_code,
                error_summary=error_summary,
                route_kind=(preserved_route or {}).get("kind"),
            )
            return {
                "action": "exhausted",
                "attempts": prev_attempts,
                "max_retries": eff_max,
                "route": preserved_route,
                "error_summary": error_summary,
            }

        attempt = prev_attempts + 1
        idx = min(attempt - 1, max(0, len(backoff_seconds) - 1))
        delay = float(backoff_seconds[idx]) if backoff_seconds else 5.0
        next_state = {
            "contract": CONTRACT,
            "bot": bot,
            "conversation_id": cid,
            "root_turn_key": root_turn_key,
            "root_user_step": root_user_step,
            "last_error_user_step": int(user_step),
            "attempts": attempt,
            "max_retries": eff_max,
            "status": "pending",
            "delay_sec": delay,
            "next_retry_at": now_ts + delay,
            "surface_waits": 0,
            "error_code": error_code,
            "error_summary": error_summary,
            "route": preserved_route,
            "workline_gate": preserved_gate,
            "created_at": float(cur.get("created_at") or now_ts) if same_incident else now_ts,
            "updated_at": now_ts,
        }
        _write_state_unlocked(sd, bot, next_state)
        _append_audit(
            sd, bot, "scheduled",
            conversation_id=cid,
            root_user_step=root_user_step,
            user_step=user_step,
            attempt=attempt,
            max_retries=eff_max,
            delay_sec=delay,
            error_code=error_code,
            error_summary=error_summary,
            route_kind=(preserved_route or {}).get("kind"),
        )
        return {
            "action": "retry",
            "attempt": attempt,
            "max_retries": eff_max,
            "delay_sec": delay,
            "next_retry_at": next_state["next_retry_at"],
            "route": preserved_route,
            "error_summary": error_summary,
        }


def record_hard_error(
    state_dir: str | Path,
    bot: str,
    *,
    conversation_id: str,
    user_step: int,
    error_code: str,
    error_summary: str,
) -> None:
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    with bridge_injection.injection_lock(sd, "agy-net-retry", bot):
        _remove_state_unlocked(sd, bot)
    _append_audit(
        sd, bot, "skipped_hard_error",
        conversation_id=str(conversation_id or ""),
        user_step=int(user_step),
        error_code=error_code,
        error_summary=error_summary,
    )


def on_new_user_turn(
    state_dir: str | Path,
    bot: str,
    *,
    conversation_id: str,
    prompt: str,
    has_explicit_route: bool = False,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Handle PreInvocation start: restore pinned route on ``继续``, reset on new task."""
    now_ts = time.time() if now is None else float(now)
    sd = Path(state_dir)
    if not state_path(sd, bot).is_file():
        return None
    cid = str(conversation_id or "")
    with bridge_injection.injection_lock(sd, "agy-net-retry", bot):
        cur = _read_state_unlocked(sd, bot)
        if not cur:
            return None
        same_cid = (not cid) or (str(cur.get("conversation_id") or "") == cid)
        if is_continue_prompt(prompt) and same_cid:
            prev_status = str(cur.get("status") or "")
            if prev_status in {"pending", "dispatched", "in_progress", "in_progress_manual"}:
                manual = prev_status == "pending"
                cur["status"] = "in_progress_manual" if manual else "in_progress"
                cur["resumed_at"] = now_ts
                cur["updated_at"] = now_ts
                _write_state_unlocked(sd, bot, cur)
                _append_audit(
                    sd, bot,
                    "superseded_by_manual_continue" if manual else "claimed_auto_continue",
                    conversation_id=cid,
                    attempt=cur.get("attempts"),
                    prev_status=prev_status,
                )
                if not has_explicit_route and isinstance(cur.get("route"), dict):
                    return deepcopy(cur["route"])
                return None

        # A distinct prompt or different conversation supersedes the old incident.
        _remove_state_unlocked(sd, bot)
        _append_audit(
            sd, bot, "superseded_by_new_turn",
            conversation_id=cid,
            prev_conversation_id=cur.get("conversation_id"),
            prev_attempts=cur.get("attempts"),
            prev_status=cur.get("status"),
        )
        return None


def on_success(
    state_dir: str | Path,
    bot: str,
    *,
    conversation_id: str,
) -> bool:
    """Clear retry state once the resumed turn finishes cleanly."""
    sd = Path(state_dir)
    if not state_path(sd, bot).is_file():
        return False
    cid = str(conversation_id or "")
    with bridge_injection.injection_lock(sd, "agy-net-retry", bot):
        cur = _read_state_unlocked(sd, bot)
        if not cur:
            return False
        if cid and cur.get("conversation_id") and str(cur.get("conversation_id")) != cid:
            return False
        attempts = int(cur.get("attempts") or 0)
        _remove_state_unlocked(sd, bot)
    _append_audit(
        sd, bot, "resolved_on_success",
        conversation_id=cid,
        attempts=attempts,
    )
    return True


def clear(state_dir: str | Path, bot: str, *, reason: str = "command") -> bool:
    """Cancel any pending/in-flight retry when /stop, /close, /new, /clear, /account runs."""
    sd = Path(state_dir)
    if not state_path(sd, bot).is_file():
        return False
    with bridge_injection.injection_lock(sd, "agy-net-retry", bot):
        cur = _read_state_unlocked(sd, bot)
        if not cur:
            return False
        _remove_state_unlocked(sd, bot)
    _append_audit(
        sd, bot, "cleared_by_command",
        reason=reason,
        conversation_id=cur.get("conversation_id"),
        prev_status=cur.get("status"),
        attempts=cur.get("attempts"),
    )
    return True


def peek_due_retry(state_dir: str | Path, bot: str, *, now: float | None = None) -> dict[str, Any] | None:
    """Lock-free cheap check for the bridge polling loop."""
    st = _read_state_unlocked(state_dir, bot)
    if not st or st.get("status") != "pending":
        return None
    now_ts = time.time() if now is None else float(now)
    next_at = float(st.get("next_retry_at") or 0.0)
    if now_ts < next_at:
        return None
    kind = "stale" if (now_ts - next_at) > STALE_PENDING_SEC else "due"
    return {"kind": kind, **deepcopy(st)}


def claim_due_retry(state_dir: str | Path, bot: str, *, now: float | None = None) -> dict[str, Any] | None:
    """Atomically claim a due pending retry for injection, or expire a stale one."""
    sd = Path(state_dir)
    if not state_path(sd, bot).is_file():
        return None
    now_ts = time.time() if now is None else float(now)
    with bridge_injection.injection_lock(sd, "agy-net-retry", bot):
        cur = _read_state_unlocked(sd, bot)
        if not cur or cur.get("status") != "pending":
            return None
        next_at = float(cur.get("next_retry_at") or 0.0)
        if now_ts < next_at:
            return None
        if (now_ts - next_at) > STALE_PENDING_SEC:
            _remove_state_unlocked(sd, bot)
            _append_audit(
                sd, bot, "expired_stale",
                conversation_id=cur.get("conversation_id"),
                attempt=cur.get("attempts"),
                overdue_sec=round(now_ts - next_at, 1),
            )
            return {"kind": "stale", **deepcopy(cur)}
        cur["status"] = "dispatched"
        cur["dispatched_at"] = now_ts
        cur["updated_at"] = now_ts
        _write_state_unlocked(sd, bot, cur)
        _append_audit(
            sd, bot, "dispatched",
            conversation_id=cur.get("conversation_id"),
            attempt=cur.get("attempts"),
            max_retries=cur.get("max_retries"),
            delay_sec=cur.get("delay_sec"),
        )
        return {"kind": "due", **deepcopy(cur)}


def requeue_surface_busy(
    state_dir: str | Path,
    bot: str,
    *,
    conversation_id: str,
    retry_delay: float = SURFACE_RETRY_DELAY_SEC,
    max_surface_waits: int = MAX_SURFACE_WAITS,
    now: float | None = None,
) -> bool:
    """Re-schedule a short wait when the TUI composer is momentarily busy/redrawing."""
    sd = Path(state_dir)
    now_ts = time.time() if now is None else float(now)
    with bridge_injection.injection_lock(sd, "agy-net-retry", bot):
        cur = _read_state_unlocked(sd, bot)
        if not cur or str(cur.get("conversation_id") or "") != str(conversation_id or ""):
            return False
        waits = int(cur.get("surface_waits") or 0)
        if waits >= int(max_surface_waits):
            return False
        cur["surface_waits"] = waits + 1
        cur["status"] = "pending"
        cur["next_retry_at"] = now_ts + float(retry_delay)
        cur["updated_at"] = now_ts
        _write_state_unlocked(sd, bot, cur)
    _append_audit(
        sd, bot, "requeued_surface_busy",
        conversation_id=conversation_id,
        surface_wait=waits + 1,
        retry_delay=retry_delay,
    )
    return True


def mark_superseded(state_dir: str | Path, bot: str, *, reason: str = "already_active") -> None:
    sd = Path(state_dir)
    with bridge_injection.injection_lock(sd, "agy-net-retry", bot):
        cur = _read_state_unlocked(sd, bot)
        if not cur:
            return
        cur["status"] = "in_progress_manual"
        cur["updated_at"] = time.time()
        _write_state_unlocked(sd, bot, cur)
    _append_audit(sd, bot, "superseded", reason=reason, conversation_id=cur.get("conversation_id"))


def mark_dispatch_failed(state_dir: str | Path, bot: str, *, reason: str) -> None:
    sd = Path(state_dir)
    with bridge_injection.injection_lock(sd, "agy-net-retry", bot):
        cur = _read_state_unlocked(sd, bot)
        _remove_state_unlocked(sd, bot)
    _append_audit(
        sd, bot, "dispatch_failed",
        reason=str(reason or "")[:200],
        conversation_id=(cur or {}).get("conversation_id"),
        attempt=(cur or {}).get("attempts"),
    )


def format_exhausted_summary(*, attempts: int, max_retries: int, summary: str) -> str:
    detail = f"{summary}；" if summary else ""
    return f"{detail}已自动原位续跑 {attempts}/{max_retries} 次仍未恢复"


def format_hard_error_summary(*, summary: str) -> str:
    detail = summary or "非网络错误"
    return f"{detail}，不自动续跑"


def format_no_bridge_cap_summary(*, summary: str) -> str:
    detail = summary or "瞬时网络抖动"
    return f"{detail}；当前桥进程尚未重启启用自动续跑，可原位发「继续」续跑"


def format_dispatch_failed_notice(*, attempt: int, max_retries: int, summary: str, reason: str) -> str:
    detail = f"{summary}；" if summary else ""
    why = str(reason or "会话不可注入")[:120]
    return (
        f"⚠️ Antigravity 本轮执行出错（{detail}第 {attempt}/{max_retries} 次自动原位续跑未成功："
        f"{why}），未完成。可先检查现场或原位发「继续」。"
    )
