#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-seat owner progress/completion report binary-acceptance Formal Verification checker."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
from urllib.parse import unquote

FEISHU_DIR = Path(__file__).resolve().parent
if str(FEISHU_DIR) not in sys.path:
    sys.path.insert(0, str(FEISHU_DIR))

import a2a_anti_loop

_DUPLICATE_SECTION_RE = re.compile(
    r"(?m)^\s*(?:#{1,4}\s*.*(?:二元验收(?:状态|汇总|总表|清单|看板|一览)|验收状态(?:总表|汇总|清单))|"
    r"\*{0,2}(?:二元验收(?:状态|汇总|总表|清单|看板|一览)|验收状态(?:总表|汇总|清单)|总验收表)\*{0,2}[：:]?\s*$)"
)

_NUMBERED_ITEM_RE = re.compile(r"(?m)^(?: ?\d+[.、]\s+|#{2,4}\s+\d+[.、]?\s+)")
_TASK_HEADING_RE = re.compile(r"(?m)^#{2,4}\s+(?:任务|Track\s*\d|事项|T\d)", re.IGNORECASE)
_TOP_BULLET_RE = re.compile(r"(?m)^[-*•]\s+")
_ACCEPTANCE_TABLE_HEADER_RE = re.compile(r"(?m)^\|[^\n]*验收[^\n]*\|\s*\r?\n\|[\s:|-]+\|")

_VERDICT_TAIL_RE = re.compile(r"(?:验收[：:]\s*|^[-\s*•]*)(?:✅|❌)|(?:✅|❌)")
_SCRATCH_PATH_RE = re.compile(
    r"(?:file:///[A-Za-z]:/[^\s)`\"'\]）】。，；]*|/|[A-Za-z]:[/\\][^\s)`\"'\]）】。，；]*|(?<![A-Za-z0-9_.-]))"
    r"scratch[/\\][^\s)`\"'\]）】。，；]+",
    re.IGNORECASE,
)
_LOCAL_ABS_PATH_RE = re.compile(
    r"(?:file:///([A-Za-z]:/[^\s)`\"'\]）】。，；]+)|(?<![A-Za-z0-9_:/\\])([A-Za-z]:[/\\][^\s)`\"'\]）】。，；*]+))"
)
_URL_RE = re.compile(r"https?://[^\s)`\"'\]）】。，；>]+", re.IGNORECASE)
_ONLINE_DOC_HOST_RE = re.compile(
    r"https?://[^/\s]*(?:feishu\.cn|larkoffice\.com|aiforce\.cloud|docs\.qq\.com|notion\.so)/[^\s)`\"'\]）】。，；>]*",
    re.IGNORECASE,
)

_PURE_RESEARCH_RE = re.compile(
    r"(?:以上正文即验收结果|正文即验收(?:结果)?|纯调研[^\n。；]{0,20}(?:正文|对话)[^\n。；]{0,12}(?:直接)?验收|"
    r"(?:由|以)?对话正文(?:直接)?验收|无需单独文件[^\n。；]{0,12}正文(?:即)?验收)",
    re.IGNORECASE,
)
_REMOTE_ONLY_RE = re.compile(
    r"(?:仅在\s*(?:tx26|远端|远程|目标机|另一台)|未落盘本机|尚未(?:同步|拉取|落盘)(?:到|至)?本机|"
    r"待本机\s*(?:git\s*)?pull|还未(?:同步|拉取)到本机|本机尚未(?:拉取|落盘))",
    re.IGNORECASE,
)
_ETA_RE = re.compile(
    r"(?:\b\d{1,2}:\d{2}\b|"
    r"(?:预计|ETA|约|大约)[^\n。；]{0,14}(?:\d+\s*(?:分钟|分|小时|天|min|m|h)\b|今[天日早午晚]|明[天日早午晚]|周[一二三四五六日天]|\d{1,2}月\d{1,2}日))",
    re.IGNORECASE,
)
_DECISION_BLOCKER_RE = re.compile(
    r"(?:(?:待|等待|需)(?:主人|朱镇|本人|你)?(?:拍板|确认|决定|审批|授权|提供|回复|补发|选择|定夺)|"
    r"等待拍板|拍板条件|阻塞条件|待拍板|待确认)",
    re.IGNORECASE,
)
_ONLINE_UNMODIFIED_CLAIM_RE = re.compile(
    r"(?:本轮未改在线|未修改在线|未改在线|未动在线|未同步线上|未同步在线|在线未改|在线未变|"
    r"线上未改|线上未更新|未建在线|仅改本地|只改本地|仅本地交付|未发布线上)",
    re.IGNORECASE,
)
_ONLINE_MODIFIED_CLAIM_RE = re.compile(
    r"(?:已更新在线|已改在线|已修改在线|已同步在线|已同步线上|已新建在线|"
    r"已写入(?:飞书|在线|多维表格|共享表格|表格|文档|审批)|"
    r"已发布(?:线上|在线|妙搭)|已回填(?:在线|多维表格|飞书表格|共享表)|"
    r"(?:在线|线上)(?:文档|表格|多维表格|审批|工作台|应用|版|原稿)?已(?:更新|修改|写入|同步|发布|回填|新建|提交))",
    re.IGNORECASE,
)
_REPORT_SIGNAL_RE = re.compile(
    r"(?:验收[：:]|✅|❌|二元验收|进度汇报|完工汇报|完工转发|交付物|最终产物|未出成品|预计\s*\d{1,2}:\d{2}|scratch[/\\])",
    re.IGNORECASE,
)
_TASK_CONTEXT_RE = re.compile(
    r"(?:派单|任务|Track\s*\d|交付|进度|完工|成果|验收|成品|推进中|未出|预计|PRD|HTML|FreeCAD|STEP0930)",
    re.IGNORECASE,
)


def _strip_trailing_punct(token: str) -> str:
    return token.rstrip(".,;:!?。，；：！？`*'\"）】]}>")


def _extract_local_paths(text: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for match in _LOCAL_ABS_PATH_RE.finditer(text or ""):
        raw = match.group(1) or match.group(2) or ""
        cleaned = _strip_trailing_punct(unquote(raw))
        if not cleaned or len(cleaned) < 4:
            continue
        key = cleaned.replace("\\", "/").casefold()
        if key not in seen:
            seen.add(key)
            paths.append(cleaned)
    return paths


def _extract_scratch_paths(text: str) -> list[str]:
    hits: list[str] = []
    seen: set[str] = set()
    for match in _SCRATCH_PATH_RE.finditer(text or ""):
        cleaned = _strip_trailing_punct(match.group(0))
        key = cleaned.replace("\\", "/").casefold()
        if key not in seen:
            seen.add(key)
            hits.append(cleaned)
    for local_p in _extract_local_paths(text):
        parts = [p.casefold() for p in Path(local_p.replace("\\", "/")).parts]
        if "scratch" in parts:
            key = local_p.replace("\\", "/").casefold()
            if key not in seen:
                seen.add(key)
                hits.append(local_p)
    return hits


def _extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for match in _URL_RE.finditer(text or ""):
        cleaned = _strip_trailing_punct(match.group(0))
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
    return urls


def _has_bold_deliverable(text: str, local_paths: list[str], urls: list[str]) -> bool:
    bold_spans = re.findall(r"\*\*([^*]+)\*\*", text or "")
    if not bold_spans:
        return False
    targets = [p.replace("\\", "/").casefold() for p in local_paths] + [u.casefold() for u in urls]
    basenames = [Path(p.replace("\\", "/")).name.casefold() for p in local_paths if Path(p.replace("\\", "/")).name]
    for span in bold_spans:
        low = unquote(span).replace("\\", "/").casefold()
        if any(t in low for t in targets):
            return True
        if any(b and b in low for b in basenames):
            return True
        if "file:///" in low or "http://" in low or "https://" in low:
            return True
    return False


def _split_by_pattern(body: str, pattern: re.Pattern[str]) -> list[str]:
    matches = list(pattern.finditer(body))
    if not matches:
        return []
    blocks: list[str] = []
    for idx, m in enumerate(matches):
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        chunk = body[start:end].strip()
        if chunk:
            blocks.append(chunk)
    return blocks


def extract_report_items(body: str) -> list[dict[str, Any]]:
    text = (body or "").strip()
    if not text:
        return []
    blocks = _split_by_pattern(text, _NUMBERED_ITEM_RE)
    if not blocks:
        blocks = _split_by_pattern(text, _TASK_HEADING_RE)
    if not blocks:
        bullet_blocks = _split_by_pattern(text, _TOP_BULLET_RE)
        if len(bullet_blocks) >= 2 and sum(
            1 for b in bullet_blocks if ("验收" in b or "✅" in b or "❌" in b or _TASK_CONTEXT_RE.search(b))
        ) >= 2:
            blocks = bullet_blocks
    if not blocks:
        blocks = [text]
    items: list[dict[str, Any]] = []
    for idx, block in enumerate(blocks, 1):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        title = re.sub(r"^(?:#{1,4}\s*|\d+[.、]\s*|[-*•]\s*)", "", lines[0] if lines else "")[:60]
        acc_idx = block.rfind("验收：")
        if acc_idx < 0:
            acc_idx = block.rfind("验收:")
        if acc_idx >= 0:
            tail = block[acc_idx:].strip()
        else:
            tail = "\n".join(lines[-2:]) if lines else ""
        items.append({"index": idx, "title": title or f"项{idx}", "text": block, "tail": tail})
    return items


def is_zero_seat_report_text(text: str) -> bool:
    body = a2a_anti_loop.strip_bridge_footer(text)
    if not body:
        return False
    if _DUPLICATE_SECTION_RE.search(body):
        return True
    if _extract_scratch_paths(body) and re.search(r"(?:交付|产物|成品|验收|完工|完成|✅|汇报)", body):
        return True
    if "验收：" in body or "验收:" in body:
        return True
    if ("✅" in body or "❌" in body) and (
        _TASK_CONTEXT_RE.search(body) or _extract_local_paths(body) or _extract_urls(body)
    ):
        return True
    numbered = _split_by_pattern(body, _NUMBERED_ITEM_RE)
    if len(numbered) >= 2 and sum(1 for blk in numbered if _TASK_CONTEXT_RE.search(blk)) >= 2:
        return True
    return False


def _url_allowed_by_manifest(url: str, online_modified: list[str] | tuple[str, ...] | set[str]) -> bool:
    u_low = url.casefold()
    for allowed in online_modified:
        token = str(allowed or "").strip().casefold()
        if token and (token == u_low or token in u_low or u_low in token):
            return True
    return False


def check_report(
    body: str,
    *,
    bot: str = "",
    require_report: bool = True,
    check_fs: bool = True,
    online_modified: list[str] | tuple[str, ...] | set[str] | None = None,
    no_online_modified: bool = False,
    source_label: str = "",
) -> dict[str, Any]:
    text = a2a_anti_loop.strip_bridge_footer(body)
    applies = require_report or is_zero_seat_report_text(text)
    if not applies:
        return {
            "ok": True,
            "verdict": "PASS",
            "applied": False,
            "bot": bot,
            "source": source_label,
            "items_checked": 0,
            "violations": [],
            "issues": [],
            "covers": _COVERS_TEXT,
            "caught": _CAUGHT_TEXT,
            "judge": _JUDGE_TEXT,
        }

    violations: list[dict[str, Any]] = []
    manifest = [str(x).strip() for x in (online_modified or []) if str(x or "").strip()]

    dup_match = _DUPLICATE_SECTION_RE.search(text)
    if dup_match:
        violations.append({
            "rule": "REPORT.DUPLICATE_ACCEPTANCE_SECTION",
            "item": 0,
            "detail": (
                f"发现独立重复的二元验收汇总章节「{dup_match.group(0).strip()[:40]}」；"
                "禁止另起「二元验收状态」章节或总表再列 12345，请保持按任务逐项汇报并在每项末尾补一句「验收：✅/❌ …」。"
            ),
        })
    elif len(_split_by_pattern(text, _NUMBERED_ITEM_RE)) >= 2 and _ACCEPTANCE_TABLE_HEADER_RE.search(text):
        violations.append({
            "rule": "REPORT.DUPLICATE_ACCEPTANCE_SECTION",
            "item": 0,
            "detail": (
                "检测到分项汇报外又附加了独立的「验收」汇总表；"
                "禁止另起总表重复列 12345，请在每项任务说明末尾直接补「验收：✅/❌ …」。"
            ),
        })

    items = extract_report_items(text)
    for item in items:
        idx = item["index"]
        title = item["title"]
        full = item["text"]
        tail = item["tail"]

        scratch_hits = _extract_scratch_paths(full)
        if scratch_hits:
            violations.append({
                "rule": "REPORT.SCRATCH_AS_DELIVERABLE",
                "item": idx,
                "detail": (
                    f"第 {idx} 项（{title}）引用了 scratch/ 中间笔记「{scratch_hits[0]}」；"
                    "严禁拿 scratch/ 临时笔记或委派稿冒充验收交付物，须落到本机真实最终产物或标 ❌。"
                ),
            })

        has_pass = "✅" in tail
        has_fail = "❌" in tail
        if has_pass and has_fail:
            violations.append({
                "rule": "REPORT.MISSING_BINARY_VERDICT",
                "item": idx,
                "detail": f"第 {idx} 项（{title}）末尾同时出现 ✅ 与 ❌，违背二元验收口径；每项只能明确落为 ✅ 或 ❌。",
            })
            continue
        if not has_pass and not has_fail:
            violations.append({
                "rule": "REPORT.MISSING_BINARY_VERDICT",
                "item": idx,
                "detail": (
                    f"第 {idx} 项（{title}）末尾缺少明确二元验收结论；"
                    "请在该项末尾补「验收：✅ **本机真实可点路径**」或「验收：❌ 未出成品，预计 HH:MM」。"
                ),
            })
            continue

        local_paths = _extract_local_paths(full)
        final_local_paths = [
            p for p in local_paths
            if "scratch" not in {part.casefold() for part in Path(p.replace("\\", "/")).parts}
        ]
        urls = _extract_urls(full)
        online_doc_urls = [u for u in urls if _ONLINE_DOC_HOST_RE.match(u)]

        if no_online_modified and online_doc_urls:
            violations.append({
                "rule": "REPORT.UNMODIFIED_ONLINE_LINK",
                "item": idx,
                "detail": (
                    f"第 {idx} 项（{title}）在声明本轮未改在线的情况下仍附带在线链接「{online_doc_urls[0]}」；"
                    "实际改了在线文档/表格才发对应在线链接，未改在线不要贴。"
                ),
            })
        elif manifest and online_doc_urls:
            extra_urls = [u for u in online_doc_urls if not _url_allowed_by_manifest(u, manifest)]
            if extra_urls:
                violations.append({
                    "rule": "REPORT.UNMODIFIED_ONLINE_LINK",
                    "item": idx,
                    "detail": (
                        f"第 {idx} 项（{title}）附带了不在本轮已改在线清单内的链接「{extra_urls[0]}」；"
                        "仅允许发送本轮实际修改过的在线文档/表格链接。"
                    ),
                })
        elif online_doc_urls:
            if _ONLINE_UNMODIFIED_CLAIM_RE.search(full):
                violations.append({
                    "rule": "REPORT.UNMODIFIED_ONLINE_LINK",
                    "item": idx,
                    "detail": (
                        f"第 {idx} 项（{title}）已声明本轮未改在线却仍贴出在线链接「{online_doc_urls[0]}」；"
                        "本轮没改在线请删除该在线链接，只发实际交付物。"
                    ),
                })
            elif not _ONLINE_MODIFIED_CLAIM_RE.search(full):
                violations.append({
                    "rule": "REPORT.UNMODIFIED_ONLINE_LINK",
                    "item": idx,
                    "detail": (
                        f"第 {idx} 项（{title}）附带在线链接「{online_doc_urls[0]}」但未说明本轮已修改/更新在线文档或表格；"
                        "实际改了在线才发在线链接，未改在线请移除。"
                    ),
                })

        if has_pass:
            is_pure_research = bool(_PURE_RESEARCH_RE.search(full))
            has_modified_online = bool(
                online_doc_urls
                and not no_online_modified
                and not _ONLINE_UNMODIFIED_CLAIM_RE.search(full)
                and (
                    (manifest and any(_url_allowed_by_manifest(u, manifest) for u in online_doc_urls))
                    or (not manifest and _ONLINE_MODIFIED_CLAIM_RE.search(full))
                )
            )
            if _REMOTE_ONLY_RE.search(full):
                violations.append({
                    "rule": "REPORT.PASS_LOCAL_FILE_MISSING",
                    "item": idx,
                    "detail": (
                        f"第 {idx} 项（{title}）标为 ✅ 但文件仅在远端/未落盘本机；"
                        "未同步到本机可点开的产物不得标 ✅，请先拉取到本机或标 ❌ 并给预计时间。"
                    ),
                })
            if final_local_paths and check_fs:
                missing = [p for p in final_local_paths if not Path(p).exists()]
                if missing:
                    violations.append({
                        "rule": "REPORT.PASS_LOCAL_FILE_MISSING",
                        "item": idx,
                        "detail": (
                            f"第 {idx} 项（{title}）标为 ✅ 但本机不存在路径「{missing[0]}」；"
                            "标 ✅ 的最终产物必须在本机真实存在并可点开。"
                        ),
                    })
            if not final_local_paths and not is_pure_research and not has_modified_online:
                violations.append({
                    "rule": "REPORT.PASS_MISSING_EVIDENCE",
                    "item": idx,
                    "detail": (
                        f"第 {idx} 项（{title}）标为 ✅ 但缺少本机真实可点路径（即使已 open-local 打开也须发出路径）"
                        "、已改在线链接或「以上正文即验收结果」纯调研声明。"
                    ),
                })
            elif (final_local_paths or has_modified_online) and not is_pure_research:
                if not _has_bold_deliverable(tail, final_local_paths, online_doc_urls) and not _has_bold_deliverable(
                    full, final_local_paths, online_doc_urls
                ):
                    violations.append({
                        "rule": "REPORT.PASS_DELIVERABLE_NOT_BOLD",
                        "item": idx,
                        "detail": (
                            f"第 {idx} 项（{title}）标为 ✅ 但最终产物路径/链接未加粗；"
                            "请按规范用 Markdown 加粗标出最终可点路径（如 `验收：✅ **C:/...**`）。"
                        ),
                    })
        else:
            if not _ETA_RE.search(full) and not _DECISION_BLOCKER_RE.search(full):
                violations.append({
                    "rule": "REPORT.FAIL_MISSING_ETA_OR_DECISION",
                    "item": idx,
                    "detail": (
                        f"第 {idx} 项（{title}）标为 ❌ 但缺少明确预计时间（如「预计 12:30」）或等待拍板条件；"
                        "未做出成品的任务必须写清 ETA 或明确拍板/阻塞条件。"
                    ),
                })

    issues = [f"{v['rule']} · {v['detail']}" for v in violations]
    return {
        "ok": len(violations) == 0,
        "verdict": "PASS" if len(violations) == 0 else "FAIL",
        "applied": True,
        "bot": bot,
        "source": source_label,
        "items_checked": len(items),
        "violations": violations,
        "issues": issues,
        "covers": _COVERS_TEXT,
        "caught": _CAUGHT_TEXT,
        "judge": _JUDGE_TEXT,
    }


def require_zero_seat_report(
    body: str,
    *,
    bot: str = "",
    require_report: bool = True,
    check_fs: bool = True,
    online_modified: list[str] | tuple[str, ...] | set[str] | None = None,
    no_online_modified: bool = False,
) -> dict[str, Any]:
    report = check_report(
        body,
        bot=bot,
        require_report=require_report,
        check_fs=check_fs,
        online_modified=online_modified,
        no_online_modified=no_online_modified,
    )
    if not report["ok"]:
        raise ValueError("zero-seat-report-fv\n" + "\n".join(report["issues"][:12]))
    return report


_COVERS_TEXT = (
    "0 号位面向主人的所有进度汇报与完工转发出口（proactive_report.py、owner_card_guard.py / send_feishu_msg.py、"
    "四平台 Claude/Codex/Kimi/AGY Stop 钩子与 bridge_outbox 投递闸），按任务逐项核验末尾二元验收（✅/❌）、"
    "禁止独立重复「二元验收状态」章节、禁止 scratch/ 冒充交付、标 ✅ 产物本机存在且加粗、标 ❌ 必带 ETA 或拍板条件、未改在线不贴在线链接"
)
_CAUGHT_TEXT = (
    "FAIL 反例覆盖：拿 scratch/batch-1207.md 冒充交付、将未拉回本机的远端文件标 ✅、标 ✅ 未给加粗本机路径、"
    "标 ❌ 未写预计时间或拍板条件、未改在线却贴飞书文档链接、另起重复「二元验收状态」章节再列 12345；"
    "PASS 正例：按任务自然分项并在每项末尾补「验收：✅ **真实存在本机路径**」「验收：✅ 以上正文即验收结果」"
    "「验收：❌ 未出成品，预计 13:00」（实际改了在线才附在线链接）"
)
_JUDGE_TEXT = (
    "二元验收末尾落点、scratch/ 禁用、本机路径存在性与加粗、❌ 的 ETA/拍板条件、独立重复章节拦截及未声明改动的在线链接拦截均由本脚本确定性机械裁决；"
    "产物业务质量与结论准确度仍由作者与主人验收。"
)


def run_self_test() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        real_html = Path(tmp) / "tripod-review.html"
        real_html.write_text("<html><body>ok</body></html>", encoding="utf-8")
        real_posix = real_html.as_posix()
        missing_posix = (Path(tmp) / "remote-only-missing.html").as_posix()

        bad_draft = (
            "### 二元验收状态\n\n"
            f"1. **任务一**：已整理方案，交付 C:/410_VibeCoding/OBSBOT/OBSBOT-baseball/scratch/batch-1207.md。\n"
            f"   验收：✅ {missing_posix}，附参考链接 https://example.feishu.cn/docx/doxcn123\n\n"
            "2. **任务二**：执行中。\n"
            "   验收：❌ 未出成品\n"
        )
        fail_res = check_report(bad_draft, bot="tb26-baseball", require_report=True, check_fs=True)

        good_draft = (
            "1. **三脚架 FreeCAD 与页面**：已合入 6 份素材并完成本地渲染，已用 open-local 打开。\n"
            f"   验收：✅ **{real_posix}**\n\n"
            "2. **音频标注口径调研**：室外场景 52–81 dBA 边界结论已整理完毕。\n"
            "   验收：✅ 以上正文即验收结果\n\n"
            "3. **云台受力与 STEP0930 集成**：作者正在 TX26 跑校验与提交。\n"
            "   验收：❌ 未出成品，预计 13:00\n\n"
            "4. **需求池三视图**：已更新在线多维表格三张视图并回读通过。\n"
            "   验收：✅ 已更新在线多维表格，**https://example.feishu.cn/base/bascn999**\n"
        )
        pass_res = check_report(good_draft, bot="tb26-baseball", require_report=True, check_fs=True)

    fail_rules = sorted({v["rule"] for v in fail_res["violations"]})
    expected_fail = {
        "REPORT.DUPLICATE_ACCEPTANCE_SECTION",
        "REPORT.SCRATCH_AS_DELIVERABLE",
        "REPORT.PASS_LOCAL_FILE_MISSING",
        "REPORT.PASS_DELIVERABLE_NOT_BOLD",
        "REPORT.UNMODIFIED_ONLINE_LINK",
        "REPORT.FAIL_MISSING_ETA_OR_DECISION",
    }
    ok = (
        fail_res["verdict"] == "FAIL"
        and expected_fail.issubset(set(fail_rules))
        and pass_res["verdict"] == "PASS"
        and pass_res["violations"] == []
    )
    return {
        "ok": ok,
        "fail_counterexample": {"verdict": fail_res["verdict"], "violation_rules": fail_rules},
        "pass_positive": {"verdict": pass_res["verdict"], "violation_rules": []},
        "covers": _COVERS_TEXT,
        "caught": _CAUGHT_TEXT,
        "judge": _JUDGE_TEXT,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Link16 0 号位二元验收产物 Formal Verification 检查器")
    ap.add_argument("file", nargs="?", type=Path, default=None, help="待检查汇报草稿文件")
    ap.add_argument("--text", default=None, help="直接传入汇报正文")
    ap.add_argument("--bot", default="tb26-baseball")
    ap.add_argument("--auto-detect", action="store_true", help="仅当正文为汇报类文本时触发校验")
    ap.add_argument("--no-fs-check", action="store_true", help="跳过本机磁盘文件存在性核验")
    ap.add_argument("--online-modified", action="append", default=[], help="本轮实际改过的在线链接（可多次）")
    ap.add_argument("--no-online-modified", action="store_true", help="声明本轮未修改任何在线文档/表格")
    ap.add_argument("--self-test", action="store_true", help="运行内置 FAIL 反例与 PASS 正例自检")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        res = run_self_test()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    if args.text is not None:
        body = args.text
        src = "<cli-text>"
    elif args.file is not None:
        if not args.file.is_file():
            print(f"文件不存在：{args.file}", file=sys.stderr)
            return 2
        body = args.file.read_text(encoding="utf-8-sig")
        src = str(args.file)
    else:
        print("需要提供草稿文件路径、--text 或 --self-test", file=sys.stderr)
        return 2

    report = check_report(
        body,
        bot=args.bot,
        require_report=not args.auto_detect,
        check_fs=not args.no_fs_check,
        online_modified=args.online_modified,
        no_online_modified=args.no_online_modified,
        source_label=src,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        mark = "✅ PASS" if report["ok"] else "❌ FAIL"
        print(f"{mark} · bot={report['bot']} · items={report['items_checked']} · source={report['source']}")
        for v in report["violations"]:
            print(f"  [FAIL] {v['rule']} · {v['detail']}")
        print(f"  covers: {report['covers']}")
        print(f"  caught: {report['caught']}")
        print(f"  judge:  {report['judge']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    try:
        from bridge_env import force_utf8_std
        force_utf8_std()
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(main())
