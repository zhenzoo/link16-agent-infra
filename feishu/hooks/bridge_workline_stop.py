#!/usr/bin/env python3
"""Synchronous Stop gate for the Link16 feishu-workline receipt.

The first missing receipt continues the model with one repair instruction.  A
second miss is converted into a visible red failure workline so the session can
finish without an infinite Stop loop or a silently untitled card.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import a2a_anti_loop  # noqa: E402
import session_work  # noqa: E402
import turn_delivery_guard  # noqa: E402


def _latest_assistant_preview(inp: dict) -> str:
    direct = inp.get("last_assistant_message")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    tp = inp.get("transcript_path")
    if not tp or not os.path.isfile(tp):
        return ""
    try:
        from jsonl_reply_extract import _assistant_texts
        with open(tp, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 65536))
            raw = fh.read().decode("utf-8", errors="replace")
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("type") == "assistant":
                texts = [t.strip() for t in _assistant_texts(rec) if t and t.strip()]
                if texts:
                    return "\n\n".join(texts)
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _read_stdin_json():
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    raw = stream.read()
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    return json.loads(text.lstrip("\ufeff")) if text.strip() else {}


def _stuck_delivery(bot, turn_key, state_dir):
    """本轮结束前再看一次：之前的回复有没有卡在 outbox 里没发出去。

    本轮最终回复要等模型停下后才由 hook 写出、再由 drainer 发送，模型自己看不到它的送达；
    但在它之前的回复（进度卡、上一轮的回复）此刻应当早已发完。有卡住的就拦一次，让模型
    当场查清再结束；同一轮只拦一次，第二次照常放行。
    """
    try:
        from bridge_userprompt import _delivery_context
        ctx = _delivery_context(bot, state_dir)
    except Exception:  # noqa: BLE001
        return ""
    if not ctx.startswith("Delivery check: STUCK"):
        return ""
    if not session_work.hold_for_delivery(bot, turn_key, state_dir=state_dir):
        return ""
    return ctx.replace("Before continuing this turn", "Before ending this turn")


def _zero_seat_report_block(bot: str, turn_key: str, state_dir: Path, latest: str, route: dict) -> str:
    if not latest or (route.get("kind") or "p2a") != "p2a":
        return ""
    from user_text import zero_seat_report_problems
    issues = zero_seat_report_problems(latest, bot=bot, route=route)
    if not issues:
        return ""
    guard_file = state_dir / f"zero-seat-report-stop-{bot}.json"
    count = 0
    try:
        prev = json.loads(guard_file.read_text(encoding="utf-8")) if guard_file.is_file() else {}
        if isinstance(prev, dict) and prev.get("turn_key") == turn_key:
            count = int(prev.get("count") or 0)
    except (OSError, ValueError):
        count = 0
    if count >= 2:
        return ""
    try:
        guard_file.parent.mkdir(parents=True, exist_ok=True)
        guard_file.write_text(json.dumps({"turn_key": turn_key, "count": count + 1}), encoding="utf-8")
    except OSError:
        pass
    return "zero-seat-report-fv\n" + "\n".join(issues[:12])


def main():
    bot = os.environ.get("FEISHU_BRIDGE_SESSION")
    if not bot or not session_work.enabled():
        return
    try:
        _inp = _read_stdin_json()
    except Exception:  # noqa: BLE001
        _inp = {}
    from bridge_env import nested_agent
    if nested_agent(_inp):
        return
    state_dir = Path(os.environ.get("FEISHU_BRIDGE_OUTBOX_DIR") or
                     (Path(__file__).resolve().parents[2] / "_autopilot"))
    route = turn_delivery_guard.read_route(state_dir, bot)
    if not isinstance(route, dict):
        return
    latest = _latest_assistant_preview(_inp)
    is_internal_wakeup = a2a_anti_loop.is_claude_internal_wakeup(_inp.get("transcript_path"))
    if a2a_anti_loop.should_suppress_no_reply(latest, route, internal_wakeup=is_internal_wakeup):
        return
    turn_key = str(route.get("turn_key") or "")
    reason = ""
    if route.get("workline_gate") == session_work.GATE_CONTRACT:
        reason = session_work.request_stop_repair(bot, turn_key, state_dir=state_dir)
        if not reason:
            reason = _stuck_delivery(bot, turn_key, state_dir)
    if not reason:
        reason = a2a_anti_loop.check_p2a_no_reply_stop_gate(
            state_dir, bot, turn_key, latest, route, internal_wakeup=is_internal_wakeup,
        )
    if not reason:
        reason = _zero_seat_report_block(bot, turn_key, state_dir, latest, route)
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        from bridge_env import force_utf8_std
        force_utf8_std()
    except Exception:  # noqa: BLE001
        pass
    main()
