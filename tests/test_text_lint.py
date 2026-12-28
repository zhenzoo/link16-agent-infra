from pathlib import Path
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
from text_lint import inspect
from user_text import file_feedback, require_text


SAMPLES = json.loads((Path(__file__).parent / "fixtures" / "text_lint_samples.json").read_text("utf-8"))


@pytest.mark.parametrize("sample", SAMPLES, ids=[item["name"] for item in SAMPLES])
def test_shared_samples_at_delivery_boundaries(sample, tmp_path):
    engine = Path(__file__).resolve().parents[1] / "feishu"
    # A public checkout has no personal policy directory.
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    for key in ("FEISHU_BRIDGE_SESSION", "FEISHU_CODEX_EVENT_STREAM"):
        env.pop(key, None)
    raw = sample["text"].encode()
    cli = subprocess.run([sys.executable, str(engine / "text_lint.py"), "--emit", "--review"],
                         input=raw, capture_output=True, env=env)
    assert cli.returncode == int(bool(sample["error"]))
    assert cli.stdout == (b"" if sample["error"] else raw)
    diagnostic = (sample["error"] or sample["review"]).encode()
    assert diagnostic in cli.stderr if diagnostic else not cli.stderr
    payload = json.dumps({"last_assistant_message": sample["text"]}).encode()
    hook = subprocess.run([sys.executable, str(engine / "hooks" / "codex_bridge_stop.py")],
                          input=payload, capture_output=True, env=env, check=True)
    decision = json.loads(hook.stdout or b"{}")
    assert (decision.get("decision") == "block") == bool(sample["error"])
    if diagnostic:
        assert diagnostic in hook.stdout
    if sample["error"]:
        with pytest.raises(ValueError, match=sample["error"]):
            require_text(sample["text"])
    else:
        require_text(sample["text"])
    (tmp_path / "draft.md").write_bytes(raw)
    result = file_feedback("apply_patch", "*** Update File: draft.md", str(tmp_path))
    assert (result.get("decision") == "block") == bool(sample["error"])
    assert bool(result.get("hookSpecificOutput")) == bool(sample["review"])


@pytest.mark.parametrize("value,expected", [
    ("¥840–1,165", False), ("[¥840](https://example.org)", False),
    ("补购 $35", False), ("1,003", False), ("¥1,003", True), ("$0", True), ("", True),
])
def test_cost(value, expected):
    assert (not inspect(f"|配件|单件预估成本|\n|---|---|\n|支架|{value}|")) == expected


def test_matrix_units_and_valid_tolerance():
    assert not inspect("|对比项|A|\n|---|---|\n|单品标价（元）|599|\n|量程|2–8 mm|")
    assert inspect("|对比项|A|\n|---|---|\n|单品标价（元）|USD 599|")
    assert inspect("|型号|售价∶成本|\n|---|---|\n|A|2.55∶1|")


def test_caption_and_documentation_examples():
    assert not inspect("> 报销已完成\n\n" + chr(96)*3 + "\n报销已完成\n" + chr(96)*3)
    assert inspect("报销已完成")
    assert not inspect("审批草稿已保存并重开。")
    assert inspect("<figure><img src='a'></figure>", "html")
    assert not inspect("<figure><img src='a'><figcaption>虚线为折叠位置</figcaption></figure>", "html")
    assert inspect("![折叠位置](tripod.png)")
    assert not inspect("![折叠位置](tripod.png)\n\n图注：虚线为折叠位置。")


def test_list_and_redundant_table_note():
    assert inspect("- 验收原稿\n- 验收原稿")
    assert not inspect("- 验收原稿\n- 重开预览")
    assert inspect("<p>1）保存；2）退出</p>", "html")
    assert inspect("<table><tr><th>产品</th></tr><tr><td>支架</td></tr></table><p>说明：支架。</p>", "html")


REAL_DM_1201_ITEM3_BAD = (
    "3. **SD 卡文件落盘全景草案（对齐建武 r540：6 路录像流 / 5 个 MP4 文件）。**\n"
    "   - **5 类文件存 `DCIM/100OBSBOT/`**（满 9999 自动递增 `101OBSBOT/`）："
    "① 主摄原片 `VID_0001.MP4`（或 `VIND0001.MP4`，4K60 80 Mbps / 2K60·4K30 40 Mbps，3 独立音轨＋`udta`＋Protobuf `meta`）；"
    "② 主摄代理 `VID_0001.LRV`（1080P30 4 Mbps，不因切规格分段）；"
    "③ **导播流录像（建武 r540 新增）** `DIR_0001.MP4`（1080P30 4 Mbps，仅存卡不推 App）；"
    "④ 辅摄原片 `PANO0001.MP4`（单 MP4 内含左右 2 独立轨未拼接，各 2.7K `2560×1920` 30fps 25 Mbps/轨）；"
    "⑤ 辅摄代理 `PANO0001.LRV`（双辅拼接＋角度重映射/ROI 裁剪 1080P30 4 Mbps，同步存卡与直推 App）。\n"
    "   - **私有目录 `MISC/`（或 `.obsbot/`）**：存 `dcf.db`、`sessions/` 与 `recovery/`。\n"
)

REAL_DM_1201_ITEM3_GOOD = (
    "3. **SD 卡文件落盘全景草案（对齐建武 r540：6 路录像流 / 5 个 MP4 文件）。**\n"
    "   - **5 类文件存 `DCIM/100OBSBOT/`**（满 9999 自动递增 `101OBSBOT/`）：\n"
    "     1. 主摄原片 `VID_0001.MP4`（或 `VIND0001.MP4`，4K60 80 Mbps / 2K60·4K30 40 Mbps，3 独立音轨＋`udta`＋Protobuf `meta`）。\n"
    "     2. 主摄代理 `VID_0001.LRV`（1080P30 4 Mbps，不因切规格分段）。\n"
    "     3. **导播流录像（建武 r540 新增）** `DIR_0001.MP4`（1080P30 4 Mbps，仅存卡不推 App）。\n"
    "     4. 辅摄原片 `PANO0001.MP4`（单 MP4 内含左右 2 独立轨未拼接，各 2.7K `2560×1920` 30fps 25 Mbps/轨）。\n"
    "     5. 辅摄代理 `PANO0001.LRV`（双辅拼接＋角度重映射/ROI 裁剪 1080P30 4 Mbps，同步存卡与直推 App）。\n"
    "   - **私有目录 `MISC/`（或 `.obsbot/`）**：存 `dcf.db`、`sessions/` 与 `recovery/`。\n"
)


def test_real_dm_1201_item3_counterexample_caught_and_multiline_version_passes():
    bad_issues = inspect(REAL_DM_1201_ITEM3_BAD)
    assert any(x.startswith("LIST.INLINE ") and "单独换行" in x for x in bad_issues), bad_issues
    assert inspect(REAL_DM_1201_ITEM3_GOOD) == []


@pytest.mark.parametrize("bad_md", [
    "- 推荐方案：① 固定 30 分钟切段；② FAT32 硬锁 4 GB；③ exFAT 默认 20 GB。",
    "- 落盘要点：（1）主摄原片存 DCIM；（2）主摄代理存同目录。",
    "- 检查步骤：(1) 拉取远端 main；(2) 运行单测验证。",
    "- 交付内容：1) 修订 SOP-153 文档；2) 补齐正反例单测。",
    "- 两种情况：(a) 瞬时网络抖动自动续跑；(b) 硬错误直接汇报。",
    "1. 主摄原片 4K60 80 Mbps 2. 主摄代理 1080P30 4 Mbps。",
    "- 文件清单：1. 主摄原片 `VID_0001.MP4`；2. 主摄代理 `VID_0001.LRV`。",
    # Single softbreak inside one bullet still renders as one inline block in CommonMark.
    "- 5 类文件：\n  ① 主摄原片 `VID_0001.MP4`\n  ② 主摄代理 `VID_0001.LRV`",
])
def test_inline_numbered_list_counterexamples_are_blocked(bad_md):
    issues = inspect(bad_md)
    assert any(x.startswith("LIST.INLINE ") for x in issues), (bad_md, issues)


@pytest.mark.parametrize("good_md", [
    "对比方案 A/B 后，确认第 1、2 行与 1/3 卡片规格一致。",
    "请核对 PRD 1.1 节与 2.1 节（对应 r140 8.3.1 第 7 行）。",
    "禁止在同一 bullet 内用 ①②③ 或 (1)(2) 连写堆成大段。",
    "先试①，若逆光丢色再试②；合并 ①、② 两项后重测。",
    "请把代码里的 `① 主摄；② 辅摄` 与 `1) a; 2) b` 原样保留。",
    "> ① 主摄原片 VID_0001.MP4；② 主摄代理 VID_0001.LRV（逐字引文保真）。",
    "```\n① 主摄原片；② 主摄代理\n(1) a；(2) b\n```",
    "- 5 类文件：\n  - ① 主摄原片 `VID_0001.MP4`\n  - ② 主摄代理 `VID_0001.LRV`",
    "<p>① 主摄原片<br>② 主摄代理</p>",
])
def test_inline_numbered_list_avoids_false_positives(good_md):
    fmt = "html" if good_md.startswith("<") else "markdown"
    issues = inspect(good_md, fmt)
    assert not any(x.startswith("LIST.INLINE ") for x in issues), (good_md, issues)


def test_style_suggestion_does_not_reject_meaningful_text_or_quote():
    review = []
    assert not inspect("经办人对出差日期进行了核对工作。\n\n> 进行了核对工作。", review=review)
    assert len(review) == 1 and "经办人" not in review[0]


def test_cli_keeps_existing_file_and_emits_no_rejected_text(tmp_path):
    cli = [sys.executable, str(Path(__file__).resolve().parents[1] / "feishu" / "text_lint.py")]
    dest = tmp_path / "价格.md"
    good = "|对比项|A|\r\n|---|---|\r\n|标价（元）|599|\r\n".encode()
    bad = good.replace(b"599", b"500-599")
    assert subprocess.run([*cli, "--write", str(dest)], input=good).returncode == 0
    for args in (["--write", str(dest)], ["--emit"]):
        result = subprocess.run([*cli, *args], input=bad, capture_output=True)
        assert result.returncode == 1 and not result.stdout and b"TABLE.VALUE" in result.stderr
        assert dest.read_bytes() == good
    assert subprocess.check_output([*cli, "--emit"], input=good) == good


@pytest.mark.parametrize("html_doc", [
    "<style>.preview-text, .ap-meta { max-width: 82ch; white-space: pre-line; }</style>"
    "<p class='preview-text'>方案设想：\n1. 报销事务：自动填表。\n2. 琐碎问答：同步文档。\n3. 会议跟进：管理待办。</p>",
    "<p style='white-space: pre-wrap'>1. 拉取远端主干\n2. 执行回归单测</p>",
    "<div style='white-space: pre-line'><p>① 主摄原片\n② 主摄代理</p></div>",
])
def test_html_pre_line_preserves_visual_line_breaks_for_list_inline(html_doc):
    issues = inspect(html_doc, "html")
    assert not any(x.startswith("LIST.INLINE ") for x in issues), (html_doc, issues)


@pytest.mark.parametrize("bad_html", [
    "<style>.preview-text { white-space: pre-line; }</style>"
    "<p class='preview-text'>1. 报销事务：自动填表；2. 琐碎问答：同步文档。</p>",
    "<p>1. 报销事务：自动填表。\n2. 琐碎问答：同步文档。</p>",
    "<div style='white-space: pre-line'><p style='white-space: normal'>1. 报销事务\n2. 琐碎问答</p></div>",
    "<style>@media print { .preview-text { white-space: pre-line; } }</style>"
    "<p class='preview-text'>1. 报销事务\n2. 琐碎问答</p>",
    "<template><style>.preview-text { white-space: pre-line; }</style></template>"
    "<p class='preview-text'>1. 报销事务\n2. 琐碎问答</p>",
])
def test_html_list_inline_still_blocks_stacked_or_collapsed_items(bad_html):
    issues = inspect(bad_html, "html")
    assert any(x.startswith("LIST.INLINE ") for x in issues), (bad_html, issues)


PRD230_COUNTEREXAMPLE_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
.diff-new{background:#fff3c4;border-top:1px dashed #d6a43a}
.diff-old{background:#f7f8fa;color:#646a73}
</style></head><body>
<section id="changes-20261207" class="review-banner">
<h2>评审改动索引</h2>
<ul><li><a href="#chg-req-phone">手机安装</a></li><li><a href="#chg-req-pb">充电宝安装</a></li><li><a href="#chg-req-scene">倾角</a></li></ul>
</section>
<table id="tbl-req">
<thead><tr><th>item</th><th>TC101S 三脚架 A</th><th>TC101S 三脚架 B</th></tr></thead>
<tbody>
<tr id="chg-req-scene">
  <td>使用场景与水平放置倾角</td>
  <td class="cell-diff"><div class="diff-old"><span class="diff-tag">原</span>户外赛事拍摄</div><div class="diff-new"><span class="diff-tag">新</span>户外赛事拍摄；水准泡调平 0°–3°，常规最大允许倾角 ≤5°；≤10° 仅限 ≤1.5 m 低架／桌面短时评估；硬物理红线 15°；俯仰零位贴近 0° 上止点</div></td>
  <td>户外赛事拍摄</td>
</tr>
<tr id="chg-req-phone">
  <td>手机／平板安装</td>
  <td class="cell-diff"><div class="diff-old"><span class="diff-tag">原</span>一体式蟹钳＋手机夹／平板夹</div><div class="diff-new"><span class="diff-tag">新</span>1/4"-20 螺栓固连硬质 CNC 夹具＋丝杆旋钮锁紧，装于 1.4 m 站姿位，适配 iPhone 17 Pro Max 竖屏与 iPad Pro 13" M4 横屏</div></td>
  <td>1/4"-20 螺栓固连</td>
</tr>
<tr id="chg-req-pb">
  <td>充电宝安装</td>
  <td class="cell-diff"><div class="diff-old"><span class="diff-tag">原</span>竖向布插袋；背部魔术贴绑带固定</div><div class="diff-new"><span class="diff-tag">新</span>硬质 CNC 螺栓固连夹具挂载于顶端四向拓展块侧面，下挂避让相机底座；适配 Anker Prime 27,650 mAh，162×57×50 mm；取消布袋魔术贴</div></td>
  <td>硬质 CNC 夹具</td>
</tr>
</tbody></table></body></html>"""

PRD230_REWRITTEN_BULLETS_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
.diff-new{background:#fff3c4;border-top:1px dashed #d6a43a}
.diff-old{background:#f7f8fa;color:#646a73}
</style></head><body>
<section id="changes-20261207" class="review-banner">
<h2>评审改动索引</h2>
<ul><li><a href="#chg-req-phone">手机安装</a></li><li><a href="#chg-req-pb">充电宝安装</a></li><li><a href="#chg-req-scene">倾角</a></li></ul>
</section>
<table id="tbl-req">
<thead><tr><th>item</th><th>TC101S 三脚架 A</th><th>TC101S 三脚架 B</th></tr></thead>
<tbody>
<tr id="chg-req-scene">
  <td>使用场景与水平放置倾角</td>
  <td class="cell-diff"><div class="diff-old"><span class="diff-tag">原</span>户外赛事拍摄；水准泡调平 0°–3°，常规最大允许倾角 ≤5°；≤10° 仅限 ≤1.5 m 低架／桌面短时评估；硬物理红线 15°；俯仰零位贴近 0° 上止点</div><div class="diff-new"><span class="diff-tag">新</span><ul><li>使用场景：户外赛事拍摄</li><li>水准泡调平 0°–3°，常规倾角 ≤5°</li><li>≤10° 仅限 ≤1.5 m 低架／桌面短时评估</li><li>硬物理红线 15°；俯仰零位贴近 0° 上止点</li></ul></div></td>
  <td>户外赛事拍摄</td>
</tr>
<tr id="chg-req-phone">
  <td>手机／平板安装</td>
  <td class="cell-diff"><div class="diff-old"><span class="diff-tag">原</span>1/4"-20 螺栓固连硬质 CNC 夹具＋丝杆旋钮锁紧，装于 1.4 m 站姿位，适配 iPhone 17 Pro Max 竖屏与 iPad Pro 13" M4 横屏</div><div class="diff-new"><span class="diff-tag">新</span><ul><li>固定方式：1/4"-20 螺栓固连硬质 CNC 夹具＋丝杆旋钮锁紧</li><li>安装位置：1.4 m 站姿位</li><li>适配范围：iPhone 17 Pro Max 竖屏／iPad Pro 13" M4 横屏</li></ul></div></td>
  <td>1/4"-20 螺栓固连</td>
</tr>
<tr id="chg-req-pb">
  <td>充电宝安装</td>
  <td class="cell-diff"><div class="diff-old"><span class="diff-tag">原</span>硬质 CNC 螺栓固连夹具挂载于顶端四向拓展块侧面，下挂避让相机底座；适配 Anker Prime 27,650 mAh，162×57×50 mm；取消布袋魔术贴</div><div class="diff-new"><span class="diff-tag">新</span><ul><li>固定方式：硬质 CNC 螺栓夹，挂于顶端四向块侧面（下挂避让相机底座）</li><li>适配尺寸：Anker Prime 27,650 mAh（162×57×50 mm）</li><li>取消布袋魔术贴</li></ul></div></td>
  <td>硬质 CNC 夹具</td>
</tr>
</tbody></table></body></html>"""


def test_prd230_counterexample_caught_and_bullet_rewrite_passes(tmp_path):
    from file_verification import verify_file
    from table_review_lint import check_html as check_review_html
    from text_lint import check_html_table_cells, inspect_report

    bad_issues = inspect(PRD230_COUNTEREXAMPLE_HTML, "html")
    assert any(x.startswith("TABLE.CELL_UNBULLETED ") and "#chg-req-scene" in x for x in bad_issues), bad_issues
    assert any(x.startswith("TABLE.CELL_INSTALL_PROSE ") and "#chg-req-phone" in x for x in bad_issues), bad_issues
    assert any(x.startswith("TABLE.CELL_INSTALL_PROSE ") and "#chg-req-pb" in x for x in bad_issues), bad_issues

    cell_rep = check_html_table_cells(PRD230_COUNTEREXAMPLE_HTML, source_label="prd230-bad.html")
    assert cell_rep["ok"] is False
    assert cell_rep["stats"]["install_prose"] == 2
    assert cell_rep["stats"]["unbulleted"] == 1
    for key in ("covers", "caught", "judge"):
        assert cell_rep[key].strip()

    rev_bad = check_review_html(PRD230_COUNTEREXAMPLE_HTML, require=True)
    assert rev_bad["ok"] is False
    assert rev_bad["stats"]["cell_prose_violations"] == 3

    bad_path = tmp_path / "prd230-bad.html"
    bad_path.write_text(PRD230_COUNTEREXAMPLE_HTML, encoding="utf-8")
    ver_bad = verify_file(bad_path)
    assert any("TABLE.CELL_INSTALL_PROSE" in x for x in ver_bad["issues"]), ver_bad["issues"]
    assert ver_bad["html_cell_lint"]["ok"] is False

    assert inspect(PRD230_REWRITTEN_BULLETS_HTML, "html") == []
    assert check_html_table_cells(PRD230_REWRITTEN_BULLETS_HTML)["ok"] is True
    assert check_review_html(PRD230_REWRITTEN_BULLETS_HTML, require=True)["ok"] is True
    good_path = tmp_path / "prd230-good.html"
    good_path.write_text(PRD230_REWRITTEN_BULLETS_HTML, encoding="utf-8")
    ver_good = verify_file(good_path)
    assert ver_good["issues"] == [], ver_good["issues"]
    assert ver_good["html_cell_lint"]["ok"] is True

    cli = [sys.executable, str(Path(__file__).resolve().parents[1] / "feishu" / "text_lint.py")]
    bad_cli = subprocess.run([*cli, str(bad_path), "--json"], capture_output=True, text=True, encoding="utf-8")
    assert bad_cli.returncode == 1
    bad_json = json.loads(bad_cli.stdout)
    assert bad_json["ok"] is False and bad_json["stats"]["html_table_cells"]["total_violations"] == 3
    for key in ("covers", "caught", "judge"):
        assert bad_json[key].strip()
    good_cli = subprocess.run([*cli, str(good_path), "--json"], capture_output=True, text=True, encoding="utf-8")
    assert good_cli.returncode == 0
    assert json.loads(good_cli.stdout)["ok"] is True
    assert inspect_report(PRD230_REWRITTEN_BULLETS_HTML, "html")["ok"] is True


@pytest.mark.parametrize("bad_td", [
    "<table><tr><th>项</th><th>做法</th></tr><tr><td>安装</td><td>① 展开三脚架；② 装夹具锁紧；③ 打地钉</td></tr></table>",
    "<table><tr><th>项</th><th>做法</th></tr><tr><td>安装</td><td>1. 展开三脚架；2. 升杆并锁紧</td></tr></table>",
    "<table><tr><th>项</th><th>做法</th></tr><tr><td>安装</td><td>① 展开三脚架\n② 装夹具锁紧</td></tr></table>",
    "<table><tr><th>项</th><th>做法</th></tr><tr><td>安装</td><td class='cell-diff'><div class='diff-old'>旧</div><div class='diff-new'>(1) 装夹具；(2) 锁螺栓</div></td></tr></table>",
])
def test_list_inline_catches_html_table_cells(bad_td):
    issues = inspect(bad_td, "html")
    assert any(x.startswith("LIST.INLINE ") for x in issues), (bad_td, issues)


def test_list_inline_catches_markdown_table_and_allows_structured_td():
    md_bad = "| 步骤 | 说明 |\n|---|---|\n| 安装 | ① 展开三脚架；② 升杆锁紧 |\n"
    assert any(x.startswith("LIST.INLINE ") for x in inspect(md_bad, "markdown"))
    good_td_cases = [
        "<table><tr><th>项</th><th>做法</th></tr><tr><td>安装</td><td>① 展开三脚架<br>② 升杆锁紧</td></tr></table>",
        "<table><tr><th>项</th><th>做法</th></tr><tr><td>安装</td><td><div>1. 展开三脚架</div><div>2. 升杆锁紧</div></td></tr></table>",
        "<table><tr><th>项</th><th>做法</th></tr><tr><td>安装</td><td class='cell-diff'><div class='diff-old'>① 旧步骤；② 旧步骤</div><div class='diff-new'><ul><li>展开三脚架</li><li>升杆锁紧</li></ul></div></td></tr></table>",
    ]
    for html_case in good_td_cases:
        assert inspect(html_case, "html") == [], html_case


def test_html_cell_anti_gaming_verbose_and_exemptions():
    fake_single_ul = (
        "<table><tr><th>item</th><th>方案</th></tr>"
        "<tr><td>充电宝安装</td><td><ul><li>硬质 CNC 螺栓固连夹具挂载于顶端四向拓展块侧面，下挂避让相机底座；"
        "适配 Anker Prime 27,650 mAh，162×57×50 mm；取消布袋魔术贴</li></ul></td></tr></table>"
    )
    assert any("TABLE.CELL_INSTALL_PROSE" in x for x in inspect(fake_single_ul, "html"))

    arrow_install = (
        "<table><tr><th>部件</th><th>安装方式</th></tr>"
        "<tr><td>三脚架</td><td>展开支腿 → 调平底座 → 装相机 → 升杆锁紧 → 挂三向拉绳</td></tr></table>"
    )
    assert any("TABLE.CELL_INSTALL_PROSE" in x for x in inspect(arrow_install, "html"))

    trailing_br = (
        "<table><tr><th>item</th><th>三脚架 A</th></tr>"
        "<tr><td>地脚</td><td>标配可拆橡胶平底马蹄脚，底面 65×46 mm，压强降 12×；"
        "顶带开瓶器式拉环，中孔兼容 U 形地钉；支腿外端设 M6 吊环螺钉<br></td></tr></table>"
    )
    assert any("TABLE.CELL_UNBULLETED" in x for x in inspect(trailing_br, "html"))

    verbose_cell = (
        "<table><tr><th>模块</th><th>规格</th></tr><tr><td>散热</td><td>"
        + "设备在夏季高温球场连续高负载运行九小时期间持续监测机身温升与散热风道流量并保持稳定输出无降帧无停机。" * 4
        + "</td></tr></table>"
    )
    assert any("TABLE.CELL_VERBOSE" in x for x in inspect(verbose_cell, "html"))

    exempt_cases = [
        "<table><tr><th>功能点</th><th>备注</th></tr><tr><td>充电宝安装</td><td>硬质 CNC 螺栓固连夹具挂载于顶端四向拓展块侧面；适配 Anker Prime；取消布袋魔术贴；其他背景信息留此处。</td></tr></table>",
        "<table><tr><th>功能点</th><th>定义</th></tr><tr><td>首次架设和准备拍摄时</td><td>App 提供三脚架展开、相机固定、电池和存储卡安装的引导，并接到首次连接和拍摄准备；已熟悉操作的用户可以跳过。</td></tr></table>",
        "<table><tr><th>模块</th><th>代码</th></tr><tr><td>安装</td><td><pre>step1；step2；step3；step4；step5；long_code_sample</pre></td></tr></table>",
        "<style>.kv{display:grid;grid-template-columns:60px 1fr}</style>"
        "<table><tr><th>受访人</th></tr><tr><td><div class='kv'>"
        + "".join(f"<span>字段{i}</span><span>简短值{i}</span>" for i in range(25))
        + "</div></td></tr></table>",
    ]
    for html_case in exempt_cases:
        assert inspect(html_case, "html") == [], html_case


def test_four_platform_file_feedback_and_agy_posttool_hook(tmp_path):
    bad_html = tmp_path / "bad_prd.html"
    bad_html.write_text(PRD230_COUNTEREXAMPLE_HTML, encoding="utf-8")
    good_html = tmp_path / "good_prd.html"
    good_html.write_text(PRD230_REWRITTEN_BULLETS_HTML, encoding="utf-8")

    for tool, args in (
        ("Write", {"file_path": str(bad_html)}),
        ("MultiEdit", {"file_path": str(bad_html)}),
        ("apply_patch", f"*** Update File: {bad_html.name}\n"),
        ("write_file", {"Path": str(bad_html)}),
        ("edit_file", {"Path": str(bad_html)}),
        ("WriteFile", {"path": str(bad_html)}),
        ("StrReplaceFile", {"path": str(bad_html)}),
    ):
        fb = file_feedback(tool, args, str(tmp_path))
        assert fb.get("decision") == "block", (tool, fb)
        assert "TABLE.CELL_INSTALL_PROSE" in fb.get("reason", ""), (tool, fb)

    assert file_feedback("write_file", {"Path": str(good_html)}, str(tmp_path)) == {}

    hook_script = Path(__file__).resolve().parents[1] / "feishu" / "hooks" / "bridge_agy_hook.py"
    env = {**os.environ}
    env.pop("FEISHU_BRIDGE_SESSION", None)
    bad_payload = {
        "hookEventName": "PostToolUse",
        "cwd": str(tmp_path),
        "toolCall": {"name": "write_file", "args": {"Path": str(bad_html)}},
    }
    proc_bad = subprocess.run(
        [sys.executable, str(hook_script)],
        input=json.dumps(bad_payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    out_bad = json.loads(proc_bad.stdout)
    assert "overwriteResult" in out_bad and "TABLE.CELL_INSTALL_PROSE" in out_bad["overwriteResult"], out_bad

    good_payload = {
        "hookEventName": "PostToolUse",
        "cwd": str(tmp_path),
        "toolCall": {"name": "write_file", "args": {"Path": str(good_html)}},
    }
    proc_good = subprocess.run(
        [sys.executable, str(hook_script)],
        input=json.dumps(good_payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    assert json.loads(proc_good.stdout) == {}


def test_real_baseball_clean_baselines_zero_false_positives():
    base = Path(r"C:\410_VibeCoding\OBSBOT\OBSBOT-baseball\docs")
    if not base.is_dir():
        pytest.skip("local OBSBOT-baseball docs not present on this machine")
    for clean_name in (
        "PRD-124-tc101s-camera-body.html",
        "RESEARCH-941-ces-us-interviewee-roster.html",
        "RESEARCH-930-tripod-mount-cylinder-size-distribution.html",
    ):
        clean_path = base / clean_name
        if clean_path.is_file():
            issues = inspect(clean_path.read_text(encoding="utf-8-sig"), "html")
            assert issues == [], (clean_name, issues)


def test_multilevel_indented_bullets_pass_without_word_count_cap():
    long_multilevel_md = (
        "- **四平台共享规范与检查器升级**\n"
        "  - **规范精修**\n"
        "    - 清理重复空泛表述并确立多层级缩进无序列表为默认汇报与整理形态。\n"
        "    - 同步全部受管平台入口（Claude Code、Codex、Kimi Code、Antigravity CLI），确保各平台看到完全一致的沟通标准与交付要求。\n"
        "  - **检查器规则调整**\n"
        "    - 取消机械按字数触发的旧长段规则，避免有价值的详实说明因字数被误判。\n"
        "    - 新增多层级结构检查，专门拦截把并列子项压成连续分段、单层多句墙或顿号／分号长串的写法。\n"
        "    - 明确放行短答、单句事实、纯代码块、逐字引文、表格以及规范的多层级缩进列表。\n"
        "- **验证与回归结果**\n"
        "  - 全量核心单测与四平台模板同步测试通过，未引入新注释废话。\n"
        "  - 现有清洁 HTML 基线文档保持零误报。\n"
    )
    review = []
    assert inspect(long_multilevel_md, "markdown", review=review) == []
    assert review == []

    unicode_multilevel = (
        "• 核心改动\n"
        "  ◦ 第一层说明：统一四平台共享沟通真源。\n"
        "    ▪ 同步 Claude、Codex、Kimi、Antigravity 入口文件。\n"
        "    ▪ 核验 plan-check 锚点无漂移。\n"
        "  ◦ 第二层说明：升级 text_lint.py 层级检测。\n"
    )
    assert inspect(unicode_multilevel, "markdown") == []


@pytest.mark.parametrize("bad_md,expected_rule", [
    (
        "- 翻查 Wi-Fi 评审会核实广播策略；查在线表全部页签确认排期；"
        "查算法 PRD 定夺球位口径；查音频三版优化日期与语音打点落位。",
        "LIST.FLAT_STACK",
    ),
    (
        "- 新揪出 4 处漏项：3.1.2 第三方麦隐形断链与漏语音打点、"
        "5.2.1 漏三个计分牌字段＋越界新增元数据、7.1.2 推流鉴权异常整组缺失、"
        "8.1 漏硬件可测防误报底线。",
        "LIST.FLAT_STACK",
    ),
    (
        "- 本轮核对涉及用户管理、订单中心、支付结算、物流追踪、消息通知、权限审计、数据报表、系统配置。",
        "LIST.FLAT_STACK",
    ),
    (
        "**音频模块改动**：新增无线麦状态上报并清理旧按键触发逻辑。\n\n"
        "**图像模块改动**：补齐体验版本月份定义并更新主观验收。\n\n"
        "**蓝牙模块改动**：把旧广播句改回占用标志位与 App 过滤。\n",
        "LIST.NO_HIERARCHY",
    ),
    (
        "第一部分说明网络切换过程。当前测试机仍连接公司内网并保留外网代理。\n\n"
        "第二部分说明证书校验现状。当前机器缺少企业根证书但保留校验开关。\n\n"
        "第三部分说明后续放行条件。收到明确授权后再安装根证书并复测页面。\n",
        "LIST.NO_HIERARCHY",
    ),
    (
        "- **模块升级总结。** 第一步已完成四平台真源核对。第二步已移除旧字数阈值。第三步已补充完整单测验证。",
        "LIST.NO_HIERARCHY",
    ),
])
def test_hierarchy_and_flat_stack_counterexamples_are_blocked(bad_md, expected_rule):
    issues = inspect(bad_md, "markdown")
    assert any(x.startswith(expected_rule + " ") for x in issues), (bad_md, issues)


@pytest.mark.parametrize("safe_md", [
    "是，已全部重启完成。",
    "当前 13 个 bot 均已在线。所有会话均未中断。",
    "- 涉及 Claude、Codex、Kimi、Antigravity 四个平台。",
    "- 验证 `a2a_anti_loop.py`、`check_zero_seat_report_fv.py`、`user_text.py`、`bridge_outbox.py`、`feishu_bridge.py` 均通过。",
    "- 验收原文：「完成架设并开拍；分别测试搬动与受踢；核对相机上报；未移动时不误报」",
    "🧭 当前进度（主产物：PRD＝C:/demo/prd.html；计划全文＝C:/demo/plan.md；总 ETA 18:30）",
    "```\n第一段说明。第二句说明。\n\n第二段说明。第二句说明。\n\n第三段说明。第二句说明。\n```",
    "> **音频模块**：旧句。\n>\n> **图像模块**：旧句。\n>\n> **蓝牙模块**：旧句。",
    "- 交付 1、2、3、4 结构的改动要点，全部已完成。",
    "- **单层简明条目**：第一句交代改动结果。第二句交代验证边界。",
])
def test_hierarchy_checks_zero_false_positives_on_exempt_and_short_inputs(safe_md):
    issues = inspect(safe_md, "markdown")
    assert not any(x.startswith(("LIST.FLAT_STACK ", "LIST.NO_HIERARCHY ")) for x in issues), (safe_md, issues)
