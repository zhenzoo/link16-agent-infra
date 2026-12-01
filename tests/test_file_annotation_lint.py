#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for the 2026-12-01 boundary: no comments/annotations in files, explanations allowed in chat."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import file_annotation_lint as fal  # noqa: E402
import file_verification as fv  # noqa: E402
import table_review_lint as trl  # noqa: E402
import text_lint as tl  # noqa: E402
import user_text as ut  # noqa: E402

OWNER_EXPLANATION = (
    "曲面说明：三维图原生曲面为厂家 3D 机械模型中已计入镜头广角畸变"
    "（TV 畸变 −6.26%～0.9%）的实际视场锥面截线角度。"
    "另补充（图纸真值仅含对角线视场角）。"
)


def test_chat_allows_normal_explanations_while_file_mode_blocks_them(tmp_path):
    assert tl.inspect(OWNER_EXPLANATION, "markdown") == []
    assert ut.stop_feedback(OWNER_EXPLANATION) == {}

    chat_reply = (
        "1. **【修改｜2.2.1 主摄取景范围】**\n"
        "   - 旧：仅写 94.37°。\n"
        f"   - 新：补齐 1×／3× FOV；{OWNER_EXPLANATION}\n"
        "   - 依据：12/01 镜头图纸与三维模型核对。\n"
    )
    assert trl.check_chat(chat_reply, with_text_lint=True)["ok"] is True

    file_issues = tl.inspect(OWNER_EXPLANATION, "markdown", file_mode=True)
    assert any(x.startswith("FILE.ANNOTATION ") for x in file_issues), file_issues

    md_file = tmp_path / "prd.md"
    md_file.write_text(OWNER_EXPLANATION + "\n", encoding="utf-8")
    fb = ut.file_feedback("Write", {"file_path": str(md_file)}, str(tmp_path))
    assert fb.get("decision") == "block"
    assert "FILE.ANNOTATION" in fb.get("reason", "")

    fv_res = fv.verify_file(md_file)
    assert any("FILE.ANNOTATION" in x for x in fv_res["issues"])


def test_html_comments_body_annotations_and_machine_markers_exempt(tmp_path):
    bad_html = (
        "<!doctype html><html><body>"
        "<!-- 这里解释一下 3D 模型是怎么算的 -->"
        "<p>曲面说明：三维图原生曲面为厂家 3D 机械模型中已计入畸变的截线角度</p>"
        "<p>规格口径（图纸真值仅含对角线视场角）</p>"
        "</body></html>"
    )
    res = fal.check_document_annotations(bad_html, fmt="html")
    assert res["ok"] is False
    assert res["stats"]["html_comments"] == 1
    assert res["stats"]["body_annotations"] == 2
    assert any("FILE.HTML_COMMENT" in x for x in res["issues"])
    assert any("FILE.ANNOTATION" in x for x in res["issues"])
    for key in ("covers", "caught", "judge"):
        assert res[key].strip()

    good_html = (
        "<!doctype html><html><body>"
        "<!-- link16-entry-document\ngenerated-by: test\n-->"
        "<!-- link16-shared-communication:begin -->"
        "<!-- step0930-front-appendix:start -->"
        "<!-- slide -->"
        "<p>1× FOV：对角 94.37°（±5%），水平 83.51°（曲面）。</p>"
        "<blockquote>曲面说明：逐字引文保真（图纸真值仅含对角线视场角）</blockquote>"
        "<!-- link16-shared-communication:end -->"
        "</body></html>"
    )
    assert fal.check_document_annotations(good_html, fmt="html")["ok"] is True

    html_file = tmp_path / "mockup.html"
    html_file.write_text(bad_html, encoding="utf-8")
    fv_html = fv.verify_file(html_file)
    assert any("FILE.HTML_COMMENT" in x for x in fv_html["issues"])
    assert any("FILE.ANNOTATION" in x for x in fv_html["issues"])


def test_code_comment_lint_covers_python_js_ts_css_shell_and_exempts_machine_headers(tmp_path):
    py_bad = "#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n# 解释一下这里为什么乘以2\nx = 2\n"
    res_py = fal.check_code_comments(py_bad, ext=".py")
    assert res_py["ok"] is False
    assert res_py["stats"]["code_comments"] == 1
    assert "行3" in res_py["issues"][0]

    py_good = (
        "#!/usr/bin/env python3\n"
        "# -*- coding: utf-8 -*-\n"
        "import os  # noqa: F401\n"
        'URL = "https://example.com/#anchor"\n'
        "x: int = 1  # type: ignore\n"
    )
    assert fal.check_code_comments(py_good, ext=".py")["ok"] is True

    ts_bad = 'const url = "https://example.com//ok";\n// 背景解释注释\n/* 块级说明 */\nexport const v = url;\n'
    res_ts = fal.check_code_comments(ts_bad, ext=".ts")
    assert res_ts["ok"] is False
    assert res_ts["stats"]["code_comments"] == 2

    ts_good = (
        'const url = "https://example.com//ok";\n'
        "// @ts-expect-error test\n"
        "/* eslint-disable-next-line */\n"
        "export const v = url;\n"
    )
    assert fal.check_code_comments(ts_good, ext=".ts")["ok"] is True

    css_bad = "/* 卡片说明 */ .card { color: #fff; }\n"
    assert fal.check_code_comments(css_bad, ext=".css")["ok"] is False
    assert fal.check_code_comments(".card { color: #fff; }\n", ext=".css")["ok"] is True

    ps1_bad = "#Requires -Version 5.1\n<# 块说明 #>\n# 行说明\nWrite-Output '# not a comment'\n"
    res_ps1 = fal.check_code_comments(ps1_bad, ext=".ps1")
    assert res_ps1["ok"] is False
    assert res_ps1["stats"]["code_comments"] == 2

    sh_good = '#!/usr/bin/env bash\n# shellcheck disable=SC2086\necho "# ok"\n'
    assert fal.check_code_comments(sh_good, ext=".sh")["ok"] is True

    py_file = tmp_path / "sample.py"
    py_file.write_text(py_bad, encoding="utf-8")
    fv_py = fv.verify_file(py_file)
    assert any("CODE.COMMENT" in x for x in fv_py["issues"])

    proc = subprocess.run(
        [sys.executable, str(ROOT / "feishu" / "file_annotation_lint.py"), str(py_file), "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["hits"][0]["line"] == 3


def test_dogfood_new_lint_and_test_files_have_zero_human_comments():
    assert fv.verify_file(ROOT / "feishu" / "file_annotation_lint.py")["issues"] == []
    assert fv.verify_file(Path(__file__))["issues"] == []
