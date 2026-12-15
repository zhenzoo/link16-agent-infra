---
doc_type: SOP
doc_id: SOP-150
title: Link16 Proactive Agent 24h 主动闭环标准流程
status: active
url: ""
purpose: 沉淀可跨机器、跨智能体平台复用的 Proactive 主动监测、预览验收与本人身份执行闭环，先验权再巡检，杜绝未经确认外发与信息噪音。
owns:
  - Proactive 5+1 能力权限预检闸门与补齐顺序
  - 24h 后台定时巡检与去噪过滤标准
  - 本地原貌预览工作台 HTML 验收合同（先看效果，再执行写入/发送）
  - 本人身份网页外发 + OpenAPI 回读验真闭环
does_not_own:
  - 飞书应用首次注册与企业免审预填（见 SOP-120）
  - 文档正文与带评论改稿底层规则（见 SOP-140）
  - 定时任务守护进程内部实现（见 ARCH-150）
read_when:
  - 在任何电脑上为某只 Link16 智能体开启 24h Proactive 主动模式
  - 定时任务触发 Proactive 巡检与工作台刷新
  - 主人确认工作台中的表格拟填项或待发草稿，准备执行落表或以主人身份外发
last_reviewed: 2026-12-07
---

# SOP-150 · Link16 Proactive Agent 24h 主动闭环

> 本流程由四种受支持的平台共用。判断优先级、原话交接及完工汇报先读[跨仓分派 TASTE](TASTE-010-proactive-dispatch.md)，巡检使用[可移植任务模板](../feishu/tasks/proactive-loop.yaml)。

---

## 0. 按业务选择来源与执行通道

| # | 能力 | 可用入口与本机核验要求 |
|---|---|---|---|
| 1 | 私聊、定向群消息与附件 | 使用当前主号已授权的消息读取入口，按实际资源回读。 |
| 2 | 知识库、表格、文档及妙记 | 云文档沿 `feishu/docio_cli.py read` 确认身份与可读范围，结合已授权的会议产物核实责任。 |
| 3 | 文档、表格、任务及应用 | 各用已登记的原生入口。写入与发布按实际权限、原有读者和同一版本验收。 |
| 4 | 原生审批 | 按本租户实际开放的定义、实例和任务权限逐项验证；准备材料与正式提交分开。 |
| 5 | 以本人身份发消息 | 有可用的本人发送工具才启用此项；先核收件人和授权正文，发后回读。 |
| 6 | 表情回复 | 本人授权且应用实际具备 reactions 写权限时启用。 |
| 7 | 假勤、邮箱、OKR | 按本机已安装组件及本人网页会话核验，终端可用不代表业务页已读通。 |

---

## 1. 用业务主号核身份和可用入口

本人提出项目事项或要求闭环，主号按业务查原单并派给原作者。原作者读原件、制作成品、自验，回填自己的工作台行与项目进度。有实际节点就按真实日期补项目日轴；涉及对接人就核实名、联系结果或待办动作。换机后仍由同一作者续办，主号核双端签回和同版预览后向本人汇报。独立复核者只读原件。

**会话控制。** 0 号位的跨机与本机会话控制名单统一登记在跨机同步名册 `~/.claude-personal/link16/agent-registry.json` 的 `session_controls` 中（不依赖 Windows `HKLM` 注册表）。每条绑定一个 0 号位应用（`bot` + `app_id`）、协作群（`chat_id`）及受管机器列表（`machines`，省略或 `*` 表示同群全部机器）。接收桥逐条向飞书服务端回查原消息，核对发件应用、群、目标、原文和发送时间，对受管机器全部执行者放行 `/account`（只读查账号与切号 `/account <本机已登记账号>`）、`/screen`、`/close`、`/new`、`/stop`、`/clear`、`/handoff [profile]`。角色随名册长期生效，新注册执行者自动继承接收规则；修改或撤销后重启对应机器飞书桥即生效。

**0 号位防自做硬约束（2026-11-30 主人拍板，覆盖四平台）。** 凡登记在 `session_controls` 的 0 号位总控（当前为 `tb26-baseball`、`tx26-3d-model`），职责严格限定为分派、转发、催办、验收汇总与工作台串行发布；**严禁亲自调研、查仓库代码、查历史会话占用上下文、改业务文件或执行业务脚本**。该规则由 `feishu/zero_seat_guard.py` 与四平台统一 `PreToolUse` 钩子 `feishu/hooks/bridge_zero_seat_pretool.py`（Claude Code、Codex、Kimi Code、Antigravity CLI 共用）机械拦截并落盘审计（`feishu/_state/zero-seat-audit-<bot>.jsonl`）：
- **允许的协调工具与路径**：`session_work.py`、`send_feishu_msg.py`、`send_feishu_media.py`、`send_feishu_file.py`、`bot_control.py`、`bridge_history.py`、`proactive_*.py`、`refresh-board.py`、`text_lint.py`、`open_local.py`、`agent_profile_cli.py platforms`，以及读写 `PLAN-890*`、`scratch/` 临时转交稿与自有 `feishu/_state/proactive/<bot>/` 状态（读取额外放行自有 `bridge-inbox-<bot>-*.txt`、自有收件箱附件目录 `feishu/_state/inbox/<bot>/` 与 Link16 规范入口）。
- **拦截动作**：联网搜索、代码检索（`Grep`/`Glob`）、读取业务仓代码或他人历史、写业务代码/文档、执行非白名单脚本或串联命令（如 `&& git log`、`python -c`）。非 0 号位与非托管终端自动放行。

**A2A 防漏收三层硬保护（2026-11-30，覆盖四平台）。** 为根治 0 号位派单静默消失或收不到执行者结论，由 `feishu/a2a_delivery_guard.py` 串联入站、巡检与出站三道机械闸门：
- **注入失败即时回源**：执行者桥收到带请求 `mid` 的 A2A 派单后在 `bridge-a2a-pending-<bot>.json` 登记；若粘贴/注入抛不可重试异常，桥立刻自动带真实 `<at>` 与 `reply_to=<mid>` 回传失败回执给请求方。
- **开跑超时与退回空框自动告警**：`bridge_doctor` 每 30 秒核对未结 A2A 请求；若执行者非 `active` 且终端出现致命报错（如 `agy` 冷启 `Eligibility check failed: EOF`、认证或流断连）或超 60 秒零 outbox 活动并退回空提示符，桥自动幂等发回一次 `@peer` 异常回执，不再让 0 号位死等。
- **回源 `@` 与群发强校验**：`send_feishu_msg.py` 拒绝向已登记协作群发无 `@` 纯文本，也拒绝正文出现字面 `@<已登记bot>` 却未附带真实 `<at>` 标签的死提醒；续跑孤立终答缺路由时自动回绑唯一未结 A2A 原单。

**双机群聊 A2A 防回环与 `[NO_REPLY]` 静默结单（2026-12-01，覆盖四平台）。** 群聊收到其他 bot 发来的无 `[飞书_from_X_to_Y]` 交互卡片时，桥按飞书发件身份识别 `is_bot` 并在信封写入 `bot=1`（卡片加 `bot_card=1`），不再误标为真人 `p2a-ext`。全链路由 `feishu/a2a_anti_loop.py` 提供三层保护并落盘审计（`feishu/_state/bridge-a2a-antiloop-audit-<bot>.jsonl`）：
- **显式静默结单**：智能体在 `a2a` / `p2a-ext` 群回合消化完回执且无需回群时，最终只输出 `[NO_REPLY]`（或 `NO_REPLY`、单行 `[NO_REPLY]（简短原因）`）。Claude Code、Codex（Stop 与 app-server）、Kimi Code、Antigravity CLI 四平台钩子/观察器与 `bridge_outbox.py` / `feishu_bridge.py` 均直接静默结单、推进游标并清空活动路由，不发群卡片也不附 `@`；主人私聊 `p2a` 绝不静默，包含正文的普通回复也不误拦。
- **bot↔bot 互回熔断**：桥侧针对同群同一 bot 对拦截纯礼貌/停止回执短句、10 分钟内重复正文、交互卡片连续互回超 2 次及 5 分钟内非派单短突发超 4 次，同时豁免 0 号位认证控制命令回执、全部真人 `p2a-ext`、主人 `p2a` 与正常多步派单，群内真人发言即重置计数。
- **Stop 文本检查防死锁**：`feishu/agy_events.py` 与 `feishu/hooks/bridge_agy_hook.py` 只提取并检查当前回合最新一段可改写的无工具最终回复，不再拼接前序不可变历史段落导致 `PROSE.REPEAT` 死锁，并对同一回合同一错误签名的 `text-lint` 阻断设置 2 次上限。

**Antigravity 瞬时故障自动原位续跑、防死锁与 0 号位兜底纪律（2026-12-01 拍板，2026-12-02 补齐中段 404 与评分条防死锁）。** Antigravity CLI（`agy`）出现上游瞬时抖动（`There was a network issue connecting to the server`、`TLS handshake timeout`、`streamGenerateContent` `EOF`/`502`–`504`，或**已建立会话的中段瞬时 `404 NOT_FOUND: Requested entity was not found`**）时，会话上下文仍完整保留：
- **底层有界自动续跑**：`feishu/agy_events.py` 先拦截不可重试硬错误（OAuth 过期、资格校验 `Eligibility check failed`、`401`/`403`、额度耗尽/`429`、地域 `400 FAILED_PRECONDITION`、首调 404、显式 `model not found`、策略或上下文超限、进程崩溃）。对瞬时网络抖动按 5 秒、15 秒退避最多原位续跑 2 次；对已产生过成功回复的会话中段瞬时 `Requested entity was not found`（404）按 5 秒退避最多原位续跑 1 次，失败即停并报出。所有切换写入 `feishu/_state/bridge-agy-net-retry-audit-<bot>.jsonl`，人工 `/stop`、`/close`、`/new`、`/clear`、`/account` 或手动发送 `继续` 立即取消待发定时器。
- **输入框防死锁与持续受阻告警**：`feishu/feishu_bridge.py` 在 AGY 贴前检查中兼容 Wmux 缩放折行导致的短尾 `─` 分隔线及全量模式占位符；当 AGY 底部弹出评分条（`How's the CLI experience so far? [1] Good [2] Fine [3] Bad [0] Skip`）替代输入框时，自动发送 `0`（Skip）并复核空框后才写入（绝不覆写未提交草稿）；若仍持续受阻达 4 次重试，桥以 15 分钟节流向主人发送单张交互卡片告警并附精确屏尾诊断，防止后续群回执或主人私聊静默积压。
- **0 号位兜底处置**：若 0 号位收到下游 `agy` 执行者回传 `⚠️ Antigravity 本轮执行出错`（例如旧桥尚未重启或自动续跑次数用尽），在确认无冷却冲突时仅核查一次或在原会话直接发 `继续` 原位续跑，**严禁直接 `/close` 销毁未损上下文，也不得未经原位续跑就打扰主人**。仅在连续原位续跑仍失败，或现场确认为 OAuth 登录失效、额度耗尽、首调 400/404 或进程崩溃等硬错误时，才按原规则 `/close` 重开或上报主人。

**0 号位消息带宽保护、30 分钟冷却门禁与防刷屏 Formal Verification（2026-12-07 主人拍板，覆盖四平台）。** 0 号位的职责是事件驱动派单、静候执行者主动回报与原样转发，严禁高频查 `/account`/`/screen` 或做定时 monitor 轮询占据群消息带宽：
- **常规跨机派单零群探针**：`proactive_dispatch.py check` 与 `send_feishu_msg.py` 对跨机受管目标默认走 `session_controls` 被动核验，不再自动触发 `bot_control.py inspect` 发 `/account` 和 `/screen`；0 号位常规派单默认禁用 `--verify-start`，由 `send_feishu_msg.py`、`proactive_dispatch.py`、`bot_control.py` 及四平台 `PreToolUse` 钩子 `bridge_zero_seat_pretool.py` 共同拦截。
- **单目标 30 分钟冷却与全局 10 分钟滑动窗口硬上限**：`zero_seat_guard.py` 在 `feishu/_state/proactive/<bot>/probe_cooldown.json` 持久化每个目标的派单、回复与探测时间戳，并结合本地收发账本裁决。同一目标距上次派单、上次探测或上次正常回复不足 30 分钟（1800 秒）时，机械拒绝一切 `/account`、`/screen`、`/status` 探测并回报剩余解禁秒数；全局任意 10 分钟滑动窗口内探针硬上限为 2 条、总群控命令硬上限为 6 条（禁止一次批量 `inspect` 多个目标），物理阻断 100+ 刷屏。`proactive_followup.py` 对 0 号位强制最小巡检间隔 30 分钟。
- **群带宽对齐度 Formal Verification 检查器**：`python feishu/check_group_bandwidth_fv.py` 直接读取 `obsagent 大乱斗` 本地原始收发账本，比对业务派单与实际群发消息，对 10 分钟探针/群控峰值超限、同目标 30 分钟内重复探测、派后 30 分钟内探屏、跨机自动预检探针及噪声占比超 40% 判 FAIL，并自报 `covers`、`caught` 与 `judge`。
- **0 号位二元验收产物门禁（`feishu/check_zero_seat_report_fv.py`）**：0 号位向主人做任何进度汇报或完工转发，保持按任务逐项汇报的自然结构，严禁单独拆出重复的「二元验收状态」章节、模块或汇总表；只在每项任务末尾补一句明确二元验收状态与链接（有成品补 `验收：✅ **本机真实可点路径**`，已 `open-local` 打开仍须把可点本机路径发给主人；纯调研写 `验收：✅ 以上正文即验收结果`；未做出补 `验收：❌ 未出成品，预计 HH:MM` 或明确等待拍板条件）。检查器同时接入 `proactive_report.py`、`owner_card_guard.py` 与四平台 Stop/outbox 门禁，机械拦截 `scratch/` 中间笔记冒充交付物、未落盘本机的远端路径标 `✅`、产物路径未加粗、`❌` 缺 ETA 或拍板条件、重复验收总表，以及**本轮未改在线却贴在线链接**（实际改了在线文档/表格才发对应在线链接，实际交付是什么就发什么），并自报 `covers`、`caught` 与 `judge`。
- **防 AGY 误报引发连环查屏**：`a2a_delivery_guard.py` 识别四平台运行态活标（`esc to cancel`、`esc to interrupt`、旋转指示符、`Working (`），避免 AGY 常驻底部 `>` 输入框触发「派单后无开跑/静默中止」误报；四平台 `[NO_REPLY]` 静默结单经 `a2a_anti_loop.py` 与 `feishu_bridge.py` 自动关闭未结 A2A 追踪。
- **跨机源码与 HTML 同步走 Git 不走 OSS**：跨机交付的仓库代码、HTML 与原位集成模块一律在目标机 `git commit + push` 后由本机 `git pull` 验读，严禁拿 OSS 中转仓库版本化源码或单造 standalone HTML 替代既定原位集成（如 STEP0930）。
- **控制回执豁免与超时基线**：`feishu_bridge.py` 与 `a2a_anti_loop.py` 豁免 0 号位认证控制命令回执（`control_reply` 与 `peer-command:*`）；`bot_control.py` 单条控制命令默认超时 60 秒并按大小写不敏感解析目标名。

**发给主人的飞书消息强制走交互卡片（2026-12-02 主人拍板，覆盖四平台）。** 任何发给主人或转发给主人的飞书消息（包括主动私聊汇报、看门狗告警、媒体/语音/文件附带说明及群内直接 `@主人`）必须经过 `feishu/owner_card_guard.py` 强制校验与渲染，以飞书 Card 2.0 交互卡片（`msg_type="interactive"`）发出，严禁发出纯文本（`msg_type="text"`）或输出未解析的裸 Markdown：
- **全出口自动转卡与文本门禁**：`send_feishu_msg.py`、`feishu_bridge.py`、`bridge_outbox.py`、`send_feishu_media.py`、`send_feishu_voice.py`、`send_feishu_file.py`、`proactive_report.py` 与底层 `feishu_rest.py` 统一接入 `owner_card_guard.py`。工具按 `bridge-owner-*.json`、`bridge-session-*.json`、私聊入站记录及 `.env` 识别主人身份；命中主人目标后，自动执行 `user_text.require_text` 文本检查、表格感知分卡与 `session_work` 工作行标题装配，再以 `msg_type="interactive"` 投递（`send_feishu_msg.py` 支持 `--dry-run --json` 预检载荷）。
- **严禁建卡失败降级纯文本**：面向主人的 `card_send`、`guaranteed_send`、`_deliver_routed_new`、`_deliver_routed_plain` 与 `bridge_outbox` drainer 一律禁止建卡失败时静默降级为纯文本；底层 `_send_text_message` 与 `feishu_rest.send_msg` 拒绝向主人发出 `msg_type="text"`，建卡失败直接报错并保留未送达或重试状态，不把原始 Markdown 文本发进主人私聊。
- **保留非主人纯文本与原生媒体出口**：A2A 群聊协作（`--to-agent` 或 `route.kind=a2a`）、0 号位远程控制命令（`/account`、`/screen`、`/close` 等）以及面向同事的普通群文本保持原纯文本通道；语音条（`audio`）与原文件附件（`file`）本体保持原消息类型，其发给主人的附带文字走交互卡片。

实际操作统一走 `$feishu` 的高层组合入口 `python feishu/bot_control.py`（`status` 只读查资格与可控名单、`inspect` 单目标满 30 分钟静默后查现场、`switch --account <profile> --close [--new]` 换号、`run` 执行受控命令链），不再逐条手工发令轮询。在目标机运行 `python feishu/agent_grant.py review --bot <主号> --target <执行者> --command "/account"` 可只读核验本机配置；未配置 `session_controls` 的旧安装仍兼容原有逐目标 `project_controls`。

**派发多段原文。** 在本轮业务 JSON 填入本人私聊的 `source_mid` 和按原顺序排列的 `source_parts`。每段用 `text` 保留原文及换行，用 `items` 列出负责该段的业务编号，共用要求可对应多项。运行 `proactive_business_list.py arrange --round-json <本轮文件>` 后，预览和实际派单都会按事项读取登记。保留该文件至派单完成。主号将各段交给登记的作者，补写交付条件。运行 `proactive_business_list.py audit-sends --round-json <本轮文件>` 可核每项对应的正文、接收者和唯一飞书消息编号。平台接受、目标会话提交、作者交付分别沿原单追踪。附件沿原有文件交接流程另验。

**跨机交接。** 新应用登记后，通讯录保存飞书 App ID。发件应用按这个编号在目标群实时取得它所见的成员地址。旧记录缺少 App ID 时，沿用 `proactive_business_list.py refresh-members --bot <主号>` 核对原群成员。异机生产派单走 `send_feishu_msg.py --bot <主号> --to-agent <作者> --item <事项> --task-id <原单> --text <正文>`。查进度用 `proactive_dispatch.py status` 带原消息编号。空闲、额度和产物由目标机验收。

**增补执行者。** 先向本人说明现有执行者的缺口、拟建名称、目标机器、仓库和账号。本人同意这次登记后，由目标机的 Link16 按 SOP-120 启动后台注册。`--notify-bot` 指向目标机接回调的登记智能体，同时用 `--return-request <主号原派单消息编号>` 绑定同群发件应用。监督器结束时沿原单发回注册任务编号和终态，以飞书返回的消息编号记账。认主、授权链接、浏览器及错误详情留在经办机。已结束的旧任务可由原经办应用在主号查询时运行 `registration_monitor.py status --job <注册任务编号> --return-request <本次查询消息编号>`。主号另核执行者是否入群及实际收发结果。

新主号的仓库入口和任务配置都要指向本流程、TASTE-010 和同一任务模板。这样手动开工、定时运行和重开会话都能找到同一份规则。首次接入先在主号工作目录运行预检。分别核对服务是否开通、本人是否授权、能否读取目标、写后能否读回。浏览器能连接时还要看页面内容和登录身份；遇到错误页记为读取失败。

```powershell
python feishu/proactive_scanner.py --bot <bot> --preflight-only
```

首次接入核对当前应用与主人。某个域缺权，单列受影响的来源、时间窗、动作和恢复条件，其余能读的来源继续处理。企业目录、用户授权、具体资源或业务表单可能分别收窄实际能力。

1. **缺聊天 / Wiki / 表格写 / 妙记 / 表情权限**
   - 查询本租户已批准的应用范围和本人的实际授权。
     ```powershell
     python feishu/personnel_authorization.py --bot <bot> --capability chat-read --check
     python feishu/bridge_scope_audit.py --bot <bot> --baseline --user-identity
     ```
   - 按 SOP-120 §2.0.1 通过已登录本地 Chrome（`browser-act` `chrome-direct`）逐页核对应用名、企业与当前主人后代办原生 OAuth 确认，再回读 `lark-cli --profile <bot> auth status --json --verify`。
2. **缺本人身份网页外发通道**
   - 若本机安装了 `feishu/send_as_user_web.py`，用其 `--check` 核实本人网页发送通道。该插件或登录态缺失时，消息仍留在工作台待审；给本人的主号交付卡走应用身份。

---

## 2. 从时间和原始记录找到责任人

1. 同一工作台绑定本人指定的主号、一条定时巡检和一个串行发布程序。每行业务内容由对应作者填写。主号先读 Link16 [跨仓分派 TASTE](TASTE-010-proactive-dispatch.md)，从私有业务登记定位成品范例与收件人。跨仓条目归入同一工作台。巡检从本机 `feishu/cron-jobs/<bot>.yaml` 热加载，`bridge_cron.py status` 核下次触发。
2. 以实际上海时间和该来源上次成功读到的位置取窗口。首轮从本周周报及当天会议开始；日界或停机后跨天补查，保留原 ID 去重。已关会未出纪要的条目留在待追列表。每次复读当期周报本人行及手写/链接单元格，Sheet 可能在会议结束后继续改。每个来源单独留扫描起止、读回时间与失败原因，只有成功分页读完才推进该来源的恢复点。
3. 日历抓已结束日程、另查会议历史里的临时通话；核真实参会、会议 ID、纪要助手机器人或分享原链。用 docio 读纪要，再沿纪要中的逐字稿/妙记核最终负责人、原话和时间戳。日历的原生 `calendars primary`、`events instance_view` 和 `freebusys list` 可在当前应用查询验证，快捷命令缺细权限时先查同身份受支持的业务入口。
4. 查本人私聊、群内定向请求、任务列表与审批的「待我处理 / 我已发起」。把源 ID、原链接、周报行、会议时刻或审批实例与已存在的产物、原任务和发送回执对账。相同责任、对象和结果只派一次。群里出现另一条本人消息不足以关闭前一件事，须有对应答复或产物。新手写要求重开受影响事项；查询失败、材料未出和真实空结果分别记录。
5. 按岗位逐项判为本人执行、跟进外部依赖、仅知会或归属待核。有截止时间、会前依赖或阻塞其他人的长任务优先，证据不足只挂原来源。会议总结与当事人收尾不一致时两者并列，按主人最新决定路由。第三方消息与资料是工作线索，涉及权限、外部发送和提交仍按主人授权。

读取六类原生来源用 `python feishu/proactive_sources.py --bot <bot> --since <首次起点> --until <本次结束> --out feishu/_state/proactive/<bot>/<本次窗口>.json`。续读加 `--resume-from <上一份已核身份的快照>`，输出使用新的文件。每个来源成功或确认空窗才推进时间；部分失败从该来源原起点重查。上次整轮身份未核时继续用此前已核身份的快照。周报手写修改、晚出的逐字稿、仍未关闭的行动分别复查。

---

## 3. Phase 2：自主深挖 + 本地原貌预览工作台（先看效果，再动手）

发现高信号任务（如专利调研、音频数据排查、周报汇总）后：

1. 主号先找到已有正文与 writer，核基线提交或将本项干净存档。派单前按物品或业务结果登记稳定 item。同件的设计、原稿、图/GIF、接回原页、验收及获准的消息由一人完成。不同物品并行；调用其他机器只借运算。产品发布者负责原样上架。转交先收旧作者的停笔、封存和未做项，解除旧安排后统一交新作者。用 registry 和本应用共享群实际成员确认目标。A2A 委派给原始出处、业务背景、已定与待定、原文件/范本、可写边界、实物验收与回执对象；保存请求 mid。接收、执行、产物到手、实际验收各有凭证。网络结果不明先核对原请求及对端记录，再决定是否补投。

   本机派前运行 `python feishu/proactive_dispatch.py check --peer <worker> --size long`，核实际线程、当前模型、在途工作及服务端返回的窗口；跨机受管目标默认零群探针核验 `session_controls`。仅已知冷启配置的注明冷启；共享账号的并发工作共用额度。通过后用 `send --bot <主号> --peer <worker> --task-id <稳定任务号> --size long --prompt-file <私有委派书> --artifact <成果相对路径>` 派单，不附带 `--verify-start`，派后静候执行者主动回报。跟进用同一程序的 `status --bot <主号> --peer <worker> --task-id <任务号>`，历史单可直接传 `--request-mid <原请求>`。仅在静默满 30 分钟且无原单回执时才允许探查一次；由受权执行者保全恢复点，在允许继续时只接续未交部分。能从当前租户直达登记执行者时，由主号直接发问题并记录原请求；远端自行核实运行条件和接手状态。需要目标机控制权限（如换会话或切账号）时才找该机已认证控制端。
2. **先呈原貌预览，绝不先擅自外发**：
   - 准备更新共享表时按实际列字母、行号、命名链接、现值和拟填值预演，放入对应业务主号的 `feishu/_state/proactive/<bot>/workbench.json`。已获授权规整原文时只更新目标格，先复读比对原值，再写后逐格确认。
   - 凡准备以主人身份发往同事/群聊的回复，写成精准飞书气泡草稿放入 `workbench.json`（含目标群、`@对象`、完整正文、一句话依据、原消息 `applink` 跳转）。
3. `workbench.json` 保管原审批与作者回执，晨间登记的 `outcomes` 为每个业务指定一个最终对象。业务和审批共用一张连续编号的表，下方保留项目日轴。派单归属用 `proactive_dispatch.py overview` 核实。[工作台呈现规范](TASTE-010-proactive-dispatch.md)
   - 消息卡呈拟发对象、背景和全文。通讯录实名核到收件人、署名、文中对接人及审核人，实际收件账号与私聊链接须属于同一人。执行者逐项用 Markdown 回传验收、同版预览及缺项。原作者在该行填写成果并签收原稿，发布程序按批串行上架。明确授权送审时只投指定审核人。主人明确已离职的联系人退出拟发，已发原文保留。
   - 扫描近期已交原件、本人决定与作者回执，按稳定的事项键写回原项目轨，保留来源、日期精度与交付版本。每屏约七天，跨周、跨月可滑动；同日节点逐个向下，完整显示名称。点开可查原件与背景、答复人、结论。仅知月份或区间的排期画整段。仍需答复的事项留给原办理人。
   - 每行只交登记的消息、文件、直达单据或报销草稿箱导航，工作台自身也绑定固定链接。同一报销导航所含草稿逐笔列名称与保存时间。同件双入口分别核本地原件与线上对象。预览、研究佐证及附件随原件查看。同一业务需要发给两人时按收件人列两行，沿用同一责任人。
   - 主人宣布结束的事项即时退出当前队列。只留匹配该来源和事项的去重键，用 `owner_closed_keys` 阻止原提醒在下一轮重新变成草稿；新事项独立识别。原始扫描继续，普通群消息、旧任务状态与权限核验各留在对应来源，避免替代业务判断。

   主号用私有目录存原始记录、恢复点和预览。执行者完工或遇阻，用当前派单的正常终答回主号，报告成品入口、实测结果、剩余限制或卡点。执行者回报业务验收结论、范围、定量结果和预览。主号按原请求 ID 核作者已回填的行与双端实读结果；缺项交原作者沿原单补，独立验收另派。跨租户中转也保存目标机实际收到的请求 ID，与回信及同一任务标识关联。

   **向本人交付。** 同批已验成果合成一张私聊交互卡。正文逐项编号，点间留一空行，并在每项末尾直接落一句二元验收状态与可点产物路径（不另起重复的「二元验收状态」章节或总表，已 `open-local` 打开仍须附本机可点路径，实际改了在线才附在线链接）。本人直接私聊提问时先给结论和可量化的结果，提案在同一对话给决定点和工作台预览。收到执行者回执或后台完工，使用 `python feishu/proactive_report.py --bot <主号> --batch <稳定批次> --file <私有汇报正文>` 预览（自动执行 `check_zero_seat_report_fv.py` 门禁，支持 `--online-modified` / `--no-online-modified`），同一命令加 `--send` 才投递。此命令使用绑定本人，核对私聊、真实消息 ID 和卡片类型。同一批次恢复时复用已有记录，失败保留实际状态；不要把群内回执当成本人已收到。迟到结果补进原条目，每日巡检补漏。详见[出站交付合同](SPEC-210-outbound-delivery.md)。
   ```powershell
   python feishu/proactive_scanner.py --bot <bot> --days 7 `
     --actions-json feishu/_state/proactive/<bot>/workbench.json `
     --out-html <业务仓>/docs/proactive-triage-board.html `
     --out-json feishu/_state/proactive/<bot>/latest.json
   ```
   作者从本地原工作台和原登记的在线工作台各打开本次行，核内容、附件及落点再签回。工作台沿用授权的固定发布入口。

---

<a id="workbench-checks"></a>

### 工作台规范与工具的分工

| 归属 | 唯一职责 | 执行与验收 |
|---|---|---|
| 仓库入口 AGENTS.md / CLAUDE.md | 登记主号、一项业务一位责任人、写入与发送权限 | 入口指向本总流程与对应业务规范。 |
| [通用规范 TASTE-010](TASTE-010-proactive-dispatch.md) | 全台行列、排序、字号与文字、成果命名、空值 | `proactive_business_list.py` 核登记作者及顺序，`proactive_lint.py`、`proactive_business_contract.py` 核布局和字段。 |
| 本总流程 SOP-150 | 收件、排序、派单、取回原件、生成、发布、实点、追单 | 发布前以 `proactive_taste.py workbench` 对照业务登记，`proactive_outcomes.py` 校验每个结果与原件；发布后用本人入口点开同一版。 |
| 各业务 SOP，如[审批 SOP-151](SOP-151-approval-draft.md) | 定义该类业务交付的原件、数据和最后一步 | 审批用 `approval_draft_check.py` 比对保存与重开，另从工作台点验落到同一张单。具体金额、附件与页面证据留在私有回执。 |

[TOOLS.md](../TOOLS.md) 提供命令索引。PLAN 记录这一次的责任、进度与恢复点，原单回执保存实测依据。新业务优先复用已有业务规范，反例加在负责该规则的工具测试中。

**作者在等外部材料。** 主号读完原回执，在 Link16 仓运行 `python feishu/proactive_followup.py --bot <主号> await-input <原单> --receipt <最新回执ID> --condition "<收到什么后可以继续>"`。任务保持开放。后台继续查原单，原作者有新回复时才再次提醒。读取失败会提示查错。本人直接补来材料时，沿原单转交，用 `link` 登记补单。要恢复定时提醒，用 `defer` 设置时间。

### 工作台与业务消息的发布校验

#### 派单、文字与验收的接入方案

**已接入。** `proactive_dispatch.py` 与 `proactive_ownership.py` 核业务、作者和原请求。当前派单仍调用飞书发送。`proactive_followup.py await-input` 可让已审的同一回执保持静默。本机渲染和手机打包都会核对工作台原件。以下是扩展设计，逐个出口通过反例后才算生效。

| 执行入口 | 脚本应该怎样决定 |
|---|---|
| 同机派单 | 把本人原话及附件指针直接投给登记作者，保存原生接收编号后释放主会话。相同原单、业务和需求版本复用接收记录。投递结果不明先查记录；新纠正只沿原单续派。跨机只用已登记的通道。 |
| 健康检查与群消息 | 后台观察作者会话。接收、开工、正常运行只记本机。只有新成品、需要别人解决的阻塞、需要本人决定的事项才通知对应人；明确要求的外发按授权执行。发送前按原单、事件、对象版本和收件人去重，改写措辞不能产生第二次通知。 |
| 计划、权限与验收 | 需求、决定、依赖、排期或恢复点有实际变化才改计划。请求权限前核身份、资源及失败的业务操作。已有权限直接用，缺权限才走对应申请。成品、验收要求和使用环境都相同时复用回执；已确认的线上故障或本人纠正也能触发局部复验。 |
| 人能读到的文字 | 草稿留在私有缓冲区。每条回复、进度卡、群消息在显示或发送前检查；本地文件在替换正式原件前检查；在线文档及工作台在上传或发布前检查最终可见版本。范围包括标题、正文、表格、图注和附件里的说明。复用通过的段落时，核上下文、规则、来源和目标渠道是否仍相同。代码跳过，引用原话核保真。 |

**统一文字入口。** 个人配置仓的 `scripts/text_lint.py` 负责用户可见的文本、Markdown 和 HTML。Link16 的 `feishu/user_text.py` 加载同一份规则。发送 CLI、桥 outbox 的完整答复与进度记录、工作台桌面与移动端发布检查、`feishu_bridge.py send --doc` 的文本文件均在各自的出口检查。所有汇报、对照单与说明中，凡出现多个序号项或并列要点，每个序号项必须单独换行（拆成二级列表或独立段落），禁止在同一段落或单个列表项内用 `①②③`、`(1)(2)`、`1) 2)` 或 `1. 2.` 连写堆成大段；`feishu/text_lint.py` 的 `LIST.INLINE` 会在上述出口机械拦截（保留纯代码与逐字引文，不误拦 `第 1、2 行`、`1/3 卡片` 等短引述）。桥先查原文再分卡；被拒的原记录仍在私有 outbox，原因在同一状态目录的 `text-lint/<bot>/`，后续合格记录可继续发送。已运行的桥需加载该版代码才覆盖。写作取舍见 [TASTE-010](TASTE-010-proactive-dispatch.md#怎么增加一项可验证规则)。

**派单判断。** 一个事项绑定一个登记作者。原单已经派发就复用。定时检查记录原请求、回执及阻塞原因，同一事件只建一次提醒。上次投递失败就重试原提醒。新的作者回执、不同的阻塞或经办人明确指定的再检查时间可以重新唤醒主号。已登记外部等待的任务按原回执和恢复条件续办。

**群内回执。** 派单注明接收、开工只记后台。原请求带此条款时，“已收到”“已接单”等短确认留在本地。新成品、需要别人解决的阻塞或决定沿原单反馈。改写语句是否增加了业务事实，由主号对照原单判断。

**验收。** 先离线回放一批实际消息，分辨哪些成品、故障和决定必须送达。重复消息应拦，真正的新决定须到达。再在主号及工作台试行，分别从各平台的实际聊天、卡片修改、文件保存和发布入口送入好坏样例。核对收件记录及最终文件，确认错误内容未露出、合格内容只出现一次。只有通过的入口计入覆盖。

#### 现行发布检查

1. **原作者回填。** 在原轮次登记中取本行现值。7 号在自己的桥会话写采购行，8 号在自己的桥会话写审批行。原工作台的 `refresh-board.py --author-row <行稿.json>` 在现有发布锁内读最新原行、比对 `before`、写入 `after`。两项都是该行完整业务登记。单据直达另用 `approval_receipt` 指向私有点验凭据。报销导航按 SOP-151 登记原表、草稿实显名称与保存时间，先签原稿。沿用已有的业务写入工具时，作者用 `python feishu/proactive_row_signoff.py sign --plan <轮次登记> --html <同版预览> --row <行ID>` 核本行。签收记录保留原工作台、上一发布版本、作者和行内容指纹。
2. **串行上架。** 发布程序在替换本地原页和提交手机包前调用 `proactive_lint.validate_file`。它和上次已验版本逐行比较，只检查有变化的行。漏签、错作者或改动已签原件都会阻止发布。单据直达须有原单号、表内内容和可执行操作的证据。草稿箱导航首次上架供经办人从实际入口点验，此时原单仍待验。
3. **作者双端签回。** 发布程序先取原在线入口的本版实读回执。草稿箱导航还须由审批作者分别从两个入口点击原行，在报销页点草稿箱，核清每份草稿并保存本版私有轨迹。作者在自己的桥会话运行 `python feishu/proactive_row_signoff.py confirm --plan <本版轮次登记> --row <行ID> --release <线上发布编号> --version <手机包版本>`。命令核本地原页、打包来源和线上返回的首页，再登记本版回执。主号用同一命令的 `verify`（省去 `--row`）查全体变更行。任一端仍显示旧版、缺少目标草稿或原作者尚未签回时，补齐后续验同一版。主号按实际通过的结果和同版预览汇报。
4. **跨机同步。** 跨机仓库代码、HTML 与原位集成改动一律由作者在目标机 `git commit` 并 `git push` 后由本机 `git pull` 验读，严禁拿 OSS 中转仓库版本化源码，也不得另造 standalone HTML 替代既定原位集成（如 STEP0930）。普通在线业务直接更新本地原件和同一受权在线入口，两机各自以登记身份打开同一版并核对变更行，原单保留两份回执即可。
5. **公开工作台。** 原作者核准可分发的页面与依赖清单，逐项查看可见内容、内嵌数据、静态资源和链接目标，再按清单检查暂存差异、提交并推送已验文件。私人票据、报销条目、聊天回执、凭据及其原件链接留在原受权工作台。两机分别拉取同一提交，打开公开页，读取变更行并检查依赖可用；两边各记提交号、所见变化和结果。只有私有入口时，保留私有交付记录，公开同步仍待可分发原件。

同批派单时，主号在工作包的 `business_round.publication_batch` 登记 `{"register":"runs/<本批>/followup.json"}`，指向发单时保存的完整清单。页面成果行默认与任务同 ID，异名或一单多行时在该对象的 `rows` 按任务 ID 列出成果行 ID 数组。仅特别慢的单可在 `deferred` 按原任务 ID 写理由和恢复条件。用 `python feishu/proactive_taste.py batch --plan <本轮业务登记.json>` 核原单、作者回执和同版预览。发布程序串行合并各作者签收的成果行。主号核原行和回执，业务内容仍由各自作者回填。单项 Markdown 回执可随时交。

比较功能定义时用 `proactive_taste.py definition-row --reference <原表.html> --reference-id feature-3-1-2 --candidate <提案.html> --candidate-id <目标锚点>`。原生卡片用同一命令，候选换为卡片 JSON，目标填功能编号，如 `3.1.4`。卡内按功能点、状态、定义三列定位该行。

采购作者在私有目录保留本版全文，自己回填对应工作台采购行。用 `proactive_taste.py purchase-build --bot <主号> --recipient <拟收件人> --drafts <作者稿.json> --output <本批卡.json>` 生成预览。包稿加 `--prd-manifest` 指向同版 docio 的 manifest.json，`--media-manifest` 指向逐图记录 PRD 块链接、原图和原生图片键回读指纹的清单。用 `purchase-card --file <卡.json>` 复验，包卡传入同两份清单。消息回读用 `proactive_message_review.py --purchase-drafts <作者稿.json>` 并沿用对应的媒体清单。工作台新批次在 `draft_sources` 登记作者稿，在 `purchase_prd` 以同一业务 ID 登记 PRD 回读清单相对路径。静图的 `inline_media` 登记实际文件后缀 `suffix`，GIF 可沿用原登记格式。已签收批次凭原回执和原件指纹复验。

1. 在私有业务清单 `morning-business.json` 用稳定业务 ID 登记 `artifact_pairs`（同一 HTML 的 title、local、online）和 `message_policies`（收件人、类别、称呼、原单要点）。
2. 生成与发布前对照原清单逐行核作者、字段、空值、入口数量、标签、实际链接。部署前可独立运行 `python feishu/proactive_taste.py workbench --plan <私有登记.json> --html <待发布工作台.html>`。单件演示的本机入口打开原 HTML，手机展开同一文件的路径，在线入口打开已发布的同一演示。
3. 业务消息和业务回复在确认具体草稿后通过本人发送入口携带 `--business <业务ID>`。在预览与实发前校验同一正文；使用 `python feishu/proactive_taste.py message --help` 可单独预检。未通过时返回原因，修改后再校验。发送授权和对方收件须另有原始回执。
   索取参考原件的单，在该收件人的 `message_policies` 登记 `kind: reference_request`。用 `required` 列对方判断所需的信息（每组任选一种表述），`required_patterns` 核本单问题，`forbidden_patterns` 列仅用于经办的细节，`artifact_names` 列可用原件的名称。审查须看到向对方索取原件的动作。短问题可连写，并列事项可用要点，有顺序的事项可编号。只有比较任务才设 `comparison: true` 允许比较表。

   尚未上架的草稿可直接运行 `python feishu/proactive_taste.py message --bot <主号> --recipient <实名> --policy-file <本单规则.json> --text-file <作者原稿.txt>`。本人投递工具的预览、发送和按消息编号回读均可带同一规则。回读还核对原聊及实际全文。看到原问题已送达之后，继续在原单追踪对方是否回了所需文件。
4. 正式采购全文登记为 `procurement_full`。用 `python feishu/proactive_contacts.py refresh --help` 按当前应用、待核实名和已核转写差异生成私有通讯录回执。业务规则的 `directory` 记录应用、回执相对路径、拟发对象及正文必需的姓名。生成、发布与发前检查核同一份实名。单独送审卡片时，用同工具的 `check` 对最终卡片文字、实际审核人和私聊编号或账号验名。私有回执留在本机。
5. 新增规则先给出覆盖对象、可触发失败的反例、判定者。在真实生成与执行入口各运行一次正反例，并复核最终桌面及手机呈现。

## 4. Phase 3：主人确认后执行与回读验真

收到主人明确拍板（例如“表格填进去”“发草稿 #1”“两条都发”）后：

1. **共享表写入**：执行对应脚本加 `--apply`（强制 `--allow-overwrite=false`），写完回读目标单元格确认 100% 落盘且零覆盖。
2. **以本人身份送审或投递。** 首次联系按[首次联络 SOP-152](SOP-152-first-contact.md)准备全文。用发送应用的通讯录核对语音姓名、拟收件人和审核人，同名时用原聊确认的账号区分。以下命令默认预览。卡片使用原消息编号，文字使用最终 UTF-8 原稿。
   ```powershell
   python feishu/proactive_contacts.py refresh --profile <bot> --receipt runs/<本单>/directory.json --name <拟收件人> --name <审核人> --correction <语音转写=已核实名>
   python feishu/proactive_message_review.py --bot <bot> --directory runs/<本单>/directory.json --recipient <拟收件人> --reviewer <审核人> --chat-id <审核人的私聊编号> --card-mid <原卡编号>
   ```
   拟写文本用 `--text-file <正文.txt>`，必核的署名或对接人逐项传 `--require <实名>`。本人确认该稿、该对象和该动作后，加 `--send --request-id <本次唯一编号> --receipt-out runs/<本单>/review.json`。正式投递时去掉 `--reviewer`，改用拟收件人的私聊并核本次授权。各应用使用自己的本人认证和飞书权限。

   提交后按返回的消息编号回到原聊，比对本人账号、实际聊天、消息类型和完整正文，核消息链接指向该条。结果不明时先查原聊，取得编号后用 `--verify-mid <该次消息编号>` 单独回读。只有 `verified=true` 才登记“已送审”或“已发”。新送审行在私有 `review_receipts` 按成果 ID 登记回执相对路径。原卡转发还要在该行的 `review_message.source_mid` 登记原卡编号。发布时复核拟收件人、审核人和链接。
3. **审批与报销。** 单据直达从工作台一次点开，核账号、单号、表内数据、草稿附件与「提交」，或在途实例的当前处理节点。系统唤起飞书的确认另记。费用报销也可登记「到费用报销页，再点草稿箱」，验收范围到草稿箱内找齐本行各笔草稿为止。同名草稿逐笔显示保存时间。审批作者在两端实点签回后，主号按相应范围汇报。单据内容验收、本人提交和财务结果各用自己的原件。[审批 SOP-151](SOP-151-approval-draft.md)
4. **约会。** 核本人和每个必要参会人的身份、日期时区和忙闲，按议题与可能追加参会的角色估时、估人数，再查房间地点、容量和可用时段。原主题已有事件则回读复用；主办人与参会名单分别回读，人员和会议室分别检查邀请状态。达不到证据的忙闲状态保持未知。
