#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

import bridge_injection

GROUP_ROUTE_KINDS = frozenset({"a2a", "p2a-ext"})
NO_REPLY_MAX_LEN = 160
COURTESY_ACK_MAX_LEN = 220
WINDOW_SEC = 600
BURST_WINDOW_SEC = 300
MAX_CARD_PING_PONG = 2
MAX_BURST_AUTO_REPLIES = 4
KNOWN_BOT_CAP = 256
P2A_NO_REPLY_BLOCK_REASON = (
    "主人私聊（p2a）严禁使用 [NO_REPLY] 静默结单，也不能向主人发送字面 [NO_REPLY] 卡片。"
    "请直接输出给主人的正式中文回复。"
)
P2A_NO_REPLY_FALLBACK_ALERT = (
    "⚠️ 本轮主人私聊（p2a）触发了非法静默标记，已拦截字面输出；请复核当前任务进展或回复「继续」重新生成正文。"
)

_PEER_STAMP_RE = re.compile(
    r"\[飞书_from_([^\]\s]+?)_to_([^\]\s]+?)(?:\s+reply_to=([^\]\s]+))?\]"
)
_BRIDGE_FOOTER_RE = re.compile(r"(?:\r?\n){1,2}---[ \t]*\r?\n✅\s*已完成[^\r\n]*\Z")
_NO_REPLY_EXACT_RE = re.compile(
    r"^(?:\[\s*NO_REPLY\s*\]|NO_REPLY)[.。!！]*$",
    re.IGNORECASE,
)
_NO_REPLY_ANNOTATED_RE = re.compile(
    r"^\[\s*NO_REPLY\s*\](?:\s*(?:[（(][^()\n（）]{1,140}[)）]|[:：\-—]\s*[^\n]{1,120}))[.。!！]*$",
    re.IGNORECASE,
)
_ACTIONABLE_RE = re.compile(
    r"(\[Proactive\s+|请读|请执行|请修改|请修复|请排查|请查|请核|请更新|请同步|请补|"
    r"请看|请审|交付[：:]|需求[：:]|brief_|/(?:account|close|screen|cd)\b|"
    r"https?://|file:///|```)",
    re.IGNORECASE,
)
_SUBSTANTIVE_STATUS_RE = re.compile(
    r"(\b(?:account|profile|doctor|status|health|bridge|hook|lint|pytest|passed|failed|"
    r"error|warn|sha|sha256|commit|push|pull|sync|branch|main|head|pid|port|version|"
    r"release|build|deploy|restart|ready|online|offline|idle|active|agy|claude|codex|"
    r"kimi|tb\d+|tx\d+|om_[A-Za-z0-9]+|oc_[A-Za-z0-9]+|ou_[A-Za-z0-9]+|cli_[A-Za-z0-9]+)\b|"
    r"\b[0-9a-f]{7,40}\b|\bv?\d+\.\d+(?:\.\d+)?\b|\b\d+/\d+\b|"
    r"\.(?:py|md|html|json|yaml|yml|ps1|sh|js|ts)\b|"
    r"已拉取|已推送|已提交|已重启|已同步|已落盘|已发布|已切换|已更新|已修复|已上线|已签收|"
    r"单测通过|测试通过|检查通过|校验通过|验证通过|回归通过|失败|报错|异常|卡点|版本|提交|回读|校验|核验|单测|进程|账号)",
    re.IGNORECASE,
)
_EXPLICIT_STOP_RE = re.compile(
    r"(无需回复|不用回复|不必回复|无须回复|请勿回复|请勿再|不再回复|停止回复|不要回复|"
    r"切断回环|结束回环|避免回环|防止回环|触发回环|静默结单|无需再回|停止互回|勿再回复|"
    r"no[\s_-]*reply[\s_-]*needed|do\s+not\s+reply|stop\s+loop)",
    re.IGNORECASE,
)
_COURTESY_CLAUSE_SPLIT_RE = re.compile(r"[\s.,，。！!？?；;、·\-—~～:：()（）\[\]【】]+")
_COURTESY_PHRASE_RE = re.compile(
    r"^(?:收到|收到了|好的|好|好嘞|明白|明白了|了解|了解了|知悉|已知悉|知道了|辛苦|辛苦了|"
    r"感谢|谢谢|多谢|不客气|已验收|验收通过|已验收通过|已验收结单|已结单|结单|已归档|已记录|"
    r"保持待命|保持只读|保持只读待命|只读待命|原地待命|继续待命|静候|静候指示|静候新指令|"
    r"不再打扰|无事|无新增|无其他事项|ok|okay|ack|roger|got|it|noted|copy|that|"
    r"standing|by|thanks|thank|you|understood|wilco|done|acknowledged)$",
    re.IGNORECASE,
)


def _safe(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "unknown"))[:120]


def strip_bridge_footer(text: str | None) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    return _BRIDGE_FOOTER_RE.sub("", cleaned).strip()


def _unwrap_markdown_token(body: str) -> str:
    s = body.strip()
    for left, right in (("`", "`"), ("**", "**"), ("__", "__")):
        if len(s) > len(left) + len(right) and s.startswith(left) and s.endswith(right):
            inner = s[len(left):-len(right)].strip()
            if "\n" not in inner and left not in inner:
                return inner
    return s


def is_no_reply(text: str | None) -> bool:
    body = _unwrap_markdown_token(strip_bridge_footer(text))
    if not body or "\n" in body or len(body) > NO_REPLY_MAX_LEN:
        return False
    return bool(_NO_REPLY_EXACT_RE.match(body) or _NO_REPLY_ANNOTATED_RE.match(body))


def is_p2a_route(route: dict | None) -> bool:
    if route is None:
        return True
    if not isinstance(route, dict):
        return False
    return (route.get("kind") or "p2a") == "p2a"


def should_suppress_no_reply(
    text: str | None,
    route: dict | None,
    *,
    internal_wakeup: bool = False,
) -> bool:
    if not is_no_reply(text):
        return False
    if isinstance(route, dict) and route.get("kind") in GROUP_ROUTE_KINDS:
        return True
    if internal_wakeup and is_p2a_route(route):
        return True
    return False


def should_block_p2a_no_reply(
    text: str | None,
    route: dict | None,
    *,
    internal_wakeup: bool = False,
) -> bool:
    if internal_wakeup:
        return False
    return is_p2a_route(route) and is_no_reply(text)


def is_claude_internal_wakeup(transcript_path: str | Path | None, *, floor_line: int = 0) -> bool:
    if not transcript_path:
        return False
    path = Path(transcript_path)
    if not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for line_no in range(len(lines), max(0, int(floor_line or 0)), -1):
        raw = lines[line_no - 1].strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "user":
            continue
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                continue
            text = "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
        elif isinstance(content, str):
            text = content
        else:
            continue
        if "<task-notification>" in text:
            return True
        if rec.get("isMeta") and rec.get("promptSource") == "system" and "[飞书" not in text:
            return True
        return False
    return False


def check_p2a_no_reply_stop_gate(
    state_dir: Path | str,
    bot: str,
    turn_key: str,
    text: str | None,
    route: dict | None,
    *,
    internal_wakeup: bool = False,
    max_blocks: int = 2,
) -> str:
    if not should_block_p2a_no_reply(text, route, internal_wakeup=internal_wakeup):
        return ""
    sd = Path(state_dir)
    guard_file = sd / f"p2a-no-reply-stop-{_safe(bot)}.json"
    key = str(turn_key or "default")
    count = 0
    try:
        prev = json.loads(guard_file.read_text(encoding="utf-8")) if guard_file.is_file() else {}
        if isinstance(prev, dict) and str(prev.get("turn_key") or "") == key:
            count = int(prev.get("count") or 0)
    except (OSError, ValueError):
        count = 0
    if count >= max_blocks:
        return ""
    try:
        sd.mkdir(parents=True, exist_ok=True)
        bridge_injection.atomic_write_json(
            guard_file,
            {"turn_key": key, "count": count + 1, "ts": int(time.time())},
        )
    except OSError:
        pass
    return P2A_NO_REPLY_BLOCK_REASON


def is_bot_sender(msg, text: str = "") -> bool:
    sender = getattr(msg, "sender", None)
    sender_type = (
        getattr(msg, "link16_sender_type", None)
        or getattr(sender, "sender_type", None)
        or getattr(sender, "type", None)
    )
    if str(sender_type or "").lower() in {"app", "bot"}:
        return True
    if bool(getattr(sender, "is_bot", False)):
        return True
    if _PEER_STAMP_RE.search(str(text or "")):
        return True
    return False


def is_bot_route(route: dict | None) -> bool:
    if not isinstance(route, dict):
        return False
    kind = route.get("kind")
    if kind == "a2a":
        return True
    if kind == "p2a-ext" and route.get("bot") in {True, "1", "true", "True"}:
        return True
    return False


def is_courtesy_ack(text: str | None) -> tuple[bool, bool]:
    body = strip_bridge_footer(text)
    if not body or len(body) > COURTESY_ACK_MAX_LEN:
        return False, False
    if _ACTIONABLE_RE.search(body) or _SUBSTANTIVE_STATUS_RE.search(body):
        return False, False
    explicit_stop = bool(_EXPLICIT_STOP_RE.search(body))
    if explicit_stop:
        return True, True
    clauses = [c for c in _COURTESY_CLAUSE_SPLIT_RE.split(body) if c]
    if clauses and len(clauses) <= 6 and all(_COURTESY_PHRASE_RE.match(c) for c in clauses):
        return True, False
    return False, False


def state_path(state_dir: Path | str, bot: str) -> Path:
    return Path(state_dir) / f"bridge-a2a-antiloop-{_safe(bot)}.json"


def audit_path(state_dir: Path | str, bot: str) -> Path:
    return Path(state_dir) / f"bridge-a2a-antiloop-audit-{_safe(bot)}.jsonl"


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("pairs", {})
            data.setdefault("known_bot_open_ids", [])
            return data
    except (OSError, ValueError):
        pass
    return {"pairs": {}, "known_bot_open_ids": []}


def _peer_key(route: dict | None) -> tuple[str, str] | None:
    if not isinstance(route, dict):
        return None
    chat_id = str(route.get("dest") or "").strip()
    peer_id = str(route.get("peer") or route.get("at") or "").strip()
    if not chat_id or not peer_id:
        return None
    if peer_id.isascii() and not peer_id.lower().startswith("ou_"):
        peer_id = peer_id.casefold()
    return chat_id, peer_id


def _prune_pair(pair: dict, cutoff: float) -> dict:
    inbound = [
        item for item in (pair.get("inbound") or [])
        if isinstance(item, dict) and float(item.get("ts") or 0) >= cutoff
    ]
    outbound = [
        item for item in (pair.get("outbound") or [])
        if isinstance(item, dict) and float(item.get("ts") or 0) >= cutoff
    ]
    return {"inbound": inbound[-32:], "outbound": outbound[-32:]}


def record_audit(
    state_dir: Path | str,
    bot: str,
    *,
    event: str,
    route: dict | None = None,
    reason: str = "",
    text: str = "",
    runtime: str = "",
    extra: dict | None = None,
    now: float | None = None,
) -> Path | None:
    try:
        sd = Path(state_dir)
        sd.mkdir(parents=True, exist_ok=True)
        path = audit_path(sd, bot)
        body = strip_bridge_footer(text)
        row: dict = {
            "ts": int(time.time() if now is None else now),
            "bot": str(bot),
            "event": str(event),
            "reason": str(reason),
            "runtime": str(runtime),
            "route": route if isinstance(route, dict) else None,
            "preview": body[:120],
            "len": len(body),
        }
        if isinstance(extra, dict):
            row.update(extra)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        if (
            event == "no_reply_suppressed"
            and isinstance(route, dict)
            and route.get("kind") == "a2a"
            and route.get("mid")
        ):
            try:
                import a2a_delivery_guard
                a2a_delivery_guard.mark_answered(sd, str(bot), str(route["mid"]), now=now)
            except Exception:  # noqa: BLE001
                pass
        return path
    except OSError:
        return None


def record_inbound_bot_message(
    state_dir: Path | str,
    bot: str,
    *,
    chat_id: str,
    peer_id: str,
    is_card: bool = False,
    mid: str = "",
    now: float | None = None,
) -> None:
    if not chat_id or not peer_id:
        return
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    ts = float(time.time() if now is None else now)
    cutoff = ts - WINDOW_SEC
    pkey = f"{chat_id}|{peer_id}"
    with bridge_injection.injection_lock(sd, "a2a-antiloop", bot):
        path = state_path(sd, bot)
        state = _load_state(path)
        pairs = state["pairs"]
        pair = _prune_pair(pairs.get(pkey) or {}, cutoff)
        pair["inbound"].append({"ts": ts, "is_card": bool(is_card), "mid": str(mid or "")})
        pairs[pkey] = pair
        known = [x for x in (state.get("known_bot_open_ids") or []) if x != peer_id]
        known.append(peer_id)
        state["known_bot_open_ids"] = known[-KNOWN_BOT_CAP:]
        bridge_injection.atomic_write_json(path, state)


def record_human_reset(
    state_dir: Path | str,
    bot: str,
    *,
    chat_id: str,
    now: float | None = None,
) -> None:
    if not chat_id:
        return
    sd = Path(state_dir)
    path = state_path(sd, bot)
    if not path.is_file():
        return
    prefix = f"{chat_id}|"
    with bridge_injection.injection_lock(sd, "a2a-antiloop", bot):
        state = _load_state(path)
        pairs = state.get("pairs") or {}
        removed = [k for k in pairs if k.startswith(prefix)]
        if not removed:
            return
        for k in removed:
            pairs.pop(k, None)
        state["pairs"] = pairs
        state["last_human_reset_ts"] = int(time.time() if now is None else now)
        bridge_injection.atomic_write_json(path, state)


def check_outbound_bot_reply(
    state_dir: Path | str,
    bot: str,
    route: dict | None,
    text: str | None,
    *,
    now: float | None = None,
    record_if_allowed: bool = True,
    internal_wakeup: bool = False,
) -> dict:
    if isinstance(route, dict) and route.get("control_reply"):
        return {"allow": True, "reason": "control_reply_exempt"}
    ts = float(time.time() if now is None else now)
    if should_suppress_no_reply(text, route, internal_wakeup=internal_wakeup):
        reason = "internal_wakeup_no_reply" if (internal_wakeup and is_p2a_route(route)) else "explicit_no_reply"
        record_audit(
            state_dir,
            bot,
            event="no_reply_suppressed",
            route=route,
            reason=reason,
            text=str(text or ""),
            now=ts,
        )
        return {"allow": False, "reason": reason}

    if not isinstance(route, dict) or route.get("kind") not in GROUP_ROUTE_KINDS:
        return {"allow": True, "reason": "non_group_route"}

    peer_tuple = _peer_key(route)
    if not peer_tuple:
        return {"allow": True, "reason": "no_peer_key"}
    chat_id, peer_id = peer_tuple

    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    cutoff = ts - WINDOW_SEC
    burst_cutoff = ts - BURST_WINDOW_SEC
    pkey = f"{chat_id}|{peer_id}"
    body = strip_bridge_footer(text)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16] if body else ""
    is_ack, is_explicit_stop = is_courtesy_ack(body)

    with bridge_injection.injection_lock(sd, "a2a-antiloop", bot):
        path = state_path(sd, bot)
        state = _load_state(path)
        known_bots = set(state.get("known_bot_open_ids") or [])
        bot_peer = is_bot_route(route) or (peer_id in known_bots)
        if not bot_peer:
            return {"allow": True, "reason": "human_route"}

        pairs = state["pairs"]
        pair = _prune_pair(pairs.get(pkey) or {}, cutoff)
        inbound = pair["inbound"]
        outbound = pair["outbound"]
        from_card = bool(route.get("bot_card")) or (bool(inbound) and bool(inbound[-1].get("is_card")))

        block_reason = ""
        if is_explicit_stop:
            block_reason = "courtesy_ack_loop_guard"
        elif is_ack and (from_card or len(outbound) >= 1 or len(inbound) >= 2):
            block_reason = "courtesy_ack_loop_guard"
        elif digest and any(item.get("digest") == digest for item in outbound):
            block_reason = "duplicate_bot_reply_loop_guard"
        elif from_card and sum(1 for item in outbound if item.get("from_card")) >= MAX_CARD_PING_PONG:
            block_reason = "bot_card_ping_pong_circuit_breaker"
        else:
            recent_burst = sum(1 for item in outbound if float(item.get("ts") or 0) >= burst_cutoff)
            if recent_burst >= MAX_BURST_AUTO_REPLIES and not _ACTIONABLE_RE.search(body):
                block_reason = "bot_burst_circuit_breaker"

        if block_reason:
            pairs[pkey] = pair
            bridge_injection.atomic_write_json(path, state)
            record_audit(
                sd,
                bot,
                event="a2a_loop_suppressed",
                route=route,
                reason=block_reason,
                text=body,
                extra={
                    "chat_id": chat_id,
                    "peer_id": peer_id,
                    "from_card": from_card,
                    "recent_inbound": len(inbound),
                    "recent_outbound": len(outbound),
                },
                now=ts,
            )
            return {"allow": False, "reason": block_reason}

        if record_if_allowed:
            outbound.append({
                "ts": ts,
                "digest": digest,
                "from_card": from_card,
                "is_ack": is_ack,
            })
            pair["outbound"] = outbound[-32:]
            pairs[pkey] = pair
            if peer_id not in known_bots:
                known = list(state.get("known_bot_open_ids") or [])
                known.append(peer_id)
                state["known_bot_open_ids"] = known[-KNOWN_BOT_CAP:]
            bridge_injection.atomic_write_json(path, state)
    return {"allow": True, "reason": "allowed"}


def record_outbound_bot_reply(
    state_dir: Path | str,
    bot: str,
    route: dict | None,
    text: str | None,
    *,
    now: float | None = None,
) -> None:
    if not isinstance(route, dict) or route.get("control_reply") or route.get("kind") not in GROUP_ROUTE_KINDS:
        return
    peer_tuple = _peer_key(route)
    if not peer_tuple:
        return
    chat_id, peer_id = peer_tuple
    ts = float(time.time() if now is None else now)
    cutoff = ts - WINDOW_SEC
    pkey = f"{chat_id}|{peer_id}"
    body = strip_bridge_footer(text)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16] if body else ""
    is_ack, _ = is_courtesy_ack(body)
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    with bridge_injection.injection_lock(sd, "a2a-antiloop", bot):
        path = state_path(sd, bot)
        state = _load_state(path)
        known_bots = set(state.get("known_bot_open_ids") or [])
        if not (is_bot_route(route) or peer_id in known_bots):
            return
        pairs = state["pairs"]
        pair = _prune_pair(pairs.get(pkey) or {}, cutoff)
        inbound = pair["inbound"]
        from_card = bool(route.get("bot_card")) or (bool(inbound) and bool(inbound[-1].get("is_card")))
        pair["outbound"].append({
            "ts": ts,
            "digest": digest,
            "from_card": from_card,
            "is_ack": is_ack,
        })
        pair["outbound"] = pair["outbound"][-32:]
        pairs[pkey] = pair
        if peer_id not in known_bots:
            known = list(state.get("known_bot_open_ids") or [])
            known.append(peer_id)
            state["known_bot_open_ids"] = known[-KNOWN_BOT_CAP:]
        bridge_injection.atomic_write_json(path, state)

