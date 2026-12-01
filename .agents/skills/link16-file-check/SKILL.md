---
name: link16-file-check
description: 修改文件文字、功能编号、表格或章节引用后做正式检查，核验可见正文、变更记录与对应在线原章。
---

交付前对每份改过文字、编号或交付代码的 Markdown、HTML、Mockup、PRD、TXT 或代码文件（`.py`/`.js`/`.ts`/`.css`/`.sh`/`.ps1`）运行本技能目录下的 `python check.py <原文件>`。它调用已安装的共享文字检查器、全文件禁注释检查器（`file_annotation_lint.py`），并查找所属项目的 `scripts/verification/<文件名去掉后缀>.json`。其他文件格式沿用项目已登记的原生检查命令。

有章节合同时，写稿阶段用 `--local-only` 核全组编号、行锚点、交叉引用及浏览器渲染。已发布的版本加 `--online <本次原文回读目录>`，逐格核对实际在线章。可用 `--contract <合同.json>` 检验作者旧版或反例，用 `--baseline <已签文件>` 区分原有且内容相同的缺图注。退出码 0 表示指定范围通过，1 表示有内容差异，2 表示缺少输入或执行失败。

文件编号改动还须运行该仓库适用的结构检查。新编号须与变更记录、真实链接及目标一致。本检查器在文件验收时自动拦截任何位置的人工注释与解释性废话（表格 `TABLE.CELL_ANNOTATION`、正文 `FILE.ANNOTATION`、源码注释 `FILE.HTML_COMMENT`、代码注释 `CODE.COMMENT`；仅放行机器必需头与治理标记，绝不拦截对话回复里的正常解释）；若 HTML 包含 SOP-153 评审改动标注（`.review-banner` / `.cell-diff` 等），同步联动 `table_review_lint.py` 样式核验。需要强制要求评审样式或校验对话逐条对照单时，使用共享技能 `link16-table-review`。报告实际检查的文件与范围，将缺失的在线回读交回原单。
