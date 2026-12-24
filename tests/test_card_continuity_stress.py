#!/usr/bin/env python3
"""Comprehensive positive, negative, adversarial, and multilingual stress tests for v4 card continuity."""
from __future__ import annotations

import asyncio
import copy
import random
import sys
from pathlib import Path
from unittest import mock

import pytest
from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import bridge_outbox as outbox
import card_continuity_probe as probe
import card_paginator as paginator
import card_tables
import feishu_bridge
import owner_card_guard
import session_work
from outbound_links import linkify_card_markdown, sanitize_outbound_links


PARSER = MarkdownIt("commonmark").enable("table")


def run_v4(source: str, budget: int = outbox.ANSWER_TARGET_BUDGET) -> list[dict]:
    frags = outbox._answer_fragments(
        {"session": "stress", "anchor": "a"},
        source,
        {"kind": "p2a"},
        budget=budget,
        hard_budget=budget,
        split_policy=outbox.ANSWER_SPLIT_POLICY_STRUCTURED,
    )
    manifest = outbox._fragment_manifest(frags)
    rebuilt = outbox._answer_fragments_from_manifest(
        {"session": "stress", "anchor": "a"},
        source,
        {"kind": "p2a"},
        manifest,
        render_target=budget,
        hard_budget=budget,
        split_policy=outbox.ANSWER_SPLIT_POLICY_STRUCTURED,
    )
    assert rebuilt == frags
    return frags


def assert_continuous(source: str, budget: int = outbox.ANSWER_TARGET_BUDGET) -> list[dict]:
    frags = run_v4(source, budget=budget)
    findings = probe.probe_card_fragments(
        source,
        frags,
        linkify_fn=linkify_card_markdown,
        hard_budget=budget,
    )
    assert findings == [], f"continuity defects at budget={budget}: {findings}"
    return frags


def test_c01_l4_real_5part_topology():
    sections = []
    for idx in range(1, 5):
        lines = [
            f"{idx}. **阶段 {idx} 深度审计：全站 431 篇实盘证伪与规则收敛（提交 `5c2874{idx}`）**",
            f"   - **二级归因 {idx}.1：时间窗口与多源探测盲区核验**",
        ]
        for sub in range(1, 8):
            lines.append(
                f"     - **三级证据 {idx}.{sub}（`P29{sub}+` 命中 15/15，100.0%）**：实测仓库 `google/gnm` 建仓在 **273.5 天**前，"
                f"但在发帖前 **0.2 天**推送全身模型更新，仅因建仓超 30 天被旧探针遗漏。"
            )
            lines.append(
                f"       - 四级对照样本 {idx}.{sub}.a：同赛道 16 组盲评猜中 **10/16（62.5%）**，极简背景中位点击率 **11.6%** 对比复杂背景 **3.2%**。"
            )
        lines.append(f"   - **二级归因 {idx}.2：全站数据交叉验证与防炸方案**")
        for sub in range(1, 5):
            lines.append(
                f"     - **三级落地 {idx}.{sub}**：通过 [falsification_fv.py](file:///D:/repo/scripts/falsification_fv_{idx}_{sub}.py) 拦截短板，收藏中位数从 **8.0** 提到 **16.0**。"
            )
        sections.append("\n".join(lines))
    source = "本轮按证伪驱动完成全量审计，结论如下：\n\n" + "\n\n".join(sections)
    frags = assert_continuous(source, budget=2790)
    assert len(frags) >= 4
    for frag in frags[1:]:
        assert "（续）" in frag["rendered"] or frag["rendered"].startswith("**回复 ")


def test_c02_two_space_five_level_nesting():
    lines = ["- 顶层总纲：卡片格式连续性验证"]
    for i in range(1, 10):
        lines.append(f"  - 二级分支 {i}：验证两空格步进")
        lines.append(f"    - 三级分支 {i}.1：验证跨卡时不触发缩进代码块")
        lines.append(f"      - 四级分支 {i}.1.1：保持相对父子拓扑与可读性，内容补充" + "测" * 40)
        lines.append(f"        - 五级分支 {i}.1.1.1：深层证据记录 `level5_{i}`，数值 **98.5%**，" + "例" * 45)
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=600)
    assert len(frags) >= 4


def test_c03_four_space_and_tab_indentation():
    four_sp = "\n".join(
        ["- 顶层四空格测试"]
        + [
            f"    - 二级四空格项 {i}：内容" + "甲" * 40 + "\n"
            f"        - 三级八空格项 {i}：内容" + "乙" * 50
            for i in range(12)
        ]
    )
    frags_4 = assert_continuous(four_sp, budget=450)
    assert len(frags_4) >= 3

    tab_src = "\n".join(
        ["- 顶层 Tab 缩进测试"]
        + [
            f"\t- 二级 Tab 项 {i}：内容" + "丙" * 35 + "\n"
            f"\t\t- 三级双 Tab 项 {i}：内容" + "丁" * 45
            for i in range(10)
        ]
    )
    frags_tab = assert_continuous(tab_src, budget=420)
    assert len(frags_tab) >= 3


def test_c04_deep_to_shallow_no_hierarchy_inversion():
    lines = [
        "1. **总项一：验证先深后浅回退拓扑绝不倒挂**",
        "   - **二级甲：前置铺垫内容**" + "铺" * 120,
    ]
    for i in range(6):
        lines.append(f"     - **三级子项 {i}**：关键发现与证据" + "证" * 55)
    lines.append("   - **二级乙：紧跟在三级之后的更高级兄弟节点**")
    for i in range(4):
        lines.append(f"     - **二级乙下属三级 {i}**：续接说明" + "续" * 55)
    lines.append("2. **总项二：回到顶层有序编号**")
    lines.append("   - 顶层二的下属二级要点")
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=450)
    assert len(frags) >= 3


def test_c05_mixed_markers_bullet_and_ordered():
    lines = []
    for i in range(1, 7):
        lines.append(f"{i}. **有序主项 {i}**")
        lines.append(f"   * 星号二级 {i}.1：" + "星" * 50)
        lines.append(f"     + 加号三级 {i}.1.a：" + "加" * 50)
        lines.append(f"       - 减号四级 {i}.1.a.1：" + "减" * 50)
        lines.append(f"   1) 括号子编号 {i}.2：" + "号" * 50)
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=500)
    assert len(frags) >= 3


def test_c06_loose_list_4space_continuation_paragraphs():
    blocks = ["1. **松散列表多段续行测试**"]
    for i in range(1, 9):
        blocks.append(f"   - **要点 {i} 第一段**：描述背景条件" + "背" * 60)
        blocks.append("")
        blocks.append(f"     要点 {i} 的独立第二段续行（前导 5 空格，无列表符，切卡后绝不能变代码块）" + "续" * 70)
    source = "\n".join(blocks)
    frags = assert_continuous(source, budget=450)
    assert len(frags) >= 3


def test_c07_action_prefixed_nested_report():
    lines = ["1. **根因与落地动作汇报**"]
    for i in range(1, 10):
        lines.append(f"   - **Action {i}：改造模块 `mod_{i}.py` 并落地确定性守卫**")
        lines.append(f"     - 现象与证据：历史 720 张多卡中命中 **{i * 3}/720** 例边界异常，基数清晰。")
        lines.append(f"     - 改后结果：通过 9 项语法探针拦截，复发概率降为 **0%**。")
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=550)
    assert len(frags) >= 3


def test_c08_fullwidth_space_plan_stage_steps():
    lines = ["🧭 当前进度（总 ETA 18:30）", ""]
    for s in range(1, 7):
        lines.append(f"🔄 **⭐ Stage {s}｜交付：评审模块 {s} 可见更新（ETA 1{s}:30）**")
        for step in range(1, 6):
            lines.append(f"　⏳ {s}.{step} 核对样本窗口与基线输出，完成第 {step} 步验收记录（ETA 1{s}:2{step}）")
        lines.append("")
    source = "\n".join(lines).strip()
    frags = assert_continuous(source, budget=520)
    assert len(frags) >= 3


def test_c09_neg_single_card_deep_nesting_no_skeleton():
    source = (
        "1. **简短单卡总结**\n"
        "   - 二级要点\n"
        "     - 三级要点\n"
        "       - 四级要点，整篇远小于 2790 字符。"
    )
    frags = assert_continuous(source, budget=2790)
    assert len(frags) == 1
    assert frags[0]["rendered"] == source
    assert "（续）" not in frags[0]["rendered"]


def test_c10_neg_prose_dashes_and_dates_not_lists():
    source = "\n\n".join(
        f"日期 2026-12-{10 + i} 实测差值 a - b = {i}，对比区段 foo - bar 属于普通段落文本。" + "文" * 70
        for i in range(15)
    )
    frags = assert_continuous(source, budget=450)
    assert len(frags) >= 3
    assert all("（续）" not in f["rendered"] for f in frags)


def test_c11_adv_extreme_8_level_nesting_and_long_parent_titles():
    lines = []
    for d in range(8):
        indent = "  " * d
        title = f"第 {d + 1} 层超长父标题" + "标" * 160
        lines.append(f"{indent}- **{title}**")
    for k in range(10):
        lines.append("  " * 8 + f"- 第 9 层极深叶子节点 {k}：携带真实数据 **42.{k}%** 与说明" + "叶" * 50)
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=600)
    assert len(frags) >= 4


def test_c12_adv_single_3000char_deep_bullet_split():
    source = (
        "1. **顶级背景章节**\n"
        "   - **二级分析子节**\n"
        "     - **超长三级要点**：" + ("这是一句包含数字 99.5% 与因果推演的长分析句子。" * 140)
    )
    frags = assert_continuous(source, budget=2790)
    assert len(frags) >= 2


def test_c13_ordered_list_1_to_30_across_cards():
    source = "\n".join(
        f"{i}. **条目 {i}**：执行步骤与实测数字 **{i * 3.14:.2f}**，结果已核。" + "步" * 40
        for i in range(1, 31)
    )
    frags = assert_continuous(source, budget=650)
    assert len(frags) >= 3


def test_c14_nested_ordered_lists():
    lines = []
    for i in range(1, 6):
        lines.append(f"{i}. 主序号 {i}")
        for j in range(1, 5):
            lines.append(f"   {j}. 二级序号 {i}.{j}：" + "序" * 45)
            lines.append(f"      1. 三级序号 {i}.{j}.1：" + "细" * 45)
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=480)
    assert len(frags) >= 3


def test_c15_numbers_currency_percent_ratios_not_split():
    unit = "报价 US$1,299.50（人民币 ¥9,480.00），命中率 15/15（100.0%），增幅 +6.14%，窗口 20–30 min。"
    source = unit * 45
    frags = assert_continuous(source, budget=360)
    assert len(frags) >= 5
    for frag in frags:
        body = frag["rendered"]
        assert "US$1," not in body.splitlines()[-1][-6:]


def test_c16_parenthesized_metrics_and_versions():
    source = "\n".join(
        f"- 样本 `P{295 + i}+`（版本 `v7.{i}.0`）：收藏 **10/{16 + i}（62.5%）**，涨粉 **+{i}**，指标完整。"
        for i in range(30)
    )
    frags = assert_continuous(source, budget=550)
    assert len(frags) >= 3


def test_c17_neg_year_dot_paragraph_not_ordered():
    source = "\n\n".join(
        f"2026. 这是第 {i} 段以年份句点起头的纯说明文本，验证解析和分页不崩溃。" + "年" * 60
        for i in range(14)
    )
    frags = assert_continuous(source, budget=420)
    assert len(frags) >= 3


def test_c18_wide_ordered_markers_10_and_100_four_space_children():
    lines = []
    for num in (10, 11, 100, 101):
        pad = " " * (len(str(num)) + 2)
        lines.append(f"{num}. **宽编号主项 {num}**")
        for sub in range(5):
            lines.append(f"{pad}- 宽编号子项 {num}.{sub}（前导 {len(pad)} 空格，切卡后绝不能变代码块）" + "宽" * 45)
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=450)
    assert len(frags) >= 3


def test_c19_loose_ordered_list_with_blanks_and_subbullets():
    parts = []
    for i in range(1, 9):
        parts.append(f"{i}. **松散有序主项 {i}**\n\n   - 附带说明 {i}.a：" + "松" * 60 + "\n\n   - 附带说明 {i}.b：" + "散" * 60)
    source = "\n\n".join(parts)
    frags = assert_continuous(source, budget=500)
    assert len(frags) >= 3


def test_c20_ordered_paren_and_dot_alternating():
    lines = []
    for i in range(1, 12):
        lines.append(f"{i}) 括号序号项 {i}：" + "括" * 50)
        lines.append(f"   - 括号序号下属子项 {i}.1：" + "子" * 50)
    lines.append("")
    for i in range(1, 10):
        lines.append(f"{i}. 点号序号项 {i}：" + "点" * 50)
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=480)
    assert len(frags) >= 3


def test_c21_short_fenced_code_moves_intact():
    code = "```python\ndef check(x):\n    return x * 2 + 1\n```"
    source = ("背景说明文字一行。\n" * 30) + "\n" + code + "\n\n收尾总结。"
    frags = assert_continuous(source, budget=360)
    holder = [f for f in frags if "def check(x):" in f["rendered"]]
    assert len(holder) == 1
    assert code in holder[0]["rendered"]


def test_c22_long_fenced_code_and_ascii_tree_auto_close_reopen():
    tree_lines = ["```text", "kinetic-daily/"]
    for i in range(45):
        tree_lines.append(f"├── stage_{i:02d}/probe_{i:02d}.py  # 探针模块 {i}，验证跨卡自动闭合并重开")
    tree_lines.append("```")
    ps_lines = ["```powershell"] + [f"python tools/step_{i}.py --target part_{i}.SLDPRT" for i in range(30)] + ["```"]
    source = "架构目录与命令如下：\n\n" + "\n".join(tree_lines) + "\n\n紧随其后的正常正文总结。\n\n" + "\n".join(ps_lines)
    frags = assert_continuous(source, budget=600)
    assert len(frags) >= 5
    for frag in frags:
        assert frag["rendered"].count("```") % 2 == 0


def test_c23_tilde_fence_cross_card_continuity():
    body = "\n".join(f"echo 'line {i}: https://example.com/{i} | col1 | col2'" for i in range(35))
    source = f"脚本清单：\n\n~~~bash\n{body}\n~~~\n\n执行完毕。"
    frags = assert_continuous(source, budget=480)
    assert len(frags) >= 4
    for frag in frags:
        if "echo 'line" in frag["rendered"]:
            assert "~~~bash" in frag["rendered"]
            assert "[https://example.com" not in linkify_card_markdown(frag["rendered"])


def test_c24_four_backtick_nested_three_backtick_fence():
    inner = "```python\nprint('hello from nested example')\n```\n" * 18
    source = f"示例模板如下：\n\n````markdown\n{inner}````\n\n模板说明结束。"
    frags = assert_continuous(source, budget=380)
    assert len(frags) >= 3
    for frag in frags:
        if "print('hello" in frag["rendered"]:
            assert "````" in frag["rendered"]


def test_c25_fence_nested_inside_3rd_level_bullet():
    code_lines = "\n".join(f"       val_{i} = {{'idx': {i}, 'arr': [1, 2, 3]}}" for i in range(30))
    source = (
        "1. **顶级列表**\n"
        "   - **二级步骤**\n"
        "     - **三级带代码块的步骤**：\n"
        f"       ```python\n{code_lines}\n       ```\n"
        "     - **代码块之后的同级三级要点**：确保层级未塌陷且未变代码。"
    )
    frags = assert_continuous(source, budget=450)
    assert len(frags) >= 4


def test_c26_pseudo_markdown_inside_code_untouched():
    code = "\n".join([
        "```markdown",
        "# 假标题",
        "- 假列表",
        "| 假表头1 | 假表头2 |",
        "|---|---|",
        "| 单元格 | https://example.com/inside-code |",
        "![假图](local/pic.png)",
        "> 假引用行",
        "```",
    ])
    source = "前导说明\n\n" + code + "\n\n后置说明 https://example.com/outside"
    frags = assert_continuous(source, budget=2790)
    linked = linkify_card_markdown(frags[0]["rendered"])
    assert "![假图](local/pic.png)" in linked
    assert "> 假引用行" in linked
    assert "[https://example.com/inside-code]" not in linked
    assert "[https://example.com/outside](https://example.com/outside)" in linked


def test_c27_neg_genuine_top_level_4space_indented_code_block():
    source = "如下是原文自带的顶格缩进代码块：\n\n" + "\n".join(
        f"    def fn_{i}(x): return x + {i}" for i in range(25)
    ) + "\n\n收尾说明。"
    frags = assert_continuous(source, budget=420)
    assert len(frags) >= 2


def test_c28_neg_upstream_unclosed_malformed_fence_no_crash():
    source = "上游输出截断示例：\n\n```python\n" + "\n".join(f"x_{i} = {i}" for i in range(40))
    frags = run_v4(source, budget=360)
    assert "".join(f["content"] for f in frags) == source
    assert all(len(f["rendered"]) <= 360 for f in frags)
    findings = probe.probe_card_fragments(source, frags, linkify_fn=linkify_card_markdown, hard_budget=360)
    assert not [f for f in findings if f["code"] in ("SOURCE_CONSERVATION", "POST_LINKIFY_BUDGET_OVERFLOW")]


def test_c29_adv_4000char_single_line_minified_json_in_fence():
    huge_json = "{" + ",".join(f'"k{i}":{{"v":[{i},{i+1}]}}' for i in range(220)) + "}"
    assert len(huge_json) > 3500
    source = f"压缩配置如下：\n\n```json\n{huge_json}\n```\n\n完毕。"
    frags = assert_continuous(source, budget=700)
    assert len(frags) >= 6


def test_c30_adv_double_backtick_inline_code_boundary():
    unit = "说明 ``code_with_`backtick`_inside`` 与普通文字搭配。"
    source = unit * 45
    frags = assert_continuous(source, budget=380)
    assert len(frags) >= 4


def test_c31_4000char_unbroken_chinese_wall_sentence_break():
    sentence = "这是完全没有换行的长段中文分析，用来检验跨卡切分优先落在中文句末标点且不吞字不断词。"
    source = sentence * 100
    assert len(source) > 4000
    frags = assert_continuous(source, budget=2790)
    assert len(frags) >= 2
    assert frags[0]["content"].endswith("。")


def test_c32_inline_bold_strike_code_forced_cut_balanced():
    bold_wall = "**" + ("这是一整段连续加粗的超长说明文字用于测试跨卡自动闭合与重开。" * 35) + "**"
    strike_wall = "~~" + ("这是一整段连续删除线的超长废弃条文用于测试跨卡自动闭合与重开。" * 35) + "~~"
    code_wall = "`" + ("long_inline_identifier_segment_" * 45) + "`"
    for source in (bold_wall, strike_wall, code_wall):
        frags = assert_continuous(source, budget=420)
        assert len(frags) >= 3


def test_c33_unicode_emoji_zwj_u2028_crlf_cr_offsets_exact():
    for eol in ("\n", "\r\n", "\r"):
        lines = [
            f"- 家庭表情 👨‍👩‍👧‍👦 与国旗 🇨🇳🇯🇵🇰🇷🇩🇪🇷🇺 行内分隔\u2028不断裂 {i} · e\u0301"
            for i in range(30)
        ]
        source = eol.join(lines)
        frags = assert_continuous(source, budget=420)
        assert len(frags) >= 3
        assert "".join(f["content"] for f in frags) == source


def test_c34_orphan_heading_and_consecutive_h2_h3_pulled_together():
    source = (
        ("前文说明行内容，用于精准垫高到分片边界。\n" * 18)
        + "\n---\n\n"
        + "## 4) 权利 / 去重 / ffprobe\n\n"
        + "### 权利 —— **零，一行都没有**\n"
        + "不抓 license、不抓 uploader、不判 CC-BY、不生成 attribution。\n"
        + ("补充审计正文说明。\n" * 20)
    )
    for pad in range(0, 60, 5):
        padded = ("垫" * pad) + "\n" + source
        frags = assert_continuous(padded, budget=420)
        assert len(frags) >= 2


def test_c35_neg_math_asterisks_and_snake_case_not_false_positive():
    source = "\n".join(
        f"- 算式 {i}：3 * 4 * 5 = 60，变量名 my_very_long_snake_case_var_{i} 与权重 a * b + c * d。"
        for i in range(25)
    )
    frags = assert_continuous(source, budget=450)
    assert len(frags) >= 3


def test_c36_neg_escaped_delimiters_and_brackets():
    source = "\n".join(
        f"第 {i} 行：\\*非加粗\\*，\\- 非列表，\\[非链接\\]，\\`非代码\\`，\\~\\~非删除线\\~\\~。"
        for i in range(25)
    )
    frags = assert_continuous(source, budget=420)
    assert len(frags) >= 3


def test_c37_adv_hr_divider_and_banner_composition(tmp_path):
    session_work.set_work(
        "bot-hr",
        "Link16",
        "验证横幅分割线与正文叠加不超上限",
        "🔄 " + ("Stage 进度链说明 → " * 25),
        state_dir=tmp_path,
    )
    source = ("---\n\n段落内容 " + "文" * 120 + "\n\n") * 30
    payloads = owner_card_guard.build_owner_card_payloads(
        source,
        bot_name="bot-hr",
        state_dir=tmp_path,
        enforce_text_lint=False,
        enforce_zero_seat_report=False,
    )
    assert len(payloads) >= 2
    for payload in payloads:
        assert probe.probe_single_card_payload(payload) == []
        content = payload["body"]["elements"][0]["content"]
        assert len(content) <= session_work.CARD_HARD


def test_c38_adv_at_mention_and_font_tags_never_split():
    unit = "<at id=ou_1234567890abcdef></at> 请核对 <font color='red'>关键告警数值 99.8%</font> 的回执。"
    source = unit * 30
    frags = assert_continuous(source, budget=360)
    assert len(frags) >= 4
    for frag in frags:
        assert frag["rendered"].count("<at ") == frag["rendered"].count("</at>")


@pytest.mark.parametrize("scale", ["short", "medium", "long"])
def test_c39_multilingual_cjk_en_jp_kr_ru_de_short_medium_long(scale):
    repeat = {"short": 1, "medium": 6, "long": 24}[scale]
    lines = ["1. **Multilingual / 多语言混排连续性压测**"]
    for i in range(repeat):
        lines.extend([
            f"   - 中文（{i}）：全站 **431** 篇实测，数字 `1,234.56%`，结论完整。",
            f"     - English ({i}): Verify **bold**, `inline_code`, and [docs](https://example.com/{i}) across cards.",
            f"     - 日本語（{i}）：複雑なネスト箇条書き・全角数字１２３・括弧「テスト」の連続性を検証。",
            f"     - 한국어 ({i}): 다단계 들여쓰기 목록과 숫자 98.76% 및 괄호 [배열] {{객체}} 검증.",
            f"     - Русский ({i}): Проверка кириллицы, чисел 1 234,56 и скобок <тег> [массив] {{словарь}}.",
            f"     - Deutsch ({i}): Prüfung von Umlauten äöüß, Betrag €1.250,00 und Verschachtelung.",
        ])
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=2790)
    if scale == "short":
        assert len(frags) == 1
    elif scale == "medium":
        assert len(frags) >= 1
    else:
        assert len(frags) >= 3


def test_c40_all_bracket_types_stress():
    lines = ["1. **全套括号与特殊符号压测**"]
    for i in range(20):
        lines.append(
            f"   - 组 {i}：尖括号 `<alpha_{i}>` / `a < b > c`，方括号 `[k{i}, v{i}]`，"
            f"花括号 `{{a: {{b: [1, 2]}}}}`，圆括号 `((x + y) * z)`，中文《书名》「引号」【标牌】（注释）"
        )
        lines.append(
            f"     - 深层符号 {i}：反斜杠 `C:\\Users\\demo\\v{i}`，管道 `A | B`，波浪 `~10%`，哈希 `#tag_{i}`"
        )
    source = "\n".join(lines)
    frags = assert_continuous(source, budget=520)
    assert len(frags) >= 5


def test_c41_angle_bracket_comparisons_and_html_tags_in_code():
    source = "\n".join([
        "1. **尖括号与泛型代码测试**",
        *[
            f"   - 规则 {i}：条件 `created_at <= 30d` 且 `score >= 21` 且 a < b > c，模板 `std::vector<std::map<int, string>>` 与 `<video>`。"
            for i in range(25)
        ],
    ])
    frags = assert_continuous(source, budget=500)
    assert len(frags) >= 4
    rejoined = "".join(f["content"] for f in frags)
    assert rejoined.count("<video>") == 25
    assert rejoined.count("created_at <= 30d") == 25
    assert "<video>" in feishu_bridge._strip_media_markup("不是网页原生 `<video>` 标签")
    assert feishu_bridge._strip_media_markup('<file key="file_v3_1" name="a.pdf"/>看下文件') == "看下文件"
    assert feishu_bridge._strip_media_markup('<video key="file_v3_2" duration="12"/>看看视频') == "看看视频"


@pytest.mark.parametrize("length_target", [12, 200, 1500, 2789, 2790, 2791, 6000, 16000])
def test_c42_short_medium_long_length_spectrum(length_target):
    if length_target < 50:
        source = "- 短消息验证 123"
    else:
        lines = ["1. **长度谱系连续性测试**"]
        idx = 0
        while len("\n".join(lines)) < length_target:
            idx += 1
            lines.append(f"   - 二级条目 {idx}：数字 {idx * 10}，代码 `k_{idx}`")
            lines.append(f"     - 三级条目 {idx}.1：详细说明文本内容")
        source = "\n".join(lines)[:length_target]
    frags = assert_continuous(source, budget=2790)
    if length_target <= 2790:
        assert len(frags) == 1
    else:
        assert len(frags) >= 2


def test_c43_bare_url_burst_repro_2721_to_3632_bounded():
    source = "\n".join(
        f"- 参考链接 {i}: https://open.feishu.cn/document/feishu-cards/card-components/content-components/rich-text?idx={i}&mode=full_spec"
        for i in range(21)
    )
    assert len(source) <= 2790
    assert len(linkify_card_markdown(source)) > 3500
    frags = assert_continuous(source, budget=2790)
    assert len(frags) >= 2
    for frag in frags:
        assert len(linkify_card_markdown(frag["rendered"])) <= 2790


def test_c44_local_file_links_batch_expansion_under_budget():
    source = "\n".join(
        f"1. 核对 [spec_{i}.md](file:///D:/410_VibeCoding/Post/tools/link16-agent-infra/docs/SPEC-{200 + i}-demo.md)\n"
        f"   - 关联脚本 [runner_{i}.py](D:/410_VibeCoding/Post/tools/link16-agent-infra/feishu/runner_{i}.py)"
        for i in range(25)
    )
    frags = assert_continuous(source, budget=900)
    assert len(frags) >= 4
    for frag in frags:
        linked = linkify_card_markdown(frag["rendered"])
        assert len(linked) <= 900
        assert "file:///" not in linked


def test_c45_delivery_docx_and_pages_dev_appended_urls_under_budget():
    source = "\n".join(
        f"- 产物 {i}：[在线评审稿 {i}](https://my.feishu.cn/docx/doxcnAbCdEfGhIjKlMnOpQrStUv{i:03d}) 与 "
        f"[演示页 {i}](https://demo-preview-{i:03d}.pages.dev/report/index.html)"
        for i in range(22)
    )
    frags = assert_continuous(source, budget=1200)
    assert len(frags) >= 4
    for frag in frags:
        linked = linkify_card_markdown(frag["rendered"])
        assert len(linked) <= 1200


def test_c46_long_markdown_link_never_split_mid_syntax():
    link = "[超长文档标题说明测试链接文本内容](https://example.com/very/long/path/with/segments/0123456789/abcdef)"
    source = ("前导正文。" * 30) + link + ("后续正文。" * 30)
    frags = assert_continuous(source, budget=260)
    assert any(link in f["rendered"] for f in frags)


def test_c47_neg_urls_and_images_inside_all_fence_types_preserved():
    source = (
        "```python\n"
        "url = 'https://example.com/in-bt3'\n"
        "img = '![a](b.png)'\n"
        "```\n\n"
        "````markdown\n"
        "```txt\n"
        "https://example.com/in-bt4\n"
        "```\n"
        "````\n\n"
        "~~~bash\n"
        "curl https://example.com/in-tilde\n"
        "~~~\n\n"
        "行内双反引号 ``https://example.com/in-double-tick ` raw`` 与普通外链 https://example.com/outside"
    )
    linked = linkify_card_markdown(source)
    assert "[https://example.com/in-bt3]" not in linked
    assert "![a](b.png)" in linked
    assert "[https://example.com/in-bt4]" not in linked
    assert "[https://example.com/in-tilde]" not in linked
    assert "[https://example.com/in-double-tick]" not in linked
    assert "[https://example.com/outside](https://example.com/outside)" in linked


def test_c48_neg_linkify_idempotent_across_all_constructs():
    samples = [
        "普通裸链 https://example.com/a 与 [文档](https://my.feishu.cn/docx/abc123) 和 [本地](file:///D:/a/b.md)",
        "- 列表\n  > 引用里的 https://example.com/q 和 ![图](x.png)\n- 下一条",
        "~~~bash\necho https://example.com/code\n~~~\n`https://example.com/unwrap`",
        "````markdown\n```py\nx = 'https://example.com/nested'\n```\n````",
    ]
    for sample in samples:
        once = linkify_card_markdown(sample)
        twice = linkify_card_markdown(once)
        assert twice == once


def test_c49_adv_full_300char_workline_banner_plus_at_mention_plus_urls(tmp_path):
    session_work.set_work(
        "bot-full",
        "Link16",
        "高密度 URL 加满额工作行进度链叠加压测",
        "🔄 " + ("阶段验收任务链 → " * 30),
        state_dir=tmp_path,
    )
    source = "\n".join(
        f"1. 项 {i}\n   - 链接 https://example.com/long/path/item/{i}/detail?x=1&y=2\n"
        f"     - 深层说明 {i}：" + "测" * 40
        for i in range(20)
    )
    payloads = owner_card_guard.build_owner_card_payloads(
        source,
        bot_name="bot-full",
        ats=["ou_1234567890abcdef"],
        state_dir=tmp_path,
        enforce_text_lint=False,
        enforce_zero_seat_report=False,
    )
    assert len(payloads) >= 2
    for payload in payloads:
        assert probe.probe_single_card_payload(payload) == []
        content = payload["body"]["elements"][0]["content"]
        assert len(content) <= session_work.CARD_HARD


def test_c50_adv_1200char_single_url_in_list_no_infinite_loop():
    long_url = "https://example.com/" + ("segment/" * 140)
    source = f"1. **超长单链测试**\n   - 详情：{long_url}\n   - 后续项正常送达"
    frags = run_v4(source, budget=1000)
    assert "".join(f["content"] for f in frags) == source
    assert len(frags) >= 2


def test_c51_tb26_table_regression_and_mixed_with_nested_lists():
    table = "| 型号 | 充电 | 实测 |\n|---|---:|---|\n" + "".join(
        f"| 设备 {i} | {20 + i} min | 正常稳定运行，样本 {i} |\n" for i in range(25)
    )
    source = (
        "1. **混合报告开篇**\n"
        "   - 二级背景\n"
        "     - 三级细项一\n"
        "     - 三级细项二\n\n"
        + table
        + "\n2. **表格后嵌套结论**\n"
        + "\n".join(f"   - 结论 {i}\n     - 细节 {i}.1：" + "结" * 40 for i in range(10))
    )
    frags = assert_continuous(source, budget=500)
    assert len(frags) >= 4


def test_c52_table_indented_inside_nested_list_no_code_block():
    table = "\n".join(
        ["  | 指标 | 数值 |", "  |---|---:|"]
        + [f"  | 指标项名称编号 {i} | {i * 2.5:.1f}% |" for i in range(32)]
    )
    source = f"- 列表项下嵌表格\n\n{table}\n\n- 表格后的同级列表项"
    frags = assert_continuous(source, budget=360)
    assert len(frags) >= 3


def test_c53_five_constructs_gauntlet_12k_chars():
    nested_list = "\n".join(
        ["1. **第一段：多层列表**"]
        + [f"   - 二级 {i}\n     - 三级 {i}.a：" + "列" * 90 + f"\n       - 四级 {i}.a.1：" + "深" * 90 for i in range(12)]
    )
    fenced = "```python\n" + "\n".join(f"def step_{i}(val): return val + {i}" for i in range(65)) + "\n```"
    table = "| 模块 | 耗时 | 状态 |\n|---|---:|---|\n" + "".join(
        f"| mod_{i} | {i * 1.2:.1f}ms | ✅ 通过验证 |\n" for i in range(45)
    )
    big_table = "| 字段 | 详情 |\n|---|---|\n| 超级长行 | " + ("详细证据内容" * 260) + " |\n"
    tail_list = "\n".join(
        ["2. **收尾动作清单**"]
        + [f"   - Action {i}：核对 https://example.com/action/{i}\n     - 验收标准 {i}" for i in range(16)]
    )
    source = "\n\n".join(["## 综合压测报告", nested_list, "## 代码实现", fenced, "## 数据对照表", table, big_table, tail_list])
    assert len(source) > 8000
    frags = assert_continuous(source, budget=2790)
    assert len(frags) >= 4


def test_c54_oversized_table_vertical_expansion_with_escaped_pipes_and_urls():
    source = (
        "前导列表：\n- 项 A\n  - 项 A1\n\n"
        "| 名称 | 规则说明 |\n|---|---|\n"
        "| 引擎 \\| v4 | " + ("支持 `escaped \\| pipe` 与 https://example.com/doc " * 25) + " |\n\n"
        "后置列表：\n- 项 B\n  - 项 B1"
    )
    frags = assert_continuous(source, budget=450)
    assert len(frags) >= 4
    assert any("表格展开（续）" in f["rendered"] for f in frags)


def test_c55_neg_plain_pipe_text_and_ascii_table_in_code():
    source = (
        "普通说明：选项 A | 选项 B | 选项 C 不是表格。\n\n"
        "```text\n| fake1 | fake2 |\n|---|---|\n| x | y |\n```\n\n"
        "更多说明：" + ("A | B " * 120)
    )
    frags = assert_continuous(source, budget=380)
    assert len(frags) >= 2


def test_c56_neg_empty_table_and_single_row_table():
    source = (
        "空表：\n\n| A | B |\n|---|---|\n\n"
        "单行表：\n\n| C | D |\n|---|---|\n| 1 | 2 |\n\n"
        "后续段落：" + ("测试文本。" * 100)
    )
    frags = assert_continuous(source, budget=350)
    assert len(frags) >= 2


def test_c57_multiple_tables_different_column_counts_interleaved_with_lists():
    t1 = "| C1 | C2 |\n|---|---|\n" + "".join(f"| alpha_{i} | beta_value_{i} |\n" for i in range(25))
    t2 = "| K1 | K2 | K3 | K4 |\n|---|---|---|---|\n" + "".join(f"| p_{i} | q_{i} | r_{i} | s_val_{i} |\n" for i in range(25))
    source = "1. 第一表\n   - 背景\n\n" + t1 + "\n2. 第二表\n   - 对比\n\n" + t2
    frags = assert_continuous(source, budget=360)
    assert len(frags) >= 5


def test_c58_sliding_boundary_sweep_2775_to_2805():
    core = (
        "\n1. **滑动边界测试**\n"
        "   - 二级\n"
        "     - 三级要点甲\n"
        "     - 三级要点乙\n"
        "```python\nx = 1\ny = 2\n```\n"
        "| 列1 | 列2 |\n|---|---|\n| 值1 | 值2 |\n"
    )
    for pad in range(2700, 2810, 7):
        source = ("垫" * (pad // 20) + "\n") * 20 + core
        assert_continuous(source, budget=2790)


def test_c59_nested_blockquotes_and_quoted_lists_cross_card():
    source = "\n".join(
        [
            "- **外层要点**",
            *[f"  > 引用第 {i} 行：核心结论与数据 **{i * 5}%**，需要保持可见。" + "引" * 35 for i in range(18)],
            "- **引用后继续要点**",
        ]
    )
    frags = assert_continuous(source, budget=450)
    assert len(frags) >= 3
    for frag in frags:
        linked = linkify_card_markdown(frag["rendered"])
        assert not any(ln.lstrip().startswith(">") for ln in linked.splitlines())


def test_c60_blockquote_containing_code_block_preserves_gt_in_code():
    source = (
        "> 引用开篇说明\n\n"
        "```bash\n"
        "> preserved_gt_inside_code\n"
        "echo a > out.txt\n"
        "```\n\n"
        "> 引用收尾说明"
    )
    linked = linkify_card_markdown(source)
    assert "> preserved_gt_inside_code" in linked
    assert "echo a > out.txt" in linked
    assert not linked.startswith("> ")


@pytest.mark.parametrize("runtime", ["claude", "codex", "kimi", "agy"])
def test_c61_four_runtimes_claude_codex_kimi_agy_unified_v4_delivery(runtime, tmp_path):
    source = "\n".join(
        ["1. **四平台共享 v4 分页验收**"]
        + [f"   - 平台 `{runtime}` 模块 {i}\n     - 深层验证细节 {i}：" + "验" * 80 for i in range(25)]
    )
    record = {
        "kind": "answer",
        "runtime": runtime,
        "session": f"{runtime}-sess",
        "anchor": "a",
        "text": source,
        "route": {"kind": "p2a"},
    }
    calls = []
    fail_part_2 = True

    async def card(text, route=None, purpose=None, fragment=None):
        calls.append((fragment["part"], fragment["fragment_id"], text))
        return None if fail_part_2 and fragment["part"] == 2 else f"om_{runtime}_{fragment['part']}"

    async def plain(*args, **kwargs):
        return None

    async def edit(*args, **kwargs):
        return True

    def make_state():
        return {
            "turn": None, "steps": [], "usage": {}, "seg_start": 0, "cur_mid": None,
            "flushed": 0, "last_flush": 0, "sent": set(), "picker_active": False,
            "pending_docs": [], "answer_delivery": outbox.load_answer_state(tmp_path, runtime),
        }

    def run_once():
        asyncio.run(outbox.drain_batch(
            [record], new_card=card, send_plain=plain, edit_card=edit, state=make_state(),
            coalesce_sec=0, clock=lambda: 100,
            persist_answer=lambda v: outbox.save_answer_state(tmp_path, runtime, v),
        ))

    with pytest.raises(outbox.RetrySend):
        run_once()
    failed_second = calls[-1]
    fail_part_2 = False
    calls.clear()
    with mock.patch.object(paginator, "split_structured", side_effect=AssertionError("must replay from manifest")):
        run_once()
    assert calls[0] == failed_second
    assert all(part != 1 for part, _, _ in calls)
    saved = next(iter(outbox.load_answer_state(tmp_path, runtime)["answers"].values()))
    assert saved["completed_at"]
    assert saved["split_policy"] == outbox.ANSWER_SPLIT_POLICY_STRUCTURED


def test_c62_all_four_card_paths_answer_progress_ask_proactive(tmp_path):
    nested = "\n".join(
        ["1. **全路径一致性测试**"]
        + [f"   - 二级 {i}\n     - 三级 {i}：" + "路" * 100 for i in range(25)]
    )
    ans_frags = assert_continuous(nested, budget=2790)
    assert len(ans_frags) >= 2

    prog_chunks = outbox._ans_chunks(nested, budget=2790)
    assert probe.probe_card_fragments(nested, prog_chunks, linkify_fn=linkify_card_markdown, hard_budget=2790) == []

    proactive_payloads = owner_card_guard.build_owner_card_payloads(
        nested,
        bot_name="bot-all",
        state_dir=tmp_path,
        enforce_text_lint=False,
        enforce_zero_seat_report=False,
    )
    assert len(proactive_payloads) >= 2
    for payload in proactive_payloads:
        assert probe.probe_single_card_payload(payload) == []


def test_c63_v4_manifest_freeze_and_tamper_rejection():
    source = "\n".join(
        ["1. **主项**"]
        + [f"   - 二级 {i}\n     - 三级 {i}：" + "冻" * 60 for i in range(15)]
    )
    frags = run_v4(source, budget=500)
    manifest = outbox._fragment_manifest(frags)
    opts = dict(
        render_target=500,
        hard_budget=500,
        split_policy=outbox.ANSWER_SPLIT_POLICY_STRUCTURED,
    )
    with mock.patch.object(paginator, "split_structured", side_effect=AssertionError("must not re-split")):
        assert outbox._answer_fragments_from_manifest(
            {"session": "stress", "anchor": "a"}, source, {"kind": "p2a"}, manifest, **opts
        ) == frags

    tampered = copy.deepcopy(manifest)
    tampered[1]["render_recipe"]["ancestors"][0][1] -= 3
    with pytest.raises(RuntimeError, match="manifest conflict"):
        outbox._answer_fragments_from_manifest(
            {"session": "stress", "anchor": "a"}, source, {"kind": "p2a"}, tampered, **opts
        )


def test_c64_neg_a2a_plain_and_legacy_v1_v2_v3_unchanged(tmp_path):
    plain_text = "普通纯文本行\n" * 600
    assert not paginator.needs_structured_pagination(plain_text, 2790, linkify_fn=linkify_card_markdown)

    standalone_table = "| A | B |\n|---|---|\n" + "| 1 | 2 |\n" * 200
    assert not paginator.needs_structured_pagination(standalone_table, 2790, linkify_fn=linkify_card_markdown)

    a2a_text = "\n".join(
        ["1. **A2A 群消息保持 v2 纯文本合同**"]
        + [f"   - 子项 {i}\n     - 深项 {i}：" + "群" * 60 for i in range(30)]
    )
    record = {
        "kind": "answer",
        "session": "s",
        "anchor": "a2a",
        "text": a2a_text,
        "route": {"kind": "a2a", "dest": "oc_group", "peer": "tb26-link16", "mid": "om_req"},
    }
    sent = []

    async def card(text, route=None, purpose=None, fragment=None):
        sent.append(fragment["split_policy"])
        return f"om_{fragment['part']}"

    async def noop(*args, **kwargs):
        return True

    state = {
        "turn": None, "steps": [], "usage": {}, "seg_start": 0, "cur_mid": None,
        "flushed": 0, "last_flush": 0, "sent": set(), "picker_active": False,
        "pending_docs": [], "answer_delivery": outbox.load_answer_state(tmp_path, "bot"),
    }
    asyncio.run(outbox.drain_batch(
        [record], new_card=card, edit_card=noop, send_plain=noop, state=state,
        coalesce_sec=0, clock=lambda: 100,
        persist_answer=lambda v: outbox.save_answer_state(tmp_path, "bot", v),
    ))
    assert set(sent) == {outbox.ANSWER_SPLIT_POLICY_GUARD10}


def test_c65_probe_100pct_recall_on_injected_defect_mutations():
    cases = [
        (
            "UNINTENDED_INDENTED_CODE",
            "1. 父项\n   - 子项\n     - 孙项内容",
            ["**回复 1/2**\n\n1. 父项\n   - 子项", "**回复 2/2**\n\n     - 孙项内容"],
        ),
        (
            "UNCLOSED_FENCE",
            "前文\n\n```python\nx = 1\ny = 2\n```",
            ["**回复 1/2**\n\n前文\n\n```python\nx = 1", "**回复 2/2**\n\ny = 2\n```"],
        ),
        (
            "FENCE_INVERSION",
            "```python\nx = 1\n```\n\n正常正文被吞进围栏",
            ["**回复 1/2**\n\n```python\nx = 1", "**回复 2/2**\n\n```\n\n正常正文被吞进围栏"],
        ),
        (
            "LIST_DEPTH_COLLAPSE",
            "1. 主项\n   - 二级要点甲",
            ["**回复 1/2**\n\n1. 主项", "**回复 2/2**\n\n   - 二级要点甲"],
        ),
        (
            "LIST_DEPTH_INVERSION",
            "1. 主项\n   - 二级父\n     - 三级子\n   - 二级兄",
            ["**回复 1/2**\n\n1. 主项\n   - 二级父", "**回复 2/2**\n\n- 三级子\n   - 二级兄"],
        ),
        (
            "BROKEN_TABLE_STRUCTURE",
            "| 列A | 列B |\n|---|---|\n| 甲 | 乙 |\n| 丙 | 丁 |",
            ["**回复 1/2**\n\n| 列A | 列B |\n|---|---|\n| 甲 | 乙 |", "**回复 2/2**\n\n| 丙 | 丁 |"],
        ),
        (
            "UNBALANCED_INLINE_SYNTAX",
            "这里有**完整的加粗文本**。",
            ["**回复 1/2**\n\n这里有**完整的", "**回复 2/2**\n\n加粗文本**。"],
        ),
        (
            "UNBALANCED_INLINE_SYNTAX",
            "这里有~~完整的删除线~~。",
            ["**回复 1/2**\n\n这里有~~完整的", "**回复 2/2**\n\n删除线~~。"],
        ),
        (
            "UNBALANCED_INLINE_SYNTAX",
            "这里有 `inline_code_span` 结束。",
            ["**回复 1/2**\n\n这里有 `inline_code", "**回复 2/2**\n\n_span` 结束。"],
        ),
        (
            "UNBALANCED_INLINE_SYNTAX",
            "通知 <at id=ou_123456></at> 验收。",
            ["**回复 1/2**\n\n通知 <at id=ou_123", "**回复 2/2**\n\n456></at> 验收。"],
        ),
        (
            "UNBALANCED_INLINE_SYNTAX",
            "见 [完整链接](https://example.com/a/b/c) 详情。",
            ["**回复 1/2**\n\n见 [完整链接](https://example.com/a", "**回复 2/2**\n\n/b/c) 详情。"],
        ),
        (
            "POST_LINKIFY_BUDGET_OVERFLOW",
            "https://example.com/" + ("a" * 200),
            ["https://example.com/" + ("a" * 200)],
        ),
        (
            "ORPHAN_HEADING",
            "前文\n\n## 孤儿标题\n\n正文",
            ["**回复 1/2**\n\n前文\n\n## 孤儿标题", "**回复 2/2**\n\n正文"],
        ),
        (
            "EMPTY_SHELL",
            "前文\n\n",
            ["**回复 1/2**\n\n前文", "**回复 2/2**\n\n   \n"],
        ),
    ]
    for expected_code, source, broken_parts in cases:
        hb = 250 if expected_code == "POST_LINKIFY_BUDGET_OVERFLOW" else 2800
        findings = probe.probe_card_fragments(
            source,
            broken_parts,
            linkify_fn=linkify_card_markdown,
            hard_budget=hb,
        )
        codes = {f["code"] for f in findings}
        assert expected_code in codes, f"missed {expected_code}; got {findings}"

    loss_findings = probe.probe_card_fragments(
        "完整原文ABC",
        [{"content": "完整原文AB", "rendered": "完整原文AB"}],
    )
    assert any(f["code"] == "SOURCE_CONSERVATION" for f in loss_findings)


def test_c66_probe_0pct_false_positive_on_valid_complex_cards():
    valid_docs = [
        "顶格 4 空格真代码块：\n\n    def f(x):\n        return x + 1\n",
        "数学公式 3 * 4 * 5 = 60 与 snake_case_var_name。",
        "比较运算 a < b > c 且 created_at <= 30d 且 score >= 21。",
        "普通管道符说明：选项 A | 选项 B | 选项 C。",
        "1. 一级\n   - 二级\n     - 三级\n       - 四级合法嵌套列表。",
        "日本語・한국어・Русский・Deutsch・中文・🚀👨‍👩‍👧‍👦 混排。",
        "括号集合：<tag> [arr] {obj} (fn) 《书》「引」【标】。",
        "```python\n# code comment\nx = [1, 2, 3]\n```\n\n~~~bash\necho ok\n~~~",
        "````markdown\n```python\nprint(1)\n```\n````",
        "有效表格：\n\n| 列1 | 列2 |\n|---|---:|\n| 值1 | 100% |",
        "提醒 <at id=ou_abc123></at> 查阅 [链接](https://example.com/ok)。",
        "转义字符：\\*星号\\*、\\`反引号\\`、\\~\\~波浪\\~\\~。",
    ]
    for doc in valid_docs:
        findings = probe.probe_card_fragments(
            doc,
            [{"content": doc, "rendered": doc}],
            linkify_fn=linkify_card_markdown,
        )
        assert findings == [], f"false positive on valid doc: {doc!r} -> {findings}"


def test_c67_budget_sweep_and_padding_shift_stress():
    sample = (
        "## 压测总览\n\n"
        "1. **嵌套列表段**\n"
        "   - 二级甲：数据 **98.5%**\n"
        "     - 三级甲：`code_a(1, 2)` 与 [外链](https://example.com/a)\n"
        "     - 三级乙：日本語・한국어・Русский・Deutsch\n"
        "   - 二级乙：https://example.com/bare/url/segment/12345\n\n"
        "```python\n"
        + "\n".join(f"row_{i} = {{'v': [{i}, '<tag>']}}" for i in range(15))
        + "\n```\n\n"
        "| 指标 | 数值 |\n|---|---:|\n"
        + "".join(f"| 项 {i} | {i * 10}% |\n" for i in range(10))
    )
    for budget in (320, 480, 750, 1400, 2790):
        assert_continuous(sample, budget=budget)
    for shift in range(0, 80, 8):
        assert_continuous(("补" * shift) + "\n\n" + sample, budget=520)


def test_c68_seeded_multilingual_extreme_fuzz_150_docs():
    rng = random.Random(20261224)
    snippets = [
        "中文深层剖析与因果链验证（命中 15/15，100.0%，$1,299.50，+6.14 分）",
        "English nested bullet with `inline_code(x, y)` and **bold [link](https://example.com/a)**",
        "日本語のテスト：複雑なネスト構造と「括弧」・全角数字１２３・絵文字🚀👨‍👩‍👧‍👦",
        "한국어 테스트: 다단계 들여쓰기 목록과 코드 블록 안정성 검증 (99.9%)",
        "Русский текст: проверка многоуровневых списков, чисел 1 234,56 и скобок <tag> [arr] {obj}",
        "Deutsch: Überprüfung der Formatkontinuität mit Umlauten äöüß und Sonderzeichen §€",
        "Symbols: <alpha> [beta] {gamma} (delta) a < b && c > d; 3 * 4 * 5 = 60; foo_bar_baz",
        "URLs: https://open.feishu.cn/document/feishu-cards/card-components/content-components/rich-text?a=1&b=2",
        "Local: [SPEC-210](file:///D:/repo/docs/SPEC-210-outbound-delivery.md)",
    ]

    def build_doc() -> str:
        blocks = []
        for b in range(rng.randint(4, 12)):
            kind = rng.choice([
                "nested_list", "ordered_list", "fence_bt3", "fence_bt4", "fence_tilde",
                "list_with_fence", "table", "list_with_table", "heading_prose",
                "blockquote", "long_unbroken", "url_burst", "true_indented_code", "mixed_brackets",
            ])
            if kind == "nested_list":
                blocks.append(f"{b + 1}. **{rng.choice(snippets)}**")
                for _ in range(rng.randint(2, 4)):
                    blocks.append(f"   - {rng.choice(snippets)}")
                    for _ in range(rng.randint(1, 3)):
                        blocks.append(f"     - {rng.choice(snippets)}")
                        if rng.random() < 0.35:
                            blocks.append(f"       - {rng.choice(snippets)}")
            elif kind == "ordered_list":
                start_n = rng.choice([1, 10, 99])
                for i in range(rng.randint(3, 8)):
                    blocks.append(f"{start_n + i}. {rng.choice(snippets)}")
                    if rng.random() < 0.5:
                        pad = " " * (len(str(start_n + i)) + 2)
                        blocks.append(f"{pad}- {rng.choice(snippets)}")
            elif kind == "fence_bt3":
                lang = rng.choice(["python", "json", "bash", "text", ""])
                body = "\n".join(f"line_{k} = {rng.choice(snippets)}" for k in range(rng.randint(3, 20)))
                blocks.append(f"```{lang}\n{body}\n```")
            elif kind == "fence_bt4":
                body = "```python\nprint('nested')\n```\n" * rng.randint(2, 8)
                blocks.append(f"````markdown\n{body}````")
            elif kind == "fence_tilde":
                body = "\n".join(f"echo 'row {k} | a | b | https://example.com/{k}'" for k in range(rng.randint(3, 15)))
                blocks.append(f"~~~bash\n{body}\n~~~")
            elif kind == "list_with_fence":
                code_lines = "\n".join(f"     code_{k} = {{'k': [{k}, '<tag>']}}" for k in range(rng.randint(3, 15)))
                blocks.append(f"1. **带代码列表 {b}**\n   - 步骤：\n     ```python\n{code_lines}\n     ```\n   - 后续")
            elif kind == "table":
                rows_t = ["| 项目 | 指标 | 说明 |", "|---|---:|---|"]
                for k in range(rng.randint(2, 12)):
                    rows_t.append(f"| Item {k} | {k * 1.5:.1f}% | {rng.choice(snippets[:6])} |")
                blocks.append("\n".join(rows_t))
            elif kind == "list_with_table":
                rows_t = ["  | 列A | 列B |", "  |---|---|"]
                for k in range(rng.randint(2, 10)):
                    rows_t.append(f"  | 值{k} | {rng.choice(snippets[:4])} |")
                blocks.append(f"- 列表内嵌表 {b}\n" + "\n".join(rows_t))
            elif kind == "heading_prose":
                lvl = "#" * rng.randint(1, 4)
                blocks.append(f"{lvl} 章节 {b}：{rng.choice(snippets[:4])}\n\n{rng.choice(snippets)}。")
            elif kind == "blockquote":
                blocks.append("\n".join(f"> {rng.choice(snippets)}" for _ in range(rng.randint(2, 5))))
            elif kind == "long_unbroken":
                unit = "无换行多语段 **bold** `code` 日本語 한국어 Русский Deutsch 98.76%。"
                blocks.append(unit * rng.randint(8, 22))
            elif kind == "url_burst":
                blocks.append("\n".join(
                    f"- 链接 {k}: https://example.com/path/{b}/{k}/item?token=abc{k}"
                    for k in range(rng.randint(5, 16))
                ))
            elif kind == "true_indented_code":
                blocks.append("\n".join(f"    raw_code_{k} = [1, 2, 3]" for k in range(rng.randint(2, 6))))
            elif kind == "mixed_brackets":
                blocks.append("- 括号：`arr[0] = {k: (1, 2)}` · **<alpha> [beta] {gamma}** · ~~del~~ · `a < b > c`")
        return "\n\n".join(blocks)

    budgets = (320, 600, 1200, 2790)
    for i in range(150):
        doc = build_doc()
        assert_continuous(doc, budget=budgets[i % len(budgets)])
