#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lightweight formal verification lint for Link16 table/PRD review-diff style (SOP-153)."""
from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup, Tag

FEISHU_DIR = Path(__file__).resolve().parent
if str(FEISHU_DIR) not in sys.path:
    sys.path.insert(0, str(FEISHU_DIR))

STYLE_MARKER_NAME = "link16-review-style"
STYLE_MARKER_VALUE = "table-diff-v1"

_BG_DECL_RE = re.compile(r"background(?:-color)?\s*:\s*([^;}\n]+)", re.I)
_HEX6_RE = re.compile(r"#([0-9a-f]{6})\b", re.I)
_HEX3_RE = re.compile(r"#([0-9a-f]{3})\b", re.I)
_RGB_RE = re.compile(r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})", re.I)
_STRIKE_RE = re.compile(r"text-decoration(?:-line)?\s*:\s*[^;]*line-through", re.I)
_WARM_AMBER_ACCENT_RE = re.compile(r"#(?:c97a00|d6a43a|ecd48a|e2c97e|f3c64f)\b", re.I)

_NUMBERED_ITEM_RE = re.compile(r"^\s*(\d+)[.、]\s+(.+?)\s*$")
_DELETE_KIND_RE = re.compile(r"(?:【|\*\*|\[)?(?:删减|删除|延后|移除|剔除|作废|合并/删减|删减/延后|删减/合并)")
_ADD_KIND_RE = re.compile(r"(?:【|\*\*|\[)?(?:新增|补齐|补增|补充行)")
_OLD_MARKER_RE = re.compile(r"(?:^|\s|[—\-•·*|｜(（])(?:[A-Za-z]?(?:旧|原)|原文|原稿|改前|原定义)\s*[:：]")
_NEW_MARKER_RE = re.compile(r"(?:^|\s|[—\-•·*|｜(（])(?:[A-Za-z]?(?:新|改后)|现改为|改为|新增|补充|新定义)\s*[:：]")
_ARROW_CHANGE_RE = re.compile(r".{2,}(?:→|->|⇒|改为|替换为|调整为).{2,}")
_BASIS_RE = re.compile(
    r"(?:依据|原因与依据|删减原因|改动依据|来源|拍板依据|会议依据)\s*[:：]\s*\S"
    r"|(?:逐字稿|会议纪要|原表\s*r?\d+|批注|拍板|原话|PRD-\d+|验收表|文档)\s*[^\s，。；]*",
)
_BLANK_BEFORE_RE = re.compile(r"(?:原为空|原空白|原未写|首次补写|新补|新增验收|【主人验收】)")

_ATX_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$")
_BOLD_HEADING_RE = re.compile(r"^\s*\*\*([^*\n]{2,80})\*\*\s*$")
_AUTO_DIFF_SECTION_RE = re.compile(
    r"(?:改动对照|修改对照|逐条对照|逐条改动|改动清单|变动对照|评审对照|差异对照|变更对照)"
)

_EXEMPT_ANNOTATION_COL_RE = re.compile(
    r"^(?:备注|说明|附注|注释|依据|改动依据|来源|参考来源|原因|删减原因|"
    r"变更摘要|变更说明|改动说明|场景说明|背景说明|评审结论|待办|待确认|"
    r"建议[／/]待问|主要看什么|已解决部分[／/]仍待处理|"
    r"Notes?|Remarks?|Rationale|Basis|Explanation|Changelog)$",
    re.IGNORECASE,
)
_CHANGELOG_TABLE_HDR_RE = re.compile(r"(?:变更摘要|变更记录|修改记录|修订记录)")
_CELL_PREFIX_ANNOTATION_RE = re.compile(
    r"(?:^|[\n。；;])\s*("
    r"(?:附注|备注|注释|名词解释|科普说明|背景说明|补充说明|口径说明|定义说明|参数说明|来源说明|说明|解释|科普|注|※|\*注|PS)"
    r"|[^\s，,。；;：:()（）]{1,6}(?:说明|解释|备注|附注|注释)"
    r")\s*[：:]",
    re.IGNORECASE,
)
_CELL_PAREN_RE = re.compile(r"[（(]([^（）()]{5,})[）)]")
_CELL_PAREN_ANNOTATION_RE = re.compile(
    r"(?:^(?:注|附注|备注|注释|说明|解释|补充|科普)\s*[：:]"
    r"|(?:详见|参见|见第\s*\d|出自|引自|来源于|来源\s*[：:]|依据\s*[：:]|^依据\s*\S|"
    r"(?:依据|根据).{1,16}(?:纪要|逐字稿|会议|拍板|原表|文档|图纸|邮件|群聊|口述|实测|测算|报告))"
    r"|(?:(?:2D|3D|三维|二维|原始|厂家|供应商)?图纸(?:真值|未列|未写|未标|仅含|标注|提供|说明|口径)|"
    r"取(?:自)?(?:供应商|厂家)?(?:2D|3D|三维|二维)图|"
    r"(?:2D|3D)?(?:机械)?模型中?(?:已计入|提取|导出|测得|读取))"
    r"|(?:按.{1,16}(?:几何)?公式(?:推算|计算|换算|折算)|"
    r"(?:通过|基于|由).{1,16}(?:公式|几何关系|三角函数)(?:推算|计算|换算)|"
    r"为.{1,12}中?(?:已计入|包含|换算后)的?(?:实际|等效|理论))"
    r"|(?:(?:此处|这里|本栏|本格|该项|该值|以上|以下).{0,6}(?:暂|先|仅作|待确认|待核|待补|待补充|待定|说明|解释|标注)|"
    r"(?:具体|细节|口径|分工).{0,6}(?:待确认|待核实|待进一步确认|另议)|"
    r"(?:暂按|先按|原为|旧版为|此前为).{1,16}(?:口径|版本|方案|数值)))"
)

_CLEAN_DIFF_NODE_CLASSES = (
    "cell-diff",
    "diff-inline-box",
    "diff-old",
    "diff-new",
    "diff-tag",
    "diff-legend",
    "diff-chip",
    "diff-swatch",
)
_CLEAN_DIFF_ROW_CLASSES = (
    "diff-row-add",
    "diff-row-del",
    "diff-badge-add",
    "diff-badge-del",
    "diff-del-text",
    "diff-del-note",
)
_CLEAN_DIFF_CSS_TOKENS = (
    ".review-banner",
    ".cell-diff",
    ".diff-inline-box",
    ".diff-old",
    ".diff-new",
    ".diff-tag",
    ".diff-legend",
    ".diff-swatch",
    ".diff-row-add",
    ".diff-row-del",
    ".diff-badge-add",
    ".diff-badge-del",
    ".diff-del-text",
    ".diff-del-note",
)


def _extract_rgb_candidates(css_body: str) -> list[tuple[int, int, int]]:
    out: list[tuple[int, int, int]] = []
    for m in _BG_DECL_RE.finditer(css_body):
        val = m.group(1)
        for hm in _HEX6_RE.finditer(val):
            h = hm.group(1)
            out.append((int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)))
        for hm in _HEX3_RE.finditer(val):
            h = hm.group(1)
            out.append((int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16)))
        for rm in _RGB_RE.finditer(val):
            out.append((int(rm.group(1)), int(rm.group(2)), int(rm.group(3))))
    return out


def _has_bg_hue(css_body: str, hue: str) -> bool:
    """Verify CSS declares a genuine yellow/green/red highlight background."""
    var_tokens = {
        "yellow": ("yellow", "amber", "warn", "mod", "diff"),
        "green": ("green", "add", "ok"),
        "red": ("red", "del", "danger", "err"),
    }[hue]
    for m in _BG_DECL_RE.finditer(css_body):
        low = m.group(1).lower()
        if "var(" in low and any(tok in low for tok in var_tokens):
            return True
    for r, g, b in _extract_rgb_candidates(css_body):
        if hue == "yellow":
            if r >= 220 and g >= 180 and b <= 235 and (r - b) >= 20 and (g - b) >= 15:
                return True
        elif hue == "green":
            if g >= 170 and g > r and g > b and (g - r) >= 8:
                return True
        elif hue == "red":
            if r >= 200 and r > g and r > b and (r - g) >= 12 and abs(g - b) <= 30:
                return True
    return False


def _expand_header_cells(row) -> list[str]:
    headers: list[str] = []
    for cell in row.find_all(["th", "td"], recursive=False):
        label = re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip()
        try:
            span = max(1, int(cell.get("colspan") or 1))
        except (TypeError, ValueError):
            span = 1
        headers.extend([label] * span)
    return headers


def _active_cell_text_for_annotation(td) -> tuple[str, bool]:
    """Return active (non-deleted/non-old) visible text of a cell and whether it came from new diff markup."""
    frag = BeautifulSoup(str(td), "html.parser")
    has_new_diff = bool(frag.select_one(".diff-new, mark"))
    for removed in frag.select(
        ".diff-old, .diff-del-text, .diff-del-note, del, .diff-tag, "
        ".diff-badge-add, .diff-badge-del, code, pre, script, style"
    ):
        removed.decompose()
    return frag.get_text("\n", strip=True), has_new_diff


def check_table_cell_annotations(
    source: str,
    *,
    fmt: str = "html",
    source_label: str = "<table-input>",
) -> dict[str, Any]:
    """Detect banned commentary, definitions, and source asides in spec table cells."""
    rendered = source
    if fmt != "html":
        from markdown_it import MarkdownIt

        rendered = re.sub(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|$)", "", source, count=1, flags=re.S)
        rendered = MarkdownIt("commonmark", {"html": True}).enable("table").render(rendered)

    soup = BeautifulSoup(rendered, "html.parser")
    for ignored in soup.select("script,style,template,head,pre,blockquote,[hidden],.review-banner"):
        ignored.decompose()

    issues: list[str] = []
    hits: list[dict[str, Any]] = []
    tables_checked = 0
    cells_checked = 0

    for ti, table in enumerate(soup.find_all("table"), 1):
        if table.find_parent("table") is not None:
            continue
        sec = table.find_parent("section")
        if sec and str(sec.get("id") or "").startswith("changes-"):
            continue
        rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
        if len(rows) < 2:
            continue
        headers = _expand_header_cells(rows[0])
        if any(_CHANGELOG_TABLE_HDR_RE.search(h) for h in headers):
            continue

        tables_checked += 1
        span_rem: dict[int, int] = {}
        row_anchor = ""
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
                    row_anchor = re.sub(r"\s+", " ", td.get_text(" ", strip=True))[:40]
                    row_anchor_id = str(td.get("id") or tr.get("id") or "")
                col_hdr = headers[col] if col < len(headers) else ""
                for k in range(col, col + cs):
                    if rs > 1:
                        span_rem[k] = rs - 1
                col_start = col + 1
                col += cs

                if _EXEMPT_ANNOTATION_COL_RE.match(col_hdr):
                    continue

                cells_checked += 1
                active_text, in_new_diff = _active_cell_text_for_annotation(td)
                if not active_text:
                    continue

                found_local: list[tuple[str, str]] = []
                for m in _CELL_PREFIX_ANNOTATION_RE.finditer(active_text):
                    line_tail = active_text[m.start(1):].splitlines()[0].strip()
                    found_local.append(("prefix", line_tail[:80]))
                for m in _CELL_PAREN_RE.finditer(active_text):
                    if _CELL_PAREN_ANNOTATION_RE.search(m.group(1)):
                        found_local.append(("paren", m.group(0)[:80]))

                if found_local:
                    loc = f"表{ti} 行{ri} 列{col_start}"
                    if col_hdr:
                        loc += f"（{col_hdr}）"
                    if row_anchor:
                        loc += f"「{row_anchor}」"
                    if row_anchor_id:
                        loc += f" #{row_anchor_id}"
                    diff_tag = "（新文）" if in_new_diff else ""
                    for kind, snippet in found_local:
                        rule_desc = "前缀型注释/解释语" if kind == "prefix" else "括号型出处/推算/元说明"
                        issues.append(
                            f"TABLE.CELL_ANNOTATION {loc}{diff_tag} · 发现{rule_desc}「{snippet}」；"
                            "规格表单元格只写规格、数值、动作与触发条件，解释/出处/待确认内容请移至飞书评论或对话。"
                        )
                        hits.append({
                            "table": ti,
                            "row": ri,
                            "col": col_start,
                            "column_header": col_hdr,
                            "row_label": row_anchor,
                            "anchor_id": row_anchor_id,
                            "in_new_diff": in_new_diff,
                            "kind": kind,
                            "snippet": snippet,
                        })

    return {
        "ok": len(issues) == 0,
        "mode": "cells",
        "format": fmt,
        "file": source_label,
        "stats": {
            "tables_checked": tables_checked,
            "cells_checked": cells_checked,
            "cell_annotations": len(issues),
        },
        "hits": hits,
        "issues": issues,
        "warnings": [],
        "covers": (
            "HTML 与 Markdown 规格/PRD 表格非备注列单元格（含 SOP-153 新文 .diff-new/<mark> 与新增行，"
            "跳过变更记录表、评审横幅、已删旧文 .diff-old/<del> 与显式备注/说明/依据列）"
        ),
        "caught": (
            "单元格内前缀型注释/科普解释（如「曲面说明：…」「注：…」「备注：…」「附注：…」「名词解释：…」）"
            "与括号型图纸出处/几何推算/待确认元旁白（如「（图纸真值仅含对角线视场角）」「（2D 图纸未列，取供应商三维图）」「（按 16:9 几何公式推算…）」）"
        ),
        "judge": (
            "确定性单元格禁注释机械拦截：放行合法工程容差、尺寸、码率、音频轨与短限定词（如（±5%）（3840×2160）（推算）（默认））；"
            "业务规格数值本身是否准确仍由作者对照原件与图纸核实。"
        ),
    }


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _strip_tag_text(node, tag_class: str = "diff-tag") -> str:
    """Return normalized text excluding leading diff-tag badge text like 原/新."""
    parts = []
    for child in node.descendants:
        if getattr(child, "name", None) is not None:
            continue
        parent = child.parent
        in_tag = False
        while parent is not None and parent is not node:
            classes = parent.get("class") or []
            if tag_class in classes:
                in_tag = True
                break
            parent = parent.parent
        if not in_tag:
            parts.append(str(child))
    return _norm("".join(parts))


def _css_rules_for(css: str, selector_token: str) -> str:
    """Collect CSS declaration blocks whose selector mentions selector_token."""
    blocks = []
    for match in re.finditer(r"([^{}@]+)\{([^{}]+)\}", css):
        sel, body = match.group(1), match.group(2)
        if selector_token in sel:
            blocks.append(body)
    return "\n".join(blocks)


def _node_classes(node: Any) -> set[str]:
    if not isinstance(node, Tag):
        return set()
    raw = node.get("class")
    if isinstance(raw, list):
        return set(raw)
    if isinstance(raw, str):
        return set(raw.split())
    return set()


def _in_review_banner(node: Any) -> bool:
    for parent in node.parents:
        if "review-banner" in _node_classes(parent):
            return True
    return False


def _has_diff_container_ancestor(node: Any) -> bool:
    for parent in node.parents:
        if _node_classes(parent) & {"cell-diff", "diff-inline-box"}:
            return True
    return False


def _describe_diff_node(node: Tag) -> str:
    tr = node if node.name == "tr" else node.find_parent("tr")
    td = node if node.name in ("td", "th") else node.find_parent(["td", "th"])
    anchor_id = node.get("id") or (td.get("id") if td else None) or (tr.get("id") if tr else None)
    if not anchor_id and tr is not None:
        first_cell = tr.find(["td", "th"], recursive=False)
        if first_cell is not None:
            anchor_id = first_cell.get("id")
    preview = re.sub(r"\s+", " ", node.get_text(" ", strip=True))[:40]
    cls = ".".join(sorted(_node_classes(node) & {"cell-diff", "diff-inline-box", "diff-new", "diff-row-add", "diff-row-del"}))
    parts = [p for p in (f"#{anchor_id}" if anchor_id else "", f".{cls}" if cls else "", f"「{preview}」" if preview else "") if p]
    return " ".join(parts) or node.name


def has_review_diff_markers(html_text: str) -> bool:
    """Return True if an HTML document declares or uses SOP-153 review-diff markup."""
    if STYLE_MARKER_NAME in html_text or "data-review-style" in html_text:
        return True
    soup = BeautifulSoup(html_text, "html.parser")
    if soup.select_one(
        ".review-banner, td.cell-diff, .diff-inline-box, .diff-new, tr.diff-row-add, tr.diff-row-del"
    ):
        return True
    return False


def _collect_anchor_coverage(target: Tag) -> set[int]:
    """Return node ids covered by an indexed banner anchor element."""
    covered: set[int] = set()

    def _add_subtree(root: Tag) -> None:
        covered.add(id(root))
        for desc in root.descendants:
            if isinstance(desc, Tag):
                covered.add(id(desc))

    _add_subtree(target)
    tr = target if target.name == "tr" else target.find_parent("tr")
    if tr is not None:
        _add_subtree(tr)
        td = target if target.name in ("td", "th") else target.find_parent(["td", "th"])
        span = 1
        if td is not None and str(td.get("rowspan") or "").isdigit():
            span = max(1, int(td["rowspan"]))
        cur = tr
        for _ in range(span - 1):
            nxt = cur.find_next_sibling("tr")
            if nxt is None:
                break
            _add_subtree(nxt)
            cur = nxt
        return covered
    sec = target if target.name == "section" else target.find_parent("section")
    if sec is not None and "review-banner" not in _node_classes(sec):
        _add_subtree(sec)
    return covered


def _anchor_has_nearby_diff(soup: BeautifulSoup, target) -> bool:
    """Check whether an indexed anchor element (or its row/rowspan group/section) has a diff."""
    diff_sel = ".cell-diff, .diff-inline-box, .diff-row-add, .diff-row-del, .diff-new, .diff-del-text"
    if target.select_one(diff_sel):
        return True
    classes = _node_classes(target)
    if classes & {"cell-diff", "diff-inline-box", "diff-row-add", "diff-row-del", "diff-new"}:
        return True
    tr = target if target.name == "tr" else target.find_parent("tr")
    if tr is not None:
        if _node_classes(tr) & {"diff-row-add", "diff-row-del"}:
            return True
        if tr.select_one(diff_sel):
            return True
        td = target if target.name in ("td", "th") else target.find_parent(["td", "th"])
        span = 1
        if td is not None and str(td.get("rowspan") or "").isdigit():
            span = max(1, int(td["rowspan"]))
        cur = tr
        for _ in range(span - 1):
            nxt = cur.find_next_sibling("tr")
            if nxt is None:
                break
            if nxt.select_one(diff_sel) or (_node_classes(nxt) & {"diff-row-add", "diff-row-del"}):
                return True
            cur = nxt
        return False
    sec = target if target.name == "section" else target.find_parent("section")
    if sec is not None and "review-banner" not in _node_classes(sec) and sec.select_one(diff_sel):
        return True
    return False


def _comparable_tables(soup: BeautifulSoup) -> list[Tag]:
    tables: list[Tag] = []
    for table in soup.find_all("table"):
        if table.find_parent("table") is not None:
            continue
        if _in_review_banner(table):
            continue
        sec = table.find_parent("section")
        if sec and str(sec.get("id") or "").startswith("changes-"):
            continue
        rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
        if rows:
            headers = _expand_header_cells(rows[0])
            if any(_CHANGELOG_TABLE_HDR_RE.search(h) for h in headers):
                continue
        tables.append(table)
    return tables


def _row_identity(tr: Tag) -> str:
    rid = str(tr.get("id") or "").strip()
    if rid:
        return rid
    first = tr.find(["td", "th"], recursive=False)
    if first is not None:
        cid = str(first.get("id") or "").strip()
        if cid:
            return cid
    return ""


def _row_signature(tr: Tag) -> str:
    cells = tr.find_all(["td", "th"], recursive=False)
    if not cells:
        return ""
    first = _norm(cells[0].get_text(" ", strip=True))
    if first:
        return first[:80]
    return _norm(tr.get_text(" ", strip=True))[:80]


def _cell_has_review_markup(cell: Tag) -> bool:
    if _node_classes(cell) & {"cell-diff", "diff-inline-box", "diff-new", "diff-old"}:
        return True
    return bool(cell.select_one(".cell-diff, .diff-inline-box, .diff-new, .diff-old"))


def _row_has_review_markup(tr: Tag) -> bool:
    if _node_classes(tr) & {"diff-row-add", "diff-row-del"}:
        return True
    return bool(tr.select_one(".cell-diff, .diff-inline-box, .diff-new, .diff-old, .diff-del-text"))


def _expand_table_grid(rows: list[Tag]) -> list[list[tuple[str, bool, str]]]:
    grid: list[list[tuple[str, bool, str]]] = []
    active_spans: dict[int, tuple[int, str, bool, str]] = {}
    for tr in rows:
        row_map: dict[int, tuple[str, bool, str]] = {}
        next_spans: dict[int, tuple[int, str, bool, str]] = {}
        for col, (rem, ntxt, hdiff, prev) in active_spans.items():
            row_map[col] = (ntxt, hdiff, prev)
            if rem > 1:
                next_spans[col] = (rem - 1, ntxt, hdiff, prev)
        col = 0
        for cell in tr.find_all(["td", "th"], recursive=False):
            while col in row_map:
                col += 1
            try:
                cs = max(1, int(cell.get("colspan") or 1))
            except (TypeError, ValueError):
                cs = 1
            try:
                rs = max(1, int(cell.get("rowspan") or 1))
            except (TypeError, ValueError):
                rs = 1
            raw_text = cell.get_text(" ", strip=True)
            ntxt = _norm(raw_text)
            hdiff = _cell_has_review_markup(cell)
            prev = re.sub(r"\s+", " ", raw_text)[:36]
            for offset in range(cs):
                c_idx = col + offset
                row_map[c_idx] = (ntxt, hdiff, prev)
                if rs > 1:
                    next_spans[c_idx] = (rs - 1, ntxt, hdiff, prev)
            col += cs
        active_spans = next_spans
        max_col = max(row_map.keys(), default=-1)
        grid.append([row_map.get(c, ("", False, "")) for c in range(max_col + 1)])
    return grid


def _compare_table_pair(table_idx: int, base_table: Tag, curr_table: Tag) -> list[str]:
    issues: list[str] = []
    base_rows = [tr for tr in base_table.find_all("tr") if tr.find_parent("table") is base_table]
    curr_rows_all = [tr for tr in curr_table.find_all("tr") if tr.find_parent("table") is curr_table]
    base_grid = _expand_table_grid(base_rows)
    curr_grid_all = _expand_table_grid(curr_rows_all)
    deleted_texts = [
        _norm(el.get_text(" ", strip=True))
        for tr in curr_rows_all
        if "diff-row-del" in _node_classes(tr)
        for el in tr.select(".diff-del-text")
    ]
    curr_entries = [
        (tr, curr_grid_all[idx])
        for idx, tr in enumerate(curr_rows_all)
        if not (_node_classes(tr) & {"diff-row-add", "diff-row-del"})
    ]
    curr_rows = [tr for tr, _ in curr_entries]
    curr_grid = [g for _, g in curr_entries]

    curr_by_id: dict[str, list[int]] = {}
    for ci, tr in enumerate(curr_rows):
        rid = _row_identity(tr)
        if rid:
            curr_by_id.setdefault(rid, []).append(ci)

    matched_pairs: list[tuple[int, Tag, int, Tag]] = []
    used_base: set[int] = set()
    used_curr: set[int] = set()
    for bi, btr in enumerate(base_rows):
        rid = _row_identity(btr)
        if rid and curr_by_id.get(rid):
            ci = curr_by_id[rid].pop(0)
            matched_pairs.append((bi, btr, ci, curr_rows[ci]))
            used_base.add(bi)
            used_curr.add(ci)

    rem_base = [(bi, base_rows[bi]) for bi in range(len(base_rows)) if bi not in used_base]
    rem_curr = [(ci, curr_rows[ci]) for ci in range(len(curr_rows)) if ci not in used_curr]

    if rem_base or rem_curr:
        base_sigs = [_row_signature(tr) for _, tr in rem_base]
        curr_sigs = [_row_signature(tr) for _, tr in rem_curr]
        matcher = difflib.SequenceMatcher(a=base_sigs, b=curr_sigs, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for offset in range(i2 - i1):
                    bi, btr = rem_base[i1 + offset]
                    ci, ctr = rem_curr[j1 + offset]
                    matched_pairs.append((bi, btr, ci, ctr))
            elif tag == "replace":
                shared = min(i2 - i1, j2 - j1)
                for offset in range(shared):
                    bi, btr = rem_base[i1 + offset]
                    ci, ctr = rem_curr[j1 + offset]
                    matched_pairs.append((bi, btr, ci, ctr))
                for offset in range(shared, j2 - j1):
                    ci, ctr = rem_curr[j1 + offset]
                    if not _row_has_review_markup(ctr):
                        snip = re.sub(r"\s+", " ", ctr.get_text(" ", strip=True))[:40]
                        issues.append(
                            f"HTML.SILENT_EDIT 表{table_idx} 行{ci + 1} 相比基线静默新增行但未使用 tr.diff-row-add 标注：「{snip}」。"
                        )
                for offset in range(shared, i2 - i1):
                    bi, btr = rem_base[i1 + offset]
                    btext = _norm(btr.get_text(" ", strip=True))
                    if btext and not any(dt and dt in btext for dt in deleted_texts):
                        snip = re.sub(r"\s+", " ", btr.get_text(" ", strip=True))[:40]
                        issues.append(
                            f"HTML.SILENT_EDIT 表{table_idx} 基线行{bi + 1} 被静默删除但未保留 tr.diff-row-del 标注：「{snip}」。"
                        )
            elif tag == "insert":
                for offset in range(j2 - j1):
                    ci, ctr = rem_curr[j1 + offset]
                    if not _row_has_review_markup(ctr):
                        snip = re.sub(r"\s+", " ", ctr.get_text(" ", strip=True))[:40]
                        issues.append(
                            f"HTML.SILENT_EDIT 表{table_idx} 行{ci + 1} 相比基线静默新增行但未使用 tr.diff-row-add 标注：「{snip}」。"
                        )
            elif tag == "delete":
                for offset in range(i2 - i1):
                    bi, btr = rem_base[i1 + offset]
                    btext = _norm(btr.get_text(" ", strip=True))
                    if btext and not any(dt and dt in btext for dt in deleted_texts):
                        snip = re.sub(r"\s+", " ", btr.get_text(" ", strip=True))[:40]
                        issues.append(
                            f"HTML.SILENT_EDIT 表{table_idx} 基线行{bi + 1} 被静默删除但未保留 tr.diff-row-del 标注：「{snip}」。"
                        )

    matched_pairs.sort(key=lambda item: item[2])
    for bi, btr, ci, ctr in matched_pairs:
        bcells = base_grid[bi]
        ccells = curr_grid[ci]
        rid = _row_identity(ctr) or _row_identity(btr)
        row_label = f"#{rid}" if rid else f"行{ci + 1}"
        max_cols = max(len(bcells), len(ccells))
        for col_i in range(max_cols):
            b_norm, _, b_snip = bcells[col_i] if col_i < len(bcells) else ("", False, "")
            c_norm, c_diff, c_snip = ccells[col_i] if col_i < len(ccells) else ("", False, "")
            if c_diff:
                continue
            if b_norm != c_norm:
                issues.append(
                    f"HTML.SILENT_EDIT 表{table_idx} {row_label} 列{col_i + 1} 相比基线发生内容变化"
                    f"但未使用 .cell-diff/.diff-inline-box 评审标注（静默裸改）：「{b_snip}」→「{c_snip}」。"
                )
    return issues


def _check_baseline_silent_edits(curr_soup: BeautifulSoup, base_soup: BeautifulSoup) -> list[str]:
    base_tables = _comparable_tables(base_soup)
    curr_tables = _comparable_tables(curr_soup)
    if not base_tables and not curr_tables:
        return []
    curr_by_id = {str(t.get("id")): (idx, t) for idx, t in enumerate(curr_tables) if t.get("id")}
    pairs: list[tuple[int, Tag, Tag]] = []
    used_base: set[int] = set()
    used_curr: set[int] = set()
    for bi, bt in enumerate(base_tables):
        tid = str(bt.get("id") or "")
        if tid and tid in curr_by_id:
            ci, ct = curr_by_id[tid]
            pairs.append((ci + 1, bt, ct))
            used_base.add(bi)
            used_curr.add(ci)
    rem_base = [bt for bi, bt in enumerate(base_tables) if bi not in used_base]
    rem_curr = [(ci + 1, ct) for ci, ct in enumerate(curr_tables) if ci not in used_curr]
    for bt, (t_num, ct) in zip(rem_base, rem_curr):
        pairs.append((t_num, bt, ct))
    pairs.sort(key=lambda item: item[0])
    issues: list[str] = []
    for t_num, bt, ct in pairs:
        issues.extend(_compare_table_pair(t_num, bt, ct))
    return issues


def resolve_baseline_html(baseline_spec: str, target_file: Path | None = None) -> tuple[str, str]:
    """Load baseline HTML from a local file path or a git ref (e.g. HEAD, HEAD~1, ref:path)."""
    candidate = Path(baseline_spec)
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8-sig"), str(candidate)
    is_win_abs = bool(re.match(r"^[A-Za-z]:[\\/]", baseline_spec))
    cwd = target_file.resolve().parent if target_file is not None else Path.cwd()
    if ":" in baseline_spec and not is_win_abs:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "show", baseline_spec],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc.returncode != 0:
            raise ValueError(f"无法从 git 基线读取 {baseline_spec}：{(proc.stderr or proc.stdout).strip()}")
        return proc.stdout, f"git:{baseline_spec}"
    if target_file is None:
        raise ValueError(f"基线文件不存在且缺少目标文件路径以解析 git 引用：{baseline_spec}")
    root_proc = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if root_proc.returncode != 0:
        raise ValueError(f"基线文件不存在且当前目录不在 git 仓库中：{baseline_spec}")
    repo_root = Path(root_proc.stdout.strip()).resolve()
    try:
        rel_posix = target_file.resolve().relative_to(repo_root).as_posix()
    except ValueError as exc:
        raise ValueError(f"目标文件不在 git 仓库根 {repo_root} 内，无法解析基线 {baseline_spec}") from exc
    git_spec = f"{baseline_spec}:{rel_posix}"
    show_proc = subprocess.run(
        ["git", "-C", str(repo_root), "show", git_spec],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if show_proc.returncode != 0:
        raise ValueError(f"无法从 git 读取 {git_spec}：{(show_proc.stderr or show_proc.stdout).strip()}")
    return show_proc.stdout, f"git:{git_spec}"


def check_html(
    html_text: str,
    *,
    require: bool = False,
    baseline_html: str | None = None,
    source_label: str = "<html-input>",
) -> dict[str, Any]:
    """Run lightweight SOP-153 formal verification on an HTML review-diff document."""
    soup = BeautifulSoup(html_text, "html.parser")
    banners = soup.select(".review-banner")
    cell_diffs = [el for el in soup.select("td.cell-diff, .diff-inline-box") if not _in_review_banner(el)]
    standalone_diff_news = [
        el
        for el in soup.select(".diff-new")
        if not _in_review_banner(el) and not _has_diff_container_ancestor(el)
    ]
    row_adds = [el for el in soup.select("tr.diff-row-add") if not _in_review_banner(el)]
    row_dels = [el for el in soup.select("tr.diff-row-del") if not _in_review_banner(el)]
    has_meta_marker = bool(
        soup.select_one(f'meta[name="{STYLE_MARKER_NAME}"], [data-review-style]')
    )
    active = bool(banners or cell_diffs or standalone_diff_news or row_adds or row_dels or has_meta_marker)

    issues: list[str] = []
    warnings: list[str] = []

    from file_annotation_lint import check_document_annotations
    from text_lint import check_html_table_cells, inline_list_issues

    doc_ann = check_document_annotations(
        html_text, fmt="html", source_label=source_label, include_tables=True,
    )
    issues.extend(doc_ann["issues"])
    cell_prose = check_html_table_cells(html_text, source_label=source_label)
    for item in cell_prose["issues"]:
        if item not in issues:
            issues.append(item)
    for item in inline_list_issues(html_text, "html"):
        if item not in issues:
            issues.append(item)
    ann_stats = {
        "cell_annotations": doc_ann["stats"]["cell_annotations"],
        "body_annotations": doc_ann["stats"]["body_annotations"],
        "html_comments": doc_ann["stats"]["html_comments"],
        "cell_prose_violations": cell_prose["stats"]["total_violations"],
    }

    silent_edit_issues: list[str] = []
    if baseline_html is not None:
        base_soup = BeautifulSoup(baseline_html, "html.parser")
        silent_edit_issues = _check_baseline_silent_edits(soup, base_soup)
        issues.extend(silent_edit_issues)

    if not active:
        if require:
            issues.append(
                "HTML.NO_REVIEW_STYLE 未检测到评审改动标注样式（缺少 .review-banner 与 .cell-diff/.diff-inline-box/.diff-row-add/.diff-row-del）；不得静默裸改只留新文。"
            )
        stats: dict[str, Any] = {
            "banners": 0,
            "cell_diffs": 0,
            "row_adds": 0,
            "row_dels": 0,
            "banner_anchors": 0,
            **ann_stats,
        }
        if baseline_html is not None:
            stats["silent_edits"] = len(silent_edit_issues)
        return _html_report(
            source_label=source_label,
            active=active,
            require=require,
            issues=issues,
            warnings=warnings,
            stats=stats,
        )

    banner_anchor_count = 0
    covered_node_ids: set[int] = set()
    if not banners:
        issues.append("HTML.BANNER_MISSING 缺少顶部改动索引横幅（section.review-banner）。")
    else:
        if len(banners) > 1:
            banner_ids = "、".join(str(b.get("id") or f"第{i}份") for i, b in enumerate(banners, 1))
            issues.append(
                f"HTML.BANNER_DUPLICATE 检测到 {len(banners)} 份 .review-banner（{banner_ids}），疑似残留旧轮评审横幅；"
                "每轮评审稿只能保留 1 份当前活跃顶部改动索引横幅。"
            )
        for b_idx, banner in enumerate(banners, 1):
            b_prefix = "" if b_idx == 1 else f"（第 {b_idx} 份横幅）"
            if not _norm(banner.get_text(" ", strip=True)):
                issues.append(f"HTML.BANNER_EMPTY 顶部 .review-banner{b_prefix} 内容为空。")
            if b_idx == 1 and not banner.select_one(".diff-legend"):
                warnings.append("HTML.LEGEND_MISSING 建议在 .review-banner 中保留 .diff-legend 三色图例（修改/新增/删减）。")
            links = [a for a in banner.select("a[href^='#']") if len(a.get("href", "")) > 1]
            if b_idx == 1:
                banner_anchor_count = len(links)
            if not links:
                issues.append(f"HTML.BANNER_NO_ANCHOR 顶部 .review-banner{b_prefix} 缺少指向正文变动点的 #anchor 跳转链接。")
            for a in links:
                frag = a["href"][1:]
                targets = soup.find_all(id=frag)
                if len(targets) == 0:
                    issues.append(f"HTML.ANCHOR_BROKEN 顶部变动索引链接{b_prefix} #{frag} 在正文中找不到对应 id。")
                elif len(targets) > 1:
                    issues.append(f"HTML.ANCHOR_DUP 顶部变动索引目标{b_prefix} #{frag} 在正文中出现 {len(targets)} 次，无法唯一定位。")
                elif not _anchor_has_nearby_diff(soup, targets[0]):
                    issues.append(
                        f"HTML.ANCHOR_NO_DIFF 顶部索引{b_prefix}列出了 #{frag}，但正文对应行/区块内未找到任何高亮改动标注（疑似静默裸改）。"
                    )
                elif b_idx == 1:
                    covered_node_ids.update(_collect_anchor_coverage(targets[0]))

    total_diffs = len(cell_diffs) + len(standalone_diff_news) + len(row_adds) + len(row_dels)
    if total_diffs == 0:
        issues.append(
            "HTML.NO_DIFF_NODES 声明了评审标注样式但正文没有任何 .cell-diff/.diff-inline-box/.diff-row-add/.diff-row-del 标注。"
        )

    css_text = "\n".join(st.get_text() for st in soup.select("style"))
    if cell_diffs or standalone_diff_news:
        diff_new_css = _css_rules_for(css_text, ".diff-new")
        if not _has_bg_hue(diff_new_css, "yellow"):
            issues.append(
                "HTML.NO_YELLOW_HIGHLIGHT 样式表中 .diff-new 未定义暖黄高亮背景（推荐 background:#fff3c4 + 左侧 #c97a00 竖条）。"
            )
    if row_adds:
        add_css = _css_rules_for(css_text, ".diff-row-add")
        if not _has_bg_hue(add_css, "green"):
            issues.append("HTML.NO_GREEN_HIGHLIGHT 样式表中 .diff-row-add 未定义绿色高亮背景（推荐 #e6f7ec）。")
    if row_dels:
        del_css = _css_rules_for(css_text, ".diff-row-del")
        strike_css = _css_rules_for(css_text, ".diff-del-text") + "\n" + del_css
        if not _has_bg_hue(del_css, "red"):
            issues.append("HTML.NO_RED_HIGHLIGHT 样式表中 .diff-row-del 未定义红色高亮背景（推荐 #ffecec）。")
        if not _STRIKE_RE.search(strike_css):
            issues.append("HTML.NO_STRIKETHROUGH 样式表中 .diff-del-text 未定义删除线（text-decoration:line-through）。")

    nested_box_ids: set[int] = set()
    for idx, box in enumerate(cell_diffs, 1):
        if _has_diff_container_ancestor(box):
            nested_box_ids.add(id(box))
            issues.append(
                f"HTML.DIFF_NESTED 第 {idx} 处评审对比容器（{_describe_diff_node(box)}）嵌套在另一层 .cell-diff/.diff-inline-box 内；"
                "新一轮修改不得叠加旧轮高亮容器。"
            )
            continue
        olds = box.select(".diff-old")
        news = box.select(".diff-new")
        if not olds:
            issues.append(f"HTML.MOD_MISSING_OLD 第 {idx} 处修改格缺少 .diff-old（禁止只留新文、删掉原文）。")
        if not news:
            issues.append(f"HTML.MOD_MISSING_NEW 第 {idx} 处修改格缺少 .diff-new（缺少高亮新内容）。")
        if olds and news:
            old_txt = "".join(_strip_tag_text(o) for o in olds)
            new_txt = "".join(_strip_tag_text(n) for n in news)
            if not old_txt:
                issues.append(f"HTML.MOD_EMPTY_OLD 第 {idx} 处修改格 .diff-old 正文为空。")
            if not new_txt:
                issues.append(f"HTML.MOD_EMPTY_NEW 第 {idx} 处修改格 .diff-new 正文为空。")
            elif old_txt == new_txt:
                issues.append(f"HTML.MOD_IDENTICAL 第 {idx} 处修改格新旧文本完全一致，请核对是否漏改或误标。")
            if not box.select_one(".diff-old .diff-tag") or not box.select_one(".diff-new .diff-tag"):
                warnings.append(f"HTML.MOD_NO_TAG 第 {idx} 处修改格建议保留 .diff-tag（原/新）标签便于扫读。")

    for idx, orphan_new in enumerate(standalone_diff_news, 1):
        issues.append(
            f"HTML.MOD_MISSING_OLD 第 {idx} 处独立 .diff-new（{_describe_diff_node(orphan_new)}）缺少外层 .cell-diff/.diff-inline-box 与对应 .diff-old 原文。"
        )

    for idx, row in enumerate(row_adds, 1):
        badge = row.select_one(".diff-badge-add")
        if not badge:
            issues.append(f"HTML.ADD_NO_BADGE 第 {idx} 处新增行（tr.diff-row-add）缺少 .diff-badge-add 徽章。")
        row_txt = _strip_tag_text(row, "diff-badge-add")
        if not row_txt:
            issues.append(f"HTML.ADD_EMPTY 第 {idx} 处新增行正文为空。")

    for idx, row in enumerate(row_dels, 1):
        if not row.select_one(".diff-badge-del"):
            issues.append(f"HTML.DEL_NO_BADGE 第 {idx} 处删减行（tr.diff-row-del）缺少 .diff-badge-del 徽章。")
        del_text = row.select_one(".diff-del-text")
        if not del_text or not _norm(del_text.get_text(" ", strip=True)):
            issues.append(f"HTML.DEL_NO_TEXT 第 {idx} 处删减行缺少带删除线的原文（.diff-del-text）。")
        del_note = row.select_one(".diff-del-note")
        if not del_note or not _norm(del_note.get_text(" ", strip=True)):
            warnings.append(f"HTML.DEL_NO_NOTE 第 {idx} 处删减行建议用 .diff-del-note 说明删减/去重/延后原因。")

    if banners:
        indexed_candidates = [
            *(b for b in cell_diffs if id(b) not in nested_box_ids),
            *standalone_diff_news,
            *row_adds,
            *row_dels,
        ]
        for node in indexed_candidates:
            if id(node) not in covered_node_ids:
                issues.append(
                    f"HTML.DIFF_UNINDEXED 正文改动标注（{_describe_diff_node(node)}）未被顶部活跃 .review-banner 锚点索引覆盖，请补齐对应 #anchor 链接。"
                )

    stats = {
        "banners": len(banners),
        "cell_diffs": len(cell_diffs),
        "row_adds": len(row_adds),
        "row_dels": len(row_dels),
        "banner_anchors": banner_anchor_count,
        **ann_stats,
    }
    if baseline_html is not None:
        stats["silent_edits"] = len(silent_edit_issues)
    return _html_report(
        source_label=source_label,
        active=active,
        require=require,
        issues=issues,
        warnings=warnings,
        stats=stats,
    )


def _html_report(
    *,
    source_label: str,
    active: bool,
    require: bool,
    issues: list[str],
    warnings: list[str],
    stats: dict[str, Any],
) -> dict[str, Any]:
    return {
        "ok": len(issues) == 0,
        "mode": "html",
        "file": source_label,
        "review_style_detected": active,
        "required": require,
        "stats": stats,
        "issues": issues,
        "warnings": warnings,
        "covers": (
            "SOP-153 HTML 评审标注样式（唯一顶部 .review-banner 变动索引与正文锚点双向覆盖、"
            "防嵌套对比容器、暖黄/绿/红 CSS 高亮声明、修改格同格上旧下新 .diff-old + .diff-new、"
            "新增行 tr.diff-row-add 与删减行 tr.diff-row-del + 删除线原文、可选 --baseline 基线静默裸改比对）、"
            "全文件禁写注释/解释语校验（TABLE.CELL_ANNOTATION + FILE.ANNOTATION + FILE.HTML_COMMENT）"
            "及 HTML 表格单元格结构与冗长门禁（TABLE.CELL_INSTALL_PROSE + TABLE.CELL_UNBULLETED + TABLE.CELL_VERBOSE + <td> LIST.INLINE）"
        ),
        "caught": (
            "多份残留旧 .review-banner、嵌套 .cell-diff/.diff-inline-box、正文漏索引改动格、"
            "相对基线静默裸改单元格或增删行、漏写原文 .diff-old、漏拷暖黄高亮 CSS、顶部索引死锚点、"
            "顶部列出改动但正文未标黄、新旧文本相同、增删行缺徽章或被删原文、"
            "文件表格/正文/源码注释内塞入解释废话，以及 HTML 单元格安装方式连成长句、多规格堆砌未拆 <ul><li> 与单格大段叙述"
        ),
        "judge": (
            "轻量级机械样式、基线差分、文件无注释与 HTML 单元格结构验证（仅作用于文件，绝不拦截对话回复里的正常解释）；"
            "业务规格是否正确、依据是否真实仍需由作者对照原件与会议记录核实。"
        ),
    }


def check_clean(html_text: str, *, source_label: str = "<html-input>") -> dict[str, Any]:
    """Verify an approved HTML document has no residual SOP-153 review markers or yellow highlights."""
    soup = BeautifulSoup(html_text, "html.parser")
    issues: list[str] = []

    meta_markers = soup.select(f'meta[name="{STYLE_MARKER_NAME}"], [data-review-style]')
    for _ in meta_markers:
        issues.append(
            f"CLEAN.META_MARKER 仍残留评审样式元标记（meta[name={STYLE_MARKER_NAME}] 或 data-review-style），请清理后再同步线上。"
        )

    banners = soup.select(".review-banner")
    for idx, banner in enumerate(banners, 1):
        bid = str(banner.get("id") or f"第{idx}份")
        issues.append(
            f"CLEAN.REVIEW_BANNER 仍残留评审横幅 .review-banner（{bid}）；请按 SOP-153 §4 移出横幅并沉入干净变更记录。"
        )

    diff_nodes_sel = ", ".join(f".{cls}" for cls in _CLEAN_DIFF_NODE_CLASSES)
    diff_nodes = soup.select(diff_nodes_sel)
    for node in diff_nodes:
        matched = sorted(_node_classes(node) & set(_CLEAN_DIFF_NODE_CLASSES))
        issues.append(
            f"CLEAN.DIFF_NODE 仍残留评审节点 .{'.'.join(matched)}（{_describe_diff_node(node)}），请清理回干净正文。"
        )

    diff_rows_sel = ", ".join(f".{cls}" for cls in _CLEAN_DIFF_ROW_CLASSES)
    diff_rows = soup.select(diff_rows_sel)
    for node in diff_rows:
        matched = sorted(_node_classes(node) & set(_CLEAN_DIFF_ROW_CLASSES))
        issues.append(
            f"CLEAN.DIFF_ROW 仍残留增删行评审标记 .{'.'.join(matched)}（{_describe_diff_node(node)}），请转为普通行或移除。"
        )

    mark_nodes = soup.select("mark")
    for node in mark_nodes:
        snip = re.sub(r"\s+", " ", node.get_text(" ", strip=True))[:40]
        issues.append(f"CLEAN.MARK_TAG 仍残留 <mark> 高亮标签（「{snip}」），请清理为普通文本。")

    yellow_inline_count = 0
    for el in soup.find_all(style=True):
        style_val = str(el.get("style") or "")
        if _has_bg_hue(style_val, "yellow") or _WARM_AMBER_ACCENT_RE.search(style_val):
            yellow_inline_count += 1
            snip = re.sub(r"\s+", " ", el.get_text(" ", strip=True))[:36]
            issues.append(
                f"CLEAN.YELLOW_STYLE 元素 <{el.name}> 仍残留内联暖黄高亮样式（style=\"{style_val[:60]}\" · 「{snip}」）。"
            )

    css_hits: list[str] = []
    css_text = "\n".join(st.get_text() for st in soup.select("style"))
    for match in re.finditer(r"([^{}@]+)\{([^{}]+)\}", css_text):
        sel = match.group(1).strip()
        body = match.group(2)
        hit_tok = next((tok for tok in _CLEAN_DIFF_CSS_TOKENS if tok in sel), None)
        if hit_tok:
            css_hits.append(hit_tok)
            issues.append(
                f"CLEAN.DIFF_CSS 样式表仍残留 SOP-153 评审样式规则（{sel[:60]}），请在定稿清黄时一并移除。"
            )
        elif _has_bg_hue(body, "yellow") and re.search(r"diff|review|highlight|yellow|amber|changed", sel, re.I):
            css_hits.append(sel[:40])
            issues.append(
                f"CLEAN.DIFF_CSS 样式表仍残留暖黄高亮样式规则（{sel[:60]}），请确认已清理干净。"
            )

    return {
        "ok": len(issues) == 0,
        "mode": "clean-check",
        "file": source_label,
        "stats": {
            "meta_markers": len(meta_markers),
            "banners": len(banners),
            "diff_nodes": len(diff_nodes),
            "diff_rows": len(diff_rows),
            "mark_tags": len(mark_nodes),
            "yellow_inline_styles": yellow_inline_count,
            "diff_css_rules": len(css_hits),
        },
        "issues": issues,
        "warnings": [],
        "covers": (
            "SOP-153 §4 拍板清黄后刷线上前的洁净门禁：扫描全文件 .review-banner、.cell-diff、.diff-inline-box、"
            ".diff-old/.diff-new/.diff-tag、tr.diff-row-add/.diff-row-del、<mark>、内联暖黄高亮与样式表残留规则"
        ),
        "caught": (
            "漏删顶部评审横幅、正文残留未清黄的 .diff-old/.diff-new/.diff-inline-box、残留增删徽章或删除线、"
            "残留 <mark> 或内联暖黄背景色、样式表遗留 SOP-153 高亮 CSS"
        ),
        "judge": (
            "放行干净的 <section id=\"changes-YYYYMMDD\"> 变更记录与普通非高亮表头/斑马纹样式；"
            "仅验证评审标注已清空，正文规格是否与线上同步一致由 link16-file-check --online 核验。"
        ),
    }


def _extract_chat_sections(text: str) -> list[dict[str, Any]]:
    lines = text.splitlines()
    raw_headings: list[dict[str, Any]] = []
    in_code = False
    for idx, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        m_atx = _ATX_HEADING_RE.match(raw)
        if m_atx:
            raw_headings.append({
                "level": len(m_atx.group(1)),
                "title": m_atx.group(2).strip(),
                "start": idx,
            })
            continue
        m_bold = _BOLD_HEADING_RE.match(raw)
        if m_bold:
            title = m_bold.group(1).strip()
            if not re.match(r"^【(?:修改|新增|删减|删除|补齐)", title):
                raw_headings.append({
                    "level": 2,
                    "title": title,
                    "start": idx,
                })
    sections: list[dict[str, Any]] = []
    for i, hdr in enumerate(raw_headings):
        end = len(lines)
        for j in range(i + 1, len(raw_headings)):
            if raw_headings[j]["level"] <= hdr["level"]:
                end = raw_headings[j]["start"]
                break
        sections.append({
            "level": hdr["level"],
            "title": hdr["title"],
            "start": hdr["start"],
            "end": end,
        })
    return sections


def _select_chat_section_text(
    text: str,
    section: str | None,
) -> tuple[str, list[str], bool, str | None]:
    sections = _extract_chat_sections(text)
    lines = text.splitlines()
    if section is not None:
        kw = section.strip()
        matched = [s for s in sections if kw.casefold() in s["title"].casefold()]
        if not matched:
            return "", [], True, f"CHAT.SECTION_NOT_FOUND 未找到标题包含「{kw}」的分区，请核对 --section 关键词。"
        selected_indices: set[int] = set()
        titles: list[str] = []
        for s in matched:
            titles.append(s["title"])
            selected_indices.update(range(s["start"], s["end"]))
        sliced = "\n".join(lines[i] for i in sorted(selected_indices))
        return sliced, titles, True, None

    auto_matched = [s for s in sections if _AUTO_DIFF_SECTION_RE.search(s["title"])]
    if not auto_matched:
        return text, [], False, None
    covered: set[int] = set()
    for s in auto_matched:
        covered.update(range(s["start"], s["end"]))
    has_other_sections = any(s["start"] not in covered for s in sections)
    if not has_other_sections:
        return text, [], False, None
    titles = [s["title"] for s in auto_matched]
    sliced = "\n".join(lines[i] for i in sorted(covered))
    return sliced, titles, True, None


def _parse_chat_items(text: str) -> list[dict[str, Any]]:
    """Split a chat comparison receipt into numbered item blocks (ignoring fenced code)."""
    items: list[dict[str, Any]] = []
    in_code = False
    current: dict[str, Any] | None = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            if current is not None:
                current["lines"].append(raw)
            continue
        if in_code:
            if current is not None:
                current["lines"].append(raw)
            continue
        if stripped.startswith("#") or stripped == "---":
            if current is not None:
                items.append(current)
                current = None
            continue
        m = _NUMBERED_ITEM_RE.match(raw)
        if m:
            if current is not None:
                items.append(current)
            current = {
                "number": int(m.group(1)),
                "line": lineno,
                "header": m.group(2).strip(),
                "lines": [raw],
            }
        elif current is not None:
            current["lines"].append(raw)
    if current is not None:
        items.append(current)
    return items


def check_chat(
    text: str,
    *,
    min_items: int = 1,
    with_text_lint: bool = False,
    section: str | None = None,
    source_label: str = "<chat-input>",
) -> dict[str, Any]:
    """Run lightweight SOP-153 formal verification on a point-by-point chat comparison."""
    scoped_text, matched_sections, section_scoped, section_err = _select_chat_section_text(text, section)
    issues: list[str] = []
    warnings: list[str] = []

    if section_err:
        issues.append(section_err)
        items: list[dict[str, Any]] = []
    else:
        items = _parse_chat_items(scoped_text)
        if len(items) < max(1, min_items):
            issues.append(
                f"CHAT.TOO_FEW_ITEMS 检出 {len(items)} 条有序变动项（至少要求 {max(1, min_items)} 条）；请按「1. **【修改/新增/删减｜位置】**」逐条列出。"
            )

    for item in items:
        num = item["number"]
        header = item["header"]
        body = "\n".join(item["lines"])

        if len(_norm(header)) < 4:
            issues.append(f"CHAT.ITEM_HEADER_WEAK 第 {num} 条标题过短，须点明具体章节/行号或功能点。")

        is_del = bool(_DELETE_KIND_RE.search(header))
        is_add = bool(_ADD_KIND_RE.search(header))
        has_old = bool(_OLD_MARKER_RE.search(body))
        has_new = bool(_NEW_MARKER_RE.search(body))
        has_arrow = bool(_ARROW_CHANGE_RE.search(body))
        has_blank_before = bool(_BLANK_BEFORE_RE.search(body))

        if is_del:
            if not (has_old or "删除线" in body):
                issues.append(f"CHAT.DEL_MISSING_OLD 第 {num} 条为删减项，须保留被删原文（如「原文：」或「旧：」）。")
        elif is_add:
            if not (has_new or len(item["lines"]) >= 2):
                issues.append(f"CHAT.ADD_MISSING_NEW 第 {num} 条为新增项，须写明新增内容（如「新：」或「新增：」）。")
        else:
            if not ((has_old and has_new) or has_arrow or (has_new and has_blank_before)):
                issues.append(
                    f"CHAT.MOD_MISSING_DIFF 第 {num} 条缺少明确的「旧→新」对照（请写「旧：… / 新：…」或「原内容 → 新内容」，禁止只写已更新）。"
                )

        if not _BASIS_RE.search(body):
            issues.append(
                f"CHAT.MISSING_BASIS 第 {num} 条缺少可追溯依据（请补「依据：」注明会议逐字稿/纪要/原表批注/拍板原话等来源）。"
            )

    if with_text_lint:
        try:
            from user_text import problems as text_problems

            for prob in text_problems(text, "markdown"):
                issues.append(f"TEXT_LINT.{prob}")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"TEXT_LINT.SKIPPED 无法调用 user_text：{exc}")
    else:
        try:
            from text_lint import inline_list_issues

            for prob in inline_list_issues(text, "markdown"):
                issues.append(f"TEXT_LINT.{prob}")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"TEXT_LINT.SKIPPED 无法调用 text_lint：{exc}")

    return {
        "ok": len(issues) == 0,
        "mode": "chat",
        "file": source_label,
        "items_checked": len(items),
        "section_scoped": section_scoped,
        "matched_sections": matched_sections,
        "issues": issues,
        "warnings": warnings,
        "covers": (
            "SOP-153 对话逐条对照单（支持 --section 指定分区及自动识别「改动对照」混合汇报分区）："
            "有序编号、具体变动对象/定位、修改项旧→新对照（或新增正文/删减原文）、每条可追溯依据，"
            "以及全稿禁止在同段或同列表项内堆叠多个内联序号项（LIST.INLINE）"
        ),
        "caught": (
            "纯散文汇总无编号、修改项缺少旧→新只写笼统结论、删减项不留原文、缺少会议/文档/拍板依据、"
            "指定 --section 不存在、同段或单个 bullet 内用 ①②③ 或 (1)(2) 连写堆成大段不换行"
        ),
        "judge": (
            "轻量级机械对照检查：混合汇报中跳过非改动编号结论段、严检改动对照段，确保左看 HTML、右核文字能逐条核验；"
            "引用的会议时间戳或拍板结论是否准确仍需对照原件核实。"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SOP-153 表格/PRD 评审改动样式轻量化 Formal Verification Lint")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_html = sub.add_parser("html", help="校验本地评审标注 HTML（同格上旧下新暖黄高亮 + 顶部锚点索引 + 可选基线差分）")
    p_html.add_argument("file", type=Path, help="HTML 文件路径")
    p_html.add_argument(
        "--require",
        action="store_true",
        help="强制要求该文件必须包含评审改动标注样式",
    )
    p_html.add_argument(
        "--baseline",
        default=None,
        help="旧版 HTML 文件路径或 git ref（如 HEAD、HEAD~1、ref:path），拦截未标黄的静默裸改",
    )
    p_html.add_argument("--json", action="store_true", help="输出结构化 JSON（含 covers/caught/judge）")

    p_clean = sub.add_parser("clean-check", help="SOP-153 §4 清黄后刷线上前洁净门禁（拦截任何残留评审标注或暖黄样式）")
    p_clean.add_argument("file", type=Path, help="已清黄定稿 HTML 文件路径")
    p_clean.add_argument("--json", action="store_true", help="输出结构化 JSON（含 covers/caught/judge）")

    p_chat = sub.add_parser("chat", help="校验对话框分模块逐条对照单（支持 --section 与自动识别改动对照分区）")
    p_chat.add_argument("file", type=Path, help="Markdown/TXT 对照单草稿路径")
    p_chat.add_argument("--min-items", type=int, default=1, help="最少变动条数（默认 1）")
    p_chat.add_argument("--section", default=None, help="仅校验标题包含该关键词的分区（如「改动对照」）")
    p_chat.add_argument("--with-text-lint", action="store_true", help="同时联动 Link16 text_lint 检查")
    p_chat.add_argument("--json", action="store_true", help="输出结构化 JSON（含 covers/caught/judge）")

    p_cells = sub.add_parser("cells", help="扫描 HTML/Markdown 规格表格单元格是否混入注释或解释性旁白")
    p_cells.add_argument("file", type=Path, help="HTML 或 Markdown 文件路径")
    p_cells.add_argument("--format", choices=("html", "markdown"), default=None, help="显式指定格式（默认按扩展名判断）")
    p_cells.add_argument("--json", action="store_true", help="输出结构化 JSON（含 hits/covers/caught/judge）")

    args = ap.parse_args(argv)
    if not args.file.is_file():
        print(f"文件不存在：{args.file}", file=sys.stderr)
        return 2

    raw = args.file.read_text(encoding="utf-8-sig")
    if args.cmd == "html":
        baseline_html = None
        if args.baseline:
            try:
                baseline_html, _ = resolve_baseline_html(args.baseline, target_file=args.file)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        report = check_html(
            raw,
            require=args.require,
            baseline_html=baseline_html,
            source_label=str(args.file),
        )
    elif args.cmd == "clean-check":
        report = check_clean(raw, source_label=str(args.file))
    elif args.cmd == "cells":
        fmt = args.format or ("html" if args.file.suffix.lower() in {".html", ".htm"} else "markdown")
        report = check_table_cell_annotations(raw, fmt=fmt, source_label=str(args.file))
    else:
        report = check_chat(
            raw,
            min_items=args.min_items,
            with_text_lint=args.with_text_lint,
            section=args.section,
            source_label=str(args.file),
        )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "✅ 通过" if report["ok"] else "❌ 未通过"
        print(f"[{report['mode']}] {status} · {report['file']}")
        if report["mode"] == "html":
            st = report["stats"]
            extra = f"，静默裸改={st['silent_edits']}" if "silent_edits" in st else ""
            print(
                f"  统计：review-banner={st['banners']}，索引锚点={st['banner_anchors']}，"
                f"修改格={st['cell_diffs']}，新增行={st['row_adds']}，删减行={st['row_dels']}，"
                f"单元格注释拦截={st.get('cell_annotations', 0)}，"
                f"单元格结构拦截={st.get('cell_prose_violations', 0)}{extra}"
            )
        elif report["mode"] == "clean-check":
            st = report["stats"]
            print(
                f"  统计：残留横幅={st['banners']}，评审节点={st['diff_nodes']}，增删行={st['diff_rows']}，"
                f"mark={st['mark_tags']}，内联暖黄={st['yellow_inline_styles']}，CSS规则={st['diff_css_rules']}"
            )
        elif report["mode"] == "cells":
            st = report["stats"]
            print(
                f"  统计：核验表格 {st['tables_checked']} 张、单元格 {st['cells_checked']} 格，"
                f"拦截注释/解释语 {st['cell_annotations']} 处"
            )
        else:
            scope = f"（分区：{' / '.join(report['matched_sections'])}）" if report.get("section_scoped") else ""
            print(f"  统计：核验有序变动项 {report['items_checked']} 条{scope}")
        for item in report["issues"]:
            print(f"  [ERROR] {item}")
        for item in report["warnings"]:
            print(f"  [WARN]  {item}")
        print(f"  covers: {report['covers']}")
        print(f"  caught: {report['caught']}")
        print(f"  judge:  {report['judge']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    try:
        from bridge_env import force_utf8_std
        force_utf8_std()
    except Exception:
        pass
    raise SystemExit(main())
