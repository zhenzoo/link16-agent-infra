"""Versioned purchase terms for drafts, Feishu cards and workbench publication."""
import hashlib
import json
import re
import unicodedata
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, NavigableString
from markdown_it import MarkdownIt


CURRENT = "annual-sales-cost-ceiling"
FIELDS = ["规格", "预计年销量", "最大可接受成本"]
RETIRED = re.compile(r"(?:预计|规划)?年产量|零售价|预(?:估|计)成本|售价\s*(?:[∶:：/／]|比|与)\s*成本|售价成本比")
OLD_BAG = re.compile(r"时尚(?:运动)?收纳包|运动收纳大包|运动收纳包|带轮运动大包")
PARSER = MarkdownIt("commonmark", {"html": False}).enable("table")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def card_digest(card):
    return digest(json.dumps(card, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def registration(bot, business=None):
    from proactive_contacts import PRIVATE
    if not bot or not re.fullmatch(r"[\w-]+", bot):
        return None
    path = PRIVATE / bot / "purchase-terms.json"
    if not path.is_file():
        return None
    rule = json.loads(path.read_bytes())
    if rule["version"] != CURRENT:
        raise ValueError("未识别的采购口径版本")
    return rule if business in (None, rule["business"]) else None


def signed_drafts(bot, rule):
    from proactive_contacts import receipt_path
    data = receipt_path(bot, rule["baseline"]).read_bytes()
    if digest(data) != rule["baseline_sha256"]:
        raise ValueError("历史采购稿与原作者签收版指纹不符")
    return {d["to"]: d for d in json.loads(data)["drafts"]}


def signed_batch(rule, receipt):
    return (bool(receipt) and receipt.get("agent") == rule["author"]
            and receipt.get("source") == rule["signed_receipt"])


def message_policy(body, policy, recipient, business, receipt):
    bot = policy["directory"]["profile"]
    rules = registration(bot, business)
    if not rules or recipient not in rules["recipients"] or policy.get("author") != rules["author"]:
        return policy
    previous = signed_drafts(bot, rules)[recipient]
    if signed_batch(rules, receipt):
        if body != previous["text"]:
            raise ValueError("旧签收编号只能用于当时签收的原文")
        return policy
    recipient_rule = rules["recipients"][recipient]
    check_body(body, recipient_rule, previous)
    return current_policy(policy, recipient_rule)


def norm(value):
    return unicodedata.normalize("NFKC", str(value)).strip()


def table_data(native):
    columns = native.get("columns", [])
    keys = [col.get("name") for col in columns]
    rows = native.get("rows")
    if not keys or not all(keys) or len(set(keys)) != len(keys) or not isinstance(rows, list) or not rows:
        raise ValueError("原生采购表缺少列或数据行")
    if any(not isinstance(row, dict) or any(not isinstance(row.get(k), str) or not row[k].strip() for k in keys) for row in rows):
        raise ValueError("采购表有缺失的规格或数据格")
    return [[col["display_name"] for col in columns], *[[row[k] for k in keys] for row in rows]]


def markdown_tables(body):
    dom = BeautifulSoup(PARSER.render(body), "html.parser")
    return dom, [[[cell.get_text(" ", strip=True) for cell in row.select("th,td")]
                  for row in table.select("tr")] for table in dom.select("table")]


def strip_unit(title):
    return re.sub(r"\s*\([^()]+\)$", "", norm(title)).strip()


def check_tables(tables, *, reference=None):
    finance = [i for i, table in enumerate(tables) if any(strip_unit(t) in FIELDS[1:] for t in table[0])]
    if len(finance) != 1 or finance[0] == 0:
        raise ValueError("简要规格须在唯一的预计年销量、最大可接受成本表之前")
    idx = finance[0]
    header, *data = tables[idx]
    if list(map(strip_unit, header)) != FIELDS or not data:
        raise ValueError("量价表只列规格、预计年销量、最大可接受成本")
    if not any(any(re.search("规格|需求|项目|参数|指标", h) for h in t[0])
               and len(t[0]) >= 2 and len(t) > 1 for t in tables[:idx]):
        raise ValueError("缺少本体简要规格表")
    for table in tables:
        if any(RETIRED.search(str(v)) for row in table for v in row):
            raise ValueError("采购表仍含已删除的量价字段")
        if any(len(row) != len(table[0]) or not all(v.strip() for v in row) for row in table):
            raise ValueError("采购表存在缺失或错位的格")
    facts = []
    for label, volume, cost in data:
        amount = norm(cost).replace(",", "")
        quantity = norm(volume).replace(",", "")
        count = re.fullmatch(r"(\d+)\s*(套|个|件|台|只|份)?", quantity)
        unit = count and (count[2] or next(iter(re.findall("[套个件台只份]", header[1])), ""))
        if not count or not unit or int(count[1]) <= 0:
            raise ValueError("预计年销量须为单一数量并标单位")
        money = re.fullmatch(r"(?:[¥￥]|CNY\s*|RMB\s*)?(\d+(?:\.\d+)?)\s*(?:元|人民币)?", amount, re.I)
        if not money or not re.search("¥|￥|元|人民币|CNY|RMB", cost + header[2], re.I):
            raise ValueError("最大可接受成本须为单一人民币金额")
        value = Decimal(money[1])
        if value <= 0 or value % 100:
            raise ValueError("最大可接受成本须按百元取整")
        facts.append([norm(label), int(count[1]), unit, int(value)])
    if reference and facts != reference["offers"]:
        raise ValueError("规格、年销量或百元成本与本轮登记不符")


def check_copy(body, rule=None):
    if RETIRED.search(body) or OLD_BAG.search(body):
        raise ValueError("采购正文含旧量价口径或旧包名")
    dom = BeautifulSoup(PARSER.render(body), "html.parser")
    for link in dom.select("strong a[href], a[href]:has(strong)"):
        title = link.get_text(" ", strip=True)
        if not re.match(r"^PRD-\d{3,}\b", title):
            continue
        paragraph = link.find_parent("p")
        if not paragraph or not re.search(r"[\u3400-\u9fff]", paragraph.get_text(" ", strip=True).split(title, 1)[0]):
            continue
        url = urlsplit(link["href"])
        if url.scheme != "https" or not url.hostname:
            continue
        if rule and (title != rule["prd_title"] or url._replace(fragment="").geturl() != rule["prd_url"]):
            continue
        return
    raise ValueError("须在说明文字后加粗真实 PRD 编号与正式名称，并链接该份原件")


def spec_numbers(cell):
    # Include the first bound of a range even when its unit appears only at the end.
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", str(cell))
    pattern = (r"[≥≤<>±−-]?\s*\d[\d,]*(?:\.\d+)?\s*"
               r"(?:(?:至|[~～–])\s*[−-]?\d[\d,]*(?:\.\d+)?\s*)?(?:mm|cm|kg|m/s|m|°C|级风|个主仓)")
    return re.findall(pattern, norm(text), re.I)


def check_dimensions(before, after):
    def dimensions(table):
        result = {}
        for index, row in enumerate(table):
            values = [[re.sub(r"[\s,]", "", v) for v in spec_numbers(c)] for c in row]
            if any(values):
                result["<表头>" if index == 0 else row[0]] = values
        return result
    old, new = dimensions(before), dimensions(after)
    if any(new.get(key) != values for key, values in old.items()):
        raise ValueError("简要规格中的原技术尺寸、重量或单位发生变化")


def check_body(body, rule, previous):
    check_copy(body, rule)
    _, tables = markdown_tables(body)
    check_tables(tables, reference=rule)
    check_dimensions(table_data(previous["native_tables"][0]), tables[0])


def check_table_copy(draft):
    # Compare inline content including the actual link targets, not just visible labels.
    dom, _ = markdown_tables(draft["text"])
    native = draft["native_tables"]
    tables = dom.select("table")
    if len(tables) != len(native):
        raise ValueError("原生表数量与采购正文不符")
    def content(cell):
        return norm(cell.get_text(" ", strip=True)), [a["href"] for a in cell.select("a[href]")]
    for table, element in zip(tables, native):
        rows = [[content(c) for c in r.select("th,td")] for r in table.select("tr")]
        values = [[content(BeautifulSoup(PARSER.renderInline(c), "html.parser")) for c in r]
                  for r in table_data(element)]
        if rows != values:
            raise ValueError("原生规格或量价表与同版原文的格子或链接不符")


def bag_media(draft, previous, rule):
    from PIL import Image, ImageChops, ImageSequence
    images = draft.get("inline_media")
    if images is None:
        images = [*draft.get("inline_gifs", []), *draft.get("inline_images", [])]
    original = [m["sha256"] for m in previous["inline_gifs"]]
    hashes = [m["sha256"] for m in images]
    if len(hashes) != 5 or len(set(hashes)) != 5 or not set(original) <= set(hashes):
        raise ValueError("四轮运动大包须保留原三段 GIF 顺序，并提供底部网面静图和独立 GIF")
    dom, _ = markdown_tables(draft["text"])
    bottom_formats = set()
    for item in images:
        href = item["url"]
        url = urlsplit(href)
        anchors = dom.find_all("a", href=href)
        row = anchors[0].find_parent("tr") if len(anchors) == 1 else None
        if (not row or not url.fragment or url._replace(fragment="").geturl() != rule["prd_url"]
                or sum(m["url"] == href for m in images) != 1):
            raise ValueError("每张配图须对应原功能行中唯一的 PRD 图块")
        path = Path(item["path"])
        if digest(path.read_bytes()) != item["sha256"]:
            raise ValueError("采购配图与作者原件指纹不符")
        with Image.open(path) as image:
            animated = image.format == "GIF" and image.n_frames > 1
            if item["sha256"] in original:
                source = next(m for m in previous["inline_gifs"] if m["sha256"] == item["sha256"])
                if not animated or source["function"] not in row.get_text(" ", strip=True):
                    raise ValueError("原动图与对应的采购功能不符")
            else:
                caption = row.get_text(" ", strip=True)
                if not re.search("底|仰视", caption) or not re.search("网", caption):
                    raise ValueError("新增图须位于底部网面功能行")
                if animated:
                    first = image.convert("RGB")
                    if not any(ImageChops.difference(first, frame.convert("RGB")).getbbox()
                               for frame in ImageSequence.Iterator(image)):
                        raise ValueError("底部网面 GIF 须包含不同的实帧")
                    bottom_formats.add("gif")
                elif image.format in {"PNG", "JPEG", "WEBP"} and image.n_frames == 1:
                    bottom_formats.add("still")
    if bottom_formats != {"gif", "still"}:
        raise ValueError("底部网面缺少一张静图或一段多帧 GIF")
    by_url = {m["url"]: m for m in images}
    ordered = [by_url[a["href"]] for a in dom.select("a[href]") if a["href"] in by_url]
    if [m["sha256"] for m in ordered if m["sha256"] in original] != original:
        raise ValueError("正文中三段原动图的顺序改变")
    return ordered


def validate_draft(draft, rule, previous):
    check_body(draft["text"], rule, previous)
    check_table_copy(draft)
    if rule.get("bottom_mesh"):
        return bag_media(draft, previous, rule)
    if [digest(Path(m["path"]).read_bytes()) for m in draft.get("attachments", [])] != rule["attachment_hashes"]:
        raise ValueError("采购稿照片与已核原件不符")
    return []


def check_prd(manifest_path, rule, images, previous):
    manifest = json.loads(manifest_path.read_bytes())
    title = manifest["title"]
    if (manifest["url"] != rule["prd_url"] or rule["prd_title"] != title or OLD_BAG.search(title)
            or not manifest.get("revision") or manifest.get("missing")):
        raise ValueError("PRD 回读的版本、真实编号、四轮运动大包名称或资源不符")
    dom = BeautifulSoup((manifest_path.parent / "content.html").read_text("utf-8-sig"), "html.parser")
    if OLD_BAG.search(dom.get_text(" ", strip=True)):
        raise ValueError("PRD 正文仍含旧包名")
    assets = {a["token"]: a for a in manifest["resources"]["images"]["assets"]}
    original = [m["sha256"] for m in previous["inline_gifs"]]
    original_blocks = {}
    bottom_cell = None
    for item in images:
        block = dom.find("img", id=urlsplit(item["url"]).fragment)
        asset = assets.get(block.get("src")) if block else None
        if not asset or asset["sha256"] != item["sha256"] or digest((manifest_path.parent / asset["path"]).read_bytes()) != item["sha256"]:
            raise ValueError("PRD 图块、下载原件与采购配图不对应")
        if item["sha256"] in original:
            original_blocks[block["id"]] = item["sha256"]
            continue
        row = block.find_parent("tr")
        cell = block.find_parent("td")
        caption = row.get_text(" ", strip=True) if row else ""
        if (not cell or not re.search("通风|排水|底板|筒底", caption) or "网" not in caption
                or (bottom_cell is not None and bottom_cell is not cell)):
            raise ValueError("PRD 底网静图与 GIF 须同在通风排水底板功能格")
        bottom_cell = cell
    if [original_blocks[e["id"]] for e in dom.select("img[id]") if e["id"] in original_blocks] != original:
        raise ValueError("PRD 原三段 GIF 的顺序或图块不符")


def check_card(card, rule=None, previous=None):
    if card.get("schema") != "2.0":
        raise ValueError("采购卡须使用原生 2.0 卡片")
    elems = card["body"]["elements"]
    tables = [table_data(e) for e in elems if e.get("tag") == "table"]
    check_tables(tables, reference=rule)
    title = card.get("header", {}).get("title", {}).get("content", "")
    blocks = [e["content"] for e in elems if e.get("tag") == "markdown"]
    check_copy("\n\n".join([title, *blocks]), rule)
    if previous:
        check_dimensions(table_data(previous["native_tables"][0]), tables[0])
        if previous["to"] not in title:
            raise ValueError("采购卡缺少原稿拟收件人")
        photos = [e.get("img_key") for e in elems if e.get("tag") == "img"]
        if (len(photos) != (5 if rule["bottom_mesh"] else len(previous.get("attachments", [])))
                or not all(photos) or len(photos) != len(set(photos))):
            raise ValueError("原生卡缺少对应的独立配图")


def current_policy(policy, rule):
    # Keep the original salutation, directory, supplier facts and non-financial terms.
    old = rule["supersedes"]
    required = [group for group in policy.get("required", []) if group not in old]
    return dict(policy, required=required)


def card_rule(card, bot=None):
    from proactive_contacts import PRIVATE
    paths = [PRIVATE / bot / "purchase-terms.json"] if bot else PRIVATE.glob("*/purchase-terms.json")
    title = card.get("header", {}).get("title", {}).get("content", "")
    fingerprint = card_digest(card)
    for path in paths:
        rules = registration(path.parent.name)
        if not rules:
            continue
        named = [who for who in rules["recipients"] if who in title]
        if len(named) > 1:
            raise ValueError("一份采购卡须有唯一拟收件人")
        for who, rule in rules["recipients"].items():
            if rule["historical_card"] == fingerprint or who in title:
                return path.parent.name, rules, who
        body = json.dumps(card.get("body", {}), ensure_ascii=False)
        if any(rule["prd_url"] in body for rule in rules["recipients"].values()):
            raise ValueError("采购卡题缺少已登记的拟收件人")
    return None


def current_drafts_path(profile, rules):
    from proactive_contacts import PRIVATE, receipt_path
    plan = json.loads((PRIVATE / profile / "morning-business.json").read_bytes())
    business = rules["business"]
    registered = plan.get("draft_sources", {}).get(business)
    if registered and not signed_batch(rules, plan.get("receipts", {}).get(business)):
        return receipt_path(profile, registered)
    return receipt_path(profile, rules["working_drafts"])


def same_source(card, generated):
    def components(candidate):
        for e in candidate["body"]["elements"]:
            kind = e["tag"]
            if kind == "table":
                yield kind, table_data(e)
            elif kind == "img":
                yield kind, e["img_key"]
            elif kind == "markdown":
                yield kind, e["content"]
            else:
                raise ValueError("采购原生卡含未登记组件")
    if list(components(card)) != list(components(generated)):
        raise ValueError("原生卡与该收件人的同版全文、原生表或图片键不符")


def check_registered_card(card, bot=None, drafts_path=None, media_manifest=None, prd_manifest=None):
    match = card_rule(card, bot)
    if not match:
        if bot:
            raise ValueError("原生卡缺少已登记的拟收件人")
        check_card(card)
        return "current"
    profile, rules, who = match
    rule = rules["recipients"][who]
    previous = signed_drafts(profile, rules)[who]
    if card_digest(card) == rule["historical_card"]:
        from proactive_styles import check_purchase_card
        check_purchase_card(card)
        return "signed-history"
    check_card(card, rule, previous)
    drafts = json.loads((drafts_path or current_drafts_path(profile, rules)).read_bytes())["drafts"]
    sources = [d for d in drafts if d["to"] == who]
    if len(sources) != 1:
        raise ValueError("原生卡须对应唯一作者原稿")
    same_source(card, build_card(profile, sources[0], media_manifest=media_manifest, prd_manifest=prd_manifest))
    return "current"


def build_card(bot, draft, *, media_manifest=None, prd_manifest=None):
    from proactive_contacts import receipt_path
    who = draft["to"]
    rules = registration(bot)
    if not rules or who not in rules["recipients"]:
        raise ValueError("采购作者或拟收件人未登记")
    rule = rules["recipients"][who]
    previous = signed_drafts(bot, rules)[who]
    images = validate_draft(draft, rule, previous)
    historical = json.loads(receipt_path(bot, rule["historical_card_path"]).read_bytes())
    if card_digest(historical) != rule["historical_card"]:
        raise ValueError("签收卡原件已被替换")
    title = historical["header"]["title"]["content"]
    parts = re.split(r"\n\s*\n", draft["text"].strip())
    if parts[-1] != previous["text"].strip().splitlines()[-1]:
        raise ValueError("采购原稿签名与作者交付不符")
    tables = iter(draft["native_tables"])
    elements = [next(tables) if part.lstrip().startswith("|") else {"tag":"markdown", "content":part}
                for part in parts[:-1]]
    if rule["bottom_mesh"]:
        if not (media_manifest and prd_manifest):
            raise ValueError("请提供本版 PRD 回读清单和原生卡图片键的回读清单")
        check_prd(prd_manifest, rule, images, previous)
        items = json.loads(media_manifest.read_bytes())["items"]
        for visual in images:
            verified = [m for m in items if m["source_url"] == visual["url"] and m.get("byte_identical") is True
                        and m["source"]["sha256"] == visual["sha256"] == m["readback"]["sha256"]
                        and m["img_key"] == m["card_img"]["img_key"] and m["card_img"]["tag"] == "img"]
            if len(verified) != 1:
                raise ValueError("原生卡图片键缺少与 PRD 同图的回读凭据")
            elements.extend([{"tag":"markdown", "content":"**" + visual["title"] + "**"}, verified[0]["card_img"]])
        title = OLD_BAG.sub("四轮运动大包", title)
    else:
        elements.extend(e for e in historical["body"]["elements"] if e["tag"] == "img")
    elements.append({"tag":"markdown","content":parts[-1]})
    card = dict(historical, body={"elements": elements})
    card["header"]["title"]["content"] = title
    check_card(card, rule, previous)
    return card


def readback_text(card):
    """Feishu mget renders native tables as Markdown and strips links inside cells."""
    lines = ['<card title="' + card["header"]["title"]["content"] + '">']
    for element in card["body"]["elements"]:
        if element["tag"] == "markdown":
            lines.append(element["content"])
        elif element["tag"] == "img":
            lines.append("🖼️ " + element["alt"]["content"] + "(img_key:" + element["img_key"] + ")")
        elif element["tag"] == "table":
            for i, row in enumerate(table_data(element)):
                cells = [BeautifulSoup(PARSER.renderInline(v), "html.parser").get_text() for v in row]
                lines.append("| " + " | ".join(cells) + " |")
                if not i:
                    lines.append("|" + "------|" * len(row))
        else:
            raise ValueError("回读中出现未登记的采购卡组件")
    lines.append("</card>")
    return "\n".join(lines)


def web_cell_matches(value, source, data_type):
    if isinstance(value, str):
        if data_type == "lark_md":
            expected = BeautifulSoup(PARSER.renderInline(source), "html.parser")
            return expected.find("a") is None and value == expected.get_text()
        return value == source
    if not isinstance(value, dict) or value.get("tag") != "markdown":
        return False
    props = value.get("property")
    if not isinstance(props, dict) or not isinstance(props.get("elements"), list):
        return False

    # Record each link's position in the full text. Identical labels can point
    # to different pictures, and Feishu can split ordinary text into runs.
    text, links = [], []
    offset = 0
    for run in props["elements"]:
        if not isinstance(run, dict) or not isinstance(run.get("property"), dict):
            return False
        part = run["property"]
        label = part.get("content")
        if not isinstance(label, str):
            return False
        if run.get("tag") == "link":
            target = part.get("url")
            if not isinstance(target, dict) or not isinstance(target.get("url"), str) or not target["url"]:
                return False
            links.append((offset, label, target["url"]))
        elif run.get("tag") != "plain_text":
            return False
        text.append(label)
        offset += len(label)

    if data_type == "text":
        return not links and "".join(text) == source
    expected = BeautifulSoup(PARSER.renderInline(source), "html.parser")
    expected_links = []
    offset = 0
    for node in expected.descendants:
        if isinstance(node, NavigableString):
            offset += len(node)
        elif node.name == "a":
            expected_links.append((offset, node.get_text(), node["href"]))
    return "".join(text) == expected.get_text() and links == expected_links


def check_web_source(card, native, content, rule, images=None):
    """The mget view loses bold around links. Verify the style and tables in the actual card."""
    elements = native["body"]["property"]["elements"]
    authored = card["body"]["elements"]
    if [e["tag"] for e in elements] != [e["tag"] for e in authored]:
        raise ValueError("原聊卡片的组件顺序与采购稿不符")
    rendered = []
    for element, original in zip(elements, authored):
        props = element["property"]
        if element["tag"] == "table":
            columns = props["columns"]
            header, *expected_rows = table_data(original)
            keys = [c["name"] for c in columns]
            types = [c.get("data_type") for c in original["columns"]]
            if ([c["displayName"] for c in columns] != header or len(set(keys)) != len(keys)
                    or len(props["rows"]) != len(expected_rows)):
                raise ValueError("原聊原生表的列名或单元格与采购稿不符")
            for row, expected_row in zip(props["rows"], expected_rows):
                if (not isinstance(row, dict) or set(row) != set(keys)
                        or any(not isinstance(row[k], dict) or not web_cell_matches(row[k].get("data"), source, kind)
                               for k, source, kind in zip(keys, expected_row, types))):
                    raise ValueError("原聊原生表的单元格文字、链接或顺序与采购稿不符")
        elif element["tag"] == "img" and images is not None:
            attachment = images.get(props.get("imageID")) or {}
            alt = props.get("alt", {}).get("property", {}).get("content")
            if attachment.get("origin_key") != original["img_key"] or alt != original["alt"]["content"]:
                raise ValueError("原聊图片位置、图片键或说明与签稿不符")
        elif element["tag"] == "markdown":
            markdown = original["content"]
            for match in re.finditer(r"\*\*(\[([^\]\n]+)\]\(([^)\n]+)\))\*\*", original["content"]):
                markup, title, url = match.groups()
                if title != rule["prd_title"] or urlsplit(url)._replace(fragment="").geturl() != rule["prd_url"]:
                    continue
                links = [node["property"] for node in props["elements"] if node["tag"] == "link"
                         and node["property"].get("content") == title and node["property"].get("url", {}).get("url") == url]
                if len(links) != 1 or "bold" not in links[0].get("textStyle", {}).get("attributes", []):
                    raise ValueError("原聊 PRD 链接的名称、锚点或加粗样式不符")
                markdown = markdown.replace(match[0], markup)
            original = dict(original, content=markdown)
        rendered.append(original)
    compact = dict(card, body={"elements": rendered})
    if content.splitlines() not in (readback_text(card).splitlines(), readback_text(compact).splitlines()):
        raise ValueError("原聊采购卡的完整正文与作者稿不符")


def verified_purchase_source(bot, recipient, content, business, drafts_path, media_path, prd_path, *, native=None, load_native=None):
    rules = registration(bot, business)
    profile = bot
    if not rules:
        from proactive_contacts import PRIVATE
        candidates = [(path.parent.name, registration(path.parent.name, business))
                      for path in PRIVATE.glob("*/purchase-terms.json")]
        candidates = [(name, r) for name, r in candidates if r and r["author"] == bot]
        if len(candidates) != 1:
            return None
        profile, rules = candidates[0]
    first_line = content.splitlines()[0]
    named = [who for who in rules["recipients"] if who in first_line]
    if business is None:
        known_prd = any(rule["prd_url"] in content for rule in rules["recipients"].values())
        purchase = any(term in content for term in ("最大可接受成本", "预计年销量", "预计年产量"))
        if not (known_prd or (purchase and (named or re.search("三脚架|运动大包", first_line)))):
            return None
    if named != [recipient]:
        raise ValueError("原卡拟收件人与本次采购对象不符")
    drafts = [d for d in json.loads((drafts_path or current_drafts_path(profile, rules)).read_bytes())["drafts"] if d["to"] == recipient]
    if len(drafts) != 1:
        raise ValueError("作者采购原稿缺少唯一拟收件人")
    draft = drafts[0]
    card = build_card(profile, draft, media_manifest=media_path, prd_manifest=prd_path)
    images = None
    if load_native is not None:
        native, images = load_native()
    if native is not None:
        check_web_source(card, native, content, rules["recipients"][recipient], images)
    elif content.splitlines() != readback_text(card).splitlines():
        raise ValueError("飞书原卡与本次采购稿的正文、表格或图片键不符")
    return draft["text"]
