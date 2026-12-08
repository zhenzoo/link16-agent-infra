#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Four-platform wmux composer draft classification and safe owner-draft clearing."""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

_BRIDGE_ENVELOPE_RE = re.compile(
    r"\[(?:飞书(?:[\s_]|$)|桥转交)"
    r"|\broute=(?:p2a|p2a-ext|a2a)\b"
    r"|\bmid=om_[A-Za-z0-9_-]+"
    r"|\[Pasted\s+(?:text|Content)\b",
    re.IGNORECASE,
)
_MACHINE_AGENT_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:tb|tx|tuf|mac|win|pc)\d{2}-[a-z0-9][a-z0-9_-]*",
    re.IGNORECASE,
)
_AGENT_ARROW_ROUTE_RE = re.compile(
    r"(?<![A-Za-z0-9_])[a-z0-9][a-z0-9_-]{1,30}\s*(?:→|->|⇒)\s*[a-z0-9][a-z0-9_-]{1,30}",
    re.IGNORECASE,
)
_BRIDGE_DISPATCH_PREFIX_RE = re.compile(
    r"^\s*(?:\[CRON\b|定时任务[\s：:]|(?:新)?派单\s+[a-z]{3}\d{2}-[a-z0-9_-]+)",
    re.IGNORECASE,
)
_CLAUDE_PROMPT_RE = re.compile(r"(?m)^(?:─{4,}[ \t]*\r?\n)?[ \t]*(?:─+[ \t]*)?❯(?:[ \t]|$)")
_CLAUDE_DIVIDER_RE = re.compile(r"(?m)^─{4,}[ \t]*$")
_CLAUDE_EMPTY_PLACEHOLDER_RE = re.compile(
    r'^(?:Try\s+[""“].*|[Pp]ress\s+up\s+to\s+edit\s+queued\s+messages.*|Type\s+a\s+message\.\.\.)$',
    re.DOTALL,
)
_KIMI_PROMPT_RE = re.compile(r"(?m)^[ \t]*│[ \t]*>(?:[ \t]|$)")
_KIMI_BOX_END_RE = re.compile(r"(?m)^[ \t]*╰─+╯[ \t]*$")
_KIMI_EMPTY_PLACEHOLDER_RE = re.compile(
    r"^(?:Ask\s+anything\.\.\.|Type\s+(?:your|a)\s+message\.\.\.|Message\s+Kimi\.\.\.)$",
    re.IGNORECASE,
)
_TURN_BODY_AFTER_DIVIDER_RE = re.compile(
    r"(?m)^\s*(?:[○●▸✻✽✶✳✴✵✷✢✣✤✥⧗]\s+|⚠\s+)",
)

_CLEAR_LINE_RAW = "\x05\x15"
_CLEAR_ALT_RAW = "\x01\x0b\x15"
_CLEAR_MULTILINE_STEP_RAW = "\x05\x15\x7f"
_BRACKETED_PASTE_END_RAW = "\x1b[201~"

OWNER_DRAFT_CLEAR_AUDIT_PREFIX = "bridge-cleared-drafts-"


def _load_registered_agent_names(bot_name: str | None = None, known_agents: list[str] | set[str] | None = None) -> set[str]:
    names: set[str] = set()
    if bot_name and str(bot_name).strip():
        names.add(str(bot_name).strip().casefold())
    if known_agents is not None:
        for item in known_agents:
            val = str(item or "").strip().casefold()
            if len(val) >= 3:
                names.add(val)
        return names
    try:
        import registry
        for entry in registry.load_agents():
            if not isinstance(entry, dict):
                continue
            for key in ("name", "at_name", "send_key"):
                val = str(entry.get(key) or "").strip().casefold()
                if len(val) >= 3:
                    names.add(val)
            for alias in entry.get("aliases") or ():
                val = str(alias or "").strip().casefold()
                if len(val) >= 3:
                    names.add(val)
    except Exception:
        pass
    return names


def classify_composer_draft(
    draft: str,
    *,
    bot_name: str | None = None,
    known_agents: list[str] | set[str] | None = None,
) -> tuple[str, str]:
    text = str(draft or "").strip()
    if not text:
        return "empty", "empty"
    if _BRIDGE_ENVELOPE_RE.search(text):
        return "bridge", "bridge_envelope_or_folded_paste"
    if _MACHINE_AGENT_ID_RE.search(text):
        return "bridge", "machine_agent_id"
    if _AGENT_ARROW_ROUTE_RE.search(text):
        return "bridge", "agent_arrow_route"
    if _BRIDGE_DISPATCH_PREFIX_RE.search(text):
        return "bridge", "bridge_dispatch_or_cron_prefix"

    first_line = text.splitlines()[0].strip()
    first_cf = first_line.casefold()
    text_cf = text.casefold()
    agent_names = _load_registered_agent_names(bot_name=bot_name, known_agents=known_agents)
    for name in agent_names:
        escaped = re.escape(name)
        if re.match(rf"^@?{escaped}(?:$|[\s:：→\->（(【\[,，])", first_cf):
            return "bridge", f"registered_agent_prefix:{name}"
        if re.search(rf"(?:^|[\s@]){escaped}\s*(?:→|->|⇒)|(?:→|->|⇒)\s*@?{escaped}(?:$|[\s:：])", text_cf):
            return "bridge", f"registered_agent_route:{name}"
    return "owner", "no_bridge_markers"


def _claude_composer_draft(screen: str) -> str | None:
    if not screen:
        return None
    starts = list(_CLAUDE_PROMPT_RE.finditer(screen))
    if not starts:
        return None
    tail = screen[starts[-1].end():]
    end_match = _CLAUDE_DIVIDER_RE.search(tail)
    if not end_match:
        inline = tail.splitlines()[0].strip() if tail else ""
        if inline == "" or _CLAUDE_EMPTY_PLACEHOLDER_RE.fullmatch(inline):
            return ""
        return None
    after_divider = tail[end_match.end():]
    if _TURN_BODY_AFTER_DIVIDER_RE.search(after_divider):
        return None
    body = tail[:end_match.start()].strip()
    if not body or _CLAUDE_EMPTY_PLACEHOLDER_RE.fullmatch(body):
        return ""
    return body


def _kimi_composer_draft(screen: str) -> str | None:
    if not screen:
        return None
    starts = list(_KIMI_PROMPT_RE.finditer(screen))
    if not starts:
        return None
    tail = screen[starts[-1].end():]
    end_match = _KIMI_BOX_END_RE.search(tail)
    if not end_match:
        return None
    raw_lines = tail[:end_match.start()].splitlines()
    cleaned_lines: list[str] = []
    for idx, line in enumerate(raw_lines):
        item = line.rstrip()
        if idx > 0:
            item = re.sub(r"^[ \t]*│[ \t]?", "", item)
        if item.endswith("│"):
            item = item[:-1].rstrip()
        cleaned_lines.append(item.strip() if idx == 0 else item.rstrip())
    body = "\n".join(cleaned_lines).strip()
    if not body or _KIMI_EMPTY_PLACEHOLDER_RE.fullmatch(body):
        return ""
    return body


def extract_composer_draft(
    runtime: str,
    screen: str,
    *,
    agy_draft_fn: Callable[[str], str | None] | None = None,
    agy_empty_fn: Callable[[str], bool] | None = None,
    codex_draft_fn: Callable[[str], str | None] | None = None,
    codex_empty_fn: Callable[[str], bool] | None = None,
) -> str | None:
    rt = str(runtime or "").strip().lower()
    if rt == "agy":
        if agy_empty_fn and agy_empty_fn(screen):
            return ""
        if agy_draft_fn:
            return agy_draft_fn(screen)
        return None
    if rt == "codex":
        if codex_empty_fn and codex_empty_fn(screen):
            return ""
        if codex_draft_fn:
            return codex_draft_fn(screen)
        import cron_delivery
        if cron_delivery.empty_composer(screen):
            return ""
        return cron_delivery._draft(screen)
    if rt == "claude":
        return _claude_composer_draft(screen)
    if rt == "kimi":
        return _kimi_composer_draft(screen)
    return None


def composer_is_empty(
    runtime: str,
    screen: str,
    *,
    agy_draft_fn: Callable[[str], str | None] | None = None,
    agy_empty_fn: Callable[[str], bool] | None = None,
    codex_draft_fn: Callable[[str], str | None] | None = None,
    codex_empty_fn: Callable[[str], bool] | None = None,
) -> bool:
    return extract_composer_draft(
        runtime,
        screen,
        agy_draft_fn=agy_draft_fn,
        agy_empty_fn=agy_empty_fn,
        codex_draft_fn=codex_draft_fn,
        codex_empty_fn=codex_empty_fn,
    ) == ""


def record_cleared_draft_audit(
    state_dir: Path | str | None,
    bot_name: str,
    *,
    runtime: str,
    draft: str,
    method: str,
    reason: str = "owner_draft",
) -> None:
    if not state_dir or not bot_name:
        return
    try:
        path = Path(state_dir) / f"{OWNER_DRAFT_CLEAR_AUDIT_PREFIX}{bot_name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": int(time.time()),
            "bot": bot_name,
            "runtime": runtime,
            "reason": reason,
            "method": method,
            "draft": draft,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def clear_owner_composer_draft(
    *,
    runtime: str,
    pty: str,
    workspace_id: str,
    initial_screen: str,
    initial_draft: str,
    wmux_fn: Callable[..., Any],
    read_screen_fn: Callable[[str, int | None], str],
    sleep_fn: Callable[[float], None] = time.sleep,
    is_idle_fn: Callable[[str], bool] | None = None,
    agy_draft_fn: Callable[[str], str | None] | None = None,
    agy_empty_fn: Callable[[str], bool] | None = None,
    codex_draft_fn: Callable[[str], str | None] | None = None,
    codex_empty_fn: Callable[[str], bool] | None = None,
    bot_name: str | None = None,
    known_agents: list[str] | set[str] | None = None,
) -> tuple[bool, str, str]:
    allow = ["--allow-ws", workspace_id]
    rt = str(runtime or "").strip().lower()

    def _send_raw(seq: str) -> bool:
        try:
            wmux_fn(
                "rpc",
                "input.send",
                json.dumps({"text": seq, "raw": True, "ptyId": pty, "workspaceId": workspace_id}),
                *allow,
            )
            return True
        except (RuntimeError, subprocess.TimeoutExpired):
            return False

    def _send_key(key: str) -> bool:
        try:
            wmux_fn("key", pty, key, *allow)
            return True
        except (RuntimeError, subprocess.TimeoutExpired):
            return False

    def _poll() -> tuple[str, str | None]:
        try:
            scr = read_screen_fn(pty, None)
        except (RuntimeError, subprocess.TimeoutExpired):
            return "", None
        cur = extract_composer_draft(
            rt,
            scr,
            agy_draft_fn=agy_draft_fn,
            agy_empty_fn=agy_empty_fn,
            codex_draft_fn=codex_draft_fn,
            codex_empty_fn=codex_empty_fn,
        )
        return scr, cur

    _send_raw(_BRACKETED_PASTE_END_RAW)
    sleep_fn(0.1)

    current_screen = initial_screen
    current_draft: str | None = initial_draft

    for method, raw_seq, wait_sec in (
        ("ctrl+e_ctrl+u", _CLEAR_LINE_RAW, 0.25),
        ("ctrl+a_ctrl+k_ctrl+u", _CLEAR_ALT_RAW, 0.25),
    ):
        _send_raw(raw_seq)
        sleep_fn(wait_sec)
        current_screen, current_draft = _poll()
        if current_draft == "":
            return True, method, current_screen
        if current_draft is None:
            return False, f"{method}:unreadable_after_clear", current_screen
        kind, reason = classify_composer_draft(current_draft, bot_name=bot_name, known_agents=known_agents)
        if kind == "bridge":
            return False, f"aborted_bridge_draft:{reason}", current_screen

    idle_confirmed = bool(is_idle_fn(current_screen)) if is_idle_fn else False
    if idle_confirmed and current_draft:
        if _send_key("ctrl+c"):
            sleep_fn(0.35)
            current_screen, current_draft = _poll()
            if current_draft == "":
                return True, "ctrl+c", current_screen
            if current_draft is None:
                return False, "ctrl+c:unreadable_after_clear", current_screen
            kind, reason = classify_composer_draft(current_draft, bot_name=bot_name, known_agents=known_agents)
            if kind == "bridge":
                return False, f"aborted_bridge_draft:{reason}", current_screen

        if rt in {"agy", "claude", "kimi"} and current_draft:
            if _send_key("escape"):
                sleep_fn(0.3)
                current_screen, current_draft = _poll()
                if current_draft == "":
                    return True, "escape", current_screen
                if current_draft is None:
                    return False, "escape:unreadable_after_clear", current_screen

    if not idle_confirmed and current_draft and len(current_draft) < len(initial_draft):
        prev_len = len(current_draft)
        for step in range(3):
            _send_raw(_CLEAR_MULTILINE_STEP_RAW)
            sleep_fn(0.25)
            current_screen, current_draft = _poll()
            if current_draft == "":
                return True, f"multiline_raw_step_{step + 1}", current_screen
            if current_draft is None or len(current_draft) >= prev_len:
                break
            kind, reason = classify_composer_draft(current_draft, bot_name=bot_name, known_agents=known_agents)
            if kind == "bridge":
                return False, f"aborted_bridge_draft:{reason}", current_screen
            prev_len = len(current_draft)

    return False, "clear_not_confirmed_empty", current_screen
