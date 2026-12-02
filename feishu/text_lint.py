"""Check human-facing Markdown, chat or HTML before emitting or replacing a document.

Requires markdown-it-py and beautifulsoup4. UTF-8 input; diagnostics go to stderr.
"""
import argparse
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unicodedata

from bs4 import BeautifulSoup
from markdown_it import MarkdownIt


NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
CURRENCY = r"(?:US\$|HK\$|[$¥€£]|USD|CNY|RMB|EUR|GBP|HKD|美元|人民币|元|港元|欧元|英镑)"
MONEY = re.compile(rf"(?:(?P<before>{CURRENCY})\s*{NUMBER}|{NUMBER}\s*(?P<after>{CURRENCY})|{NUMBER})", re.I)
COUNT = re.compile(rf"{NUMBER}\s*(?:万|千)?\s*(套|件|个|台|只|顶|组|份)?(?:\s*\(\s*{NUMBER}\s*%\s*\))?")
PRICE_LABEL = re.compile(r"(?:(?:美国|中国|国内|海外|单品|单件|单个|预计|预估|目标|建议|实际|参考|零售|采购|补购|出厂|含税|未税|打样|单位|每件|销售|官方|市场)*"
                         r"(?:标价|定价|零售价|售价|价格|成本|单价|报价)|price|unit cost|cost)", re.I)
VOLUME_LABEL = re.compile(r"(?:预计|预估|目标|实际)?(?:年量|年销量|年销售量|年销售数量|年出货量)(?:[/／]随附量)?")
RATIO_LABEL = re.compile(r"(?:售价\s*[:∶/比]\s*成本|售价成本比|售价与成本比例)(?:例)?")
APPROVAL_LABEL = re.compile(r"(?:[✅✔✓]\s*)?(?:本次|本单)?(?:报销|报销审批|报销单)(?:业务)?(?:已|已经)完成[。.!！]?")
PARSERS = {".md": "markdown", ".markdown": "markdown", ".txt": "text", ".html": "html", ".htm": "html"}

_FULLWIDTH_ASCII = str.maketrans(
    "（）０１２３４５６７８９ａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ"
    "ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ：；．，",
    "()0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ:;.,",
)
_BLOCK_CONTAINERS = frozenset({"p", "li", "ul", "ol", "table", "pre", "blockquote"})
_PRE_LINE_VALUES = frozenset({"pre", "pre-wrap", "pre-line", "break-spaces"})
_COLLAPSE_WS_VALUES = frozenset({"normal", "nowrap", "initial"})
_WHITE_SPACE_RE = re.compile(r"(?<![a-zA-Z0-9_-])white-space\s*:\s*([a-z-]+)", re.I)
# Match ≥2 sequential inline numbered items packed into one paragraph or list item without line breaks.
# Preserves circled digits ①-⑳ (not NFKC-folded) and excludes bare meta-mentions (e.g. "①②", "先试①，再试②", "第 1、2 行").
_INLINE_LIST_PATTERNS = (
    (
        "①…②…",
        re.compile(
            r"(?:^|[\s:;,。、—\-/])①\s*(?=[^\s,。;:、)\]】….①-⑳])[^\n②]{2,}?"
            r"[\s;,。、)）】]?\s*②\s*[^\s,。;:、)\]】….①-⑳]",
        ),
    ),
    (
        "(1)…(2)…",
        re.compile(
            r"(?:^|[\s:;,。、—\-])\(1\)\s*(?=[^\s,。;:、)\]】….])[^\n]{2,}?"
            r"[\s;,。、]\s*\(2\)\s*[^\s,。;:、)\]】….]",
        ),
    ),
    (
        "1)…2)…",
        re.compile(
            r"(?:^|[\s:;,。、—\-])1\)\s*(?=[^\s,。;:、)\]】….])[^\n]{2,}?"
            r"[\s;,。]\s*2\)\s*[^\s,。;:、)\]】….]",
        ),
    ),
    (
        "1.…2.…",
        re.compile(
            r"(?:^|[\s:;—\-])(?<![第表图行列节章号步骤版本])1(?:\.(?!\d)|、)\s*"
            r"(?![0-9\s,。;:、)\]】….])[^\n]{2,}?"
            r"[\s;,。]\s*2(?:\.(?!\d)|、)\s*(?![0-9\s,。;:、)\]】….])\S",
        ),
    ),
    (
        "(a)…(b)…",
        re.compile(
            r"(?:^|[\s:;,。、—\-])\(a\)\s*(?=[^\s,。;:、)\]】….])[^\n]{2,}?"
            r"[\s;,。]\s*\(b\)\s*[^\s,。;:、)\]】….]",
        ),
    ),
)


def normalized(value):
    return unicodedata.normalize("NFKC", value).strip()


def text_of(node):
    return normalized(node.get_text(" ", strip=True))


def _white_space_preserves_newlines(declarations):
    matches = _WHITE_SPACE_RE.findall(declarations or "")
    if not matches:
        return None
    value = matches[-1].lower()
    if value in _PRE_LINE_VALUES:
        return True
    if value in _COLLAPSE_WS_VALUES:
        return False
    return None


def _split_css_selectors(prelude):
    parts = []
    buf = []
    paren = 0
    bracket = 0
    quote = None
    for ch in prelude:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            paren += 1
            buf.append(ch)
        elif ch == ")":
            paren = max(0, paren - 1)
            buf.append(ch)
        elif ch == "[":
            bracket += 1
            buf.append(ch)
        elif ch == "]":
            bracket = max(0, bracket - 1)
            buf.append(ch)
        elif ch == "," and paren == 0 and bracket == 0:
            selector = "".join(buf).strip()
            if selector:
                parts.append(selector)
            buf.clear()
        else:
            buf.append(ch)
    selector = "".join(buf).strip()
    if selector:
        parts.append(selector)
    return parts


def _iter_unconditional_css_rules(css_text):
    cleaned = re.sub(r"/\*.*?\*/", "", css_text or "", flags=re.S)
    n = len(cleaned)
    i = 0
    while i < n:
        start = i
        quote = None
        while i < n and (quote or cleaned[i] not in "{;"):
            ch = cleaned[i]
            if quote:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            i += 1
        if i >= n:
            break
        prelude = cleaned[start:i].strip()
        if cleaned[i] == ";":
            i += 1
            continue
        i += 1
        body_start = i
        depth = 1
        quote = None
        while i < n and depth > 0:
            ch = cleaned[i]
            if quote:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
        body = cleaned[body_start:i - 1]
        if prelude and not prelude.startswith("@"):
            yield prelude, body


def _white_space_map(dom):
    ws_map = {}
    for style_tag in dom.find_all("style"):
        if style_tag.find_parent("template") is not None:
            continue
        css_text = style_tag.get_text()
        if "white-space" not in css_text.lower():
            continue
        for prelude, body in _iter_unconditional_css_rules(css_text):
            preserves = _white_space_preserves_newlines(body)
            if preserves is None:
                continue
            for selector in _split_css_selectors(prelude):
                if "::" in selector:
                    continue
                try:
                    matched = dom.select(selector)
                except Exception:
                    continue
                for node in matched:
                    ws_map[id(node)] = preserves
    for node in dom.find_all(style=True):
        preserves = _white_space_preserves_newlines(node.get("style"))
        if preserves is not None:
            ws_map[id(node)] = preserves
    return ws_map


def _preserves_newlines(block, ws_map):
    if not ws_map:
        return False
    node = block
    while node is not None:
        key = id(node)
        if key in ws_map:
            return ws_map[key]
        node = getattr(node, "parent", None)
    return False


def _direct_prose_segments(block, *, preserve_newlines=False):
    """Extract direct own prose segments of a ``<p>`` or ``<li>`` split by ``<br>``.

    Excludes nested lists/tables/code-blocks/quotes and replaces inline ``<code>``
    spans with a neutral placeholder so code tokens never trigger false positives
    while surrounding prose containing inline backticks is still checked.
    """
    segments = []
    buf = []

    def walk(node):
        for child in node.children:
            name = getattr(child, "name", None)
            if name is None:
                text = str(child)
                if preserve_newlines and ("\n" in text or "\r" in text):
                    parts = re.split(r"\r\n|\r|\n", text)
                    buf.append(parts[0])
                    for part in parts[1:]:
                        segments.append("".join(buf))
                        buf.clear()
                        buf.append(part)
                else:
                    buf.append(text)
            elif name == "br":
                segments.append("".join(buf))
                buf.clear()
            elif name == "code":
                buf.append(" ␣ ")
            elif name in _BLOCK_CONTAINERS or name in {"script", "style", "template"}:
                continue
            else:
                walk(child)

    walk(block)
    segments.append("".join(buf))
    out = []
    for seg in segments:
        cleaned = re.sub(r"https?://\S+", " URL ", seg)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned:
            out.append(cleaned)
    return out


_PREFIX_COUNTER_CHARS = frozenset("第表图行列节章号步骤版本vVrR#§")


def _ol_item_number(block):
    """Return the 1-based ordinal of an ``<li>`` inside an ``<ol>``, or ``None``."""
    if block.name != "li":
        return None
    parent = block.parent
    if not parent or parent.name != "ol":
        return None
    try:
        start = int(parent.get("start") or 1)
    except (TypeError, ValueError):
        start = 1
    siblings = parent.find_all("li", recursive=False)
    for offset, sib in enumerate(siblings):
        if sib is block:
            return start + offset
    return None


def inline_numbered_list(block, *, preserve_newlines=False):
    """Return the matched inline-numbering pattern label if ``block`` packs ≥2 numbered items inline."""
    if block.name not in {"p", "li"}:
        return None
    segments = _direct_prose_segments(block, preserve_newlines=preserve_newlines)
    for seg in segments:
        normed = seg.translate(_FULLWIDTH_ASCII)
        for label, pattern in _INLINE_LIST_PATTERNS:
            if pattern.search(normed):
                return label
    # Catch ordered-list missing newline: "1. item one 2. item two" where CommonMark
    # consumes leading "1. " into <ol><li> leaving "2. item two" inline inside item 1.
    ol_num = _ol_item_number(block)
    if ol_num is not None:
        nxt = ol_num + 1
        nxt_re = re.compile(
            rf"(?:[\s;,。]\s*){nxt}(?:\.(?!\d)|[)）、])\s*(?![0-9\s,。;:、)\]】….])\S"
        )
        for seg in segments:
            normed = seg.translate(_FULLWIDTH_ASCII)
            for match in nxt_re.finditer(normed):
                prefix = normed[:match.start()].rstrip()
                if prefix and prefix[-1] in _PREFIX_COUNTER_CHARS:
                    continue
                if len(prefix) >= 2:
                    return f"{ol_num}.…{nxt}.…"
    return None


def inline_list_issues(source, fmt="markdown"):
    """Return only ``LIST.INLINE`` findings for a Markdown/HTML/text document."""
    return [item for item in inspect(source, fmt) if item.startswith("LIST.INLINE ")]


def dense_prose(block):
    """Only measure this paragraph or the direct prose of this item, never its children."""
    parts = []
    for word in block.find_all(string=True):
        if word.find_parent(["p", "li"]) is not block or word.find_parent(["code", "table"]):
            continue
        parts.append(str(word))
    value = re.sub(r"https?://\S+", "", "".join(parts))
    sentences = re.findall(r"[。！？!?]+|(?<!\d)\.(?=\s|$)", value)
    return len(re.sub(r"\s+", "", value)) >= 120 and len(sentences) >= 3


def metric(label):
    name = re.sub(r"\([^()]*\)", "", normalized(label)).strip()
    if RATIO_LABEL.fullmatch(name):
        return "ratio"
    if PRICE_LABEL.fullmatch(name):
        return "price"
    if VOLUME_LABEL.fullmatch(name):
        return "volume"
    if name in ("占比", "占整机", "购买占比", "配套购买占比"):
        return "percent"
    return None


def currency(value):
    for name, pattern in (("USD", r"US\$|USD|美元"), ("HKD", r"HK\$|HKD|港元"),
                          ("EUR", r"€|EUR|欧元"), ("GBP", r"£|GBP|英镑"),
                          ("CNY", r"¥|CNY|RMB|人民币|元")):
        if re.search(pattern, value, re.I):
            return name
    return None


def numeric_problem(kind, value, label, cell):
    if value in ("", "—", "–"):
        return None
    if cell.find("a") or cell.find(["ul", "ol"]) or re.search(r"https?://", value):
        return "数值格只放结论；来源移到依据列或原件。"
    if kind == "price":
        match = MONEY.fullmatch(value)
        if not match:
            return "每个规格给一个价格或成本；型号、取值依据放在对应字段。"
        if not (match["before"] or match["after"] or re.search(CURRENCY, normalized(label), re.I)):
            return "在数值或表头标明币种。"
        header_currency, cell_currency = currency(label), currency(value)
        if header_currency and cell_currency and header_currency != cell_currency:
            return "格内币种与表头不一致。"
    if kind == "ratio" and not re.fullmatch(r"\d+(?:\.\d)?\s*[:∶]\s*1", value):
        return "售价成本比写成一个数比 1，最多保留一位小数。"
    if kind == "percent" and not re.fullmatch(NUMBER + r"\s*%", value):
        if not ("%" in label and re.fullmatch(NUMBER, value)):
            return "占比给出一个百分数。"
    if kind == "volume":
        match = COUNT.fullmatch(value)
        if not match or not (match[1] or re.search(r"[套件个台只顶组份]", label)):
            return "年量给出一个数量及单位，占比可同格放在括号中。"
    return None


def wording_notes(value):
    for match in re.finditer(r"进行(?:了)?(?:核对|确认|检查|验证|更新|处理)(?:工作|操作|动作)|实施推进落实|交付确认执行", value):
        yield f"“{match[0]}”可改为谁做了什么。保留判断所需条件。"


def prose_findings(markdown):
    """Review explanatory paragraphs in Markdown. Leave quotations, code and tables alone."""

    lines = markdown.splitlines(keepends=True)
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is not None:
            lines[:end + 1] = ["\n"] * (end + 1)
    tokens = MarkdownIt("commonmark").enable("table").parse("".join(lines))
    previous = None
    for index, token in enumerate(tokens):
        if token.type != "paragraph_open" or token.level != 0:
            continue
        inline = tokens[index + 1]
        first, last = inline.map
        original = inline.content.strip()
        if previous:
            prior_text, prior_end = previous
            if original == prior_text and not any(line.strip() for line in lines[prior_end:first]):
                yield ("error", first + 1, "相邻两段完全相同，保留一段。")
        previous = original, last
        # Only prose is reviewed. A code identifier or URL cannot trigger a wording suggestion.
        visible = "".join(child.content if child.type == "text" else " " for child in inline.children)
        for suggestion in wording_notes(visible):
            yield ("review", first + 1, suggestion)


def inspect(source, fmt="markdown", *, review=None, file_mode=False):
    raw_source = source
    if fmt != "html":
        # Metadata, verbatim quotations and code are not editorial output.
        source = re.sub(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|$)", "", source, count=1, flags=re.S)
        source = MarkdownIt("commonmark", {"html": True}).enable("table").render(source)
    dom = BeautifulSoup(source, "html.parser")
    ws_map = _white_space_map(dom)
    for ignored in dom.select("script,style,template,head,pre,blockquote,[hidden]"):
        if ignored.parent is not None:
            ignored.replace_with(dom.new_tag("hr"))
    findings = []
    def add(rule, position, detail):
        findings.append(f"{rule} {position} · {detail}")

    for ti, table in enumerate(dom.find_all("table"), 1):
        rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
        if not rows:
            continue
        headers = [text_of(c) for c in rows[0].find_all(["th", "td"], recursive=False)]
        # A spanning cell is not a reliable column label for subsequent values.
        aligned = all(c.get("colspan", "1") == "1" and c.get("rowspan", "1") == "1"
                      for tr in rows for c in tr.find_all(["th", "td"], recursive=False))
        matrix = bool(headers and headers[0] in {"对比项", "指标", "项目", "参数", "Item", "Metric"})
        for ri, row in enumerate(rows[1:], 2):
            cells = row.find_all(["td", "th"], recursive=False)
            if not cells:
                continue
            row_label = text_of(cells[0])
            for ci, cell in enumerate(cells):
                if cell.find("table"):
                    continue
                column = headers[ci] if aligned and ci < len(headers) else ""
                label = row_label if ci and matrix and metric(row_label) else column
                kind = metric(label)
                if kind:
                    problem = numeric_problem(kind, text_of(cell), label, cell)
                    if problem:
                        add("TABLE.VALUE", f"表{ti} 行{ri} 列{ci+1}", problem)
        sibling = table.find_next_sibling()
        if not sibling and table.parent.name == "div" and "table-wrap" in table.parent.get("class", []):
            sibling = table.parent.find_next_sibling()
        if sibling and sibling.name == "p":
            recap = re.sub(r"^(?:说明|注|小结|结论)[:：]\s*", "", text_of(sibling)).rstrip("。")
            if recap and any(recap == text_of(cell).rstrip("。") for cell in table.select("td")):
                add("TABLE.REPEAT", f"表{ti} 后", "删除逐字复述数据格的段落，图注和读数所需条件可保留。")

    for index, group in enumerate(dom.find_all(["ol", "ul"]), 1):
        seen = set()
        for position, item in enumerate(group.find_all("li", recursive=False), 1):
            current = text_of(item)
            place = f"列表{index} 项{position}"
            if not current and not item.find(["img", "video", "audio", "input"]):
                add("LIST.EMPTY", place, "空列表项删掉或写入结果。")
            elif current and current in seen and not item.find(["img", "a", "code"]):
                add("LIST.REPEAT", place, "同组有完全重复的条目。")
            seen.add(current)

    for index, figure in enumerate(dom.find_all("figure"), 1):
        if figure.find(["img", "svg", "video"]) and not figure.find_parent("table"):
            caption = figure.find("figcaption")
            legend = figure.select_one(".legend, .caption")
            if not (caption and text_of(caption) or legend and text_of(legend)
                    or figure.get("role") in {"none", "presentation"}):
                add("FIGURE.CAPTION", f"图{index}", "为独立图配可见图注或图例，点明画面、线型或测量条件。")

    for index, picture in enumerate(dom.select("p > img:only-child"), 1):
        paragraph = picture.parent
        if paragraph.find_parent(["figure", "table", "li"]) or text_of(paragraph):
            continue
        if picture.get("role") in {"none", "presentation"} or picture.get("alt") == "":
            continue
        following = paragraph.find_next_sibling()
        described = [dom.find(id=key) for key in picture.get("aria-describedby", "").split()]
        if any(node and text_of(node) for node in described):
            continue
        if following and (following.select_one("em") or set(following.get("class", [])) & {"caption", "legend"}
                          or re.match(r"^(?:图(?:注|例|\s*\d+)|说明)\s*[:：.、\s]", text_of(following))):
            continue
        add("FIGURE.CAPTION", f"独立图片{index}", "图下补可见的图注或图例。")

    for index, block in enumerate(dom.find_all(["p", "li", "td", "h1", "h2", "h3"]), 1):
        value = text_of(block)
        if review is not None and block.name in {"li", "p"} and dense_prose(block):
            review.append(f"PROSE.DENSE 文本块{index} · 若同时说明证据、判断和动作，请按问题分段或加二级列表。")
        if review is not None and block.name in {"li", "p"} and not block.find(["code", "p", "ul", "ol"]):
            note = next(wording_notes(value), None)
            if note:
                review.append(f"措辞建议 段落{index} · {note}")
        if APPROVAL_LABEL.fullmatch(value) and not block.find("code"):
            add("STATUS.AMBIGUOUS", f"文本块{index}", "写原单能证明的具体状态，如草稿已保存、已提交或已到账。")
        if block.name in {"p", "li"}:
            inline_kind = inline_numbered_list(block, preserve_newlines=_preserves_newlines(block, ws_map))
            if inline_kind:
                pos_label = f"段落{index}" if block.name == "p" else f"列表项{index}"
                add(
                    "LIST.INLINE",
                    pos_label,
                    f"同一段落或列表项内堆叠多个序号项（{inline_kind}）；请将每个序号项单独换行成二级列表或独立段落。",
                )
        if block.name == "p":
            previous = block.find_previous_sibling()
            if value and previous and previous.name == "p" and value == text_of(previous) and str(block) == str(previous):
                add("PROSE.REPEAT", f"段落{index}", "相邻两段完全相同。")
    if file_mode and fmt in {"html", "markdown"}:
        from file_annotation_lint import check_document_annotations

        doc_ann = check_document_annotations(raw_source, fmt=fmt, include_tables=True)
        for item in doc_ann["issues"]:
            if item not in findings:
                findings.append(item)
    return findings


def write_checked(target, payload):
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix="."+target.name+".")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        if target.exists():
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", type=Path, help="UTF-8 原稿；省略时从标准输入读取")
    parser.add_argument("--format", choices=("text", "markdown", "html"))
    parser.add_argument("--review", action="store_true", help="同时列出供作者判断的措辞建议")
    parser.add_argument("--file-mode", action="store_true", help="启用文件级禁注释与禁解释性旁白拦截（对话回复勿开）")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--emit", action="store_true", help="通过后原字节输出")
    action.add_argument("--write", type=Path, help="通过后以原字节替换指定正式文本文件")
    args = parser.parse_args(argv)
    dest_fmt = PARSERS.get(args.write.suffix.lower()) if args.write else None
    if args.write and (not dest_fmt or (args.format and (args.format == "html") != (dest_fmt == "html"))):
        parser.error("输出文件须是与检查格式相符的 Markdown、TXT 或 HTML")
    fmt = args.format or dest_fmt or (PARSERS.get(args.file.suffix.lower()) if args.file else "markdown")
    if not fmt:
        parser.error("请选择文字格式；代码不参与此项检查")
    data = args.file.read_bytes() if args.file else sys.stdin.buffer.read()
    review = [] if args.review else None
    findings = inspect(data.decode("utf-8-sig"), fmt, review=review, file_mode=bool(args.file_mode or args.write))
    for suggestion in review or []:
        print(suggestion, file=sys.stderr)
    if findings:
        print("\n".join(findings), file=sys.stderr)
        return 1
    if args.emit:
        sys.stdout.buffer.write(data)
    elif args.write:
        write_checked(args.write, data)
    return 0


if __name__ == "__main__":
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
