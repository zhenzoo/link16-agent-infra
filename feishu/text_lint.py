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
_DISPLAY_RE = re.compile(r"(?<![a-zA-Z0-9_-])display\s*:\s*([a-z-]+)", re.I)
_FLEX_DIR_RE = re.compile(r"(?<![a-zA-Z0-9_-])flex-direction\s*:\s*([a-z-]+)", re.I)
_GRID_CONTAINER_DISPLAYS = frozenset({"grid", "inline-grid"})
_BLOCK_CHILD_DISPLAYS = frozenset({"block", "list-item", "table-row", "flex", "grid"})
_INACTIVE_DIFF_CLASSES = frozenset({
    "diff-old", "diff-del-text", "diff-del-note", "diff-tag", "diff-badge-add", "diff-badge-del",
})
_SEGMENT_BREAK_TAGS = frozenset({
    "p", "div", "small", "dl", "dt", "dd", "h3", "h4", "h5", "h6", "section", "article",
})
_EXEMPT_CELL_COL_RE = re.compile(
    r"^(?:备注|说明|附注|注释|依据|改动依据|来源|参考来源|原因|删减原因|"
    r"变更摘要|变更说明|改动说明|场景说明|背景说明|评审结论|待办|待确认|"
    r"核心内容摘要|核心情况|摘要|内容摘要|建议[／/]待问|主要看什么|已解决部分[／/]仍待处理|"
    r"Notes?|Remarks?|Rationale|Basis|Explanation|Changelog|Summary)$",
    re.I,
)
_CHANGELOG_HDR_RE = re.compile(r"(?:变更摘要|变更记录|修改记录|修订记录)")
_SPEC_MATRIX_HDR_RE = re.compile(
    r"^(?:item|对比项|指标|项目|参数|规格项|配置项|规格|部件|配件|特性|metric|spec|feature)$",
    re.I,
)
_INSTALL_LABEL_RE = re.compile(
    r"(?:安装方式|架设方式|挂载方式|固定方式|布线方式|走线方式|"
    r"(?:^|[\s／/·•\-])[^\s，,。；;：:]{0,12}(?:安装|挂载|走线)(?:$|[\s／/·•（(]))"
)
_INSTALL_EXCLUDE_RE = re.compile(r"(?:时$|固件|应用|软件|驱动|系统|App)", re.I)
_STEP_ARROW_RE = re.compile(r"(?:→|->|⇒)")
_PAREN_SPAN_RE = re.compile(r"[（(][^（）()]*[）)]")
_QUOTE_SPAN_RE = re.compile(r"「[^「」]*」|『[^『』]*』|“[^“”]*”|\"[^\"\n]*\"")
_UNICODE_BULLET_LINE_RE = re.compile(r"^([ \t]*)[•◦▪▫‣⁃][ \t]+(.*)$")
_FENCE_LINE_RE = re.compile(r"^[ \t]*(```+|~~~+)")
_TOPIC_COLON_PREFIX_RE = re.compile(r"^[^\s，。！？；：:]{2,18}[：:]\s*\S{4,}")
_BOARD_OR_META_LINE_RE = re.compile(
    r"^(?:🧭|✅|🔄|⏳|⏸|⏱|📌|📄|🖼|🎬|⚠️|https?://|file:///|[A-Za-z]:[/\\]|图(?:注|例)\s*[：:]|说明\s*[：:])"
)
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?]+|(?<!\d)\.(?=\s|$)")
_INTERNAL_STRUCT_RE = re.compile(r"[：:+＋→]|->")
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


def _css_layout_break_ids(dom):
    container_breaks = set()
    node_breaks = set()

    def apply_decl(node, decl):
        displays = _DISPLAY_RE.findall(decl or "")
        if not displays:
            return
        value = displays[-1].lower()
        if value in _GRID_CONTAINER_DISPLAYS:
            container_breaks.add(id(node))
            node_breaks.add(id(node))
        elif value == "flex":
            dirs = _FLEX_DIR_RE.findall(decl or "")
            if dirs and dirs[-1].lower().startswith("column"):
                container_breaks.add(id(node))
            node_breaks.add(id(node))
        elif value in _BLOCK_CHILD_DISPLAYS:
            node_breaks.add(id(node))

    for style_tag in dom.find_all("style"):
        if style_tag.find_parent("template") is not None:
            continue
        css_text = style_tag.get_text()
        if "display" not in css_text.lower():
            continue
        for prelude, body in _iter_unconditional_css_rules(css_text):
            if not _DISPLAY_RE.search(body):
                continue
            for selector in _split_css_selectors(prelude):
                if "::" in selector:
                    continue
                try:
                    matched = dom.select(selector)
                except Exception:
                    continue
                for node in matched:
                    apply_decl(node, body)
    for node in dom.find_all(style=True):
        apply_decl(node, node.get("style"))
    return container_breaks, node_breaks


def _is_inactive_diff(node):
    if getattr(node, "name", None) == "del":
        return True
    if not hasattr(node, "get"):
        return False
    classes = set(node.get("class") or [])
    return bool(classes & _INACTIVE_DIFF_CLASSES)


def _inside_inactive_or_banner(node):
    cur = node
    while cur is not None:
        if _is_inactive_diff(cur):
            return True
        if hasattr(cur, "get"):
            classes = set(cur.get("class") or [])
            if "review-banner" in classes or "diff-row-del" in classes:
                return True
        cur = getattr(cur, "parent", None)
    return False


def _active_text(node):
    parts = []

    def walk(el):
        for child in el.children:
            name = getattr(child, "name", None)
            if name is None:
                parts.append(str(child))
            elif name in {"script", "style", "template"} or _is_inactive_diff(child):
                continue
            else:
                walk(child)

    walk(node)
    return normalized(re.sub(r"\s+", " ", "".join(parts)))


def _direct_prose_segments(block, *, preserve_newlines=False, container_breaks=None, node_breaks=None):
    """Extract direct own prose segments of a ``<p>``, ``<li>`` or ``<td>`` split by line/block breaks.

    Excludes nested lists/tables/code-blocks/quotes/inactive-diff spans and replaces
    inline ``<code>`` spans with a neutral placeholder so code tokens never trigger
    false positives while surrounding prose containing inline backticks is still checked.
    """
    c_breaks = container_breaks or ()
    n_breaks = node_breaks or ()
    segments = []
    buf = []

    def flush():
        if buf:
            segments.append("".join(buf))
            buf.clear()

    def walk(node):
        split_children = id(node) in c_breaks
        for child in node.children:
            name = getattr(child, "name", None)
            if name is None:
                text = str(child)
                if preserve_newlines and ("\n" in text or "\r" in text):
                    parts = re.split(r"\r\n|\r|\n", text)
                    buf.append(parts[0])
                    for part in parts[1:]:
                        flush()
                        buf.append(part)
                else:
                    buf.append(text)
            elif name == "br":
                flush()
            elif name == "code":
                buf.append(" ␣ ")
            elif (
                name in _BLOCK_CONTAINERS
                or name in {"script", "style", "template"}
                or _is_inactive_diff(child)
            ):
                flush()
                continue
            elif split_children or name in _SEGMENT_BREAK_TAGS or id(child) in n_breaks:
                flush()
                walk(child)
                flush()
            else:
                walk(child)

    walk(block)
    flush()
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


def inline_numbered_list(block, *, preserve_newlines=False, container_breaks=None, node_breaks=None):
    """Return the matched inline-numbering pattern label if ``block`` packs ≥2 numbered items inline."""
    if block.name not in {"p", "li", "td", "th"}:
        return None
    segments = _direct_prose_segments(
        block,
        preserve_newlines=preserve_newlines,
        container_breaks=container_breaks,
        node_breaks=node_breaks,
    )
    for seg in segments:
        normed = seg.translate(_FULLWIDTH_ASCII)
        for label, pattern in _INLINE_LIST_PATTERNS:
            if pattern.search(normed):
                return label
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


def _extract_td_segments(td, container_breaks, node_breaks, preserve_newlines=False):
    multi_lists = set()
    for lst in td.find_all(["ul", "ol"]):
        parent_list = lst.find_parent(["ul", "ol"])
        if parent_list is not None and parent_list.find_parent(["td", "th"]) is td:
            continue
        if _is_inactive_diff(lst):
            continue
        items = [
            li for li in lst.find_all("li", recursive=False)
            if not _is_inactive_diff(li) and _active_text(li)
        ]
        if len(items) >= 2:
            multi_lists.add(id(lst))

    flat_segments = []
    bullet_segments = []
    buf = []

    def flush(target):
        if not buf:
            return
        raw = "".join(buf)
        buf.clear()
        cleaned = re.sub(r"https?://\S+", " ", raw)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned:
            target.append(cleaned)

    def walk(node, target):
        split_children = id(node) in container_breaks
        for child in node.children:
            name = getattr(child, "name", None)
            if name is None:
                text = str(child)
                if preserve_newlines and ("\n" in text or "\r" in text):
                    parts = re.split(r"\r\n|\r|\n", text)
                    buf.append(parts[0])
                    for part in parts[1:]:
                        flush(target)
                        buf.append(part)
                else:
                    buf.append(text)
            elif name == "br":
                flush(target)
            elif name == "code":
                buf.append(" ")
            elif name in {"table", "pre", "blockquote", "script", "style", "template"} or _is_inactive_diff(child):
                flush(target)
                continue
            elif id(child) in multi_lists:
                flush(target)
                for li in child.find_all("li", recursive=False):
                    if _is_inactive_diff(li):
                        continue
                    walk(li, bullet_segments)
                    flush(bullet_segments)
            elif (
                split_children
                or name in _SEGMENT_BREAK_TAGS
                or name in {"ul", "ol", "li"}
                or id(child) in node_breaks
            ):
                flush(target)
                walk(child, target)
                flush(target)
            else:
                walk(child, target)

    walk(td, flat_segments)
    flush(flat_segments)
    return flat_segments, bullet_segments


def _expand_active_headers(row):
    headers = []
    for cell in row.find_all(["th", "td"], recursive=False):
        label = _active_text(cell)
        try:
            span = max(1, int(cell.get("colspan") or 1))
        except (TypeError, ValueError):
            span = 1
        headers.extend([label] * span)
    return headers


def _inspect_html_table_cells_dom(dom, ws_map, container_breaks, node_breaks):
    issues = []
    hits = []
    tables_checked = 0
    cells_checked = 0
    counts = {"install_prose": 0, "unbulleted": 0, "verbose": 0}

    for ti, table in enumerate(dom.find_all("table"), 1):
        if table.find_parent("table") is not None:
            continue
        if _inside_inactive_or_banner(table):
            continue
        sec = table.find_parent("section")
        if sec and str(sec.get("id") or "").startswith("changes-"):
            continue
        rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
        if len(rows) < 2:
            continue
        headers = _expand_active_headers(rows[0])
        if any(_CHANGELOG_HDR_RE.search(h) for h in headers):
            continue
        is_matrix = bool(headers and _SPEC_MATRIX_HDR_RE.match(headers[0]))
        tables_checked += 1
        span_rem = {}
        row_label = ""
        row_anchor_id = ""
        for ri, tr in enumerate(rows[1:], 2):
            if "diff-row-del" in (tr.get("class") or []):
                continue
            cells = tr.find_all(["td", "th"], recursive=False)
            col = 0
            for td in cells:
                while span_rem.get(col, 0) > 0:
                    span_rem[col] -= 1
                    col += 1
                try:
                    cs = max(1, int(td.get("colspan") or 1))
                except (TypeError, ValueError):
                    cs = 1
                try:
                    rs = max(1, int(td.get("rowspan") or 1))
                except (TypeError, ValueError):
                    rs = 1
                if col == 0:
                    row_label = _active_text(td)[:40]
                    row_anchor_id = str(td.get("id") or tr.get("id") or "")
                col_hdr = headers[col] if col < len(headers) else ""
                for k in range(col, col + cs):
                    if rs > 1:
                        span_rem[k] = rs - 1
                col_start = col + 1
                col_idx = col
                col += cs
                if _EXEMPT_CELL_COL_RE.match(col_hdr) or td.find("table") is not None:
                    continue
                cells_checked += 1
                flat_segs, bullet_segs = _extract_td_segments(
                    td, container_breaks, node_breaks, _preserves_newlines(td, ws_map)
                )
                is_install = (
                    bool(_INSTALL_LABEL_RE.search(row_label) or _INSTALL_LABEL_RE.search(col_hdr))
                    and not bool(_INSTALL_EXCLUDE_RE.search(row_label))
                )

                def _loc():
                    loc = f"表{ti} 行{ri} 列{col_start}"
                    if col_hdr:
                        loc += f"（{col_hdr}）"
                    if row_label:
                        loc += f"「{row_label[:24]}」"
                    if row_anchor_id:
                        loc += f" #{row_anchor_id}"
                    return loc

                for seg in flat_segs:
                    nchars = len(re.sub(r"\s+", "", seg))
                    if nchars < 15:
                        continue
                    no_paren = _PAREN_SPAN_RE.sub("", seg)
                    sents = [s.strip() for s in re.split(r"[。！？!?]+", no_paren) if s.strip()]
                    ms_semis = max((s.count("；") + s.count(";") for s in sents), default=0)
                    ms_cl = max(
                        (len([x for x in re.split(r"[；;，,]+", s) if x.strip()]) for s in sents),
                        default=0,
                    )
                    arrows = len(_STEP_ARROW_RE.findall(no_paren))
                    if is_install and (
                        (arrows >= 2 and nchars >= 15)
                        or (ms_semis >= 2 and nchars >= 35)
                        or (ms_cl >= 3 and nchars >= 45)
                    ):
                        counts["install_prose"] += 1
                        loc = _loc()
                        detail = (
                            f"{arrows} 步箭头串接"
                            if arrows >= 2
                            else f"{ms_semis} 个分号／{ms_cl} 个分句"
                        )
                        issues.append(
                            f"TABLE.CELL_INSTALL_PROSE {loc} · 安装／挂载说明连成一长句（{nchars} 字，{detail}）；"
                            "请拆成 <ul><li> 结构化要点或逐条换行，勿将安装步骤、位置、规格与示例型号混在一行。"
                        )
                        hits.append({
                            "rule": "TABLE.CELL_INSTALL_PROSE",
                            "table": ti,
                            "row": ri,
                            "col": col_start,
                            "column_header": col_hdr,
                            "row_label": row_label,
                            "chars": nchars,
                            "snippet": seg[:80],
                        })
                    elif (
                        (ms_semis >= 3 and nchars >= 50)
                        or (is_matrix and col_idx > 0 and ms_semis >= 2 and nchars >= 55)
                        or (is_matrix and col_idx > 0 and ms_semis >= 1 and ms_cl >= 3 and nchars >= 60)
                    ):
                        counts["unbulleted"] += 1
                        loc = _loc()
                        issues.append(
                            f"TABLE.CELL_UNBULLETED {loc} · 单元格在同一行堆砌多项并列规格／条件（{nchars} 字，{ms_semis} 个分号／{ms_cl} 个分句）；"
                            "请拆成 <ul><li> 结构化要点、换行分项或拆行。"
                        )
                        hits.append({
                            "rule": "TABLE.CELL_UNBULLETED",
                            "table": ti,
                            "row": ri,
                            "col": col_start,
                            "column_header": col_hdr,
                            "row_label": row_label,
                            "chars": nchars,
                            "snippet": seg[:80],
                        })
                    elif nchars >= 180 or (len(sents) >= 3 and nchars >= 130):
                        counts["verbose"] += 1
                        loc = _loc()
                        issues.append(
                            f"TABLE.CELL_VERBOSE {loc} · 单元格单段叙述过长（{nchars} 字，{len(sents)} 句）；"
                            "请精简为短规格结论或拆成 <ul><li> 要点，背景解释留对话。"
                        )
                        hits.append({
                            "rule": "TABLE.CELL_VERBOSE",
                            "table": ti,
                            "row": ri,
                            "col": col_start,
                            "column_header": col_hdr,
                            "row_label": row_label,
                            "chars": nchars,
                            "snippet": seg[:80],
                        })

                for seg in bullet_segs:
                    nchars = len(re.sub(r"\s+", "", seg))
                    no_paren = _PAREN_SPAN_RE.sub("", seg)
                    sents = [s.strip() for s in re.split(r"[。！？!?]+", no_paren) if s.strip()]
                    if nchars >= 180 or (len(sents) >= 3 and nchars >= 130):
                        counts["verbose"] += 1
                        loc = _loc()
                        issues.append(
                            f"TABLE.CELL_VERBOSE {loc} · 单元格内单条列表项叙述过长（{nchars} 字，{len(sents)} 句）；"
                            "请精简为短规格结论或继续拆条，背景解释留对话。"
                        )
                        hits.append({
                            "rule": "TABLE.CELL_VERBOSE",
                            "table": ti,
                            "row": ri,
                            "col": col_start,
                            "column_header": col_hdr,
                            "row_label": row_label,
                            "chars": nchars,
                            "snippet": seg[:80],
                        })

    return {
        "issues": issues,
        "hits": hits,
        "stats": {
            "tables_checked": tables_checked,
            "cells_checked": cells_checked,
            **counts,
            "total_violations": len(issues),
        },
    }


def check_html_table_cells(source, *, source_label="<html-input>"):
    dom = BeautifulSoup(source, "html.parser")
    ws_map = _white_space_map(dom)
    container_breaks, node_breaks = _css_layout_break_ids(dom)
    for ignored in dom.select("script,style,template,head,pre,blockquote,[hidden]"):
        if ignored.parent is not None:
            ignored.replace_with(dom.new_tag("hr"))
    res = _inspect_html_table_cells_dom(dom, ws_map, container_breaks, node_breaks)
    return {
        "ok": len(res["issues"]) == 0,
        "mode": "html-table-cells",
        "file": source_label,
        "stats": res["stats"],
        "hits": res["hits"],
        "issues": res["issues"],
        "covers": (
            "HTML 非备注／非变更记录表格单元格的现行有效正文（自动剔除 SOP-153 .diff-old／<del>／.review-banner、"
            "代码块、逐字引文与 URL，识别 <ul><li> 多要点、CSS grid／column-flex 与 <br> 换行分段）"
        ),
        "caught": (
            "安装／挂载／走线格将多步动作、位置、规格与示例型号连成一长句（TABLE.CELL_INSTALL_PROSE）、"
            "规格矩阵格在同一行堆砌多项分号／逗号并列条款未拆 <ul><li>（TABLE.CELL_UNBULLETED）、"
            "单格单段 ≥180 字或 ≥130 字且 ≥3 句的大段整句叙述（TABLE.CELL_VERBOSE），以及单条假 <ul><li> 绕过"
        ),
        "judge": (
            "确定性 HTML 表格单元格结构与冗长门禁：放行简洁单规格格、结构化多条 <ul><li> 要点、CSS 网格键值卡、"
            "纯代码／逐字引文与显式备注／摘要列；规格数值准确度与业务取舍仍由作者与主人核原件裁决。"
        ),
    }


def inline_list_issues(source, fmt="markdown"):
    """Return only ``LIST.INLINE`` findings for a Markdown/HTML/text document."""
    return [item for item in inspect(source, fmt) if item.startswith("LIST.INLINE ")]


def _normalize_unicode_bullets(markdown):
    out = []
    fence = None
    for line in (markdown or "").splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        eol = line[len(stripped):]
        fm = _FENCE_LINE_RE.match(stripped)
        if fm:
            marker = fm.group(1)[0]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            out.append(line)
            continue
        if fence is not None or stripped.lstrip().startswith(">"):
            out.append(line)
            continue
        bm = _UNICODE_BULLET_LINE_RE.match(stripped)
        if bm:
            out.append(f"{bm.group(1)}- {bm.group(2)}{eol}")
        else:
            out.append(line)
    return "".join(out)


def _strip_quotes(value):
    prev = None
    cur = value or ""
    for _ in range(3):
        if cur == prev:
            break
        prev = cur
        cur = _QUOTE_SPAN_RE.sub(" ", cur)
    return cur


def _strip_parens(value):
    prev = None
    cur = value or ""
    for _ in range(3):
        if cur == prev:
            break
        prev = cur
        cur = _PAREN_SPAN_RE.sub(" ", cur)
    return cur


def _sentence_count(value):
    cleaned = _strip_quotes(re.sub(r"https?://\S+", " ", value or ""))
    cleaned = re.sub(r"␣", " ", cleaned)
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(cleaned) if re.sub(r"[\s,，；;：:·\-—]+", "", p)]
    return len(parts)


def _flat_stack_problem(block, *, preserve_newlines=False, container_breaks=None, node_breaks=None):
    if block.name not in {"p", "li"}:
        return None
    segments = _direct_prose_segments(
        block,
        preserve_newlines=preserve_newlines,
        container_breaks=container_breaks,
        node_breaks=node_breaks,
    )
    for seg in segments:
        if _BOARD_OR_META_LINE_RE.match(seg):
            continue
        body = _strip_parens(_strip_quotes(seg))
        semi_parts = [p.strip() for p in re.split(r"[；;]+", body) if p.strip()]
        if len(semi_parts) >= 4:
            real_clauses = [
                p for p in semi_parts
                if len(re.sub(r"[\s␣]+", "", p)) >= 4
                or ("␣" in p and len(re.sub(r"[\s␣]+", "", p)) >= 2)
            ]
            if len(real_clauses) >= 4:
                return ("分号", len(real_clauses))
        for clause in re.split(r"[。！？!?；;]+", body):
            if clause.count("、") < 3:
                continue
            raw_items = [item.strip() for item in clause.split("、") if item.strip()]
            if len(raw_items) < 4:
                continue
            trimmed = list(raw_items)
            first = trimmed[0]
            if "：" in first:
                trimmed[0] = first.rsplit("：", 1)[-1].strip()
            elif ":" in first:
                trimmed[0] = first.rsplit(":", 1)[-1].strip()
            trimmed[-1] = re.split(r"[，,]", trimmed[-1], maxsplit=1)[0].strip()
            plain_lens = [len(re.sub(r"[\s␣]+", "", item)) for item in trimmed]
            non_code_items = sum(1 for n in plain_lens if n >= 2)
            long_items = sum(1 for n in plain_lens if n >= 8)
            structured_items = sum(
                1 for item, n in zip(trimmed, plain_lens)
                if n >= 5 and _INTERNAL_STRUCT_RE.search(item)
            )
            if (
                long_items >= 4
                or (structured_items >= 3 and len(trimmed) >= 4)
                or (len(trimmed) >= 8 and non_code_items >= 6)
            ):
                return ("顿号", len(trimmed))
    return None


def _leading_bold_label(block):
    for child in block.children:
        name = getattr(child, "name", None)
        if name is None:
            if str(child).strip():
                return None
            continue
        if name in {"strong", "b"}:
            label = text_of(child)
            return label if len(label) >= 2 else None
        return None
    return None


def _is_topic_paragraph(block):
    if block.name != "p":
        return False
    raw = text_of(block)
    if not raw or _BOARD_OR_META_LINE_RE.match(raw):
        return False
    bold = _leading_bold_label(block)
    if bold:
        rest = raw[len(bold):].strip()
        if len(rest) >= 6:
            return True
    return bool(_TOPIC_COLON_PREFIX_RE.match(raw))


def _flat_list_item_problem(block):
    if block.name != "li" or block.find(["ul", "ol"]) is not None:
        return None
    segments = _direct_prose_segments(block)
    if not segments:
        return None
    joined = " ".join(segments)
    if _BOARD_OR_META_LINE_RE.match(joined):
        return None
    bold = _leading_bold_label(block)
    if bold:
        after_bold = joined[len(bold):].lstrip("：:。！？!?. \t") if joined.startswith(bold) else joined
        body_sents = _sentence_count(after_bold)
        if body_sents >= 3:
            return (bold[:24], body_sents)
        return None
    total_sents = _sentence_count(joined)
    if total_sents >= 4:
        return (joined[:24], total_sents)
    return None


def _inspect_markdown_hierarchy(dom, add):
    has_any_list_or_table = bool(dom.find(["ul", "ol", "table"]))
    checked_p_ids = set()
    for parent in [dom] + dom.find_all(["div", "section", "article", "main", "body"]):
        children = [c for c in parent.children if getattr(c, "name", None) is not None]
        i = 0
        while i < len(children):
            if children[i].name != "p" or children[i].find_parent(["li", "table", "blockquote", "pre", "figure"]):
                i += 1
                continue
            run = []
            while i < len(children) and children[i].name == "p":
                run.append(children[i])
                i += 1
            if len(run) < 3 or any(id(p) in checked_p_ids for p in run):
                continue
            for p in run:
                checked_p_ids.add(id(p))
            topic_run = []
            for p in run:
                if _is_topic_paragraph(p):
                    topic_run.append(p)
                else:
                    if len(topic_run) >= 3:
                        break
                    topic_run = []
            if len(topic_run) >= 3:
                add(
                    "LIST.NO_HIERARCHY",
                    f"连续主题分段({len(topic_run)}段)",
                    f"连续 {len(topic_run)} 个主题用分段平铺、缺少层级结构；请改为多层级缩进的无序列表（bullet points），不要用连续分段替代列表。",
                )
                continue
            if not has_any_list_or_table:
                prose_run = []
                for p in run:
                    raw = text_of(p)
                    if not raw or _BOARD_OR_META_LINE_RE.match(raw):
                        if len(prose_run) >= 3:
                            break
                        prose_run = []
                        continue
                    if _sentence_count(raw) >= 2:
                        prose_run.append(p)
                    else:
                        if len(prose_run) >= 3:
                            break
                        prose_run = []
                if len(prose_run) >= 3 and sum(_sentence_count(text_of(p)) for p in prose_run) >= 6:
                    add(
                        "LIST.NO_HIERARCHY",
                        f"连续大段({len(prose_run)}段)",
                        f"连续 {len(prose_run)} 个多句段落平铺且全文缺少列表层级；请改为多层级缩进的无序列表（bullet points），不要用连续分段替代列表。",
                    )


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
        source = _normalize_unicode_bullets(source)
        source = MarkdownIt("commonmark", {"html": True}).enable("table").render(source)
    dom = BeautifulSoup(source, "html.parser")
    ws_map = _white_space_map(dom)
    container_breaks, node_breaks = _css_layout_break_ids(dom)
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

    if fmt == "html":
        cell_res = _inspect_html_table_cells_dom(dom, ws_map, container_breaks, node_breaks)
        findings.extend(cell_res["issues"])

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

    if fmt != "html":
        _inspect_markdown_hierarchy(dom, add)

    for index, block in enumerate(dom.find_all(["p", "li", "td", "h1", "h2", "h3"]), 1):
        value = text_of(block)
        in_table = block.find_parent("table") is not None
        if review is not None and block.name in {"li", "p"} and not block.find(["code", "p", "ul", "ol"]):
            note = next(wording_notes(value), None)
            if note:
                review.append(f"措辞建议 段落{index} · {note}")
        if APPROVAL_LABEL.fullmatch(value) and not block.find("code"):
            add("STATUS.AMBIGUOUS", f"文本块{index}", "写原单能证明的具体状态，如草稿已保存、已提交或已到账。")
        if block.name in {"p", "li", "td"}:
            if not _inside_inactive_or_banner(block) and not (block.name == "td" and block.find("table")):
                inline_kind = inline_numbered_list(
                    block,
                    preserve_newlines=_preserves_newlines(block, ws_map),
                    container_breaks=container_breaks,
                    node_breaks=node_breaks,
                )
                if inline_kind:
                    pos_label = (
                        f"段落{index}"
                        if block.name == "p"
                        else (f"列表项{index}" if block.name == "li" else f"单元格{index}")
                    )
                    add(
                        "LIST.INLINE",
                        pos_label,
                        f"同一段落、列表项或单元格内堆叠多个序号项（{inline_kind}）；请将每个序号项单独换行并改为多层级缩进列表（bullet points）。",
                    )
        if fmt != "html" and block.name in {"p", "li"} and not in_table and not _inside_inactive_or_banner(block):
            if block.name == "p" and block.find_parent("li") is not None:
                pass
            else:
                stack_hit = _flat_stack_problem(
                    block,
                    preserve_newlines=_preserves_newlines(block, ws_map),
                    container_breaks=container_breaks,
                    node_breaks=node_breaks,
                )
                if stack_hit:
                    sep_label, count = stack_hit
                    pos_label = f"段落{index}" if block.name == "p" else f"列表项{index}"
                    add(
                        "LIST.FLAT_STACK",
                        pos_label,
                        f"同一条内用{sep_label}平铺堆砌了 {count} 个并列子项、缺少层级；请拆为多层级缩进的无序列表（bullet points），不要挤在同一行。",
                    )
                if block.name == "li":
                    flat_li = _flat_list_item_problem(block)
                    if flat_li:
                        lead, sent_count = flat_li
                        add(
                            "LIST.NO_HIERARCHY",
                            f"列表项{index}",
                            f"列表项「{lead}」把 {sent_count} 句明细挤在单层内、缺少子层级；请拆为缩进的二级 bullet points（如 `  - `），不要写成长段单层墙。",
                        )
                elif review is not None and block.name == "p":
                    sents = _sentence_count(value)
                    if sents >= 4 and not _BOARD_OR_META_LINE_RE.match(value):
                        review.append(
                            f"LIST.FLAT_REVIEW 段落{index} · 单段包含 {sents} 句说明；若含并列要点或明细，建议改为多层级缩进的无序列表（bullet points），不要堆成大段。"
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


def inspect_report(source, fmt="markdown", *, review=None, file_mode=False, source_label="<input>"):
    notes = [] if review is None else review
    issues = inspect(source, fmt, review=notes, file_mode=file_mode)
    html_cells = check_html_table_cells(source, source_label=source_label) if fmt == "html" else None
    return {
        "ok": len(issues) == 0,
        "format": fmt,
        "file": source_label,
        "file_mode": bool(file_mode),
        "issues": issues,
        "review": list(notes),
        "stats": {
            "errors": len(issues),
            "review_notes": len(notes),
            **({"html_table_cells": html_cells["stats"]} if html_cells else {}),
        },
        "covers": (
            "Markdown／HTML／纯文本人读稿件：数值格单位与格式（TABLE.VALUE）、表后复述（TABLE.REPEAT）、"
            "空/重复列表项（LIST.EMPTY/REPEAT）、行内多序号堆叠（LIST.INLINE）、"
            "顿号/分号多子项平铺缺层级（LIST.FLAT_STACK）、连续主题分段或单层多句墙缺多层级缩进（LIST.NO_HIERARCHY）、"
            "HTML 表格安装长句/未分点规格/大段叙述（TABLE.CELL_INSTALL_PROSE/UNBULLETED/VERBOSE）、"
            "独立图缺图注（FIGURE.CAPTION）及 --file-mode 全文件禁注释与旁白（不对正文机械卡总字数）"
        ),
        "caught": (
            "连续主题分段平铺代替多层级缩进 bullet points、单条列表项塞入多句明细缺子层级、"
            "单条内用长串详述顿号或 3 个以上分号堆砌并列子项、行内 ①②③/(1)(2)/1. 2. 连写、"
            "HTML 单元格长句/未分点规格/大段叙述、数值格混写区间或缺币种、缺图注与文件注释"
        ),
        "judge": (
            "确定性多层级排版与结构硬门禁：不机械卡正文总字数，放行短答、单句事实、规范多层级缩进无序列表（- /   - 或 • /   ◦）、"
            "纯代码、逐字引文、表格、SOP-153 旧文 .diff-old 与显式备注列；业务事实准确度与工程数值真伪仍由作者与主人核原件裁决。"
        ),
    }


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
    action.add_argument("--json", action="store_true", help="输出结构化 JSON 诊断报告（含 covers/caught/judge）")
    args = parser.parse_args(argv)
    dest_fmt = PARSERS.get(args.write.suffix.lower()) if args.write else None
    if args.write and (not dest_fmt or (args.format and (args.format == "html") != (dest_fmt == "html"))):
        parser.error("输出文件须是与检查格式相符的 Markdown、TXT 或 HTML")
    fmt = args.format or dest_fmt or (PARSERS.get(args.file.suffix.lower()) if args.file else "markdown")
    if not fmt:
        parser.error("请选择文字格式；代码不参与此项检查")
    data = args.file.read_bytes() if args.file else sys.stdin.buffer.read()
    decoded = data.decode("utf-8-sig")
    if args.json:
        import json as _json
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
        report = inspect_report(
            decoded,
            fmt,
            review=[] if args.review else None,
            file_mode=bool(args.file_mode),
            source_label=str(args.file) if args.file else "<stdin>",
        )
        print(_json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1
    review = [] if args.review else None
    findings = inspect(decoded, fmt, review=review, file_mode=bool(args.file_mode or args.write))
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
