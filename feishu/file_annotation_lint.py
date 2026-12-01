#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified file-level no-comment / no-annotation lint for code, HTML, Mockup, PRD, and Markdown.

Enforces the 2026-12-01 boundary: files (code, HTML, Markdown, Mockup, PRD — both
tables and body prose) must not contain human comments or explanatory asides,
while chat/dialog replies remain free to explain when asked by the owner.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tokenize
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup, Comment

FEISHU_DIR = Path(__file__).resolve().parent
if str(FEISHU_DIR) not in sys.path:
    sys.path.insert(0, str(FEISHU_DIR))

DOC_EXTENSIONS = frozenset({".html", ".htm", ".md", ".markdown", ".txt"})
PYTHON_EXTENSIONS = frozenset({".py", ".pyi"})
CSTYLE_EXTENSIONS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".css"})
SHELL_EXTENSIONS = frozenset({".sh", ".bash", ".ps1"})
CODE_EXTENSIONS = PYTHON_EXTENSIONS | CSTYLE_EXTENSIONS | SHELL_EXTENSIONS

_PY_MACHINE_COMMENT_RE = re.compile(
    r"^#(?:"
    r"!|"
    r"\s*-\*-\s*coding[:=]|"
    r"\s*coding[:=]\s*[-\w.]+|"
    r"\s*(?:noqa|type\s*:\s*ignore|pragma\s*:|ruff\s*:|pylint\s*:|mypy\s*:|"
    r"pyright\s*:|fmt\s*:|isort\s*:|nosec|bandit\s*:|spdx-license-identifier\s*:)"
    r")",
    re.IGNORECASE,
)
_CSTYLE_MACHINE_COMMENT_RE = re.compile(
    r"^(?://|/\*)\s*(?:"
    r"eslint|@ts-|@vite-ignore|webpack|prettier-ignore|/<reference|"
    r"istanbul\s+ignore|c8\s+ignore|spdx-license-identifier\s*:|sourceMappingURL="
    r")",
    re.IGNORECASE,
)
_SHELL_MACHINE_COMMENT_RE = re.compile(
    r"^#(?:"
    r"!|"
    r"\s*shellcheck\b|"
    r"Requires\b|"
    r"\s*spdx-license-identifier\s*:"
    r")",
    re.IGNORECASE,
)
_HTML_MACHINE_COMMENT_RE = re.compile(
    r"^(?:"
    r"link16-entry-document\b|"
    r"[a-z0-9._-]+:(?:begin|end|start)$|"
    r"slide$|"
    r"prettier-ignore\b|"
    r"eslint-|@ts-|ko\s+|/ko$|region\b|endregion\b"
    r")",
    re.IGNORECASE,
)

_BODY_PREFIX_ANNOTATION_RE = re.compile(
    r"(?:^|[\n。；;])\s*("
    r"(?:附注|备注|注释|名词解释|科普说明|背景说明|补充说明|口径说明|定义说明|参数说明|来源说明|说明|解释|科普|注|※|\*注|PS)"
    r"|[^\s，,。；;：:()（）]{1,6}(?:说明|解释|备注|附注|注释)"
    r")\s*[：:]",
    re.IGNORECASE,
)
_BODY_PAREN_RE = re.compile(r"[（(]([^（）()]{5,})[）)]")
_BODY_PAREN_ANNOTATION_RE = re.compile(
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


def _scan_python_comments(source: str) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    reader = io.StringIO(source).readline
    try:
        for tok in tokenize.generate_tokens(reader):
            if tok.type != tokenize.COMMENT:
                continue
            lineno = tok.start[0]
            raw = tok.string.strip()
            if lineno <= 2 and (raw.startswith("#!") or re.match(r"^#.*coding[:=]\s*[-\w.]+", raw)):
                continue
            if _PY_MACHINE_COMMENT_RE.match(raw):
                continue
            hits.append((lineno, raw[:80]))
    except tokenize.TokenError:
        for lineno, line in enumerate(source.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#") and not _PY_MACHINE_COMMENT_RE.match(stripped):
                hits.append((lineno, stripped[:80]))
    return hits


def _scan_cstyle_comments(source: str, *, allow_line_comment: bool = True) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    n = len(source)
    i = 0
    line = 1
    in_str: str | None = None
    if source.startswith("#!"):
        nl = source.find("\n")
        if nl == -1:
            return []
        i = nl + 1
        line = 2

    while i < n:
        ch = source[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if in_str is not None:
            if ch == "\\" and i + 1 < n:
                if source[i + 1] == "\n":
                    line += 1
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            i += 1
            continue
        if allow_line_comment and ch == "/" and i + 1 < n and source[i + 1] == "/":
            start_line = line
            end = source.find("\n", i)
            raw = (source[i:] if end == -1 else source[i:end]).strip()
            if not _CSTYLE_MACHINE_COMMENT_RE.match(raw):
                hits.append((start_line, raw[:80]))
            i = n if end == -1 else end
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            start_line = line
            end = source.find("*/", i + 2)
            raw_block = source[i:] if end == -1 else source[i:end + 2]
            line += raw_block.count("\n")
            compact = re.sub(r"\s+", " ", raw_block).strip()
            if not _CSTYLE_MACHINE_COMMENT_RE.match(compact):
                hits.append((start_line, compact[:80]))
            i = n if end == -1 else end + 2
            continue
        i += 1
    return hits


def _scan_shell_comments(source: str, *, is_powershell: bool = False) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    n = len(source)
    i = 0
    line = 1
    in_str: str | None = None
    while i < n:
        ch = source[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if in_str is not None:
            esc = "`" if is_powershell else "\\"
            if ch == esc and in_str == '"' and i + 1 < n:
                if source[i + 1] == "\n":
                    line += 1
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_str = ch
            i += 1
            continue
        if is_powershell and ch == "<" and i + 1 < n and source[i + 1] == "#":
            start_line = line
            end = source.find("#>", i + 2)
            raw_block = source[i:] if end == -1 else source[i:end + 2]
            line += raw_block.count("\n")
            compact = re.sub(r"\s+", " ", raw_block).strip()
            hits.append((start_line, compact[:80]))
            i = n if end == -1 else end + 2
            continue
        if ch == "#":
            prev = source[i - 1] if i > 0 else "\n"
            if prev in ("\n", "\r", " ", "\t", ";", "{", "("):
                start_line = line
                end = source.find("\n", i)
                raw = (source[i:] if end == -1 else source[i:end]).strip()
                if not (start_line == 1 and raw.startswith("#!")) and not _SHELL_MACHINE_COMMENT_RE.match(raw):
                    hits.append((start_line, raw[:80]))
                i = n if end == -1 else end
                continue
        i += 1
    return hits


def check_code_comments(
    source: str,
    *,
    ext: str,
    source_label: str = "<code-input>",
) -> dict[str, Any]:
    suffix = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    if suffix in PYTHON_EXTENSIONS:
        raw_hits = _scan_python_comments(source)
    elif suffix in CSTYLE_EXTENSIONS:
        raw_hits = _scan_cstyle_comments(source, allow_line_comment=(suffix != ".css"))
    elif suffix in SHELL_EXTENSIONS:
        raw_hits = _scan_shell_comments(source, is_powershell=(suffix == ".ps1"))
    else:
        raw_hits = []

    issues: list[str] = []
    hits: list[dict[str, Any]] = []
    for lineno, snippet in raw_hits:
        issues.append(
            f"CODE.COMMENT 行{lineno} · 发现代码注释「{snippet}」；"
            "文件内禁止写注释，背景说明与原因解释请留在对话。"
        )
        hits.append({"line": lineno, "snippet": snippet})

    return {
        "ok": len(issues) == 0,
        "mode": "code",
        "ext": suffix,
        "file": source_label,
        "stats": {"code_comments": len(issues)},
        "hits": hits,
        "issues": issues,
        "warnings": [],
        "covers": (
            "Python / JS / TS / JSX / TSX / CSS / Shell / PowerShell 交付代码文件，"
            "按词法/字符串感知扫描注释，仅放行 shebang、UTF-8 编码头、noqa/type-ignore/eslint/@ts-/"
            "prettier/shellcheck/#Requires 与 SPDX 机器必需指令"
        ),
        "caught": "代码文件内的单行与块级人工解释注释（#、//、/* */、<# #>），不误报字符串字面量或 URL",
        "judge": (
            "确定性代码禁注释检查（面向交付文件与新写代码，绝不拦截对话回复）；"
            "代码逻辑正确性与架构设计仍由测试与评审把关。"
        ),
    }


def check_document_annotations(
    source: str,
    *,
    fmt: str = "html",
    source_label: str = "<doc-input>",
    include_tables: bool = True,
) -> dict[str, Any]:
    rendered = source
    if fmt != "html":
        from markdown_it import MarkdownIt

        rendered = re.sub(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|$)", "", source, count=1, flags=re.S)
        rendered = MarkdownIt("commonmark", {"html": True}).enable("table").render(rendered)

    soup = BeautifulSoup(rendered, "html.parser")
    issues: list[str] = []
    hits: list[dict[str, Any]] = []
    html_comment_count = 0
    body_annotation_count = 0

    for node in soup.find_all(string=lambda t: isinstance(t, Comment)):
        if node.find_parent(["script", "style", "pre", "code", "blockquote"]):
            continue
        comment_body = re.sub(r"\s+", " ", str(node)).strip()
        if not comment_body or _HTML_MACHINE_COMMENT_RE.match(comment_body):
            continue
        html_comment_count += 1
        snippet = f"<!-- {comment_body[:70]} -->"
        issues.append(
            f"FILE.HTML_COMMENT 注释{html_comment_count} · 发现源码注释「{snippet}」；"
            "HTML/Markdown/Mockup/PRD 文件内禁止写注释，解释请留在对话。"
        )
        hits.append({"rule": "FILE.HTML_COMMENT", "index": html_comment_count, "snippet": snippet})

    for ignored in soup.select("script,style,template,head,pre,blockquote,table,[hidden],.review-banner"):
        ignored.decompose()

    for idx, blk in enumerate(soup.find_all(["p", "li", "figcaption", "aside"]), 1):
        sec = blk.find_parent("section")
        if sec and str(sec.get("id") or "").startswith("changes-"):
            continue
        frag = BeautifulSoup(str(blk), "html.parser")
        for rm in frag.select(
            "ul,ol,table,code,pre,blockquote,.diff-old,.diff-del-text,.diff-del-note,"
            "del,.diff-tag,.diff-badge-add,.diff-badge-del"
        ):
            rm.decompose()
        txt = frag.get_text("\n", strip=True)
        if not txt:
            continue
        for m in _BODY_PREFIX_ANNOTATION_RE.finditer(txt):
            snippet = txt[m.start(1):].splitlines()[0].strip()[:80]
            body_annotation_count += 1
            issues.append(
                f"FILE.ANNOTATION 正文块{idx}（{blk.name}） · 发现前缀型注释/解释语「{snippet}」；"
                "文件正文与表格均不写注释或背景废话，解释请留在对话。"
            )
            hits.append({"rule": "FILE.ANNOTATION", "kind": "prefix", "tag": blk.name, "snippet": snippet})
        for m in _BODY_PAREN_RE.finditer(txt):
            if _BODY_PAREN_ANNOTATION_RE.search(m.group(1)):
                snippet = m.group(0)[:80]
                body_annotation_count += 1
                issues.append(
                    f"FILE.ANNOTATION 正文块{idx}（{blk.name}） · 发现括号型出处/推算/元说明「{snippet}」；"
                    "文件正文与表格均不写注释或背景废话，解释请留在对话。"
                )
                hits.append({"rule": "FILE.ANNOTATION", "kind": "paren", "tag": blk.name, "snippet": snippet})

    table_stats = {"tables_checked": 0, "cells_checked": 0, "cell_annotations": 0}
    if include_tables:
        from table_review_lint import check_table_cell_annotations

        tbl = check_table_cell_annotations(source, fmt=fmt, source_label=source_label)
        issues.extend(tbl["issues"])
        for row in tbl["hits"]:
            hits.append({"rule": "TABLE.CELL_ANNOTATION", **row})
        table_stats = tbl["stats"]

    return {
        "ok": len(issues) == 0,
        "mode": "doc",
        "format": fmt,
        "file": source_label,
        "stats": {
            "html_comments": html_comment_count,
            "body_annotations": body_annotation_count,
            **table_stats,
        },
        "hits": hits,
        "issues": issues,
        "warnings": [],
        "covers": (
            "HTML / Mockup / PRD / Markdown 文件全范围（含表格非备注列单元格、正文段落/列表及源码 HTML 注释；"
            "放行 front matter、治理标记、代码块、逐字引文、SOP-153 旧文 .diff-old/<del> 与变更记录表）"
        ),
        "caught": (
            "文件正文与表格内的前缀型注释/科普解释（如「曲面说明：…」「说明：…」「注：…」）、"
            "括号型图纸出处/推算/元说明（如「（图纸真值仅含对角线视场角）」）以及非机器必需的 HTML 源码注释 <!-- ... -->"
        ),
        "judge": (
            "仅作用于文件验收模式，绝不拦截对话框里的正常解释；放行合法工程容差、尺寸与短限定词，"
            "内容事实与业务口径仍由作者核原件确认。"
        ),
    }


def check_file(path: Path, *, fmt: str | None = None) -> dict[str, Any]:
    suffix = path.suffix.lower()
    raw = path.read_text(encoding="utf-8-sig")
    if suffix in CODE_EXTENSIONS and fmt is None:
        return check_code_comments(raw, ext=suffix, source_label=str(path))
    resolved_fmt = fmt or ("html" if suffix in {".html", ".htm"} else "markdown")
    return check_document_annotations(raw, fmt=resolved_fmt, source_label=str(path), include_tables=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="文件禁注释与禁解释性旁白统一验收 Lint（代码 / HTML / Mockup / PRD / Markdown）")
    ap.add_argument("file", type=Path, help="待检查的本地文件路径")
    ap.add_argument("--format", choices=("html", "markdown"), default=None, help="显式指定文档格式")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON（含 hits/covers/caught/judge）")
    args = ap.parse_args(argv)
    if not args.file.is_file():
        print(f"文件不存在：{args.file}", file=sys.stderr)
        return 2
    report = check_file(args.file, fmt=args.format)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "✅ 通过" if report["ok"] else "❌ 未通过"
        print(f"[{report['mode']}] {status} · {report['file']}")
        print(f"  统计：{report['stats']}")
        for item in report["issues"]:
            print(f"  [ERROR] {item}")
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
