#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lightweight formal verification lint for Link16 table/PRD review-diff style (SOP-153).

Validates two companion artifacts designed for side-by-side owner review:
  1. ``html`` — Local HTML review-diff draft (top ``.review-banner`` index with
     valid anchors + legend, same-cell old-above-new yellow highlight ``.cell-diff``
     / ``.diff-inline-box``, green added rows ``.diff-row-add``, red strikethrough
     deleted rows ``.diff-row-del`` with reason).
  2. ``chat`` — Point-by-point chat comparison receipt (numbered items with clear
     target/change type, explicit old->new or add/del content, and traceable basis,
     optionally chained with ``text_lint.py``).

Intentionally lightweight and low-false-positive: guarantees the review-diff style
contract without over-constraining prose wording or custom page chrome.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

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
    """Verify CSS declares a genuine yellow/green/red highlight background (rejects white/gray)."""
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

# Chat comparison regexes (intentionally tolerant of real multi-column notations like D旧/D新/E新).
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

# TABLE.CELL_ANNOTATION rules: ban commentary, background explanations, and provenance asides
# inside PRD/specification table cells (while exempting explicit notes/basis/changelog columns).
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
    """Detect banned commentary,科普/定义解释, and source/meta asides in spec table cells.

    Applies to both HTML (``<td>``) and Markdown tables. In SOP-153 review-diff cells,
    deleted/old text (``.diff-old``, ``<del>``, ``tr.diff-row-del``) is excluded so
    cleaning up legacy annotations never blocks; new/active text (``.diff-new``, ``<mark>``,
    added rows, and normal spec cells) is strictly enforced.
    """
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


def has_review_diff_markers(html_text: str) -> bool:
    """Return True if an HTML document declares or uses SOP-153 review-diff markup."""
    if STYLE_MARKER_NAME in html_text or "data-review-style" in html_text:
        return True
    soup = BeautifulSoup(html_text, "html.parser")
    if soup.select_one(
        ".review-banner, td.cell-diff, .diff-inline-box, tr.diff-row-add, tr.diff-row-del"
    ):
        return True
    return False


def _anchor_has_nearby_diff(soup: BeautifulSoup, target) -> bool:
    """Check whether an indexed anchor element (or its row/rowspan group/section) has a diff."""
    diff_sel = ".cell-diff, .diff-inline-box, .diff-row-add, .diff-row-del, .diff-new, .diff-del-text"
    if target.select_one(diff_sel):
        return True
    classes = set(target.get("class") or [])
    if classes & {"cell-diff", "diff-inline-box", "diff-row-add", "diff-row-del"}:
        return True
    tr = target if target.name == "tr" else target.find_parent("tr")
    if tr is not None:
        if "diff-row-add" in (tr.get("class") or []) or "diff-row-del" in (tr.get("class") or []):
            return True
        if tr.select_one(diff_sel):
            return True
        # Handle rowspan feature cells (e.g. <td id="feature-5-1-1" rowspan="6">).
        td = target if target.name in ("td", "th") else target.find_parent(["td", "th"])
        span = 1
        if td is not None and str(td.get("rowspan") or "").isdigit():
            span = max(1, int(td["rowspan"]))
        # Also inspect following sibling rows inside the rowspan block.
        cur = tr
        for _ in range(span - 1):
            nxt = cur.find_next_sibling("tr")
            if nxt is None:
                break
            if nxt.select_one(diff_sel) or set(nxt.get("class") or []) & {"diff-row-add", "diff-row-del"}:
                return True
            cur = nxt
        return False
    # Non-table section/heading target: check owning section or next sibling table.
    sec = target if target.name == "section" else target.find_parent("section")
    if sec is not None and sec.select_one(diff_sel):
        return True
    return False


def check_html(html_text: str, *, require: bool = False, source_label: str = "<html-input>") -> dict[str, Any]:
    """Run lightweight SOP-153 formal verification on an HTML review-diff document."""
    soup = BeautifulSoup(html_text, "html.parser")
    banners = soup.select(".review-banner")
    cell_diffs = soup.select("td.cell-diff, .diff-inline-box")
    row_adds = soup.select("tr.diff-row-add")
    row_dels = soup.select("tr.diff-row-del")
    has_meta_marker = bool(
        soup.select_one(f'meta[name="{STYLE_MARKER_NAME}"], [data-review-style]')
    )
    active = bool(banners or cell_diffs or row_adds or row_dels or has_meta_marker)

    issues: list[str] = []
    warnings: list[str] = []

    from file_annotation_lint import check_document_annotations

    doc_ann = check_document_annotations(
        html_text, fmt="html", source_label=source_label, include_tables=True,
    )
    issues.extend(doc_ann["issues"])
    ann_stats = {
        "cell_annotations": doc_ann["stats"]["cell_annotations"],
        "body_annotations": doc_ann["stats"]["body_annotations"],
        "html_comments": doc_ann["stats"]["html_comments"],
    }

    if not active:
        if require:
            issues.append(
                "HTML.NO_REVIEW_STYLE 未检测到评审改动标注样式（缺少 .review-banner 与 .cell-diff/.diff-inline-box/.diff-row-add/.diff-row-del）；不得静默裸改只留新文。"
            )
        return _html_report(
            source_label=source_label,
            active=active,
            require=require,
            issues=issues,
            warnings=warnings,
            stats={
                "banners": 0,
                "cell_diffs": 0,
                "row_adds": 0,
                "row_dels": 0,
                "banner_anchors": 0,
                **ann_stats,
            },
        )

    # H1. Top review banner + legend + valid internal anchor links.
    banner_anchor_count = 0
    if not banners:
        issues.append("HTML.BANNER_MISSING 缺少顶部改动索引横幅（section.review-banner）。")
    else:
        banner = banners[0]
        if not _norm(banner.get_text(" ", strip=True)):
            issues.append("HTML.BANNER_EMPTY 顶部 .review-banner 内容为空。")
        if not banner.select_one(".diff-legend"):
            warnings.append("HTML.LEGEND_MISSING 建议在 .review-banner 中保留 .diff-legend 三色图例（修改/新增/删减）。")
        links = [a for a in banner.select("a[href^='#']") if len(a.get("href", "")) > 1]
        banner_anchor_count = len(links)
        if not links:
            issues.append("HTML.BANNER_NO_ANCHOR 顶部 .review-banner 缺少指向正文变动点的 #anchor 跳转链接。")
        for a in links:
            frag = a["href"][1:]
            targets = soup.find_all(id=frag)
            if len(targets) == 0:
                issues.append(f"HTML.ANCHOR_BROKEN 顶部变动索引链接 #{frag} 在正文中找不到对应 id。")
            elif len(targets) > 1:
                issues.append(f"HTML.ANCHOR_DUP 顶部变动索引目标 #{frag} 在正文中出现 {len(targets)} 次，无法唯一定位。")
            elif not _anchor_has_nearby_diff(soup, targets[0]):
                issues.append(
                    f"HTML.ANCHOR_NO_DIFF 顶部索引列出了 #{frag}，但正文对应行/区块内未找到任何高亮改动标注（疑似静默裸改）。"
                )

    # H2. Must have at least one actual diff element.
    total_diffs = len(cell_diffs) + len(row_adds) + len(row_dels)
    if total_diffs == 0:
        issues.append(
            "HTML.NO_DIFF_NODES 声明了评审标注样式但正文没有任何 .cell-diff/.diff-inline-box/.diff-row-add/.diff-row-del 标注。"
        )

    # H3. CSS highlight checks (ensure readers actually see yellow/green/red highlights).
    css_text = "\n".join(st.get_text() for st in soup.select("style"))
    if cell_diffs:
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

    # H4. Modification cells/boxes: must keep BOTH non-empty old AND non-empty new (and not identical).
    for idx, box in enumerate(cell_diffs, 1):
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

    # H5. Added rows: must carry badge + non-empty content.
    for idx, row in enumerate(row_adds, 1):
        badge = row.select_one(".diff-badge-add")
        if not badge:
            issues.append(f"HTML.ADD_NO_BADGE 第 {idx} 处新增行（tr.diff-row-add）缺少 .diff-badge-add 徽章。")
        row_txt = _strip_tag_text(row, "diff-badge-add")
        if not row_txt:
            issues.append(f"HTML.ADD_EMPTY 第 {idx} 处新增行正文为空。")

    # H6. Deleted rows: must carry badge + struck-through original text + deletion note.
    for idx, row in enumerate(row_dels, 1):
        if not row.select_one(".diff-badge-del"):
            issues.append(f"HTML.DEL_NO_BADGE 第 {idx} 处删减行（tr.diff-row-del）缺少 .diff-badge-del 徽章。")
        del_text = row.select_one(".diff-del-text")
        if not del_text or not _norm(del_text.get_text(" ", strip=True)):
            issues.append(f"HTML.DEL_NO_TEXT 第 {idx} 处删减行缺少带删除线的原文（.diff-del-text）。")
        del_note = row.select_one(".diff-del-note")
        if not del_note or not _norm(del_note.get_text(" ", strip=True)):
            warnings.append(f"HTML.DEL_NO_NOTE 第 {idx} 处删减行建议用 .diff-del-note 说明删减/去重/延后原因。")

    return _html_report(
        source_label=source_label,
        active=active,
        require=require,
        issues=issues,
        warnings=warnings,
        stats={
            "banners": len(banners),
            "cell_diffs": len(cell_diffs),
            "row_adds": len(row_adds),
            "row_dels": len(row_dels),
            "banner_anchors": banner_anchor_count,
            **ann_stats,
        },
    )


def _html_report(
    *,
    source_label: str,
    active: bool,
    require: bool,
    issues: list[str],
    warnings: list[str],
    stats: dict[str, int],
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
            "SOP-153 HTML 评审标注样式（顶部 .review-banner 变动索引与唯一正文锚点、"
            "暖黄/绿/红 CSS 高亮声明、修改格同格上旧下新 .diff-old + .diff-new、"
            "新增行 tr.diff-row-add 与删减行 tr.diff-row-del + 删除线原文）"
            "及全文件禁写注释/解释语校验（TABLE.CELL_ANNOTATION + FILE.ANNOTATION + FILE.HTML_COMMENT）"
        ),
        "caught": (
            "静默裸改只留新文、漏写原文 .diff-old、漏拷暖黄高亮 CSS、顶部索引死锚点、"
            "顶部列出改动但正文未标黄、新旧文本相同、增删行缺徽章或被删原文，"
            "以及文件表格/正文/源码注释内塞入「XX说明：」「注：」「（图纸真值仅含…）」或 <!-- ... --> 解释废话"
        ),
        "judge": (
            "轻量级机械样式与文件无注释验证（仅作用于文件，绝不拦截对话回复里的正常解释）；"
            "业务规格是否正确、依据是否真实仍需由作者对照原件与会议记录核实。"
        ),
    }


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
        # Stop appending to last item once a standalone section heading starts (e.g. ## 待拍板).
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
    source_label: str = "<chat-input>",
) -> dict[str, Any]:
    """Run lightweight SOP-153 formal verification on a point-by-point chat comparison."""
    items = _parse_chat_items(text)
    issues: list[str] = []
    warnings: list[str] = []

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
            # Modification or unmarked change item: require explicit old->new (or explicit blank-before column fill).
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
        "issues": issues,
        "warnings": warnings,
        "covers": (
            "SOP-153 对话逐条对照单：有序编号、具体变动对象/定位、"
            "修改项旧→新对照（或新增正文/删减原文）、每条可追溯依据，"
            "以及禁止在同段或同列表项内堆叠多个内联序号项（LIST.INLINE）"
        ),
        "caught": (
            "纯散文汇总无编号、修改项缺少旧→新只写笼统结论、删减项不留原文、"
            "缺少会议/文档/拍板依据、同段或单个 bullet 内用 ①②③ 或 (1)(2) 连写堆成大段不换行"
        ),
        "judge": (
            "轻量级机械对照检查：确保左看 HTML、右核文字能逐条核验；"
            "引用的会议时间戳或拍板结论是否准确仍需对照原件核实。"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SOP-153 表格/PRD 评审改动样式轻量化 Formal Verification Lint")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_html = sub.add_parser("html", help="校验本地评审标注 HTML（同格上旧下新暖黄高亮 + 顶部锚点索引）")
    p_html.add_argument("file", type=Path, help="HTML 文件路径")
    p_html.add_argument(
        "--require",
        action="store_true",
        help="强制要求该文件必须包含评审改动标注样式（用于 PRD 评审稿或主人明确要求「用这种样式」时）",
    )
    p_html.add_argument("--json", action="store_true", help="输出结构化 JSON（含 covers/caught/judge）")

    p_chat = sub.add_parser("chat", help="校验对话框分模块逐条对照单（编号 + 定位 + 旧→新 + 依据）")
    p_chat.add_argument("file", type=Path, help="Markdown/TXT 对照单草稿路径")
    p_chat.add_argument("--min-items", type=int, default=1, help="最少变动条数（默认 1）")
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
        report = check_html(raw, require=args.require, source_label=str(args.file))
    elif args.cmd == "cells":
        fmt = args.format or ("html" if args.file.suffix.lower() in {".html", ".htm"} else "markdown")
        report = check_table_cell_annotations(raw, fmt=fmt, source_label=str(args.file))
    else:
        report = check_chat(
            raw,
            min_items=args.min_items,
            with_text_lint=args.with_text_lint,
            source_label=str(args.file),
        )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "✅ 通过" if report["ok"] else "❌ 未通过"
        print(f"[{report['mode']}] {status} · {report['file']}")
        if report["mode"] == "html":
            st = report["stats"]
            print(
                f"  统计：review-banner={st['banners']}，索引锚点={st['banner_anchors']}，"
                f"修改格={st['cell_diffs']}，新增行={st['row_adds']}，删减行={st['row_dels']}，"
                f"单元格注释拦截={st.get('cell_annotations', 0)}"
            )
        elif report["mode"] == "cells":
            st = report["stats"]
            print(
                f"  统计：核验表格 {st['tables_checked']} 张、单元格 {st['cells_checked']} 格，"
                f"拦截注释/解释语 {st['cell_annotations']} 处"
            )
        else:
            print(f"  统计：核验有序变动项 {report['items_checked']} 条")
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
