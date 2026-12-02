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
