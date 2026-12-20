#!/usr/bin/env python3
"""Sanitize Antigravity CLI (agy) transcripts into Link16's milestone-v1 contract.

Private ``thinking`` blocks, raw shell commands, tool arguments/outputs, and raw
provider error messages never enter public progress cards, final answers, or
handoff excerpts. When compact ``transcript.jsonl`` marks ``"content"`` inside
``truncated_fields``, the untruncated public content is resolved from the
sibling ``transcript_full.jsonl`` by matching ``step_index`` (falling back to
line index).
"""
from __future__ import annotations

import json
import re
import time
from copy import deepcopy
from pathlib import Path

import a2a_anti_loop
from bridge_events import (
    MilestoneAccumulator,
    _literal_command_paths,
    _ordered_unique,
    _safe_relative_path,
)

CONTRACT = "milestone-v1"
INVOCATION_POLICY_TAG = "[Link16 Antigravity bridge policy]"

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_TRAILING_META_RE = re.compile(
    r"\s*<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*$",
    re.DOTALL,
)
_STOP_HOOK_BLOCK_RE = re.compile(r"Stop\s+hook\s+blocked\s+termination", re.IGNORECASE)
_INTERNAL_WAKEUP_RE = re.compile(
    r"(?:^|\n)\[Message\]\s+(?:timestamp=|sender=|background\s+task|task\b|subagent\b)",
    re.IGNORECASE,
)


def _is_stop_hook_block_message(rec: dict) -> bool:
    if rec.get("type") != "SYSTEM_MESSAGE":
        return False
    return bool(_STOP_HOOK_BLOCK_RE.search(str(rec.get("content") or "")))


def _is_internal_wakeup_message(rec: dict) -> bool:
    if rec.get("type") != "SYSTEM_MESSAGE":
        return False
    if rec.get("source") == "SYSTEM_SDK":
        return False
    if _is_stop_hook_block_message(rec):
        return False
    content = str(rec.get("content") or "")
    if _INTERNAL_WAKEUP_RE.search(content):
        return True
    return rec.get("source") == "SYSTEM"

# Hard-error deny rules run FIRST so auth/quota/policy/crash failures never auto-retry.
_HARD_ERROR_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "auth_or_eligibility",
        re.compile(
            r"(?:eligibility\s+check\s+failed|oauth2?|/userinfo\b|not\s+logged\s+in|"
            r"sign\s+in\s+with\s+google|authentication_error|unauthenticated|"
            r"unauthorized|invalid_grant|token\s+expired|\b401\b|\b403\b|"
            r"\bforbidden\b|permission\s+denied)",
            re.IGNORECASE,
        ),
        "认证、权限或资格校验失败",
    ),
    (
        "quota_or_rate_limit",
        re.compile(
            r"(?:quota\s+exceeded|insufficient\s+quota|resource_exhausted|"
            r"rate[_\s-]?limit|too\s+many\s+requests|\b429\b|billing)",
            re.IGNORECASE,
        ),
        "额度耗尽或限流受限",
    ),
    (
        "region_or_precondition",
        re.compile(
            r"(?:failed_precondition|user\s+location\s+is\s+not\s+supported|"
            r"location\s+is\s+not\s+supported)",
            re.IGNORECASE,
        ),
        "代理地域不受支持或服务端前置条件受阻（400 FAILED_PRECONDITION）",
    ),
    (
        "model_or_endpoint_not_found",
        re.compile(
            r"(?:model\s+not\s+found|models/[^\s]+\s+(?:is\s+)?not\s+found|"
            r"selected\s+model\s+[^\r\n]{0,80}not\s+available)",
            re.IGNORECASE,
        ),
        "模型或服务端接口不存在（404 NOT_FOUND）",
    ),
    (
        "inline_media_budget",
        re.compile(
            r"(?:mediaresolve|inline\s+media\s+budget\s+exceeded|"
            r"request\s+media\s+exceeds\s+limit)",
            re.IGNORECASE,
        ),
        "内联媒体超 24 MiB 单请求硬上限（需 /new 清会话并改用单视频子代理审片）",
    ),
    (
        "policy_or_budget",
        re.compile(
            r"(?:invalid_argument|invalid_prompt|policy\s+violation|safety\s+block|"
            r"content\s+filter|token\s+budget|context[_\s]length|maximum\s+context|"
            r"bad\s+request|\b400\b)",
            re.IGNORECASE,
        ),
        "请求参数、策略或上下文超限",
    ),
    (
        "runtime_crash",
        re.compile(
            r"(?:panic:|segmentation\s+fault|out\s+of\s+memory|\boom\b|signal:\s*killed)",
            re.IGNORECASE,
        ),
        "运行进程异常崩溃",
    ),
)

# Transient upstream network blip allow rules (evaluated ONLY after hard-error deny list).
_TRANSIENT_NETWORK_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "agy_network_banner",
        re.compile(r"there\s+was\s+a\s+network\s+issue\s+connecting\s+to\s+the\s+server", re.IGNORECASE),
        "上游服务瞬时网络抖动",
    ),
    (
        "tls_handshake_timeout",
        re.compile(r"(?:tls\s+handshake\s+timeout|remote\s+error:\s*tls)", re.IGNORECASE),
        "上游连接 TLS 握手超时",
    ),
    (
        "stream_transport_eof",
        re.compile(
            r"(?:streamGenerateContent|API\s+error\s*\(attempt\s+\d+\)).{0,240}"
            r"(?:\bEOF\b|timeout|connection\s+reset|broken\s+pipe|wsarecv|wsasend|"
            r"dial\s+tcp|no\s+such\s+host|502|503|504|unavailable|bad\s+gateway|service\s+unavailable)",
            re.IGNORECASE | re.DOTALL,
        ),
        "上游流式接口瞬时断连（EOF/超时）",
    ),
    (
        "transport_reset_or_timeout",
        re.compile(
            r"(?:unexpected\s+eof|connection\s+reset\s+by\s+peer|broken\s+pipe|"
            r"i/o\s+timeout|context\s+deadline\s+exceeded|http2:\s*(?:client\s+connection\s+lost|server\s+sent\s+goaway)|"
            r"502\s+bad\s+gateway|503\s+service\s+unavailable|504\s+gateway\s+timeout|"
            r"dial\s+tcp[^\r\n]{0,120}(?:timeout|reset|refused|no\s+such\s+host))",
            re.IGNORECASE,
        ),
        "上游连接瞬时超时或重置",
    ),
)

_TERMINAL_STOP_REASONS = frozenset({
    "ERROR",
    "USER_CANCELED",
    "MAX_INVOCATIONS",
    "MAX_FORCED_INVOCATIONS",
    "MAX_TOKEN_BUDGET_EXCEEDED",
    "TERMINAL_CUSTOM_HOOK",
})

# Canonical Antigravity CLI tool name -> (tool_family, display program).
_TOOLS = {
    "read_file": ("read", "读取"),
    "view_file": ("read", "读取"),
    "list_dir": ("read", "目录"),
    "find_by_name": ("search", "文件搜索"),
    "grep_search": ("search", "内容搜索"),
    "search_web": ("search", "Web 搜索"),
    "write_file": ("file_change", "文件修改"),
    "write_to_file": ("file_change", "文件修改"),
    "edit_file": ("file_change", "文件修改"),
    "replace_file_content": ("file_change", "文件修改"),
    "multi_replace_file_content": ("file_change", "文件修改"),
    "run_command": ("shell", "Shell"),
    "manage_task": ("shell", "后台任务"),
    "invoke_subagent": ("external", "子智能体"),
    "define_subagent": ("external", "子智能体"),
    "manage_subagents": ("external", "子智能体"),
    "send_message": ("external", "代理消息"),
    "schedule": ("external", "定时任务"),
    "run_workflow": ("external", "工作流"),
    "swarm": ("external", "Swarm"),
    "ask_question": ("external", "提问"),
}

_READ_TOOLS = {"read_file", "view_file", "list_dir", "find_by_name", "grep_search"}
_WRITE_TOOLS = {"write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"}
_PATH_ARG_KEYS = ("Path", "path", "TargetFile", "File", "file_path", "DirectoryPath", "SearchPath")


def strip_user_wrappers(text: object) -> str:
    """Extract the clean user prompt from Antigravity's <USER_REQUEST> envelope."""
    raw = str(text or "")
    match = _USER_REQUEST_RE.search(raw)
    if match:
        return match.group(1).strip()
    return _TRAILING_META_RE.sub("", raw).strip()


def _unquote_arg(value: object) -> str:
    """Antigravity compact transcripts may JSON-encode individual arg strings."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
    return text


def _read_jsonl(path: Path) -> list[tuple[int, dict]]:
    rows: list[tuple[int, dict]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows
    for line_no, raw in enumerate(text.splitlines(), 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict):
            rows.append((line_no, rec))
    return rows


def _full_content_index(transcript_path: Path, needed_steps: set[int], needed_lines: set[int]) -> tuple[dict[int, str], dict[int, str]]:
    """Read only requested records' ``content`` from sibling transcript_full.jsonl."""
    full_path = transcript_path.with_name("transcript_full.jsonl")
    if not full_path.is_file() or (not needed_steps and not needed_lines):
        return {}, {}
    by_step: dict[int, str] = {}
    by_line: dict[int, str] = {}
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw in enumerate(fh, 1):
                if not raw.strip():
                    continue
                if line_no not in needed_lines and not needed_steps:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                step = rec.get("step_index")
                content = rec.get("content")
                if not isinstance(content, str):
                    continue
                if isinstance(step, int) and step in needed_steps:
                    by_step[step] = content
                if line_no in needed_lines:
                    by_line[line_no] = content
    except OSError:
        return {}, {}
    return by_step, by_line


def load_transcript(transcript_path: str | Path) -> list[tuple[int, dict]]:
    """Load transcript records, hydrating truncated public ``content`` when needed."""
    path = Path(transcript_path)
    rows = _read_jsonl(path)
    if not rows:
        return rows
    needed_steps: set[int] = set()
    needed_lines: set[int] = set()
    for line_no, rec in rows:
        trunc = rec.get("truncated_fields")
        if isinstance(trunc, list) and "content" in trunc and rec.get("type") in {"PLANNER_RESPONSE", "USER_INPUT"}:
            if isinstance(rec.get("step_index"), int):
                needed_steps.add(rec["step_index"])
            needed_lines.add(line_no)
    if not needed_steps and not needed_lines:
        return rows
    by_step, by_line = _full_content_index(path, needed_steps, needed_lines)
    hydrated: list[tuple[int, dict]] = []
    for line_no, rec in rows:
        trunc = rec.get("truncated_fields")
        if isinstance(trunc, list) and "content" in trunc and rec.get("type") in {"PLANNER_RESPONSE", "USER_INPUT"}:
            step = rec.get("step_index")
            full_text = by_step.get(step) if isinstance(step, int) else None
            if full_text is None:
                full_text = by_line.get(line_no)
            if isinstance(full_text, str):
                rec = {**rec, "content": full_text}
        hydrated.append((line_no, rec))
    return hydrated


def _is_user_turn_start(rec: dict) -> bool:
    return rec.get("type") == "USER_INPUT"


def _current_turn_slice(rows: list[tuple[int, dict]]) -> tuple[int, list[tuple[int, dict]]]:
    """A background task can start a new invocation under the same user input."""
    last_idx = -1
    for idx, (_line_no, rec) in enumerate(rows):
        if _is_user_turn_start(rec):
            last_idx = idx
    if last_idx < 0:
        return 0, rows
    # Only our PreInvocation policy in an SDK-authored system step marks a
    # boundary. A tool result or quoted policy in user/model text cannot do so.
    saw_policy = False
    for idx in range(last_idx + 1, len(rows)):
        rec = rows[idx][1]
        if (rec.get("type") == "SYSTEM_MESSAGE" and rec.get("source") == "SYSTEM_SDK"
                and any(line.startswith(INVOCATION_POLICY_TAG)
                        for line in str(rec.get("content") or "").splitlines())):
            if saw_policy:
                last_idx = idx
            saw_policy = True
    line_no, boundary = rows[last_idx]
    step_idx = boundary.get("step_index")
    return (int(step_idx) if isinstance(step_idx, int) else line_no), rows[last_idx:]


def _tool_event_payload(name: str, args: dict | None, workspace_root: str | Path | None) -> tuple[str, dict]:
    tool_name = str(name or "").strip()
    family, program = _TOOLS.get(tool_name, ("external", "工具"))
    payload: dict = {"tool_family": family, "program": program, "status": "completed"}
    args = args if isinstance(args, dict) else {}
    if workspace_root:
        if tool_name in _READ_TOOLS or tool_name in _WRITE_TOOLS:
            paths = []
            for key in _PATH_ARG_KEYS:
                raw = _unquote_arg(args.get(key))
                rel = _safe_relative_path(raw, workspace_root)
                if rel:
                    paths.append(rel)
            paths = _ordered_unique(paths)
            if paths:
                if tool_name in {"write_file", "write_to_file"}:
                    payload["write_paths"] = paths
                elif tool_name in _WRITE_TOOLS:
                    payload["write_paths"] = paths
                else:
                    payload["access_paths"] = paths
        elif tool_name == "run_command":
            cmd = _unquote_arg(args.get("CommandLine") or args.get("command"))
            paths = _literal_command_paths(cmd, workspace_root)
            if paths:
                payload["access_paths"] = paths
    return program, payload


def current_user_step(transcript_path: str | Path | None) -> int:
    """Return the step_index (or line_no) of the latest USER_INPUT in transcript."""
    rows = _read_jsonl(Path(transcript_path)) if transcript_path else []
    user_step, _ = _current_turn_slice(rows)
    return user_step


def _step_id(line_no: int, rec: dict) -> int:
    step = rec.get("step_index")
    return int(step) if isinstance(step, int) else line_no


def build_progress_record(
    transcript_path: str | Path | None,
    *,
    conversation_id: str,
    workspace_root: str | Path | None = None,
    route: dict | None = None,
    turn_key: str | None = None,
    workline_gate: str | None = None,
    fallback_tool: dict | None = None,
    after_step: int | None = None,
) -> dict | None:
    """Build one sanitized milestone-v1 progress record for the active turn."""
    cid = str(conversation_id or "agy")
    rows = load_transcript(transcript_path) if transcript_path else []
    user_step, turn_rows = _current_turn_slice(rows)
    if after_step is not None:
        turn_rows = [(ln, r) for ln, r in turn_rows if _step_id(ln, r) > after_step]
    turn_id = f"agy:{cid}:{user_step}" if after_step is None else f"agy:{cid}:{user_step}:{after_step}"
    acc = MilestoneAccumulator()
    acc.turn = turn_id
    applied = 0
    usage: dict[str, int] = {}

    for line_no, rec in turn_rows:
        if rec.get("type") != "PLANNER_RESPONSE":
            continue
        step = rec.get("step_index")
        step_id = step if isinstance(step, int) else line_no
        for key in ("input_tokens", "output_tokens", "cache_read_tokens"):
            val = rec.get(key)
            if isinstance(val, int) and val >= 0:
                usage[key] = usage.get(key, 0) + val
        tool_calls = rec.get("tool_calls")
        has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0
        if not has_tools:
            # Final non-tool response belongs to Stop/answer only, never progress.
            continue
        # Only explicit public content (NEVER private `thinking`) enters commentary.
        content = str(rec.get("content") or "").strip()
        if content:
            if acc.apply({
                "event_id": f"agy:{cid}:{step_id}:commentary",
                "event_type": "commentary",
                "turn": turn_id,
                "label": "💬 " + content,
                "payload": {"text": content},
            }):
                applied += 1
        for idx, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            label, payload = _tool_event_payload(
                call.get("name"), call.get("args"), workspace_root
            )
            if acc.apply({
                "event_id": f"agy:{cid}:{step_id}:tool:{idx}",
                "event_type": "tool",
                "turn": turn_id,
                "label": label,
                "payload": payload,
            }):
                applied += 1

    if not applied and isinstance(fallback_tool, dict) and fallback_tool.get("name"):
        label, payload = _tool_event_payload(
            fallback_tool.get("name"), fallback_tool.get("args"), workspace_root
        )
        step_id = fallback_tool.get("stepIdx") or fallback_tool.get("id") or "0"
        if acc.apply({
            "event_id": f"agy:{cid}:hook:{step_id}",
            "event_type": "tool",
            "turn": turn_id,
            "label": label,
            "payload": payload,
        }):
            applied += 1

    if not applied:
        return None
    record = acc.progress_record(session=cid, route=deepcopy(route) if route else None)
    record["runtime"] = "agy"
    record["root_turn"] = turn_id
    record["turn"] = turn_id
    if usage:
        record["usage"] = usage
    if turn_key:
        record["turn_key"] = turn_key
    if workline_gate:
        record["workline_gate"] = workline_gate
    return record


def latest_turn_error(transcript_path: str | Path | None) -> str:
    """Return the latest ``ERROR_MESSAGE`` string in the current user turn slice, if any."""
    if not transcript_path:
        return ""
    rows = load_transcript(transcript_path)
    _user_step, turn_rows = _current_turn_slice(rows)
    for _line_no, rec in reversed(turn_rows):
        if rec.get("type") == "ERROR_MESSAGE":
            err = str(rec.get("error") or rec.get("content") or "").strip()
            if err:
                return err
    return ""


_UPSTREAM_ENTITY_404_RE = re.compile(
    r"(?:requested\s+entity\s+was\s+not\s+found|\bnot_found\b|"
    r"\b404\s+not\s+found\b|(?:code|status)\s*[:=]\s*404\b)",
    re.IGNORECASE,
)


def _has_prior_successful_response(transcript_path: str | Path | None) -> bool:
    if not transcript_path:
        return False
    rows = _read_jsonl(Path(transcript_path))
    for _line_no, rec in rows:
        if rec.get("type") != "PLANNER_RESPONSE":
            continue
        if rec.get("status") == "DONE" or rec.get("content") or rec.get("tool_calls"):
            return True
    return False


def classify_error(
    error_text: str | None = None,
    *,
    transcript_path: str | Path | None = None,
    screen_text: str | None = None,
) -> dict:
    """Classify an Antigravity CLI turn error into recoverable transient network vs hard error.

    Hard-error rules (auth/OAuth/eligibility, quota/429, policy/budget, process crash)
    ALWAYS take precedence over transient transport patterns so non-recoverable errors
    never trigger auto-continue. Returned ``summary`` is strictly a sanitized category
    label (never leaks raw tokens, URLs, or exception traces).
    """
    parts = [
        str(error_text or "").strip(),
        latest_turn_error(transcript_path) if transcript_path else "",
        str(screen_text or "").strip(),
    ]
    combined = "\n".join(p for p in parts if p)
    if not combined:
        return {
            "kind": "unknown_error",
            "recoverable": False,
            "code": "empty",
            "summary": "未知运行错误",
        }
    for code, pattern, summary in _HARD_ERROR_RULES:
        if pattern.search(combined):
            return {
                "kind": "hard_error",
                "recoverable": False,
                "code": code,
                "summary": summary,
            }
    if _UPSTREAM_ENTITY_404_RE.search(combined):
        if _has_prior_successful_response(transcript_path):
            return {
                "kind": "transient_upstream_404",
                "recoverable": True,
                "code": "transient_entity_not_found_404",
                "max_retries": 1,
                "summary": "上游服务端中段瞬时 404（Requested entity was not found）",
            }
        return {
            "kind": "hard_error",
            "recoverable": False,
            "code": "model_or_endpoint_not_found",
            "summary": "模型或服务端接口不存在（404 NOT_FOUND）",
        }
    for code, pattern, summary in _TRANSIENT_NETWORK_RULES:
        if pattern.search(combined):
            return {
                "kind": "transient_network",
                "recoverable": True,
                "code": code,
                "summary": summary,
            }
    return {
        "kind": "unknown_error",
        "recoverable": False,
        "code": "unclassified",
        "summary": "未知运行错误",
    }


def build_answer_record(
    transcript_path: str | Path | None,
    *,
    conversation_id: str,
    termination_reason: str = "NO_TOOL_CALL",
    route: dict | None = None,
    turn_key: str | None = None,
    after_step: int | None = None,
    error_text: str | None = None,
    retry_summary: str | None = None,
) -> tuple[int, dict]:
    """Extract the final public answer for the current turn from transcript.

    When ``after_step`` is provided (e.g. a reactive background-task wakeup
    continuing under the same ``USER_INPUT`` step), only non-tool
    ``PLANNER_RESPONSE`` records strictly after ``after_step`` are collected
    and a unique anchor ``agy:<cid>:<user_step>:<answer_step>`` is emitted.
    Private ``thinking``, tool outputs, and raw error strings are excluded.
    """
    cid = str(conversation_id or "agy")
    rows = load_transcript(transcript_path) if transcript_path else []
    user_step, turn_rows = _current_turn_slice(rows)

    slice_is_wakeup = bool(
        turn_rows
        and turn_rows[0][1].get("type") == "SYSTEM_MESSAGE"
        and turn_rows[0][1].get("source") == "SYSTEM_SDK"
    )
    segments: list[dict] = []
    cur_texts: list[tuple[str, bool]] = []
    cur_after_wakeup = False
    pending_stop_block = False
    saw_wakeup_in_scan = False
    all_final_texts: list[str] = []
    last_answer_step = after_step if after_step is not None else user_step
    for line_no, rec in turn_rows:
        sid = _step_id(line_no, rec)
        if after_step is not None and sid <= after_step:
            continue
        if _is_stop_hook_block_message(rec):
            pending_stop_block = True
            continue
        if _is_internal_wakeup_message(rec):
            saw_wakeup_in_scan = True
            if cur_texts:
                segments.append({"texts": cur_texts, "after_wakeup": cur_after_wakeup})
                cur_texts = []
            cur_after_wakeup = True
            pending_stop_block = False
            continue
        if rec.get("type") != "PLANNER_RESPONSE":
            continue
        tool_calls = rec.get("tool_calls")
        if isinstance(tool_calls, list) and len(tool_calls) > 0:
            continue
        text = str(rec.get("content") or "").strip()
        if text:
            cur_texts.append((text, pending_stop_block))
            all_final_texts.append(text)
            last_answer_step = sid
            pending_stop_block = False
    if cur_texts:
        segments.append({"texts": cur_texts, "after_wakeup": cur_after_wakeup})

    group_route = isinstance(route, dict) and route.get("kind") in a2a_anti_loop.GROUP_ROUTE_KINDS
    substantive_segments: list[tuple[str, bool]] = []
    for seg in segments:
        seg_entries = seg["texts"]
        if (
            group_route
            and seg_entries
            and seg_entries[-1][1]
            and a2a_anti_loop.is_no_reply(seg_entries[-1][0])
        ):
            continue
        real_texts = [t for t, _sb in seg_entries if not a2a_anti_loop.is_no_reply(t)]
        if real_texts:
            chosen = real_texts[-1]
            if not substantive_segments or substantive_segments[-1][0] != chosen:
                substantive_segments.append((chosen, bool(seg["after_wakeup"])))

    has_new_content = bool(all_final_texts)
    if after_step is not None and has_new_content:
        anchor = f"agy:{cid}:{user_step}:{last_answer_step}"
    else:
        anchor = f"agy:{cid}:{user_step}"

    reason = str(termination_reason or "").strip().upper()
    if substantive_segments:
        latest_text = "\n\n".join(text for text, _after in substantive_segments)
        only_no_reply = False
        internal_wakeup = slice_is_wakeup or all(after for _text, after in substantive_segments)
    elif all_final_texts:
        latest_text = all_final_texts[-1]
        only_no_reply = a2a_anti_loop.is_no_reply(latest_text)
        internal_wakeup = slice_is_wakeup or saw_wakeup_in_scan or (after_step is not None)
    else:
        latest_text = ""
        only_no_reply = False
        internal_wakeup = slice_is_wakeup or saw_wakeup_in_scan
    err_info = None
    if reason in {"", "NO_TOOL_CALL", "TERMINAL_STEP_TYPE", "INJECTED_RESPONSE"} and latest_text:
        answer_text = latest_text + "\n\n---\n✅ 已完成"
    elif reason == "USER_CANCELED":
        answer_text = "⏹ Antigravity 本轮已取消。"
    elif reason == "ERROR":
        err_info = classify_error(error_text, transcript_path=transcript_path)
        note = str(retry_summary or "").strip()
        if note:
            answer_text = f"⚠️ Antigravity 本轮执行出错（{note}），未完成。"
        else:
            answer_text = "⚠️ Antigravity 本轮执行出错，未完成。"
    elif reason in {"MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS"}:
        answer_text = "⚠️ Antigravity 已达到本轮最大调用步数上限，未完成。"
    elif reason == "MAX_TOKEN_BUDGET_EXCEEDED":
        answer_text = "⚠️ Antigravity 已超出本轮 Token 预算上限，未完成。"
    elif reason == "TERMINAL_CUSTOM_HOOK":
        answer_text = "⚠️ Antigravity 本轮被自定义 Hook 终止，未完成。"
    else:
        answer_text = "⚠️ Antigravity 已结束本轮，但没有可验证的最终回复。"

    record = {
        "kind": "answer",
        "runtime": "agy",
        "session": cid,
        "anchor": anchor,
        "answer_step": last_answer_step,
        "has_new_content": has_new_content,
        "latest_text": latest_text,
        "internal_wakeup": bool(internal_wakeup),
        "only_no_reply": bool(only_no_reply),
        "text": answer_text,
        "ts": int(time.time()),
    }
    if reason:
        record["termination_reason"] = reason
    if err_info:
        record["error_kind"] = err_info["kind"]
        record["recoverable_network"] = err_info["recoverable"]
        record["error_code"] = err_info["code"]
    if route:
        record["route"] = deepcopy(route)
    if turn_key:
        record["turn_key"] = turn_key
    return user_step, record


def activity_from_transcript(
    transcript_path: str | Path,
    *,
    stop_cursor: dict | None = None,
    conversation_id: str | None = None,
) -> dict:
    """Compute Watchdog R8 live activity strictly from structured transcript rows.

    When ``stop_cursor`` confirms that the Stop hook already fired with a
    terminal reason (such as ``ERROR`` or ``USER_CANCELED``) for the latest
    ``USER_INPUT`` step, report ``idle`` rather than staying falsely ``active``.
    """
    path = Path(transcript_path)
    if not path.is_file():
        raise FileNotFoundError(str(path))
    rows = _read_jsonl(path)
    key = None
    cur_user_step: int | None = None
    ended = True
    pending: list[str] = []
    for line_no, rec in rows:
        kind = rec.get("type")
        if kind == "USER_INPUT":
            step = rec.get("step_index")
            cur_user_step = step if isinstance(step, int) else line_no
            key = (path.name, cur_user_step)
            ended = False
            pending = []
        elif kind == "PLANNER_RESPONSE":
            tool_calls = rec.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                pending = [
                    str(call["name"])
                    for call in tool_calls
                    if isinstance(call, dict) and call.get("name")
                ]
                ended = False
            elif rec.get("status") == "DONE":
                pending = []
                ended = True
            else:
                ended = False
        elif kind == "GENERIC" and pending:
            pending.pop(0)
    if not ended and isinstance(stop_cursor, dict) and cur_user_step is not None:
        stop_reason = str(stop_cursor.get("termination_reason") or "").strip().upper()
        stop_cid = str(stop_cursor.get("conversation_id") or "")
        cid_ok = (not conversation_id) or (not stop_cid) or (stop_cid == str(conversation_id))
        if (
            cid_ok
            and stop_cursor.get("user_step") == cur_user_step
            and stop_reason in _TERMINAL_STOP_REASONS
        ):
            return {
                "state": "idle",
                "key": None,
                "reason": f"当前回合已终止（{stop_reason}），等待续跑或下一步指令",
            }
    if key is None or ended:
        return {"state": "idle", "key": None, "reason": "回合已结束，等待下一步指令"}
    if "ask_question" in pending:
        return {"state": "waiting", "key": None, "reason": "等待用户回答或确认"}
    return {
        "state": "active",
        "key": key,
        "tool_running": bool(pending),
        "reason": "工具尚未结束" if pending else "当前回合执行中",
    }


def completed_prior_turn_records(
    transcript_path: str | Path | None,
    *,
    conversation_id: str,
    stop_cursor: dict | None = None,
) -> list[dict]:
    if not transcript_path or not conversation_id:
        return []
    rows = load_transcript(transcript_path)
    user_indices = [idx for idx, (_ln, rec) in enumerate(rows) if _is_user_turn_start(rec)]
    if len(user_indices) < 2:
        return []
    import turn_delivery_guard
    cid = str(conversation_id)
    cursor_step = None
    if isinstance(stop_cursor, dict) and str(stop_cursor.get("conversation_id") or "") == cid:
        if isinstance(stop_cursor.get("user_step"), int):
            cursor_step = stop_cursor["user_step"]
    recovered: list[dict] = []
    for pos in range(len(user_indices) - 1):
        u_start = user_indices[pos]
        u_end = user_indices[pos + 1]
        u_line, u_rec = rows[u_start]
        u_step = _step_id(u_line, u_rec)
        if cursor_step is not None and u_step <= cursor_step:
            continue
        prompt = strip_user_wrappers(u_rec.get("content"))
        if "[飞书 " not in prompt:
            continue
        route = turn_delivery_guard.route_from_prompt(prompt)
        final_texts: list[str] = []
        last_ans_step = u_step
        for ln, rec in rows[u_start + 1 : u_end]:
            if rec.get("type") != "PLANNER_RESPONSE":
                continue
            tcalls = rec.get("tool_calls")
            if isinstance(tcalls, list) and len(tcalls) > 0:
                continue
            txt = str(rec.get("content") or "").strip()
            if txt:
                final_texts.append(txt)
                last_ans_step = _step_id(ln, rec)
        if not final_texts:
            continue
        latest_text = final_texts[-1]
        only_no_reply = a2a_anti_loop.is_no_reply(latest_text)
        record = {
            "kind": "answer",
            "runtime": "agy",
            "session": cid,
            "anchor": f"agy:{cid}:{u_step}",
            "answer_step": last_ans_step,
            "has_new_content": True,
            "latest_text": latest_text,
            "internal_wakeup": False,
            "only_no_reply": bool(only_no_reply),
            "text": latest_text + "\n\n---\n✅ 已完成",
            "ts": int(time.time()),
            "termination_reason": "PRIOR_TURN_RECOVERY",
            "route": deepcopy(route),
        }
        recovered.append({
            "user_step": u_step,
            "prompt": prompt,
            "route": route,
            "answer": record,
        })
    return recovered


def public_transcript_messages(transcript_path: str | Path) -> list[dict]:
    """Extract only public user/assistant text for bounded handoff context."""
    rows = load_transcript(transcript_path)
    messages: list[dict] = []
    for line_no, rec in rows:
        kind = rec.get("type")
        if kind == "USER_INPUT":
            text = strip_user_wrappers(rec.get("content"))
            if text:
                messages.append({"line": line_no, "role": "user", "text": text})
        elif kind == "PLANNER_RESPONSE":
            text = str(rec.get("content") or "").strip()
            if text:
                messages.append({"line": line_no, "role": "assistant", "text": text})
    return messages
