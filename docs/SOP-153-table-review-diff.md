---
doc_type: SOP
doc_id: SOP-153
title: 表格与 PRD 评审改动标注样式、对话对照与形式化校验规范
status: active
url: ""
purpose: 规定 PRD 及表格类 HTML 文档在待审改稿阶段的原位高亮标注样式、对话分模块逐条点对点确认格式、多轮清理闭环，以及轻量级 Formal Verification 检查关口。
owns:
  - HTML 表格评审改动标注样式（顶部锚点索引、同格上旧下新暖黄高亮、绿增、红删）
  - 对话框分模块逐条点对点确认样式（改动定位、旧→新或增删内容、可追溯依据、待拍板单列）
  - 触发范围、多轮迭代闭环清理与 table_review_lint.py 强制校验流程
does_not_own:
  - 飞书在线文档写入与评论保护机制（见 ARCH-130、SOP-140）
  - 文档前缀分类与通用 front matter 规则（见 SPEC-010）
  - 通用文字表达与数值格式校验（见 feishu/text_lint.py、link16-file-check）
read_when:
  - 修改 PRD、硬件规格书、设备状态总表、Roadmap、验收表等慎重表格文档并提交评审
  - 主人明确要求任意文档「用这种样式」做评审改动标注与逐条对照
  - 需要把已拍板的一轮评审标注清理回干净定稿
last_reviewed: 2026-12-03
related:
  - SOP-150
  - SPEC-010
---

# SOP-153 · 表格与 PRD 评审改动标注与对照流程

> **核心体验目标**：让审阅者**左屏看 HTML**（一眼扫见哪几行改了、同格内原话是什么、新话标黄是什么、增绿删红清清楚楚），**右屏核对话**（按模块逐条点对点看「改了哪、旧→新、依据是什么、哪几项待拍板」），绝不在未确认前做静默裸改。

## 1. 适用范围与触发边界

1. **默认启用对象（慎重文档）**：所有需要评审确认的 PRD、规格书、设备状态总表、Roadmap、验收表等表格类 HTML 文档（例如各产品线的 `PRD-110`、`PRD-120`、`PRD-124`、`PRD-150`、`PRD-200`、`PRD-210` 及同类汇总总表）。
2. **泛化硬触发**：哪怕目标文件不是 PRD 或不属于上述编号，**只要主人点名「用这种样式 / 按 PRD-124 评审样式 / 同格标黄对照」**，智能体必须自动启用本 SOP、套用下述样式并运行 `table_review_lint.py --require` 校验。
3. **不需要启用的场景**：纯代码文件、一次性草稿、尚未形成基准的全新首版白纸稿（无“旧文”可比），以及已获主人拍板确认后清理高亮的干净定稿。

## 2. HTML 表格评审改动样式合同

在**原 HTML 文件的原位置**标注改动（不另建新页替代原文档），保留以下四项结构：

1. **顶部变动索引横幅（`section.review-banner`）**：
   - 置于主标题下方、正文表格之前，写明本轮标注日期、待确认状态与改动依据（如会议逐字稿日期、验收表版本、拍板原话）。
   - 包含三色图例 `.diff-legend`（修改格暖黄、新增行柔绿、删减行柔红加删除线）。
   - 用无序列表列出本轮变动项，每条必须以 `<a href="#唯一正文id">` 跳到正文对应功能格、行或章节锚点，禁止死链或重号。
2. **修改类（同单元格上旧下新，暖黄高亮）**：
   - 整格改动给 `<td>` 加 `class="cell-diff"`；同一格里仅局部段落变动时用 `<div class="diff-inline-box">` 包裹。
   - 内部必须**同时保留**非空 `.diff-old`（带 `<span class="diff-tag">原</span>` + 原文，淡灰底 `#f7f8fa`）与非空 `.diff-new`（带 `<span class="diff-tag">新</span>` + 新文，暖黄高亮底 `#fff3c4` + 左侧 `#c97a00` 竖条 + 顶部虚线分隔）。
   - **禁止静默裸改**：不得删掉 `.diff-old` 只留新文，也不得在顶部索引列出某条改动而正文对应行没有任何高亮标注。
3. **新增类（整行柔绿高亮）**：
   - 新增行使用 `<tr class="diff-row-add">`（柔绿底 `#e6f7ec` + 首格左侧 `#1f8a4c` 竖条），格内加 `<span class="diff-badge-add">新增</span>` 及完整新增正文。
4. **删减类（整行柔红高亮 + 删除线 + 原因）**：
   - 删减/去重/延后行使用 `<tr class="diff-row-del">`（柔红底 `#ffecec` + 首格左侧 `#d93025` 竖条），格内必须保留 `<span class="diff-badge-del">删减</span>`、带删除线的被删原文 `<span class="diff-del-text">...</span>` 以及说明去向或理由的 `<span class="diff-del-note">...</span>`（合并去重时附去向 `#anchor`）。
5. **全文件禁写注释与解释性废话，对话允许解释（2026-12-01 15:33 主人定稿）**：
   - **文件红线（覆盖代码、HTML、Markdown、Mockup、PRD 等所有文件的正文与表格）**：文件里任何地方都不写人工注释和解释性废话，只保留规格、数值、动作、触发条件与机器必需头（如 shebang、`# -*- coding`、front matter、治理标记 `<!-- link16-entry-document -->`、`noqa`/`@ts-` 指令）。主人在对话中讲的背景解释和原因说明是讲给智能体听的，绝不能记录进文件。
   - 严禁在文件表格非备注格或正文中塞入前缀型解释（如 `曲面说明：`、`注：`、`备注：`、`附注：`、`名词解释：`）、括号型图纸出处／公式推算／科普旁白（如 `（图纸真值仅含对角线视场角）`、`（2D 图纸未列，取供应商三维图）`、`（按 16:9 几何公式推算…）`）或非机器必需的源码注释（HTML `<!-- ... -->`、代码 `#` / `//` / `/* */`）。
   - **合法放行边界**：合法工程容差、尺寸、码率与短限定词（如 `（±5%）`、`（3840×2160）`、`（默认）`、`（推算）`、`（水平/垂直）`、`（见5.1.4）`）、明确表头为备注／依据／说明／变更摘要的独立列，以及评审标注格里的 `.diff-old` 与 `<del>` 旧文均正常放行；`.diff-new` 与 `<mark>` 新文触发必拦截。
   - **对话框允许正常解释**：主人有时会要求智能体在对话里解释，对话框回复（`text_lint.py` 对话模式、`Stop` 钩子、`bridge_outbox`）不触发文件禁注释规则，不误拦正常解释；需要解释或待确认的内容一律留在对话或飞书评论。

### 最小可复用 CSS 片段

```css
.review-banner{margin:16px 0 22px;padding:14px 18px;background:#fffbf0;border:1px solid #ecd48a;border-left:4px solid #c97a00;border-radius:6px}
.diff-legend{display:flex;flex-wrap:wrap;gap:10px 18px;margin:8px 0 10px;font-size:12px}
.diff-chip{display:inline-flex;align-items:center;gap:6px}
.diff-swatch{display:inline-block;width:14px;height:14px;border-radius:3px;border:1px solid #d0d3d8}
.diff-swatch.mod{background:#fff3c4;border-color:#c97a00}
.diff-swatch.add{background:#e6f7ec;border-color:#1f8a4c}
.diff-swatch.del{background:#ffecec;border-color:#d93025}
td.cell-diff{padding:0!important}
.diff-old{padding:9px 14px;background:#f7f8fa;color:#646a73;font-size:13px}
.diff-new{padding:10px 14px;background:#fff3c4;color:#2b2100;border-top:1px dashed #d6a43a;box-shadow:inset 3px 0 #c97a00}
.diff-inline-box{margin:6px 0;border:1px solid #e2c97e;border-radius:4px;overflow:hidden}
.diff-tag{display:inline-block;font-size:11px;font-weight:700;padding:1px 5px;border-radius:3px;margin-right:6px}
.diff-old .diff-tag{background:#e5e8ed;color:#57606a}
.diff-new .diff-tag{background:#f3c64f;color:#3d2b00}
tr.diff-row-add>td{background:#e6f7ec!important;color:#143d24}
tr.diff-row-add>td:first-child{box-shadow:inset 3px 0 #1f8a4c}
.diff-badge-add{display:inline-block;font-size:11px;font-weight:700;padding:1px 5px;border-radius:3px;background:#1f8a4c;color:#fff;margin-right:6px}
tr.diff-row-del>td{background:#ffecec!important;color:#6e2420}
tr.diff-row-del>td:first-child{box-shadow:inset 3px 0 #d93025}
.diff-del-text{text-decoration:line-through;text-decoration-thickness:1.5px}
.diff-del-note{display:block;margin-top:4px;font-size:12px;color:#9e2a23;text-decoration:none}
.diff-badge-del{display:inline-block;font-size:11px;font-weight:700;padding:1px 5px;border-radius:3px;background:#d93025;color:#fff;margin-right:6px}
```

## 3. 对话框分模块逐条点对点确认样式

交付评审标注稿时，对话回复（含私聊或群内交付）必须同步给出**逐条对照单**，与 HTML 变动项一一对应：

1. **分模块/章节组织 + 全局有序连续编号**：大文档可按模块拆多条卡片续编（如 `（2/5 · 第 5 章 录制与存储 #8–#15）`），编号连续不重号。
2. **每条固定包含三要素**：
   - **变动类型与定位**：如 `1. **【修改｜7.1.1 推流规格与带宽】**` 或 `36. **【修改｜02-R34 · 5.1.1 副摄代理（D＋E）】**`；
   - **具体改动内容**：
     - 修改项写清 `旧：...` 与 `新：...`（多列可写 `D旧：...` / `D新：...`，或用 `原内容 → 新内容`）；原格空白首次补写时注明 `原为空` / `新增`；
     - 新增项写清 `新：...`（或 `新增：...`）与归属位置；
     - 删减/延后/合并项写清 `原文：...` 与去向/原因；
   - **明确依据**：以 `依据：...`（或 `原因与依据：...`）写清来源（会议日期与逐字稿时间段、纪要、原表批注、关联文档或主人拍板原话），禁止无依据改动。
3. **待拍板未决项显式标出**：存在分歧、缺参数或需主人二选一的条目，在标题加 `待拍板` 标签或在文末单列「待拍板事项」，不把未决假设写成已定规格。
4. **序号项与要点必须逐条换行（2026-12-01 主人拍板）**：凡有序号或并列要点的汇报、对照单与说明（包括单条修改/新增内的多条子规格），**每个序号项必须单独换行**（拆成二级列表或独立段落），**严禁在同一段落或单个列表项内用 `①②③`、`(1)(2)`、`1) 2)`、`1. 2.` 连写堆成大段**。`table_review_lint.py chat` 默认联动 `text_lint.py` 的 `LIST.INLINE` 规则拦截此类堆叠；交付前建议加 `--with-text-lint` 一并跑齐全部文字硬规则。

## 4. 多轮会议增量修改与定稿清理闭环

1. **同一轮待审追加修改**：若主人尚未拍板整轮评审稿，又提出补充修改意见，继续在同一份 `.review-banner` 中增量补充/更新对应改动格，始终保持「未确认基准（原）→ 最新建议（新）」。
2. **拍板确认后清理高亮并沉淀变更记录**：当主人明确拍板确认本轮改动并完成线上/正式版同步后：
   - 移除本轮已确认的 `.review-banner`；
   - 修改格（`.cell-diff` / `.diff-inline-box`）去掉 `.diff-old` 与 `.diff-tag`，只保留干净的 `.diff-new` 正文；
   - 新增行（`tr.diff-row-add`）去掉绿底类与 `.diff-badge-add`，转为普通正文行；
   - 删减行（`tr.diff-row-del`）从正文表移除；
   - 将本轮已确认改动摘要记入 `<section id="changes-YYYYMMDD">变更记录</section>`。
   - 清理完毕、同步线上前必须运行 `python feishu/table_review_lint.py clean-check <path/to/final.html>`（退出码 `0`）确认零残留横幅、`.diff-*` 节点与暖黄高亮样式。
3. **下一轮会议重新起标**：新一轮评审只标新一轮改动，严禁保留多份旧 `.review-banner` 或把多轮 `.cell-diff`/`.diff-inline-box` 嵌套叠加在同一单元格里。

## 5. Formal Verification / Lint 必跑关口

修改完评审标注 HTML 与对话对照草稿后、发给主人前，必须依次运行轻量级形式化检查（由 `feishu/table_review_lint.py` 提供，全四平台经共享技能 `link16-table-review` 调用）：

```powershell
# 1. 校验 HTML 评审标注样式（含唯一横幅、防嵌套、双向索引覆盖、--baseline 静默裸改比对与禁注释）
python feishu/table_review_lint.py html <path/to/review.html> --require [--baseline <old.html|HEAD>]

# 2. 拍板清黄后刷线上前洁净门禁（拦截任何残留横幅、.diff-* 节点、<mark> 或暖黄高亮样式）
python feishu/table_review_lint.py clean-check <path/to/final.html>

# 3. 统一扫描任意交付文件（代码 / HTML / Mockup / PRD / Markdown）禁注释与解释语
python feishu/file_annotation_lint.py <path/to/file>

# 4. 单独扫描 HTML 或 Markdown 规格表格单元格（TABLE.CELL_ANNOTATION）
python feishu/table_review_lint.py cells <path/to/spec.html|spec.md>

# 5. 校验对话逐条对照单（自动识别混合汇报「改动对照」分区，或传 --section <标题关键词>；绝不误拦对话正常解释）
python feishu/table_review_lint.py chat <path/to/reply_draft.md> [--section 改动对照] --with-text-lint

# 6. 常规文件验收（自动联动全文件禁注释：代码/HTML/Markdown/Mockup/PRD；含评审标注时同步联动 SOP-153）
python .agents/skills/link16-file-check/check.py <path/to/file> [--local-only]
```

- 退出码 `0` 表示机械样式检查通过；退出码 `1` 表示存在硬违规（`issues` 逐条列出位置与原因），必须修完重验再交付。
- 命令行输出与 `--json` 均自报 `covers`（校验范围）、`caught`（可拦住的反例）与 `judge`（机械验证边界，不替代作者对业务事实与会议依据的复核）。

## 6. 四平台分发与核验

本规范的共享技能位于 `.agents/skills/link16-table-review/`，已纳入 `feishu/profile_bootstrap.py` 的 `MANAGED_SKILL_SOURCES`；任意机器拉取最新 `link16-agent-infra` 后运行 `python feishu/profile_bootstrap.py --apply`，即可同步至 Claude Code、Codex、Kimi Code 与 Antigravity CLI 全部四平台。
