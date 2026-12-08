#!/usr/bin/env python3
"""Send an additional completion card to the registered owner's verified private chat."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid
from urllib.parse import urlencode

import bridge_inbound
import bridge_injection
import bridge_outbound
import feishu_bridge as bridge
import feishu_rest
import session_work
import turn_delivery_guard
from bot_names import local_name
from send_feishu_msg import BASE, _bot_creds


ALLOWED_IMAGE_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".tif", ".tiff",
})


def _is_scratch_path(raw_path):
    raw_text = str(raw_path or "").strip().strip("\"'")
    if not raw_text:
        return False
    raw_parts = [p.casefold() for p in re.split(r"[/\\]+", raw_text) if p]
    if "scratch" in raw_parts:
        return True
    try:
        resolved = Path(raw_text).resolve()
    except OSError:
        return False
    return any(part.casefold() == "scratch" for part in resolved.parts)


def validate_image_path(raw_path):
    raw_text = str(raw_path or "").strip().strip("\"'")
    if not raw_text:
        raise ValueError("图片路径不能为空")
    if _is_scratch_path(raw_text):
        raise ValueError(f"禁止发送 scratch/ 中间占位图片：{raw_text}")
    candidate = Path(raw_text)
    if not candidate.is_file():
        raise ValueError(f"图片文件不存在或不是普通文件：{raw_text}")
    resolved = candidate.resolve()
    if any(part.casefold() == "scratch" for part in resolved.parts):
        raise ValueError(f"禁止发送 scratch/ 中间占位图片：{resolved}")
    if resolved.suffix.casefold() not in ALLOWED_IMAGE_SUFFIXES:
        allowed = ", ".join(sorted(ALLOWED_IMAGE_SUFFIXES))
        raise ValueError(f"不支持的图片格式（仅允许 {allowed}）：{resolved.name}")
    size = resolved.stat().st_size
    if size <= 0:
        raise ValueError(f"图片文件为空：{resolved}")
    digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
    return {
        "path": str(resolved).replace("\\", "/"),
        "name": resolved.name,
        "size_bytes": size,
        "sha256": digest,
    }


def owner_dm(bot):
    binding = bridge.load_owner_record(bot)
    owner = binding.get("open_id") or ""
    if binding.get("provisional") or not owner.startswith("ou_"):
        raise ValueError("缺少已确认的本人绑定")
    legacy = None
    for row in reversed(bridge_inbound.read_records(bridge.STATE_DIR, bot, strict=True)):
        sender = row.get("sender") or {}
        if (row.get("source") == bridge_inbound.NATIVE_SOURCE and row.get("bot") == bot
                and row.get("chat_type") in {"p2p", "private"} and row.get("message_id")
                and sender.get("is_bot") is False
                and sender.get("open_id") == owner and str(row.get("chat_id")).startswith("oc_")):
            if sender.get("type") == "user":
                return owner, row["chat_id"]
            if legacy is None and not sender.get("type"):
                legacy = row
    if legacy:
        token = bridge._tenant_token(*_bot_creds(bot))
        msg = read_message(token, legacy["message_id"])
        sender = msg.get("sender") or {}
        if (not msg.get("deleted") and msg.get("chat_id") == legacy["chat_id"]
                and sender.get("sender_type") == "user" and sender.get("id_type") == "open_id"
                and sender.get("id") == owner):
            return owner, legacy["chat_id"]
    raise ValueError("还未收到这位本人在此应用的私聊，无法核对收件会话")


def report_card(bot, body, marker):
    paragraphs = re.split(r"\n\s*\n|\n(?=\d+[.、]\s*)", body)
    card = bridge._card_payload("")
    elements = [{"tag": "markdown", "content": bridge._linkify(p.strip())}
                for p in paragraphs if p.strip()]
    elements[0]["element_id"] = marker
    card["body"].update(elements=elements, vertical_spacing="16px")
    return session_work.apply_banner(card, bot, bridge.STATE_DIR)


def fetch(token, path, params):
    response = feishu_rest.api("GET", BASE + path + "?" + urlencode(params), token=token)
    if response.get("code") != 0:
        raise RuntimeError(f"飞书回读失败，code={response.get('code')}")
    return response["data"]


def read_message(token, mid):
    if not isinstance(mid, str) or not re.fullmatch(r"om_[a-zA-Z0-9_-]+", mid):
        raise ValueError("消息回执 ID 无效")
    rows = fetch(token, "/im/v1/messages/" + mid, {"card_msg_content_type": "user_card_content"})["items"]
    return next((r for r in rows if r.get("message_id") == mid), {})


def is_our_card(msg, app, chat):
    sender = msg.get("sender") or {}
    return (msg.get("msg_type") == "interactive" and not msg.get("deleted")
            and msg.get("chat_id") == chat and sender.get("sender_type") == "app"
            and sender.get("id") == app)


def matches_batch(msg, app, row):
    if not is_our_card(msg, app, row["chat"]):
        return False
    content = (msg.get("body") or {}).get("content") or "{}"
    card = json.loads(content)
    return any(element.get("element_id") == row["marker"]
               for element in card.get("body", {}).get("elements", []))


def recover_mid(token, app, row):
    """Search only the bound DM around the one uncertain send, never re-POST it."""
    query = {"container_id_type": "chat", "container_id": row["chat"], "page_size": 50,
             "start_time": int(row["attempted_at"]) - 60,
             "end_time": min(int(time.time()) + 1, int(row["attempted_at"]) + 600)}
    seen = set()
    while True:
        page = fetch(token, "/im/v1/messages", query)
        for item in page.get("items", []):
            if is_our_card(item, app, row["chat"]):
                msg = read_message(token, item["message_id"])
                if matches_batch(msg, app, row):
                    return msg["message_id"]
        cursor = page.get("page_token")
        if not page.get("has_more"):
            return None
        if not cursor or cursor in seen:
            raise RuntimeError("本人私聊分页未完成")
        seen.add(cursor)
        query["page_token"] = cursor


def report(bot, batch, body, send=False, *, online_modified=None, no_online_modified=False):
    bot = local_name(bot, required=True)
    bridge.assert_sender_identity(bot)
    body = body.strip()
    if not batch.strip() or len(batch) > 160 or not body or len(body) > bridge.CARD_SAFE_CHARS:
        raise ValueError(f"需要稳定批次号与 1–{bridge.CARD_SAFE_CHARS} 字的总结正文")
    from user_text import require_text
    require_text(body)
    import zero_seat_guard
    if zero_seat_guard.is_zero_seat(bot):
        import check_zero_seat_report_fv
        check_zero_seat_report_fv.require_zero_seat_report(
            body,
            bot=bot,
            require_report=True,
            online_modified=online_modified,
            no_online_modified=no_online_modified,
        )
    owner, chat = owner_dm(bot)
    batch_key = uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([bot, batch], ensure_ascii=False))
    marker = "r" + batch_key.hex[:19]
    digest = hashlib.sha256(body.encode()).hexdigest()
    card = report_card(bot, body, marker)
    if not send:
        return {"status": "preview", "batch": batch, "card": card}
    route = turn_delivery_guard.read_route(bridge.STATE_DIR, bot) or {}
    if route.get("active") and route.get("kind") == "p2a" and os.getenv("FEISHU_BRIDGE_SESSION") == bot:
        raise ValueError("当前本人私聊由桥自动发互动卡，请在本轮正常回复")

    path = bridge.STATE_DIR / "proactive" / bot / "reports" / (batch_key.hex + ".json")
    with bridge_injection.injection_lock(bridge.STATE_DIR, "proactive-report", batch_key.hex):
        row = json.loads(path.read_text(encoding="utf8")) if path.exists() else None
        if row and (row["owner"], row["chat"], row["sha256"]) != (owner, chat, digest):
            raise ValueError("同一批次的本人、私聊或正文已变化，请核对原回执")
        if row and row.get("status") == "delivered":
            return row
        app, secret = _bot_creds(bot)
        token = bridge._tenant_token(app, secret)
        if row is None:
            row = {"batch": batch, "owner": owner, "chat": chat, "sha256": digest, "marker": marker,
                   "status": "unconfirmed", "attempted_at": time.time()}
            bridge_injection.atomic_write_json(path, row)
            mid = bridge._send_interactive_message(app, secret, owner, card, str(batch_key))
        else:
            mid = row.get("message_id") or recover_mid(token, app, row)
        if not mid:
            raise RuntimeError("发送结果未确认。保留原批次，再次运行只核对原卡")
        row.update(status="awaiting_readback", message_id=mid)
        bridge_injection.atomic_write_json(path, row)
        if not matches_batch(read_message(token, mid), app, row):
            raise RuntimeError("飞书回读与本应用、本人私聊、互动卡类型或批次标记不符")
        history_recorded = bridge_outbound.append_delivery(
            bridge.STATE_DIR, bot, origin="proactive-report", route={"kind": "p2a"},
            target=owner, text=body, message_id=mid, batch=batch)
        row.update(status="delivered", verified_at=time.time(), history_recorded=history_recorded)
        bridge_injection.atomic_write_json(path, row)
        return row


def send_images(bot, image_paths, *, batch=None, send=False):
    bot = local_name(bot, required=True)
    bridge.assert_sender_identity(bot)
    import zero_seat_guard
    if not zero_seat_guard.is_zero_seat(bot):
        raise ValueError(f"仅已登记 0 号位允许经 proactive_report --image 向已认主人私聊发图：{bot}")
    raw_list = list(image_paths or [])
    if not raw_list:
        raise ValueError("至少需要提供一张本地图片路径（--image）")
    if batch is not None:
        batch_label = str(batch).strip()
        if not batch_label or len(batch_label) > 160:
            raise ValueError("批次号须为 1–160 字符")
    else:
        batch_label = f"image-{uuid.uuid4().hex[:12]}" if send else None
    validated = [validate_image_path(p) for p in raw_list]
    owner, chat = owner_dm(bot)
    if not send:
        return {
            "status": "preview",
            "bot": bot,
            "owner": owner,
            "chat": chat,
            "batch": batch_label,
            "images": validated,
        }
    batch_key = uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(["image", bot, batch_label], ensure_ascii=False))
    manifest_digest = hashlib.sha256(
        json.dumps([[item["path"], item["sha256"]] for item in validated], ensure_ascii=False).encode()
    ).hexdigest()
    path = bridge.STATE_DIR / "proactive" / bot / "images" / (batch_key.hex + ".json")
    with bridge_injection.injection_lock(bridge.STATE_DIR, "proactive-image", batch_key.hex):
        row = json.loads(path.read_text(encoding="utf8")) if path.exists() else None
        if row and (row["owner"], row["chat"], row["manifest_sha256"]) != (owner, chat, manifest_digest):
            raise ValueError("同一批次的本人、私聊或图片清单已变化，请核对原回执")
        if row and row.get("status") == "delivered":
            return row
        if row is None:
            row = {
                "batch": batch_label,
                "bot": bot,
                "owner": owner,
                "chat": chat,
                "manifest_sha256": manifest_digest,
                "status": "sending",
                "attempted_at": time.time(),
                "images": [
                    dict(item, status="pending", message_id=None, history_recorded=False)
                    for item in validated
                ],
            }
            bridge_injection.atomic_write_json(path, row)
        app, secret = _bot_creds(bot)
        for idx, item in enumerate(row["images"]):
            if item.get("status") == "delivered" and item.get("message_id"):
                continue
            item_uuid = str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                json.dumps(["image", bot, batch_label, idx, item["sha256"]], ensure_ascii=False),
            ))
            mid = bridge._send_image_message(app, secret, owner, item["path"], item_uuid)
            if not isinstance(mid, str) or not re.fullmatch(r"om_[a-zA-Z0-9_-]+", mid):
                raise RuntimeError("飞书发图回执 ID 无效")
            history_recorded = bridge_outbound.append_delivery(
                bridge.STATE_DIR,
                bot,
                origin="proactive-image",
                route={"kind": "p2a"},
                target=owner,
                text=f"[图片] {item['name']} ({item['path']})",
                message_id=mid,
                batch=batch_label,
                msg_type="image",
                image_path=item["path"],
                image_sha256=item["sha256"],
            )
            item.update(
                status="delivered",
                message_id=mid,
                delivered_at=time.time(),
                history_recorded=history_recorded,
            )
            bridge_injection.atomic_write_json(path, row)
        row.update(
            status="delivered",
            delivered_at=time.time(),
            message_ids=[item["message_id"] for item in row["images"]],
            history_recorded=all(item["history_recorded"] for item in row["images"]),
        )
        bridge_injection.atomic_write_json(path, row)
        return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bot", required=True)
    parser.add_argument("--batch", default=None)
    parser.add_argument("--file", type=Path, default=None)
    parser.add_argument(
        "--image",
        action="append",
        default=[],
        help="本机真实图片路径（可多次，仅限 0 号位以本尊发往已认主人私聊）",
    )
    parser.add_argument("--online-modified", action="append", default=[], help="本轮实际改过的在线链接（可多次）")
    parser.add_argument("--no-online-modified", action="store_true", help="声明本轮未修改任何在线文档/表格")
    parser.add_argument("--send", action="store_true")
    args = parser.parse_args(argv)
    if args.file is None and not args.image:
        parser.exit(2, "必须提供 --file 或至少一个 --image\n")
    if args.file is not None and not args.batch:
        parser.exit(2, "--file 模式必须提供 --batch\n")
    try:
        if args.file is not None and args.image:
            body = args.file.read_text(encoding="utf-8-sig")
            report_preview = report(
                args.bot,
                args.batch,
                body,
                False,
                online_modified=args.online_modified,
                no_online_modified=args.no_online_modified,
            )
            image_preview = send_images(args.bot, args.image, batch=args.batch, send=False)
            if not args.send:
                result = {"status": "preview", "report": report_preview, "images": image_preview}
            else:
                report_res = report(
                    args.bot,
                    args.batch,
                    body,
                    True,
                    online_modified=args.online_modified,
                    no_online_modified=args.no_online_modified,
                )
                image_res = send_images(args.bot, args.image, batch=args.batch, send=True)
                result = {"status": "delivered", "report": report_res, "images": image_res}
        elif args.file is not None:
            result = report(
                args.bot,
                args.batch,
                args.file.read_text(encoding="utf-8-sig"),
                args.send,
                online_modified=args.online_modified,
                no_online_modified=args.no_online_modified,
            )
        else:
            result = send_images(args.bot, args.image, batch=args.batch, send=args.send)
    except (KeyError, OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        from bridge_env import force_utf8_std
        force_utf8_std()
    except Exception:
        pass
    sys.exit(main())
