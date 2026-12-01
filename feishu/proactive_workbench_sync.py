"""Online-first cross-machine author sync & close/drop/update CLI for Link16 Proactive workbenches.

Works identically across all 4 Link16 platforms (claude / codex / kimi / agy) and across machines
(TB26 host & TX26 remote authors) without requiring git commit/push/pull of HTML workbenches.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from bot_names import labels as bot_labels, normalize as normalize_agent
from bridge_env import bots_config_path
from bridge_injection import atomic_write_json, injection_lock
from bridge_scope_audit import _env_val
import proactive_row_signoff as signoff
from proactive_outcomes import (
    NODE_ID_RE,
    validate_closed_entry,
    validate_timeline_node_spec,
)

HERE = Path(__file__).resolve().parent
INFRA = HERE.parent
TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")

ENVELOPE_SCHEMA = "workbench-author-op-v1"
BEGIN_MARKER = "[WORKBENCH-AUTHOR-OP]"
END_MARKER = "[/WORKBENCH-AUTHOR-OP]"
DEFAULT_BOARD_URL = "https://n8r2cr07gk.feishuapp.com/app/app_17jp5a69h73"


def canonical_digest(data) -> str:
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _validate_op_payload(op: str, row: str, author: str, payload: dict):
    if not isinstance(payload, dict):
        raise ValueError("操作载荷必须为 JSON 对象")
    if op == "close":
        synthetic = {
            "id": row,
            "parent": str(payload.get("parent") or row),
            "author": author,
            "closed_at": payload.get("closed_at") or datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
            "deliverable": payload.get("deliverable"),
            "counterparty": payload.get("counterparty"),
            "timeline_node": payload.get("timeline_node"),
        }
        validate_closed_entry(synthetic)
        validate_timeline_node_spec(payload.get("timeline_node"), row)
    elif op == "update":
        before, after = payload.get("before"), payload.get("after")
        if (not isinstance(before, dict) or not isinstance(after, dict)
                or before.get("id") != row or after.get("id") != row
                or before.get("parent") != after.get("parent")
                or before.get("kind") != after.get("kind")):
            raise ValueError("update 载荷须提供同 ID、同 parent、同 kind 的 before 与 after")
        extra = set(payload) - {"before", "after", "approval_receipt"}
        if extra:
            raise ValueError("update 载荷含未登记字段：" + ", ".join(sorted(extra)))
    elif op == "confirm":
        if not re.fullmatch(r"[0-9]+", str(payload.get("release") or "")):
            raise ValueError("confirm 载荷缺少有效线上发布编号（release）")
        if not re.fullmatch(r"[a-f0-9]{20}", str(payload.get("version") or "")):
            raise ValueError("confirm 载荷缺少有效手机工作台版本（version）")
    else:
        raise ValueError("远端作者通道仅支持 update / close / confirm：" + str(op))


def build_envelope(op: str, *, board_bot: str, board_url: str, row: str, author: str, payload: dict,
                   signed_at: str | None = None) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", board_bot or ""):
        raise ValueError("缺少有效工作台登记主号")
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", author or ""):
        raise ValueError("缺少有效作者标识")
    if signoff.same_agent(author, board_bot):
        raise ValueError("主号（0号位）不能作为业务作者提交行变更或闭环")
    if not isinstance(row, str) or not NODE_ID_RE.fullmatch(row):
        raise ValueError("缺少有效业务行编号")
    if not isinstance(board_url, str) or not board_url.startswith("https://"):
        raise ValueError("缺少有效在线工作台地址")
    _validate_op_payload(op, row, author, payload)
    ts = signed_at or datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds")
    if datetime.fromisoformat(ts).tzinfo is None:
        raise ValueError("签名时间缺少时区信息")
    core = {
        "schema": ENVELOPE_SCHEMA,
        "op": op,
        "board_bot": board_bot,
        "board_url": board_url,
        "row": row,
        "author": author,
        "payload": payload,
    }
    return {**core, "signed_at": ts, "payload_sha256": canonical_digest(core)}


def verify_envelope(envelope: dict) -> dict:
    if not isinstance(envelope, dict) or envelope.get("schema") != ENVELOPE_SCHEMA:
        raise ValueError("信封协议版本无效，需要 " + ENVELOPE_SCHEMA)
    core = {k: envelope.get(k) for k in ("schema", "op", "board_bot", "board_url", "row", "author", "payload")}
    expected = canonical_digest(core)
    if envelope.get("payload_sha256") != expected:
        raise ValueError("作者签收信封指纹校验失败（内容可能被篡改）")
    build_envelope(
        core["op"],
        board_bot=core["board_bot"],
        board_url=core["board_url"],
        row=core["row"],
        author=core["author"],
        payload=core["payload"],
        signed_at=envelope.get("signed_at"),
    )
    return envelope


def format_envelope_message(envelope: dict) -> str:
    verify_envelope(envelope)
    compact = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    op_label = {"close": "闭环离栏归档", "update": "行内容更新", "confirm": "线上版本回读签收"}[envelope["op"]]
    return (
        f"工作台作者线上签收请求（{op_label}）｜行 `{envelope['row']}`｜作者 `{envelope['author']}`｜"
        f"指纹 `{envelope['payload_sha256'][:12]}`\n"
        f"{BEGIN_MARKER}\n{compact}\n{END_MARKER}"
    )


def extract_envelope(text: str) -> dict:
    if not isinstance(text, str):
        raise ValueError("消息正文为空")
    start = text.find(BEGIN_MARKER)
    end = text.find(END_MARKER, start + len(BEGIN_MARKER)) if start >= 0 else -1
    if start < 0 or end < 0:
        raise ValueError("飞书原消息未包含 [WORKBENCH-AUTHOR-OP] 签收信封")
    raw = text[start + len(BEGIN_MARKER):end].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("签收信封 JSON 解析失败") from exc
    return verify_envelope(parsed)


def _lookup_app_ids_in_sources(board_bot: str, query: str, *, allow_live_refresh: bool = True) -> set[str]:
    norm = normalize_agent(query)
    if not norm:
        return set()
    found: set[str] = set()
    # 1. Local bots.json -> app_id via env
    try:
        local_bots = json.loads(bots_config_path(INFRA).read_text(encoding="utf-8")).get("bots", [])
    except OSError:
        local_bots = []
    for entry in local_bots:
        if norm in bot_labels(entry) and entry.get("app_id_env"):
            val = _env_val(entry["app_id_env"])
            if re.fullmatch(r"cli_[A-Za-z0-9]+", val or ""):
                found.add(val)
    # 2. Fleet registry (agent-registry.json)
    try:
        import registry as fleet_registry
        fleet = fleet_registry.load_registry()
        for agent in fleet.get("agents", []):
            if norm in bot_labels(agent) and re.fullmatch(r"cli_[A-Za-z0-9]+", str(agent.get("app_id") or "")):
                found.add(agent["app_id"])
    except Exception:
        pass
    # 3. Board's cached tenant group members (business-members.json covers both TB26 and TX26!)
    from proactive_business_list import peer_cache, read_members
    def _scan_members(members):
        for member in members:
            name = member.get("name") or ""
            app_id = member.get("app_id") or ""
            if not re.fullmatch(r"cli_[A-Za-z0-9]+", app_id):
                continue
            member_labels = {normalize_agent(name)}
            for entry in local_bots:
                if normalize_agent(name) in bot_labels(entry):
                    member_labels |= bot_labels(entry)
            if norm in member_labels:
                found.add(app_id)
    cache = peer_cache(board_bot)
    if cache.is_file():
        try:
            _scan_members(json.loads(cache.read_text(encoding="utf-8-sig")).get("members", []))
        except (OSError, json.JSONDecodeError):
            pass
    if not found and allow_live_refresh:
        try:
            _scan_members(read_members(board_bot).get("members", []))
        except Exception:
            pass
    return found


def resolve_author_app_id(board_bot: str, author: str, *, allow_live_refresh: bool = True) -> str:
    matches = _lookup_app_ids_in_sources(board_bot, author, allow_live_refresh=allow_live_refresh)
    if len(matches) != 1:
        raise PermissionError(f"无法为作者 {author} 确定唯一飞书应用身份（命中 {len(matches)} 个 app_id）")
    return next(iter(matches))


def verify_remote_envelope(
    board_bot: str,
    mid: str,
    *,
    read_msg=None,
    resolve_app_id=None,
    check_mention: bool = True,
) -> tuple[dict, dict]:
    """Fetch Feishu message server-side and verify SDK sender app_id == author app_id."""
    if not re.fullmatch(r"om_[A-Za-z0-9]+", mid or ""):
        raise ValueError("远端签收需要有效的飞书消息编号（om_*）")
    if read_msg is None:
        from proactive_message_review import read_message as read_msg
    if resolve_app_id is None:
        resolve_app_id = resolve_author_app_id

    note = read_msg(board_bot, mid)
    if note.get("deleted") is not False:
        raise PermissionError("远端签收消息已撤回或无效：" + mid)
    if note.get("msg_type") != "text":
        raise PermissionError("远端签收消息必须为文本消息：" + mid)

    envelope = extract_envelope(note.get("content", ""))
    if not signoff.same_agent(envelope["board_bot"], board_bot):
        raise PermissionError(f"签收信封指向工作台 {envelope['board_bot']}，与当前主号 {board_bot} 不符")
    author = envelope["author"]
    if signoff.same_agent(author, board_bot):
        raise PermissionError("主号（0号位）禁止冒充业务作者提交远端变更")

    expected_author_app = resolve_app_id(board_bot, author)
    sender = note.get("sender") or {}
    if (sender.get("sender_type") != "app"
            or sender.get("id_type") != "app_id"
            or sender.get("id") != expected_author_app):
        raise PermissionError(
            f"远端签收发送方身份不符：期望 {author}（{expected_author_app}），实际 {sender.get('id')}"
        )

    if check_mention:
        mentions = note.get("mentions") or []
        board_app_ids = _lookup_app_ids_in_sources(board_bot, board_bot, allow_live_refresh=False)
        if board_app_ids:
            mentioned_ids = {m.get("id") for m in mentions if isinstance(m, dict) and m.get("id")}
            if mentioned_ids and not (board_app_ids & mentioned_ids):
                raise PermissionError("远端签收原信未投递给当前工作台登记主号：" + board_bot)

    remote_proof = {
        "verified": True,
        "remote_mid": mid,
        "sender_app_id": expected_author_app,
        "author": author,
        "payload_sha256": envelope["payload_sha256"],
    }
    return envelope, remote_proof


def verify_owner_directive_message(board_bot: str, mid: str, *, read_msg=None, owner_id_fn=None) -> dict:
    """Verify via Feishu server readback that a drop directive came from the owner human account."""
    if not re.fullmatch(r"om_[A-Za-z0-9]+", mid or ""):
        raise ValueError("作废指令缺少有效飞书原消息编号")
    if read_msg is None:
        from proactive_message_review import read_message as read_msg
    if owner_id_fn is None:
        from docio_cli import owner_open_id as owner_id_fn
    reader_bot = os.environ.get("FEISHU_BRIDGE_SESSION") or board_bot
    note = read_msg(reader_bot, mid)
    owner = owner_id_fn(reader_bot)
    sender = note.get("sender") or {}
    if not owner or sender.get("sender_type") != "user" or sender.get("id") != owner:
        raise PermissionError("作废指令原消息发送者与本工作台登记主人不符：" + mid)
    return note


def _board_paths(board_bot: str) -> dict[str, Path]:
    root = signoff.PRIVATE / board_bot
    run_dir = root / "runs" / "20261125-evening-workbench"
    return {
        "root": root,
        "binding": root / "online-target.json",
        "plan": root / "morning-business.json",
        "workbench": root / "workbench.json",
        "latest": root / "latest.json",
        "batch": root / "evening-20261125.json",
        "run_dir": run_dir,
        "business_source": run_dir / "business-source.py",
        "refresh_board": run_dir / "refresh-board.py",
    }


def make_board_renderer(board_bot: str, desktop_dir: Path | None = None):
    """Build a render_candidate(plan) callback matching refresh-board.py's exact render pipeline."""
    paths = _board_paths(board_bot)
    if desktop_dir is None:
        vibe = os.environ.get("VIBECODING_ROOT")
        if vibe:
            desktop_dir = Path(vibe) / "OBSBOT" / "OBSBOT-baseball" / "docs"
        else:
            desktop_dir = paths["root"]
    from proactive_scanner import render_html

    def render_candidate(plan: dict) -> str:
        pack = json.loads(paths["workbench"].read_text(encoding="utf-8-sig"))
        pack["business_round"] = plan
        dropped_ids = {d["id"] for d in (plan.get("dropped_outcomes") or []) if isinstance(d, dict) and d.get("id")}
        closed_ids = {c["id"] for c in (plan.get("closed_outcomes") or []) if isinstance(c, dict) and c.get("id")}
        if pack.get("owner_decisions"):
            pack["owner_decisions"] = [
                d for d in pack["owner_decisions"] if d.get("id") not in (dropped_ids | closed_ids)
            ]
        latest = json.loads(paths["latest"].read_text(encoding="utf-8-sig"))
        return render_html(latest, pack, output_dir=desktop_dir)

    return render_candidate


def verify_author_receipt_message(
    board_bot: str,
    receipt_mid: str,
    expected_author: str,
    payload_for_digest: dict,
    *,
    read_msg=None,
    resolve_app_id=None,
) -> dict:
    """Verify an existing Feishu message sent by the row's registered author app (unforgeable SDK proof)."""
    if not re.fullmatch(r"om_[A-Za-z0-9]+", receipt_mid or ""):
        raise ValueError("作者闭环回执缺少有效飞书消息编号（om_*）")
    if signoff.same_agent(expected_author, board_bot):
        raise PermissionError("主号（0号位）不能作为业务行作者闭环")
    if read_msg is None:
        from proactive_message_review import read_message as read_msg
    if resolve_app_id is None:
        resolve_app_id = resolve_author_app_id
    reader_bot = os.environ.get("FEISHU_BRIDGE_SESSION") or board_bot
    note = read_msg(reader_bot, receipt_mid)
    if note.get("deleted") is not False:
        raise PermissionError("作者闭环回执消息已撤回或无效：" + receipt_mid)
    expected_app = resolve_app_id(board_bot, expected_author)
    sender = note.get("sender") or {}
    if (sender.get("sender_type") != "app"
            or sender.get("id_type") != "app_id"
            or sender.get("id") != expected_app):
        raise PermissionError(
            f"作者闭环回执发送方应用不符：期望 {expected_author}（{expected_app}），实际 {sender.get('id')}"
        )
    return {
        "verified": True,
        "remote_mid": receipt_mid,
        "sender_app_id": expected_app,
        "author": expected_author,
        "payload_sha256": canonical_digest(payload_for_digest),
    }


def close_from_receipt(
    board_bot: str,
    receipt_mid: str,
    close_request: dict,
    plan_path: Path,
    render_candidate,
    *,
    read_msg=None,
    resolve_app_id=None,
) -> dict:
    """Close a business row using an already-sent, Feishu-SDK-authenticated author receipt message."""
    row = close_request.get("id") or close_request.get("row")
    if not row:
        raise ValueError("close-from-receipt 缺少行编号（id/row）")
    plan = signoff.read(plan_path)
    board = signoff.Board(plan)
    original = board.original.get(row)
    if not original:
        raise ValueError("原工作台不存在待闭环的业务行：" + row)
    original_author = original[1]["agent"]
    remote_proof = verify_author_receipt_message(
        board_bot,
        receipt_mid,
        original_author,
        {"row": row, "receipt_mid": receipt_mid, "request": close_request},
        read_msg=read_msg,
        resolve_app_id=resolve_app_id,
    )
    return signoff.close_row(plan_path, close_request, render_candidate, remote_proof=remote_proof)


def apply_remote_envelope(
    board_bot: str,
    mid: str,
    plan_path: Path,
    render_candidate,
    *,
    read_msg=None,
    resolve_app_id=None,
    require_local: bool = True,
    check_mention: bool = True,
) -> dict:
    """Host-side atomic applier for a remote author's Feishu-authenticated operation."""
    envelope, remote_proof = verify_remote_envelope(
        board_bot, mid, read_msg=read_msg, resolve_app_id=resolve_app_id, check_mention=check_mention
    )
    op = envelope["op"]
    row = envelope["row"]
    payload = envelope["payload"]
    root = signoff.PRIVATE / board_bot
    receipt_dir = root / "runs" / "remote-author-ops"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = receipt_dir / f"{mid}.json"

    with injection_lock(root, "remote-author-op", mid):
        if receipt_path.is_file():
            prior = json.loads(receipt_path.read_bytes())
            if prior.get("payload_sha256") != envelope["payload_sha256"]:
                raise ValueError("同一消息编号已记录不同载荷，拒绝重放：" + mid)
            return prior

        if op == "close":
            request = {
                **payload,
                "id": row,
                "closed_at": payload.get("closed_at") or envelope["signed_at"],
            }
            signoff.close_row(plan_path, request, render_candidate, remote_proof=remote_proof)
        elif op == "update":
            signoff.write_row(plan_path, payload, render_candidate, remote_proof=remote_proof)
        elif op == "confirm":
            plan = signoff.read(plan_path)
            frozen = signoff.release_plan(plan, payload["version"])
            signoff.Board(frozen, verifying_release=payload["release"]).released(
                payload["release"],
                payload["version"],
                sign=row,
                require_local=require_local,
                remote_proof=remote_proof,
            )
        else:
            raise ValueError("不支持的远端操作：" + op)

        result = {
            "ok": True,
            "mid": mid,
            "op": op,
            "row": row,
            "author": envelope["author"],
            "sender_app_id": remote_proof["sender_app_id"],
            "payload_sha256": envelope["payload_sha256"],
            "applied_at": datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
        }
        atomic_write_json(receipt_path, result)
        return result


def send_remote_envelope(envelope: dict, *, sender_bot: str | None = None, runner=None) -> dict:
    """Dispatch a signed author envelope over Feishu A2A to the board host (zero git sync needed)."""
    verify_envelope(envelope)
    actor = sender_bot or os.environ.get("FEISHU_BRIDGE_SESSION") or ""
    if not actor or not signoff.same_agent(actor, envelope["author"]):
        raise PermissionError(f"远端发送须从作者自己的桥会话执行：当前={actor!r}，信封作者={envelope['author']!r}")
    if signoff.same_agent(actor, envelope["board_bot"]):
        raise PermissionError("主号（0号位）禁止发送业务作者变更信封")
    message = format_envelope_message(envelope)
    cmd = [
        sys.executable, "-X", "utf8", str(HERE / "send_feishu_msg.py"),
        "--bot", actor,
        "--to-agent", envelope["board_bot"],
        "--coordination", "publish",
        "--size", "short",
        "--text", message,
        "--json",
    ]
    if runner is None:
        run = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=True)
        raw_line = next((line for line in reversed(run.stdout.splitlines()) if line.strip()), "")
        sent = json.loads(raw_line)
    else:
        sent = runner(cmd)
    mid = sent.get("message_id")
    if sent.get("ok") is not True or not re.fullmatch(r"om_[A-Za-z0-9]+", str(mid or "")):
        raise ValueError("远端签收消息投递未返回有效 message_id：" + str(sent))
    return {
        "ok": True,
        "mode": "remote",
        "message_id": mid,
        "board_bot": envelope["board_bot"],
        "op": envelope["op"],
        "row": envelope["row"],
        "author": envelope["author"],
        "payload_sha256": envelope["payload_sha256"],
    }


def _close_payload_from_args(args) -> dict:
    if args.spec:
        data = json.loads(args.spec.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("--spec 必须为 JSON 对象")
        return data
    kind = args.kind
    node_id = args.node_id or f"close-{args.row}"
    node = {
        "id": node_id,
        "track": args.track,
        "date": args.date,
        "kind": kind,
        "title": args.title,
        "source": args.source,
    }
    if kind == "file":
        node["edition"] = args.edition or "闭环终版"
    elif kind == "meeting":
        node["background"] = args.background or f"{args.row} 业务闭环对齐"
        node["question"] = args.question or args.title
        node["respondent"] = args.respondent or args.counterparty
        node["result"] = args.result or args.deliverable
    return {
        "id": args.row,
        "deliverable": args.deliverable,
        "counterparty": args.counterparty,
        "timeline_node": node,
    }


def _is_local_board(board_bot: str, force_remote: bool, force_local: bool) -> bool:
    if force_remote and force_local:
        raise ValueError("--remote 与 --local 不能同时指定")
    if force_remote:
        return False
    paths = _board_paths(board_bot)
    exists = paths["binding"].is_file() and paths["plan"].is_file()
    if force_local and not exists:
        raise ValueError("当前机器缺少该工作台本地原件，请使用默认/远端模式（--remote）提交")
    return exists


def inspect_board(*, board_bot: str | None = None, html_path: Path | None = None, author: str | None = None) -> dict:
    pending_rows: dict[str, dict] = {}
    if html_path is not None:
        info = signoff.parse_online_board(html_path.read_bytes())
    elif board_bot:
        paths = _board_paths(board_bot)
        if not paths["binding"].is_file():
            raise ValueError("本机无该工作台本地缓存；请传入 --html 指定已下载的在线工作台 HTML")
        binding = signoff.read(paths["binding"])
        version = binding["last_accepted_workbench"]["mobile_version"]
        page_path = paths["root"] / "mobile" / version / "index.html"
        info = signoff.parse_online_board(page_path.read_bytes())
        info["accepted_release"] = binding["accepted_release"]
        info["mobile_version"] = version
        if paths["plan"].is_file():
            plan = signoff.read(paths["plan"])
            for spec in plan.get("outcomes") or []:
                if not isinstance(spec, dict) or not spec.get("id"):
                    continue
                row_id = spec["id"]
                if row_id in info["rows"]:
                    continue
                row_author = signoff._registered_plan_author(plan, row_id, spec.get("parent")) or ""
                pending_rows[row_id] = {
                    "spec": spec,
                    "author": row_author,
                    "published": False,
                }
    else:
        raise ValueError("inspect 需要 --board-bot 或 --html")
    if author:
        info["rows"] = {k: v for k, v in info["rows"].items() if signoff.same_agent(v["author"], author)}
        pending_rows = {k: v for k, v in pending_rows.items() if signoff.same_agent(v["author"], author)}
    if pending_rows or board_bot:
        info["pending_rows"] = pending_rows
    return info


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_close = sub.add_parser("close", help="作者闭环业务行：从业务栏彻底移除并落位项目时间线节点（支持本机/跨机）")
    p_close.add_argument("--board-bot", default="tb26-baseball")
    p_close.add_argument("--board-url", default=DEFAULT_BOARD_URL)
    p_close.add_argument("--row", required=True, help="待闭环业务行 ID")
    p_close.add_argument("--author", help="行作者（默认当前 FEISHU_BRIDGE_SESSION）")
    p_close.add_argument("--spec", type=Path, help="完整闭环请求 JSON 文件")
    p_close.add_argument("--track", help="项目时间线轨名，如 'TC101S · 三脚架'")
    p_close.add_argument("--date", help="落位日期 YYYY-MM-DD")
    p_close.add_argument("--kind", choices=["file", "meeting"], default="meeting")
    p_close.add_argument("--title", help="时间线节点标题")
    p_close.add_argument("--node-id", help="时间线节点 ID（默认 close-<row>）")
    p_close.add_argument("--deliverable", help="完成交付物描述（必须体现在时间线节点中）")
    p_close.add_argument("--counterparty", help="对齐对象/收件人（必须体现在时间线节点中）")
    p_close.add_argument("--source", help="可追溯原件或飞书原消息 HTTPS 链接")
    p_close.add_argument("--edition", help="kind=file 时的版本标签")
    p_close.add_argument("--background", help="kind=meeting 时的背景")
    p_close.add_argument("--question", help="kind=meeting 时的对齐问题")
    p_close.add_argument("--respondent", help="kind=meeting 时的答复/对齐对象（默认同 --counterparty）")
    p_close.add_argument("--result", help="kind=meeting 时的结论（默认同 --deliverable）")
    p_close.add_argument("--remote", action="store_true", help="强制走跨机飞书签收信封发往工作台主号")
    p_close.add_argument("--local", action="store_true", help="强制走本机发布锁直写")

    p_upd = sub.add_parser("update", help="作者原位更新自己负责的业务行（支持本机/跨机）")
    p_upd.add_argument("--board-bot", default="tb26-baseball")
    p_upd.add_argument("--board-url", default=DEFAULT_BOARD_URL)
    p_upd.add_argument("--patch", type=Path, required=True, help="含 before/after 的 JSON 补丁文件")
    p_upd.add_argument("--author", help="行作者（默认当前 FEISHU_BRIDGE_SESSION）")
    p_upd.add_argument("--remote", action="store_true")
    p_upd.add_argument("--local", action="store_true")

    p_drop = sub.add_parser("drop", help="按主人明确指令作废剔除误建子项（不留业务栏、不入时间线）")
    p_drop.add_argument("--board-bot", default="tb26-baseball")
    p_drop.add_argument("--row", required=True)
    p_drop.add_argument("--owner-directive-mid", required=True, help="主人明确要求作废的原消息 om_*")
    p_drop.add_argument("--reason", required=True, help="作废剔除原因")
    p_drop.add_argument("--skip-owner-api-check", action="store_true", help="跳过在线回读主人原消息（仅测试用）")

    p_confirm = sub.add_parser("confirm", help="作者线上/双端版本回读签收（支持本机/跨机）")
    p_confirm.add_argument("--board-bot", default="tb26-baseball")
    p_confirm.add_argument("--board-url", default=DEFAULT_BOARD_URL)
    p_confirm.add_argument("--row", required=True)
    p_confirm.add_argument("--release", required=True)
    p_confirm.add_argument("--version", required=True)
    p_confirm.add_argument("--author", help="行作者（默认当前 FEISHU_BRIDGE_SESSION）")
    p_confirm.add_argument("--remote", action="store_true")
    p_confirm.add_argument("--local", action="store_true")
    p_confirm.add_argument("--online-only", action="store_true")

    p_apply = sub.add_parser("apply-remote", help="工作台主号核验远端作者飞书原信并落盘（可选触发线上发布）")
    p_apply.add_argument("--board-bot", default="tb26-baseball")
    p_apply.add_argument("--mid", required=True, help="远端作者发来的签收原消息 om_*")
    p_apply.add_argument("--online-only", action="store_true")
    p_apply.add_argument("--publish", action="store_true", help="落盘后立即运行 refresh-board.py 发布线上并刷新本地镜像")

    p_cfr = sub.add_parser("close-from-receipt", help="凭作者已发送并经飞书服务端核验的回执原消息直接闭环离栏")
    p_cfr.add_argument("--board-bot", default="tb26-baseball")
    p_cfr.add_argument("--row", required=True)
    p_cfr.add_argument("--receipt-mid", required=True, help="原行作者发来的飞书回执消息 om_*")
    p_cfr.add_argument("--spec", type=Path, help="闭环载荷 JSON 文件")
    p_cfr.add_argument("--track")
    p_cfr.add_argument("--date")
    p_cfr.add_argument("--kind", choices=["file", "meeting"], default="file")
    p_cfr.add_argument("--title")
    p_cfr.add_argument("--node-id")
    p_cfr.add_argument("--deliverable")
    p_cfr.add_argument("--counterparty")
    p_cfr.add_argument("--source")
    p_cfr.add_argument("--edition")
    p_cfr.add_argument("--background")
    p_cfr.add_argument("--question")
    p_cfr.add_argument("--respondent")
    p_cfr.add_argument("--result")

    p_insp = sub.add_parser("inspect", help="查看工作台当前在栏行、已闭环、已作废与项目时间线轨")
    p_insp.add_argument("--board-bot", default="tb26-baseball")
    p_insp.add_argument("--html", type=Path)
    p_insp.add_argument("--author")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "inspect":
            out = inspect_board(board_bot=args.board_bot, html_path=args.html, author=args.author)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "close":
            payload = _close_payload_from_args(args)
            author = args.author or os.environ.get("FEISHU_BRIDGE_SESSION") or ""
            if _is_local_board(args.board_bot, args.remote, args.local):
                paths = _board_paths(args.board_bot)
                with injection_lock(paths["run_dir"], "publish", "original-private-board", timeout=900):
                    entry = signoff.close_row(paths["plan"], payload, make_board_renderer(args.board_bot))
                print(json.dumps({"ok": True, "mode": "local", "op": "close", "closed": entry}, ensure_ascii=False))
                return 0
            env = build_envelope(
                "close",
                board_bot=args.board_bot,
                board_url=args.board_url,
                row=args.row,
                author=author,
                payload=payload,
            )
            res = send_remote_envelope(env, sender_bot=author)
            print(json.dumps(res, ensure_ascii=False))
            return 0

        if args.cmd == "update":
            patch = json.loads(args.patch.read_text(encoding="utf-8-sig"))
            row = patch["before"]["id"]
            author = args.author or os.environ.get("FEISHU_BRIDGE_SESSION") or ""
            if _is_local_board(args.board_bot, args.remote, args.local):
                paths = _board_paths(args.board_bot)
                with injection_lock(paths["run_dir"], "publish", "original-private-board", timeout=900):
                    signoff.write_row(paths["plan"], patch, make_board_renderer(args.board_bot))
                print(json.dumps({"ok": True, "mode": "local", "op": "update", "row": row}, ensure_ascii=False))
                return 0
            env = build_envelope(
                "update",
                board_bot=args.board_bot,
                board_url=args.board_url,
                row=row,
                author=author,
                payload=patch,
            )
            res = send_remote_envelope(env, sender_bot=author)
            print(json.dumps(res, ensure_ascii=False))
            return 0

        if args.cmd == "drop":
            paths = _board_paths(args.board_bot)
            verifier = None if args.skip_owner_api_check else verify_owner_directive_message
            request = {
                "id": args.row,
                "owner_directive_mid": args.owner_directive_mid,
                "reason": args.reason,
            }
            with injection_lock(paths["run_dir"], "publish", "original-private-board", timeout=900):
                entry = signoff.drop_row(
                    paths["plan"], request, make_board_renderer(args.board_bot), verify_owner_message=verifier
                )
            print(json.dumps({"ok": True, "mode": "local", "op": "drop", "dropped": entry}, ensure_ascii=False))
            return 0

        if args.cmd == "confirm":
            author = args.author or os.environ.get("FEISHU_BRIDGE_SESSION") or ""
            if _is_local_board(args.board_bot, args.remote, args.local):
                paths = _board_paths(args.board_bot)
                plan = signoff.read(paths["plan"])
                frozen = signoff.release_plan(plan, args.version)
                signoff.Board(frozen, verifying_release=args.release).released(
                    args.release, args.version, sign=args.row, require_local=not args.online_only
                )
                print(json.dumps({"ok": True, "mode": "local", "op": "confirm", "row": args.row,
                                  "release": args.release, "version": args.version}, ensure_ascii=False))
                return 0
            env = build_envelope(
                "confirm",
                board_bot=args.board_bot,
                board_url=args.board_url,
                row=args.row,
                author=author,
                payload={"release": args.release, "version": args.version},
            )
            res = send_remote_envelope(env, sender_bot=author)
            print(json.dumps(res, ensure_ascii=False))
            return 0

        if args.cmd == "close-from-receipt":
            payload = _close_payload_from_args(args)
            paths = _board_paths(args.board_bot)
            with injection_lock(paths["run_dir"], "publish", "original-private-board", timeout=900):
                entry = close_from_receipt(
                    args.board_bot,
                    args.receipt_mid,
                    payload,
                    paths["plan"],
                    make_board_renderer(args.board_bot),
                )
            print(json.dumps({"ok": True, "mode": "receipt", "op": "close", "receipt_mid": args.receipt_mid, "closed": entry}, ensure_ascii=False))
            return 0

        if args.cmd == "apply-remote":
            paths = _board_paths(args.board_bot)
            if not signoff.same_agent(os.environ.get("FEISHU_BRIDGE_SESSION"), args.board_bot):
                raise PermissionError("apply-remote 须由工作台登记主号执行：" + args.board_bot)
            with injection_lock(paths["run_dir"], "publish", "original-private-board", timeout=900):
                res = apply_remote_envelope(
                    args.board_bot,
                    args.mid,
                    paths["plan"],
                    make_board_renderer(args.board_bot),
                    require_local=not args.online_only,
                )
            if args.publish and paths["refresh_board"].is_file():
                subprocess.run([sys.executable, "-X", "utf8", str(paths["refresh_board"])], check=True)
                res["published"] = True
            print(json.dumps(res, ensure_ascii=False))
            return 0
    except (OSError, ValueError, KeyError, TypeError, PermissionError, subprocess.CalledProcessError) as exc:
        print(f"工作台作者同步未通过：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
