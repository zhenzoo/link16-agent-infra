#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified owner-identity resolver and mandatory Feishu interactive-card gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import uuid

HERE = Path(__file__).resolve().parent
STATE_DIR = HERE / "_state"

_ENV_OWNER_KEYS = ("FEISHU_ALLOWED_OPEN_IDS", "FEISHU_OWNER_OPEN_ID")
_TEXT_AT_RE = re.compile(r'<at\s+user_id="(ou_[A-Za-z0-9]+)"\s*>\s*</at>')


class OwnerCardEnforcementError(RuntimeError):
    """Raised when an owner-bound message violates the interactive-card-only contract."""


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _parse_open_ids(raw: str | None) -> set[str]:
    out: set[str] = set()
    for part in str(raw or "").split(","):
        token = part.strip()
        if token.startswith("ou_"):
            out.add(token)
    return out


def _env_owner_open_ids(env_path: Path | str | None = None) -> set[str]:
    out: set[str] = set()
    for key in _ENV_OWNER_KEYS:
        out |= _parse_open_ids(os.environ.get(key))
    path: Path | None = None
    if env_path is not None:
        path = Path(env_path)
    else:
        try:
            import bridge_env
            path = bridge_env.resolve_env_path()
        except Exception:  # noqa: BLE001
            path = None
    if path and path.is_file():
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            text = ""
        for line in text.splitlines():
            m = re.match(r"^([A-Z_][A-Z0-9_]*)=(.*)$", line.strip())
            if m and m.group(1) in _ENV_OWNER_KEYS:
                out |= _parse_open_ids(m.group(2))
    return out


def _load_registry_safe(registry_data: dict | None = None) -> dict:
    if isinstance(registry_data, dict):
        return registry_data
    try:
        import registry
        data = registry.load_registry()
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _registered_group_chat_ids(registry_data: dict | None = None) -> set[str]:
    data = _load_registry_safe(registry_data)
    groups: set[str] = set()
    for row in data.get("groups") or []:
        if isinstance(row, dict) and str(row.get("chat_id") or "").startswith("oc_"):
            groups.add(str(row["chat_id"]))
    for row in data.get("tenants") or []:
        if isinstance(row, dict) and str(row.get("group_chat_id") or "").startswith("oc_"):
            groups.add(str(row["group_chat_id"]))
    for row in data.get("session_controls") or []:
        if isinstance(row, dict) and str(row.get("chat_id") or "").startswith("oc_"):
            groups.add(str(row["chat_id"]))
    return groups


def _registered_bot_open_ids(registry_data: dict | None = None) -> set[str]:
    data = _load_registry_safe(registry_data)
    bots: set[str] = set()
    for row in data.get("agents") or []:
        if isinstance(row, dict) and str(row.get("open_id") or "").startswith("ou_"):
            bots.add(str(row["open_id"]))
    return bots


def _private_inbound_dm_chats(state_dir: Path, bot_name: str, owner_open_ids: set[str]) -> set[str]:
    path = state_dir / f"bridge-inbound-{bot_name}.jsonl"
    if not path.is_file():
        return set()
    chats: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()
    for line in lines[-200:]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("chat_type") not in {"p2p", "private"}:
            continue
        cid = str(row.get("chat_id") or "")
        if not cid.startswith("oc_"):
            continue
        sender = row.get("sender") or {}
        if sender.get("is_bot") is True:
            continue
        oid = str(sender.get("open_id") or "")
        if not owner_open_ids or (oid and oid in owner_open_ids):
            chats.add(cid)
    return chats


def known_owner_identities(
    bot_name: str | None = None,
    *,
    state_dir: Path | str | None = None,
    env_path: Path | str | None = None,
    registry_data: dict | None = None,
) -> dict[str, set[str]]:
    sd = Path(state_dir) if state_dir is not None else STATE_DIR
    bot_open_ids = _registered_bot_open_ids(registry_data)
    group_chat_ids = _registered_group_chat_ids(registry_data)
    open_ids = set(_env_owner_open_ids(env_path))
    dm_chat_ids: set[str] = set()

    owner_files: list[Path] = []
    session_files: list[Path] = []
    if bot_name:
        owner_files.append(sd / f"bridge-owner-{bot_name}.json")
        session_files.append(sd / f"bridge-session-{bot_name}.json")
    if sd.is_dir():
        for path in sd.glob("bridge-owner-*.json"):
            if path not in owner_files:
                owner_files.append(path)
        if not bot_name:
            for path in sd.glob("bridge-session-*.json"):
                if path not in session_files:
                    session_files.append(path)

    for path in owner_files:
        rec = _read_json(path)
        oid = str(rec.get("open_id") or "").strip()
        if oid.startswith("ou_") and oid not in bot_open_ids:
            open_ids.add(oid)

    for path in session_files:
        rec = _read_json(path)
        oid = str(rec.get("open_id") or "").strip()
        cid = str(rec.get("chat_id") or "").strip()
        if oid.startswith("ou_") and oid not in bot_open_ids:
            open_ids.add(oid)
        if cid.startswith("oc_") and cid not in group_chat_ids:
            dm_chat_ids.add(cid)

    if bot_name:
        dm_chat_ids |= (_private_inbound_dm_chats(sd, bot_name, open_ids) - group_chat_ids)

    open_ids -= bot_open_ids
    dm_chat_ids -= group_chat_ids
    return {"open_ids": open_ids, "dm_chat_ids": dm_chat_ids}


def classify_owner_target(
    bot_name: str | None,
    target: str | None,
    *,
    route: dict | None = None,
    ats: list[str] | None = None,
    to_agent: str | None = None,
    default_dm: bool = False,
    state_dir: Path | str | None = None,
    env_path: Path | str | None = None,
    registry_data: dict | None = None,
) -> dict:
    tgt = str(target or "").strip()
    if to_agent:
        return {"is_owner": False, "reason": "a2a_to_agent", "target": tgt}
    if isinstance(route, dict):
        kind = str(route.get("kind") or "")
        if kind in {"a2a", "a2a-webhook"}:
            return {"is_owner": False, "reason": "a2a_route", "target": tgt}
        if kind == "p2a":
            return {"is_owner": True, "reason": "p2a_route", "target": tgt}
    if default_dm:
        return {"is_owner": True, "reason": "default_owner_dm", "target": tgt}

    ident = known_owner_identities(
        bot_name,
        state_dir=state_dir,
        env_path=env_path,
        registry_data=registry_data,
    )
    groups = _registered_group_chat_ids(registry_data)
    if tgt and tgt in ident["open_ids"]:
        return {"is_owner": True, "reason": "owner_open_id", "target": tgt}
    if tgt and tgt in ident["dm_chat_ids"] and tgt not in groups:
        return {"is_owner": True, "reason": "owner_dm_chat_id", "target": tgt}

    at_set = {str(x).strip() for x in (ats or []) if str(x or "").strip()}
    if isinstance(route, dict) and route.get("at"):
        at_set.add(str(route["at"]).strip())
    if at_set & ident["open_ids"]:
        reason = "owner_group_mention" if (
            (isinstance(route, dict) and route.get("kind") == "p2a-ext")
            or tgt in groups
        ) else "owner_at_open_id"
        return {"is_owner": True, "reason": reason, "target": tgt}

    return {"is_owner": False, "reason": "non_owner", "target": tgt}


def is_owner_target(
    bot_name: str | None,
    target: str | None,
    *,
    route: dict | None = None,
    ats: list[str] | None = None,
    to_agent: str | None = None,
    default_dm: bool = False,
    state_dir: Path | str | None = None,
    env_path: Path | str | None = None,
    registry_data: dict | None = None,
) -> bool:
    return bool(
        classify_owner_target(
            bot_name,
            target,
            route=route,
            ats=ats,
            to_agent=to_agent,
            default_dm=default_dm,
            state_dir=state_dir,
            env_path=env_path,
            registry_data=registry_data,
        )["is_owner"]
    )


def assert_text_allowed(
    bot_name: str | None,
    target: str | None,
    *,
    route: dict | None = None,
    ats: list[str] | None = None,
    to_agent: str | None = None,
    default_dm: bool = False,
    state_dir: Path | str | None = None,
    env_path: Path | str | None = None,
    registry_data: dict | None = None,
) -> dict:
    verdict = classify_owner_target(
        bot_name,
        target,
        route=route,
        ats=ats,
        to_agent=to_agent,
        default_dm=default_dm,
        state_dir=state_dir,
        env_path=env_path,
        registry_data=registry_data,
    )
    if verdict["is_owner"]:
        raise OwnerCardEnforcementError(
            f"禁止向主人发送纯文本消息（reason={verdict['reason']}，target={verdict['target']}）；"
            "必须走飞书交互卡片（msg_type=interactive）"
        )
    return verdict


def validate_card_payload(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise OwnerCardEnforcementError("交互卡片载荷必须是 JSON 对象")
    if payload.get("schema") != "2.0":
        raise OwnerCardEnforcementError("交互卡片缺少 schema=2.0")
    body = payload.get("body")
    elements = body.get("elements") if isinstance(body, dict) else None
    if not isinstance(elements, list) or not elements:
        raise OwnerCardEnforcementError("交互卡片缺少 body.elements")
    try:
        json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise OwnerCardEnforcementError(f"交互卡片载荷无法序列化：{exc}") from exc
    return payload


def _normalize_card_mentions(text: str, ats: list[str] | None = None) -> str:
    body = _TEXT_AT_RE.sub(r"<at id=\1></at>", text or "")
    prefix = "".join(
        f"<at id={oid}></at> "
        for oid in (ats or [])
        if str(oid or "").startswith("ou_")
    )
    return prefix + body if prefix else body


def build_owner_card_payloads(
    text: str,
    *,
    bot_name: str | None = None,
    ats: list[str] | None = None,
    workline: dict | None = None,
    state_dir: Path | str | None = None,
    enforce_text_lint: bool = True,
    enforce_zero_seat_report: bool = True,
    budget: int | None = None,
) -> list[dict]:
    body = (text or "").strip()
    if not body:
        raise OwnerCardEnforcementError("发给主人的交互卡片正文不能为空")
    if enforce_text_lint:
        from user_text import require_text
        try:
            require_text(body)
        except ValueError as exc:
            raise OwnerCardEnforcementError(f"发给主人的消息未通过文本检查：{exc}") from exc
    if enforce_zero_seat_report and bot_name:
        import zero_seat_guard
        if zero_seat_guard.is_zero_seat(bot_name):
            import check_zero_seat_report_fv
            try:
                check_zero_seat_report_fv.require_zero_seat_report(
                    body, bot=bot_name, require_report=False,
                )
            except ValueError as exc:
                raise OwnerCardEnforcementError(f"0 号位汇报未通过二元验收门禁：{exc}") from exc

    import bridge_outbox
    import card_continuity_probe
    import feishu_bridge
    import session_work

    eff_budget = int(budget) if budget is not None else int(bridge_outbox.ANSWER_TARGET_BUDGET)
    at_prefix_len = len(_normalize_card_mentions("", ats))
    total = 1 if max(len(body), len(feishu_bridge._linkify(body))) + at_prefix_len <= eff_budget else 2
    while True:
        part_hdr_len = 0 if total == 1 else len(f"**{total}/{total}**\n\n")
        chunk_budget = max(1, eff_budget - part_hdr_len - at_prefix_len)
        chunks = bridge_outbox._ans_chunks(body, budget=chunk_budget)
        actual = len(chunks)
        needed_hdr = 0 if actual == 1 else len(f"**{actual}/{actual}**\n\n")
        if needed_hdr <= part_hdr_len:
            total = actual
            break
        total = actual
    if not chunks:
        raise OwnerCardEnforcementError("交互卡片分段结果为空")

    sd = Path(state_dir) if state_dir is not None else STATE_DIR
    payloads: list[dict] = []
    for idx, chunk in enumerate(chunks, 1):
        part_text = f"**{idx}/{total}**\n\n{chunk}" if total > 1 else chunk
        rendered = _normalize_card_mentions(part_text, ats if idx == 1 else None)
        payload = {
            "schema": "2.0",
            "config": {"streaming_mode": False, "wide_screen_mode": True},
            "body": {"elements": [{"tag": "markdown", "content": feishu_bridge._linkify(rendered)}]},
        }
        if bot_name:
            payload = session_work.apply_banner(payload, bot_name, sd, work=workline)
        validated = validate_card_payload(payload)
        anomalies = card_continuity_probe.probe_single_card_payload(validated)
        if anomalies and bot_name:
            card_continuity_probe.record_continuity_anomaly(sd, bot_name, anomalies)
        payloads.append(validated)
    return payloads


def send_owner_card(
    app_id: str,
    app_secret: str,
    target: str,
    text: str,
    *,
    bot_name: str | None = None,
    ats: list[str] | None = None,
    message_uuid: str | None = None,
    workline: dict | None = None,
    state_dir: Path | str | None = None,
    enforce_text_lint: bool = True,
    budget: int | None = None,
    dry_run: bool = False,
    sender_fn=None,
) -> dict:
    payloads = build_owner_card_payloads(
        text,
        bot_name=bot_name,
        ats=ats,
        workline=workline,
        state_dir=state_dir,
        enforce_text_lint=enforce_text_lint,
        budget=budget,
    )
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "msg_type": "interactive",
            "via": "interactive",
            "parts": len(payloads),
            "message_id": None,
            "message_ids": [],
            "payloads": payloads,
            "err": None,
        }

    if sender_fn is None:
        import feishu_bridge
        sender_fn = feishu_bridge._send_interactive_message

    mids: list[str] = []
    for idx, payload in enumerate(payloads, 1):
        part_uuid = None
        if message_uuid:
            part_uuid = str(message_uuid) if len(payloads) == 1 else str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"{message_uuid}:part:{idx}")
            )
        try:
            mid = sender_fn(app_id, app_secret, target, payload, part_uuid)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "dry_run": False,
                "msg_type": "interactive",
                "via": None,
                "parts": len(payloads),
                "message_id": mids[-1] if mids else None,
                "message_ids": mids,
                "payloads": payloads,
                "err": f"交互卡片发送异常（第 {idx}/{len(payloads)} 张，已禁止降级纯文本）：{type(exc).__name__}: {str(exc)[:180]}",
            }
        if not mid:
            return {
                "ok": False,
                "dry_run": False,
                "msg_type": "interactive",
                "via": None,
                "parts": len(payloads),
                "message_id": mids[-1] if mids else None,
                "message_ids": mids,
                "payloads": payloads,
                "err": f"交互卡片未返回消息 ID（第 {idx}/{len(payloads)} 张，已禁止降级纯文本）",
            }
        mids.append(str(mid))

    return {
        "ok": True,
        "dry_run": False,
        "msg_type": "interactive",
        "via": "interactive",
        "parts": len(payloads),
        "message_id": mids[-1],
        "message_ids": mids,
        "payloads": payloads,
        "err": None,
    }
