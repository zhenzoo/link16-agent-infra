---
name: link16-proactive
description: Link16 主动工作台。按本人职责分派和追单，收执行者的验收结论及同版预览，在本人私聊交付。支持四种登记平台。
---

# Link16 Proactive — 跨机跨平台主动闭环地图

这是 Link16 仓库级薄路由；流程真源、可移植任务模板与确定性工具都在 Link16 仓库内（解析 `LINK16_AGENT_INFRA_ROOT` 或当前 Link16 仓库根后执行，**不要在业务仓另造重复脚本**）：

- **标准 SOP**：`docs/SOP-150-proactive-agent-loop.md`
- **调度与审阅**：先读 Link16 的 `docs/TASTE-010-proactive-dispatch.md`，操作与发布检查读同仓 SOP-150。
- **跨机任务模板**：`feishu/tasks/proactive-loop.yaml`
- **工具总索引**：`TOOLS.md`

### 按业务排

本人要求梳理新业务或排业务时，在本轮业务登记选 `"mode":"arrange_business"` 并指定登记主号 `dispatch_bot`。登记的 `previous`、`items` 每项按原单填稳定 `id`、`name`（业务）、`agent`（具体登记名）和 `expected`（可验交付）。先核当前续单作者，历史派单和回执保留原样。

1. `python feishu/proactive_business_list.py refresh-members --bot <登记主号>` 从本租户已登记群回读跨机机器人。登记名取有效舰队、本机运行名册和实核的租户机器人，群内人名与外观相似的别名无法通过。
2. `python feishu/proactive_business_list.py arrange --round-json <本轮业务登记.json>` 输出可直接粘贴的 `- 业务项｜登记智能体名称｜具体交付物`。对话原样用通过的正文；工作台使用同一清单。
3. `python feishu/proactive_business_list.py check --round-json <本轮业务登记.json> --bullets <待贴文本.txt>` 核顺序及每一栏。失败时依报错修正原单登记或待贴文本，再运行；整单通过才使用。

普通进度、事后汇报和消息沿原通道。排业务命令只有读取、验证和输出功能。

### 派单后必须登记和追踪

0 号位和登记执行者均可从 `LINK16_AGENT_INFRA_ROOT` 定位以下工具，先进入该仓库。首次联系的文案规则见 `docs/SOP-152-first-contact.md`，送审、正式投递与原聊回读见 SOP-150 §4。

- 用 `python feishu/proactive_contacts.py refresh --help` 核通讯录实名与收件账号，用 `python feishu/proactive_message_review.py --help` 预览原卡转发或文字。送审时分别填拟收件人、实际审核人和审核人私聊。各应用使用自己的本人认证。只有本人确认的那次投递才传 `--send`。用 `--verify-mid` 可单独核已取得的原消息。
- 用 `python feishu/proactive_taste.py definition-row --help` 对照原表 3.1.2 的列与拆行，用 `purchase-card --file <卡片.json>` 核原生规格表和量价表。
- 向同事索取文件或参考审批单，按 SOP-150 §3 登记 `reference_request`。主号及执行者使用 `proactive_taste.py message` 检查必要信息和具体索件动作，尚未上架可传 `--policy-file`。在 `proactive_message_review.py` 的拟稿、发前与指定原消息回读中沿用该规则。
- 本人交办项目或要求闭环，主号按现有业务和原单派给原作者。作者逐项回 Markdown，回填原行与项目进度；有节点就按真实日期补日轴，有对接人就核实名与联系结果或待办。主号在本轮 `publication_batch.register` 绑定全批派单清单，运行 `python feishu/proactive_taste.py batch --plan <本轮业务登记.json>`。特别慢的原单可登记原因与恢复条件。发布程序串行上架。普通业务直接同步本地原件与固定受权在线入口，各参与机器以本机登记身份回读。公开工作台按 SOP-150 核可分发文件后提交推送，两机分别拉取、验读同版。

在主派单机用 `python feishu/proactive_ownership.py list` 核现有物品及原作者。Tenant 直派和同人同单补充都用 `send_feishu_msg.py --to-agent <原执行者> --item <同一物品> --task-id <原任务> ...`；补充取得 MID 后照下方 `link` 关联。独立复核只读，发布只原样上架。换责任人先给旧作者停笔指令，用 `proactive_ownership.py stop --item <物品> --owner <旧作者> --stop-mid <原请求>` 冻结生产派单。收齐旧作者停止写入或外发的原回执、封存文件与未完要求后，执行 `proactive_ownership.py transfer --item <物品> --owner <旧作者> --next-owner <新作者> --bot <主号> --stop-mid <原请求> --receipt <停笔回执> --handoff <交接文件>`。已发的重复子单用 `proactive_followup.py --bot <主号> retire <旧单> --to <唯一责任单> --receipt <停笔回执> --handoff <交接文件>`，由新作者对接收的全部要求自验。

1. 同一物品或业务事项沿用稳定的 `--item` 和唯一作者，模型、原文档、图/GIF、回填验收、获准的消息均在该作者原单完成，不同物品可并行。`proactive_dispatch.py send --item <物品> --next-check <带时区的时间> [--verify-start]` 在取得派单回执后自动登记，加 `--verify-start`（或在派单后 20–30 秒运行 `proactive_dispatch.py verify-start` / `bot_control.py verify-start`）自动补查 `/screen` 确认目标进入运行态且无首调报错；跨机直发 `send_feishu_msg.py` 也支持 `--verify-start`。首次检查用原派单预计完成时间。同租户直发、历史派单及原生委派用 `python feishu/proactive_followup.py --bot <主号> register --file <私有JSON>`，每项给 `id`、`title`、`next_check`、`interval_seconds`，以及实际 `peer` 和 `request_mid`，或独立原生线程的 `native_log`，或前置任务 ID 列表 `dependency`。无回音、已收但空闲的提前查，重复登记同一单保留已定提醒。
2. 在 Windows 派单机运行 `feishu/install_proactive_followup.ps1 -Bot <主号>`；其他主机使用当地已有调度每分钟执行同一 `tick`。主号第一次和恢复时实际运行 `python feishu/proactive_followup.py --bot <主号> tick`，用 `list` 查原单、执行证据、下一次检查与唤醒回执。此定时器独立于整台工作台巡检开关。
3. 工具按期查原派单、桥接收/运行状态及关联回信。进行中的单自动续约；执行者给出更准时间就用 `defer <id> --next-check <带时区的时间>` 修订。无进展、缺回执、检查失败和收到结果时，工具合并唤醒主号，主号查原单处理。重启从私有账本续查。
4. 给同一执行者发补单后用 `link <id> --request-mid <新请求>` 关联同群同收件人的实际原单。用 `check <id>` 立即回读证据。验收须覆盖最新补充；作者在补充后回原单的终报也可采用。一个派单交多件时，每件分别绑定自己的作者回执和同版预览。执行者明确验收通过，已满足本人要求的确认后，用 `close <id> --conclusion <结论> --preview <原件> --receipt <作者回执>` 登记交付与剩余限制。

## 1. 四步确定性调用地图（直接调，不摸索）

已登记物品的主号通过 Tenant 发普通协调消息时按实际职责标记 `--coordination handoff|receipt|publish|compute`，分别用于停笔交接、收回执、原样上架、依确定输入跑计算。0 号位跨机/本机查态、换号或开关执行者会话统一走 `$feishu` 的 `feishu/bot_control.py`（不再手工逐条发控制消息）。产品判断及文件改动均走物品作者派单。作者对原单的业务回执仍使用原自动回址。

模型和规格文档任务用 `proactive_dispatch.py preview --bot <主号> --item <物品> --task-id <原单> --prompt-file <原话> --artifact <原文档>` 核正常派单的全文。实际派发自动带上已验模型、HTML/PRD、点名改动、表格行列和指标口径，以及新增功能、对应视角 GIF 与过程记录的归属。

| 阶段 | 要做什么 | 唯一确定性入口 |
|---|---|---|
| **Phase 0 预检** | 按当前应用身份分别检查授权与可读资源，各域保存成功、缺权或部分读取的证据 | `python feishu/proactive_scanner.py --bot <bot> --preflight-only` |
| **Phase 1 巡检** | 主号派执行者核实本人消息、日历与临时会议、会议逐字稿、周报手写行、任务和审批。关联原任务与执行回执，同一工作台串行发布，各行由业务作者填写 | `python feishu/bridge_cron.py board`，SOP-150 §2 |
| **Phase 2 审阅与委派** | 主号核目标机运行、额度和在途工作后沿原单分派。消息显示收件人、出处及拟回全文。业务和审批均使用 TASTE-010 四列。单据直达与「到费用报销页，再点草稿箱」按 SOP-151 各验实际落点。七天日轴跨周、跨月，已闭环事项按真实日期与原件去重补录，同日节点纵排、全称可读 | `python feishu/proactive_dispatch.py --help`、`python feishu/proactive_scanner.py --bot <bot> --days 7 --actions-json feishu/_state/proactive/<bot>/workbench.json --out-html <业务仓>/docs/proactive-triage-board.html --out-json feishu/_state/proactive/<bot>/latest.json` |
| **Phase 3 确认执行** | 按具体授权分派原表更新与审批办理，执行者回读并报结果。主号按已核的本人账号、原件和实际会话执行获授权的投递 | `docs/SOP-150-proactive-agent-loop.md` §4、`feishu/proactive_message_review.py`、当前业务仓原件 |

## 2. 不可违背的护栏

1. **按能力验权**：每次新机/新 bot 接入先跑 `--preflight-only`，核本人绑定、源数据与具体动作；某域缺口只影响对应动作，已授权来源继续。企业等级、本人授权和业务实测分别记载。
2. **按租户能力选择通道。** 审批定义与开放范围按应用核实，网页通道按本机安装与登录态核实。缺插件或缺权时保留草稿。
3. **对外发送与审批按本人授权。** 先预览拟写的原件、待发文案或单据，再按已确认范围处理和回读。主号在本人私聊汇报使用应用身份。
4. **沿用原工作台。** 按来源项目和负责人展示成果。业务查看、执行和验收均交给原单执行者或另派的验收人。主号核对作者回填的原行、双端签回和同版预览，再向本人私聊发按项编号的交互卡片，点间空一行。业务类别与检查规则读 Link16 TASTE-010，操作读 SOP-150。称呼、来源和原单随私有业务登记。
5. **0 号位严禁自做、派后冷启动必验屏、A2A 回源必达、AGY 瞬时抖动先原位续跑。** 登记在 `session_controls` 的 0 号位总控受四平台 `PreToolUse` 钩子（`feishu/zero_seat_guard.py` + `feishu/hooks/bridge_zero_seat_pretool.py`）硬约束：只做分派、转发、催办、验收汇总与工作台串行发布，严禁亲自查代码/查历史/改业务文件；向执行者（尤其跨机或 `/close`、`/account` 冷启动目标）派单后等待 20–30 秒，必须通过 `bot_control.py verify-start`、`proactive_dispatch.py verify-start` 或 `--verify-start` 补查 `/screen`，确认进入 `busy` 运行态且无 `400 FAILED_PRECONDITION`、`404 NOT_FOUND` 等首调报错，禁止把飞书送达当成已开跑；所有 A2A 派单与协作群回传受 `feishu/a2a_delivery_guard.py` 保护，注入失败、冷启退回空框自动 `@peer` 告警，协作群发送禁止缺真实 `<at>`；下游 `agy` 报瞬时网络中断时，桥先有界自动原位续跑（5s/15s、最多 2 次），0 号位若仍收到出错提示须先用 `bot_control.py inspect` 核对现场，属瞬时网络抖动先发 `继续` 续跑，严禁直接 `/close` 销毁上下文，仅在连续续跑失败或确认 OAuth/额度/崩溃等硬错误时才 `/close` 或上报主人。细则见 `docs/SOP-150-proactive-agent-loop.md` §1。
6. **发给主人的消息强制走交互卡片，严禁纯文本与静默降级。** 任何发给主人或转发给主人的飞书消息（私聊汇报、看门狗告警、媒体/语音/文件附带文字及群内直接 `@主人`）均由 `feishu/owner_card_guard.py` 机械门禁覆盖：先过 `text_lint`，再渲染为 Card 2.0 交互卡片（`msg_type="interactive"`），建卡失败直接报错阻断并保留未送达记录，绝不静默降级为纯文本或输出裸 Markdown；A2A `--to-agent` 协作与 0 号位 `/account`、`/screen`、`/close` 控制命令仍保留纯文本通道。
