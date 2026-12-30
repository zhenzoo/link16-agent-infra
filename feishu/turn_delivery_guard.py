#!/usr/bin/env python3
"""Per-turn automatic-reply guard for proactive Feishu sends."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path

import bridge_injection

PEER_STAMP_RE = re.compile(
    r"\[飞书_from_([^\]\s]+?)_to_([^\]\s]+?)(?:\s+reply_to=([^\]\s]+))?\]"
)
_ENVELOPE_RE = re.compile(r"\[飞书 [^\]]*\]")
_ENVELOPE_FIELD_RE = re.compile(
    r"(?:^|\s)(from|to|route|dest|at|peer|mid|reply_to|bot|bot_card)=([^\]\s]+)"
)
_BATCH_LEDGER_TAIL_BYTES = 512 * 1024
_BATCH_WINDOW_SEC = 3600.0


def _parse_envelope(envelope):
    fields = dict(_ENVELOPE_FIELD_RE.findall(str(envelope or "")))
    kind = fields.get("route")
    if kind == "a2a":
        route = public_route({
            "kind": kind,
            **{k: fields[k] for k in ("dest", "at", "peer", "mid", "reply_to") if fields.get(k)},
        })
        return route, fields
    if kind == "p2a-ext" and fields.get("dest"):
        route = {"kind": kind, "dest": fields["dest"], "at": fields.get("at")}
        if fields.get("bot") in {"1", "true", "True"}:
            route["bot"] = True
        if fields.get("bot_card") in {"1", "true", "True"}:
            route["bot_card"] = True
        return route, fields
    if kind == "p2a":
        return {"kind": "p2a"}, fields
    return None, fields


def _route_priority(route):
    """Actionable human/peer requests outrank passive a2a reply_to receipts."""
    kind = (route or {}).get("kind") or "p2a"
    if kind == "p2a" or (kind == "p2a-ext" and not (route or {}).get("bot")):
        return 3
    if kind == "p2a-ext" and (route or {}).get("bot"):
        return 2
    if kind == "a2a" and not route.get("reply_to"):
        return 2
    return 1


route_priority = _route_priority


def is_passive_a2a(route):
    pub = public_route(route)
    return pub.get("kind") == "a2a" and bool(pub.get("reply_to"))


def _recent_inbound_by_mid(state_dir, bot):
    safe_bot = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(bot or "unknown"))[:120]
    path = Path(state_dir) / f"bridge-inbound-{safe_bot}.jsonl"
    if not path.is_file():
        return {}
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > _BATCH_LEDGER_TAIL_BYTES:
                fh.seek(size - _BATCH_LEDGER_TAIL_BYTES)
                fh.readline()  # discard partial first line
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return {}
    by_mid = {}
    for line in raw.splitlines():
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if (not isinstance(rec, dict) or rec.get("kind") != "inbound"
                or rec.get("bot") != bot):
            continue
        mid = str(rec.get("message_id") or "")
        if mid:
            by_mid[mid] = rec
    return by_mid


def _inbox_done_before(state_dir, bot, mid, cutoff_ts):
    """True when durable inbox proves mid was already completed before cutoff_ts."""
    key = hashlib.sha256(str(bot).encode()).hexdigest()[:24]
    path = Path(state_dir) / f"bridge-inbox-{key}.sqlite3"
    if not path.is_file():
        return False
    con = None
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=1.0)
        row = con.execute(
            "SELECT state, updated FROM messages WHERE id=?", (mid,)
        ).fetchone()
    except (sqlite3.Error, OSError):
        return False
    finally:
        if con is not None:
            con.close()
    if not row:
        return False
    state, updated = row[0], float(row[1] or 0)
    return state == "done" and updated > 0 and updated < float(cutoff_ts)


def _record_matches_route(record, route):
    kind = route.get("kind")
    chat_type = str(record.get("chat_type") or "")
    chat_id = str(record.get("chat_id") or "")
    sender = record.get("sender") if isinstance(record.get("sender"), dict) else {}
    if kind == "p2a":
        return chat_type == "p2p"
    if kind == "p2a-ext":
        if chat_type != "group" or chat_id != str(route.get("dest") or ""):
            return False
        return bool(sender.get("is_bot")) if route.get("bot") else not bool(sender.get("is_bot"))
    if kind == "a2a":
        return chat_type == "group" and chat_id == str(route.get("dest") or "")
    return False


def _resolve_verified_batch_route(matches, fallback_route, state_dir, bot):
    """Preserve actionable routes when a coalesced turn ends with passive a2a reply_to.

    Anti-spoof invariant: an earlier envelope can only outrank the trailing
    envelope when BOTH envelopes are authenticated against this bot's real
    inbound ledger, the earlier mid is absent from every later message's own
    body (cannot be a quoted/spoofed string), its Feishu chat metadata matches
    the claimed route kind, and it was not already finished before the trailing
    message arrived.
    """
    last_route, last_fields = _parse_envelope(matches[-1])
    last_mid = last_fields.get("mid") or ""
    if not last_route or last_fields.get("to") != bot or not last_mid:
        return fallback_route
    recent = _recent_inbound_by_mid(state_dir, bot)
    last_rec = recent.get(last_mid)
    if not last_rec or not _record_matches_route(last_rec, last_route):
        return fallback_route
    last_ts = float(last_rec.get("received_ts") or 0)

    # Walk backwards from the authenticated trailing message so each candidate
    # is checked against the bodies of all verified messages that follow it.
    verified = [(last_route, last_mid, last_rec)]
    later_bodies = [
        f"{last_rec.get('raw_text') or ''}\n{last_rec.get('text') or ''}"
    ]
    seen_mids = {last_mid}
    for env in reversed(matches[:-1]):
        cand_route, cand_fields = _parse_envelope(env)
        cand_mid = cand_fields.get("mid") or ""
        if (not cand_route or cand_fields.get("to") != bot
                or not cand_mid or cand_mid in seen_mids):
            continue
        if any(cand_mid in body for body in later_bodies):
            continue
        cand_rec = recent.get(cand_mid)
        if not cand_rec or not _record_matches_route(cand_rec, cand_route):
            continue
        cand_ts = float(cand_rec.get("received_ts") or 0)
        if cand_ts > last_ts + 5.0 or (last_ts - cand_ts) > _BATCH_WINDOW_SEC:
            continue
        if _inbox_done_before(state_dir, bot, cand_mid, last_ts):
            continue
        seen_mids.add(cand_mid)
        verified.append((cand_route, cand_mid, cand_rec))
        later_bodies.append(
            f"{cand_rec.get('raw_text') or ''}\n{cand_rec.get('text') or ''}"
        )

    # verified is ordered latest-first; Python's max keeps the first item on ties,
    # so the latest envelope within the highest priority tier wins.
    best_route = max(verified, key=lambda item: _route_priority(item[0]))[0]
    return best_route


def peer_route_from_message(text, *, dest, at, mid):
    """Same peer identity/reply stamp for application and webhook messages."""
    matches = list(PEER_STAMP_RE.finditer(str(text or "")))
    if not matches:
        return None
    # The sender appends its real stamp after the body, which may quote stamps.
    match = matches[-1]
    route = {"kind": "a2a", "peer": match.group(1), "mid": mid,
             "dest": dest, "at": at}
    if match.group(3):
        route["reply_to"] = match.group(3)
    return public_route(route)


def envelope_fields(route):
    public = public_route(route)
    parts = []
    for key, value in public.items():
        if key in {"bot", "bot_card"}:
            if value:
                parts.append(f"{key}=1")
            continue
        parts.append(f"{('route' if key == 'kind' else key)}={value}")
    return " ".join(parts)


def route_from_prompt(prompt, *, state_dir=None, bot=None):
    """Read the effective bridge route from prompt, shared by all runtime producers.

    Single-envelope prompts and unverified bodies strictly use the trailing
    envelope (preserving anti-spoof). When a coalesced prompt carries multiple
    envelopes and ends with a lower-priority route (such as a passive a2a
    reply_to receipt), verified inbound ledger proof preserves any actionable
    p2a/p2a-ext or a2a request in the same batch.
    """
    matches = _ENVELOPE_RE.findall(str(prompt or ""))
    fallback = {"kind": "p2a"}
    if matches:
        parsed, _ = _parse_envelope(matches[-1])
        if parsed is not None:
            fallback = parsed
    if len(matches) <= 1 or _route_priority(fallback) >= 3:
        return fallback
    eff_sd = state_dir
    eff_bot = bot
    if eff_sd is None and eff_bot is None:
        env_sd = os.environ.get("FEISHU_BRIDGE_OUTBOX_DIR") or ""
        env_bot = os.environ.get("FEISHU_BRIDGE_SESSION") or ""
        if env_sd and env_bot and os.path.isdir(env_sd):
            eff_sd, eff_bot = env_sd, env_bot
    if eff_sd is None or not eff_bot:
        return fallback
    return _resolve_verified_batch_route(matches, fallback, eff_sd, str(eff_bot))


def route_path(state_dir, bot):
    return Path(state_dir) / f"bridge-turn-route-{bot}.json"


def public_route(route):
    route = route if isinstance(route, dict) else {}
    result = {"kind": route.get("kind") or "p2a"}
    for key in ("dest", "at", "peer", "mid", "reply_to", "tenant_key"):
        if route.get(key):
            result[key] = route[key]
    for flag in ("bot", "bot_card"):
        if route.get(flag) in {True, "1", "true", "True"}:
            result[flag] = True
    return result


def peer_turn_closed(route):
    """An already finalized peer turn is not a new request after a Stop retry."""
    return isinstance(route, dict) and route.get("kind") == "a2a" and route.get("active") is False


def read_route(state_dir, bot):
    try:
        row = json.loads(route_path(state_dir, bot).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) else None


def activate(state_dir, bot, route, *, session=None, now=None, turn_key=None, metadata=None,
             preserve_higher_priority=False):
    state_dir = Path(state_dir)
    ts = int(time.time() if now is None else now)
    row = {
        **public_route(route),
        "active": True,
        "turn_key": turn_key or uuid.uuid4().hex,
        "session": str(session or ""),
        "started_at": ts,
    }
    if isinstance(metadata, dict):
        row.update({key: value for key, value in metadata.items() if value is not None})
    state_dir.mkdir(parents=True, exist_ok=True)
    with bridge_injection.injection_lock(state_dir, "turn-route", bot):
        if preserve_higher_priority and session and is_passive_a2a(route):
            current = read_route(state_dir, bot)
            if (isinstance(current, dict)
                    and current.get("active") is True
                    and str(current.get("session") or "") == str(session)
                    and _route_priority(current) > _route_priority(route)):
                updated = {**current, "last_passive_a2a": {**public_route(route), "ts": ts}}
                bridge_injection.atomic_write_json(route_path(state_dir, bot), updated)
                return updated
        bridge_injection.atomic_write_json(route_path(state_dir, bot), row)
    return row


def compare_and_clear(state_dir, bot, turn_key, *, now=None):
    if not turn_key:
        return False
    state_dir = Path(state_dir)
    with bridge_injection.injection_lock(state_dir, "turn-route", bot):
        current = read_route(state_dir, bot)
        if not current or current.get("turn_key") != turn_key or not current.get("active"):
            return False
        current["active"] = False
        current["completed_at"] = int(time.time() if now is None else now)
        bridge_injection.atomic_write_json(route_path(state_dir, bot), current)
    return True


def clear_route(state_dir, bot, *, now=None):
    state_dir = Path(state_dir)
    with bridge_injection.injection_lock(state_dir, "turn-route", bot):
        current = read_route(state_dir, bot)
        if not current or not current.get("active"):
            return False
        current["active"] = False
        current["cleared_at"] = int(time.time() if now is None else now)
        bridge_injection.atomic_write_json(route_path(state_dir, bot), current)
    return True


def _p2a_targets(state_dir, bot):
    state_dir = Path(state_dir)
    targets = set()
    for name in (f"bridge-owner-{bot}.json", f"bridge-session-{bot}.json"):
        try:
            row = json.loads((state_dir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for key in ("open_id", "chat_id"):
            if row.get(key):
                targets.add(str(row[key]))
    return targets


def guard_outbound(state_dir, bot, target, *, bridge_session=None, proactive=False,
                   to_agent=None):
    """Return guard evidence or raise before any network call."""
    bridge_session = str(bridge_session or "")
    if bridge_session != bot:
        return {"guarded": False, "reason": "outside-bridge-session"}
    if proactive:
        return {"guarded": False, "reason": "proactive-override"}
    route = read_route(state_dir, bot)
    if not route:
        raise RuntimeError("本轮自动回址状态缺失；拒绝主动发送。确需额外通知请加 --proactive")
    if not route.get("active"):
        return {"guarded": False, "reason": "turn-complete", "route": public_route(route)}
    kind = route.get("kind") or "p2a"
    if kind == "a2a" and route.get("peer"):
        if route.get("reply_to"):
            return {"guarded": False, "reason": "peer-result-no-automatic-reply",
                    "route": public_route(route)}
        if to_agent and str(to_agent).casefold() == str(route["peer"]).casefold():
            raise RuntimeError("这条会由本轮自动回请求方，已阻止重复投递；新请求请明确加 --proactive")
        if to_agent:
            return {"guarded": False, "reason": "different-peer", "route": public_route(route)}
    automatic_targets = ({str(route.get("dest"))} if kind in {"p2a-ext", "a2a"}
                         and route.get("dest") else _p2a_targets(state_dir, bot))
    if kind == "p2a" and not automatic_targets:
        raise RuntimeError(
            "本轮私聊自动回址无法解析；拒绝主动发送。确需额外通知请加 --proactive"
        )
    if str(target) in automatic_targets:
        raise RuntimeError(
            "这条会由本轮自动回原处，已阻止重复投递；若确实是额外通知，请加 --proactive"
        )
    return {"guarded": False, "reason": "different-target", "route": public_route(route)}
