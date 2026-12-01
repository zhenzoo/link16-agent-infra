"""Comment preservation and mention-safe migration for native Docx edits."""
import json
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from doc_structure import DocStructureError


def _tree(doc):
    try:
        return ET.fromstring("<document>" + doc["content"] + "</document>")
    except (ET.ParseError, KeyError, TypeError) as exc:
        raise DocStructureError("正文XML不完整，无法确定评论选区") from exc


def _pages(run, args, bot, keys):
    rows, seen, cursor = [], set(), None
    while True:
        command = args + (["--page-token", cursor] if cursor else [])
        result = run(command, profile=bot, timeout=240)
        try:
            payload = json.loads(result.stdout or result.stderr)
            if result.returncode or payload.get("ok") is not True:
                raise ValueError(str(payload.get("error", "CLI failed")))
            data = payload["data"]
            batch = next((data[k] for k in keys if isinstance(data.get(k), list)), None)
            if batch is None or not isinstance(data.get("has_more"), bool):
                raise ValueError("missing rows or pagination status")
        except (ValueError, KeyError, TypeError) as exc:
            raise DocStructureError(f"评论读取不完整，禁止写入：{exc}") from exc
        rows.extend(batch)
        if not data["has_more"]:
            return rows
        cursor = data.get("page_token") or data.get("next_page_token")
        if not cursor or cursor in seen:
            raise DocStructureError("评论分页游标缺失或重复")
        seen.add(cursor)


def read_comments(run, url, bot):
    rows = _pages(run, ["drive", "+list-comments", "--url", url,
                       "--solved-status", "all", "--need-relation",
                       "--page-size", "100", "--as", "bot"], bot, ("items", "comments"))
    ids = set()
    for row in rows:
        if not isinstance(row, dict):
            raise DocStructureError("评论读取返回非记录，禁止写入")
        cid = row.get("comment_id")
        if not cid or cid in ids:
            raise DocStructureError("评论ID缺失或重复")
        ids.add(cid)
        replies = row.get("reply_list") or {}
        # A missing completion flag is not evidence that the embedded reply list is complete.
        if row.get("has_more", replies.get("has_more")) is not False:
            row["reply_list"] = {"replies": _pages(run, [
                "drive", "+list-replies", "--url", url, "--comment-id", cid,
                "--page-size", "100", "--as", "bot"], bot, ("items", "replies"))}
            row["has_more"] = False
        if not isinstance(row.get("reply_list", {}).get("replies"), list):
            raise DocStructureError(f"评论{cid}缺完整回复")
    return rows


def comment_aliases(doc):
    aliases = {}
    for key, value in (doc.get("reference_map", {}).get("comments") or {}).items():
        try:
            element = ET.fromstring(value["data"])
            aliases[key] = element.attrib["comment-id"]
        except (KeyError, TypeError, ET.ParseError) as exc:
            raise DocStructureError(f"评论引用{key}无法解析") from exc
    return aliases


def selections(doc):
    """Resolve transient c1 aliases to actual comment IDs and exact selected text."""
    aliases = comment_aliases(doc)
    found = {}

    def walk(node, block=None):
        block = node.get("id", block)
        for ref in node.get("comment-refs", "").replace(",", " ").split():
            if ref not in aliases or not block:
                raise DocStructureError(f"评论引用{ref}缺真实ID或原文位置")
            found.setdefault(aliases[ref], []).append([block, "".join(node.itertext())])
        for child in node:
            walk(child, block)
    walk(_tree(doc))
    return found


def _relation_blocks(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise DocStructureError("评论关联不是有效JSON") from exc
    found = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("blockID", "block_id") and isinstance(item, str):
                found.add(item)
            elif isinstance(item, (dict, list)):
                found.update(_relation_blocks(item))
    elif isinstance(value, list):
        for item in value:
            found.update(_relation_blocks(item))
    return found


def _resolved_selection_blocks(doc, cid, selection, anchors):
    """Resolve a range only when XML endpoints agree with the relation anchor."""
    selected_ids = list(dict.fromkeys(part[0] for part in selection))
    if set(selected_ids).issubset(set(anchors)):
        return anchors
    declarations = []
    for value in (doc.get("reference_map", {}).get("comments") or {}).values():
        element = ET.fromstring(value["data"])
        if element.get("comment-id") == cid:
            declarations.append(element)
    if len(declarations) != 1:
        raise DocStructureError(f"评论{cid}缺唯一范围声明")
    start = declarations[0].get("start-block-id")
    end = declarations[0].get("end-block-id")
    # The relation endpoint reports the beginning anchor for spanning comments.
    # Require XML range endpoints and preserve every selected block.
    if (not start or not end or not selected_ids
            or set(anchors) != {start}
            or selected_ids[0] != start or selected_ids[-1] != end):
        raise DocStructureError(f"评论{cid}的正文引用与关联位置不一致")
    order = [node.get("id") for node in _tree(doc).iter() if node.get("id")]
    if len(order) != len(set(order)) or start not in order or end not in order:
        raise DocStructureError(f"评论{cid}的选区块缺失或重复")
    positions = {bid: index for index, bid in enumerate(order)}
    if (positions[start] > positions[end]
            or any(bid not in positions or not positions[start] <= positions[bid] <= positions[end]
                   for bid in selected_ids)):
        raise DocStructureError(f"评论{cid}的选区超出声明范围")
    return sorted(set(anchors) | set(selected_ids))


def synced_comment(row):
    return row.get("parent_type") == "SYNCED_REFERENCE_BLOCK" and not row.get("relation")


def synced_evidence(doc, row, native, selection):
    """Bind a synced comment to both ends, and protect the entire source subtree."""
    cid, ref = row["comment_id"], row.get("parent_token")
    if not ref or ref != (row.get("extra") or {}).get("content_anchor_id"):
        raise DocStructureError(f"同步评论{cid}缺唯一引用块")
    native_ref = native.get(ref, {})
    link = native_ref.get("reference_synced") or {}
    src = link.get("source_block_id")
    if not src or link.get("source_document_id") != doc.get("document_id"):
        raise DocStructureError(f"同步评论{cid}缺同文档原块")
    tree = _tree(doc)
    nodes = {n.get("id"): n for n in tree.iter() if n.get("id")}
    source, reference = nodes.get(src), nodes.get(ref)
    if (source is None or source.tag != "synced-source" or reference is None
            or reference.tag != "synced_reference" or reference.get("src-block-id") != src
            or reference.get("src-token") != doc["document_id"]):
        raise DocStructureError(f"同步评论{cid}的原块与正文不一致")
    source_ids = {n.get("id") for n in source.iter() if n.get("id")}
    attached = {bid for bid, block in native.items() if cid in block.get("comment_ids", [])}
    if ref not in attached or not attached & source_ids or attached - source_ids - {ref}:
        raise DocStructureError(f"同步评论{cid}的两端挂载不完整")
    protected = source_ids | {bid for bid, n in nodes.items() if n.tag == "synced_reference"
                              and n.get("src-token") == doc["document_id"] and n.get("src-block-id") == src}
    if any(bid not in protected for bid, _ in selection):
        raise DocStructureError(f"同步评论{cid}选区越出原块")
    return sorted(protected), {"ref": ref, "source": src, "attached": sorted(attached),
                               "quote": row.get("quote"), "source_xml": ET.tostring(source, encoding="unicode")}


def snapshot(doc, rows, native=None):
    selected = selections(doc)
    records = {}
    for row in rows:
        cid = row.get("comment_id")
        if (not cid or cid in records or not row.get("user_id")
                or not isinstance(row.get("is_solved"), bool)
                or not isinstance(row.get("is_whole"), bool)):
            raise DocStructureError("评论身份/状态缺失或重复")
        relation = row.get("relation") or {}
        whole = row.get("is_whole") is True
        deleted = relation.get("content_deleted")
        embedded = synced_comment(row)
        if not whole and not isinstance(deleted, bool) and not embedded:
            raise DocStructureError(f"评论{cid}缺失关联状态")
        blocks = sorted(_relation_blocks(relation.get("relation", {})))
        selection = selected.get(cid, [])
        bound = None
        if embedded:
            try:
                blocks, bound = synced_evidence(doc, row, native or {}, selection)
            except DocStructureError:
                if not row["is_solved"]:
                    raise
                blocks = sorted({p[0] for p in selection})
        elif not whole and not deleted and not blocks and not row["is_solved"]:
            raise DocStructureError(f"评论{cid}尚有原文但无法定位；禁止猜测")
        if selection and not embedded:
            blocks = _resolved_selection_blocks(doc, cid, selection, blocks)
        replies = row.get("reply_list", {}).get("replies")
        if not isinstance(replies, list) or not replies:
            raise DocStructureError(f"评论{cid}缺正文/回复")
        reply_ids = set()
        for reply in replies:
            if (not isinstance(reply, dict) or not reply.get("reply_id") or not reply.get("user_id")
                    or not isinstance(reply.get("content"), dict) or reply["reply_id"] in reply_ids):
                raise DocStructureError(f"评论{cid}的回复身份/正文缺失或重复")
            reply_ids.add(reply["reply_id"])
        records[cid] = {
            "author": row["user_id"], "created": row.get("create_time"),
            "solved": row["is_solved"], "whole": whole, "deleted": deleted,
            "blocks": blocks, "selection": selection,
            "replies": [{k: r.get(k) for k in
                         ("reply_id", "user_id", "create_time", "content")} for r in replies],
        }
        if embedded and bound is not None:
            records[cid]["synced"] = bound
    if set(selected) - set(records):
        raise DocStructureError("正文引用的评论未全部读到")
    return records


def _active_inline(record):
    """Return True iff an inline comment is unresolved and still anchored to live text."""
    return not record.get("deleted") and not record.get("whole") and not record.get("solved")


def _solved_anchor_only_change(old, new, affected_blocks):
    """Allow anchor/detachment changes only for already-solved comments on edited blocks."""
    if not affected_blocks or not old.get("solved") or old.get("whole"):
        return False
    immutable = ("author", "created", "solved", "whole", "replies")
    if any(old.get(k) != new.get(k) for k in immutable):
        return False
    if old.get("deleted") is True and new.get("deleted") is not True:
        return False
    return bool(set(old.get("blocks") or ()) & affected_blocks)


def verify_comments(before, after, *, affected_blocks=None):
    if set(before) != set(after):
        raise DocStructureError("评论集合变化：缺失或新增；先检查实际文档，不自动补发")
    allowed = set(affected_blocks or ())
    changed = [
        cid for cid in before
        if before[cid] != after[cid]
        and not _solved_anchor_only_change(before[cid], after[cid], allowed)
    ]
    if changed:
        raise DocStructureError("评论内容/状态/原文关联变化：" + ", ".join(changed))
    return {"comments_verified": True, "comments_checked": len(before)}


def text_slots(root):
    """Yield text/tail slots with their owning block and inherited comment selection."""
    def walk(node, block=None, marked=False):
        block = node.get("id", block)
        marked = marked or bool(node.get("comment-refs"))
        if node.text:
            yield node, "text", block, marked
        for child in node:
            yield from walk(child, block, marked)
            if child.tail:
                yield child, "tail", block, marked
    yield from walk(root)


def _active_text_slots(root, active_aliases):
    """Yield text/tail slots marked only when an unresolved comment ref wraps the slot."""
    def walk(node, block=None, marked=False):
        block = node.get("id", block)
        refs = set(node.get("comment-refs", "").replace(",", " ").split())
        marked = marked or bool(refs & active_aliases)
        if node.text:
            yield node, "text", block, marked
        for child in node:
            yield from walk(child, block, marked)
            if child.tail:
                yield child, "tail", block, marked
    yield from walk(root)


def preflight(doc, records, body):
    root = _tree(doc)
    command = body["command"]
    protected = {bid for r in records.values() if _active_inline(r)
                 for bid in r["blocks"]}
    unknown_selections = {bid for r in records.values() if _active_inline(r)
                          for bid in r["blocks"] if bid not in {p[0] for p in r["selection"]}}
    affected = set()
    if command == "overwrite" and records:
        raise DocStructureError("整篇覆盖含评论文档被拒绝；使用edit-text或无评论块的局部补丁")
    if command == "str_replace":
        pattern = body["pattern"]
        aliases = comment_aliases(doc)
        active_aliases = {ref for ref, cid in aliases.items()
                          if cid not in records or _active_inline(records[cid])}
        slots = [s for s in _active_text_slots(root, active_aliases) if pattern in getattr(s[0], s[1])]
        if len(slots) != 1 or getattr(slots[0][0], slots[0][1]).count(pattern) != 1:
            raise DocStructureError("替换旧文须唯一且位于同一文字片段；跨格式/跨块匹配不猜测")
        _, _, bid, marked = slots[0]
        if marked or bid in unknown_selections or any(
            bid in r["blocks"] for r in records.values() if "synced" in r and _active_inline(r)
        ):
            raise DocStructureError(f"替换覆盖评论选区（块{bid}）；保留原句首尾也不保证评论语义，禁止自动重建评论")
        if bid:
            affected = {bid}
    elif command == "block_replace":
        ids = [x for x in str(body.get("block_id", "")).split(",") if x]
        if not ids:
            start, end = body.get("start_block_id"), body.get("end_block_id")
            matches = []
            for parent in root.iter():
                children = list(parent)
                indexes = {c.get("id"): i for i, c in enumerate(children) if c.get("id")}
                if start in indexes and end in indexes and indexes[start] <= indexes[end]:
                    matches = children[indexes[start]:indexes[end] + 1]
                    break
                # The XML exporter groups consecutive native bullet/numbered
                # blocks under anonymous list containers. These wrappers are
                # not Feishu parent blocks; an adjacent heading and a list item
                # can belong to the same native parent.
                if parent.tag not in ("document","doc","td","th","li","blockquote","callout"):
                    continue
                siblings = [child for node in children
                            for child in (list(node) if node.tag in ("ul","ol") and not node.get("id") else [node])]
                order = {child.get("id"): i for i,child in enumerate(siblings) if child.get("id")}
                if start in order and end in order and order[start] <= order[end]:
                    matches = siblings[order[start]:order[end]+1]
                    break
            if not matches:
                raise DocStructureError("替换范围必须是可定位、同父且正向的块")
        else:
            matches = [n for n in root.iter() if n.get("id") in ids]
            if len(matches) != len(ids):
                raise DocStructureError("替换块ID不存在或不唯一")
        affected = {n.get("id") for target in matches for n in target.iter() if n.get("id")}
        if affected & protected:
            raise DocStructureError("整块替换覆盖评论原文：" + ", ".join(sorted(affected & protected)))
    elif command == "block_insert_after":
        if not body.get("block_id") or not any(n.get("id") == body["block_id"] for n in root.iter()):
            raise DocStructureError("插入锚点不存在；重读后再定位")
    return {
        "comment_preflight": "passed",
        "protected_blocks": sorted(protected),
        "affected_blocks": sorted(affected),
    }


def text_patch(doc, change):
    """Compile a plain single-run edit; preserve rich nodes and minimize replacement."""
    from html import escape
    root = _tree(doc)
    old, new = change.get("old"), change.get("new")
    bid = change.get("block_id")
    if not bid or not isinstance(old, str) or not old or not isinstance(new, str) or old == new:
        raise DocStructureError("changes每项须有block_id、非空old、不同的new")
    if any(c in old + new for c in "\r\n"):
        raise DocStructureError("edit-text只改行内文字；多段结构修改使用write局部XML补丁")
    slots = [s for s in text_slots(root) if s[2] == bid and old in getattr(s[0], s[1])]
    if len(slots) != 1 or getattr(slots[0][0], slots[0][1]).count(old) != 1:
        raise DocStructureError(f"块{bid}中的old不唯一或跨格式片段")
    node, attr, _, _ = slots[0]
    parents = {child: parent for parent in root.iter() for child in parent}
    context = node if attr == "text" else parents[node]
    inline = []
    while context is not root and context.get("id") != bid:
        if context.tag not in ("b", "strong", "i", "em", "s", "del", "u", "code", "a", "span"):
            raise DocStructureError("文字位于资源或未知行内结构；使用经审阅的局部XML补丁")
        inline.append(context)
        context = parents[context]
    prefix = 0
    while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < min(len(old), len(new)) - prefix and old[-suffix-1] == new[-suffix-1]:
        suffix += 1
    pattern = old[prefix:len(old)-suffix if suffix else None]
    replacement = new[prefix:len(new)-suffix if suffix else None]
    # Pure insertion/deletion needs a nonempty context under the existing vendor API.
    if not pattern or not replacement:
        pattern, replacement = old, new
    if not replacement:
        raise DocStructureError("删除整段文字不属于edit-text；使用经审阅的结构补丁")
    matches = [s for s in text_slots(root) if pattern in getattr(s[0], s[1])]
    if len(matches) != 1 or getattr(matches[0][0], matches[0][1]).count(pattern) != 1:
        pattern, replacement = old, new
    matches = [s for s in text_slots(root) if pattern in getattr(s[0], s[1])]
    if len(matches) != 1 or getattr(matches[0][0], matches[0][1]).count(pattern) != 1:
        raise DocStructureError("旧文在全文不唯一；补充唯一上下文，不能批量猜匹配")
    setattr(node, attr, getattr(node, attr).replace(old, new, 1))
    expected = "".join(ET.tostring(n, encoding="unicode") for n in root)
    # The replacement declares the original inline style/link explicitly rather
    # than relying on the vendor to inherit formatting at the replaced range.
    replacement_xml = escape(replacement)
    for ancestor in inline:
        shell = ET.Element(ancestor.tag, dict(ancestor.attrib))
        shell.append(ET.fromstring("<span>" + replacement_xml + "</span>"))
        replacement_xml = ET.tostring(shell, encoding="unicode")
    return {"command": "str_replace", "format": "xml", "pattern": pattern,
            "content": "<span>" + replacement_xml + "</span>",
            "revision_id": doc["revision_id"], "expected_document": expected}


# ---------------------------------------------------------------------------
# Mention-safe comment migration (migrated copies ONLY; original comments stay
# untouched and native in-place preservation remains the first priority).
# ---------------------------------------------------------------------------

MAX_COMMENT_TEXT_RUNES = 10000
_URL_RE = re.compile(r"https?://[^\s<>\"'\]]+")
_BARE_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-/\\])[@＠](?!\s|[/@＠\\])([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9._-]{0,63})"
)
_FEISHU_DOC_HOSTS = (".feishu.cn", ".larkoffice.com", ".larksuite.com", ".feishu.net")


def _is_feishu_doc_url(url):
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    host = (urlparse(url).hostname or "").lower()
    return any(host.endswith(suffix) or host == suffix.lstrip(".") for suffix in _FEISHU_DOC_HOSTS)


def neutralize_mention_text(text, *, separator="/"):
    """Neutralize bare @Name mentions inside plain text without mangling emails/URLs.

    Examples (default separator='/'):
      - '@Alice 请看'      -> '@/Alice 请看'
      - '＠张三 确认'      -> '@/张三 确认'
      - 'a@example.com'   -> 'a@example.com' (unchanged)
      - 'https://x.com/@u'-> 'https://x.com/@u' (unchanged)
      - '@/Alice' / '/@Alice' / '@ Alice' -> unchanged (already neutralized)
    """
    if not isinstance(text, str) or not text:
        return ""
    if not separator or any(ch.isalnum() for ch in separator):
        raise DocStructureError("mention 降级分隔符须为非字母数字字符（默认 '/'）")
    urls = []

    def _stash_url(match):
        token = f"\x00URL{len(urls)}\x00"
        urls.append(match.group(0))
        return token

    masked = _URL_RE.sub(_stash_url, text)
    safe = _BARE_MENTION_RE.sub(lambda m: f"@{separator}{m.group(1)}", masked)
    for idx, original in enumerate(urls):
        safe = safe.replace(f"\x00URL{idx}\x00", original)
    return safe


def _count_bare_mentions(text):
    if not isinstance(text, str) or not text:
        return 0
    masked = _URL_RE.sub(" ", text)
    return len(_BARE_MENTION_RE.findall(masked))


def _resolve_mention_label(uid, explicit_name, user_names):
    uid_s = str(uid or "").strip()
    if uid_s and isinstance(user_names, dict) and user_names.get(uid_s):
        label = str(user_names[uid_s]).strip()
    elif explicit_name and str(explicit_name).strip():
        label = str(explicit_name).strip()
    elif uid_s:
        label = uid_s
    else:
        label = "原提及用户"
    label = label.lstrip("@＠/\\ ").strip()
    return label or "原提及用户"


def migration_names(path):
    """Accept the existing directory export or an explicit open_id-to-name map."""
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(data, dict) and all(isinstance(name, str) for name in data.values()):
        return data
    if not isinstance(data, list):
        raise DocStructureError("通讯录须为 open_id 到姓名的映射或带 open_id/name 的名单")
    names = {}
    for person in data:
        uid, name = person["open_id"], person["name"]
        if not uid or not isinstance(name, str) or not name.strip() or names.setdefault(uid, name) != name:
            raise DocStructureError("通讯录缺少实名或同一 open_id 有冲突")
    return names


def check_migration_source(row, *, owner=None):
    """Check the entire thread before any document or comment write."""
    bundle = row.get("reply_list") or {}
    replies = bundle.get("replies")
    if not replies or not isinstance(replies, list) or bundle.get("has_more") or row.get("has_more"):
        raise DocStructureError("源评论回复不完整，保留原评论")
    for record in [row, *replies]:
        extras = record.get("extra") or {}
        if (not isinstance(extras, dict) or any(v for k, v in extras.items() if k != "content_anchor_id")
                or any(record.get(k) for k in ("image_list", "images", "attachments", "file_list"))):
            raise DocStructureError("源评论含附图或无法完整保留的附件，保留原评论")
    for reply in replies:
        if owner is not None and reply.get("user_id") != owner:
            raise DocStructureError("原回复含其他作者，此入口无法保留作者身份")
        content = reply.get("content") or {}
        if not isinstance(content, dict) or any(v for k, v in content.items() if k not in ("elements", "text")):
            raise DocStructureError("源回复含无法完整保留的内容")
        downgrade_reply_elements(content)


def migrated_native_reply(elements):
    """Encode already checked CLI elements for the native reply API."""
    assert_no_mention_elements(elements)
    return [{"type": "text_run", "text_run": {"text": item["text"]}} if item["type"] == "text"
            else {"type": "docs_link", "docs_link": {"url": item["link"]}} for item in elements]


def reanchor_payloads(row, owner, names):
    check_migration_source(row, owner=owner)
    ordered = sorted(row["reply_list"]["replies"], key=lambda r: (int(r["create_time"]), str(r["reply_id"])))
    item = build_migrated_comment_plan(
        [dict(row, reply_list={"replies": ordered})], target_block_id="local", user_names=names)[0]
    return [item["root_elements"], *item["followup_replies"]]


def verify_reanchored_copy(source, copied, owner, names):
    expected = reanchor_payloads(source, owner, names)
    check_migration_source(copied, owner=owner)
    verify_migrated_readback([copied], [copied["comment_id"]])
    actual = sorted(copied["reply_list"]["replies"], key=lambda r: (int(r["create_time"]), str(r["reply_id"])))
    if [downgrade_reply_elements(r["content"])[0] for r in actual] != expected:
        raise DocStructureError("副本的引用、正文、链接或回复与原单不一致，保留原评论")


def _merge_text_elements(elements):
    merged = []
    for item in elements:
        if item["type"] == "text":
            txt = item.get("text", "")
            if not txt:
                continue
            if merged and merged[-1]["type"] == "text":
                merged[-1]["text"] += txt
            else:
                merged.append({"type": "text", "text": txt})
        else:
            merged.append(item)
    return merged


def assert_no_mention_elements(elements, *, separator="/"):
    """Fail-closed gate: migrated comment payloads must never carry live mentions."""
    if not isinstance(elements, list) or not elements:
        raise DocStructureError("迁移评论内容为空，禁止发送")
    total_runes = 0
    for idx, el in enumerate(elements):
        if not isinstance(el, dict):
            raise DocStructureError(f"迁移评论元素#{idx + 1}不是对象")
        etype = el.get("type")
        if etype not in ("text", "link") or el.get("mention_user") is not None or el.get("person") is not None:
            raise DocStructureError(f"迁移评论禁止包含 mention 元素（element #{idx + 1}, type={etype!r}）")
        if etype == "text":
            txt = el.get("text")
            if not isinstance(txt, str) or not txt:
                raise DocStructureError(f"迁移评论文本元素#{idx + 1}为空")
            if _count_bare_mentions(txt) > 0:
                raise DocStructureError(f"迁移评论文本元素#{idx + 1}仍含未降级 @提及：{txt[:80]}")
            total_runes += len(txt)
        elif etype == "link":
            url = el.get("link")
            if not isinstance(url, str) or not _is_feishu_doc_url(url):
                raise DocStructureError(f"迁移评论 link 元素#{idx + 1}须为飞书云文档链接：{url!r}")
    if total_runes > MAX_COMMENT_TEXT_RUNES:
        raise DocStructureError(f"迁移评论文本总长 {total_runes} 超过飞书上限 {MAX_COMMENT_TEXT_RUNES}")
    return True


def downgrade_reply_elements(content, *, user_names=None, separator="/"):
    """Convert a native Feishu comment reply into mention-free lark-cli reply_elements.

    Returns ``(elements, stats)`` where ``elements`` contains ONLY ``text`` and
    Feishu ``link`` items, with zero ``mention_user`` / ``person`` structures and
    all bare ``@Name`` tokens neutralized to ``@/Name``.
    """
    if isinstance(content, list):
        raw_elements = content
    elif isinstance(content, dict):
        if isinstance(content.get("elements"), list):
            raw_elements = content["elements"]
        elif isinstance(content.get("text"), str):
            raw_elements = [{"type": "text", "text": content["text"]}]
        else:
            raise DocStructureError("评论回复缺少 elements 或 text 字段")
    else:
        raise DocStructureError("评论回复内容格式无效")

    out = []
    structured_mentions = 0
    inline_mentions = 0
    preserved_links = 0

    for idx, el in enumerate(raw_elements):
        if not isinstance(el, dict):
            raise DocStructureError(f"评论元素#{idx + 1}不是对象")
        etype = el.get("type")
        if etype not in ("person", "mention_user", "text", "text_run", "docs_link", "link") or any(
                el.get(k) for k in ("image", "image_list", "file", "attachment")):
            raise DocStructureError(f"迁移评论遇到不支持的元素类型：{etype!r}")
        if etype == "person" or el.get("person") is not None:
            person = el.get("person") if isinstance(el.get("person"), dict) else {}
            uid = person.get("user_id") or person.get("open_id") or el.get("user_id") or ""
            explicit = person.get("name") or person.get("user_name") or el.get("name") or ""
            label = _resolve_mention_label(uid, explicit, user_names)
            out.append({"type": "text", "text": f"@{separator}{label}"})
            structured_mentions += 1
        elif etype == "mention_user" or el.get("mention_user") is not None:
            uid = el.get("mention_user") or el.get("user_id") or ""
            explicit = el.get("name") or el.get("user_name") or ""
            if not explicit and el.get("text") and el.get("text") != uid:
                explicit = el["text"]
            label = _resolve_mention_label(uid, explicit, user_names)
            out.append({"type": "text", "text": f"@{separator}{label}"})
            structured_mentions += 1
        elif etype in ("docs_link", "link"):
            docs_link = el.get("docs_link") if isinstance(el.get("docs_link"), dict) else {}
            url = (docs_link.get("url") or el.get("link") or el.get("url") or el.get("text") or "").strip()
            if not url:
                raise DocStructureError(f"评论链接元素#{idx + 1}缺少 URL")
            if _is_feishu_doc_url(url):
                out.append({"type": "link", "link": url})
            else:
                out.append({"type": "text", "text": url})
            preserved_links += 1
        elif etype in ("text_run", "text"):
            text_run = el.get("text_run") if isinstance(el.get("text_run"), dict) else {}
            raw_text = text_run.get("text") if "text" in text_run else el.get("text", "")
            if not isinstance(raw_text, str):
                raise DocStructureError(f"评论文本元素#{idx + 1}非字符串")
            inline_mentions += _count_bare_mentions(raw_text)
            safe_text = neutralize_mention_text(raw_text, separator=separator)
            if safe_text:
                out.append({"type": "text", "text": safe_text})
        else:
            raise DocStructureError(f"迁移评论遇到不支持的元素类型：{etype!r}")

    merged = _merge_text_elements(out)
    assert_no_mention_elements(merged, separator=separator)
    stats = {
        "structured_mentions_downgraded": structured_mentions,
        "inline_mentions_downgraded": inline_mentions,
        "links_preserved": preserved_links,
    }
    return merged, stats


def build_migrated_comment_plan(
    comments,
    *,
    target_block_id=None,
    full_comment=False,
    user_names=None,
    include_quote=True,
    separator="/",
):
    """Build mention-downgraded migration payloads for copied comments.

    Original comments remain untouched; only the migrated copies downgrade mentions.
    Whole-document comments in Feishu forbid ``+add-reply``, so multi-reply threads
    targeted at ``full_comment=True`` are folded into the root element array while
    preserving every text run and Feishu doc link.
    """
    if not isinstance(comments, list) or not comments:
        raise DocStructureError("待迁移评论列表为空")
    use_full = bool(full_comment or not target_block_id)
    plan = []
    for row in comments:
        if not isinstance(row, dict):
            raise DocStructureError("待迁移评论记录须为对象")
        check_migration_source(row)
        cid = str(row.get("comment_id") or "")
        replies = (row.get("reply_list") or {}).get("replies")
        if not isinstance(replies, list) or not replies:
            raise DocStructureError(f"待迁移评论{cid or '?'}缺少 reply_list.replies")
        raw_quote = str(row.get("quote") or "").strip()
        safe_quote = neutralize_mention_text(raw_quote, separator=separator) if raw_quote else ""
        quote_inline = _count_bare_mentions(raw_quote) if raw_quote else 0
        if include_quote and safe_quote:
            prefix = f"[迁移评论｜原文引用：「{safe_quote}」]\n"
        else:
            prefix = "[迁移评论]\n"

        converted = []
        totals = {
            "structured_mentions_downgraded": 0,
            "inline_mentions_downgraded": quote_inline,
            "links_preserved": 0,
            "quote_preserved": bool(include_quote and safe_quote),
        }
        for reply in replies:
            if not isinstance(reply, dict) or "content" not in reply:
                raise DocStructureError(f"待迁移评论{cid or '?'}存在缺少 content 的回复")
            elems, st = downgrade_reply_elements(reply["content"], user_names=user_names, separator=separator)
            converted.append(elems)
            for k in ("structured_mentions_downgraded", "inline_mentions_downgraded", "links_preserved"):
                totals[k] += st[k]

        root_elements = _merge_text_elements([{"type": "text", "text": prefix}] + converted[0])
        followup_replies = converted[1:]
        folded = 0
        if use_full and followup_replies:
            combined = list(root_elements)
            for ridx, r_elems in enumerate(followup_replies, 2):
                combined.append({"type": "text", "text": f"\n[迁移回复 #{ridx}] "})
                combined.extend(r_elems)
            root_elements = _merge_text_elements(combined)
            folded = len(followup_replies)
            followup_replies = []

        assert_no_mention_elements(root_elements, separator=separator)
        for r_elems in followup_replies:
            assert_no_mention_elements(r_elems, separator=separator)

        plan.append({
            "source_comment_id": cid,
            "target_block_id": None if use_full else str(target_block_id),
            "full_comment": use_full,
            "quote": safe_quote,
            "root_elements": root_elements,
            "followup_replies": followup_replies,
            "folded_replies_count": folded,
            "stats": totals,
        })
    return plan


def verify_migrated_readback(rows, created_ids, *, expected=None):
    """Verify live readback of newly created migrated comments has zero mention elements."""
    by_id = {str(r.get("comment_id")): r for r in rows if isinstance(r, dict)}
    missing = [cid for cid in created_ids if str(cid) not in by_id]
    if missing:
        raise DocStructureError("迁移评论回读缺失新建评论 ID：" + ", ".join(missing))
    leaked = []
    checked_replies = 0
    for cid in created_ids:
        row = by_id[str(cid)]
        replies = (row.get("reply_list") or {}).get("replies") or []
        if not replies:
            raise DocStructureError("迁移副本回读缺少回复")
        for reply in replies:
            checked_replies += 1
            elements = (reply.get("content") or {}).get("elements") or []
            for el in elements:
                if not isinstance(el, dict):
                    continue
                if el.get("type") in ("person", "mention_user") or el.get("person") is not None or el.get("mention_user") is not None:
                    leaked.append((str(cid), str(reply.get("reply_id") or ""), el))
                elif el.get("type") in ("text_run", "text"):
                    tr = el.get("text_run") if isinstance(el.get("text_run"), dict) else {}
                    txt = tr.get("text") if "text" in tr else el.get("text", "")
                    if isinstance(txt, str) and _count_bare_mentions(txt) > 0:
                        leaked.append((str(cid), str(reply.get("reply_id") or ""), {"bare_mention": txt[:80]}))
    if leaked:
        raise DocStructureError(f"迁移评论回读检测到未降级 mention 元素：{len(leaked)} 处")
    if expected is not None:
        for cid, parts in expected.items():
            copied = by_id[str(cid)]
            check_migration_source(copied)
            replies = copied["reply_list"]["replies"]
            if all(r.get("create_time") is not None for r in replies):
                replies = sorted(replies, key=lambda r: (int(r["create_time"]), str(r["reply_id"])))
            if [downgrade_reply_elements(r["content"])[0] for r in replies] != parts:
                raise DocStructureError("副本回读缺少原文、引用、链接或完整回复")
    return {
        "migrated_readback_verified": True,
        "comments_verified": len(created_ids),
        "replies_verified": checked_replies,
        "leaked_mentions": 0,
    }


def _run_comment_write(run, args, bot):
    result = run(args, profile=bot, timeout=180)
    try:
        payload = json.loads(result.stdout or result.stderr)
    except ValueError as exc:
        raise DocStructureError(f"评论写入返回非JSON：{(result.stderr or result.stdout)[:200]}") from exc
    if result.returncode or payload.get("ok") is not True:
        raise DocStructureError(f"评论写入失败：{payload.get('error', payload)}")
    return payload.get("data") or {}


def migrate_comments(
    run,
    *,
    target_url,
    bot,
    comments,
    target_block_id=None,
    full_comment=False,
    user_names=None,
    include_quote=True,
    separator="/",
    apply=False,
    identity="bot",
    source_same_target=False,
    allow_same_block=False,
):
    """Preview or execute mention-safe comment migration with post-write readback verification."""
    if source_same_target and target_block_id and not allow_same_block:
        for row in comments:
            relation = row.get("relation") or {}
            if not row.get("is_whole") and not relation.get("content_deleted"):
                blocks = _relation_blocks(relation.get("relation", {}))
                if target_block_id in blocks:
                    raise DocStructureError(
                        f"原评论{row.get('comment_id')}仍在目标块{target_block_id}存活；应优先保留原评论，禁止重复迁移"
                    )

    plan = build_migrated_comment_plan(
        comments,
        target_block_id=target_block_id,
        full_comment=full_comment,
        user_names=user_names,
        include_quote=include_quote,
        separator=separator,
    )
    if not apply:
        return {
            "ok": True,
            "mode": "DRY_RUN",
            "target_url": target_url,
            "identity": identity,
            "planned_count": len(plan),
            "plan": plan,
        }

    created = []
    with tempfile.TemporaryDirectory(prefix="link16-comment-migrate-") as tmpdir:
        tmp = Path(tmpdir)
        for idx, item in enumerate(plan):
            assert_no_mention_elements(item["root_elements"], separator=separator)
            root_file = tmp / f"comment-{idx}-root.json"
            root_file.write_text(json.dumps(item["root_elements"], ensure_ascii=False), encoding="utf-8")
            cmd = ["drive", "+add-comment", "--doc", target_url, "--content", "@" + str(root_file), "--as", identity]
            if item["full_comment"]:
                cmd.append("--full-comment")
            else:
                cmd.extend(["--block-id", item["target_block_id"]])
            data = _run_comment_write(run, cmd, bot)
            new_cid = str(data.get("comment_id") or "")
            if not new_cid:
                raise DocStructureError(f"迁移第{idx + 1}条评论未返回 comment_id")
            created_replies = []
            for ridx, r_elems in enumerate(item["followup_replies"], 2):
                assert_no_mention_elements(r_elems, separator=separator)
                reply_file = tmp / f"comment-{idx}-reply-{ridx}.json"
                reply_file.write_text(json.dumps(r_elems, ensure_ascii=False), encoding="utf-8")
                rcmd = [
                    "drive", "+add-reply", "--url", target_url, "--comment-id", new_cid,
                    "--content", "@" + str(reply_file), "--as", identity,
                ]
                rdata = _run_comment_write(run, rcmd, bot)
                created_replies.append(rdata)
            created.append({
                "source_comment_id": item["source_comment_id"],
                "new_comment_id": new_cid,
                "target_block_id": item["target_block_id"],
                "full_comment": item["full_comment"],
                "followup_created": len(created_replies),
                "folded_replies_count": item["folded_replies_count"],
                "stats": item["stats"],
            })

    readback_rows = read_comments(run, target_url, bot)
    expected = {c["new_comment_id"]: [item["root_elements"], *item["followup_replies"]]
                for c, item in zip(created, plan, strict=True)}
    verified = verify_migrated_readback(readback_rows, list(expected), expected=expected)
    return {
        "ok": True,
        "mode": "APPLY",
        "target_url": target_url,
        "identity": identity,
        "created": created,
        "verification": verified,
    }
