"""Resolve and check the single registered deliverable of each workbench row."""
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
import proactive_draft_navigation as draft_navigation
from proactive_taste import artifact_links, check_message, check_pair_row


PRIVATE_ROUNDS = Path(__file__).resolve().parent / "_state" / "proactive"


def check_authored_drafts(plan):
    """Prevent a stale board register from publishing after the original author revised a draft."""
    from proactive_contacts import receipt_path
    from purchase_terms import check_prd, registration, signed_batch, signed_drafts, validate_draft
    for parent in plan.get("message_policies", {}):
        rule = registration(plan.get("dispatch_bot"), parent)
        if rule and parent in plan.get("receipts", {}) and parent not in plan.get("draft_sources", {}):
            raise ValueError("采购发布须登记采购作者原稿")
    for parent, path in plan.get("draft_sources", {}).items():
        bot = plan["dispatch_bot"]
        rule = registration(bot, parent)
        receipt = plan.get("receipts", {}).get(parent, {})
        if rule and signed_batch(rule, receipt):
            originals = list(signed_drafts(bot, rule).values())
            for draft in originals:
                signed = [r for r in receipt.get("results", []) if r.get("recipient") == draft["to"]]
                if len(signed) != 1 or signed[0].get("text") != draft["text"]:
                    raise ValueError("历史采购文本与作者签收稿不符")
                expected_media = [(m["url"], m["sha256"]) for m in draft.get("inline_gifs", [])]
                if ([(m["href"], m["sha256"]) for m in signed[0].get("inline_media", [])] != expected_media
                        or [m["sha256"] for m in signed[0].get("media", [])] != rule["recipients"][draft["to"]]["attachment_hashes"]):
                    raise ValueError("历史采购配图与作者签收稿不符")
        else:
            originals = json.loads(receipt_path(bot, path).read_text("utf-8-sig"))["drafts"]
            if rule:
                if receipt.get("agent") != rule["author"] or not receipt.get("source"):
                    raise ValueError("新批次缺少采购作者的原始回执")
                previous = signed_drafts(bot, rule)
                if {d["to"] for d in originals} != set(rule["recipients"]):
                    raise ValueError("本批须逐人登记两份采购原稿")
                for draft in originals:
                    who = draft["to"]
                    media = validate_draft(draft, rule["recipients"][who], previous[who])
                    rows = [r for r in receipt.get("results", []) if r.get("recipient") == who]
                    if len(rows) != 1 or rows[0].get("text") != draft["text"]:
                        raise ValueError("采购来源与作者签收文本不符")
                    if [m["sha256"] for m in rows[0].get("media", [])] != rule["recipients"][who].get("attachment_hashes", []):
                        raise ValueError("采购签收照片与作者原件不符")
                    if sorted((m["href"], m["sha256"]) for m in rows[0].get("inline_media", [])) != sorted((m["url"], m["sha256"]) for m in media):
                        raise ValueError("发布登记的图片与作者本版不符")
                    if media:
                        manifest = plan.get("purchase_prd", {}).get(parent)
                        if not manifest:
                            raise ValueError("新包稿发布缺少对应 PRD 图块回读清单")
                        check_prd(receipt_path(bot, manifest), rule["recipients"][who], media, previous[who])
        expected = {s["recipient"]:s["text_sha256"] for s in plan["outcomes"]
                    if s["parent"]==parent and s.get("recipient")}
        retired_recipients = {
            c.get("recipient") for c in [*plan.get("closed_outcomes", []), *plan.get("dropped_outcomes", [])]
            if c.get("parent") == parent and c.get("recipient")
        }
        actual = {d["to"]:hashlib.sha256(d["text"].encode()).hexdigest() for d in originals
                  if d["to"] not in retired_recipients}
        if actual != expected:
            raise ValueError("本地和在线工作台须更新至原作者交付的当前采购全文")


def check_review_receipts(plan):
    from proactive_contacts import receipt_path
    registrations = plan.get("review_receipts", {})
    rows = {row["id"]: row for row in plan["outcomes"] if row.get("review_message")}
    from purchase_terms import registration, signed_batch
    for key, row in rows.items():
        rule = registration(plan.get("dispatch_bot"), row.get("parent"))
        if rule and not signed_batch(rule, plan.get("receipts", {}).get(row.get("parent"))) and key not in registrations:
            raise ValueError("该采购版本缺少实际审核人的原私聊回执")
    for key, relative in registrations.items():
        if key not in rows:
            raise ValueError("送审凭据缺少对应的成果行：" + key)
        row = rows[key]
        review = row["review_message"]
        bot = plan["dispatch_bot"]
        proof = json.loads(receipt_path(bot, relative).read_text("utf-8-sig"))
        if (proof.get("verified") is not True or proof.get("stage") != "review"
                or proof.get("profile") != bot or proof.get("recipient") != row["recipient"]
                or proof.get("delivered_to") != review["reviewer"] or proof.get("message_id") != review["mid"]
                or proof.get("message_app_link") != review["url"]):
            raise ValueError("审阅链接与原私聊验收回执不符：" + key)
        if proof.get("msg_type") == "text":
            if proof.get("content_sha256") != row["text_sha256"]:
                raise ValueError("送审正文与拟发全文不符：" + key)
        elif (proof.get("msg_type") != "interactive" or not review.get("source_mid")
              or proof.get("source_mid") != review["source_mid"]):
            raise ValueError("送审卡片与登记的原生卡片不符：" + key)
        else:
            rule = registration(bot, row.get("parent"))
            if (rule and not signed_batch(rule, plan.get("receipts", {}).get(row.get("parent")))
                    and proof.get("draft_sha256") != row["text_sha256"]):
                raise ValueError("原生卡送审回执属于不同版本的采购正文")


def check_approval_receipts(plan):
    approvals = [row for row in plan["outcomes"] if row["kind"] == "approval" and not row.get("empty")
                 and not draft_navigation.navigation(row)]
    if not approvals:
        return
    bot = plan.get("dispatch_bot", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", bot):
        raise ValueError("审批验收缺少登记主号")
    folder = (PRIVATE_ROUNDS / bot / "runs").resolve()
    for row in approvals:
        relative = (plan.get("approval_receipts") or {}).get(row["id"])
        if not relative:
            raise ValueError("审批缺少独立点验回执：" + row["name"])
        path = (folder / relative).resolve()
        if not path.is_relative_to(folder) or not path.is_file():
            raise ValueError("审批回执须存在于本主号私有记录中")
        expected = (row.get("approval_open") or {}).get("receipt_sha256")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("审批点验回执与发布登记不符：" + row["name"])
        proof=row.get("approval_open") or {}
        if proof.get("native_delivery") or proof.get("intent")=="view_instance":
            from approval_draft_check import check_delivery
            evidence=json.loads(path.read_bytes())
            checked=check_delivery(evidence)
            target=evidence["delivery"]["expected"]
            actual_row=evidence["delivery"]["journey"]["row"].removeprefix("#").removeprefix("business-")
            intent={"submit":"draft_review","current_task":"handle_instance","view":"view_instance"}.get(proof["action"])
            if (checked["intent"]!=intent or actual_row!=row["id"] or target["object_id"]!=row["approval_id"]
                    or target["href"]!=row["href"] or (proof.get("api_instance") and proof["api_instance"]!=target.get("api_instance"))):
                raise ValueError("审批目标、原生点验和工作台行不一致：" + row["name"])


def validate_approval(spec, target):
    """An approval outcome binds one row to the object seen after a real click."""
    if draft_navigation.navigation(spec):
        draft_navigation.validate_spec(spec)
        return
    proof = spec.get("approval_open")
    if not isinstance(proof, dict) or spec.get("draft_folder") is not None:
        raise ValueError("审批成果缺少从工作台一次点开该单的回执")
    object_id = spec.get("approval_id")
    kind = proof.get("kind")
    view_only=kind=="instance" and proof.get("intent")=="view_instance" and proof.get("action")=="view"
    if (not isinstance(object_id, str) or not re.fullmatch(r"[0-9]+", object_id)
            or proof.get("object_id") != object_id or proof.get("href") != spec["href"]
            or kind not in {"draft", "instance"}):
        raise ValueError("工作台链接、登记原单与实开对象不一致")
    if (type(proof.get("business_clicks")) is not int or proof["business_clicks"] != 1
            or type(proof.get("client_prompt")) is not bool
            or proof.get("origin") != "workbench" or proof.get("owner_match") is not True
            or proof.get("fields_match") is not True or not view_only and proof.get("action_visible") is not True
            or not re.fullmatch(r"[0-9a-f]{64}", proof.get("receipt_sha256", ""))):
        raise ValueError("缺少本人从工作台一次点开并看到原内容和操作的证据")
    if not datetime.fromisoformat(proof.get("verified_at", "")).tzinfo:
        raise ValueError("审批点验回执缺少含时区的时间")
    if kind == "draft" and (proof.get("attachments_match") is not True or proof.get("action") != "submit"):
        raise ValueError("草稿须回读已填字段、附件和提交按钮")
    if kind == "instance" and not view_only and proof.get("action") != "current_task":
        raise ValueError("实例须显示该单当前处理节点")
    if not spec.get("label", "").strip() or any(t in spec["label"] for t in ("草稿箱", " → ", "编辑")):
        raise ValueError("审批链接应使用具体单据名称")

    # Opaque native share URLs need the same live object readback as explicit IDs.
    if target.hostname == "applink.feishu.cn" and re.fullmatch(r"/[A-Za-z0-9]+", target.path):
        return
    if target.hostname == "applink.feishu.cn" and target.path == "/client/web_url/open":
        urls = parse_qs(target.query).get("url", [])
        if len(urls) == 1:
            target = urlsplit(urls[0])
    if target.scheme != "https" or target.username or target.password:
        raise ValueError("审批须使用已登记飞书入口")
    if target.hostname == "applink.feishu.cn" and target.path == "/client/mini_program/open":
        query = parse_qs(target.query)
        inner = urlsplit(query.get("path", [""])[0])
        if (kind == "instance" and inner.path in {"pages/detail/index", "pc/pages/in-process/index"}
                and len(parse_qs(inner.query).get("instanceId", []))==1
                and parse_qs(inner.query)["instanceId"][0] in {object_id,proof.get("api_instance")}):
            return
    route = urlsplit(target.fragment)
    if (kind == "draft" and target.hostname == "approval.feishu.cn" and route.path == "/create-instance"
            and parse_qs(route.query).get("draftId") == [object_id]):
        return
    raise ValueError("审批入口须定位已点验的具体草稿或实例")


def validate_spec(spec):
    kind = spec["kind"]
    if draft_navigation.navigation(spec) and (kind != "approval" or spec.get("empty")):
        raise ValueError("草稿箱导航须在原审批行绑定费用报销表")
    if kind not in {"file", "message", "approval"}:
        raise ValueError("成果只能登记为消息、文件或审批")
    forms = [key for key in ("href", "pair", "recipient") if key in spec]
    if "draft_folder" in spec:
        raise ValueError("草稿箱入口不能作为审批成果")
    if kind == "approval" and not spec.get("empty") and forms != ["href"]:
        raise ValueError("审批成果须为指向该单的一个链接")
    if spec.get("empty"):
        if forms:
            raise ValueError("空结果不应登记入口")
        return
    if len(forms) != 1:
        raise ValueError("每行只准登记一个交付对象")
    if "media_receipt" in spec:
        assets = spec.get("attachments") or []
        if (kind != "message" or "href" not in spec or not assets
                or not re.fullmatch(r"om_[a-z0-9]+",spec["media_receipt"])
                or len({a["sha256"] for a in assets}) != len(assets)):
            raise ValueError("同一业务的动图须附在原作者自验消息上")
    if "recipient" in spec and (kind != "message" or not re.fullmatch(r"[0-9a-f]{64}", spec.get("text_sha256", ""))):
        raise ValueError("消息草稿缺收件身份或原文指纹")
    review = spec.get("review_message")
    if review:
        if ("recipient" not in spec or not re.fullmatch(r"om_[a-z0-9]+", review.get("mid", ""))
                or not review.get("reviewer")):
            raise ValueError("送审回执须定位该份消息的原私聊")
        from proactive_message_review import message_location
        message_location(review.get("url", ""))
    if "pair" in spec and (kind != "file" or spec["pair"] is not True):
        raise ValueError("只有同版文件可登记双入口")
    if "href" in spec:
        target = urlsplit(spec["href"])
        if not target.path or target.scheme and target.scheme != "https" or target.username or target.password:
            raise ValueError("成果入口无效")
        if kind == "approval":
            validate_approval(spec, target)
        if kind == "message":
            from proactive_message_review import message_location
            message_location(spec["href"])
        if kind == "file" and target.hostname in {"applink.feishu.cn", "approval.feishu.cn"}:
            raise ValueError("消息或审批入口不能登记为文件")


def batch_authors(plan):
    from proactive_business_contract import check_publication_batch
    # A continuing business can receive an artifact from a different original
    # assignment. Display that artifact's signed author on the outcome row.
    authors = {}
    for task_id, task in (check_publication_batch(plan) or {}).items():
        for row_id in plan["publication_batch"].get("rows", {}).get(task_id, [task_id]):
            if row_id in authors and authors[row_id] != task["peer"]:
                raise ValueError("同一成果行有不同的原单作者：" + row_id)
            authors[row_id] = task["peer"]
    # A later independent batch can still link an earlier author's signed
    # native receipt. Retain its attribution while that exact link remains.
    credits=plan.get("native_result_authors",{})
    if credits:
        from proactive_followup import Followup
        tasks=Followup(plan["dispatch_bot"]).read()["tasks"]
        for spec in plan["outcomes"]:
            row_id=spec["id"]
            ref=credits.get(row_id)
            if row_id in authors or not ref or spec.get("href")!=ref["href"]:
                continue
            task=tasks.get(ref["task"],{})
            if (spec["kind"]!="message" or not task.get("closed")
                    or task.get("preview")!=ref["href"] or task.get("acceptance_receipt")!=ref["mid"]):
                raise ValueError("原作者的签收记录与当前业务原消息不符：" + row_id)
            authors[row_id]=task["peer"]
    return authors


NODE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
ISO_DATE_RE = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])")
MID_RE = re.compile(r"om_[A-Za-z0-9]+")


def _nonempty_str(value, *, min_len=1, max_len=240):
    return isinstance(value, str) and min_len <= len(value.strip()) <= max_len


def _require_iso_timestamp(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}缺少含时区的时间")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label}时间格式无效") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label}缺少时区信息")


def _has_timeline_link(node):
    for key in ("source", "url", "preview_url"):
        val = str(node.get(key) or "").strip()
        if val.startswith(("https://", "http://")):
            return True
    for item in node.get("links") or []:
        if isinstance(item, dict) and str(item.get("url") or "").strip():
            return True
    return False


def validate_timeline_node_spec(node, row_id):
    if not isinstance(node, dict):
        raise ValueError("已闭环业务缺少项目时间线节点定义：" + row_id)
    node_id = node.get("id")
    if not isinstance(node_id, str) or not NODE_ID_RE.fullmatch(node_id):
        raise ValueError("已闭环时间线节点缺少有效编号：" + row_id)
    if not _nonempty_str(node.get("track"), min_len=2, max_len=120):
        raise ValueError("已闭环时间线节点缺少对应项目轨：" + row_id)
    date_val = str(node.get("date") or node.get("at") or "")[:10]
    if not ISO_DATE_RE.fullmatch(date_val):
        raise ValueError("已闭环时间线节点缺少有效日期（YYYY-MM-DD）：" + row_id)
    if not _nonempty_str(node.get("title") or node.get("topic"), min_len=2, max_len=160):
        raise ValueError("已闭环时间线节点缺少标题：" + row_id)
    kind = node.get("kind")
    if kind == "file":
        if not _nonempty_str(node.get("edition"), min_len=1, max_len=80):
            raise ValueError("已闭环文件时间线节点缺少版本标识：" + row_id)
    elif kind == "meeting":
        for field in ("background", "question", "result"):
            if not _nonempty_str(node.get(field), min_len=2, max_len=400):
                raise ValueError(f"已闭环对齐时间线节点缺少 {field}：{row_id}")
        if not _nonempty_str(node.get("respondent") or node.get("person"), min_len=1, max_len=120):
            raise ValueError("已闭环对齐时间线节点缺少对齐对象（respondent/person）：" + row_id)
    else:
        raise ValueError("已闭环时间线节点类型须为 file 或 meeting：" + row_id)
    if not _has_timeline_link(node):
        raise ValueError("已闭环时间线节点缺少可追溯原件或来源链接：" + row_id)
    return node_id


def validate_closed_entry(entry):
    if not isinstance(entry, dict):
        raise ValueError("已闭环业务记录格式无效")
    row_id = entry.get("id")
    if not isinstance(row_id, str) or not NODE_ID_RE.fullmatch(row_id):
        raise ValueError("已闭环业务缺少有效行编号")
    if not _nonempty_str(entry.get("parent"), min_len=1, max_len=120):
        raise ValueError("已闭环业务缺少原所属业务：" + row_id)
    author = entry.get("author")
    if not isinstance(author, str) or not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", author):
        raise ValueError("已闭环业务缺少原行登记作者：" + row_id)
    _require_iso_timestamp(entry.get("closed_at"), f"已闭环业务 {row_id} ")
    if not _nonempty_str(entry.get("deliverable"), min_len=2, max_len=400):
        raise ValueError("已闭环业务缺少完成交付物说明：" + row_id)
    if not _nonempty_str(entry.get("counterparty"), min_len=1, max_len=160):
        raise ValueError("已闭环业务缺少对齐对象：" + row_id)
    validate_timeline_node_spec(entry.get("timeline_node"), row_id)
    return entry


def validate_dropped_entry(entry):
    if not isinstance(entry, dict):
        raise ValueError("作废剔除记录格式无效")
    row_id = entry.get("id")
    if not isinstance(row_id, str) or not NODE_ID_RE.fullmatch(row_id):
        raise ValueError("作废剔除项缺少有效行编号")
    if not _nonempty_str(entry.get("parent"), min_len=1, max_len=120):
        raise ValueError("作废剔除项缺少原所属业务：" + row_id)
    mid = entry.get("owner_directive_mid")
    if not isinstance(mid, str) or not MID_RE.fullmatch(mid):
        raise ValueError("作废剔除项缺少主人明确指令原消息编号：" + row_id)
    if not _nonempty_str(entry.get("reason"), min_len=2, max_len=400):
        raise ValueError("作废剔除项缺少作废原因：" + row_id)
    _require_iso_timestamp(entry.get("dropped_at"), f"作废剔除项 {row_id} ")
    if entry.get("timeline_node") is not None:
        raise ValueError("作废剔除项不得附带项目时间线节点：" + row_id)
    return entry


def timeline_entries_from_closed(plan):
    """Convert registered closed_outcomes into _project_timeline node records."""
    if not isinstance(plan, dict):
        return []
    result = []
    for entry in plan.get("closed_outcomes") or []:
        validate_closed_entry(entry)
        node = dict(entry["timeline_node"])
        node["closed_business_id"] = entry["id"]
        node["deliverable"] = entry["deliverable"]
        node["counterparty"] = entry["counterparty"]
        node.setdefault("author", entry["author"])
        result.append(node)
    return result


def validate_lifecycle(dom, plan=None):
    """Formal verification gate: closed rows MUST leave #business & land in #closed; dropped rows MUST vanish from both."""
    if not isinstance(dom, BeautifulSoup):
        dom = BeautifulSoup(dom, "html.parser")
    marker = dom.select_one("#workbench-outcomes")
    registry = json.loads(marker.get_text()) if marker else {}
    source = plan if plan is not None else registry
    closed_list = source.get("closed_outcomes") or []
    dropped_list = source.get("dropped_outcomes") or []
    if not isinstance(closed_list, list) or not isinstance(dropped_list, list):
        raise ValueError("闭环与作废清单必须为列表")

    active_spec_ids = {s["id"] for s in (source.get("outcomes") if plan is not None else registry.get("rows", []))}
    dom_business_ids = {tr.get("data-business-id") for tr in dom.select("#business tr[data-business-id]")}

    closed_ids = set()
    for entry in closed_list:
        validate_closed_entry(entry)
        row_id = entry["id"]
        if row_id in closed_ids:
            raise ValueError("已闭环业务重复登记：" + row_id)
        closed_ids.add(row_id)
        if row_id in active_spec_ids or row_id in dom_business_ids:
            raise ValueError("已闭环业务必须从业务栏彻底移除：" + row_id)
        node = entry["timeline_node"]
        track = node["track"]
        node_id = node["id"]
        track_rows = [r for r in dom.select("#closed .track-row[data-track]") if r.get("data-track") == track]
        if len(track_rows) != 1:
            raise ValueError(f"已闭环业务缺少对应的项目时间线轨：{row_id}（{track}）")
        matches = [n for n in track_rows[0].select(".timeline-node") if n.get("data-record-id") == node_id]
        if len(matches) != 1:
            raise ValueError(f"已闭环业务未在项目时间线对应轨落位节点：{row_id} -> {track}/{node_id}")
        rendered = matches[0]
        if rendered.get("data-closed-business-id") not in {None, row_id}:
            raise ValueError("时间线节点绑定的已闭环业务编号不符：" + row_id)
        if rendered.get("data-closed-business-id") != row_id:
            raise ValueError("已闭环时间线节点缺少业务归档锚点（data-closed-business-id）：" + row_id)
        if not rendered.select(".archive-links a[href]"):
            raise ValueError("已闭环时间线节点缺少可点击原件或来源链接：" + row_id)
        rendered_text = rendered.get_text(" ", strip=True)
        deliverable = entry["deliverable"].strip()
        counterparty = entry["counterparty"].strip()
        if deliverable not in rendered_text:
            raise ValueError(f"已闭环时间线节点缺少完成交付物：{row_id}")
        if counterparty not in rendered_text:
            raise ValueError(f"已闭环时间线节点缺少对齐对象：{row_id}")

    dropped_ids = set()
    timeline_nodes = dom.select("#closed .timeline-node")
    for entry in dropped_list:
        validate_dropped_entry(entry)
        row_id = entry["id"]
        if row_id in dropped_ids:
            raise ValueError("作废剔除项重复登记：" + row_id)
        if row_id in closed_ids:
            raise ValueError("同一业务不能同时标记为闭环与作废：" + row_id)
        dropped_ids.add(row_id)
        if row_id in active_spec_ids or row_id in dom_business_ids:
            raise ValueError("作废剔除项不得留在业务栏：" + row_id)
        for tnode in timeline_nodes:
            if (tnode.get("data-closed-business-id") == row_id
                    or tnode.get("data-record-id") == row_id
                    or tnode.get("id") == f"node-{row_id}"):
                raise ValueError("作废剔除项不得写入项目时间线：" + row_id)
    return closed_ids, dropped_ids


def _retired_parents(plan):
    closed = plan.get("closed_outcomes") or []
    dropped = plan.get("dropped_outcomes") or []
    return {e["parent"] for e in closed} | {e["parent"] for e in dropped}


def project(rows, plan):
    check_authored_drafts(plan)
    check_review_receipts(plan)
    check_approval_receipts(plan)
    source = {row["id"]: row for row in rows}
    specs = plan["outcomes"]
    closed_entries = plan.get("closed_outcomes") or []
    dropped_entries = plan.get("dropped_outcomes") or []
    for entry in closed_entries:
        validate_closed_entry(entry)
    for entry in dropped_entries:
        validate_dropped_entry(entry)
    active_ids = {s["id"] for s in specs}
    for entry in closed_entries:
        if entry["id"] in active_ids:
            raise ValueError("已闭环业务必须从业务栏彻底移除：" + entry["id"])
    for entry in dropped_entries:
        if entry["id"] in active_ids:
            raise ValueError("作废剔除项不得留在业务栏：" + entry["id"])
    active_parents = {s["parent"] for s in specs}
    retired_parents = _retired_parents(plan)
    if not active_parents.issubset(source) or not retired_parents.issubset(source) or (active_parents | retired_parents) != set(source):
        raise ValueError("所有登记业务都须指定唯一成果")
    output = []
    authors = batch_authors(plan)
    seen_ids = set()
    seen_objects = set()
    alias_owners = {alias: s["id"] for s in specs for alias in s.get("aliases", [])}
    for s in specs:
        key, parent, kind = s["id"], s["parent"], s["kind"]
        validate_spec(s)
        if key in seen_ids:
            raise ValueError("业务行重复")
        seen_ids.add(key)
        row = source[parent]
        data = {"id": key, "name": s["name"], "expected": s["expected"], "agent": authors.get(key,row["agent"]),
                "aliases": s.get("aliases", []), "results": [], "kind": kind,
                "legacy_task_anchor": key == parent and row.get("legacy_task_anchor", False)}
        if key == parent:
            previous = [a for a in row.get("aliases", []) if alias_owners.get(a, key) == key]
            data["aliases"] = list(dict.fromkeys([*data["aliases"], *previous]))
        if s.get("empty"):
            output.append(data)
            continue
        if "recipient" in s:
            recipient = s["recipient"]
            drafts = [r for r in row["results"] if r["type"] == "draft_message" and r["recipient"] == recipient]
            if kind != "message" or len(drafts) != 1:
                raise ValueError("每名收件人必须对应一份已登记草稿")
            check_message(drafts[0]["text"], plan["message_policies"][parent][recipient], recipient,
                          business=parent, receipt=plan.get("receipts", {}).get(parent))
            data.update(results=list(drafts), result_source=row["result_source"])
            data["media"] = drafts[0].get("media", [])
            if [{"sha256":m["sha256"],"label":m["label"]} for m in data["media"]] != s.get("attachments", []):
                raise ValueError("采购附件与原作者交付的图片不符")
            if [{k:m[k] for k in ("href","sha256","label","suffix") if k in m} for m in drafts[0].get("inline_media",[])] != s.get("inline_media",[]):
                raise ValueError("内联动图缺少对应的原作者材料")
            if s.get("review_message"):
                review = s["review_message"]
                data["results"].append({"type":"links","items":[{"label":"已送"+review["reviewer"]+"审核",
                                         "url":review["url"],"receipt":True}]})
            identity = (parent, recipient)
        elif s.get("pair"):
            if kind != "file" or "href" in s:
                raise ValueError("本地与在线必须对应同一份已登记文件")
            pair = plan["artifact_pairs"][parent]
            data.update(artifact_pair=pair, results=[{"type": "links", "items": artifact_links(pair)}])
            identity = pair["online"]
        else:
            href = s["href"]
            parts = urlsplit(href)
            if kind == "message" and not (parts.hostname == "applink.feishu.cn" and
                    ((parts.path == "/client/chat/open" and "position=" in parts.query)
                     or parts.path == "/client/message/link/open")):
                raise ValueError("已发消息须定位原聊的具体一条")

            if not parts.scheme and not re.fullmatch(r"[0-9a-f]{64}", s.get("source_sha256", "")):
                raise ValueError("本地文件入口缺少登记原件指纹")
            if "media_receipt" in s:
                receipt = plan.get("receipts",{}).get(parent,{})
                media = receipt.get("media",[])
                if (receipt.get("source") != s["media_receipt"] or receipt.get("message_url") != href
                        or receipt.get("agent") != data["agent"]
                        or [{"sha256":a["sha256"],"label":a["label"]} for a in media] != s["attachments"]
                        or any(Path(urlsplit(a["url"]).path).name != a["sha256"]+".gif" for a in media)):
                    raise ValueError("登记的动图与原作者验收消息不一致")
                data["media"] = media
            data["results"] = [{"type": "links", "items": [
                {"label": s["label"], "url": href, "receipt": kind == "message", "review_bundle": s.get("review_bundle", False)}]}]
            if draft_navigation.navigation(s):
                nav = s["approval_open"]
                data["results"][0]["drafts"] = nav["drafts"]
                keys = {("expense_draft", nav["definition"], name, saved)
                        for name, saved in draft_navigation.locators(nav["drafts"])}
                if seen_objects.intersection(keys):
                    raise ValueError("同一草稿重复登记")
                seen_objects.update(keys)
                output.append(data)
                continue
            identity = ("approval", s["approval_id"]) if kind == "approval" else href
        if identity in seen_objects:
            raise ValueError("同一成果重复登记")
        seen_objects.add(identity)
        output.append(data)
    return output


def validate(dom, plan):
    from proactive_business import checked_draft_source
    from proactive_business_contract import ordered_assignments
    if not isinstance(dom, BeautifulSoup):
        dom = BeautifulSoup(dom, "html.parser")
    sections = [s.get("id") for s in dom.select("main > section.major")]
    tables = dom.select("#business > .business-scroll > table.business")
    if sections != ["business", "closed"] or len(tables) != 1 or dom.select("section#approvals"):
        raise ValueError("审批必须并入业务主表")
    marker = dom.select_one("#workbench-outcomes")
    if not marker:
        raise ValueError("工作台缺少逐行业务成果登记")
    registry = json.loads(marker.get_text())
    specs = registry["rows"]
    signatures = json.loads(dom.select_one("#workbench-round-checks").get_text())
    if plan is not None:
        check_authored_drafts(plan)
        check_review_receipts(plan)
        expected_registry = {"url": plan["workbench_url"], "rows": plan["outcomes"]}
        if plan.get("closed_outcomes"):
            expected_registry["closed_outcomes"] = plan["closed_outcomes"]
        if plan.get("dropped_outcomes"):
            expected_registry["dropped_outcomes"] = plan["dropped_outcomes"]
        if plan.get("workbench_local_file"):
            expected_registry["local_file"] = plan["workbench_local_file"]
            if plan.get("show_both_entries"):
                expected_registry["show_both_entries"] = True
        if registry != expected_registry:
            raise ValueError("工作台登记与私有业务原单不符")
        check_approval_receipts(plan)
        _, owners = ordered_assignments(plan)
        authors = batch_authors(plan)
        active_parents = {s["parent"] for s in specs}
        retired_parents = _retired_parents(plan)
        if not active_parents.issubset(owners) or not retired_parents.issubset(owners) or (active_parents | retired_parents) != set(owners):
            raise ValueError("业务覆盖不全")
    validate_lifecycle(dom, plan)
    links = dom.select("main > a.board-cloud")
    hosted = dom.html.has_attr("data-hosted-workbench")
    local_entry = dom.select("main > details.board-local")
    if hosted and registry.get("local_file"):
        pointer = local_entry[0].select_one("code[data-workbench-path]") if len(local_entry) == 1 else None
        if registry.get("show_both_entries"):
            if len(links)!=1 or links[0].get("href")!=registry["url"] or links[0].get_text()!="云":
                raise ValueError("在线工作台右上须同时保留云端入口")
        elif links:
            raise ValueError("进入本地原件的导航与登记不符")
        if (not pointer or not Path(pointer.get_text()).is_absolute()
                or Path(pointer.get_text()).name != registry["local_file"]
                or local_entry[0].summary.get_text() != "本地" or not local_entry[0].select_one("button[data-copy-board]")):
            raise ValueError("在线工作台须提供已登记的本地原件路径及复制入口")
    elif local_entry or len(links) != 1 or links[0].get("href") != registry["url"]:
        raise ValueError("工作台自身链接与登记应用不符")
    rows = tables[0].select(":scope > tbody > tr")
    if (len(tables[0].select(":scope > thead > tr > th")) != 4 or len(rows) != len(specs)
            or len(signatures) != len(rows) or len({s["id"] for s in specs}) != len(rows)):
        raise ValueError("原表行列或业务覆盖不符")
    for index, (row, s, sig) in enumerate(zip(rows, specs, signatures), 1):
        key = s["id"]
        validate_spec(s)
        cells = row.find_all(["th","td"], recursive=False)
        if len(cells) != 4 or row.get("data-business-id") != key or sig["id"] != key:
            raise ValueError("行位置或业务不符：" + key)
        first, title, result, media = cells
        if (first.b.get_text() != str(index) or first.small.get_text() != sig["agent"]
                or (plan and sig["agent"] != authors.get(key, owners[s["parent"]])) or title.span.get_text() != s["name"]
                or title.select_one(".expected").get_text() != s["expected"]
                or row.select("video, iframe, object, form") or title.select("img,figure") or result.select("figure,img:not([data-draft-gif])")
                or any(not table.find_parent("blockquote", attrs={"data-draft-source": True}) for table in row.select("table"))
                or (not s.get("attachments") and (media.find() or media.get_text(strip=True)))):
            raise ValueError("序号、作者、业务或附件不符：" + key)
        attachment_links = []
        if s.get("attachments"):
            figures = media.select(":scope > figure")
            if (("recipient" not in s and "media_receipt" not in s) or len(figures) != len(s["attachments"])
                    or len(figures)!=len(media.find_all(recursive=False))):
                raise ValueError("附件须与该业务消息签收的原图逐一对应")
            for figure, attachment in zip(figures, s["attachments"]):
                photo = figure.select_one(":scope > a[href] > img[src]")
                label, sha = attachment["label"], attachment["sha256"]
                if photo and "media_receipt" in s and Path(urlsplit(photo["src"]).path).name != ("img-" if hosted else "")+sha+".gif":
                    raise ValueError("设计动图与已签收的 GIF 原件不一致")
                if (not photo or not re.fullmatch(r"[0-9a-f]{64}", sha) or photo.get("data-sha256") != sha
                        or photo["src"] != photo.parent["href"] or photo.get("alt") != label
                        or figure.get_text(strip=True) != label or (hosted and not photo["src"].startswith("assets/img-"+sha+"."))):
                    raise ValueError("采购附件指纹、标题或原图入口不符")
                attachment_links.append(photo.parent)
        if row.select("a") != result.select("a[href]")+attachment_links:
            raise ValueError("成果栏以外不得夹带链接：" + key)
        if s.get("empty"):
            if result.find() or result.get_text(strip=True):
                raise ValueError("尚无成果必须留白")
        elif s.get("pair"):
            pair = plan["artifact_pairs"][s["parent"]] if plan else sig["artifact_pair"]
            check_pair_row(row, key, pair)
        elif "recipient" in s:
            drafts = result.select(":scope > details.draft-message")
            review = s.get("review_message")
            proof = result.select(":scope > .result-links > a[href]")
            if review and (len(proof) != 1 or proof[0]["href"] != review["url"]
                           or proof[0].get_text() != "已送"+review["reviewer"]+"审核"):
                raise ValueError("送审结果与原私聊回执不符")
            if (len(drafts) != 1 or len(result.find_all(recursive=False)) != 1+bool(review) or not drafts[0].blockquote
                    or (proof and not review) or result.select("a") != drafts[0].blockquote.select("a[href]")+proof):
                raise ValueError("一行只能交一份消息草稿")
            who, body = drafts[0].summary.get_text(), checked_draft_source(drafts[0].blockquote,s.get("inline_media",[]),hosted)
            caption = proof[0].get_text() if review else ""
            if (who != "拟发给 " + s["recipient"] or result.get_text(strip=True) != who + drafts[0].blockquote.get_text(strip=True)+caption
                    or hashlib.sha256(body.encode()).hexdigest() != s["text_sha256"]):
                raise ValueError("草稿正文或收件人不符：" + key)
            if plan:
                check_message(body, plan["message_policies"][s["parent"]][s["recipient"]], s["recipient"],
                              business=s["parent"], receipt=plan.get("receipts", {}).get(s["parent"]))
        else:
            anchors = result.select(":scope > .result-links > a[href]")
            target = s["href"]
            if hosted and "source_sha256" in s:
                fragment = urlsplit(target).fragment
                target = "assets/doc-" + s["source_sha256"] + ".html" + ("#" + fragment if fragment else "")
            expected_text = s["label"]
            if draft_navigation.navigation(s):
                drafts = s["approval_open"]["drafts"]
                labels = [draft_navigation.caption(draft) for draft in drafts]
                actual = result.select(":scope > ul.draft-locators > li")
                if [item.get_text(strip=True) for item in actual] != labels:
                    raise ValueError("草稿箱实显名称和保存时间须逐份列在原行")
                expected_text += "".join(labels)
            if (len(anchors) != 1 or len(result.select("a")) != 1 or anchors[0]["href"] != target
                    or result.get_text(strip=True) != expected_text or anchors[0].get_text() != s["label"]):
                raise ValueError("该行须且仅须一个指定原件：" + key)
