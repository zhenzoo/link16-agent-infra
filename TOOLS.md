---
url: ""
---

# TOOLS.md · link16-agent-infra 工具索引（SSOT）

> 本仓所有可复用工具的唯一索引 · 分 **🔵 feishu** / **🟢 wmux** 两段 · 「有没有工具干 X」查这里。
> 路径相对本仓根（`feishu/…` / `wmux/…`）。详细机制见 `docs/`（ARCH-110 桥 / ARCH-010 wmux / SOP-120 注册）。
>

## 🔵 feishu —— 飞书桥（`feishu/`）

### 通用文字检查

`python feishu/text_lint.py 草稿.md --review` 检查 Markdown、文本或 HTML，按位置返回问题；加 `--json` 输出含 `covers`/`caught`/`judge` 的结构化诊断。出口码 1 表示硬错误，覆盖 `LIST.INLINE`（含段落、列表项与表格 `<td>` 单元格）、HTML 单元格安装长句（`TABLE.CELL_INSTALL_PROSE`）、规格矩阵同格未分要点（`TABLE.CELL_UNBULLETED`）、单格大段叙述（`TABLE.CELL_VERBOSE`）、数值格与图注，加 `--file-mode` 联动全文件禁注释。长段提醒保留出口码 0，作者判断是否按证据、判断或行动另起段落。Claude `PreToolUse`、Codex `PostToolUse` 与 AGY `PostToolUse` 复核写入文稿，`link16-file-check` 与 `table_review_lint.py html` 同步联动；飞书发送入口在拆卡前检查完整正文。项目在此基础上验证自己的数据、链接和规格。

从标准输入使用 `--format markdown --emit` 可原样输出合规稿件。`--write 文件名` 只在检查通过后替换目标。跨机验收从同一提交运行 `python -m pytest -q tests/test_text_lint.py`，再用本机已安装的钩子测短答、密集列表、分层稿、长引文和坏表格。保留预期结果和实测结果，区分离线检查与真实投递。

跨仓工作台入口是[主动工作流程](docs/SOP-150-proactive-agent-loop.md)和[调度 TASTE](docs/TASTE-010-proactive-dispatch.md)。`feishu/proactive_dispatch.py` 按目标机器检查、派单与查回执（跨机常规派单默认零群探针）；`feishu/check_group_bandwidth_fv.py` 对协作群本地账本做 0 号位带宽与对齐度 Formal Verification；`feishu/proactive_scanner.py` 从工作包生成审阅页；`feishu/proactive_report.py` 为额外的本人完工通知预览、发送和回读交互卡片，并支持 0 号位以本尊身份经 `--image <路径> [--image ...] --send` 向已认主人私聊直发本机真实图片（禁 `scratch/`、返 `message_id` 并记出站账本）。

| 工具 | 职责 | 怎么调 |
|---|---|---|
| `feishu/project_cli.py` | 飞书项目迭代父子需求：现场读取、授权变更预演、精确新建/改名/字段/日期/节点/删除及逐项回读；业务配置留项目仓，认证只在已授权浏览器内存，未知写入不重发 | `inspect / preview / apply / verify --config <配置.json>`；`--help`；TC101S流程见baseball仓SOP-090及feishu skill专节 |
| `feishu/online_local_html.py` | 只读反查飞书在线链接对应的本地 HTML：按完整 URL 找现有 `meta.json` / `*.meta.json`，区分交互评审页与在线文档正文快照，核对明确映射和文件存在性，不把参考页误认成当前页面 | `python feishu/online_local_html.py "<URL>" [--root <项目总目录>] [--json]` |
| `feishu/miaoda_delivery.py`、`feishu/miaoda_access.py` | 妙搭资源清单、主人归属/组织内链接/租户群编辑治理及发布核验；HTML 与 frontend/full_stack 使用对应权限 API。verify-release 同时核精确版本与权限，不发送消息 | `govern --app-id <app_id> --cli-profile <已授权profile> [--apply]`；`inventory --root <目录> --entry <HTML> --files <清单.json> --output <回执.json>`；`verify-release --project <应用仓> --release-id <ID> --expected-commit <SHA> --cli-profile <已授权profile> --output <回执.json>` |
| `feishu/kimi_native_worker.py` | 原生 Kimi TUI 与可独立重启的 Wire 1.5 观察程序；由 registry 锁定 profile/home，复用 outbox 和卡片 | 桥通过 `agent_runtime.worker_cmd()` 启动；`--observe-only --bot <bot> --cwd <cwd> --state-dir <state>` 只观察已绑定会话，不另建会话；机制见 ARCH-120 §11 |
| `feishu/bridge_process.py` | 桥、cron、watchdog 共用的 Windows 进程观测与服务互斥；查询失败为未知，受控停止等待退出，同一服务持有系统文件锁到退出 | 库；通过三种服务的 `start` / `stop` / `status` 使用 |
| `feishu/kimi_process.py` | 显式 close/new 的单 bot Kimi 回收：关窗前核进程归属并持有身份，回收残留后实际核 worker/observer 锁；未知身份或跨 bot 子树拒绝操作 | 内部库，由桥生命周期互斥内调用；Windows 真进程验收，Linux pidfd 尚待真机验收；不作全机清理 CLI |
| `feishu/artifact_delivery.py` | **本机全局产物交付策略 SSOT**：只决定是否允许创建飞书在线副本；默认 off，所有 Link16 profile/bot 共读。绝对路径始终显示、附件仍需明确授权、GUI 打开仍由 `$open-local` 决定；`send --doc` / 在线媒体在网络前执行失败闸；**`receipt` 渲染 SPEC-210 固定三行产物回执**（标题行 / URL 行 / 本机绝对路径行，缺行括号说明），`send --doc`、媒体卡、drainer 对账块共用 | `status [--json]`；`set-online on|off`；`decide --explicit auto|online|local [--json]`；`receipt --title <标题> [--url <URL>] [--path <文件>]... [--reason <无URL原因>] [--json]` |
| `feishu/feishu_bridge.py` · `feishu/composer_draft_guard.py` | **双向桥主进程与四平台输入框草稿守卫**：N 个 bot 长连接，@bot→注入对应 wmux 会话 / 回传 v8（hook→outbox→drainer）· `send`/`status`/`stop`/`doctor`；`composer_draft_guard.py` 在四平台（Claude/Codex/Kimi/AGY）注入前区分主人随手草稿（自动有界安全清空、验空并写 `bridge-cleared-drafts-<bot>.jsonl` 留痕后即刻注入）与桥／A2A 注入草稿（保留不清空、零写入阻塞） | `python feishu/feishu_bridge.py`（先 stop 全部，再 start 全部）/ `stop`（停全部）· **单个 bot 加 `--bot X`**：裸命令 `--bot X`=只起/刷新它、`stop --bot X`=只停它（不碰别的 bot·2026-07-03） |
| `feishu/model_catalog.py` · `feishu/bridge_effort_cli.py` | 四平台动态模型与 effort 目录、编号选择器与单 bot 隔离存储（AGY `agy.exe models` / Codex `models_cache.json` / Claude `.claude.json`+`settings.json` / Kimi `config.toml`）；`/model`、`/effort` 默认写入 `bridge-model-<bot>.json` 并经启动参数注入，加 `--global` 写 profile 全局默认；Codex 另支持 `bridge_effort_cli.py` 下一新回合一次性档位 | 飞书：`/model [名称\|编号] [档位] [--global\|--reset]`、`/effort [档位\|编号] [--global]`；智能体一次性档位：`python feishu/bridge_effort_cli.py medium\|high\|xhigh` |
| `feishu/cron.py` ⭐⭐ | **主人自己开关定时任务的入口（复选菜单）**：一条命令列出全舰队定时任务，↑↓ 选、空格勾开 / 勾关、`f` 立刻跑一次、回车保存 —— **不用喊 agent 代跑 enable/disable**。写回 `cron-jobs/<bot>.yaml`，守护进程热读、免重启；关时自动记下「主人手动关·非故障」，开时清掉过期的停用说明。真控制台走单键，MinTTY / git-bash 自动退回「敲序号」行输入模式 | `python feishu/cron.py`（菜单）· 带参数则透传给 `bridge_cron.py`（如 `python feishu/cron.py board`） |
| `feishu/bridge_cron.py` ⭐ | **给智能体排定时任务（CRON·闹钟 vs 大脑）**：到点把一句触发词注入某 bot 会话（大脑=该 bot 自己仓的 SOP·`route=p2a` 回主人）· **载体=每 bot 一个 `feishu/cron-jobs/<bot>.yaml`（专属划分·别混·bot 名=文件名）** + 旧 `cron-jobs.json` 向后兼容 · 守护进程**只真触发本机名册里的 bot**（多机同读一份不撞·零硬编码 host）· 热读免重启 · 随整体 `start`/`stop` 起停（不重启任何 bot 桥）· 详见 `docs/ARCH-150` | `python feishu/bridge_cron.py board`（总览）· `menu`（复选菜单·门面见上面 `cron.py`）· `add --bot X --name N --cron "0 9 * * *" --sop <仓内SOP>` · `rm`/`enable`/`disable`/`list [--bot X]`/`fire <name> --dry-run`/`start`/`stop` |
| `feishu/cron_delivery.py` | Codex 定时任务接收确认：绑定原线程与完整正文，原生回执才算成功；原稿完整时仅补Enter，驱动明确未提交且输入框可读为空时才有界重投，未知结果不重贴，证明与次数跨重启保留 | 由 cron 调用；人工恢复 `python feishu/bridge_cron.py recover <name> --bot <bot>`；仅接管旧版遗留草稿时加 `--adopt-draft`。详见 ARCH-150 §4.1 |
| `feishu/wmux_session.py` | 三 runtime 共用的 wmux 会话原语：spawn 新 workspace；创建超时按前后 ID 核对并只接管唯一匹配项，不盲重试；执行 registry 派生命令、pty_alive 探活 / close | （库 · 桥内部用） |
| `feishu/wmux_worker.py` | **通用独立 Worker 面板入口**：严格继承主 Session 的 `LINK16_AGENT_PROFILE`，在同一 workspace race-safe `split-here`；以 metadata 锁定 profile/worker/cwd/workspace，以 allow/deny 路径阻止多写者冲突，并提供 `plan/start/kickoff/probe/status/close` 与结构化 receipt | 先 `plan --id X --cwd <repo> --allow-write <path> --deny-write <ssot>`；通过后同参 `start`；再 `kickoff --id X --task-file <prompt>`；完成看 `status`，最后 `close --id X` |
| `feishu/bridge_outbox.py` | **v8 回传唯一发送引擎 drainer**：增量读 outbox → 按 route 发卡片/文字；长答案稳定分片并逐片 ACK，重启只补缺片；进度限流合并；持久化本轮在线文档并在 final 列出原始 docx URL | （桥 runner 起的后台 task） |
| **`/handoff [profile]`（飞书里发）** ⭐ | **`/close` 的进阶版：换一个全新 context，但让它先读懂历史再跟你对齐**。无参数保持当前账号，带 profile 时只从本机 effective registry 解析；在关闭旧会话前先检查 doctor 与该目标的实时额度。目标“满/问不到”就保留旧会话，列出本机 doctor 通过且有额度的账号，并用 `pick` 给自动候选中的推荐；推荐开关不限制主人显式指定其它已登记账号。通过后才关旧会话 → 起全新会话 → 注入最多 3 段 session、每段最近 20 条公开消息的有界上下文 → 汇报后停下等主人。失败 pane 与交接包仍可恢复。 | 在飞书里 @ 该 bot 发 `/handoff`、`/handoff cxp`（或 `/交接`） |
| `feishu/bridge_watchdog.py` ⭐ | **看门狗（全机 agent 会话保活与限额恢复）**：每 120s 扫全部面板；R1 API 错注“继续”，R2 短时限额在原会话等恢复并一次性唤醒、周额度到限才在同 runtime/同 profile 系列换号接手，R3 picker 等用户，R4 桥死告警。短时恢复点持久化在看门狗自身队列，触发即清，不建每天运行的 cron。**随桥整体 start/stop 起停**。详见 `docs/ARCH-160` | `python feishu/bridge_watchdog.py status [--verbose]`；`failover --bot X [--to <profile>] [--dry-run]`（仅周额度到限、同系列；先预演） |
| `feishu/desktop_open_service.py` | **Default 交互桌面 `open-local` 代理服务**：随 `bridge_watchdog.py` 后台线程常驻于 `Default` 桌面；通过 `feishu/_state/desktop-open/` 原子请求/回调 JSON 接收隔离桌面（如 `exebox-...`）的本地精确文件展示请求并回传窗口核验回执；拒绝 URL、UNC、glob 与可执行/脚本扩展名 | `python feishu/desktop_open_service.py status`（查看当前桌面与鲜活心跳） |
| `feishu/agent_quota.py` ⭐ | **查各账号还剩多少额度（实时·唯一真源）**：Claude 走 `api.anthropic.com/api/oauth/usage`，Codex 走 `chatgpt.com/backend-api/codex/usage`；两条线路自动择通。**绝不读本地缓存**；只有“够用/紧张”进入 `pick`，“满/问不到”均 fail closed | `python feishu/agent_quota.py`（表）· `--json` · `pick --exclude <profile> --prefer-runtime claude`（该切哪个号） |
| `feishu/network_route.py` | **下载/安装线路选择器**：对真实 URL 测 direct / 已配代理；`proxy-doctor` 会发现 Windows 系统代理和常见 mixed port，但只建议 `PROXY_URL`、不动 v2rayN/系统设置 | `proxy-doctor --url https://github.com/` · `probe --url <URL>` · `run --url <URL> -- <命令...>` |
| `feishu/machine_identity.py` | **新机前缀探针**：只读 Windows 厂商/型号/BIOS 年份，建议 `tb25` / `tuf19` 类前缀并检查 registry 冲突；不读序列号/UUID | `python feishu/machine_identity.py [--year 2026] [--prefix tb26]` |
| `feishu/profile_bootstrap.py` | **一次选号并登录**：列三平台工作/个人与全部已有编号账号，自动建立本机 registry/home、桥 hooks 与动态 wrapper，不安装私人配置；保留迁移和高级自定义入口 | `--choices --json` → `--select NAME --apply --login`；终端可 `--interactive`；高级 `--init-registry` / `--migrate-registry` / `--register-profile NAME`；`--doctor` |
| `.agents/skills/link16-init/SKILL.md` ⭐ | **首次安装一站式剧本（PLAN-1000）**：用户说「开始部署 Link16 / 初始化 / 把我的记忆导进来」就按它走——装依赖 → profile 登录 → 盘点已有记忆与活跃项目 → 勾选导入 → 按「机器代号-项目简称」建 2～3 只 bot → 验收；完成判据 = 私聊 bot 问「我在做什么项目、我有什么偏好」答得出来 | 在 Claude/Codex 桌面客户端或 CLI 里说「开始部署 Link16」；Claude Code 项目级薄壳在 `.claude/skills/link16-init/` |
| `feishu/context_scan.py` | **只读盘点本机已有 AI context**：`~/.claude`（CLAUDE.md/memory/skills/会话 cwd）、Claude 桌面版 Cowork 记忆（exe 与 MSIX 两种落点）、`~/.codex`、ChatGPT 桌面版（只报需导出）、下载目录里的官方导出包；再扫近 7 天活跃项目（git 提交/改动文件/Claude 会话三路打分）并建议 `<机器代号>-<项目简称>` bot 名（代号推不出用 hostname，不问）。只数不读、永不列凭据 | `python feishu/context_scan.py [--out feishu/_state/context-scan.json] [--roots DIR] [--days 7] [--top 3] [--json]` |
| `feishu/context_import.py` | **勾选式导入到所选 profile home**：CLAUDE.md/AGENTS.md 以带 `imported-from` 标记的独立段追加（同源同 hash 幂等）、记忆笔记补 frontmatter 进 `<home>/memory/` + MEMORY.md 索引、项目记忆按 slug 对拷、skills/commands 复制（feishu 跳过）、settings 只合并白名单偏好键、导出包 memories/projects 转记忆、conversations 抽近 90 天交 `claude -p` 蒸馏成 `imported-taste-*.md`（默认开）；永不复制 `.claude.json`/`.credentials.json`/`auth.json`/`.env`/sessions；每次写 receipt，`--rollback` 一键撤回 | `python feishu/context_import.py --profile <名> [--scan r.json] [--only id,id] [--skip id] [--no-distill]` 预览；加 `--apply` 才写；`--rollback --receipt <file>` |
| `feishu/windows_bootstrap.py` | **新机双层人话清单**：软件层检测 Git/GH/Python/Node/wmux/Claude/Codex/Kimi；三种 CLI 默认走官方原生安装器。Link16 层展示 profile/skill/hooks/名册/凭据/桥/cron/watchdog/注册监督/历史账本。只使用“将安装/已存在跳过/已验证/需要登录/需要人工确认”等用户状态；gstack 默认关闭 | `python feishu/windows_bootstrap.py`；确认后 `--apply --yes [--skip claude,codex,kimi]`（逗号列出要跳过的项） |
| `feishu/service_installer.py` | **Windows 常驻启动项事务安装器**：只管 wmux HKCU Run、唯一 `FeishuBridge-Autostart`、禁用 legacy watchdog task；plan 展示准确 before/after + digest，apply 绑定 digest，receipt 可 CAS rollback；不启停生产进程 | `plan` → 用户确认 → `apply --yes --expect <digest>`；撤回 `rollback --receipt <file> --yes` |
| `feishu/service_doctor.py` | **整机只读分层验收**：每项分别报文件存在/已配置/正在运行/已真实收发；检查 profile/skill/transport、名册凭据、wmux RPC、bridge/cron/watchdog 唯一实例与心跳、注册回调、历史往返 | `python feishu/service_doctor.py [--json]` |
| `feishu/bridge_doctor.py` | 机械自愈：outbox 三态诊断 + 卡→自动重启 drainer | `python feishu/bridge_doctor.py [--bot X]` |
| `feishu/bridge_stop_replay.py` ⭐ | **改 Stop 装配前后的退化闸**：拿真实历史 transcript 逐个终结落点重放「旧码 vs 新码」，判**新码有没有少发旧码发过的正文**（少发=退化 exit 1；旧码把已发过的又拼一遍=去重，不算）。baseline 自动从 git 取（`--baseline <ref>`·默认 `v0.12.1`），不用手工备份旧码。**改 `bridge_stop.py` / `jsonl_reply_extract.py` 前后必跑**——比「等一天看它还犯不犯」快、且覆盖全部历史形状 | `python feishu/bridge_stop_replay.py --transcript <session.jsonl> [--transcript ...] [--baseline <ref>]` |
| `feishu/bridge_resend_audit.py` ⭐ | **查「同一段正文被下一轮又发一遍」**（v0.12.2 事故的常备尺子·两台机同一把判据：同 anchor 连续出现且收尾卡逐轮变长；Codex bot 结构免疫→自动跳过）。**有发作 exit 1** → 可直接当巡航/CI 闸 | `python feishu/bridge_resend_audit.py`（全量）/ `--since 2026-08-17`（当闸）/ `--bot X --json` |
| `feishu/hooks/bridge_stop.py`+`bridge_posttool.py`(+pretool, codex) | Claude 与 `cli-legacy` Codex 的 hook producer；app-server Codex 会自动 no-op | （桥 spawn 的会话自动调） |
| `feishu/agy_events.py` · `feishu/agy_auto_continue.py` · `feishu/hooks/bridge_agy_hook.py` · `feishu/install_agy_bridge_hooks.py` | Antigravity CLI (`agy`) 飞书适配器、有界自动续跑与防死锁检查：env-scoped `hooks.json` 驱动路由锁定、`feishu-workline`、禁 `ask_question`、`milestone-v1` 进度卡、错误精确分类与终结回传（自动还原截断正文，严格剥离私有 `thinking` 与工具原文）；瞬时网络抖动按 5s/15s 退避最多原位续跑 2 次，已建立会话的中段瞬时 404（`Requested entity was not found`）按 5s 退避最多原位续跑 1 次（首调 404、显式缺模型、OAuth/401/429/400/崩溃绝不重试）；桥侧贴前检查兼容折行 `─` 分隔线、自动 `[0] Skip` 关闭评分条浮层并对持续受阻向主人发节流交互卡告警；同步维护 `~/.gemini/config/skills.json` | `python feishu/install_agy_bridge_hooks.py [--write]`；由 `profile_bootstrap.py --apply --profile agy` 统一部署与体检；单测 `tests/test_agy_auto_continue.py`、`tests/test_inject_busy_guard.py` |
| `feishu/codex_app_server_probe.py` · `codex_app_server_worker.py` | Codex typed-event 只读探针；app-server worker（官方 TUI `--remote` + observer）= **所有 Codex profile 会话的默认投递路**，typed commentary/tool 写进度、typed final 写答案，均不依赖账号 hooks | `python feishu/codex_app_server_probe.py`；生产由桥自动起（`agent_runtime.uses_app_server`·名册写 `codex_transport: cli-legacy` 才回退老路） |
| `feishu/jsonl_reply_extract.py` | 从 transcript 提回复（`last_turn_reply` / `extract` / `progress`） | （Stop hook 用） |
| `feishu/register_feishu_app.py` | **企业智能体一次注册**。官方 SDK 预填两种身份的文档与多维表格、消息与会议任务、低代码和 AI 权限，并保留联系人查询。安装会话在确认创建前核对企业发版规则；Monitor 核权限、入群、桥、认主及本人授权。 | `python feishu/register_feishu_app.py --name X --bot wsN --profile <profile> --cwd <目录> --group "<登记群>" --tenant-kind enterprise --background`；续接固定原 App ID。个人租户用 personal。 |
| `feishu/personnel_authorization.py` | **企业应用本人授权**。注册时请求并回读该应用的完整用户权限，核实主人及姓名。存量应用可按单项业务排查（支持 `personnel`/`docio-read`/`chat-read`/`meeting-read`）。 | 注册续接用 `--bot <bot> --registration-scopes --state <本次目录> --background`；单项检查可用 `--capability chat-read --check`，结果见 `status.json`。 |
| `.agents/skills/link16-proactive/SKILL.md` | 主动工作台入口。四种平台按登记的技能目录发现同一 SOP 和任务模板 | 新会话使用 `link16-proactive`，运行 `python feishu/profile_bootstrap.py` 查看本机安装状态 |
| `feishu/proactive_contacts.py`、`feishu/proactive_message_review.py` | 核通讯录实名、拟收件人、实际审核人和私聊，预览文本或原卡转发，凭原消息编号核验投递 | 两项均支持 `--help`，流程见 SOP-150 §4 |
| `feishu/proactive_taste.py` | 检查参照表行、原生采购卡和完整批次 | `definition-row`、`purchase-card`、`batch` 子命令 |
| `feishu/proactive_scanner.py` ⭐ | **Proactive 权限预检与极简验收工作台生成器（只读零外发）**：`--preflight-only` 一次核验全部 5 项免审 UAT + 本地 Chrome 飞书网页外发通道；正式运行过滤已回复与无关噪音，按 `docs/SOP-150-proactive-agent-loop.md` 输出高颜值本地验收工作台 HTML（飞书消息气泡草稿 + 飞书共享表 1:1 原貌预览 + Level 4 审批侧边栏直达链接）；配套跨机模板 `feishu/tasks/proactive-loop.yaml` | `python feishu/proactive_scanner.py --bot tb26-link16 --preflight-only`；刷新工作台：`--bot tb26-link16 --days 7 --actions-json feishu/_state/proactive/workbench.json --out-html <工作台.html> --out-json <数据.json>` |
| `.agents/skills/link16-browser-auth/SKILL.md` ⭐ | **Link16 无头浏览器自动授权与全舰队权限推齐 Skill**：独立于飞书业务 Skill，随 `profile_bootstrap.py` 自动铺到全部 4 平台（Claude/Codex/Kimi/AGY），指导智能体复用独立持久化无头浏览器 `link16-feishu-auto`（`type=chrome`，零弹窗、不占桌面 Chrome）执行自动点击授权与批量推齐，见 `docs/SOP-155-browser-auto-oauth.md` | 新会话触发 `link16-browser-auth`；底层 CLI 见下方 `feishu/feishu_oauth_auto.py` |
| `feishu/feishu_oauth_auto.py` ⭐ | **零手动无头自动授权与全舰队免审权限推齐 CLI**：自动复用 `link16-feishu-auto`（`type=chrome`，零弹窗、`--allow-restart-chrome` 彻底消失），核验全页 `OBSBOT寻影 + 朱镇` 身份后自动点击 `Authorize`、换票并回读验证；内置 `feishu-scope-levels.json` 硬过滤，绝不请求 Level 4 管理员审批权限 | `check`（查无头浏览器与登录态）；`approve-url --url "<URL>" [--bot X --device-code "<dc>"]`；`sync-scopes --from-bot tb26-link16 --all-roster [--apply]` |
| `feishu/send_as_user_web.py` ⭐ | **以主人本人身份发/回飞书文字与本地文件附件（网页端发 + API 回读验真）**：绕开企业 Level 4 `im:message.send_as_user`，经 `browser-act` 优先复用无头 `link16-feishu-auto` 并经 CDP 注入 `Notification` shim 根治无头消息页 `Error` 断页；支持可重复 `--file`（允许纯文件无文字），走原生 `+ → 本地文件` 经 CDP `DOM.setFileInputFiles` 零弹窗多选上传并在 `.file-upload-reconfirm-modal` 二次核收件人，内置右栏标题 + DM/群类型硬安全闸，发完自动 `lark-cli im +chat-messages-list --as user` 轮询回读文字与全部文件验真并强制关会话。默认 `--dry-run` 零发送，可加 `--probe-chat` 实机核验收件人而不发，**仅在主人明确确认具体草稿/文件后**才加 `--send` | `--check`（查浏览器就绪）；`--bot tb26-link16 --target-name "<人/群>" --target-type dm\|group --chat-id <oc_xxx> [--text "..."] [--file <路径> ...] [--probe-chat\|--send]` |
| `feishu/feishu_web_workbench.py` ⭐ | **飞书网页端三大 Level 4 域统一工具（假勤/考勤与假期余额、飞书邮箱、飞书 OKR）**：绕开企业 Level 4 `attendance:*`/`corehr:leave*`/`mail:user_mailbox.message:*`/`okr:*`，复用本机已登录 Chrome（`browser-act` `chrome-direct`）直读网页端内容并在 `finally:` 强制关会话；`attendance`/`okr` 纯只读，`mail --action send` 默认 `--dry-run`、**仅主人明确确认后**加 `--send` 发出 | `check`；`attendance --live`；`okr --live`；`mail --action list\|search --query "..." --live`；`mail --action send --to ... --subject ... --body ... [--send]` |
| `feishu/registration_monitor.py` ⭐ | **注册监督与首 bot 链接**：无现成 bot 也能读取短期授权交接；权限就绪后核账号实际启动、补起缺失桥并核连接，再提示认主；已有回调沿用稳定事件 | `links --job ID --watch`；`status --bot X`；`arm/run/cancel` 供注册器与排障使用 |
| `feishu/whoami.py` | **自查身份**：「我这个 Claude 会话对应哪个飞书 bot」（读 `FEISHU_BRIDGE_SESSION` env + 名册 + 会话记录 → bot/显示名/cwd/open_id） | `python feishu/whoami.py`（`--json`） |
| `feishu/rename_bot.py` · `feishu/bot_names.py` | **已有智能体改名**：专属后台链接、线上名称回读、运行/舰队名册显示名和历史别名同步；固定内部代号、凭据、会话与 cron，反重名/陈旧计划，写后回读及可恢复回执；通用名称解析由 bot_names 复用 | `plan --bot <原名/别名> --name <新名> --out feishu/_state/bot-renames/<操作>.json` → `apply --plan <文件>` → `verify --bot <新名>`；人工操作可 `watch --plan <文件> --background`；详见 `docs/SOP-125-bot-rename.md` |
| `feishu/registry.py` ⭐ | **查名册**：跨机 agent 目录（SSOT=`~/.claude-personal/link16/agent-registry.json`·不在本仓·见 README「两本名册」）唯一查询入口——所有 agent 有哪些名/在哪台机/分管哪个仓/open_id/某仓该通知对面谁拉。**别手 grep JSON、别读 SOP-120 人读表**。也导出 `name_for_open_id()`/`peers_for_repo()` 给桥修戳 + repo-sync 路由用 | `python feishu/registry.py`（全量）/ `peers <仓> --exclude-machine tb25`（路由）/ `resolve <open_id>`（→名字）/ `whois <名\|open_id>` |
| `feishu/bridge_scope_audit.py` ⭐ | **查权限唯一入口**：按 capability 查 bot 权限 + 缺权限授权链（官方 `/scopes`）；`--baseline` 按 SPEC-220 报每只 bot 的基线缺口并**只为免审批缺口生成开通链**；`--levels <scope>` 回答「这条要不要管理员审批」（读 `feishu-scope-levels.json`，官方 API 查不到这个属性）；`--reviewers` 查 app owner/审核人 | `python feishu/bridge_scope_audit.py --baseline`；`--levels drive:drive sheets:spreadsheet`；`--bot X --capability docs-text --json`；`--all-env` |
| `feishu/docio_cli.py` ⭐ | **飞书文档 IO 唯一入口**：`inspect` 解析链接 · `read --into` 读正文/表格/资源/评论与manifest · `edit-text` 声明式批改，自动生成最小文字补丁、全批预检、评论保护、逐处回读及续跑 · `write --patch` 结构XML/Sheet写回与独立核验，Docx结果不确定用 `--recover` 只读核对 · `share` 挂协作群 · `transfer-owner` 交给主人并回读 · `coverage` 覆盖判定 · `doctor` 权限诊断 · `profiles` 一致性校验。**身份按当前bot，显式 --as-user 才用主人授权，不借别的bot** | `python feishu/docio_cli.py --bot X read <url> --into <dir>`；`edit-text <url> --changes <JSON> --state <新目录>` 预演，同参 `--resume --apply` 执行/续跑；`write <url> --patch <JSON> --recover`；样例与停止条件见 SOP-140 §5 |
| `feishu/feishu-error-codes.json` | **失败归因表**：实测到的飞书错误码 → lane（scope 缺权限 / resource 没分享 / role 角色不够 / input 参数错 / network 网络）+ 官方原文 + 精确动作。没登记的码如实报「未分类」，不猜成权限问题 | 由 `docio_cli.py` 查表；新码实测后再登记 |
| `feishu/feishu-scope-levels.json` | **scope 等级快照（SPEC-220）**：1257 条 · level 3 可自助开通 / level 4 需管理员审批。已脱敏（无应用 ID、租户信息、单应用状态）。**审批策略按租户生效**——换租户按 SOP-140 §3 重抓，沿用别家快照会得到错误结论 | 由 `--levels` / `--baseline` 读取；刷新见 `docs/SOP-140` |
| `feishu/scope_level.py` | **企业租户A 企业租户专用的历史权限齐平/排障工具**；不是个人账号注册前置，也不是文档发送入口。`--new-app` 只补该企业 preset 的真实缺口，授权链过长度闸 | `python feishu/scope_level.py --new-app <app_id>`；`--json` |
| `feishu/reset_bot_identity.py` | **同名重建一只 bot 时，清掉上一个飞书应用留下的身份状态**（`owner` / `session` / `turn-route` / `delivery-state` / `answer-state` / `pending` / `watchdog-handoff`），**保住** inbound/outbox/outbound/receipts 这批按名字存的收发记录 + `outbox-hwm`/`stop-cursor` 两个防重发游标。默认 dry-run；`--apply` 也只是 move 进 `_state/_bot-reset-archive/`，不真删。`--refresh-openid` 补 `register_feishu_app` 幂等跳过留下的坑（重建后 `agent-registry.json` 的 open_id 不会自动刷新）。⚠️ `open_id` 是 per-app 的，不清 owner 文件会 `230013` → **消息投不出去**（2026-08-30 拆兜底后不再刷群，改为 receipts 记 `delivered=false`／`err`，重试到 `GIVE_UP_SEC` 放弃） | `python feishu/reset_bot_identity.py --bot X`；`--apply`；`--refresh-openid --apply` |
| `feishu/tenant_probe.py` ⭐ | **按 tenant key 判定 bot 的租户和共享 a2a 群**。只认租户 API 或当前 bot 群列表里的唯一 key；未知/多 key 就报 unknown，绝不按机器、bot 名或同机多数票猜 | `python feishu/tenant_probe.py`；`--bot X`；`--bot X --print-group`；`--json` |
| `feishu/capability_probe.py` | **按能力实测每只 bot 能不能做，并从飞书报错里挖出【可替代权限清单】**（解析 99991672 的 `One of the following scopes is required:`）。区分 `denied(scope)` 与 `denied(resource:*)`；默认跳过会生成云端资源的上传探针，必须显式允许 | `python feishu/capability_probe.py --doc <token> --media <token>`；`--alternatives`；`--allow-upload-probes`；`--json` |
| `feishu/bridge_feishu_probe.py` ⭐ | **飞书 API 调试探针**：读各 bot 真实消息历史 / 验真送达 / **一步读 a2a 群**（`--group`/`--chat`·不绕 DM·ARCH-140 §4 兜底读） | `python feishu/bridge_feishu_probe.py --all --recent 3` / `--bot X --verify "片段"` / `--bot X --group --recent 5` |
| `feishu/bridge_history.py` ⭐ | **查某只 bot 的完整本地收发时间线**：入站读 durable ledger；自动/主动出站合并 outbox + `bridge-outbound` ledger + receipts。只按非空 message_id 去重，同文不同 message_id 不误吞；分片按 part/total 可追查 | `python feishu/bridge_history.py --bot X --recent 40 --full [--feishu]` |
| `feishu/feishu_docs.py` | `send --doc` 底层：Markdown/TXT先编译布局，非PRD表格转原生字段列表；写后完整回读正文、链接、样式及结构，失败禁止纯文本降级/import绕闸。HTML/Office走import，另按对应流程验收。网络前先过全局策略闸，失败不发附件 | 全局 on：`python feishu/feishu_bridge.py send --bot X --doc <file>`；当前轮明确要求在线稿：追加 `--explicit-online`；同步到已有文档：`--update <URL>`（按顶层块比对，只改变化部分，回读核验；`--overwrite` 整篇重写；`--table-layout` 指定表格形态） |
| `feishu/doc_structure.py`、`feishu/doc_xml_structure.py` | 在线格式机械闸：原生Markdown编译与回读；docio XML更新绑定revision并全文回读，局部替换须有expected_document；另核comment-refs选中文字。不代替评论原身份检查、手机观感与视频播放验收 | 由 `send --doc` / docio受管写入调用；测试 `test_feishu_doc_structure.py` / `test_docio_xml_structure.py` |
| `feishu/document_access.py` | 所有新建文档共用 owner/链接/群权限检查，保留原创建者及目录，写后回读，不改密级；Markdown/HTML/媒体自动接入，Sheet/多维表格由docio create同次调用自动治理 | `python feishu/docio_cli.py --bot <创建者> govern <URL> [--apply]`；明确主人身份加 `--as-user <profile>`；仅用户明确 external 才加 `--external-reason <依据>` |
| `feishu/docio_create.py` | 原生Sheet/多维表格创建：固定当前bot凭据，预检认主与群，创建后自动转owner并回读三项；状态绑定输入与token，失败续原资源、不重建、不假报成功 | `python feishu/docio_cli.py create sheet|bitable --title "标题" --spec <JSON> --state <目录>`预检；`--apply`一次执行；`--resume`只修原资源权限；见SOP-140 §8 |
| `feishu/docio_comments.py`、`feishu/docio_edit.py` | docio内部评论保护与批改执行器：完整评论/回复分页，拒绝覆盖评论选区与带评论块，保留原ID/作者/回复/状态/关联；进程锁、身份/版本绑定、逐处持久回执，超时只读核对且不盲重发。原Markdown同步发现评论则导向此链 | **无独立CLI，不直接调库**；只用上方 `docio edit-text/write`。反例与续跑测试 `tests/test_docio_comments.py`，规范 SOP-140 §5 |
| `feishu/owner_card_guard.py` ⭐ | **发给主人的飞书消息强制交互卡片门禁（四平台共享）**：基于本机 `bridge-owner-*.json`、`bridge-session-*.json`、私聊入站记录与 `.env` 识别主人身份；对指向主人的所有出站入口强制执行 `user_text.require_text` 文本检查、表格感知分卡、`session_work` 工作行标题装配并以 Card 2.0（`msg_type="interactive"`）发出，严禁发出纯文本或建卡失败降级纯文本；放行 A2A `--to-agent` 协作、0 号位控制命令及非主人群文本 | 由 `send_feishu_msg.py`、`feishu_bridge.py`、`bridge_outbox.py`、`send_feishu_media/voice/file.py`、`proactive_report.py` 与 `feishu_rest.py` 自动调用；单测 `tests/test_owner_card_guard.py` |
| `feishu/send_feishu_msg.py` ⭐ | 主动发送消息入口（含 `send_agent_message` 共享回 peer 实现）：A2A `--to-agent` 与 0 号位控制命令走纯文字 + 真 `@`（同租户应用 API、跨租户 webhook 自动选择）；**目标命中主人身份时由 `owner_card_guard.py` 自动强制走 Card 2.0 交互卡片并禁止纯文本降级**。跨机常规派单默认零群探针，0 号位默认禁用 `--verify-start` 并接入 30 分钟探测冷却与 10 分钟群控滑动窗口门禁；请求 final 默认回请求方，active turn 阻止同 peer 双发，额外通知加 `--proactive`，关联回信用 `--reply-to <入站mid>`，支持 `--dry-run --json` 预检载荷 | `python feishu/send_feishu_msg.py --bot X --to-agent Y --text "..." [--reply-to ID] [--proactive]`；主人载荷预检加 `--dry-run --json` |
| `feishu/bot_control.py` ⭐ | **0 号位高层会话控制组合 CLI**：读取 `agent-registry.json` 的 `session_controls` 自查资格（`status`）；把「串行发令 → 本机监听入站回执 → 失败即停 → 汇总 JSON」压进一次调用，目标名大小写不敏感、单命令默认超时 60 秒。覆盖动态模型查询与切换（`models` / `set-model`，复用统一 `/model` 与 `/effort` 通道）、一键换号与启停（`switch`）及命令链（`run`）；全量接入 `zero_seat_guard.py` 的单目标 30 分钟冷却门禁（派单/探测/回复后 1800 秒内禁探屏）与 10 分钟群控滑动窗口硬上限（探针 ≤2、总群控 ≤6），默认禁用 `verify-start` 与批量多目标 `inspect` | `python feishu/bot_control.py status`；`inspect --target Y`（仅静默满 30 分钟后）；`models --target Y --json`；`set-model --target Y --model <名\|编号> [--effort <档位>] [--global\|--reset]`；`switch --target Y --account agy --close [--new]`；`run --target Y --cmd "/close"` |
| `feishu/a2a_delivery_guard.py` ⭐ | **四平台 A2A 防漏收守卫**：登记未结 A2A 原单，在桥入站失败、冷启首步报错退回空框（如 `agy` `Eligibility check failed: EOF`、`400 FAILED_PRECONDITION`、`404 NOT_FOUND`）或 60 秒零活动时自动幂等 `@peer` 回源告警；识别四平台运行态活标（避免 AGY 常驻底部 `>` 输入框误报），四平台 `[NO_REPLY]` 静默结单自动关闭追踪；续跑丢路由时自动回绑唯一未结原单；在 `send_feishu_msg.py` 拦截协作群无 `@` 或纯文本 `@bot` 漏收风险 | 桥与 `send_feishu_msg.py` 自动调用；单测 `tests/test_a2a_delivery_guard.py` |
| `feishu/a2a_anti_loop.py` ⭐ | **四平台群聊 `[NO_REPLY]` 静默结单、主人私聊 `p2a` 禁静默与后台 wakeup 防覆盖、双机 A2A 防回环熔断**：在 Claude / Codex / Kimi / AGY 钩子、观察器与 `feishu_bridge.py` / `bridge_outbox.py` 拦截群 `a2a`/`p2a-ext` 显式 `[NO_REPLY]` 静默结单并同步关闭 `a2a_delivery_guard` 未结追踪；在 `p2a` 主人私聊严禁静默或刷出字面 `[NO_REPLY]` 卡片（新回合强制 Stop 拦回重写，越限兜底发安全告警），并隔离同回合或后置后台任务/子智能体 `SYSTEM_MESSAGE` wakeup，确保其 `[NO_REPLY]` 绝不覆写、截断前序已生成的私聊正式正文；按发件身份标注 `bot=1`/`bot_card=1`，拦截 bot↔bot 礼貌短回执、重复正文与交互卡片连续互回熔断并写 `bridge-a2a-antiloop-audit-<bot>.jsonl`，豁免 0 号位认证控制命令回执（`control_reply`/`peer-command:*`）、真人与正常多步派单 | 四平台 Stop/PreInvocation 钩子、观察器与桥自动调用；单测 `tests/test_a2a_anti_loop.py` |
| `feishu/zero_seat_guard.py` · `feishu/hooks/bridge_zero_seat_pretool.py` · `feishu/check_group_bandwidth_fv.py` · `feishu/check_zero_seat_report_fv.py` ⭐ | **四平台 0 号位防自做约束、30 分钟冷却门禁、群带宽与二元验收产物 Formal Verification**：按 `session_controls` 动态识别 0 号位总控，在四平台 `PreToolUse` 钩子与发信/控屏 CLI 同步拦截越界自做、常规 `--verify-start`、批量 `inspect`、30 分钟冷却内重复探屏及 10 分钟群控滑动窗口超限（状态落盘 `feishu/_state/proactive/<bot>/probe_cooldown.json`）；`check_group_bandwidth_fv.py` 审计群带宽与对齐度；`check_zero_seat_report_fv.py` 接入 `proactive_report.py`、`owner_card_guard.py` 与四平台 Stop/outbox 门禁，强制每项汇报末尾落明确 `✅`/`❌` 与加粗本机真实可点路径、拦截 `scratch/` 冒充交付、未改在线却贴在线链接、重复「二元验收状态」章节及 `❌` 缺 ETA/拍板条件，均自报 `covers`/`caught`/`judge` | `python feishu/zero_seat_guard.py probe-status --bot tb26-baseball`；`python feishu/check_group_bandwidth_fv.py --bot tb26-baseball --self-test`；`python feishu/check_zero_seat_report_fv.py --self-test`；单测 `tests/test_zero_seat_guard.py`、`tests/test_zero_seat_bandwidth_fv.py`、`tests/test_zero_seat_report_fv.py` |
| `feishu/table_review_lint.py` · `feishu/file_annotation_lint.py` · `.agents/skills/link16-table-review/` ⭐ | **表格/PRD 评审改动样式与全文件禁注释 Formal Verification Lint（SOP-153，四平台共享）**：校验本地评审 HTML（顶部 `.review-banner` 锚点索引、修改格上旧下新暖黄高亮、绿增红删）、全文件禁写注释与解释语（代码 `CODE.COMMENT`、HTML 注释 `FILE.HTML_COMMENT`、正文 `FILE.ANNOTATION`、规格格 `TABLE.CELL_ANNOTATION`，仅作用于文件不误拦对话回复）、HTML 表格单元格结构与冗长门禁（`TABLE.CELL_INSTALL_PROSE` / `TABLE.CELL_UNBULLETED` / `TABLE.CELL_VERBOSE` / `<td>` `LIST.INLINE`）与对话逐条对照单（`LIST.INLINE` + 旧→新 + 依据），自报 `covers`/`caught`/`judge`；`link16-file-check` 自动联动 | `python feishu/table_review_lint.py html <review.html> --require`；`cells <spec.html\|md>`；`chat <reply.md> --with-text-lint`；`python feishu/file_annotation_lint.py <file>`；经 `profile_bootstrap.py` 自动分发至四平台 |
| `feishu/session_work.py` ⭐ | **每只 bot 的「工作行」与逐 turn 回执闸**：入站先建 `pending`，机械触发 repo-owned `feishu-workline` 让 LM 选择 `keep / replace / progress`；普通工作卡只在 `ready` 后出站。pending 超过 120 秒会自动改为红色故障标题并放行，Stop 缺回执也按两次修复失败处理，避免正文永久堵塞。语义字段只有 `project / task / progress`，身份、route、turn key、revision、状态、配色和摘要均由桥填写；旧 `set` 保持兼容，`/new` `/clear` `/cd` 自动清。机制见 ARCH-110 §2.6.1 | `python feishu/session_work.py decide --turn-key <key> --action replace --project TC101P --task "给 TC101P 的 PRD 补可行性章节，交付改好的 PRD.md" --progress "找素材 ✅ → 写帖子 🔄 → 得出结论 ⏳"` · `set` · `show` · `clear` |
| `feishu/send_feishu_file.py` ⭐ | 发**文件本体**附件（仅用户本轮明确要“附件/原文件”时；默认交付走在线文档） | `python feishu/send_feishu_file.py --bot X --to oc_群 --file <f>` |
| `feishu/send_feishu_voice.py` ⭐ | 发**可拖进度条语音**（带 duration；仅用户本轮明确要“语音条”时，其余音频走 `send_feishu_media.py`） | `python feishu/send_feishu_voice.py --bot X --audio <a> --text "说明"` |
| `feishu/send_feishu_media.py` ⭐ | 新建或往已有文档插入原生图片／音视频，超过20MiB自动分片；同一入口可逐项验证真实页面，失败不发信；已有文档正文和权限保持，见 SOP-141 | `python feishu/send_feishu_media.py --bot X --media <m> --publish-only --receipt <新的JSON> --verify-out <新目录>`；已有文档加 `--document <docx URL/token>`，位置加 `--parent-block <id> --index <0起>`；本轮在线覆盖加 `--explicit-online` |
| `feishu/verify_media_doc.py` | 在真实飞书文档点击播放、跳转并记录下载事件；手机浏览器模拟不冒充真机App实测 | `python feishu/verify_media_doc.py --url <url> --block-id <id> --file-token <token> --media <文件> --out <新目录> --mobile` |
| `feishu/feishu_rest.py` | 飞书 REST 原语（api/tenant_token/send_msg · 纯标库绕代理） | （feishu_docs/media/voice 内部用） |
| `feishu/agent-profiles.local.json` · `feishu/agent_profile_cli.py` · `feishu/agent_runtime.py` | 本机 effective profile registry（gitignored）+ 公共 launcher：主 session/独立 wmux worker 都只传 `LINK16_AGENT_PROFILE`，由 registry 派生 runtime/home/driver；`session_search.preferred_profiles` 是历史 Session 首轮搜索集合的唯一真源 | `python feishu/agent_profile_cli.py list`；`platforms`（Link16 支持的智能体平台 × 本机安装与账号）；`doctor --profile <profile>`；`run --profile <profile> --cwd <repo>` |
| `feishu/agent_update.py` | 三 runtime 调用官方 updater、按程序互斥并回读版本。Codex 版本检查最多等 5 秒。发现新版即进入安装阶段，可在 0% 等待准备。更新器首次响应、下载或安装阶段推进、文件增长都会重置等待。Codex 安装连续 120 秒未观察到新进度才结束，Claude/Kimi 沿用 5 秒。有进展时不限总时长。桥/CLI区分已最新、跳过升级、版本未验证和升级失败；检查不可用不冒称已最新或升级失败，锁忙使用已装版启动；控制命令可取消启动。Windows Codex只调用官方standalone；更新子进程按真实包布局定位安装home，不把账号home传成安装home，不改变会话身份；旧npm返回 `migration_required`。只读探针不触发；`LINK16_AGENT_UPDATE=0` 紧急绕过 | 新 session 自动执行；查回执 `python feishu/agent_update.py status --profile <profile>`；手动检查 `ensure --profile <profile>` |
| `$find-session` · `$session-xray` | 用户级跨 Runtime 恢复链：前者用原话定位 Claude/Codex Session，后者对白盒时间线、工具、协作与 Link16 投递证据分源复盘。默认先查 registry 指定的 `cc / ccp / ccp2 / cxp / cx`；没有原始正文命中才回退其他已注册且本机存在的 profile | `python "$HOME/.claude-personal/skills/find-session/scripts/find_session.py" "<原话>" --show 1`；`python "$HOME/.claude-personal/skills/session-xray/xray.py" <session-id> --out <report.md>` |
| `feishu/bridge_env.py` | 跨机路径解析（.env/名册/wmux-rpc） | （库） |

> 🧭 **喊别的 bot 被拒「没有它的飞书凭据…拒绝猜」时怎么办**（2026-08-20 实证 · tb25↔tuf19）
> 判据是【**发送方本机 `.env` 里有没有【目标】的凭据**】—— **不是**「跨不跨机」。
> 要算「我和它都在哪个群」，得用**目标自己的**凭据去查它在哪些群；本机没有 → `_groups_of()` 返 `None`
> → `shared_group()` **fail closed 拒绝**（这是对的：旧版会把「查不了」当「不在任何群」，静默发进发送方的
> 唯一群、@ 一个不在群里的 open_id，还打印 `✅ 已发` —— 典型的「跑了、没报错、什么都没送到」）。
> **解法二选一**：① 本机 `.env` 补上目标的凭据（`envsync` 同步过来后就自动能用了）
> ② 显式 `--in <oc_群id>` 指定一个它确实在的群。共享群 = `oc_00000000000000000000000000000001`。
>
> ⚠️ **别用飞书群成员 API 判断某个 bot 在不在群里** —— 它**只列人类成员，机器人一个都不返回**。
> 实测该群 `members` 只返回 1 个人（主人），而真实机器人数在 **`bot_count` 字段 = 53**（= 名册全员）。
> 拿 members 当 oracle 会得出「没有共同群」的错误结论（我 2026-08-20 就被骗了一次）。

## 🟢 wmux —— 面板驱动层（`wmux/`）

| 工具 | 职责 | 怎么调 |
|---|---|---|
| `wmux/wmux-rpc.js` | **wmux daemon JSON-RPC 客户端**（带 token+workspaceId，每次报 `clientName: link16-agent-infra`；`workspace.new/close/focus/current` 走官方 `wmux` CLI）：`panes`/`surfaces`/`read`/`send`/`key`/`enter`/`split-here`/`close`/`rpc` · 裸 `pane.split` 已禁 | `node wmux/wmux-rpc.js read <pty>` / `send <pty> "..."` / `close <pty> --allow-ws <id>` |
| `feishu/wmux_identity.py` | 把 `link16-agent-infra` 登记进本机 `~/.wmux/config.json` 的 `mcp.firstPartyClients`（wmux ≥3.64 不登记就拒绝桥的调用）；`windows_bootstrap --apply` 自动执行，preflight 检查 | `python feishu/wmux_identity.py`（只读）/ `--apply`，然后重启 wmux |
| `feishu/wmux_worker.py probe/kickoff/status` | **通用确切信号**：判面板死活靠 side-effect marker，派活靠 spinner，完成靠结构化 receipt；不信空闲 banner read | `python feishu/wmux_worker.py probe --id X` / `kickoff --id X --task-file task.md` / `status --id X` · 见 `docs/ARCH-010 §8` |

> ⚠️ **xhs 巡航专属、不在本仓**：`spawn_worker.py`（写帖角色/lease/N+3）、`check_pane_layout.py`——那些是 xhs 自己的工作负载、只是用 wmux，留在 xhs。
> （`watchdog.py` 是**半个例外**：代码在 xhs，但它的**限流自愈**职责是全机的 → 见下面「机器级常驻服务」。）

## 🖥️ 机器级常驻服务（两个运行服务 · 一个计划任务）

这台机上「无人值守也能干活」靠**一个计划任务**（桥）——看门狗 2026-08-20 起挂在桥的生命周期上，
**不再需要自己的计划任务**（它因此也不需要知道自己装在哪，跨机路径问题从源头消失；
旧的 `AutopilotWatchdog-Autostart` 正是写死路径、2026-08-17 在 TB25 装不上，现已 Disable）。
装机步骤见 [`docs/SOP-100-new-machine-setup.md §9`](docs/SOP-100-new-machine-setup.md)。

| 服务 | 计划任务 | 它保证什么 · 它管不了什么 | 查活 |
|---|---|---|---|
| **飞书桥** | `FeishuBridge-Autostart`（登录+1min） | 保证**消息进得来、面板开得出**。管不了会话开出来之后卡住 | `Get-ScheduledTaskInfo FeishuBridge-Autostart`（`LastTaskResult`=0）· 进程数应 == 名册 bot 数 |
| **看门狗** | **不需要单独配** —— 2026-08-20 起随飞书桥整体 `start`/`stop` 起停 | 保证**卡住的会话被捞回来**：每 120s 轮询全部 workspace 全部面板，按规则表处理 API 错 / 撞额度上限 / picker / 桥死。**全机所有 session agent 一视同仁**（xhs 只是被管对象之一） | `python feishu/bridge_watchdog.py status`· 日志 `feishu/_logs/watchdog.log`· 进程数应 == 1 |

- **代码位置**：桥 = 本仓 `feishu/feishu_bridge.py`；看门狗 = 本仓 `feishu/bridge_watchdog.py`。
  > ⚠️ 2026-08-20 **推翻**了此前「看门狗故意不搬、留在 xhs」那条决策（主人拍板 · 理由是 go public：
  > 仓分给别人之后，「谁来管各个 session 的保活 / 限流 / 切号」必须有主，**不能再揉在两个仓库里**）。
  > `xhs-card-gen/_autopilot/watchdog.py` 现在只剩**写帖巡航监工**（卡死检测 + 里程碑播报），由 xhs 自己管。
  > 迁移记录见 `docs/PLAN-931`，运行时真源见 `docs/ARCH-160`。
- **看门狗死了怎么办**：`python feishu/bridge_watchdog.py start`（幂等·会先顶掉残留）；
  或整体重启桥，它跟着起来。

---

## 🧰 机器级 agent 工具链（桥不依赖 · 但缺了不报错，只会当场降级）

装了桥的机器上，agent 干活还要用一批**不在桥运行路径上**的工具。它们的共同特点是
**缺了桥照样跑、没有任何报错**，只在 agent 真要用时当场降级走回退路径——所以最容易漏配。

| 工具 | 干什么 | 装 / 验收 |
|---|---|---|
| `jina-cli`（用户可选） | 单页抓取：URL→markdown（能啃 SPA）+ search / embed / rerank；桥本身不依赖 | 仅在用户明确选择时安装 `feishu/requirements-agent-tools.txt`；失败不得阻塞 Link16 部署。见 [`docs/SOP-100 §2.1`](docs/SOP-100-new-machine-setup.md) |

> 这类非核心工具只能显示为 opt-in，不能混进桥的“安装完成”判据。

## 🧩 维护者可选增强（不属于 Link16 基线）

- `$agent-profile-governance`：维护者自己的完整用户规则/skills 治理；其 `scripts/profile_lifecycle.py` 是 Claude/Codex/Kimi 账号 create/remove/status 的确定性入口，完整合同见用户级 SOP-010；只有出现“账号可用但禁止自动选号”的真实需求时，才增加窄范围 `auto_failover: false`。
- AnySearch、Jina 轮换器、align/push/pull 等个人 workflow：由各用户自己的配置仓决定，Link16 不安装也不验收。
