"""Positive, counterexample, CLI, and integration tests for SOP-153 table_review_lint."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))
import file_verification as fv  # noqa: E402
import table_review_lint as trl  # noqa: E402
import zero_seat_guard as zsg  # noqa: E402

SKILL_CHECK = ROOT / ".agents" / "skills" / "link16-table-review" / "check.py"

VALID_CSS = """
.review-banner{background:#fffbf0;border-left:4px solid #c97a00}
.diff-legend{display:flex}
.diff-old{background:#f7f8fa;color:#646a73}
.diff-new{background:#fff3c4;color:#2b2100;box-shadow:inset 3px 0 #c97a00}
.diff-tag{font-weight:700}
tr.diff-row-add>td{background:#e6f7ec}
.diff-badge-add{background:#1f8a4c;color:#fff}
tr.diff-row-del>td{background:#ffecec}
.diff-del-text{text-decoration:line-through}
.diff-del-note{font-size:12px}
.diff-badge-del{background:#d93025;color:#fff}
"""

VALID_HTML = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>PRD 示例评审稿</title>
<style>{VALID_CSS}</style></head><body>
<section id="changes-20261201" class="review-banner">
  <h2>2026-12-01 本地评审标注稿（待确认后同步线上）</h2>
  <p>依据 11/30 评审会议逐字稿原位标出改动。</p>
  <div class="diff-legend">
    <span class="diff-chip">修改格：上旧下新，暖黄高亮</span>
    <span class="diff-chip">新增行：绿色高亮</span>
    <span class="diff-chip">删减行：红色高亮加删除线</span>
  </div>
  <ul>
    <li><a href="#feature-2-1-1">2.1.1 分辨率与帧率</a> 补全 4K30 明确像素。</li>
    <li><a href="#feature-5-1-1">5.1.1 录制规格</a> 新增代理行并删减重复行。</li>
  </ul>
</section>
<table>
  <tr>
    <td id="feature-2-1-1">2.1.1 分辨率与帧率</td>
    <td class="cell-diff">
      <div class="diff-old"><span class="diff-tag">原</span>开启 EIS：最高 4K 30FPS</div>
      <div class="diff-new"><span class="diff-tag">新</span>开启 EIS：最高 4K 30fps（3840×2160）</div>
    </td>
  </tr>
  <tr>
    <td id="feature-5-1-1" rowspan="3">5.1.1 录制规格</td>
    <td><div class="diff-inline-box"><div class="diff-old"><span class="diff-tag">原</span>4K30 录制</div><div class="diff-new"><span class="diff-tag">新</span>4K30（3840×2160）录制</div></div></td>
  </tr>
  <tr class="diff-row-add">
    <td><span class="diff-badge-add">新增</span>代理流固定 1080P 30fps</td>
  </tr>
  <tr class="diff-row-del">
    <td><span class="diff-badge-del">删减</span><span class="diff-del-text">直播推流 1080P60</span><span class="diff-del-note">去重：已归口第 7 章</span></td>
  </tr>
</table>
</body></html>
"""

VALID_CHAT = """**第 2 / 5 / 7 章评审修改对照单（1/1）**

1. **【修改｜2.1.1 分辨率与帧率】**
   - 旧：开启 EIS：最高 4K 30FPS。
   - 新：开启 EIS：最高 4K 30fps（3840×2160）。
   - 依据：11/30 评审逐字稿 00:14:20–00:16:05。
2. **【新增｜5.1.1 代理码流】**
   - 新增：设备端拼接加裁剪框单路输出 1080P30（1920×1080）。
   - 依据：11/30 评审会议拍板原话。
3. **【修改｜5.1.4 停录收尾（验收列）】**
   - E新：【主人验收】正常与卡满停录均正常封尾、文件完整可播。
   - 依据：11/30 逐字稿 01:39:25–01:40:00。
4. **【删减/合并｜5.1.1 重复直播规格】**
   - 原文：直播推流 1080P60（已删除线标注）。
   - 原因与依据：与 7.1.1 重复，依会议纪要统一归口第 7 章。

### 待拍板未决点
- 单段自动分段上限（32GB 或 64GB）待调研结论后拍板。
"""


def test_valid_review_html_passes_with_self_report_trio():
    res = trl.check_html(VALID_HTML, require=True, source_label="valid.html")
    assert res["ok"] is True, res["issues"]
    assert res["issues"] == []
    assert res["stats"] == {
        "banners": 1,
        "cell_diffs": 2,
        "row_adds": 1,
        "row_dels": 1,
        "banner_anchors": 2,
        "cell_annotations": 0,
        "body_annotations": 0,
        "html_comments": 0,
    }
    for key in ("covers", "caught", "judge"):
        assert res[key].strip()


def test_clean_non_review_html_passes_auto_but_fails_when_required():
    plain = "<!doctype html><html><body><table><tr><td id='a'>普通表格</td><td>内容</td></tr></table></body></html>"
    assert trl.check_html(plain, require=False)["ok"] is True
    req = trl.check_html(plain, require=True)
    assert req["ok"] is False
    assert any("HTML.NO_REVIEW_STYLE" in x for x in req["issues"])


def test_counterexample_missing_old_text_in_cell_diff_is_caught():
    bad = VALID_HTML.replace('<div class="diff-old"><span class="diff-tag">原</span>开启 EIS：最高 4K 30FPS</div>', "")
    res = trl.check_html(bad, require=True)
    assert res["ok"] is False
    assert any("HTML.MOD_MISSING_OLD" in x for x in res["issues"])


def test_counterexample_missing_yellow_highlight_css_is_caught():
    bad = VALID_HTML.replace("background:#fff3c4;", "background:#ffffff;")
    res = trl.check_html(bad, require=True)
    assert res["ok"] is False
    assert any("HTML.NO_YELLOW_HIGHLIGHT" in x for x in res["issues"])


def test_counterexample_identical_old_and_new_is_caught():
    bad = VALID_HTML.replace(
        '<div class="diff-new"><span class="diff-tag">新</span>开启 EIS：最高 4K 30fps（3840×2160）</div>',
        '<div class="diff-new"><span class="diff-tag">新</span>开启 EIS：最高 4K 30FPS</div>',
    )
    res = trl.check_html(bad, require=True)
    assert res["ok"] is False
    assert any("HTML.MOD_IDENTICAL" in x for x in res["issues"])


def test_counterexample_broken_anchor_and_silent_naked_edit_are_caught():
    broken = VALID_HTML.replace('href="#feature-2-1-1"', 'href="#feature-9-9-9"')
    res1 = trl.check_html(broken, require=True)
    assert res1["ok"] is False
    assert any("HTML.ANCHOR_BROKEN" in x for x in res1["issues"])

    # Banner lists #feature-2-1-1, but author silently replaced cell text without .cell-diff.
    naked = VALID_HTML.replace(
        '<td class="cell-diff">\n      <div class="diff-old"><span class="diff-tag">原</span>开启 EIS：最高 4K 30FPS</div>\n      <div class="diff-new"><span class="diff-tag">新</span>开启 EIS：最高 4K 30fps（3840×2160）</div>\n    </td>',
        "<td>开启 EIS：最高 4K 30fps（3840×2160）</td>",
    )
    res2 = trl.check_html(naked, require=True)
    assert res2["ok"] is False
    assert any("HTML.ANCHOR_NO_DIFF" in x for x in res2["issues"])


def test_counterexample_deleted_row_missing_strikethrough_or_text_is_caught():
    bad_no_text = VALID_HTML.replace('<span class="diff-del-text">直播推流 1080P60</span>', "")
    res1 = trl.check_html(bad_no_text, require=True)
    assert res1["ok"] is False
    assert any("HTML.DEL_NO_TEXT" in x for x in res1["issues"])

    bad_no_strike = VALID_HTML.replace("text-decoration:line-through", "color:#999")
    res2 = trl.check_html(bad_no_strike, require=True)
    assert res2["ok"] is False
    assert any("HTML.NO_STRIKETHROUGH" in x for x in res2["issues"])


def test_valid_chat_comparison_passes_with_text_lint():
    res = trl.check_chat(VALID_CHAT, with_text_lint=True, source_label="valid_chat.md")
    assert res["ok"] is True, res["issues"]
    assert res["items_checked"] == 4
    for key in ("covers", "caught", "judge"):
        assert res[key].strip()


def test_chat_counterexamples_catch_missing_diff_basis_or_numbering():
    prose_only = "本轮已经更新了第 2 章与第 5 章全部表格，请查看 HTML。"
    r0 = trl.check_chat(prose_only)
    assert r0["ok"] is False
    assert any("CHAT.TOO_FEW_ITEMS" in x for x in r0["issues"])

    missing_diff = "1. **【修改｜2.1.1 分辨率】**\n   - 已按最新要求更新完成。\n   - 依据：11/30 评审会议。\n"
    r1 = trl.check_chat(missing_diff)
    assert r1["ok"] is False
    assert any("CHAT.MOD_MISSING_DIFF" in x for x in r1["issues"])

    missing_basis = "1. **【修改｜2.1.1 分辨率】**\n   - 旧：4K30。\n   - 新：4K30（3840×2160）。\n"
    r2 = trl.check_chat(missing_basis)
    assert r2["ok"] is False
    assert any("CHAT.MISSING_BASIS" in x for x in r2["issues"])

    del_no_old = "1. **【删减｜5.1.1 重复行】**\n   - 依据：11/30 会议去重。\n"
    r3 = trl.check_chat(del_no_old)
    assert r3["ok"] is False
    assert any("CHAT.DEL_MISSING_OLD" in x for x in r3["issues"])

    inline_stacked = (
        "1. **【修改｜5.1.2 SD 卡落盘】**\n"
        "   - 旧：仅写单文件存储。\n"
        "   - 新：5 类文件存 `DCIM/100OBSBOT/`：① 主摄原片 `VID_0001.MP4`；② 主摄代理 `VID_0001.LRV`；③ 导播流 `DIR_0001.MP4`。\n"
        "   - 依据：12/01 建武 r540。\n"
    )
    r4 = trl.check_chat(inline_stacked, with_text_lint=False)
    assert r4["ok"] is False
    assert sum(1 for x in r4["issues"] if "LIST.INLINE" in x) == 1
    r4_full = trl.check_chat(inline_stacked, with_text_lint=True)
    assert r4_full["ok"] is False
    assert sum(1 for x in r4_full["issues"] if "LIST.INLINE" in x) == 1


def test_file_verification_auto_triggers_table_review_lint_on_review_html(tmp_path):
    bad_html = tmp_path / "review.html"
    bad_html.write_text(
        VALID_HTML.replace('<div class="diff-old"><span class="diff-tag">原</span>开启 EIS：最高 4K 30FPS</div>', ""),
        encoding="utf-8",
    )
    res = fv.verify_file(bad_html)
    assert any("HTML.MOD_MISSING_OLD" in x for x in res["issues"])
    assert res["table_review_lint"]["ok"] is False


def test_portable_skill_check_cli_and_zero_seat_allowlist(tmp_path):
    draft = tmp_path / "reply.md"
    draft.write_text(VALID_CHAT, encoding="utf-8")
    env = os.environ.copy()
    env["LINK16_AGENT_INFRA_ROOT"] = str(ROOT)
    proc = subprocess.run(
        [sys.executable, str(SKILL_CHECK), "chat", str(draft), "--with-text-lint", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["items_checked"] == 4

    # 0-seat orchestrator must be allowed to lint its own comparison drafts.
    guard_res = zsg.evaluate_tool_call(
        "tb26-baseball",
        "run_command",
        {"CommandLine": f'python feishu/table_review_lint.py chat "{draft}" --with-text-lint'},
        zero_seats={"tb26-baseball"},
    )
    assert guard_res["allow"] is True


def test_real_prd124_benchmark_when_available():
    prd124 = Path(r"C:\410_VibeCoding\OBSBOT\OBSBOT-baseball\docs\PRD-124-tc101s-camera-body.html")
    if not prd124.is_file():
        pytest.skip("local PRD-124 benchmark not present on this machine")
    raw = prd124.read_text(encoding="utf-8-sig")
    if not trl.has_review_diff_markers(raw):
        pytest.skip("local PRD-124 has been finalized cleanly without review-diff markers per SOP-153 §4")
    res = trl.check_html(raw, require=True, source_label=str(prd124))
    structural_issues = [x for x in res["issues"] if x.startswith("HTML.")]
    assert structural_issues == [], structural_issues
    assert res["stats"]["banners"] >= 1
    assert res["stats"]["cell_diffs"] >= 1


OWNER_QUOTED_SURFACE_NOTE = (
    "曲面说明：三维图原生曲面为厂家 3D 机械模型中已计入镜头广角畸变"
    "（TV 畸变 −6.26%～0.9%）的实际视场锥面截线角度"
)
OWNER_QUOTED_DRAWING_ASIDE = "（图纸真值仅含对角线视场角）"


def test_cell_annotation_catches_owner_quoted_prd124_examples_and_allows_clean_specs():
    bad_html = f"""<!doctype html><html><body>
    <table>
      <tr><th colspan="2">功能点</th><th>定义</th></tr>
      <tr>
        <td id="feature-2-2-1">2.2.1 主摄取景范围</td>
        <td>正常</td>
        <td>采集画幅：3584×2016（16:9）<br>
        1× FOV{OWNER_QUOTED_DRAWING_ASIDE}：对角 94.37°（±5%）<br>
        3× FOV（2D 图纸未列，取供应商三维图）：对角 36.77°<br>
        {OWNER_QUOTED_SURFACE_NOTE}</td>
      </tr>
    </table></body></html>"""
    res = trl.check_table_cell_annotations(bad_html, fmt="html", source_label="prd124_sample.html")
    assert res["ok"] is False
    assert res["stats"]["cell_annotations"] == 3
    joined = "\n".join(res["issues"])
    assert "曲面说明：" in joined
    assert "（图纸真值仅含对角线视场角）" in joined
    assert "（2D 图纸未列，取供应商三维图）" in joined
    assert "#feature-2-2-1" in joined
    for key in ("covers", "caught", "judge"):
        assert res[key].strip()

    # Cleaned spec cell with legitimate engineering tolerances, dimensions & qualifiers must pass!
    clean_html = """<!doctype html><html><body>
    <table>
      <tr><th colspan="2">功能点</th><th>定义</th></tr>
      <tr>
        <td id="feature-2-2-1">2.2.1 主摄取景范围</td>
        <td>正常</td>
        <td>采集画幅：3584×2016（16:9）<br>
        1× FOV：对角 94.37°（±5%，轴上交点距前端向内 9.3393 mm）；86.50°（推算水平）／55.77°（推算垂直）；83.51°（曲面水平）／51.91°（曲面垂直）<br>
        参考机位：足球场中线延长线；提示：请换到充电口；失败原因：可通信时提供；网络来源：第三方路由器；详见内部节（见5.1.4）</td>
      </tr>
    </table></body></html>"""
    res_clean = trl.check_table_cell_annotations(clean_html, fmt="html")
    assert res_clean["ok"] is True, res_clean["issues"]


def test_cell_annotation_diff_old_del_exempt_while_diff_new_mark_blocked():
    # Cleaning up old commentary in .diff-old / <del> while keeping .diff-new / <mark> clean must PASS.
    cleanup_html = f"""<!doctype html><html><body>
    <table>
      <tr><th>功能点</th><th>定义</th></tr>
      <tr>
        <td id="feature-2-2-1">2.2.1 主摄取景范围</td>
        <td class="cell-diff">
          <div class="diff-old"><span class="diff-tag">原</span>1× FOV{OWNER_QUOTED_DRAWING_ASIDE}<br>{OWNER_QUOTED_SURFACE_NOTE}</div>
          <div class="diff-new"><span class="diff-tag">新</span>1× FOV：对角 94.37°（±5%），水平 83.51°（曲面），垂直 51.91°（曲面）</div>
        </td>
      </tr>
      <tr>
        <td id="feature-2-2-2">2.2.2 辅摄取景</td>
        <td><del>注：按 16:9 几何公式推算</del><mark>水平 180°（±5%，默认）</mark></td>
      </tr>
    </table></body></html>"""
    assert trl.check_table_cell_annotations(cleanup_html, fmt="html")["ok"] is True

    # Adding or retaining commentary in <mark> or .diff-new must BLOCK with （新文）!
    polluted_mark_html = f"""<!doctype html><html><body>
    <table>
      <tr><th>功能点</th><th>定义</th></tr>
      <tr>
        <td id="feature-2-2-1">2.2.1 主摄取景范围</td>
        <td><del>对角 94.37°</del><mark>1× FOV{OWNER_QUOTED_DRAWING_ASIDE}：对角 94.37°<br>{OWNER_QUOTED_SURFACE_NOTE}</mark></td>
      </tr>
    </table></body></html>"""
    res = trl.check_table_cell_annotations(polluted_mark_html, fmt="html")
    assert res["ok"] is False
    assert res["stats"]["cell_annotations"] == 2
    assert all("（新文）" in x for x in res["issues"])


def test_cell_annotation_markdown_tables_exempt_columns_and_file_verification(tmp_path):
    # Explicit 备注/依据/说明 columns and changelog tables are exempt; 规格/参数 columns are enforced.
    md_good = (
        "| 功能点 | 规格 | 备注 | 依据 |\n"
        "|---|---|---|---|\n"
        f"| 2.2.1 主摄 FOV | 94.37°（±5%，默认） | {OWNER_QUOTED_SURFACE_NOTE} | {OWNER_QUOTED_DRAWING_ASIDE} |\n\n"
        "| 日期 | 条目 | 变更摘要 |\n"
        "|---|---|---|\n"
        "| 2026-12-01 | 2.2.1 | 补齐 1×／3× 与曲面说明：已同步图纸。 |\n"
    )
    assert trl.check_table_cell_annotations(md_good, fmt="markdown")["ok"] is True

    md_bad = (
        "| 功能点 | 规格参数 |\n"
        "|---|---|\n"
        "| 2.2.1 主摄 FOV | 对角 94.37°（按 16:9 几何公式推算得出）；注：待硬件复核 |\n"
    )
    res_md = trl.check_table_cell_annotations(md_bad, fmt="markdown")
    assert res_md["ok"] is False
    assert res_md["stats"]["cell_annotations"] == 2

    # link16-file-check (file_verification.verify_file) auto-enforces on BOTH Markdown and plain HTML!
    md_file = tmp_path / "spec.md"
    md_file.write_text(md_bad, encoding="utf-8")
    fv_md = fv.verify_file(md_file)
    assert any("TABLE.CELL_ANNOTATION" in x for x in fv_md["issues"])

    html_file = tmp_path / "plain_spec.html"
    html_file.write_text(
        f"<!doctype html><html><body><table><tr><th>功能描述</th><th>规格</th></tr>"
        f"<tr><td>FOV</td><td>94.37°{OWNER_QUOTED_DRAWING_ASIDE}</td></tr></table></body></html>",
        encoding="utf-8",
    )
    fv_html = fv.verify_file(html_file)
    assert any("TABLE.CELL_ANNOTATION" in x for x in fv_html["issues"])

    # Portable skill CLI `check.py cells --json` works end-to-end.
    env = os.environ.copy()
    env["LINK16_AGENT_INFRA_ROOT"] = str(ROOT)
    proc = subprocess.run(
        [sys.executable, str(SKILL_CHECK), "cells", str(html_file), "--json"],
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["stats"]["cell_annotations"] == 1
    assert payload["hits"][0]["snippet"] == OWNER_QUOTED_DRAWING_ASIDE
