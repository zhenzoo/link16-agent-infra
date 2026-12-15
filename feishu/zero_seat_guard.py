#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Four-platform 0-seat (orchestrator) anti-self-execution policy & audit CLI.

Enforces the owner's 2026-11-30 hard rule for registered 0-seat orchestrators
(``session_controls`` in the Link16 agent registry, e.g. ``tb26-baseball`` and
``tx26-3d-model``):

  - 0-seat orchestrators MUST delegate research, code inspection, file edits,
    script execution, and history digging to specialist workers rather than
    consuming their own context window or doing specialist work directly.
  - Legitimate 0-seat coordination operations remain explicitly allowed:
      * Coordination CLIs: ``session_work.py``, ``send_feishu_msg.py``,
        ``send_feishu_media.py``, ``send_feishu_file.py``, ``bot_control.py``,
        ``bridge_history.py``, ``proactive_*.py``, ``refresh-board.py``,
        ``text_lint.py``, ``open_local.py``, ``agent_profile_cli.py platforms``,
        ``zero_seat_guard.py``.
      * Coordination files: ``PLAN-890*``, own ``scratch/`` delegation briefs
        and lint drafts, own ``feishu/_state/proactive/<bot>/`` state files,
        and reading own Feishu attachment inbox ``feishu/_state/inbox/<bot>/``
        plus Link16 governance/inbox pointers (``bridge-inbox-<bot>-*.txt``,
        ``SKILL.md``, ``SOP-150*``, ``TASTE-010*``, ``AGENTS.md``, ``CLAUDE.md``).

Works identically across Claude Code, Codex, Kimi Code, and Antigravity CLI.
Non-0-seat bots and non-bridge terminal sessions are never restricted.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import posixpath
import re
import shlex
import sys
import time
import uuid
from pathlib import Path
from typing import Any

FEISHU_DIR = Path(__file__).resolve().parent
REPO_ROOT = FEISHU_DIR.parent
if str(FEISHU_DIR) not in sys.path:
    sys.path.insert(0, str(FEISHU_DIR))

import bridge_injection  # noqa: E402
import registry  # noqa: E402

ENV_MODE_KEY = "LINK16_ZERO_SEAT_GUARD"
DEFAULT_MODE = "enforce"
PROBE_COOLDOWN_CONTRACT = "zero-seat-probe-cooldown-v1"
PROBE_COOLDOWN_SEC = 1800
GLOBAL_CONTROL_WINDOW_SEC = 600
GLOBAL_PROBE_WINDOW_MAX = 2
GLOBAL_CONTROL_WINDOW_MAX = 6
EMERGENCY_PROBE_WINDOW_MAX = 4
EMERGENCY_CONTROL_WINDOW_MAX = 12
PROBE_BATCH_TTL_SEC = 120
CONTROL_HISTORY_RETENTION_SEC = 7200

_PROBE_ONLY_HEADS = frozenset({"/screen", "/status", "/ping"})
_LIFECYCLE_HEADS = frozenset({"/close", "/new", "/stop", "/clear", "/handoff", "/交接", "/接手"})

SHELL_TOOLS = frozenset({
    "run_command", "bash", "exec_command", "shell", "powershell", "terminal",
})
WRITE_TOOLS = frozenset({
    "write_file", "edit_file", "replace_file_content", "multi_replace_file_content",
    "write", "edit", "multiedit", "notebookedit", "apply_patch",
    "writefile", "strreplacefile",
})
READ_TOOLS = frozenset({
    "read_file", "read", "view_file", "view_file_outline", "view_code_item",
    "readfile", "readmediafile", "view_image",
})
SEARCH_OR_WEB_TOOLS = frozenset({
    "search_web", "websearch", "webfetch", "web_search", "read_url_content",
    "searchweb", "fetchurl",
    "grep", "glob", "grep_search", "find_by_name", "list_dir",
})

ALLOWED_COORD_SCRIPTS = frozenset({
    "session_work.py",
    "send_feishu_msg.py",
    "send_feishu_media.py",
    "send_feishu_file.py",
    "bot_control.py",
    "bridge_history.py",
    "proactive_dispatch.py",
    "proactive_followup.py",
    "proactive_report.py",
    "proactive_ownership.py",
    "proactive_business_list.py",
    "proactive_row_signoff.py",
    "proactive_workbench_sync.py",
    "proactive_taste.py",
    "proactive_message_review.py",
    "proactive_contacts.py",
    "proactive_scanner.py",
    "proactive_lint.py",
    "proactive_business_contract.py",
    "refresh-board.py",
    "refresh_content_workbench.py",
    "release-workbench-increment.py",
    "accept-timeline.py",
    "text_lint.py",
    "table_review_lint.py",
    "open_local.py",
    "zero_seat_guard.py",
    "check_group_bandwidth_fv.py",
    "check_zero_seat_report_fv.py",
})

BENIGN_SHELL_PREFIXES = frozenset({
    "cd", "set-location", "sl", "get-date", "date", "pwd", "echo", "write-output",
})

ALLOWED_WRITE_SUFFIXES = frozenset({
    ".md", ".txt", ".json", ".yaml", ".yml",
})

_APPLY_PATCH_PATH_RE = re.compile(r"(?m)^\*\*\* (?:Add|Update|Delete) File:\s*(.+?)\s*$")


def _split_shell_unquoted(text: str) -> tuple[list[str], bool]:
    """Split shell command on unquoted &&, ||, ;, |, or newline; flag unquoted $(...)."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    has_subshell = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and in_double and i + 1 < n:
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and ch == "$" and i + 1 < n and text[i + 1] == "(":
            has_subshell = True
        if not in_single and not in_double:
            if text.startswith("&&", i) or text.startswith("||", i):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
            if ch in {";", "|", "\n", "\r"}:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments, has_subshell


def _norm_bot(name: str | None) -> str:
    return str(name or "").strip().casefold()


def registered_zero_seats(registry_data: dict[str, Any] | None = None) -> set[str]:
    """Return casefolded names of registered 0-seat bots from ``session_controls``."""
    if registry_data is None:
        try:
            registry_data = registry.load_registry()
        except Exception:
            return set()
    rows = registry_data.get("session_controls") if isinstance(registry_data, dict) else None
    if not isinstance(rows, list):
        return set()
    seats: set[str] = set()
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("bot"), str) and row["bot"].strip():
            seats.add(_norm_bot(row["bot"]))
    return seats


def is_zero_seat(bot: str | None, *, zero_seats: set[str] | None = None) -> bool:
    if not bot or not str(bot).strip():
        return False
    seats = zero_seats if zero_seats is not None else registered_zero_seats()
    return _norm_bot(bot) in seats


def guard_mode() -> str:
    raw = str(os.environ.get(ENV_MODE_KEY) or DEFAULT_MODE).strip().lower()
    return raw if raw in {"enforce", "warn", "off"} else DEFAULT_MODE


def _norm_path_str(raw: str | None) -> str:
    text = str(raw or "").strip().strip("\"'")
    if not text:
        return ""
    slashed = text.replace("\\", "/")
    if len(slashed) >= 2 and slashed[1] == ":" and slashed[0].isalpha():
        drive, rest = slashed[:2], slashed[2:]
        if not rest:
            return drive
        if rest.startswith("/"):
            rest = "/" + rest.lstrip("/")
        norm_rest = posixpath.normpath(rest)
        if norm_rest == ".":
            return drive
        return f"{drive}{norm_rest}"
    normalized = posixpath.normpath(slashed)
    return "" if normalized == "." else normalized


def _proactive_state_dirs(bot: str) -> tuple[str, ...]:
    bot_low = _norm_bot(bot)
    dirs = [bot_low]
    if "-" in bot_low:
        machine = bot_low.split("-", 1)[0]
        if machine:
            dirs.append(f"{machine}-content")
    return tuple(dirs)


def _in_own_proactive_state(bot: str, low_path: str) -> bool:
    for d in _proactive_state_dirs(bot):
        if (
            f"/feishu/_state/proactive/{d}/" in low_path
            or low_path.startswith(f"feishu/_state/proactive/{d}/")
            or f"/_state/proactive/{d}/" in low_path
        ):
            return True
    return False


def _in_own_inbox_low(bot_low: str, low_path: str) -> bool:
    if not bot_low:
        return False
    if ".." in low_path.split("/"):
        return False
    return (
        f"/feishu/_state/inbox/{bot_low}/" in low_path
        or low_path.startswith(f"feishu/_state/inbox/{bot_low}/")
        or f"/_state/inbox/{bot_low}/" in low_path
        or low_path.startswith(f"_state/inbox/{bot_low}/")
    )


def _in_own_inbox(bot: str, norm_path: str, low_path: str) -> bool:
    bot_low = _norm_bot(bot)
    if not _in_own_inbox_low(bot_low, low_path):
        return False
    try:
        candidate = Path(norm_path)
        if candidate.exists() or candidate.is_symlink():
            resolved = _norm_path_str(str(candidate.resolve())).casefold()
            return _in_own_inbox_low(bot_low, resolved)
    except OSError:
        return False
    return True


def _path_allowed_for_write(bot: str, path_str: str) -> bool:
    norm = _norm_path_str(path_str)
    if not norm:
        return False
    low = norm.casefold()
    base = Path(norm).name
    suffix = Path(norm).suffix.casefold()
    if suffix and suffix not in ALLOWED_WRITE_SUFFIXES:
        return False
    if re.fullmatch(r"plan-890[a-z0-9._-]*\.md", base, re.IGNORECASE):
        return True
    if "/scratch/" in low or low.startswith("scratch/"):
        return True
    if _in_own_proactive_state(bot, low):
        return True
    return False


def _path_allowed_for_read(bot: str, path_str: str) -> bool:
    norm = _norm_path_str(path_str)
    if not norm:
        return False
    if _path_allowed_for_write(bot, norm):
        return True
    low = norm.casefold()
    base = Path(norm).name
    base_low = base.casefold()
    bot_low = _norm_bot(bot)
    if base_low.startswith(f"bridge-inbox-{bot_low}-") and base_low.endswith(".txt"):
        return True
    if _in_own_inbox(bot, norm, low):
        return True
    if _in_own_proactive_state(bot, low):
        return True
    if "/scratch/" in low or low.startswith("scratch/"):
        return True
    if base_low in {"skill.md", "agents.md", "claude.md", "tools.md"}:
        return True
    if re.match(r"^(?:sop-150|taste-010|role-010|plan-890)", base_low):
        return True
    return False


def _tokenize_segment(segment: str) -> list[str]:
    try:
        return [tok.strip("\"'") for tok in shlex.split(segment, posix=False)]
    except ValueError:
        return [tok.strip("\"'") for tok in segment.split()]


def _segment_allowed(segment: str) -> tuple[bool, str]:
    seg = segment.strip()
    if not seg:
        return True, "empty"
    tokens = _tokenize_segment(seg)
    if not tokens:
        return True, "empty"
    head = Path(tokens[0]).name.casefold()
    if head in BENIGN_SHELL_PREFIXES:
        return True, f"benign:{head}"
    if seg.startswith("[Console]::OutputEncoding"):
        return True, "encoding-prelude"
    if head in {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}:
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("-"):
            if tokens[idx] in {"-c", "-m"}:
                return False, f"禁止 0 号位执行任意内联解释器命令（{tokens[idx]}）"
            idx += 1
        if idx >= len(tokens):
            return False, "缺少受控脚本路径"
        script_name = Path(_norm_path_str(tokens[idx])).name.casefold()
        if script_name in ALLOWED_COORD_SCRIPTS:
            return True, f"script:{script_name}"
        if script_name == "agent_profile_cli.py" and idx + 1 < len(tokens) and tokens[idx + 1].casefold() == "platforms":
            return True, "script:agent_profile_cli.py platforms"
        return False, f"脚本 `{script_name}` 不在 0 号位合法协调白名单内"
    return False, f"命令 `{tokens[0]}` 不在 0 号位合法协调白名单内"


def _command_allowed(command: str) -> tuple[bool, str]:
    text = str(command or "").strip()
    if not text:
        return False, "空命令"
    segments, has_subshell = _split_shell_unquoted(text)
    if has_subshell:
        return False, "禁止在 0 号位命令行中使用 `$(...)` 子命令替换"
    if not segments:
        return False, "空命令"
    for seg in segments:
        ok, reason = _segment_allowed(seg)
        if not ok:
            return False, reason
    return True, "allowed"


def classify_control_command(text: str | None) -> str:
    stripped = str(text or "").strip()
    if not stripped.startswith("/"):
        return "business"
    parts = stripped.split()
    head = parts[0].lower()
    if head in _PROBE_ONLY_HEADS:
        return "probe"
    if head == "/account":
        return "probe" if len(parts) == 1 else "switch"
    if head in _LIFECYCLE_HEADS:
        return "lifecycle"
    return "control_other"


def probe_cooldown_path(state_dir: str | Path, bot: str) -> Path:
    return Path(state_dir) / "proactive" / _norm_bot(bot) / "probe_cooldown.json"


def _load_probe_state(state_dir: str | Path, bot: str) -> dict[str, Any]:
    path = probe_cooldown_path(state_dir, bot)
    empty: dict[str, Any] = {
        "contract": PROBE_COOLDOWN_CONTRACT,
        "bot": _norm_bot(bot),
        "updated_at": 0.0,
        "targets": {},
        "control_events": [],
        "batches": {},
    }
    if not path.is_file():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    data.setdefault("contract", PROBE_COOLDOWN_CONTRACT)
    data.setdefault("bot", _norm_bot(bot))
    if not isinstance(data.get("targets"), dict):
        data["targets"] = {}
    if not isinstance(data.get("control_events"), list):
        data["control_events"] = []
    if not isinstance(data.get("batches"), dict):
        data["batches"] = {}
    return data


def _prune_probe_state(state: dict[str, Any], now_ts: float) -> dict[str, Any]:
    cutoff = now_ts - CONTROL_HISTORY_RETENTION_SEC
    events = [
        ev for ev in (state.get("control_events") or [])
        if isinstance(ev, dict) and float(ev.get("ts") or 0.0) >= cutoff
    ]
    state["control_events"] = events[-256:]
    batches = {}
    for bid, row in (state.get("batches") or {}).items():
        if isinstance(row, dict) and float(row.get("expires_at") or 0.0) >= now_ts and row.get("remaining"):
            batches[bid] = row
    state["batches"] = batches
    state["updated_at"] = now_ts
    return state


def _save_probe_state(state_dir: str | Path, bot: str, state: dict[str, Any], now_ts: float) -> None:
    path = probe_cooldown_path(state_dir, bot)
    path.parent.mkdir(parents=True, exist_ok=True)
    bridge_injection.atomic_write_json(path, _prune_probe_state(state, now_ts))


def _tail_jsonl(path: Path, max_lines: int = 400) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for ln in lines[-max_lines:]:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            continue
    return rows


def _extract_inbound_peer(raw_text: str) -> str:
    m = re.search(r"\[飞书_from_([^\s\]]+?)_to_", raw_text or "")
    if m:
        return _norm_bot(m.group(1))
    m2 = re.search(r"(?:^|\s)([A-Za-z0-9][A-Za-z0-9_.-]{1,63})\s*→\s*", raw_text or "")
    if m2:
        return _norm_bot(m2.group(1))
    return ""


def _is_passive_control_reply_text(raw_text: str) -> bool:
    txt = str(raw_text or "")
    if "当前账号" in txt and ("名册默认" in txt or "可切" in txt):
        return True
    if "现在没有会话" in txt or "已关闭会话" in txt or "已选账号" in txt:
        return True
    if "```\n" in txt and ("? for shortcuts" in txt or "esc to cancel" in txt or "esc to interrupt" in txt):
        return True
    return False


def _ledger_signals(state_dir: str | Path, bot: str, target: str, now_ts: float) -> dict[str, Any]:
    sd = Path(state_dir)
    bot_key = _norm_bot(bot)
    target_key = _norm_bot(target)
    lookback = now_ts - max(PROBE_COOLDOWN_SEC, GLOBAL_CONTROL_WINDOW_SEC) - 60.0
    last_dispatch_at = 0.0
    last_probe_at = 0.0
    last_reply_at = 0.0
    events: list[dict[str, Any]] = []
    out_path = sd / f"bridge-outbound-{bot_key}.jsonl"
    if not out_path.is_file():
        out_path = sd / f"bridge-outbound-{bot}.jsonl"
    for row in _tail_jsonl(out_path):
        ts = float(row.get("ts") or 0.0)
        if ts < lookback or ts > now_ts + 120.0:
            continue
        route = row.get("route") or {}
        if route.get("kind") not in {"a2a", "a2a-webhook"} or route.get("reply_to"):
            continue
        peer_key = _norm_bot(route.get("peer"))
        txt = str(row.get("text") or "").strip()
        kind = classify_control_command(txt)
        if kind == "business":
            if peer_key == target_key and ts > last_dispatch_at:
                last_dispatch_at = ts
        else:
            events.append({
                "ts": ts,
                "target": peer_key,
                "kind": kind,
                "cmd": txt.split()[0].lower(),
                "mid": str(row.get("message_id") or ""),
            })
            if kind == "probe" and peer_key == target_key and ts > last_probe_at:
                last_probe_at = ts
    in_path = sd / f"bridge-inbound-{bot_key}.jsonl"
    if not in_path.is_file():
        in_path = sd / f"bridge-inbound-{bot}.jsonl"
    for row in _tail_jsonl(in_path):
        ts = float(row.get("ts") or 0.0)
        if ts < lookback or ts > now_ts + 120.0:
            continue
        raw = str(row.get("raw_text") or row.get("text") or "")
        if "A2A 派单异常自动回执" in raw or _is_passive_control_reply_text(raw):
            continue
        peer_key = _extract_inbound_peer(raw)
        if peer_key == target_key and ts > last_reply_at:
            last_reply_at = ts
    return {
        "last_dispatch_at": last_dispatch_at,
        "last_probe_at": last_probe_at,
        "last_reply_at": last_reply_at,
        "events": events,
    }


def _merged_window_events(
    stored: list[dict[str, Any]],
    ledger: list[dict[str, Any]],
    cutoff: float,
    now_ts: float,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen_mids: set[str] = set()
    seen_sigs: set[tuple[int, str, str]] = set()
    for ev in list(stored) + list(ledger):
        if not isinstance(ev, dict):
            continue
        ts = float(ev.get("ts") or 0.0)
        if ts < cutoff or ts > now_ts + 120.0:
            continue
        mid = str(ev.get("mid") or "")
        sig = (int(ts), _norm_bot(ev.get("target")), str(ev.get("cmd") or "").lower())
        if mid and mid in seen_mids:
            continue
        if not mid and sig in seen_sigs:
            continue
        if mid:
            seen_mids.add(mid)
        seen_sigs.add(sig)
        merged.append({
            "ts": ts,
            "target": _norm_bot(ev.get("target")),
            "kind": str(ev.get("kind") or "control_other"),
            "cmd": str(ev.get("cmd") or "").lower(),
            "mid": mid,
        })
    merged.sort(key=lambda item: item["ts"])
    return merged


def record_dispatch(
    state_dir: str | Path,
    bot: str,
    target: str,
    *,
    now: float | None = None,
    message_id: str | None = None,
) -> None:
    if not bot or not target:
        return
    now_ts = float(time.time() if now is None else now)
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    target_key = _norm_bot(target)
    with bridge_injection.injection_lock(sd, "zero-seat-probe", _norm_bot(bot)):
        state = _load_probe_state(sd, bot)
        row = state["targets"].setdefault(target_key, {})
        row["last_dispatch_at"] = max(float(row.get("last_dispatch_at") or 0.0), now_ts)
        if message_id:
            row["last_dispatch_mid"] = str(message_id)
        _save_probe_state(sd, bot, state, now_ts)


def record_reply(
    state_dir: str | Path,
    bot: str,
    target: str,
    *,
    now: float | None = None,
    message_id: str | None = None,
) -> None:
    if not bot or not target:
        return
    now_ts = float(time.time() if now is None else now)
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    target_key = _norm_bot(target)
    with bridge_injection.injection_lock(sd, "zero-seat-probe", _norm_bot(bot)):
        state = _load_probe_state(sd, bot)
        row = state["targets"].setdefault(target_key, {})
        row["last_reply_at"] = max(float(row.get("last_reply_at") or 0.0), now_ts)
        if message_id:
            row["last_reply_mid"] = str(message_id)
        _save_probe_state(sd, bot, state, now_ts)


def create_probe_batch(
    state_dir: str | Path,
    bot: str,
    target: str,
    commands: list[str],
    *,
    now: float | None = None,
) -> str:
    now_ts = float(time.time() if now is None else now)
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    batch_id = uuid.uuid4().hex
    ctrl = [str(c).strip() for c in commands if classify_control_command(c) != "business"]
    if not ctrl:
        return ""
    with bridge_injection.injection_lock(sd, "zero-seat-probe", _norm_bot(bot)):
        state = _load_probe_state(sd, bot)
        state["batches"][batch_id] = {
            "target": _norm_bot(target),
            "remaining": ctrl,
            "created_at": now_ts,
            "expires_at": now_ts + PROBE_BATCH_TTL_SEC,
        }
        _save_probe_state(sd, bot, state, now_ts)
    return batch_id


def record_control_event(
    state_dir: str | Path,
    bot: str,
    target: str,
    command: str,
    *,
    now: float | None = None,
    message_id: str | None = None,
    batch_id: str | None = None,
) -> None:
    kind = classify_control_command(command)
    if kind == "business" or not bot or not target:
        return
    now_ts = float(time.time() if now is None else now)
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    target_key = _norm_bot(target)
    cmd_head = str(command or "").strip().split()[0].lower()
    mid_str = str(message_id or "")
    with bridge_injection.injection_lock(sd, "zero-seat-probe", _norm_bot(bot)):
        state = _load_probe_state(sd, bot)
        events = state["control_events"]
        dup = bool(mid_str) and any(str(ev.get("mid") or "") == mid_str for ev in events)
        if not dup:
            events.append({
                "ts": now_ts,
                "target": target_key,
                "kind": kind,
                "cmd": cmd_head,
                "mid": mid_str,
            })
        if kind == "probe":
            row = state["targets"].setdefault(target_key, {})
            row["last_probe_at"] = max(float(row.get("last_probe_at") or 0.0), now_ts)
            row["last_probe_cmd"] = cmd_head
        if batch_id and batch_id in state["batches"]:
            batch = state["batches"][batch_id]
            rem = list(batch.get("remaining") or [])
            stripped = str(command or "").strip()
            if stripped in rem:
                rem.remove(stripped)
            elif rem and rem[0].split()[0].lower() == cmd_head:
                rem.pop(0)
            batch["remaining"] = rem
            if not rem:
                state["batches"].pop(batch_id, None)
        _save_probe_state(sd, bot, state, now_ts)


def _retry_after(elapsed: float, limit_sec: float) -> int:
    return max(1, int(math.ceil(limit_sec - elapsed)))


def _probe_block(
    code: str,
    reason: str,
    *,
    target: str,
    retry_after_sec: int,
    probe_count: int,
    window_probes: int,
    window_controls: int,
    eff_mode: str,
) -> dict[str, Any]:
    if eff_mode == "warn":
        return {
            "allow": True,
            "action": "warn",
            "code": code,
            "reason": reason,
            "detail": reason,
            "retry_after_sec": retry_after_sec,
            "target": _norm_bot(target),
            "probe_count": probe_count,
            "window_probes": window_probes,
            "window_controls": window_controls,
            "zero_seat": True,
        }
    return {
        "allow": False,
        "action": "deny",
        "code": code,
        "reason": reason,
        "detail": reason,
        "retry_after_sec": retry_after_sec,
        "target": _norm_bot(target),
        "probe_count": probe_count,
        "window_probes": window_probes,
        "window_controls": window_controls,
        "zero_seat": True,
    }


def check_probe_gate(
    state_dir: str | Path,
    bot: str | None,
    target: str,
    commands: list[str] | tuple[str, ...],
    *,
    now: float | None = None,
    zero_seats: set[str] | None = None,
    mode: str | None = None,
    is_verify_start: bool = False,
    emergency_reason: str = "",
    batch_id: str | None = None,
) -> dict[str, Any]:
    eff_mode = mode if mode is not None else guard_mode()
    if eff_mode == "off" or not is_zero_seat(bot, zero_seats=zero_seats):
        return {
            "allow": True,
            "action": "allow",
            "code": "not_zero_seat",
            "reason": "not-zero-seat-or-off",
            "retry_after_sec": 0,
            "target": _norm_bot(target),
            "probe_count": 0,
            "window_probes": 0,
            "window_controls": 0,
            "zero_seat": False,
        }

    cmd_list = [str(c or "").strip() for c in commands if str(c or "").strip()]
    classified = [(c, classify_control_command(c)) for c in cmd_list]
    ctrl_cmds = [c for c, k in classified if k != "business"]
    probe_cmds = [c for c, k in classified if k == "probe"]
    if not ctrl_cmds:
        return {
            "allow": True,
            "action": "allow",
            "code": "business_message",
            "reason": "non-control-message",
            "retry_after_sec": 0,
            "target": _norm_bot(target),
            "probe_count": 0,
            "window_probes": 0,
            "window_controls": 0,
            "zero_seat": True,
        }

    now_ts = float(time.time() if now is None else now)
    bot_name = str(bot)
    target_key = _norm_bot(target)
    state = _load_probe_state(state_dir, bot_name)
    if batch_id and len(ctrl_cmds) == 1:
        batch = (state.get("batches") or {}).get(batch_id)
        if (
            isinstance(batch, dict)
            and batch.get("target") == target_key
            and float(batch.get("expires_at") or 0.0) >= now_ts
            and ctrl_cmds[0] in (batch.get("remaining") or [])
        ):
            return {
                "allow": True,
                "action": "allow",
                "code": "approved_batch_member",
                "reason": "approved-batch-member",
                "retry_after_sec": 0,
                "target": target_key,
                "probe_count": len(probe_cmds),
                "window_probes": 0,
                "window_controls": 0,
                "zero_seat": True,
            }

    signals = _ledger_signals(state_dir, bot_name, target_key, now_ts)
    cutoff = now_ts - GLOBAL_CONTROL_WINDOW_SEC
    window_events = _merged_window_events(state.get("control_events") or [], signals["events"], cutoff, now_ts)
    window_probes = [ev for ev in window_events if ev["kind"] == "probe"]
    window_probe_count = len(window_probes)
    window_ctrl_count = len(window_events)
    emergency = bool(str(emergency_reason or "").strip())

    if is_verify_start and not emergency:
        return _probe_block(
            "verify_start_disabled",
            (
                f"🚫 [0号位带宽保护] `{bot_name}` 常规派单禁止自动或附带 `--verify-start` 向群发送 `/screen` 探测。"
                f"派完请静候 `{target}` 主动回报，仅在静默满 30 分钟（{PROBE_COOLDOWN_SEC} 秒）无回复时才允许探查一次。"
            ),
            target=target_key,
            retry_after_sec=PROBE_COOLDOWN_SEC,
            probe_count=len(probe_cmds),
            window_probes=window_probe_count,
            window_controls=window_ctrl_count,
            eff_mode=eff_mode,
        )

    if probe_cmds and not emergency:
        t_row = (state.get("targets") or {}).get(target_key) or {}
        last_probe_at = max(float(t_row.get("last_probe_at") or 0.0), float(signals["last_probe_at"]))
        last_dispatch_at = max(float(t_row.get("last_dispatch_at") or 0.0), float(signals["last_dispatch_at"]))
        last_reply_at = max(float(t_row.get("last_reply_at") or 0.0), float(signals["last_reply_at"]))

        if last_probe_at > 0.0 and 0.0 <= (now_ts - last_probe_at) < PROBE_COOLDOWN_SEC:
            rem = _retry_after(now_ts - last_probe_at, PROBE_COOLDOWN_SEC)
            return _probe_block(
                "probe_cooldown_target",
                (
                    f"🚫 [0号位30分钟冷却门禁] 目标 `{target}` 距上次 `/account`/`/screen` 探测仅 {int(now_ts - last_probe_at)} 秒"
                    f"（距 30 分钟解禁还剩 {rem} 秒），已拒绝重复探测。禁止定时轮询，请等待目标主动回报。"
                ),
                target=target_key,
                retry_after_sec=rem,
                probe_count=len(probe_cmds),
                window_probes=window_probe_count,
                window_controls=window_ctrl_count,
                eff_mode=eff_mode,
            )

        if last_dispatch_at > 0.0 and 0.0 <= (now_ts - last_dispatch_at) < PROBE_COOLDOWN_SEC:
            rem = _retry_after(now_ts - last_dispatch_at, PROBE_COOLDOWN_SEC)
            return _probe_block(
                "dispatch_silence_window_not_elapsed",
                (
                    f"🚫 [0号位30分钟冷却门禁] 目标 `{target}` 距上次业务派单仅 {int(now_ts - last_dispatch_at)} 秒"
                    f"（距 30 分钟解禁还剩 {rem} 秒），禁止派后向群发 `/account`/`/screen` 占带宽，请等待目标完工主动回报。"
                ),
                target=target_key,
                retry_after_sec=rem,
                probe_count=len(probe_cmds),
                window_probes=window_probe_count,
                window_controls=window_ctrl_count,
                eff_mode=eff_mode,
            )

        if last_reply_at > 0.0 and 0.0 <= (now_ts - last_reply_at) < PROBE_COOLDOWN_SEC:
            rem = _retry_after(now_ts - last_reply_at, PROBE_COOLDOWN_SEC)
            return _probe_block(
                "recent_reply_active",
                (
                    f"🚫 [0号位30分钟冷却门禁] 目标 `{target}` 在 {int(now_ts - last_reply_at)} 秒前已有正常回复/进展信号"
                    f"（距 30 分钟解禁还剩 {rem} 秒），无需探屏，请等待下一次主动回报。"
                ),
                target=target_key,
                retry_after_sec=rem,
                probe_count=len(probe_cmds),
                window_probes=window_probe_count,
                window_controls=window_ctrl_count,
                eff_mode=eff_mode,
            )

    probe_cap = EMERGENCY_PROBE_WINDOW_MAX if emergency else GLOBAL_PROBE_WINDOW_MAX
    if probe_cmds and (window_probe_count + len(probe_cmds)) > probe_cap:
        oldest_ts = window_probes[0]["ts"] if window_probes else now_ts
        rem = _retry_after(max(0.0, now_ts - oldest_ts), GLOBAL_CONTROL_WINDOW_SEC)
        return _probe_block(
            "group_probe_rate_limit",
            (
                f"🚫 [0号位群控滑动窗口上限] 最近 10 分钟已发出 {window_probe_count} 条 `/account`/`/screen` 探测命令，"
                f"本次拟再发 {len(probe_cmds)} 条，超过 10 分钟硬上限 {probe_cap} 条"
                f"（约 {rem} 秒后释放窗口）。禁止批量或高频刷屏探查。"
            ),
            target=target_key,
            retry_after_sec=rem,
            probe_count=len(probe_cmds),
            window_probes=window_probe_count,
            window_controls=window_ctrl_count,
            eff_mode=eff_mode,
        )

    ctrl_cap = EMERGENCY_CONTROL_WINDOW_MAX if emergency else GLOBAL_CONTROL_WINDOW_MAX
    if (window_ctrl_count + len(ctrl_cmds)) > ctrl_cap:
        oldest_ts = window_events[0]["ts"] if window_events else now_ts
        rem = _retry_after(max(0.0, now_ts - oldest_ts), GLOBAL_CONTROL_WINDOW_SEC)
        return _probe_block(
            "group_control_burst_limit",
            (
                f"🚫 [0号位群控滑动窗口上限] 最近 10 分钟群控命令已达 {window_ctrl_count} 条，"
                f"本次拟再发 {len(ctrl_cmds)} 条，超过 10 分钟硬上限 {ctrl_cap} 条"
                f"（约 {rem} 秒后释放窗口）。禁止集中向群发控屏/切换命令刷屏。"
            ),
            target=target_key,
            retry_after_sec=rem,
            probe_count=len(probe_cmds),
            window_probes=window_probe_count,
            window_controls=window_ctrl_count,
            eff_mode=eff_mode,
        )

    return {
        "allow": True,
        "action": "allow",
        "code": "allowed",
        "reason": "allowed",
        "retry_after_sec": 0,
        "target": target_key,
        "probe_count": len(probe_cmds),
        "window_probes": window_probe_count,
        "window_controls": window_ctrl_count,
        "zero_seat": True,
    }


def _flag_values(tokens: list[str], flag: str) -> list[str]:
    vals: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == flag and i + 1 < len(tokens):
            vals.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith(flag + "="):
            vals.append(tok.split("=", 1)[1])
        i += 1
    return vals


def _has_flag(tokens: list[str], flag: str) -> bool:
    return any(tok == flag or tok.startswith(flag + "=") for tok in tokens)


def _expand_cli_targets(raw_targets: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_targets:
        for part in str(item or "").split(","):
            name = part.strip()
            low = name.casefold()
            if name and low not in seen:
                seen.add(low)
                out.append(name)
    return out


def _find_subcommand(tokens: list[str], known: set[str]) -> str:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in known:
            return low
        if tok.startswith("-") and "=" not in tok and tok not in {"--json", "--proactive", "--close", "--new", "--if-idle", "--verify-start", "--no-wait-hello", "--no-wait-last", "--with-account", "--probe-remote", "--dry-run"}:
            i += 2
            continue
        i += 1
    return ""


def _check_shell_bandwidth_policy(
    bot: str,
    command: str,
    *,
    state_dir: str | Path | None,
    zero_seats: set[str] | None,
    mode: str,
    now: float | None,
) -> tuple[bool, str]:
    segments, _ = _split_shell_unquoted(command)
    for seg in segments:
        tokens = _tokenize_segment(seg)
        if not tokens:
            continue
        head = Path(tokens[0]).name.casefold()
        if head not in {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}:
            continue
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("-"):
            idx += 1
        if idx >= len(tokens):
            continue
        script_name = Path(_norm_path_str(tokens[idx])).name.casefold()
        rest = tokens[idx + 1:]
        emergency = " ".join(
            _flag_values(rest, "--emergency-reason") + _flag_values(rest, "--emergency-probe-reason")
        ).strip()

        if script_name in {"send_feishu_msg.py", "proactive_dispatch.py"}:
            if _has_flag(rest, "--verify-start") and not emergency:
                return False, "0 号位常规派单禁止附带 `--verify-start` 截屏探测，请派完静候执行者主动回报"
            if script_name == "proactive_dispatch.py":
                sub = _find_subcommand(rest, {"overview", "preview", "verify-start", "check", "status", "send"})
                if sub == "verify-start" and not emergency:
                    return False, "0 号位禁止常规调用 `proactive_dispatch.py verify-start` 截屏轮询"
                if sub == "check" and _has_flag(rest, "--probe-remote") and not emergency:
                    return False, "0 号位常规跨机检查禁止加 `--probe-remote` 向群发送 `/account`/`/screen`"
            if script_name == "send_feishu_msg.py":
                texts = _flag_values(rest, "--text")
                to_agents = _flag_values(rest, "--to-agent")
                if texts and to_agents and classify_control_command(texts[-1]) != "business":
                    if state_dir is not None:
                        gate = check_probe_gate(
                            state_dir, bot, to_agents[-1], [texts[-1]],
                            now=now, zero_seats=zero_seats, mode=mode,
                            emergency_reason=emergency,
                        )
                        if not gate["allow"]:
                            return False, gate["reason"]

        elif script_name == "bot_control.py":
            sub = _find_subcommand(rest, {"status", "inspect", "verify-start", "switch", "models", "set-model", "run"})
            targets = _expand_cli_targets(_flag_values(rest, "--target"))
            if sub == "verify-start" and not emergency:
                return False, "0 号位禁止常规调用 `bot_control.py verify-start` 向群发 `/screen` 轮询"
            if sub == "inspect":
                if len(targets) > 1 and not emergency:
                    return False, (
                        f"禁止 0 号位一次批量 `bot_control.py inspect` {len(targets)} 个目标"
                        f"（将产生 {len(targets) * 2} 条群探针，超过 10 分钟上限 {GLOBAL_PROBE_WINDOW_MAX} 条）"
                    )
                if state_dir is not None and targets:
                    for tgt in targets:
                        gate = check_probe_gate(
                            state_dir, bot, tgt, ["/account", "/screen"],
                            now=now, zero_seats=zero_seats, mode=mode,
                            emergency_reason=emergency,
                        )
                        if not gate["allow"]:
                            return False, gate["reason"]
            elif sub == "run":
                cmds = _flag_values(rest, "--cmd")
                probe_count = sum(1 for c in cmds if classify_control_command(c) == "probe")
                total_probes = probe_count * max(1, len(targets))
                if total_probes > (EMERGENCY_PROBE_WINDOW_MAX if emergency else GLOBAL_PROBE_WINDOW_MAX):
                    return False, f"本次 `bot_control.py run` 拟发 {total_probes} 条探针命令，超过 10 分钟群控上限"
                if _has_flag(rest, "--verify-start") and not emergency:
                    return False, "0 号位 `bot_control.py run` 禁止附带 `--verify-start`"
                if state_dir is not None and targets and cmds:
                    for tgt in targets:
                        gate = check_probe_gate(
                            state_dir, bot, tgt, cmds,
                            now=now, zero_seats=zero_seats, mode=mode,
                            emergency_reason=emergency,
                        )
                        if not gate["allow"]:
                            return False, gate["reason"]
            elif sub == "switch":
                if _has_flag(rest, "--verify-start") and not emergency:
                    return False, "0 号位 `bot_control.py switch` 禁止附带 `--verify-start` 截屏探测"
                if _has_flag(rest, "--if-idle") and state_dir is not None and targets:
                    for tgt in targets:
                        gate = check_probe_gate(
                            state_dir, bot, tgt, ["/screen"],
                            now=now, zero_seats=zero_seats, mode=mode,
                            emergency_reason=emergency,
                        )
                        if not gate["allow"]:
                            return False, gate["reason"]
    return True, "allowed"


def _extract_paths(tool_low: str, args: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("Path", "path", "file_path", "TargetFile", "AbsolutePath", "notebook_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    if tool_low == "apply_patch":
        patch_text = str(args.get("input") or args.get("patch") or args.get("raw") or "")
        paths.extend(_APPLY_PATCH_PATH_RE.findall(patch_text))
    return paths


def _extract_command(args: dict[str, Any]) -> str:
    for key in ("CommandLine", "command", "cmd", "input"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _deny_message(bot: str, tool_name: str, detail: str) -> str:
    return (
        f"🚫 [Link16 0号位防自做约束] `{bot}` 是已登记 0 号位总控，本工具调用（`{tool_name}`）已被拦截：{detail}。\n"
        "按主人 11/30 硬约束：调研、查仓库/历史、改代码/文档、跑业务脚本一律通过 `send_feishu_msg.py` / "
        "`proactive_dispatch.py` 派给对应专业智能体（如 `tb26-link16`、`tb26-baseball-2..8`、`tx26-3d-model`），"
        "严禁 0 号位亲自查代码/查历史占用上下文或越界修改。\n"
        "允许的 0 号位合法动作：`session_work.py`、`send_feishu_msg.py`、`send_feishu_media.py`、`send_feishu_file.py`、`bot_control.py`、`bridge_history.py`、"
        "`proactive_*` / `refresh-board.py`、`text_lint.py`、读写 `PLAN-890` / `scratch/` 转交稿与自有 `proactive/<bot>/` 状态，"
        "以及只读自身收件箱附件 `feishu/_state/inbox/<bot>/`。"
    )


def evaluate_tool_call(
    bot: str | None,
    tool_name: str,
    tool_args: dict[str, Any] | None = None,
    *,
    zero_seats: set[str] | None = None,
    mode: str | None = None,
    state_dir: str | Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Evaluate one tool call against 0-seat anti-self-execution and bandwidth rules."""
    eff_mode = mode if mode is not None else guard_mode()
    if eff_mode == "off" or not is_zero_seat(bot, zero_seats=zero_seats):
        return {"allow": True, "action": "allow", "reason": "not-zero-seat-or-off", "zero_seat": False}

    args = tool_args if isinstance(tool_args, dict) else {}
    raw_tool = str(tool_name or "").strip()
    tool_low = raw_tool.lower()

    verdict_ok = True
    detail = ""

    if tool_low in SEARCH_OR_WEB_TOOLS:
        verdict_ok = False
        detail = f"0 号位禁止直接调用检索/联网工具 `{raw_tool}`"
    elif tool_low in WRITE_TOOLS:
        paths = _extract_paths(tool_low, args)
        if not paths:
            verdict_ok = False
            detail = "未能识别写入目标路径，按最小权限拦截"
        else:
            bad = [p for p in paths if not _path_allowed_for_write(str(bot), p)]
            if bad:
                verdict_ok = False
                detail = f"写入路径不在 0 号位协调范围（仅限 PLAN-890 / scratch / 自有 proactive 状态）：{bad[0]}"
    elif tool_low in READ_TOOLS:
        paths = _extract_paths(tool_low, args)
        if not paths:
            verdict_ok = False
            detail = "未能识别读取目标路径"
        else:
            bad = [p for p in paths if not _path_allowed_for_read(str(bot), p)]
            if bad:
                verdict_ok = False
                detail = f"读取路径超出 0 号位协调文件边界（防自查代码/历史占上下文）：{bad[0]}"
    elif tool_low in SHELL_TOOLS:
        cmd = _extract_command(args)
        verdict_ok, detail = _command_allowed(cmd)
        if verdict_ok:
            verdict_ok, detail = _check_shell_bandwidth_policy(
                str(bot), cmd, state_dir=state_dir, zero_seats=zero_seats, mode=eff_mode, now=now,
            )

    if verdict_ok:
        return {"allow": True, "action": "allow", "reason": detail or "allowed", "zero_seat": True}

    msg = _deny_message(str(bot), raw_tool, detail)
    if eff_mode == "warn":
        return {"allow": True, "action": "warn", "reason": msg, "detail": detail, "zero_seat": True}
    return {"allow": False, "action": "deny", "reason": msg, "detail": detail, "zero_seat": True}


def audit_log_path(state_dir: str | Path, bot: str) -> Path:
    return Path(state_dir) / f"zero-seat-audit-{bot}.jsonl"


def append_audit(
    state_dir: str | Path,
    bot: str,
    *,
    runtime: str,
    tool_name: str,
    result: dict[str, Any],
    summary: str = "",
) -> None:
    if result.get("action") == "allow":
        return
    path = audit_log_path(state_dir, bot)
    record = {
        "ts": int(time.time()),
        "bot": bot,
        "runtime": runtime,
        "tool": tool_name,
        "action": result.get("action"),
        "detail": result.get("detail") or result.get("reason", "")[:200],
        "summary": str(summary or "")[:200],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with bridge_injection.injection_lock(Path(state_dir), "zero-seat-audit", bot):
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Link16 0 号位防自做策略检查与审计 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list-zero-seats", help="列出当前登记的 0 号位总控列表")
    p_list.add_argument("--json", action="store_true")

    p_chk = sub.add_parser("check", help="离线检验一次工具调用是否放行")
    p_chk.add_argument("--bot", required=True)
    p_chk.add_argument("--tool", required=True)
    p_chk.add_argument("--args-json", default="{}")
    p_chk.add_argument("--command", default=None, help="便捷传入 shell 命令字符串（无需手写 JSON 转义）")
    p_chk.add_argument("--path", default=None, help="便捷传入目标文件路径（无需手写 JSON 转义）")
    p_chk.add_argument("--mode", choices=["enforce", "warn", "off"], default=None)

    p_aud = sub.add_parser("audit", help="查看某 0 号位最近的防自做拦截/告警日志")
    p_aud.add_argument("--bot", required=True)
    p_aud.add_argument("--limit", type=int, default=20)
    p_aud.add_argument("--state-dir", default=str(FEISHU_DIR / "_state"))

    p_probe = sub.add_parser("probe-status", help="查看 0 号位冷却门禁与 10 分钟群控滑动窗口状态")
    p_probe.add_argument("--bot", required=True)
    p_probe.add_argument("--target", default=None)
    p_probe.add_argument("--state-dir", default=str(FEISHU_DIR / "_state"))

    args = ap.parse_args(argv)
    if args.cmd == "list-zero-seats":
        seats = sorted(registered_zero_seats())
        if args.json:
            print(json.dumps({"zero_seats": seats}, ensure_ascii=False))
        else:
            print("已登记 0 号位：", ", ".join(seats) if seats else "（无）")
        return 0
    if args.cmd == "check":
        payload = json.loads(args.args_json)
        if args.command is not None:
            payload["command"] = args.command
        if args.path is not None:
            payload["path"] = args.path
        res = evaluate_tool_call(args.bot, args.tool, payload, mode=args.mode)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["allow"] else 2
    if args.cmd == "probe-status":
        now_ts = time.time()
        state = _prune_probe_state(_load_probe_state(args.state_dir, args.bot), now_ts)
        if args.target:
            gate = check_probe_gate(args.state_dir, args.bot, args.target, ["/screen"], now=now_ts)
            print(json.dumps({"bot": args.bot, "target": args.target, "gate": gate, "state": state}, ensure_ascii=False, indent=2))
            return 0 if gate["allow"] else 2
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "audit":
        path = audit_log_path(args.state_dir, args.bot)
        if not path.is_file():
            print(f"暂无审计记录：{path}")
            return 0
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-args.limit:]
        for ln in lines:
            print(ln)
        return 0
    return 1


if __name__ == "__main__":
    try:
        from bridge_env import force_utf8_std
        force_utf8_std()
    except Exception:
        pass
    raise SystemExit(main())
