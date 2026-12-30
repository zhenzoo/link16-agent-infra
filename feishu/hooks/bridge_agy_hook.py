#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified Feishu bridge lifecycle hook for Antigravity CLI (agy).

Installed into ``~/.gemini/config/hooks.json`` under the ``link16-bridge`` key.
Strictly env-scoped to ``FEISHU_BRIDGE_SESSION``: ordinary interactive ``agy``
sessions exit immediately with a no-op JSON response and zero side effects.

Events handled:
  - SessionStart   -> bind exact conversationId & transcriptPath for this bot.
  - PreInvocation  -> on invocationNum==0, lock turn route, confirm inbox,
                      begin workline turn, and inject Link16 bridge context.
  - PreToolUse     -> deny ``ask_question`` picker in Feishu-hosted sessions.
  - PostToolUse    -> append sanitized ``milestone-v1`` progress to outbox.
  - Stop           -> enforce workline/delivery stop gate once, then emit
                      deduplicated final ``answer`` and clear active route.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

FEISHU_DIR = Path(__file__).resolve().parents[1]
HOOKS_DIR = Path(__file__).resolve().parent
for _p in (str(FEISHU_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import a2a_anti_loop  # noqa: E402
import agy_auto_continue  # noqa: E402
import agy_events  # noqa: E402
import agy_media_guard  # noqa: E402
import bridge_env  # noqa: E402
import bridge_inbox  # noqa: E402
import bridge_injection  # noqa: E402
import session_work  # noqa: E402
import turn_delivery_guard  # noqa: E402

AGY_BRIDGE_POLICY = (
    f"{agy_events.INVOCATION_POLICY_TAG} 本会话由飞书/wmux 托管。"
    "1) 绝对不要调用 ask_question 弹终端选择题；授权范围内的可逆决定直接执行，"
    "确需主人决定时改用普通文字说明选项与推荐并回复。"
    "2) 私有 thinking 不会展示在飞书卡片中；多步任务进行中请在调用工具时输出简短公开进度"
    "（当前阶段/结论/ETA），它们会实时更新到进行中卡片。"
    "3) 群聊（a2a/p2a-ext）仅需消化其他 bot 回执或验收结单、无需回群时，"
    "最终只输出 [NO_REPLY] 即可静默结单，不发群卡片也不触发互回循环；"
    "主人私聊（p2a）严禁使用 [NO_REPLY] 静默结单或刷字面 [NO_REPLY] 卡片。"
    "4) Antigravity 单请求内联媒体硬上限为 24 MiB（25,165,824 字节，Base64 膨胀约 1.33 倍，超限会永久锁死会话）；"
    "严禁在主会话直接 read_file >3 MiB 视频/音频，每条原片须委派一次性 invoke_subagent（每子代理只审 1 条，单条 >13.5 MiB 先用 ffmpeg 转 <=6 MiB 审片副本），多张图片先缩至 <=720px JPG 再 read_file。"
)


def _read_stdin_json() -> dict:
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    raw = stream.read()
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    if not text.strip():
        return {}
    data = json.loads(text.lstrip("\ufeff"))
    return data if isinstance(data, dict) else {}


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def _noop(event: str) -> None:
    if event == "PreToolUse":
        _emit({"decision": "allow"})
    elif event == "Stop":
        _emit({"decision": "stop"})
    else:
        _emit({})


def _state_dir() -> Path:
    d = os.environ.get("FEISHU_BRIDGE_OUTBOX_DIR")
    if d and os.path.isdir(d):
        return Path(d)
    return Path(__file__).resolve().parents[2] / "_autopilot"


def _session_binding_path(sd: Path, bot: str) -> Path:
    return sd / f"bridge-agy-session-{bot}.json"


def _read_session_binding(sd: Path, bot: str) -> dict | None:
    path = _session_binding_path(sd, bot)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _transcript_is_subagent(tp: str | None, parent_cid: str) -> bool:
    if not tp:
        return False
    path = Path(tp)
    if not path.is_file():
        return False
    try:
        rows = agy_events._read_jsonl(path)
    except OSError:
        return False
    if not rows:
        return False
    has_user_input = False
    sender_marker = f"sender={parent_cid}" if parent_cid else ""
    for _ln, rec in rows:
        kind = rec.get("type")
        if kind == "USER_INPUT":
            has_user_input = True
        elif kind == "SYSTEM_MESSAGE" and sender_marker and sender_marker in str(rec.get("content") or ""):
            return True
    return not has_user_input


def _is_agy_subagent(sd: Path, bot: str, inp: dict, event: str) -> bool:
    if inp.get("parentConversationId") or inp.get("isSubagent") or inp.get("subagentType"):
        return True
    cid = str(inp.get("conversationId") or "").strip()
    if not cid:
        return False
    binding = _read_session_binding(sd, bot)
    binding_closed = isinstance(binding, dict) and bool(binding.get("closed"))
    bound_cid = (
        str(binding.get("conversation_id") or "").strip()
        if isinstance(binding, dict) and not binding_closed
        else ""
    )
    active_route = None
    try:
        active_route = turn_delivery_guard.read_route(sd, bot)
    except OSError:
        active_route = None
    active_cid = (
        str(active_route.get("session") or "").strip()
        if isinstance(active_route, dict) and active_route.get("active")
        else ""
    )
    if cid == bound_cid or cid == active_cid:
        return False
    if binding_closed:
        return False
    if active_cid and active_cid != cid:
        if bound_cid and active_cid == bound_cid:
            return True
        if _transcript_is_subagent(inp.get("transcriptPath"), active_cid):
            return True
        if event == "PreInvocation" and agy_events.strip_user_wrappers(inp.get("lastUserInput")):
            return False
        if event == "SessionStart" and not bound_cid:
            return False
        return True
    if bound_cid and bound_cid != cid:
        if event == "PreInvocation" and not agy_events.strip_user_wrappers(inp.get("lastUserInput")):
            return True
        if _transcript_is_subagent(inp.get("transcriptPath"), bound_cid):
            return True
    return False


def _stop_cursor_path(sd: Path, bot: str) -> Path:
    return sd / f"bridge-agy-stop-cursor-{bot}.json"


def _save_session_binding(sd: Path, bot: str, inp: dict) -> None:
    cid = str(inp.get("conversationId") or "").strip()
    tp = str(inp.get("transcriptPath") or "").strip()
    if not cid and not tp:
        return
    record = {
        "bot": bot,
        "profile": os.environ.get("LINK16_AGENT_PROFILE") or "",
        "cwd": str(inp.get("cwd") or ""),
        "conversation_id": cid,
        "transcript_path": tp,
        "closed": False,
        "ts": int(time.time()),
    }
    try:
        sd.mkdir(parents=True, exist_ok=True)
        bridge_injection.atomic_write_json(_session_binding_path(sd, bot), record)
    except OSError:
        pass


def _append_outbox(sd: Path, bot: str, record: dict) -> None:
    outbox = sd / f"bridge-outbox-{bot}.jsonl"
    outbox.parent.mkdir(parents=True, exist_ok=True)
    with outbox.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _read_stop_cursor(sd: Path, bot: str) -> dict | None:
    path = _stop_cursor_path(sd, bot)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save_stop_cursor(
    sd: Path,
    bot: str,
    cid: str,
    user_step: int,
    answer_step: int | None = None,
    turn_key: str | None = None,
    termination_reason: str | None = None,
) -> None:
    payload: dict = {
        "conversation_id": str(cid),
        "user_step": user_step,
        "ts": int(time.time()),
    }
    if isinstance(answer_step, int):
        payload["answer_step"] = answer_step
    if turn_key:
        payload["turn_key"] = turn_key
    if termination_reason:
        payload["termination_reason"] = str(termination_reason)
    try:
        bridge_injection.atomic_write_json(_stop_cursor_path(sd, bot), payload)
    except OSError:
        pass


def _flush_pending_before_wakeup(sd: Path, bot: str, cid: str, tp: str | None, previous: dict) -> None:
    if not tp or not cid:
        return
    prev_tk = str(previous.get("turn_key") or "")
    prev_route = turn_delivery_guard.public_route(previous)
    cur_user_step = agy_events.current_user_step(tp)
    prev_cursor = _read_stop_cursor(sd, bot)
    after_step = None
    if prev_cursor and str(prev_cursor.get("conversation_id") or "") == cid:
        if prev_cursor.get("user_step") == cur_user_step and isinstance(prev_cursor.get("answer_step"), int):
            after_step = prev_cursor["answer_step"]
    user_step, answer = agy_events.build_answer_record(
        tp,
        conversation_id=cid,
        termination_reason="NO_TOOL_CALL",
        route=prev_route,
        turn_key=prev_tk or None,
        after_step=after_step,
    )
    answer_step = answer.get("answer_step")
    if not answer.get("has_new_content") or answer.get("only_no_reply"):
        return
    if after_step is not None and (not isinstance(answer_step, int) or answer_step <= after_step):
        return
    try:
        _clear_lint_guard(sd, bot)
        _append_outbox(sd, bot, answer)
        agy_auto_continue.on_success(sd, bot, conversation_id=cid)
        _save_stop_cursor(
            sd,
            bot,
            cid,
            user_step,
            answer_step=answer_step if isinstance(answer_step, int) else None,
            turn_key=prev_tk or None,
            termination_reason="PRE_WAKEUP_FLUSH",
        )
        if prev_tk:
            turn_delivery_guard.compare_and_clear(sd, bot, prev_tk)
    except OSError:
        pass


def _flush_missed_prior_turns(sd: Path, bot: str, cid: str, tp: str | None) -> None:
    if not tp or not cid:
        return
    missed = agy_events.completed_prior_turn_records(
        tp,
        conversation_id=cid,
        stop_cursor=_read_stop_cursor(sd, bot),
    )
    for item in missed:
        prompt = item.get("prompt") or ""
        if prompt:
            try:
                bridge_inbox.confirm_prompt(sd, bot, prompt, cid)
            except Exception:
                pass
        ans = item["answer"]
        pub_route = item["route"]
        try:
            if not a2a_anti_loop.should_suppress_no_reply(
                ans.get("latest_text"),
                pub_route,
                internal_wakeup=False,
            ):
                _append_outbox(sd, bot, ans)
            _save_stop_cursor(
                sd,
                bot,
                cid,
                int(item["user_step"]),
                answer_step=ans.get("answer_step") if isinstance(ans.get("answer_step"), int) else None,
                termination_reason="PRIOR_TURN_RECOVERY",
            )
        except OSError:
            pass


def _handle_pre_invocation(sd: Path, bot: str, inp: dict) -> None:
    _save_session_binding(sd, bot, inp)
    inv_num = inp.get("invocationNum")
    if inv_num not in (0, None):
        _emit({})
        return
    prompt = agy_events.strip_user_wrappers(inp.get("lastUserInput"))
    cid = str(inp.get("conversationId") or "")
    if cid and inp.get("transcriptPath"):
        with bridge_injection.injection_lock(sd, "agy-stop", bot):
            _flush_missed_prior_turns(sd, bot, cid, inp.get("transcriptPath"))
    bridge_inbox.confirm_prompt(sd, bot, prompt, cid or None)
    route = turn_delivery_guard.route_from_prompt(prompt)
    restored_route = agy_auto_continue.on_new_user_turn(
        sd,
        bot,
        conversation_id=cid,
        prompt=prompt,
        has_explicit_route=("[飞书" in prompt),
    )
    is_wakeup_invocation = False
    if restored_route:
        route = restored_route
    elif not prompt:
        is_wakeup_invocation = True
        previous = turn_delivery_guard.read_route(sd, bot)
        if previous and previous.get("session") == cid:
            if previous.get("active") is True:
                with bridge_injection.injection_lock(sd, "agy-stop", bot):
                    _flush_pending_before_wakeup(sd, bot, cid, inp.get("transcriptPath"), previous)
            route = turn_delivery_guard.public_route(previous)
    active = None
    try:
        gate_on = session_work.enabled()
        hint = session_work.resolve(bot, sd).get("project") or ""
        meta = {}
        if gate_on:
            meta["workline_gate"] = session_work.GATE_CONTRACT
        if is_wakeup_invocation:
            meta["internal_wakeup"] = True
        active = turn_delivery_guard.activate(
            sd, bot, route, session=cid or None,
            metadata=meta or None,
            preserve_higher_priority=True,
        )
        if gate_on:
            session_work.begin_turn(
                bot, active["turn_key"], session=cid or None, runtime="agy",
                project_hint=hint, prompt_digest=bridge_inbox.prompt_digest(prompt),
                state_dir=sd,
            )
    except (OSError, ValueError):
        pass

    parts = [AGY_BRIDGE_POLICY]
    try:
        import bridge_userprompt as up
        profile = up._profile()
        work_ctx = up._work_context(bot, sd, active)
        if work_ctx:
            parts.append(work_ctx)
        rules_inp = {
            "session_id": cid,
            "cwd": inp.get("cwd") or "",
            "transcript_path": inp.get("transcriptPath") or "",
        }
        rules_ctx = up._rules_context(bot, sd, rules_inp, profile)
        if rules_ctx:
            parts.append(rules_ctx)
        delivery_ctx = up._delivery_context(bot, sd)
        if delivery_ctx:
            parts.append(delivery_ctx)
    except Exception:  # noqa: BLE001 — auxiliary context must never break turn start
        pass

    context = "\n\n".join(p for p in parts if p)
    if context:
        _emit({
            "injectSteps": [
                {"systemMessage": {"systemMessage": context}},
            ]
        })
    else:
        _emit({})


def _handle_pre_tool_use(inp: dict, *, is_subagent: bool = False) -> None:
    tool_call = inp.get("toolCall") if isinstance(inp.get("toolCall"), dict) else {}
    if not is_subagent and tool_call.get("name") == "ask_question":
        _emit({
            "decision": "deny",
            "reason": (
                "飞书/wmux 托管会话禁止使用 ask_question 和终端选择题。"
                "请自主处理授权内的可逆决定；确需主人决定时改用普通文字说明，"
                "并继续不依赖该决定的工作。"
            ),
        })
        return
    media_deny = agy_media_guard.check_pre_tool_use(inp, is_subagent=is_subagent)
    if media_deny:
        _emit(media_deny)
        return
    _emit({"decision": "allow"})


def _post_tool_file_lint(inp: dict) -> dict | None:
    tool_call = inp.get("toolCall") if isinstance(inp.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "")
    if not tool_name or inp.get("error"):
        return None
    tool_args = tool_call.get("args") if tool_call.get("args") is not None else tool_call.get("arguments")
    workspace = inp.get("cwd") or ((inp.get("workspacePaths") or [None])[0]) or "."
    from user_text import file_feedback
    feedback = file_feedback(tool_name, tool_args, workspace)
    if feedback.get("decision") == "block" and feedback.get("reason"):
        return {"overwriteResult": str(feedback["reason"])}
    return None


def _handle_post_tool_use(sd: Path, bot: str, inp: dict) -> None:
    _save_session_binding(sd, bot, inp)
    cid = str(inp.get("conversationId") or "")
    tp = inp.get("transcriptPath")
    workspace = inp.get("cwd") or ((inp.get("workspacePaths") or [None])[0])
    tool_call = inp.get("toolCall") if isinstance(inp.get("toolCall"), dict) else {}
    fallback = {**tool_call, "stepIdx": inp.get("stepIdx")} if tool_call else None

    route = None
    turn_key = None
    workline_gate = None
    try:
        active_route = turn_delivery_guard.read_route(sd, bot)
        if isinstance(active_route, dict):
            route = turn_delivery_guard.public_route(active_route)
            turn_key = active_route.get("turn_key")
            workline_gate = active_route.get("workline_gate")
    except OSError:
        pass

    after_step = None
    prev_cursor = _read_stop_cursor(sd, bot)
    if cid and prev_cursor and str(prev_cursor.get("conversation_id") or "") == cid:
        if prev_cursor.get("user_step") == agy_events.current_user_step(tp):
            if isinstance(prev_cursor.get("answer_step"), int):
                after_step = prev_cursor["answer_step"]

    rec = agy_events.build_progress_record(
        tp,
        conversation_id=cid,
        workspace_root=workspace,
        route=route,
        turn_key=turn_key,
        workline_gate=workline_gate,
        fallback_tool=fallback,
        after_step=after_step,
    )
    if rec:
        try:
            _append_outbox(sd, bot, rec)
        except OSError:
            pass
    lint_resp = _post_tool_file_lint(inp)
    _emit(lint_resp or {})


def _lint_guard_path(sd: Path, bot: str) -> Path:
    return sd / f"bridge-agy-lint-guard-{bot}.json"


def _allow_lint_block(sd: Path, bot: str, cid: str, user_step: int, issues: list[str], *, max_blocks: int = 2) -> bool:
    if not issues:
        return False
    sig = "\n".join(issues[:12])
    path = _lint_guard_path(sd, bot)
    prev = None
    try:
        if path.is_file():
            prev = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prev = None
    count = 1
    if (
        isinstance(prev, dict)
        and str(prev.get("conversation_id") or "") == str(cid)
        and prev.get("user_step") == user_step
        and str(prev.get("sig") or "") == sig
    ):
        count = int(prev.get("count") or 0) + 1
    try:
        bridge_injection.atomic_write_json(
            path,
            {"conversation_id": str(cid), "user_step": user_step, "sig": sig, "count": count, "ts": int(time.time())},
        )
    except OSError:
        pass
    return count <= max_blocks


def _clear_lint_guard(sd: Path, bot: str) -> None:
    try:
        _lint_guard_path(sd, bot).unlink(missing_ok=True)
    except OSError:
        pass


def _finish_silent_no_reply(
    sd: Path,
    bot: str,
    cid: str,
    user_step: int,
    answer: dict,
    public_route: dict,
    turn_key: str,
    *,
    reason: str = "explicit_no_reply",
) -> None:
    _clear_lint_guard(sd, bot)
    a2a_anti_loop.record_audit(
        sd,
        bot,
        event="no_reply_suppressed",
        route=public_route,
        reason=reason,
        text=str(answer.get("text") or ""),
        runtime="agy",
    )
    agy_auto_continue.on_success(sd, bot, conversation_id=cid)
    answer_step = answer.get("answer_step")
    if cid:
        _save_stop_cursor(
            sd,
            bot,
            cid,
            user_step,
            answer_step=answer_step if isinstance(answer_step, int) else None,
            turn_key=turn_key or None,
            termination_reason="NO_REPLY_SUPPRESSED",
        )
    if turn_key:
        turn_delivery_guard.compare_and_clear(sd, bot, turn_key)
    _emit({"decision": "stop"})


def _handle_stop(sd: Path, bot: str, inp: dict) -> None:
    cid = str(inp.get("conversationId") or "")
    tp = inp.get("transcriptPath")
    term_reason = str(inp.get("terminationReason") or "NO_TOOL_CALL")
    continuation_active = bool(inp.get("continuationActive"))

    active_route = None
    try:
        active_route = turn_delivery_guard.read_route(sd, bot)
    except OSError:
        active_route = None

    turn_key = str((active_route or {}).get("turn_key") or "")
    if active_route and active_route.get("session") and active_route["session"] != cid:
        _emit({"decision": "stop"})
        return
    _save_session_binding(sd, bot, inp)

    if isinstance(active_route, dict) and active_route.get("active") is False:
        _emit({"decision": "stop"})
        return

    public_route = (
        turn_delivery_guard.public_route(active_route)
        if isinstance(active_route, dict)
        else turn_delivery_guard.route_from_prompt(
            agy_events.strip_user_wrappers(inp.get("lastUserInput"))
        )
    )
    cur_user_step = agy_events.current_user_step(tp)
    prev_cursor = _read_stop_cursor(sd, bot)
    same_user_turn = False
    after_step = None
    if cid and prev_cursor and str(prev_cursor.get("conversation_id") or "") == cid:
        if prev_cursor.get("user_step") == cur_user_step:
            same_user_turn = True
            if isinstance(prev_cursor.get("answer_step"), int):
                after_step = prev_cursor["answer_step"]

    route_internal_wakeup = bool(isinstance(active_route, dict) and active_route.get("internal_wakeup"))
    if (
        term_reason == "NO_TOOL_CALL"
        and not continuation_active
        and (
            public_route.get("kind") in a2a_anti_loop.GROUP_ROUTE_KINDS
            or route_internal_wakeup
            or after_step is not None
            or a2a_anti_loop.is_p2a_route(public_route)
        )
    ):
        peek_user_step, peek_answer = agy_events.build_answer_record(
            tp,
            conversation_id=cid,
            termination_reason=term_reason,
            route=public_route,
            turn_key=turn_key or None,
            after_step=after_step,
        )
        peek_wakeup = bool(peek_answer.get("internal_wakeup")) or route_internal_wakeup
        if a2a_anti_loop.should_suppress_no_reply(
            peek_answer.get("text"),
            public_route,
            internal_wakeup=peek_wakeup,
        ):
            reason = (
                "internal_wakeup_no_reply"
                if (peek_wakeup and a2a_anti_loop.is_p2a_route(public_route))
                else "explicit_no_reply"
            )
            _finish_silent_no_reply(
                sd, bot, cid, peek_user_step, peek_answer, public_route, turn_key, reason=reason,
            )
            return

    if (
        session_work.enabled()
        and isinstance(active_route, dict)
        and active_route.get("workline_gate") == session_work.GATE_CONTRACT
        and term_reason == "NO_TOOL_CALL"
        and not continuation_active
    ):
        reason = session_work.request_stop_repair(bot, turn_key, state_dir=sd)
        if not reason:
            try:
                from bridge_workline_stop import _stuck_delivery
                reason = _stuck_delivery(bot, turn_key, sd)
            except Exception:  # noqa: BLE001
                reason = ""
        if reason:
            _emit({"decision": "continue", "reason": reason})
            return

    retry_summary = None
    err_text = str(inp.get("error") or "")
    if term_reason == "ERROR":
        err_info = agy_events.classify_error(err_text, transcript_path=tp)
        step_for_retry = cur_user_step if isinstance(cur_user_step, int) else 0
        if err_info["recoverable"]:
            if agy_auto_continue.bridge_supports_auto_continue(sd, bot):
                err_max_retries = int(err_info.get("max_retries") or agy_auto_continue.MAX_RETRIES)
                decision = agy_auto_continue.on_transient_error(
                    sd,
                    bot,
                    conversation_id=cid,
                    user_step=step_for_retry,
                    route=public_route,
                    turn_key=turn_key or None,
                    workline_gate=(active_route or {}).get("workline_gate")
                    if isinstance(active_route, dict)
                    else None,
                    error_code=err_info["code"],
                    error_summary=err_info["summary"],
                    max_retries=err_max_retries,
                )
                if decision["action"] in {"retry", "duplicate"}:
                    if cid:
                        _save_stop_cursor(
                            sd,
                            bot,
                            cid,
                            step_for_retry,
                            turn_key=turn_key or None,
                            termination_reason=term_reason,
                        )
                    _emit({"decision": "stop"})
                    return
                retry_summary = agy_auto_continue.format_exhausted_summary(
                    attempts=int(decision.get("attempts") or err_max_retries),
                    max_retries=int(decision.get("max_retries") or err_max_retries),
                    summary=err_info["summary"],
                )
                if isinstance(decision.get("route"), dict):
                    public_route = decision["route"]
            else:
                retry_summary = agy_auto_continue.format_no_bridge_cap_summary(
                    summary=err_info["summary"],
                )
        else:
            agy_auto_continue.record_hard_error(
                sd,
                bot,
                conversation_id=cid,
                user_step=step_for_retry,
                error_code=err_info["code"],
                error_summary=err_info["summary"],
            )
            if err_info["kind"] == "hard_error":
                retry_summary = agy_auto_continue.format_hard_error_summary(
                    summary=err_info["summary"],
                )

    user_step, answer = agy_events.build_answer_record(
        tp,
        conversation_id=cid,
        termination_reason=term_reason,
        route=public_route,
        turn_key=turn_key or None,
        after_step=after_step,
        error_text=err_text or None,
        retry_summary=retry_summary,
    )
    answer_step = answer.get("answer_step")
    if cid and same_user_turn:
        if (
            after_step is None
            or not isinstance(answer_step, int)
            or answer_step <= after_step
            or not answer.get("has_new_content", True)
        ):
            _emit({"decision": "stop"})
            return

    is_internal_wakeup = bool(answer.get("internal_wakeup")) or route_internal_wakeup
    if is_internal_wakeup:
        answer["internal_wakeup"] = True
    if a2a_anti_loop.should_suppress_no_reply(
        answer.get("text"),
        public_route,
        internal_wakeup=is_internal_wakeup,
    ):
        reason = (
            "internal_wakeup_no_reply"
            if (is_internal_wakeup and a2a_anti_loop.is_p2a_route(public_route))
            else "explicit_no_reply"
        )
        _finish_silent_no_reply(
            sd, bot, cid, user_step, answer, public_route, turn_key, reason=reason,
        )
        return

    if a2a_anti_loop.should_block_p2a_no_reply(
        answer.get("text"),
        public_route,
        internal_wakeup=is_internal_wakeup,
    ):
        if (
            term_reason == "NO_TOOL_CALL"
            and not continuation_active
            and _allow_lint_block(sd, bot, cid, user_step, ["P2A.NO_REPLY_FORBIDDEN"])
        ):
            _emit({"decision": "continue", "reason": a2a_anti_loop.P2A_NO_REPLY_BLOCK_REASON})
            return
        a2a_anti_loop.record_audit(
            sd,
            bot,
            event="p2a_no_reply_blocked",
            route=public_route,
            reason="p2a_no_reply_forbidden",
            text=str(answer.get("text") or ""),
            runtime="agy",
        )
        answer["text"] = a2a_anti_loop.P2A_NO_REPLY_FALLBACK_ALERT
        answer["latest_text"] = a2a_anti_loop.P2A_NO_REPLY_FALLBACK_ALERT
        answer["only_no_reply"] = False

    if term_reason == "NO_TOOL_CALL" and not continuation_active:
        from user_text import problems, zero_seat_report_problems
        lint_target = str(answer.get("latest_text") or a2a_anti_loop.strip_bridge_footer(answer.get("text")))
        issues = problems(lint_target) if lint_target else []
        if lint_target:
            issues = list(issues) + zero_seat_report_problems(lint_target, bot=bot, route=public_route)
        if issues and _allow_lint_block(sd, bot, cid, user_step, issues):
            _emit({"decision": "continue", "reason": "text-lint\n" + "\n".join(issues[:12])})
            return

    try:
        _clear_lint_guard(sd, bot)
        _append_outbox(sd, bot, answer)
        if term_reason in {"", "NO_TOOL_CALL", "TERMINAL_STEP_TYPE", "INJECTED_RESPONSE"} and answer.get("has_new_content"):
            agy_auto_continue.on_success(sd, bot, conversation_id=cid)
        if cid:
            _save_stop_cursor(
                sd,
                bot,
                cid,
                user_step,
                answer_step=answer_step if isinstance(answer_step, int) else None,
                turn_key=turn_key or None,
                termination_reason=term_reason,
            )
        if turn_key:
            turn_delivery_guard.compare_and_clear(sd, bot, turn_key)
    except OSError:
        pass
    _emit({"decision": "stop"})


def main() -> int:
    try:
        inp = _read_stdin_json()
    except Exception:  # noqa: BLE001
        inp = {}
    event = str(inp.get("hookEventName") or "")
    bot = os.environ.get("FEISHU_BRIDGE_SESSION")
    if not bot:
        if event == "PreToolUse":
            is_sub = bool(
                bridge_env.nested_agent(inp)
                or inp.get("parentConversationId")
                or inp.get("isSubagent")
                or inp.get("subagentType")
            )
            media_deny = agy_media_guard.check_pre_tool_use(inp, is_subagent=is_sub)
            if media_deny:
                _emit(media_deny)
                return 0
        if event == "PostToolUse" and not bridge_env.nested_agent(inp):
            lint_resp = _post_tool_file_lint(inp)
            if lint_resp:
                _emit(lint_resp)
                return 0
        if (event == "Stop" and inp.get("transcriptPath") and
                inp.get("terminationReason", "NO_TOOL_CALL") == "NO_TOOL_CALL" and
                not inp.get("continuationActive") and not bridge_env.nested_agent(inp)):
            from user_text import problems
            _u_step, final = agy_events.build_answer_record(
                inp["transcriptPath"],
                conversation_id=str(inp.get("conversationId") or ""),
            )
            lint_target = str(final.get("latest_text") or a2a_anti_loop.strip_bridge_footer(final.get("text")))
            issues = problems(lint_target) if lint_target else []
            if issues and _allow_lint_block(_state_dir(), f"cli-{str(inp.get('conversationId') or 'default')[:16]}", str(inp.get("conversationId") or ""), _u_step, issues):
                _emit({"decision": "continue", "reason": "text-lint\n" + "\n".join(issues[:12])})
                return 0
            _clear_lint_guard(_state_dir(), f"cli-{str(inp.get('conversationId') or 'default')[:16]}")
        _noop(event)
        return 0
    if bridge_env.nested_agent(inp):
        if event == "PreToolUse":
            media_deny = agy_media_guard.check_pre_tool_use(inp, is_subagent=True)
            if media_deny:
                _emit(media_deny)
                return 0
        _noop(event)
        return 0
    sd = _state_dir()
    if _is_agy_subagent(sd, bot, inp, event):
        if event == "PreToolUse":
            media_deny = agy_media_guard.check_pre_tool_use(inp, is_subagent=True)
            if media_deny:
                _emit(media_deny)
                return 0
        _noop(event)
        return 0
    if event == "SessionStart":
        _save_session_binding(sd, bot, inp)
        _emit({})
    elif event == "PreInvocation":
        _handle_pre_invocation(sd, bot, inp)
    elif event == "PreToolUse":
        _handle_pre_tool_use(inp)
    elif event == "PostToolUse":
        _handle_post_tool_use(sd, bot, inp)
    elif event == "Stop":
        with bridge_injection.injection_lock(sd, "agy-stop", bot):
            _handle_stop(sd, bot, inp)
    else:
        _noop(event)
    return 0


if __name__ == "__main__":
    try:
        bridge_env.force_utf8_std()
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(main())
