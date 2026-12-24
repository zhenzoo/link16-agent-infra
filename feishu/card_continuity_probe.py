#!/usr/bin/env python3
"""Deterministic AST-based continuity probe for Feishu Card 2.0 markdown fragments."""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from markdown_it import MarkdownIt

from outbound_links import split_code_regions


_PARSER = MarkdownIt("commonmark").enable("table")
_PART_HEADER_RE = re.compile(r"^\*\*(?:回复 )?\d+/\d+\*\*\r?\n\r?\n")
_BANNER_SEP_RE = re.compile(r"^[^\r\n]+\r?\n\r?\n---\r?\n\r?\n")
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})([^\r\n]*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*$")
_SKELETON_LINE_RE = re.compile(r"^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+（续）")
_BROKEN_AT_RE = re.compile(r"<at\b(?![^>]*></at>)")
_BROKEN_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]\r\n]{1,120}\]\(https?://[^\s\)\r\n]*$")
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+(.*)$")


def _strip_card_chrome(text: str) -> str:
    body = text or ""
    body = _BANNER_SEP_RE.sub("", body, count=1)
    body = _PART_HEADER_RE.sub("", body, count=1)
    return body


def _normalize_line(line: str) -> str:
    return " ".join((line or "").strip().split())


def _parse_doc_structure(text: str) -> dict:
    lines = text.splitlines()
    tokens = _PARSER.parse(text)
    code_block_lines: set[str] = set()
    fence_lines: set[str] = set()
    table_row_lines: set[str] = set()
    list_item_depths: dict[str, list[int]] = {}
    list_item_sequence: list[tuple[str, int]] = []
    heading_last_nonblank = False

    depth = 0
    in_table = False
    in_table_body = False
    last_block_type = ""

    for token in tokens:
        ttype = token.type
        if ttype == "code_block" and token.map:
            last_block_type = "code_block"
            for raw in token.content.splitlines():
                norm = _normalize_line(raw)
                if norm:
                    code_block_lines.add(norm)
        elif ttype == "fence" and token.map:
            last_block_type = "fence"
            for raw in token.content.splitlines():
                norm = _normalize_line(raw)
                if norm:
                    fence_lines.add(norm)
        elif ttype in ("bullet_list_open", "ordered_list_open"):
            depth += 1
            last_block_type = "list"
        elif ttype in ("bullet_list_close", "ordered_list_close"):
            depth = max(0, depth - 1)
        elif ttype == "list_item_open" and token.map:
            item_depth = max(0, depth - 1)
            first_idx = token.map[0]
            if 0 <= first_idx < len(lines):
                raw_line = lines[first_idx]
                if not _SKELETON_LINE_RE.match(raw_line):
                    m = _LIST_ITEM_RE.match(raw_line)
                    key = _normalize_line(m.group(1) if m else raw_line)
                    if key:
                        list_item_depths.setdefault(key, []).append(item_depth)
                        list_item_sequence.append((key, item_depth))
        elif ttype == "table_open":
            in_table = True
            last_block_type = "table"
        elif ttype == "table_close":
            in_table = False
            in_table_body = False
        elif ttype == "tbody_open":
            in_table_body = True
        elif ttype == "tbody_close":
            in_table_body = False
        elif ttype == "tr_open" and in_table_body and token.map:
            idx = token.map[0]
            if 0 <= idx < len(lines):
                norm = _normalize_line(lines[idx])
                if norm and "|" in norm:
                    table_row_lines.add(norm)
        elif ttype == "heading_open":
            last_block_type = "heading"
        elif ttype == "paragraph_open":
            last_block_type = "paragraph"
        elif ttype == "hr":
            last_block_type = "hr"

    heading_last_nonblank = last_block_type == "heading"
    return {
        "tokens": tokens,
        "lines": lines,
        "code_block_lines": code_block_lines,
        "fence_lines": fence_lines,
        "table_row_lines": table_row_lines,
        "list_item_depths": list_item_depths,
        "list_item_sequence": list_item_sequence,
        "ends_with_heading": heading_last_nonblank,
    }


def _has_unclosed_fence(text: str) -> bool:
    open_fence: tuple[str, int] | None = None
    for raw in text.splitlines():
        if open_fence is not None:
            m_close = _FENCE_CLOSE_RE.match(raw)
            if m_close:
                cm = m_close.group(1)
                if cm[0] == open_fence[0] and len(cm) >= open_fence[1]:
                    open_fence = None
            continue
        m_open = _FENCE_OPEN_RE.match(raw)
        if m_open:
            marker, info = m_open.group(1), m_open.group(2)
            if not (marker[0] == "`" and "`" in info):
                open_fence = (marker[0], len(marker))
    return open_fence is not None


def _inline_balance_counts(text: str) -> dict[str, int]:
    non_code = "".join(seg for seg, is_code in split_code_regions(text) if not is_code)
    cleaned = re.sub(r"\\.", "", non_code)
    bold = len(re.findall(r"(?<!\*)\*\*(?!\*)", cleaned))
    strike = len(re.findall(r"(?<!~)~~(?!~)", cleaned))
    stray_ticks = cleaned.count("`")
    return {"bold": bold, "strike": strike, "ticks": stray_ticks}


def _check_broken_inline(card_body: str, orig_balance: dict[str, int] | None) -> list[str]:
    issues: list[str] = []
    bal = _inline_balance_counts(card_body)
    if bal["ticks"] % 2 != 0 and (orig_balance is None or orig_balance["ticks"] % 2 == 0):
        issues.append("unbalanced_inline_backtick")
    if bal["bold"] % 2 != 0 and (orig_balance is None or orig_balance["bold"] % 2 == 0):
        issues.append("unbalanced_bold_marker")
    if bal["strike"] % 2 != 0 and (orig_balance is None or orig_balance["strike"] % 2 == 0):
        issues.append("unbalanced_strike_marker")

    non_code = "".join(seg for seg, is_code in split_code_regions(card_body) if not is_code)
    if _BROKEN_AT_RE.search(non_code):
        issues.append("broken_at_tag")
    for line in non_code.splitlines():
        if _BROKEN_MD_LINK_RE.search(line):
            issues.append("broken_markdown_link")
            break
    return issues


def probe_card_fragments(
    source: str,
    fragments: list,
    *,
    linkify_fn=None,
    hard_budget: int = 2800,
    banner_budget: int = 2980,
    card_json_max_bytes: int = 28000,
) -> list[dict]:
    """Run all 9 deterministic continuity invariants across split card fragments."""
    findings: list[dict] = []
    if not fragments:
        return [{"code": "EMPTY_FRAGMENTS", "part": 0, "detail": "no fragments produced"}]

    dict_mode = isinstance(fragments[0], dict)
    if dict_mode and all("content" in f for f in fragments):
        rejoined = "".join(str(f.get("content") or "") for f in fragments)
        if rejoined != source:
            findings.append({
                "code": "SOURCE_CONSERVATION",
                "part": 0,
                "detail": f"rejoined_len={len(rejoined)} source_len={len(source)}",
            })

    orig_linked = linkify_fn(source) if linkify_fn is not None else source
    orig_struct = _parse_doc_structure(orig_linked)
    orig_unclosed_fence = _has_unclosed_fence(orig_linked)
    orig_balance = _inline_balance_counts(orig_linked)
    orig_prose_lines: set[str] = set()
    for raw in orig_struct["lines"]:
        norm = _normalize_line(raw)
        if norm and norm not in orig_struct["fence_lines"] and norm not in orig_struct["code_block_lines"]:
            orig_prose_lines.add(norm)

    total = len(fragments)
    for idx, item in enumerate(fragments, 1):
        if isinstance(item, dict):
            rendered = str(item.get("rendered") or item.get("text") or "")
            recipe = item.get("render_recipe") or {}
            src_content = item.get("content")
            has_banner = bool(item.get("has_banner"))
        else:
            rendered = str(item or "")
            recipe = {}
            src_content = None
            has_banner = False

        final_md = linkify_fn(rendered) if linkify_fn is not None else rendered
        limit = banner_budget if has_banner else hard_budget

        if len(final_md) > limit:
            findings.append({
                "code": "POST_LINKIFY_BUDGET_OVERFLOW",
                "part": idx,
                "detail": f"final_len={len(final_md)} limit={limit}",
            })

        card_json = json.dumps(
            {
                "schema": "2.0",
                "config": {"streaming_mode": False, "wide_screen_mode": True},
                "body": {"elements": [{"tag": "markdown", "content": final_md}]},
            },
            ensure_ascii=False,
        )
        json_bytes = len(card_json.encode("utf-8"))
        if json_bytes > card_json_max_bytes:
            findings.append({
                "code": "CARD_JSON_BYTES_OVERFLOW",
                "part": idx,
                "detail": f"json_bytes={json_bytes} max={card_json_max_bytes}",
            })

        body = _strip_card_chrome(final_md)
        if not body.strip():
            findings.append({
                "code": "EMPTY_SHELL",
                "part": idx,
                "detail": "fragment body is empty after header",
            })
            continue

        if src_content is not None and not recipe.get("vertical") and not str(src_content).strip() and total > 1:
            findings.append({
                "code": "EMPTY_SHELL",
                "part": idx,
                "detail": "continuation fragment carries only whitespace source",
            })

        card_struct = _parse_doc_structure(body)

        for token in card_struct["tokens"]:
            if token.type != "code_block":
                continue
            cb_lines = [_normalize_line(ln) for ln in token.content.splitlines() if _normalize_line(ln)]
            unintended = [ln for ln in cb_lines if ln not in orig_struct["code_block_lines"]]
            if unintended:
                findings.append({
                    "code": "UNINTENDED_INDENTED_CODE",
                    "part": idx,
                    "detail": f"lines={len(unintended)} sample={unintended[0][:80]}",
                })
                break

        if not orig_unclosed_fence and _has_unclosed_fence(body):
            findings.append({
                "code": "UNCLOSED_FENCE",
                "part": idx,
                "detail": "fragment ends with an unclosed fenced code block",
            })

        inverted_prose = [
            ln for ln in card_struct["fence_lines"]
            if ln in orig_prose_lines and ln not in orig_struct["fence_lines"]
        ]
        if inverted_prose:
            findings.append({
                "code": "FENCE_INVERSION",
                "part": idx,
                "detail": f"prose_swallowed_into_fence sample={inverted_prose[0][:80]}",
            })

        if total > 1 and idx > 1:
            matched_pairs: list[tuple[int, int, str]] = []
            reported_collapse = False
            for key, card_depth in card_struct["list_item_sequence"]:
                orig_depths = orig_struct["list_item_depths"].get(key)
                if not orig_depths:
                    continue
                if card_depth in orig_depths:
                    orig_depth = card_depth
                else:
                    orig_depth = orig_depths[0]
                matched_pairs.append((orig_depth, card_depth, key))
                if not reported_collapse and orig_depth >= 1 and card_depth == 0:
                    reported_collapse = True
                    findings.append({
                        "code": "LIST_DEPTH_COLLAPSE",
                        "part": idx,
                        "detail": f"orig_depth={orig_depth} card_depth=0 sample={key[:60]}",
                    })
            for (od1, cd1, k1), (od2, cd2, _k2) in zip(matched_pairs, matched_pairs[1:]):
                if od1 > od2 and cd1 < cd2:
                    findings.append({
                        "code": "LIST_DEPTH_INVERSION",
                        "part": idx,
                        "detail": f"orig={od1}->{od2} card={cd1}->{cd2} sample={k1[:60]}",
                    })
                    break

        if not recipe.get("vertical") and orig_struct["table_row_lines"]:
            for raw in card_struct["lines"]:
                norm = _normalize_line(raw)
                if norm in orig_struct["table_row_lines"] and norm not in card_struct["table_row_lines"]:
                    findings.append({
                        "code": "BROKEN_TABLE_STRUCTURE",
                        "part": idx,
                        "detail": f"table_row_not_parsed_as_table sample={norm[:80]}",
                    })
                    break

        for inline_err in _check_broken_inline(body, orig_balance):
            findings.append({
                "code": "UNBALANCED_INLINE_SYNTAX",
                "part": idx,
                "detail": inline_err,
            })

        if idx < total and card_struct["ends_with_heading"]:
            findings.append({
                "code": "ORPHAN_HEADING",
                "part": idx,
                "detail": "non-final fragment ends with an orphan heading",
            })

        try:
            body.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            findings.append({
                "code": "UNICODE_ENCODING_ERROR",
                "part": idx,
                "detail": str(exc)[:80],
            })

    return findings


def probe_single_card_payload(
    payload: dict,
    *,
    hard_budget: int = 2980,
    card_json_max_bytes: int = 28000,
) -> list[dict]:
    """Fast runtime check on one outgoing Card 2.0 payload."""
    findings: list[dict] = []
    if not isinstance(payload, dict):
        return [{"code": "INVALID_PAYLOAD", "part": 1, "detail": "not a dict"}]
    elements = ((payload.get("body") or {}).get("elements")) or []
    md_blocks = [
        str(el.get("content") or "")
        for el in elements
        if isinstance(el, dict) and el.get("tag") == "markdown"
    ]
    if not md_blocks:
        return findings

    card_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    if card_bytes > card_json_max_bytes:
        findings.append({
            "code": "CARD_JSON_BYTES_OVERFLOW",
            "part": 1,
            "detail": f"json_bytes={card_bytes} max={card_json_max_bytes}",
        })

    for content in md_blocks:
        if len(content) > hard_budget:
            findings.append({
                "code": "POST_LINKIFY_BUDGET_OVERFLOW",
                "part": 1,
                "detail": f"content_len={len(content)} limit={hard_budget}",
            })
        body = _strip_card_chrome(content)
        if _has_unclosed_fence(body):
            findings.append({
                "code": "UNCLOSED_FENCE",
                "part": 1,
                "detail": "card contains an unclosed fenced code block",
            })
        for err in _check_broken_inline(body, None):
            if err in ("broken_at_tag", "broken_markdown_link"):
                findings.append({
                    "code": "UNBALANCED_INLINE_SYNTAX",
                    "part": 1,
                    "detail": err,
                })
    return findings


def record_continuity_anomaly(
    state_dir: Path | str,
    bot: str | None,
    findings: list[dict],
    *,
    answer_id: str | None = None,
) -> bool:
    """Persist sanitized, secret-free anomaly telemetry for bridge_doctor inspection."""
    if not findings:
        return True
    try:
        path = Path(state_dir) / "card-continuity-anomalies.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": int(time.time()),
            "bot": str(bot or "unknown"),
            "answer_id": str(answer_id or "")[:16],
            "codes": sorted({str(f.get("code") or "") for f in findings}),
            "count": len(findings),
            "digest": hashlib.sha256(
                json.dumps(findings, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()[:12],
        }
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False
