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
        ``send_feishu_file.py``, ``bot_control.py``, ``bridge_history.py``,
        ``proactive_*.py``, ``refresh-board.py``, ``text_lint.py``,
        ``open_local.py``, ``agent_profile_cli.py platforms``,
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
import os
import posixpath
import re
import shlex
import sys
import time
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
        "允许的 0 号位合法动作：`session_work.py`、`send_feishu_msg.py`、`bot_control.py`、`bridge_history.py`、"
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
) -> dict[str, Any]:
    """Evaluate one tool call against 0-seat anti-self-execution rules."""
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
