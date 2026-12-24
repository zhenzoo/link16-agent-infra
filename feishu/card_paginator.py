#!/usr/bin/env python3
"""Structure-aware Feishu Card 2.0 pagination preserving Markdown continuity."""
from __future__ import annotations

from bisect import bisect_right
from functools import lru_cache
import re
import unicodedata

from markdown_it import MarkdownIt

import card_tables
from outbound_links import split_code_regions


_PARSER = MarkdownIt("commonmark").enable("table")
_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|[\r\n]|$)")
_FENCE_OPEN_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})([^\r\n]*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*$")
_BULLET_LINE_RE = re.compile(r"^([ \t]*)([-*+])([ \t]+|$)(.*)$")
_ORDERED_LINE_RE = re.compile(r"^([ \t]*)(\d{1,9}[.)])([ \t]+|$)(.*)$")
_MD_LINK_CLEAN_RE = re.compile(r"!?\[([^\]\n]+)\]\([^)\n]+\)")
_MD_INLINE_STRIP_RE = re.compile(r"[`*~<>\\\[\]]+")
_AT_TAG_RE = re.compile(r"<at\b[^>]*>.*?</at>|<font\b[^>]*>|</font>|<text_tag\b[^>]*>.*?</text_tag>", re.IGNORECASE)
_INLINE_LINK_RE = re.compile(r"!?\[[^\]\n]+\]\((?:<[^>\n]+>|(?:\\.|[^()\n]|\([^()\n]*\))+)\)")
_BARE_URL_RE = re.compile(r"https?://[^\s<>\)\]\*\u0080-\U0010ffff]+")
_NUMBER_TOKEN_RE = re.compile(r"[+-]?(?:US\$|HK\$|[$¥€£])?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[%‰℃℉]|/\d+(?:\.\d+)?)?")
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9_À-ÖØ-öø-ÿА-Яа-яЁё]+")
_SENTENCE_BREAKS = frozenset("。！？!?；;")
_CLAUSE_BREAKS = frozenset("，、：:, ")


def _lines(text: str) -> list[str]:
    return _LINE_RE.findall(text)[:-1]


def _line_offsets(lines: list[str]) -> list[int]:
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    return offsets


def _clean_ancestor_title(raw: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    cleaned = _MD_LINK_CLEAN_RE.sub(r"\1", raw or "")
    cleaned = _AT_TAG_RE.sub("", cleaned)
    cleaned = _MD_INLINE_STRIP_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip("：: -—·•")
    if not cleaned:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    cut = max(1, max_chars - 1)
    while cut > 1 and _is_combining_or_joiner(cleaned, cut):
        cut -= 1
    return cleaned[:cut].rstrip() + "…"


def _is_combining_or_joiner(text: str, pos: int) -> bool:
    if pos <= 0 or pos >= len(text):
        return False
    prev_ch = text[pos - 1]
    curr_ch = text[pos]
    if prev_ch == "\u200d" or curr_ch == "\u200d":
        return True
    if unicodedata.combining(curr_ch):
        return True
    if curr_ch in ("\ufe0e", "\ufe0f"):
        return True
    if 0x1F3FB <= ord(curr_ch) <= 0x1F3FF:
        return True
    if 0x1F1E6 <= ord(prev_ch) <= 0x1F1FF and 0x1F1E6 <= ord(curr_ch) <= 0x1F1FF:
        return True
    return False


def _parse_list_prefix(line: str) -> tuple[str, str, int, int]:
    stripped = line.rstrip("\r\n")
    m = _BULLET_LINE_RE.match(stripped)
    if m:
        indent, marker, sep, rest = m.group(1), m.group(2), m.group(3), m.group(4)
        marker_full = marker + (sep if sep else " ")
        rest_start = len(indent) + len(marker) + len(sep)
        return indent, marker_full, rest_start, rest_start + len(rest)
    m = _ORDERED_LINE_RE.match(stripped)
    if m:
        indent, marker, sep, rest = m.group(1), m.group(2), m.group(3), m.group(4)
        marker_full = marker + (sep if sep else " ")
        rest_start = len(indent) + len(marker) + len(sep)
        return indent, marker_full, rest_start, rest_start + len(rest)
    lead = len(stripped) - len(stripped.lstrip(" \t"))
    return stripped[:lead], "- ", lead, len(stripped)


@lru_cache(maxsize=16)
def _analyze(text: str) -> dict:
    lines = _lines(text)
    offsets = _line_offsets(lines)
    tokens = _PARSER.parse(text)

    tables: list[tuple[int, int, int, tuple[int, ...], int, int]] = []
    fences: list[dict] = []
    list_items: list[dict] = []
    heading_lines: set[int] = set()
    blockquote_lines: set[int] = set()
    true_code_lines: set[int] = set()
    list_depth = 0
    has_lists = False
    has_fences = False
    has_headings = False
    has_blockquotes = False

    for token in tokens:
        ttype = token.type
        if ttype == "table_open" and token.map:
            first, last = token.map
            tables.append((
                offsets[first],
                offsets[first + 2],
                offsets[last],
                tuple(offsets[first + 3:last + 1]),
                first,
                last,
            ))
        elif ttype == "fence" and token.map:
            has_fences = True
            first, last = token.map
            open_line = lines[first].rstrip("\r\n")
            m_open = _FENCE_OPEN_RE.match(open_line)
            if m_open:
                indent, marker, info = m_open.group(1), m_open.group(2), m_open.group(3).rstrip()
            else:
                indent, marker, info = "", token.markup or "```", (token.info or "").strip()
            is_closed = False
            if last - 1 > first and last - 1 < len(lines):
                close_raw = lines[last - 1].rstrip("\r\n")
                m_close = _FENCE_CLOSE_RE.match(close_raw)
                if m_close:
                    cm = m_close.group(1)
                    if cm[0] == marker[0] and len(cm) >= len(marker):
                        is_closed = True
            body_start_line = min(first + 1, last)
            body_end_line = (last - 1) if is_closed else last
            fences.append({
                "line_start": first,
                "line_end": last,
                "start_off": offsets[first],
                "end_off": offsets[last],
                "body_start_line": body_start_line,
                "body_end_line": body_end_line,
                "body_start_off": offsets[body_start_line],
                "body_end_off": offsets[body_end_line],
                "indent": indent,
                "marker": marker,
                "info": info,
                "is_closed": is_closed,
            })
        elif ttype in ("bullet_list_open", "ordered_list_open"):
            has_lists = True
            list_depth += 1
        elif ttype in ("bullet_list_close", "ordered_list_close"):
            list_depth = max(0, list_depth - 1)
        elif ttype == "list_item_open" and token.map:
            first, last = token.map
            indent, marker, r_start, r_end = _parse_list_prefix(lines[first])
            base_off = offsets[first]
            list_items.append({
                "depth": max(0, list_depth - 1),
                "line_start": first,
                "line_end": last,
                "indent": indent,
                "marker": marker,
                "title_start": base_off + r_start,
                "title_end": base_off + r_end,
            })
        elif ttype == "heading_open" and token.map:
            has_headings = True
            first, last = token.map
            for li in range(first, last):
                heading_lines.add(li)
        elif ttype == "blockquote_open" and token.map:
            has_blockquotes = True
            first, last = token.map
            for li in range(first, last):
                blockquote_lines.add(li)
        elif ttype == "code_block" and token.map:
            first, last = token.map
            for li in range(first, last):
                true_code_lines.add(li)

    n_lines = len(lines)
    enclosing_lists: list[list[dict]] = [[] for _ in range(n_lines)]
    for item in list_items:
        s = max(0, item["line_start"])
        e = min(n_lines, item["line_end"])
        for li in range(s, e):
            enclosing_lists[li].append(item)
    for li in range(n_lines):
        if len(enclosing_lists[li]) > 1:
            enclosing_lists[li].sort(key=lambda x: (x["depth"], x["line_start"]))

    fence_by_line: list[dict | None] = [None] * n_lines
    for f in fences:
        for li in range(f["line_start"], min(n_lines, f["line_end"])):
            fence_by_line[li] = f

    table_in_list = any(bool(enclosing_lists[t[4]]) for t in tables if t[4] < n_lines)

    return {
        "lines": lines,
        "offsets": offsets,
        "tables": tuple(tables),
        "fences": tuple(fences),
        "list_items": tuple(list_items),
        "enclosing_lists": enclosing_lists,
        "fence_by_line": fence_by_line,
        "heading_lines": heading_lines,
        "blockquote_lines": blockquote_lines,
        "true_code_lines": true_code_lines,
        "has_lists": has_lists,
        "has_fences": has_fences,
        "has_headings": has_headings,
        "has_blockquotes": has_blockquotes,
        "table_in_list": table_in_list,
    }


def _line_index_at(offsets: list[int], pos: int) -> int:
    if not offsets or len(offsets) <= 1:
        return 0
    idx = bisect_right(offsets, pos) - 1
    return max(0, min(idx, len(offsets) - 2))


def _has_long_styled_line(text: str, budget: int) -> bool:
    threshold = max(64, budget - 32)
    for line in text.splitlines():
        if len(line) > threshold:
            if any(tok in line for tok in ("**", "~~", "`", "[", "<at", "http://", "https://")):
                return True
            if any(ord(ch) > 127 for ch in line):
                return True
    return False


def needs_structured_pagination(text: str, budget: int, *, linkify_fn=None) -> bool:
    """Decide whether an answer requires v4 structured pagination over legacy v2/v3."""
    if not text:
        return False
    info = _analyze(text)
    if info["has_lists"] or info["has_fences"] or info["has_headings"] or info["has_blockquotes"]:
        return True
    if info["table_in_list"]:
        return True
    if _has_long_styled_line(text, budget):
        return True
    if linkify_fn is not None:
        linked = linkify_fn(text)
        if len(linked) > len(text) and len(linked) > budget:
            return True
    return False


def _render_ancestors(text: str, ancestors: list, *, blank_after: bool = False) -> str:
    if not ancestors:
        return ""
    lines_out: list[str] = []
    for entry in ancestors:
        if not (isinstance(entry, (list, tuple)) and len(entry) == 5):
            raise ValueError("invalid ancestor recipe entry")
        t_start, t_end, indent, marker, max_chars = entry
        if not (isinstance(t_start, int) and isinstance(t_end, int) and 0 <= t_start <= t_end <= len(text)):
            raise ValueError("invalid ancestor source range")
        if not (isinstance(indent, str) and isinstance(marker, str) and isinstance(max_chars, int) and max_chars >= 0):
            raise ValueError("invalid ancestor metadata")
        snippet = _clean_ancestor_title(text[t_start:t_end], max_chars)
        label = f"（续）{snippet}" if snippet else "（续）"
        lines_out.append(f"{indent}{marker}{label}")
    sep = "\n\n" if blank_after else "\n"
    return "\n".join(lines_out) + sep


def render_slice(text: str, start: int, end: int, recipe: dict | None) -> str:
    """Rebuild a frozen fragment display purely from source offsets and recipe metadata."""
    if not (0 <= start <= end <= len(text)):
        raise ValueError("invalid slice source range")
    if not recipe:
        return text[start:end]
    if "vertical" in recipe:
        if set(recipe) != {"vertical"}:
            raise ValueError("invalid vertical recipe combination")
        return card_tables.render_slice(text, start, end, recipe)

    allowed = {
        "ancestors",
        "ancestor_blank",
        "header",
        "fence_open",
        "fence_close",
        "inline_open",
        "inline_close",
    }
    if not set(recipe).issubset(allowed):
        raise ValueError("unknown structured render recipe key")

    prefix_parts: list[str] = []
    if "ancestors" in recipe:
        prefix_parts.append(
            _render_ancestors(text, recipe["ancestors"], blank_after=bool(recipe.get("ancestor_blank")))
        )
    if "header" in recipe:
        header = recipe["header"]
        if not (isinstance(header, (list, tuple)) and len(header) == 2):
            raise ValueError("invalid table header recipe")
        left, right = header
        if not (isinstance(left, int) and isinstance(right, int) and 0 <= left < right <= start):
            raise ValueError("invalid table header range")
        prefix_parts.append(text[left:right])
    if "fence_open" in recipe:
        fo = recipe["fence_open"]
        if not (isinstance(fo, (list, tuple)) and len(fo) == 3 and all(isinstance(x, str) for x in fo)):
            raise ValueError("invalid fence_open recipe")
        indent, marker, info_str = fo
        prefix_parts.append(f"{indent}{marker}{info_str}\n")
    if "inline_open" in recipe:
        io_delim = recipe["inline_open"]
        if not isinstance(io_delim, str) or not io_delim:
            raise ValueError("invalid inline_open recipe")
        prefix_parts.append(io_delim)

    body = text[start:end]

    suffix_parts: list[str] = []
    if "inline_close" in recipe:
        ic_delim = recipe["inline_close"]
        if not isinstance(ic_delim, str) or not ic_delim:
            raise ValueError("invalid inline_close recipe")
        suffix_parts.append(ic_delim)
    if "fence_close" in recipe:
        fc = recipe["fence_close"]
        if not (isinstance(fc, (list, tuple)) and len(fc) == 2 and all(isinstance(x, str) for x in fc)):
            raise ValueError("invalid fence_close recipe")
        indent, marker = fc
        lead_nl = "" if body.endswith(("\n", "\r")) else "\n"
        suffix_parts.append(f"{lead_nl}{indent}{marker}")

    return "".join(prefix_parts) + body + "".join(suffix_parts)


def _active_ancestors_for_start(text: str, info: dict, start: int, capacity: int) -> tuple[list, bool]:
    lines = info["lines"]
    offsets = info["offsets"]
    enclosing_lists = info["enclosing_lists"]
    if not lines or start >= len(text):
        return [], False

    li = _line_index_at(offsets, start)
    nb_li = li
    while nb_li < len(lines) and not lines[nb_li].strip():
        nb_li += 1
    if nb_li >= len(lines):
        return [], False

    chain = enclosing_lists[nb_li]
    if not chain:
        return [], False

    innermost = chain[-1]
    at_item_start = (nb_li == innermost["line_start"] and start <= offsets[nb_li])
    parents = chain[:-1] if at_item_start else chain
    if not parents:
        return [], False

    need_blank = False
    if not at_item_start and nb_li == li and start == offsets[nb_li]:
        fence_here = info["fence_by_line"][nb_li]
        table_here = any(t[4] <= nb_li < t[5] for t in info["tables"])
        if not fence_here and not table_here:
            if nb_li > 0 and not lines[nb_li - 1].strip():
                need_blank = True

    max_budget = max(40, capacity // 3)
    for snippet_cap in (36, 20, 10, 0):
        candidate = [
            [
                item["title_start"],
                item["title_end"],
                item["indent"],
                item["marker"],
                snippet_cap,
            ]
            for item in parents
        ]
        rendered = _render_ancestors(text, candidate, blank_after=need_blank)
        if len(rendered) <= max_budget:
            return candidate, need_blank

    candidate = [
        [item["title_start"], item["title_end"], item["indent"], item["marker"], 0]
        for item in parents
    ]
    return candidate, need_blank


def _safe_fence_marker(base_marker: str, body: str) -> str:
    ch = base_marker[0]
    need = len(base_marker)
    for line in body.splitlines():
        s = line.lstrip(" \t")
        if s.startswith(ch * 3):
            run = 0
            while run < len(s) and s[run] == ch:
                run += 1
            if run >= need:
                need = run + 1
    return ch * need


def _atomic_spans(segment: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for regex in (_AT_TAG_RE, _INLINE_LINK_RE, _BARE_URL_RE, _NUMBER_TOKEN_RE, _WORD_TOKEN_RE):
        for m in regex.finditer(segment):
            spans.append((m.start(), m.end()))
    pos = 0
    for seg, is_code in split_code_regions(segment):
        if is_code and len(seg) <= 120:
            spans.append((pos, pos + len(seg)))
        pos += len(seg)
    if not spans:
        return []
    spans.sort()
    merged: list[tuple[int, int]] = [spans[0]]
    for s, e in spans[1:]:
        if s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return merged


def _open_inline_delimiter(segment: str, initial: str | None = None) -> str | None:
    text = (initial or "") + segment
    n = len(text)
    i = 0
    code_ticks = 0
    bold_open = False
    strike_open = False
    while i < n:
        ch = text[i]
        if code_ticks:
            if ch == "`":
                run = 0
                while i + run < n and text[i + run] == "`":
                    run += 1
                if run == code_ticks:
                    code_ticks = 0
                i += run
                continue
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            run = 0
            while i + run < n and text[i + run] == "`":
                run += 1
            code_ticks = run
            i += run
            continue
        if ch == "*" and i + 1 < n and text[i + 1] == "*":
            bold_open = not bold_open
            i += 2
            continue
        if ch == "~" and i + 1 < n and text[i + 1] == "~":
            strike_open = not strike_open
            i += 2
            continue
        i += 1
    if code_ticks:
        return "`" * code_ticks
    if bold_open:
        return "**"
    if strike_open:
        return "~~"
    return None


def _pick_inline_cut(line_seg: str, max_len: int, active_inline: str | None) -> tuple[int, str | None]:
    if max_len >= len(line_seg):
        return len(line_seg), None
    limit = max(1, max_len)
    spans = _atomic_spans(line_seg[: min(len(line_seg), limit + 200)])

    def adjust_safe(pos: int) -> int:
        p = min(pos, limit)
        while p > 1 and _is_combining_or_joiner(line_seg, p):
            p -= 1
        if p > 1 and p < len(line_seg):
            if line_seg[p - 1] == "*" and line_seg[p] == "*":
                p -= 1
            elif line_seg[p - 1] == "~" and line_seg[p] == "~":
                p -= 1
            elif line_seg[p - 1] == "`" and line_seg[p] == "`":
                p -= 1
        for s, e in spans:
            if s < p < e:
                if s >= max(1, limit // 4):
                    p = s
                break
        return max(1, p)

    min_sentence = max(1, int(limit * 0.6))
    for p in range(limit, min_sentence - 1, -1):
        ch = line_seg[p - 1]
        if ch in _SENTENCE_BREAKS:
            cand = adjust_safe(p)
            if cand >= min_sentence:
                delim = _open_inline_delimiter(line_seg[:cand], active_inline)
                if delim is None or cand + len(delim) <= max_len:
                    return cand, delim

    min_clause = max(1, int(limit * 0.7))
    for p in range(limit, min_clause - 1, -1):
        ch = line_seg[p - 1]
        if ch in _CLAUSE_BREAKS:
            cand = adjust_safe(p)
            if cand >= min_clause:
                delim = _open_inline_delimiter(line_seg[:cand], active_inline)
                if delim is None or cand + len(delim) <= max_len:
                    return cand, delim

    cand = adjust_safe(limit)
    delim = _open_inline_delimiter(line_seg[:cand], active_inline)
    if delim and cand + len(delim) > max_len and cand > len(delim):
        cand = adjust_safe(max(1, max_len - len(delim)))
        delim = _open_inline_delimiter(line_seg[:cand], active_inline)
        if delim and cand + len(delim) > max_len:
            delim = None
    return max(1, cand), delim


def _effective_length(display: str, linkify_fn) -> int:
    if linkify_fn is None:
        return len(display)
    linked = linkify_fn(display)
    return max(len(display), len(linked))


def _pull_back_orphan_headings(text: str, info: dict, start: int, stop: int) -> int:
    if stop >= len(text) or stop <= start:
        return stop
    lines = info["lines"]
    offsets = info["offsets"]
    heading_lines = info["heading_lines"]
    if not heading_lines:
        return stop

    scan = _line_index_at(offsets, stop - 1)
    pulled = False
    while scan >= 0 and offsets[scan] >= start:
        while scan >= 0 and offsets[scan] >= start and not lines[scan].strip():
            scan -= 1
        if scan < 0 or offsets[scan] < start or scan not in heading_lines:
            break
        pulled = True
        while scan > 0 and (scan - 1) in heading_lines and offsets[scan - 1] >= start:
            scan -= 1
        scan -= 1
    if not pulled:
        return stop
    cand_li = scan + 1
    while cand_li < len(lines) and not lines[cand_li].strip():
        cand_li += 1
    candidate = offsets[cand_li] if cand_li < len(offsets) else start
    return candidate if candidate > start else stop


def _is_heading_only_prefix(info: dict, start: int, stop: int) -> bool:
    if stop <= start:
        return True
    lines = info["lines"]
    offsets = info["offsets"]
    heading_lines = info["heading_lines"]
    first_li = _line_index_at(offsets, start)
    last_li = _line_index_at(offsets, stop - 1)
    saw_nonblank = False
    for li in range(first_li, last_li + 1):
        if not lines[li].strip():
            continue
        saw_nonblank = True
        if li not in heading_lines:
            return False
    return saw_nonblank


def _build_candidate(
    text: str,
    info: dict,
    start: int,
    room: int,
    base_recipe: dict,
    oversized_tables: set[int],
    active_inline: str | None,
    capacity: int,
) -> tuple[int, dict, str | None]:
    tables = info["tables"]
    fences = info["fences"]
    offsets = info["offsets"]

    if room <= 0:
        raise ValueError("fragment capacity too small for continuation context")

    cur_fence = next((f for f in fences if f["start_off"] <= start < f["end_off"]), None)
    if cur_fence is not None and start + room < cur_fence["end_off"]:
        recipe = dict(base_recipe)
        stop = min(len(text), start + room)
        close_marker = cur_fence["marker"]
        if start > cur_fence["body_start_off"] and text[start - 1] != "\n":
            close_marker = _safe_fence_marker(cur_fence["marker"], text[start:stop])
        close_overhead = len(cur_fence["indent"]) + len(close_marker) + 1
        eff_room = room - close_overhead
        if eff_room <= 0:
            raise ValueError("fragment capacity too small for fence closing marker")
        max_stop = min(cur_fence["body_end_off"], start + eff_room)
        if max_stop <= start:
            max_stop = min(cur_fence["end_off"], start + max(1, eff_room))

        nl = text.rfind("\n", start, max_stop)
        if nl >= start:
            stop = nl + 1
        else:
            stop = max_stop

        if cur_fence["is_closed"] and stop >= cur_fence["body_end_off"] and cur_fence["body_end_off"] > start:
            prev_nl = text.rfind("\n", start, cur_fence["body_end_off"] - 1)
            if prev_nl >= start:
                stop = prev_nl + 1
            elif start + room >= cur_fence["end_off"]:
                return cur_fence["end_off"], recipe, None

        if stop <= start:
            stop = min(cur_fence["end_off"], start + max(1, eff_room))
        if stop >= cur_fence["end_off"]:
            return stop, recipe, None

        if start > cur_fence["body_start_off"] and text[start - 1] != "\n":
            close_marker = _safe_fence_marker(cur_fence["marker"], text[start:stop])
        recipe["fence_close"] = [cur_fence["indent"], close_marker]
        return stop, recipe, None

    recipe = dict(base_recipe)
    stop = min(len(text), start + room)
    forced_inline_next: str | None = None

    if stop < len(text):
        newline = text.rfind("\n", start, stop)
        if newline >= start and text[start:newline + 1].strip():
            stop = newline + 1
        else:
            cut_rel, next_delim = _pick_inline_cut(text[start:], room, active_inline)
            stop = start + cut_rel
            if next_delim:
                recipe["inline_close"] = next_delim
                forced_inline_next = next_delim
            return stop, recipe, forced_inline_next

    if cur_fence is not None and stop < cur_fence["end_off"]:
        stop = cur_fence["end_off"]

    for left, head, right, rows, _ls, _le in tables:
        if left < start or left >= stop:
            continue
        if left in oversized_tables:
            stop = left
            break

    for left, head, right, rows, _ls, _le in tables:
        if not left < stop < right:
            continue
        first_row_end = rows[0] if rows else head
        heading_only = _is_heading_only_prefix(info, start, left)
        if left > start and not heading_only and (right - left <= capacity or stop < first_row_end):
            stop = left
        else:
            row_cut = max((end for end in rows if start < end <= stop), default=0)
            stop = row_cut if row_cut > start else left
        break

    for f in fences:
        if f["start_off"] < start or f["start_off"] >= stop:
            continue
        if f["end_off"] <= stop:
            continue
        fence_len = f["end_off"] - f["start_off"]
        heading_only = _is_heading_only_prefix(info, start, f["start_off"])
        if f["start_off"] > start and not heading_only and fence_len <= capacity:
            stop = f["start_off"]
            break
        close_overhead = len(f["indent"]) + len(f["marker"]) + 1
        max_f_stop = min(f["body_end_off"], start + room - close_overhead)
        if max_f_stop <= f["body_start_off"]:
            if f["start_off"] > start:
                stop = f["start_off"]
                break
            max_f_stop = min(f["end_off"], start + max(1, room - close_overhead))
        nl = text.rfind("\n", f["body_start_off"], max_f_stop)
        if nl >= f["body_start_off"]:
            stop = nl + 1
        elif f["start_off"] > start and not heading_only:
            stop = f["start_off"]
            break
        else:
            stop = max_f_stop
        if f["is_closed"] and stop >= f["body_end_off"]:
            prev_nl = text.rfind("\n", f["body_start_off"], f["body_end_off"] - 1)
            if prev_nl >= f["body_start_off"]:
                stop = prev_nl + 1
            elif f["start_off"] > start:
                stop = f["start_off"]
                break
        if stop < f["end_off"]:
            recipe["fence_close"] = [f["indent"], f["marker"]]
        break

    if "fence_close" not in recipe:
        pulled = _pull_back_orphan_headings(text, info, start, stop)
        if cur_fence is None or pulled >= cur_fence["end_off"]:
            stop = pulled
        if stop < len(text) and _is_heading_only_prefix(info, start, stop):
            rem_room = room - (stop - start)
            next_is_special = (
                any(t[0] <= stop < t[2] for t in tables)
                or any(f["start_off"] <= stop < f["end_off"] for f in fences)
            )
            if rem_room >= 24 and not next_is_special:
                next_nl = text.find("\n", stop)
                next_line_seg = text[stop:next_nl] if next_nl >= stop else text[stop:]
                if next_line_seg.strip():
                    cut_rel, next_delim = _pick_inline_cut(next_line_seg, rem_room, active_inline)
                    if cut_rel > 0:
                        stop = stop + cut_rel
                        if next_delim:
                            recipe["inline_close"] = next_delim
                            forced_inline_next = next_delim

    if stop < len(text) and not text[stop:].strip():
        tail_len = len(text) - stop
        if (stop - start) + tail_len <= room:
            stop = len(text)
        else:
            prev_nl = text.rfind("\n", start, max(start, stop - 1))
            if prev_nl >= start and (cur_fence is None or prev_nl + 1 >= cur_fence["end_off"]):
                stop = prev_nl + 1

    if stop <= start:
        nl = text.find("\n", start)
        if nl >= start and nl + 1 - start <= room:
            stop = nl + 1
        else:
            cut_rel, next_delim = _pick_inline_cut(text[start:], room, active_inline)
            stop = start + cut_rel
            if next_delim:
                recipe["inline_close"] = next_delim
                forced_inline_next = next_delim

    return stop, recipe, forced_inline_next


def split_structured(
    text: str,
    capacity: int,
    split_exact=None,
    *,
    linkify_fn=None,
) -> list[tuple[int, int, dict]]:
    """Return (source_start, source_end, render_recipe) slices under display & linkified budget."""
    if capacity <= 0:
        raise ValueError("fragment capacity must be positive")
    if not text:
        return [(0, 0, {})]

    info = _analyze(text)
    tables = info["tables"]
    fences = info["fences"]

    oversized_tables: set[int] = set()
    for left, head, right, rows, _ls, _le in tables:
        row_starts = (head,) + rows[:-1]
        longest = max((b - a for a, b in zip(row_starts, rows)), default=0)
        header_len = head - left
        if header_len + longest > capacity:
            oversized_tables.add(left)
        elif linkify_fn is not None:
            sample_hdr = text[left:head]
            for a, b in zip(row_starts, rows):
                if _effective_length(sample_hdr + text[a:b], linkify_fn) > capacity:
                    oversized_tables.add(left)
                    break

    result: list[tuple[int, int, dict]] = []
    start = 0
    active_inline: str | None = None

    while start < len(text):
        cur_table = next((t for t in tables if t[0] <= start < t[2]), None)
        if cur_table and cur_table[0] in oversized_tables:
            left, _head, right, _rows, _ls, _le = cur_table
            value = card_tables._vertical(text[left:right])
            offset = 0
            while offset < len(value):
                prefix = card_tables._vertical_context(text[left:right], offset)
                room = capacity - len(prefix)
                if room <= 0:
                    raise ValueError("fragment capacity too small for table context")
                hi = min(len(value), offset + room)
                if hi < len(value):
                    nl = value.rfind("\n", offset, hi)
                    if nl >= offset:
                        hi = nl + 1
                    else:
                        cut_rel, _delim = _pick_inline_cut(value[offset:], room, None)
                        hi = offset + cut_rel
                if linkify_fn is not None:
                    while hi > offset + 1 and _effective_length(prefix + value[offset:hi], linkify_fn) > capacity:
                        shrink_room = max(1, (hi - offset) * 3 // 4)
                        nl = value.rfind("\n", offset, offset + shrink_room)
                        if nl >= offset and nl + 1 > offset:
                            hi = nl + 1
                        else:
                            cut_rel, _delim = _pick_inline_cut(value[offset:], shrink_room, None)
                            hi = min(hi - 1, offset + max(1, cut_rel))
                recipe = {"vertical": [left, right, offset, hi]}
                result.append((left if not offset else right, right, recipe))
                offset = hi
            start = right
            active_inline = None
            continue

        base_recipe: dict = {}
        cur_fence = next((f for f in fences if f["start_off"] < start < f["end_off"]), None)

        if start > 0:
            ancestors, need_blank = _active_ancestors_for_start(text, info, start, capacity)
            if ancestors:
                base_recipe["ancestors"] = ancestors
                if need_blank:
                    base_recipe["ancestor_blank"] = True

        if cur_table and start >= cur_table[1]:
            base_recipe["header"] = [cur_table[0], cur_table[1]]

        if cur_fence is not None:
            open_marker = cur_fence["marker"]
            if start > cur_fence["body_start_off"] and text[start - 1] != "\n":
                body_end = min(cur_fence["body_end_off"], start + capacity)
                if body_end < cur_fence["body_end_off"]:
                    open_marker = _safe_fence_marker(cur_fence["marker"], text[start:body_end])
            base_recipe["fence_open"] = [cur_fence["indent"], open_marker, cur_fence["info"]]

        if active_inline is not None:
            base_recipe["inline_open"] = active_inline

        prefix_only = render_slice(text, start, start, base_recipe)
        room = capacity - len(prefix_only)
        if room <= 0 and "ancestors" in base_recipe:
            minimal = [
                [a[0], a[1], a[2], a[3], 0]
                for a in base_recipe["ancestors"]
            ]
            base_recipe["ancestors"] = minimal
            prefix_only = render_slice(text, start, start, base_recipe)
            room = capacity - len(prefix_only)
        if room <= 0:
            raise ValueError("fragment capacity too small for continuation context")

        stop, recipe, next_inline = _build_candidate(
            text, info, start, room, base_recipe, oversized_tables, active_inline, capacity,
        )
        display = render_slice(text, start, stop, recipe)

        if linkify_fn is not None and _effective_length(display, linkify_fn) > capacity:
            lo_room = 1
            hi_room = max(1, stop - start)
            best: tuple[int, dict, str | None] | None = None
            cur_room = max(1, int(hi_room * capacity / max(capacity + 1, _effective_length(display, linkify_fn))))
            for _ in range(14):
                cand_stop, cand_recipe, cand_inline = _build_candidate(
                    text, info, start, cur_room, base_recipe, oversized_tables, active_inline, capacity,
                )
                cand_display = render_slice(text, start, cand_stop, cand_recipe)
                eff = _effective_length(cand_display, linkify_fn)
                if eff <= capacity:
                    best = (cand_stop, cand_recipe, cand_inline)
                    lo_room = cur_room + 1
                else:
                    hi_room = min(hi_room - 1, cur_room - 1)
                if lo_room > hi_room:
                    break
                cur_room = (lo_room + hi_room) // 2
            if best is not None:
                stop, recipe, next_inline = best
            else:
                min_stop = min(len(text), start + 1)
                while min_stop < len(text) and _is_combining_or_joiner(text, min_stop):
                    min_stop += 1
                stop = min_stop
                recipe = dict(base_recipe)
                next_inline = active_inline

        if stop <= start:
            raise ValueError("structured pagination made no progress")

        result.append((start, stop, recipe))
        start = stop
        active_inline = next_inline

    return result


def paginate_chunks(text: str, budget: int, split_exact, *, linkify_fn=None) -> list[str]:
    """Render paginated chunks for progress, ask, and proactive cards."""
    if not text:
        return [text]
    if not needs_structured_pagination(text, budget, linkify_fn=linkify_fn):
        return [
            card_tables.render_slice(text, s, e, r)
            for s, e, r in card_tables.split_tables(text, budget, split_exact)
        ]
    slices = split_structured(text, budget, split_exact, linkify_fn=linkify_fn)
    return [render_slice(text, s, e, r) for s, e, r in slices]
