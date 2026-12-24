#!/usr/bin/env python3
"""Pure, idempotent Markdown safety rules for Feishu-bound text."""
from __future__ import annotations

import re


_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|[\r\n]|$)")
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})([^\r\n]*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*[\r\n]*$")
_MD_LINK_RE = re.compile(
    r"(?<!!)\[([^\]\n]+)\]\((<[^>\n]+>|(?:\\.|[^()\n]|\([^()\n]*\))+)\)"
)
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_WINDOWS_DRIVE_RE = re.compile(r"^/?[A-Za-z]:[\\/]")
_BARE_FILE_URI_RE = re.compile(r"(?<![\w(])file:///[^\s<>\]\)]+", re.IGNORECASE)
_BLOCKQUOTE_PREFIX_RE = re.compile(r"^[ \t]*(?:>[ \t]*)+", re.MULTILINE)
_BARE_URL_RE = re.compile(r"(?<![\(\[\]/])\bhttps?://[^\s<>\)\]\*\u0080-\U0010ffff]+")
_IMG_MD_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_URL_TRAIL = ".,;:'\"。，、；：！？"
_CODE_URL_ONLY_RE = re.compile(
    r"```[ \t\r\n]*(https?://[^\s`]+)[ \t\r\n]*```|`[ \t]*(https?://[^\s`]+)[ \t]*`"
)


def _split_inline_code_line(line: str) -> list[tuple[str, bool]]:
    if "`" not in line:
        return [(line, False)]
    out: list[tuple[str, bool]] = []
    n = len(line)
    pos = 0
    plain_start = 0
    while pos < n:
        if line[pos] != "`":
            pos += 1
            continue
        run_end = pos
        while run_end < n and line[run_end] == "`":
            run_end += 1
        tick_len = run_end - pos
        search = run_end
        close_start = -1
        while search < n:
            if line[search] != "`":
                search += 1
                continue
            cand_end = search
            while cand_end < n and line[cand_end] == "`":
                cand_end += 1
            if cand_end - search == tick_len:
                close_start = search
                break
            search = cand_end
        if close_start >= 0:
            if pos > plain_start:
                out.append((line[plain_start:pos], False))
            close_end = close_start + tick_len
            out.append((line[pos:close_end], True))
            pos = close_end
            plain_start = pos
        else:
            pos = run_end
    if plain_start < n:
        out.append((line[plain_start:], False))
    return out


def split_code_regions(text: str) -> list[tuple[str, bool]]:
    """Split text into alternating (segment, is_code) pairs honoring CommonMark fences and inline code."""
    if not text:
        return []
    lines = _LINE_RE.findall(text)[:-1]
    raw_parts: list[tuple[str, bool]] = []
    open_fence: tuple[str, int] | None = None
    fence_buf: list[str] = []

    for line in lines:
        if open_fence is not None:
            fence_buf.append(line)
            m_close = _FENCE_CLOSE_RE.match(line)
            if m_close:
                marker = m_close.group(1)
                if marker[0] == open_fence[0] and len(marker) >= open_fence[1]:
                    raw_parts.append(("".join(fence_buf), True))
                    fence_buf = []
                    open_fence = None
            continue

        stripped_eol = line.rstrip("\r\n")
        m_open = _FENCE_OPEN_RE.match(stripped_eol)
        if m_open:
            marker = m_open.group(1)
            info = m_open.group(2)
            if not (marker[0] == "`" and "`" in info):
                open_fence = (marker[0], len(marker))
                fence_buf = [line]
                continue

        raw_parts.extend(_split_inline_code_line(line))

    if fence_buf:
        raw_parts.append(("".join(fence_buf), True))

    merged: list[tuple[str, bool]] = []
    for seg, is_code in raw_parts:
        if not seg:
            continue
        if merged and merged[-1][1] == is_code:
            merged[-1] = (merged[-1][0] + seg, is_code)
        else:
            merged.append((seg, is_code))
    return merged


def _flatten_blockquotes(text: str) -> str:
    """Turn Markdown quotes into plain paragraphs without touching code."""
    marker = "\ue000FEISHU_QUOTE\ue001"
    while marker in text:
        marker += "\ue002"

    regions = split_code_regions(text)
    changed = False
    rebuilt: list[str] = []
    for seg, is_code in regions:
        if is_code:
            rebuilt.append(seg)
            continue
        updated, count = _BLOCKQUOTE_PREFIX_RE.subn(marker, seg)
        changed = changed or bool(count)
        rebuilt.append(updated)
    if not changed:
        return text

    marked = "".join(rebuilt)
    lines = marked.splitlines(keepends=True)
    quoted = [line.startswith(marker) for line in lines]
    newline = "\r\n" if "\r\n" in text else "\n"
    result: list[str] = []
    for index, line in enumerate(lines):
        if not quoted[index]:
            result.append(line)
            continue

        first = index == 0 or not quoted[index - 1]
        last = index + 1 == len(lines) or not quoted[index + 1]
        if first and result and result[-1].strip():
            if not result[-1].endswith(("\n", "\r")):
                result[-1] += newline
            result.append(newline)

        result.append(line[len(marker):])

        if last and index + 1 < len(lines) and lines[index + 1].strip():
            if not result[-1].endswith(("\n", "\r")):
                result[-1] += newline
            result.append(newline)
    return "".join(result)


def _target_core(raw: str) -> str:
    target = (raw or "").strip()
    if target.startswith("<") and target.endswith(">"):
        return target[1:-1].strip()
    return target.split(maxsplit=1)[0] if target else ""


def _is_external(target: str) -> bool:
    return target.lower().startswith(("http://", "https://"))


def _is_local(target: str) -> bool:
    low = target.lower()
    if not target or target.startswith("#") or _is_external(target):
        return False
    if low.startswith("file:///") or _WINDOWS_DRIVE_RE.match(target):
        return True
    if target.startswith(("\\\\", "/")):
        return True
    return not _SCHEME_RE.match(target)


def _local_display(target: str) -> str:
    shown = target.strip()
    if shown.lower().startswith("file:///"):
        shown = shown[8:]
    if re.match(r"^/[A-Za-z]:[\\/]", shown):
        shown = shown[1:]
    return shown


def _is_delivery_url(url: str) -> bool:
    m = re.match(r"^https?://([^/?#]+)([^?#]*)", url, re.IGNORECASE)
    if not m:
        return False
    host, path = m.group(1).lower(), m.group(2).lower()
    is_docx = path.startswith("/docx/") and (
        host == "feishu.cn" or host.endswith(".feishu.cn")
        or host == "larksuite.com" or host.endswith(".larksuite.com")
    )
    return is_docx or host.endswith(".pages.dev")


def _stands_alone(segment: str, match: re.Match[str]) -> bool:
    start = segment.rfind("\n", 0, match.start()) + 1
    end = segment.find("\n", match.end())
    if end < 0:
        end = len(segment)
    line = segment[start:end].strip()
    whole = match.group(0)
    if line == whole:
        return True
    return bool(re.fullmatch(r"(?:[-*+]\s+|\d+[.)]\s+)" + re.escape(whole), line))


def _visible_non_code_text(text: str) -> str:
    visible = []
    for seg, is_code in split_code_regions(text or ""):
        if not is_code:
            visible.append(_MD_LINK_RE.sub(lambda m: m.group(1), seg))
    return "\n".join(visible)


def sanitize_outbound_links(text: str) -> str:
    """Make Feishu Markdown content-safe and delivery targets identifiable."""
    if not text:
        return text or ""

    text = _flatten_blockquotes(text)
    exposed: list[str] = []
    out_parts: list[str] = []
    for segment, is_code in split_code_regions(text):
        if is_code:
            out_parts.append(segment)
            continue

        def replace_link(match: re.Match[str]) -> str:
            label, raw_target = match.group(1), match.group(2)
            target = _target_core(raw_target)
            if _is_local(target):
                return f"{label} — {_local_display(target)}"
            if _is_external(target) and label.strip() != target:
                if _is_delivery_url(target) or _stands_alone(segment, match):
                    if target not in exposed:
                        exposed.append(target)
            return match.group(0)

        updated = _MD_LINK_RE.sub(replace_link, segment)
        updated = _BARE_FILE_URI_RE.sub(
            lambda m: _local_display(m.group(0)), updated
        )
        out_parts.append(updated)

    result = "".join(out_parts)
    visible = _visible_non_code_text(result)
    missing = [url for url in exposed if url not in visible]
    if missing:
        result = result.rstrip() + "\n\n原始链接：\n" + "\n".join(missing)
    return result


def _link_one_url(match: re.Match[str]) -> str:
    url = match.group(0)
    trail = ""
    while url and url[-1] in _URL_TRAIL:
        trail = url[-1] + trail
        url = url[:-1]
    return f"[{url}]({url}){trail}" if url else match.group(0)


def unwrap_url_code(text: str) -> str:
    """Unwrap backticks or plain fences that wrap only a single HTTP(S) URL."""
    if not text:
        return text or ""
    out: list[str] = []
    for seg, is_code in split_code_regions(text):
        if is_code:
            m = _CODE_URL_ONLY_RE.fullmatch(seg)
            if m:
                out.append(m.group(1) or m.group(2))
            else:
                out.append(seg)
        else:
            out.append(seg)
    return "".join(out)


def linkify_card_markdown(text: str) -> str:
    """Apply full Feishu Card 2.0 markdown sanitization and bare URL linkification."""
    if not text:
        return text or ""
    text = sanitize_outbound_links(text)
    text = unwrap_url_code(text)
    parts: list[str] = []
    for seg, is_code in split_code_regions(text):
        if is_code:
            parts.append(seg)
        else:
            cleaned = _IMG_MD_RE.sub(
                lambda m: f"「图:{m.group(1).strip()}」" if m.group(1).strip() else "「图」",
                seg,
            )
            parts.append(_BARE_URL_RE.sub(_link_one_url, cleaned))
    return "".join(parts)
