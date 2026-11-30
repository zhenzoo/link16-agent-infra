"""Prepare or verify one owner's Feishu DM. Sending requires an explicit action."""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from bridge_env import assert_sender_identity
from docio_cli import _data, _json_out, owner_open_id, run_lark
from proactive_contacts import check_names, lookup, receipt_path


def read_message(bot, mid):
    if not re.fullmatch(r"om_[A-Za-z0-9]+", mid or ""):
        raise ValueError("需要飞书原消息编号")
    data = _data(run_lark(["im", "+messages-mget", "--as", "user", "--message-ids", mid,
                           "--no-reactions"], profile=bot))
    matches = [m for m in data.get("messages", []) if m.get("message_id") == mid]
    if len(matches) != 1 or matches[0].get("deleted") is not False:
        raise ValueError("无法回读指定的有效原消息")
    return matches[0]


def message_location(link):
    url = urlsplit(link)
    if url.scheme != "https" or url.netloc != "applink.feishu.cn" or url.fragment:
        raise ValueError("原聊回执缺少飞书消息直达链接")
    params = parse_qs(url.query)
    if url.path == "/client/chat/open":
        chats, positions = params.get("openChatId", []), params.get("position", [])
        if (len(chats) != 1 or not re.fullmatch(r"oc_[A-Za-z0-9]+", chats[0])
                or len(positions) != 1 or not positions[0].isdecimal()):
            raise ValueError("原聊链接缺少稳定聊天或消息位置")
        return chats[0], positions[0]
    elif url.path != "/client/message/link/open" or len(params.get("token", [])) != 1:
        raise ValueError("链接未定位到具体消息")
    return None


def check_message_link(row):
    link = row.get("message_app_link", "")
    location = message_location(link)
    if location and location != (row.get("chat_id"), str(row.get("message_position"))):
        raise ValueError("原聊链接的聊天或消息位置不符")
    return link


def read_native_card(bot, row):
    """Use the raw-card view of this exact message, including the image ID mapping."""
    check_message_link(row)
    data = _data(run_lark(["api", "GET", "/open-apis/im/v1/messages/" + row["message_id"],
                           "--params", '{"card_msg_content_type":"raw_card_content"}', "--as", "user"], profile=bot))
    items = data.get("items", [])
    if (len(items) != 1 or items[0].get("msg_type") != "interactive" or items[0].get("deleted") is not False
            or any(str(items[0].get(k)) != str(row[k]) for k in ("message_id", "chat_id", "message_position"))):
        raise ValueError("原生卡片与指定原聊消息的位置或类型不符")
    body = json.loads(items[0]["body"]["content"])
    card = json.loads(body["json_card"])
    if card.get("schema") != "2.0":
        raise ValueError("采购回验需要飞书原生 2.0 卡片")
    return card, body.get("json_attachment", {}).get("images", {})


def read_photo(bot, mid, key):
    if not re.fullmatch(r"img_[\w-]+", key):
        raise ValueError("原生卡片的图片键无效")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder, "photo.bin")
        result = _data(run_lark(["im", "+messages-resources-download", "--message-id", mid, "--file-key", key,
                                 "--type", "image", "--output", path.name, "--as", "user"], profile=bot, cwd=folder))
        if not path.is_file() or Path(result["saved_path"]).resolve() != path.resolve():
            raise ValueError("无法回读该消息的图片原件")
        data = path.read_bytes()
        if not data or result["size_bytes"] != len(data):
            raise ValueError("消息图片原件不完整")
        return data


def verify_web_card(bot, source, target, source_native):
    source_card, source_images = source_native
    target_card, target_images = read_native_card(bot, target)
    if source_card != target_card:
        raise ValueError("两端原生卡片的正文、样式或表格不同")
    lines = source["content"].splitlines()
    images = []
    tables = 0
    for element in source_card["body"]["property"]["elements"]:
        if element["tag"] == "table":
            tables += 1
        if element["tag"] != "img":
            continue
        props = element["property"]
        slot = props["imageID"]
        old, new = source_images[slot]["origin_key"], target_images[slot]["origin_key"]
        prefix = "🖼️ " + props["alt"]["property"]["content"] + "(img_key:"
        label = prefix + old + ")"
        if lines.count(label) != 1:
            raise ValueError("原聊图片键未对应到正文中的唯一原生图片")
        photo = read_photo(bot, source["message_id"], old)
        if photo != read_photo(bot, target["message_id"], new):
            raise ValueError("网页转发的照片与原聊原件字节不同")
        lines[lines.index(label)] = prefix + new + ")"
        images.append(dict(source_key=old, target_key=new, bytes=len(photo), sha256=hashlib.sha256(photo).hexdigest()))
    if lines != target["content"].splitlines():
        raise ValueError("目标私聊正文、照片位置或表格与原卡不同")
    return dict(native_tables=tables, photos=images,
                target_content_sha256=hashlib.sha256(target["content"].encode()).hexdigest())


def verify_origin(row, *, mid, owner, chat, kind):
    author = row.get("sender") or {}
    # The batch-get response omits is_agent for human senders. It identifies them by open_id.
    human = author.get("is_agent") is False if "is_agent" in author else author.get("id_type") == "open_id"
    if (not owner or row.get("message_id") != mid or row.get("chat_id") != chat
            or row.get("deleted") is not False or row.get("msg_type") != kind
            or author.get("id") != owner or author.get("sender_type") != "user"
            or not human):
        raise ValueError("原消息的本人账号、私聊或类型不符")
    return check_message_link(row)


def verify(row, *, mid, owner, chat, kind, content):
    link = verify_origin(row, mid=mid, owner=owner, chat=chat, kind=kind)
    if row.get("content") != content:
        raise ValueError("原消息的完整正文不符")
    return link


def submit_card(args, target_type, target):
    cmd = ["im", "messages", "forward", "--message-id", args.card_mid, "--receive-id-type",
           target_type, "--uuid", args.request_id, "--data", "-", "--as", "user"]
    response = run_lark(cmd, profile=args.bot, stdin=json.dumps({"receive_id": target}))
    envelope = _json_out(response)
    if response.returncode == 0 and type(envelope.get("code")) is int and envelope["code"] == 0:
        return envelope["data"]
    return _data(response)


def first_forward(args, target, content_hash):
    from bridge_injection import atomic_write_json, injection_lock
    key = hashlib.sha256(args.request_id.encode()).hexdigest()
    path = receipt_path(args.bot, f"runs/first-contact-forward/{key}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    identity = dict(target=target, original=args.card_mid, sha256=content_hash, uuid=args.request_id)
    with injection_lock(path.parent, "forward", key):
        if path.exists():
            record = json.loads(path.read_bytes())
            if record.get("intent") != identity:
                raise ValueError("该投递编号已经绑定另一收件人或原卡")
            if not record.get("sent"):
                raise ValueError("上次提交结果待核，请从目标原聊取得新 MID 后只读核验")
            return record["sent"]
        atomic_write_json(path, {"intent":identity})
        sent = submit_card(args, "open_id", target)
        if not re.fullmatch(r"om_[A-Za-z0-9]+", sent.get("message_id") or "") or sent["message_id"] == args.card_mid:
            raise ValueError("首次转发缺少新 MID，须查目标原聊")
        saved = {k:sent.get(k) for k in ("message_id","chat_id")}
        atomic_write_json(path, {"intent":identity, "sent":saved})
        return saved


def process(args):
    assert_sender_identity(args.bot)
    web = getattr(args, "web_forward", False)
    if web and (args.send or not args.card_mid or not args.verify_mid or not args.business):
        raise ValueError("网页转发只读验收需要业务编号、原卡 MID 和已送达的新 MID")
    owner = owner_open_id(args.bot)
    status = run_lark(["auth", "status", "--json"], profile=args.bot)
    user = json.loads(status.stdout).get("identities", {}).get("user", {}) if not status.returncode else {}
    if not owner or user.get("openId") != owner or user.get("available") is not True:
        raise ValueError("当前应用的本人登录与登记主人不符或不可用")
    source = read_message(args.bot, args.card_mid) if args.card_mid else None
    if source is not None and source.get("msg_type") != "interactive":
        raise ValueError("转发原件须为飞书原生卡片")
    kind = "interactive" if source is not None else "text"
    content = source["content"] if source is not None else args.text_file.read_text("utf-8-sig")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("缺少原件完整正文")
    policy_file = getattr(args, "policy_file", None)
    purchase_body = None
    source_native = None
    def load_source_native():
        nonlocal source_native
        if source_native is None:
            source_native = read_native_card(args.bot, source)
        return source_native

    policy_bot = args.bot
    if web:
        from proactive_contacts import PRIVATE
        from purchase_terms import registration
        profiles = [path.parent.name for path in PRIVATE.glob("*/purchase-terms.json")
                    if registration(path.parent.name, args.business)]
        if len(profiles) != 1:
            raise ValueError("网页采购回验需要唯一的原业务登记")
        policy_bot = profiles[0]
    if source is not None:
        from purchase_terms import verified_purchase_source
        purchase_body = verified_purchase_source(policy_bot, args.recipient, content, args.business,
                                                 getattr(args, "purchase_drafts", None),
                                                 getattr(args, "media_manifest", None), getattr(args, "prd_manifest", None),
                                                 load_native=load_source_native)
    if purchase_body or policy_file or args.business or (source is None and not args.verify_mid):
        from proactive_taste import check_outgoing
        check_outgoing(policy_bot, args.recipient, purchase_body or content, args.business, policy_file=policy_file)
    actual = args.reviewer or args.recipient
    policy = dict(profile=args.bot, receipt=args.directory, recipient=args.recipient, required=args.require)
    check_names(policy, args.recipient, content)
    first = getattr(args, "first_contact", False)
    person = check_names(dict(policy, recipient=actual), actual, content, chat_id=args.chat_id)
    if first:
        if args.chat_id or source is None:
            raise ValueError("首次私聊按实际收件人的应用内身份转发原生卡")
        lookup(args.bot, [actual], {}, {actual:person["open_id"]})
    elif not re.fullmatch(r"oc_[A-Za-z0-9]+", args.chat_id or ""):
        raise ValueError("须提供实际收件人的稳定私聊编号")
    result = dict(profile=args.bot, recipient=args.recipient, delivered_to=actual, chat_id=args.chat_id,
                  stage="review" if args.reviewer else "delivery", msg_type=kind,
                  source_mid=args.card_mid, verified=False)
    if purchase_body:
        result["draft_sha256"] = hashlib.sha256(purchase_body.encode()).hexdigest()
    if first:
        result["recipient_open_id"] = person["open_id"]
    mid = args.verify_mid
    if mid and mid == args.card_mid:
        raise ValueError("转发回执须定位到目标私聊中的新消息")
    if args.receipt_out and not (args.send or mid):
        raise ValueError("只有原聊验收通过才有回执可保存")
    proof_path = receipt_path(args.bot, args.receipt_out) if args.receipt_out else None
    content_hash = hashlib.sha256(content.encode()).hexdigest()
    if proof_path and proof_path.exists():
        old = json.loads(proof_path.read_text("utf-8-sig"))
        if (not isinstance(old, dict) or old.get("verified") is not True
                or any(old.get(k) != v for k, v in result.items() if k != "verified" and not (first and k == "chat_id"))
                or old.get("content_sha256") != content_hash or not old.get("message_id")
                or (mid and old["message_id"] != mid) or (args.send and old.get("request_id") != args.request_id)):
            raise ValueError("此回执路径已有其他原件或投递记录")
        mid = old["message_id"]
        if first:
            result["chat_id"] = old["chat_id"]
        result["request_id"] = old.get("request_id")
    if args.send and not mid:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,50}", args.request_id or ""):
            raise ValueError("发送须用本次已确认原单的唯一投递编号（重试沿用）")
        scopes = set(user.get("scope", "").split())
        if "im:message" not in scopes or (source is None and "im:message.send_as_user" not in scopes):
            raise ValueError("本应用缺少此动作所需的本人飞书发送权限，原稿可继续预览")
        result["request_id"] = args.request_id
        try:
            if first:
                sent = first_forward(args, person["open_id"], content_hash)
                result["chat_id"] = sent.get("chat_id")
                if not re.fullmatch(r"oc_[A-Za-z0-9]+", result["chat_id"] or ""):
                    raise ValueError("首次转发响应缺少私聊编号，须按新 MID 只读回查：" + sent["message_id"])
            elif source is not None:
                sent = submit_card(args, "chat_id", args.chat_id)
            else:
                cmd = ["im", "+messages-send", "--chat-id", args.chat_id, "--text", "-",
                       "--idempotency-key", args.request_id, "--as", "user"]
                sent = _data(run_lark(cmd, profile=args.bot, stdin=content))
        except subprocess.TimeoutExpired as exc:
            raise ValueError("提交结果未知，请查原私聊和本次投递编号") from exc
        mid = sent.get("message_id")
        if not mid or mid == args.card_mid:
            raise ValueError("提交后缺少消息编号，投递状态待查")
    if mid:
        result["message_id"] = mid
        try:
            row = read_message(args.bot, mid)
            if first:
                mapped = lookup(args.bot, [actual], {}, {actual:person["open_id"]})[actual]["dm"]
                if (not re.fullmatch(r"oc_[A-Za-z0-9]+", mapped or "") or mapped != row.get("chat_id")
                        or result["chat_id"] and mapped != result["chat_id"]):
                    raise ValueError("新消息的私聊与应用内收件人映射或转发响应不符")
                result["chat_id"] = mapped
            origin = dict(mid=mid, owner=owner, chat=result["chat_id"], kind=kind)
            if web or purchase_body is not None:
                result["message_app_link"] = verify_origin(row, **origin)
                proof_key = "web_forward" if web else "native_forward"
                result[proof_key] = verify_web_card(args.bot, source, row, load_source_native())
            else:
                result["message_app_link"] = verify(row, **origin, content=content)
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            result["error"] = str(exc)
            return result
        result["verified"] = True
        result["content_sha256"] = content_hash
        if proof_path:
            from bridge_injection import atomic_write_json
            atomic_write_json(proof_path, result)
    else:
        result["preview"] = content
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("bot", "directory", "recipient"):
        parser.add_argument("--" + field, required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--chat-id", help="已核实际收件人的原私聊")
    target.add_argument("--first-contact", action="store_true", help="按发送应用内已核实名的 open_id 首次转发原生卡")
    parser.add_argument("--reviewer", help="送审时的实际收件人，recipient 始终是稿件拟收件人")
    parser.add_argument("--require", action="append", default=[], help="正文必须出现的通讯录实名")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--card-mid", help="要转发的原生卡片消息编号")
    source.add_argument("--text-file", type=Path, help="经确认的完整 UTF-8 文本")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--send", action="store_true", help="仅在本人已明确确认此稿和实际收件人后执行")
    action.add_argument("--verify-mid", help="只回读本次已取得的消息编号")
    parser.add_argument("--web-forward", action="store_true", help="与 --verify-mid、--business 合用，逐格对照网页转发原生卡并下载核对图片")
    parser.add_argument("--request-id")
    parser.add_argument("--business", help="核对正文时使用的已登记业务 ID")
    parser.add_argument("--purchase-drafts", type=Path, help="本批采购原卡对应的作者原稿")
    parser.add_argument("--media-manifest", type=Path, help="包稿配图与原生图片键的回读凭据")
    parser.add_argument("--prd-manifest", type=Path, help="同版 PRD 的 docio 回读清单")
    parser.add_argument("--policy-file", type=Path, help="按本单的索件规则验拟稿、发前及指定消息回读")
    parser.add_argument("--receipt-out", help="以 runs/ 开头的本应用私有 JSON 回执路径")
    args = parser.parse_args()
    try:
        result = process(args)
    except (ValueError, OSError, KeyError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, str(exc) + "\n")
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
