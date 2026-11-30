#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified four-platform PreToolUse hook enforcing 0-seat anti-self-execution.

Env-scoped to ``FEISHU_BRIDGE_SESSION`` and only active when that bot is a
registered 0-seat in ``session_controls``. Non-0-seat bots and interactive
sessions immediately exit with an allow response.

Supports the native PreToolUse hook contracts of all four Link16 platforms:
  - ``agy``    : reads ``toolCall.{name,arguments}``, emits ``{"decision": "allow"|"deny", ...}``.
  - ``claude`` : reads ``tool_name``/``tool_input``, emits ``hookSpecificOutput.permissionDecision``.
  - ``codex``  : reads ``tool_name``/``tool_input``, emits block JSON + exit 2 on deny.
  - ``kimi``   : reads ``tool_name``/``tool_input``, prints reason to stderr + exit 2 on deny.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

FEISHU_DIR = Path(__file__).resolve().parents[1]
if str(FEISHU_DIR) not in sys.path:
    sys.path.insert(0, str(FEISHU_DIR))

import bridge_env  # noqa: E402
import zero_seat_guard  # noqa: E402


def _read_stdin_json() -> dict:
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    raw = stream.read()
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    if not text.strip():
        return {}
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _state_dir() -> Path:
    d = os.environ.get("FEISHU_BRIDGE_OUTBOX_DIR")
    if d and os.path.isdir(d):
        return Path(d)
    return FEISHU_DIR / "_state"


def _detect_runtime(explicit: str | None, payload: dict) -> str:
    if explicit:
        return explicit.strip().lower()
    if isinstance(payload.get("toolCall"), dict):
        return "agy"
    if payload.get("client_type") == "kimi_code_cli":
        return "kimi"
    if payload.get("thread_id") and not payload.get("hook_event_name"):
        return "codex"
    return "claude"


def _extract_tool(runtime: str, payload: dict) -> tuple[str, dict]:
    if runtime == "agy" or isinstance(payload.get("toolCall"), dict):
        tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        name = str(tc.get("name") or "")
        # Antigravity CLI PreToolUse contract sends toolCall.args (fallback: arguments).
        args = tc.get("args") if tc.get("args") is not None else tc.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"raw": args}
        return name, args if isinstance(args, dict) else {}
    name = str(payload.get("tool_name") or "")
    args = payload.get("tool_input")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {"raw": args}
    return name, args if isinstance(args, dict) else {}


def _emit_allow(runtime: str) -> int:
    if runtime == "agy":
        print(json.dumps({"decision": "allow"}, ensure_ascii=False))
    return 0


def _emit_deny(runtime: str, reason: str) -> int:
    if runtime == "agy":
        print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
        return 0
    if runtime == "kimi":
        print(reason, file=sys.stderr)
        return 2
    if runtime == "codex":
        print(json.dumps({
            "decision": "block",
            "reason": reason,
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            },
        }, ensure_ascii=False))
        print(reason, file=sys.stderr)
        return 2
    # Claude Code canonical PreToolUse deny JSON (exit 0 so Claude treats it as policy deny, not hook crash).
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--runtime", choices=["agy", "claude", "codex", "kimi"], default=None)
    args, _unknown = ap.parse_known_args(argv)

    payload = _read_stdin_json()
    runtime = _detect_runtime(args.runtime, payload)

    bot = os.environ.get("FEISHU_BRIDGE_SESSION")
    if not bot or bridge_env.nested_agent(payload):
        return _emit_allow(runtime)

    tool_name, tool_args = _extract_tool(runtime, payload)
    if not tool_name:
        return _emit_allow(runtime)

    result = zero_seat_guard.evaluate_tool_call(bot, tool_name, tool_args)
    if result.get("action") in {"deny", "warn"}:
        summary = (
            str(tool_args.get("CommandLine") or tool_args.get("command") or tool_args.get("Path") or tool_args.get("file_path") or "")
        )
        zero_seat_guard.append_audit(
            _state_dir(), bot, runtime=runtime, tool_name=tool_name, result=result, summary=summary,
        )
    if not result.get("allow", True):
        return _emit_deny(runtime, str(result.get("reason") or "0 号位防自做约束已拦截本次工具调用"))
    return _emit_allow(runtime)


if __name__ == "__main__":
    try:
        bridge_env.force_utf8_std()
    except Exception:
        pass
    raise SystemExit(main())
