---
name: link16-table-review
description: Link16 表格与 PRD 评审改动标注规范（SOP-153）及轻量级 Formal Verification Lint（跨 Claude / Codex / Kimi / AGY 四平台通用）。凡涉及修改 PRD（含 PRD-110/120/124/150/200/210 等慎重规格文档）、设备状态总表、Roadmap、验收表等表格类 HTML 评审稿，或主人对任意文档说「用这种样式」「评审标注稿」「同格高亮」「标黄」「上旧下新」「表格改动对照」「逐条点对点对照」时触发。要求在 HTML 同单元格保留原文并暖黄高亮新文、顶部附带锚点变动索引，在对话按模块逐条列出定位＋旧→新＋依据，并必跑 check.py 验证通过后再交付。
---

# Link16 Table Review — 表格/PRD 评审改动标注与校验（SOP-153）

完整规范见 Link16 仓库 `docs/SOP-153-table-review-diff.md`，检查器位于 `feishu/table_review_lint.py`（本目录 `check.py` 可跨仓便携调用）。

## 1. 交付前必做四步

1. **HTML 原位标注（严禁静默裸改）**：
   - 在顶部保留**唯一** `<section id="changes-YYYYMMDD" class="review-banner">`：写明日期/依据、三色图例 `.diff-legend` 及指向正文唯一 `id` 的 `<a href="#anchor">` 变动清单（禁止残留多份旧 `.review-banner`；正文所有改动标注须被顶部索引双向覆盖，禁止嵌套 `.cell-diff`/`.diff-inline-box`）。
   - **修改格**：`td.cell-diff`（或格内局部 `.diff-inline-box`）内同时放 `.diff-old`（`<span class="diff-tag">原</span>` + 原文）与 `.diff-new`（`<span class="diff-tag">新</span>` + 新文，暖黄高亮 `background:#fff3c4` + 左侧 `#c97a00` 竖条）。
   - **新增行**：`tr.diff-row-add`（绿底 `#e6f7ec` + `.diff-badge-add`）。
   - **删减行**：`tr.diff-row-del`（红底 `#ffecec` + `.diff-badge-del` + `.diff-del-text` 删除线原文 + `.diff-del-note` 原因/去向）。
   - **全文件禁写注释与解释语（对话允许解释）**：文件任何地方（代码、HTML、Markdown、Mockup、PRD 的正文、表格与源码注释）都禁止塞入人工注释和解释性废话（如「XX说明：」「注：」「备注：」或括号型图纸出处／公式推算／科普旁白）；主人在对话里讲的背景解释是给智能体听的，绝不记进文件，解释与待确认事项一律留在对话或飞书评论（由 `TABLE.CELL_ANNOTATION` / `FILE.ANNOTATION` / `FILE.HTML_COMMENT` / `CODE.COMMENT` 在文件验收时机械拦截；对话回复允许正常解释）。
   - 标准 CSS 片段直接复用 `docs/SOP-153-table-review-diff.md` §2。
2. **对话分模块逐条点对点对照**：
   - 按模块/章节分组、全局连续编号（`1. **【修改｜章节/行号 名称】**`），每条写清「旧→新（或新增正文 / 删减原文）」与「依据：会议逐字稿/纪要/文档/拍板原话」，待拍板项显式标出。
   - **序号逐条换行**：凡有序号或并列要点，每个序号项必须单独换行（二级列表或独立段落），禁止在同一段落或单个 bullet 内用 `①②③`、`(1)(2)`、`1) 2)`、`1. 2.` 连写堆成大段（`check.py chat` 默认联动 `LIST.INLINE` 拦截）。
3. **运行 Formal Verification Lint（未过禁交）**：
   ```powershell
   # 校验本地评审标注 HTML（含唯一横幅、防嵌套、双向索引覆盖、可选 --baseline 基线静默裸改比对与禁注释）
   python <skill-dir>/check.py html <path/to/review.html> --require [--baseline <old.html|HEAD>]

   # 拍板清黄后刷线上前洁净门禁（拦截任何残留横幅、.diff-* 节点、<mark> 或暖黄高亮样式）
   python <skill-dir>/check.py clean-check <path/to/final.html>

   # 单独扫描任意 HTML 或 Markdown 规格表格单元格是否混入注释/解释语
   python <skill-dir>/check.py cells <path/to/spec.html|spec.md>

   # 校验对话逐条对照单（自动识别混合汇报「改动对照」分区，或传 --section <标题关键词>；加 --with-text-lint 跑齐全部文字规则）
   python <skill-dir>/check.py chat <path/to/reply_draft.md> [--section 改动对照] --with-text-lint
   ```
   （在 Link16 仓库内也可直接运行 `python feishu/table_review_lint.py ...`；退出码 `0` 才可交付。）
4. **拍板后闭环清理**：主人确认后按 `SOP-153 §4` 清理本轮黄/绿/红标注与 `.review-banner` 恢复干净定稿，将历史摘要沉入 `<section id="changes-YYYYMMDD">变更记录</section>`，**同步线上前必跑 `check.py clean-check` 通过（退出码 `0`）**。
