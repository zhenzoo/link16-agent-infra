#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Legacy Codex Stop hook: write the final assistant message to the outbox.

Codex exposes `last_assistant_message` in the Stop hook payload. Use that stable
hook contract instead of parsing Codex JSONL transcripts. App-server workers
use their typed final item instead and suppress this hook.
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import a2a_anti_loop  # noqa: E402
import turn_delivery_guard  # noqa: E402
import session_work  # noqa: E402


def _read_stdin_json():
    """Decode hook payload bytes as UTF-8, independent of Windows ANSI locale."""
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    raw = stream.read()
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    return json.loads(text.lstrip("\ufeff"))


def main():
    bot = os.environ.get("FEISHU_BRIDGE_SESSION")
    try:
        inp = _read_stdin_json()
    except Exception:  # noqa: BLE001
        return
    from bridge_env import nested_agent
    if nested_agent(inp):
        return  # bot 里再起的智能体不是 bot 本身

    answer = inp.get("last_assistant_message")
    outdir = Path(os.environ.get("FEISHU_BRIDGE_OUTBOX_DIR") or (Path.cwd() / "_autopilot"))
    active_route = turn_delivery_guard.read_route(outdir, bot) if bot else None
    public_route = turn_delivery_guard.public_route(active_route) if isinstance(active_route, dict) else None
    is_internal_wakeup = bool(isinstance(active_route, dict) and active_route.get("internal_wakeup"))
    if bot and isinstance(answer, str) and a2a_anti_loop.should_suppress_no_reply(
        answer, public_route, internal_wakeup=is_internal_wakeup
    ):
        if os.environ.get("FEISHU_CODEX_EVENT_STREAM") != "1":
            reason = (
                "internal_wakeup_no_reply"
                if (is_internal_wakeup and a2a_anti_loop.is_p2a_route(public_route))
                else "explicit_no_reply"
            )
            a2a_anti_loop.record_audit(
                outdir,
                bot,
                event="no_reply_suppressed",
                route=public_route,
                reason=reason,
                text=answer,
                runtime="codex",
            )
            turn_delivery_guard.compare_and_clear(
                outdir, bot, (active_route or {}).get("turn_key")
            )
        return

    if bot and isinstance(answer, str) and a2a_anti_loop.should_block_p2a_no_reply(
        answer, public_route, internal_wakeup=is_internal_wakeup
    ):
        turn_key = str((active_route or {}).get("turn_key") or inp.get("turn_id") or "")
        gate_reason = a2a_anti_loop.check_p2a_no_reply_stop_gate(
            outdir, bot, turn_key, answer, public_route, internal_wakeup=is_internal_wakeup,
        )
        if gate_reason:
            print(json.dumps({"decision": "block", "reason": gate_reason}, ensure_ascii=False))
            return

    if isinstance(answer, str) and answer.strip():
        from user_text import stop_feedback
        feedback = stop_feedback(answer, bot=bot, route=public_route)
        if feedback:
            print(json.dumps(feedback, ensure_ascii=False))
            if feedback.get("decision") == "block":
                return
    if not bot:
        return

    if os.environ.get("FEISHU_CODEX_EVENT_STREAM") == "1":
        # The app-server observer receives the authoritative typed final item.
        # Suppress both root and child Stop hooks so account-specific hook
        # configuration cannot cause either final loss or duplicate delivery.
        return

    if session_work.delivery_work(bot, {"route": active_route or {}}, outdir) is False:
        return
    text = (inp.get("last_assistant_message") or "").strip()
    if not text:
        return
    if text == "LINK16_APP_SERVER_READY":
        return

    if a2a_anti_loop.should_block_p2a_no_reply(text, public_route, internal_wakeup=is_internal_wakeup):
        a2a_anti_loop.record_audit(
            outdir,
            bot,
            event="p2a_no_reply_blocked",
            route=public_route,
            reason="p2a_no_reply_forbidden",
            text=text,
            runtime="codex",
        )
        text = a2a_anti_loop.P2A_NO_REPLY_FALLBACK_ALERT

    text += "\n\n---\n✅ 已完成"
    rec = {
        "kind": "answer",
        "ts": int(time.time()),
        "session": inp.get("session_id", ""),
        "anchor": inp.get("turn_id"),
        "text": text,
    }
    # UserPromptSubmit parses the route envelope from this exact turn. Pin the
    # route into the answer record before the asynchronous drainer sees a later
    # turn, matching the Claude bridge's per-turn routing guarantee.
    try:
        active_route = json.loads((outdir / f"bridge-turn-route-{bot}.json").read_text(encoding="utf-8"))
        if isinstance(active_route, dict):
            rec["route"] = turn_delivery_guard.public_route(active_route)
            rec["turn_key"] = active_route.get("turn_key")
            rec["workline_gate"] = active_route.get("workline_gate")
    except (OSError, ValueError):
        active_route = None
        pass
    outbox = outdir / f"bridge-outbox-{bot}.jsonl"
    try:
        outbox.parent.mkdir(parents=True, exist_ok=True)
        with open(outbox, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        return
    turn_delivery_guard.compare_and_clear(
        outdir, bot, (active_route or {}).get("turn_key")
    )


if __name__ == "__main__":
    try:                       # PLAN-929：同上。hooks/ 不在 sys.path 上，先把 feishu/ 加进去
        import sys as _s
        from pathlib import Path as _P
        _s.path.insert(0, str(_P(__file__).resolve().parents[1]))
        from bridge_env import force_utf8_std as _f8; _f8()
    except Exception:          # noqa: BLE001
        pass
    main()
