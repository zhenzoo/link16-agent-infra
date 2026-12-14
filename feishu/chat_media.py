import hashlib
import json
import mimetypes
import re
import subprocess
import sys
import uuid
from pathlib import Path
import urllib.error
import urllib.request

import bridge_injection
import bridge_outbound
import feishu_rest


BASE = "https://open.feishu.cn/open-apis/im/v1"
STATE = Path(__file__).resolve().parent / "_state"
IMAGES = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".ico", ".tiff", ".tif", ".heic", ".avif", ".svg"}
VIDEOS = {".mp4", ".m4v", ".mov", ".avi", ".mkv", ".webm", ".mpg", ".mpeg", ".wmv", ".flv", ".3gp", ".m2ts", ".ts"}
LIMIT = {"image": 10_000_000, "media": 30_000_000}


def kind(path):
    suffix = path.suffix.casefold()
    if suffix in IMAGES:
        return "image"
    if suffix in VIDEOS:
        return "media"
    return None


def size_report(paths):
    items = []
    for path in paths:
        msg_type = kind(path)
        length = path.stat().st_size if path.is_file() else None
        limit = LIMIT.get(msg_type)
        if not limit:
            reason = "unsupported"
        elif length is None:
            reason = "missing"
        elif length == 0:
            reason = "empty"
        elif length > limit:
            reason = "over_limit"
        else:
            reason = "ok"
        items.append(dict(name=path.name, msg_type=msg_type, bytes=length, max_bytes=limit, status=reason))
    return dict(ok=bool(items) and all(item["status"] == "ok" for item in items),
                check="chat_media_size", items=items, sent=False)


def require_sizes(paths):
    report = size_report(paths)
    if not report["ok"]:
        failed = [f"{r['name']} ({r['status']}, {r['bytes']}/{r['max_bytes']} B)"
                  for r in report["items"] if r["status"] != "ok"]
        raise ValueError("整批未发送，请核对原件及聊天上限 " + "、".join(failed))


def describe(path):
    msg_type = kind(path)
    if not msg_type:
        raise ValueError(f"{path.name} 无法与聊天预览混发，请分开发送")
    if not path.is_file() or "scratch" in {p.casefold() for p in path.resolve().parts}:
        raise ValueError(f"需要可用的成品路径 {path}")
    if not 0 < path.stat().st_size <= LIMIT[msg_type]:
        raise ValueError(f"{path.name} 为空或超出 {LIMIT[msg_type] // 1_000_000} MB，请保留原件，另制聊天预览版")
    if msg_type == "image" and path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".ico", ".tiff"}:
        raise ValueError(f"{path.name} 请先导出为可预览的 PNG 或 JPEG")
    row = dict(name=path.name, msg_type=msg_type, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    if msg_type == "media":
        if path.suffix.lower() != ".mp4":
            raise ValueError(f"{path.name} 请先导出 MP4 聊天预览版")
        info = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name",
            "-of", "json", str(path.resolve())]))
        streams = info["streams"]
        video = [s["codec_name"] for s in streams if s["codec_type"] == "video"]
        audio = [s["codec_name"] for s in streams if s["codec_type"] == "audio"]
        ms = round(float(info["format"]["duration"]) * 1000)
        if video != ["h264"] or any(c != "aac" for c in audio) or ms < 1:
            raise ValueError(f"{path.name} 需要 H.264 视频，有音轨时用 AAC")
        row["duration"] = ms
    return row


def poster(path):
    data = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(path.resolve()), "-frames:v", "1",
        "-q:v", "2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"])
    if not data.startswith(b"\xff\xd8") or len(data) > LIMIT["image"]:
        raise ValueError(f"{path.name} 未取得可用的视频封面")
    return data


def upload(token, name, data, duration=None):
    image = duration is None
    field, endpoint = ("image", "images") if image else ("file", "files")
    fields = {"image_type": "message"} if image else {
        "file_type": "mp4", "file_name": name, "duration": str(duration)}
    boundary = uuid.uuid4().hex
    sep = f"--{boundary}\r\n"
    head = "".join(f'{sep}Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
    safe = re.sub(r'[\r\n"\\]', "_", name)
    mime = mimetypes.guess_type(safe)[0] if image else "video/mp4"
    head += f'{sep}Content-Disposition: form-data; name="{field}"; filename="{safe}"\r\nContent-Type: {mime}\r\n\r\n'
    body = head.encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{BASE}/{endpoint}", data=body, headers={
        "Authorization": f"Bearer {token}", "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with feishu_rest.OPENER.open(req, timeout=180) as res:
            result = json.load(res)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"{name} 上传失败，HTTP {exc.code}") from exc
    key = (result.get("data") or {}).get(field + "_key")
    if result.get("code") != 0 or not key:
        raise RuntimeError(f"{name} 上传失败 {result.get('code')} {result.get('msg')}")
    return key


def content_for(token, item, path):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != item["sha256"]:
        raise ValueError(f"{path.name} 在检查后发生变化")
    if item["msg_type"] == "image":
        return {"image_key": upload(token, path.name, raw)}
    cover = poster(path)
    return {"image_key": upload(token, "cover.jpg", cover),
            "file_key": upload(token, path.name, raw, item["duration"])}


def verify(token, app, target, item):
    from proactive_report import read_message
    msg = read_message(token, item["message_id"])
    sender = msg.get("sender") or {}
    if (msg.get("deleted") or msg.get("message_id") != item["message_id"]
            or sender.get("sender_type") != "app" or sender.get("id") != app
            or msg.get("chat_id") != target or msg.get("msg_type") != item["msg_type"]):
        raise ValueError("消息回读的身份、目标或类型不符，请核对原消息，勿重发")
    body = json.loads(msg["body"]["content"])
    fields = ("image_key", "file_key") if item["msg_type"] == "media" else ("image_key",)
    if any(not body.get(k) or body[k] != item["content"].get(k) for k in fields):
        raise ValueError("媒体或封面与本次上传不符，请核对原消息，勿重发")
    if item["msg_type"] == "media":
        if body.get("file_name") != item["name"] or int(body.get("duration", -1)) != item["duration"]:
            raise ValueError("视频文件名或片长与上传不符，请核对原消息，勿重发")
    item.update(status="verified", create_time=msg.get("create_time"))


def deliver(bot, paths, credentials, *, to=None, receipt=None, check=False, dry=False):
    if to and not re.fullmatch(r"o[cu]_[a-zA-Z0-9_-]+", to):
        raise ValueError("目标必须为 chat_id 或 open_id")
    require_sizes(paths)
    items = [describe(p) for p in paths]
    if dry:
        return {"bot": bot, "route": "chat", "items": items, "sent": False}
    from proactive_report import owner_dm
    target = to or owner_dm(bot)[1]
    app, secret = credentials(bot)
    receipt = receipt or STATE / "chat-media" / bot / (uuid.uuid4().hex + ".json")
    if check:
        row = json.loads(receipt.read_text(encoding="utf-8"))
        if (row.get("bot") != bot or row.get("target") != target or row.get("app") != app
                or len(row["items"]) != len(items)
                or any(any(saved.get(k) != v for k, v in actual.items())
                       for saved, actual in zip(row["items"], items))):
            raise ValueError("原回执与当前应用、目标或媒体不符")
    else:
        row = dict(bot=bot, target=target, app=app, items=items, sent=False, route="chat")
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with receipt.open("x", encoding="utf-8") as f:
            json.dump(row, f, ensure_ascii=False)
    print(f"聊天回执 {receipt.resolve()}", file=sys.stderr)
    token = feishu_rest.tenant_token(app, secret)
    for path, item in zip(paths, row["items"]):
        if not check:
            item["content"] = content_for(token, item, path)
            item.update(status="attempted", uuid=str(uuid.uuid4()))
            bridge_injection.atomic_write_json(receipt, row)
            mode = "chat_id" if target.startswith("oc_") else "open_id"
            res = feishu_rest.api("POST", f"{BASE}/messages?receive_id_type={mode}", token=token, body={
                "receive_id": target, "msg_type": item["msg_type"],
                "content": json.dumps(item["content"]), "uuid": item["uuid"]})
            data = res.get("data") or {}
            if res.get("code") != 0 or not data.get("message_id"):
                raise RuntimeError(f"发送结果待核 {res.get('code')} {res.get('msg')}，请查看原会话，勿重发")
            item.update(message_id=data["message_id"], chat_id=data.get("chat_id"), status="awaiting_readback")
            bridge_injection.atomic_write_json(receipt, row)
        chat = target if target.startswith("oc_") else item.get("chat_id")
        if not item.get("message_id") or not chat or not chat.startswith("oc_"):
            raise ValueError("缺少消息或会话回执，请先核对原会话，勿重发")
        verify(token, app, chat, item)
        label = "视频" if item["msg_type"] == "media" else "图片"
        item["history_recorded"] = bridge_outbound.append_delivery(
            STATE, bot, origin="chat-media", route={"kind": "direct" if to else "p2a"}, target=target,
            text=f"[{label}] {path.name}", message_id=item["message_id"], msg_type=item["msg_type"],
            media_sha256=item["sha256"])
        bridge_injection.atomic_write_json(receipt, row)
    row.update(sent=True, delivery_status="verified")
    bridge_injection.atomic_write_json(receipt, row)
    return dict(sent=True, route="chat", delivery_status=row["delivery_status"],
                receipt=str(receipt.resolve()), items=[{k: v for k, v in item.items()
                if k not in {"content", "chat_id", "uuid"}} for item in row["items"]])
