---
doc_type: ARCH
doc_id: ARCH-110
title: 飞书桥：@bot 注入、v8 回传链、多 bot 模型与自愈
status: active
url: ""
purpose: 解释一条飞书消息如何变成本机 agent 会话里的一次执行，以及执行结果如何回到飞书。
owns:
  - "@bot → 会话注入的完整链路"
  - 回传 v8（hook → outbox → drainer）的事件驱动模型
  - 入站消息持久账本与历史合并边界
  - 回复呈现形态：互动卡片、进度合并、长文分条、必达兜底
  - 多 bot 一进程一长连接的模型与会话重生
  - 注册人工步骤的持久监视与跨 runtime 唤醒
  - 路由元数据信封（DM 回主人 vs 群回群）
  - 媒体与在线文档通道
does_not_own:
  - 注册一个 bot 的操作步骤（见 SOP-120 / SOP-121）
  - 装机步骤（见 SOP-100）
  - agent 之间怎么对话（见 ARCH-140）
  - 定时派活（见 ARCH-150）
  - profile 怎么选（见 ARCH-120）
read_when:
  - 改动 feishu_bridge.py 或回传链任一环
  - 飞书侧收不到 / 回复格式不对 / 卡片不更新
  - 要理解某条消息为什么回给了这个人
last_reviewed: 2026-11-19
---
# ARCH-110 · 飞书智能体桥（tb24-xhs-autopilot 等 · owned-session 多智能体）

## 服务启停与 Windows 查询合同（v0.22.1）

### 智能体显示名与固定内部代号

飞书应用身份由 App ID 和凭据确定；`bridge-bots.local.json` 的 `name` 是固定内部代号，
用于进程、owner、会话、outbox、去重游标与 cron 的状态寻址。普通改名不迁移这些状态。
`display_name` 是经线上回读的当前显示名，`at_name` 与它一致，`aliases` 保留以前使用过的名称；
运行名册与舰队名册同时保存名称字段，`app_id_env`、`app_secret_env` 和 `send_key` 保持原映射。
`bot_names.py` 在用户 CLI 边界把显示名/别名解析成固定内部代号，冲突直接失败；
`registry.py` 对舰队名称提供相同规则。发送者身份与去重仍按固定内部代号校验。
执行与恢复只认 [SOP-125](SOP-125-bot-rename.md)，不因线上改名强制重启生产桥。

### 服务控制

`bridge_process.py` 是桥、cron、watchdog 的共用进程控制入口。查询结果区分合法进程列表、已确认空表与未知；PowerShell 必须返回成功标记及合法 JSON，非零退出、错误输出、超时和坏数据都不能当成空表。15 秒失败后使用 45 秒窗口重试，耗尽则命令失败。

每个 bot 桥以 `bridge:<bot>`、守护以 `cron` / `watchdog` 为身份，持有操作系统文件锁到退出。锁位于当前 Windows 用户的 `~/.link16/service-locks`，不随 runtime home 或 checkout 分叉；这不提供跨 Windows 用户互斥。`run` 无权替换旧实例；`start` 在控制锁内查询、停止旧实例并等待退出，再启动新进程。桥启动验收同时要求服务锁 PID 与 `bridge-control-v1` 的实际连接就绪记录匹配；只有进程出现或持锁不能算连接成功。

`stop` / `start` 立即生效（2026-09-24 主人定：让关就关、让重启就重启）。空闲或正在处理的桥收到 `bridge_control.py` 写入的停止请求后自行退出，3 秒内没退就直接结束进程；启动中、重连中或没有协作接口的桥直接结束。收件箱在确认接收前已落盘，强停不丢消息，未完成的待办由新桥续接；停止后控制记录标为 `stopped`，看门狗不会把它当崩溃拉起。

登录任务和终端共用原来的 `start` 命令。终端将重启交给 Windows 管理服务 WMI 创建的后台进程，交接后只显示日志和退出结果。后台进程负责停旧、启新并核对服务锁和飞书连接；关闭终端或按 Ctrl+C 后仍会继续。`--bot X` 只刷新指定 bot，`--only-missing` 只补缺失服务。桥、cron 和 watchdog 的 `run` 入口在获取服务锁前检查实际父进程，终端直接调用会提示使用 `start`。

飞书 `/close` 创建进度卡后把卡片 ID 记入该 bot 的持久收件库。取得关闭结果后，桥先保存结果，再编辑原卡。若编辑未送达，后台继续更新同一张卡。若桥在结果保存前中断，重启后原卡会显示“未取得完整关闭回执”，恢复过程只核对回执，以免影响后来新开的工作区。

连不上飞书（DNS、网络、握手失败）时桥不设超时、不自己 stop 重开，交给飞书 SDK 无限重连：首次连接和运行中断线都一样，间隔为 SDK 默认 120 秒加 0–30 秒随机抖动，连上后改用服务端下发的间隔。桥进程在等待和重连期间一直不退出；`start` 超过验收时限仍未连上时只提示“进程在自动重连”，照常拉起看门狗和 cron。桥只订阅 SDK 的 `reconnecting` / `reconnected` 事件：断开超过 60 秒，且抢到全机提醒名额（`bridge-outage-alert-*.lock`，整台机器 30 分钟一次）时，用 REST 纯文字发一条断开通知，恢复后由同一个桥再发一条；每次重试和其他 bot 都不发。自己 stop 再重开同一个 channel 会让 SDK 旧线程留下第二条长连接（09-24 baseball-6 实证），所以不这样做。主循环其他未预期异常立刻 `os._exit(1)` 并记 `failed`，不再让 SDK 线程把进程吊成收不到消息的僵尸；看门狗 R4 每轮对本机名册里没有进程、最新记录又不是 `stopped` 的 bot 单独重启，5 分钟冷却，30 分钟内 3 次仍起不来就停手只报一次。

整体 `stop` 先持有桥和两种守护的控制锁，取得合法快照，再停止桥，最后停守护；查询失败没有服务变动，桥停止失败保留守护。部分停止失败必须报错，不能声称全停成功。单 bot 启停不动其他 bot 或守护。进程匹配检查脚本参数与 `run`，不以命令行包含文件名来误杀测试或查询进程。

这些操作只刷新桥和守护进程，已有 agent 会话通过持久状态继续复用。旧代码不认识新锁，首次升级须受控替换旧实例；该限制不能用重试超时掩盖。

> **职责**：Publisher 手机/飞书 ↔ 电脑上 Claude 会话的**双向对话**。每个智能体（bot）= 飞书群里一个**常驻身份** + 桥**自己托管的一个 wmux 会话**。你在手机上 @ 它，它就把活交给它在电脑上专属的那个 Claude。
> **取代**：历史 `ARCH-100-orchestrator.md`（Telegram · 需代理 · superseded；该旧文件已移出活跃文档树）。
> **本文档涵盖**（飞书相关问题先来这里找）：① bot 怎么收你的话、怎么把活交给电脑上的 Claude（§2）② **回复怎么回到飞书（v8 · hook→outbox→drainer · 2026-06-16 重构）**（§2.5）③ **回复用什么格式发给你**——飞书互动卡片 / 进度合并 / 长文分条 / 必达兜底（§2.6）④ **怎么监控、出问题去哪查日志**（§2.7）⑤ 自愈/配置/验收（§3-§5）⑥ bot 的自助能力（§7）⑦ **多媒体通道：你发图/文件 ↔ 我发图（§2.9）** ⑧ **在线查看：本地 md/HTML → 飞书云文档链接（§2.11）**。
> **状态（v8 · 2026-06-16 已部署 + 真机验证）**：回传从「轮询 jsonl + 单线程发送」重构为 **hook→outbox→drainer 事件驱动 push + doctor 机械自愈**（§2.5）——根治长 turn 队头阻塞 / 10min 卡片死 / autopilot 永不结束 / background-shell 唤醒轮丢失 / 补发淹没。早前（2026-06-15 P140）：**owned-session 多 bot 已实现跑通**（每 bot 一进程一飞书长连接 · 会话死自动重生 · 桥重启自恢复）。本轮（P140）补齐并上线三件生产级能力：**① 回复用飞书「互动卡片」流式发**（实时进度 + 最终答案 + 过程小结·§2.6）**② jsonl 钉死防串台**（多会话同目录不再读错文件·§2.5）**③ 必达发送 + trace 日志监控**（四级降级绝不丢 + 每道闸有痕迹·§2.6/§2.7）。
> **启动**：`python feishu/feishu_bridge.py`（裸跑即把所有 bot 各起一隐藏进程后台常驻 · `stop`/`status` 管理）。
>
> ⚠️ **2026-06-28 切流后更新（详见 CHANGELOG v0.2.0）**：① 注入标记格式已改为 `[飞书_from_<发>_to_<收>]`（下文多处仍写旧 `[飞书-<bot>]`·语义同·hook 兼容两者）② 回信路由改 **per-turn**——a2a(群)消息回【群】发**纯文字+@**(非互动卡片)、p2a/DM 才发卡片 ③ 本机(machine-a/D:)现 **17 bot**、跑 `link16/feishu`、开机自启已配。本文标题/「6 bot」/「不开机自启」/「互动卡片发回」等为**抽离前旧述·待整体校订**。

---

## § 1 · 两个发信身份（喇叭 + 智能体 · 永不合并）

```
你的飞书群
├ ~~机器人「xhs-card」 = notify.py(webhook) 群喇叭~~ · **2026-08-30 整条拆除**（见 §兜底）
│    瘦身后只发: 真告警(卡死/限流自愈/桥挂/escape) + 关键里程碑(ready/发布页铺好/已入库)
│    砍掉: 每小时巡检 + 逐条进度  →  想知道进度就「@ 智能体问」
└ 智能体「tb24-xhs-autopilot」等(可 N 个) = feishu/feishu_bridge.py · 飞书 SDK · 双向对话
     每个 bot 托管一个「桥自己开的」wmux 会话(下面 §2)
```

- **为什么两条线不合并**：喇叭必须**独立于智能体**。智能体是 LLM——会卡死、会限流；喇叭是纯脚本兜底——**智能体病了，喇叭还能喊你**。看门狗的告警也走喇叭（见 ARCH-310）。**智能体 = 主交互入口；喇叭 = 兜底播报。**
- **瘦身原则**：喇叭只发「你必须立刻知道」的（出事了 / 该你下场了）。所有「进度类」都不再主动推——你想知道，@ 智能体问一句即可。

---

## § 2 · 智能体核心机制（owned-session · 桥自养会话）

每个 bot 的生命周期，桥全包：

| 时机 | 桥自动做什么 |
|---|---|
| **首次 @它 / 它没有会话** | `workspace.new {name}` 建一个**专属 workspace**（自带 bash 终端）→ **分行发 `bash` → `cd "<cwd>"` → claude 启动命令·每行读屏探就绪再发下一行**（§2.12）→ `surfaces` 找到这个新面板的 pty → 记进会话注册表。桥先回一句「正在为你起会话…稍等」 |
| **之后 @它** | 把你的话注入那个会话（**你的输入打头·末尾缀 `[飞书-<bot>]` 标记**·标记移末尾是为了不挡你直接发 slash command）→ 会话 hook(Stop/PostToolUse) 写 outbox → drainer 读 outbox 用飞书互动卡片发回（§2.5/2.6） |
| **会话死了**（你手关 workspace/面板 · 或**关机重开/重启 wmux 致 claude 死但 pty 被恢复**） | 下次消息 `_reuse_check` 三道闸判：pty 没了 / **daemon 重启过(指纹变)** / agentName 死壳 → **自动关掉死壳重生**，不用你管（§2.14） |
| **桥进程被你关、重开** | 单实例锁顶替旧的 + 重连飞书 + 读注册表：daemon 没动则 pty 活就复用（指纹匹配）、daemon 重启过 / 死壳就重生 |

- **会话注册表（每 bot 一个文件 · 多进程无 race）**：`_autopilot/bridge-session-<bot>.json` = `{workspace_id, pty, jsonl}`（桥自己写自己读 · `jsonl` = 这个会话钉死的 transcript 路径·见 §2.5）。另有 `_autopilot/bridge-owner-<bot>.json` 记 owner。**这取代了旧的 `supervisor.pty` 单指针**——bot 绑的是「桥自己造的会话」，不是「猜哪个总控」，所以永远指得对、不会指到忙总控。
- **彻底删掉**：`supervisor.pty` 认领、`register_supervisor.py`、wsid8 pty 文件、「🛌 没人认领总控不在岗」那套——owned-session 下不需要。
- **斜杠命令**：桥**只拦截下面这 8 个自己的命令**；**其余任何 `/xxx` 一律 verbatim 透传进会话**（当 Claude Code 自己的 slash command·见末条）：
  - `/clear` → 给会话发 `/clear` 清空上下文（面板留着）
  - `/cd` → **像文件浏览器一样在目录树里走**（2026-06-18 重构 · 配置 `feishu/bridge-cd-bookmarks.json`）：
    - **无参 `/cd`** = 列【bot 当前所在目录】的全部直接子目录 + 编号 → **你回一个数字就【选中】那个目录**（手机零打字 · 不过滤 · dotfolder/归档全列）。**⚠️ 懒启动（2026-06-26）：回数字只是【选中目录·不立刻起会话】**（`_do_cd` 关旧会话 + 把目录暂存进注册表 `cwd`、清掉 runtime 字段、**不 spawn**），真正起会话推迟到你发【下一条正式消息】时由 `on_message→ensure_session` 在该目录冷启。「当前目录」= 会话注册表 `bridge-session-<bot>.json` 的 `cwd`（每次 spawn / `/cd` 都写）· 没有则 bot 默认 cwd（仓库类 bot = 本仓库根 · config 类 = 其配的 cwd）。回数字的消费在 `on_message`：上条 `/cd` 把「编号→路径」存进 `bridge-cd-pending-<bot>.json`（15min 有效），下条纯数字命中即【选中暂存】；回非数字 = 改主意，清待选照常处理。
    - **`/cd ..`** = 回上一级。
    - **`/cd <名字 或 路径>`** = 跳转。解析优先级：当前目录的直接子目录（`/cd compass` 从 Yoach 直进 `Yoach/compass`）→ 书签（`post`/`xhs`/`yoach`/`lab`/`personal` · 大小写不敏感）→ `search_roots` 全局模糊搜（唯一命中直进 · 多个列编号回数字）→ 绝对路径。
    - **路径跨机 token**（绝不写死盘符/用户名 · 遵 CLAUDE.md 跨机铁律）：`$PROJECT`=本仓库根 · `$VIBECODING_ROOT`=各机 VibeCoding 根 · `~`=各机 home · 加载时展开。`bookmarks`/`search_roots` 只服务「跳到别处」（无参列当前目录用不到它们）。
    - **自愈重生保留当前目录**（2026-06-24 · 与 `/account` 临时号自愈保留对称）：会话死掉自动重生时 `ensure_session` 在**注册表 `cwd`**（`/cd` 过的目录）起，不再无脑回名册默认；注册表无 `cwd`（首次 / `/close` 清过）才回默认。
  - `/screen` → 读屏看现场
  - `/stop` → `ctrl+c` 打断当前 turn
  - `/close` → 创建一张「已收到，正在关闭」卡片，再 `workspace.close` 撤掉该 bot 会话、清注册表（含临时 cwd），**更新同一 message_id** 为完成或失败；不另发第二张完成卡。完成仍以工作区消失为准，下次 @ 用名册默认账号与目录重建。更新失败只有限重试原卡并留诊断，首次发送结果未知也不新建补发，防止重复卡片。
  - `/new`（2026-07-07）→ **起一个全新【空】会话·不注入任何文本**。把「起会话」和「注入内容」拆开：以前必须发一条【有内容】的消息才会起会话（且那条内容被注进去）；`/new` 让你先起个空的、再自己发消息喂它。与「正常发消息起会话」**同一 spawn 路径**（`ensure_session` eager 冷启），唯一区别是不缀文本、不注入 → 起好停在就绪 `❯`。**起在名册默认账号 + 默认目录**（与 `/close` 一致：先 `reset_account` 回默认号 + `clear_session` 清掉 `/cd` 过的 `cwd` → `current_cwd` 回默认目录·撤掉临时 `/account`/`/cd`·主人拍板 2026-07-07）；有活会话则先 `workspace.close` 关旧的再全新 spawn（名副其实「新的」）。实现 = `/close` 的「reset_account + clear_session」+ eager `ensure_session`（不注入）。
  - `/account <profile> [目录]` → **切登录账号 = 直改该 bot 的持久 `profile`**（2026-07-31 起写 `bridge-bots.local.json`；`/close`/整桥重启仍落在新 profile）。带参数切换时先回即时受理，再跑 Link16 doctor，成功才关旧会话；失败不改变当前会话。可选值来自 `agent-profiles.json`，当前含 `cc/ccp/ccp2/cck/ccw/ccw2/ccw3/cx/cxp`（`/acc`、`/账号` 同义）。
  - `/help` → 列全部命令 + `/cd` 书签清单
  - **`/effort medium|high|xhigh`** → Codex 使用所选 Link16 profile 保存的模型，桥驱动当前空闲会话的 `/model`，核对底部实时状态、`/status`、选择器 current 标记和切换回显后才报告成功；无会话则保存为新会话首回合设置。用户明确要求“选用合适 effort，自己调整”时，桥在注入任务前运行只读 Codex 预判断并执行同一切换核验。Claude 转交原生命令；Kimi 无已验证逐回合路径时明确拒绝。群聊受主人/授权闸约束，迟到超过 120 秒的命令不执行。
  - **其余任何 `/xxx`**（`/resume <name>` / `/rename` / `/model` / `/compact` …）→ **原样转发进当前 profile 会话**（verbatim·**绝不缀 `[飞书]` 标记**）。桥回一句「⏎ 已转发」。需会话已存在（先发句话起会话再发 slash）。
- **飞书补发的过期命令不执行（2026-09-26）**：桥不在线时，飞书按 15 秒、5 分钟、1 小时、6 小时补发没送到的消息（最长约 7 小时）。实证：09-25 20:59 重启撞上 DNS 失败，桥停到 22:48；主人 22:42 发的 `/close` 在 09-26 04:48 才补发到，桥照样执行，关掉了 00:02 新开的会话。现在 `handle_slash` 最先比对飞书发送时间（`bridge_inbound.event_ts`）与桥收到时间：`/close /clear /stop /new /cd /account /effort /handoff` 及其别名迟到超过 120 秒（至少第二轮补发）就不执行，回一句「这条是几点发的、隔了多久才到，没有执行，要执行请再发一次」，也不撤销排队中的消息。普通消息和 `/screen` `/help` 照常处理。判据是 `_stale_slash_lag`，回归测试在 `tests/test_slash_gate.py::StaleSlashTest`。

---

## § 2.4 · 桥起会话的 spawn 命令 = 给 bot「戴装备」（解码 · 2026-06-17）

> 2026-07-31 更新：桥以 **agent profile registry**（`feishu/agent-profiles.json`）作为账号/runtime/home/launcher 的单一真相源。名册只选择 `profile`；`agent/account/claude_config_dir/codex_home` 仅作迁移期兼容输入，不再写入新名册。

> 一句话：桥起一个 bot 会话**不是裸 alias**，而是把 bot 的 `profile` 交给 Link16 runtime driver，生成带 `LINK16_AGENT_PROFILE`、provider home 和 bridge hooks 的命令。Claude 与 Codex 的启动差异只在 driver 内。

**完整命令**（以 config 为例）：
```
LINK16_AGENT_PROFILE=ccp FEISHU_BRIDGE_SESSION=config FEISHU_BRIDGE_OUTBOX_DIR=".../_autopilot" CLAUDE_CONFIG_DIR="$HOME/.claude-personal" claude --dangerously-skip-permissions --settings ".../_autopilot/bridge-hooks.json"
```

**5 段逐段解码**：

| 段 | 干嘛 | 为什么需要 |
|---|---|---|
| `LINK16_AGENT_PROFILE=<profile>` | 钉死会话账号身份 | 主 session 与其独立 wmux worker 只继承这一值；provider home 由 registry 派生 |
| `FEISHU_BRIDGE_SESSION=<bot>` | 标记「这是桥起的会话」 | hook 靠它判断该不该动——**只对桥会话动**，不泄漏到日常 session（env 不命中即 `exit 0`） |
| `FEISHU_BRIDGE_OUTBOX_DIR=<repo>/_autopilot` | 告诉 hook 回传中转文件写哪 | drainer 从那读 → 发飞书（见下「为什么 _autopilot」） |
| `CLAUDE_CONFIG_DIR=<registry-derived home>` | Claude driver 的派生输入 | 不在名册/仓库/worker 再写一份映射 |
| `claude --dangerously-skip-permissions` | 跳过「允许用此工具吗」弹窗 | bot 无人值守、没人在键盘点「允许」→ 必须跳。**开机那句权限警告 = 这个 flag 的提示**，正常 |
| `--settings "<repo>/_autopilot/bridge-hooks.json"` | 给【这个会话】挂 Stop + PostToolUse 两个 hook | v8 回传的核心，见下 |

> 为什么不再是裸 alias：profile launcher 既要注入唯一身份，也要在 spawn 时挂 bridge hooks；长命令由 driver 生成，不由文档/名册复制。

**`_autopilot/bridge-hooks.json` 是什么**：给 claude 的一份**只对桥会话生效的额外「规矩单」**（`--settings` 临时挂，**绝不进**全局 `~/.claude/settings.json` 或项目 `.claude/settings.json`）。`write_hooks_settings()` 运行时生成，就 2 条 hook：
- **Stop**（matcher `*`，每轮触发）→ 跑 `hooks/bridge_stop.py` → 把这轮最终回复写进 outbox。
- **PostToolUse**（matcher = 一串工具名 `Bash|PowerShell|Edit|…|Agent|…`）→ 跑 `hooks/bridge_posttool.py` → 把进度写进 outbox（实时进度卡）。matcher 含哪些工具 = 决定「哪些动作会刷新进度卡」（2026-06-17 已含 `Agent`/`PowerShell`）。
- 都 `async:true`（不阻塞会话）+ `timeout`（最多等几秒）。

**为什么 outbox 放 `_autopilot/`**：`_autopilot/` 是本项目「**后台系统的运行时状态 + 草稿**」总目录——巡航(autopilot)、看门狗、桥 都把临时状态 / 中转文件丢这（`_` 前缀 = scratch，不进正式产物、不是源码也不是成品帖）。桥的回传中转(outbox)正属此类。典型住户：`bridge-outbox-<bot>.jsonl`（回传中转·hook 写 / drainer 读）· `bridge-outbox-hwm-<bot>.json`（读到哪的高水位）· `bridge-session-<bot>.json`（会话登记）· `bridge-hooks.json`（本规矩单）· watchdog 状态。

> ⚠️ hook 找它依赖的解析脚本 `jsonl_reply_extract.py` 用**自身相对路径**（`Path(__file__).parents[1]` = `feishu/`），**不靠 `CLAUDE_PROJECT_DIR`/cwd**——否则 cwd≠xhs 仓库的 bot（如 config，cwd=`~/.claude-personal`）会 import 失败 → 进度退 `🔧Bash`、Stop hook 静默 return 致该 bot **失声**（2026-06-17 实证修复 commit `3ee02ed`）。

---

## § 2.4.1 · 多 Runtime 适配（Claude / Codex / future CLI · 2026-06-18）

**原则**：桥只管「飞书收发 + wmux 注入 + outbox/drainer」。CLI 差异全部收束到 runtime adapter，不允许在桥主流程里到处写 `if codex`。

| 层 | SSOT | 说明 |
|---|---|---|
| bot 选择哪个 profile | `bridge-bots.local.json` 的 `profile` / `defaults.profiles` | 只选 profile，不写 provider home；本机私有 bot 仍放 local roster |
| profile→runtime/home/launcher | `feishu/agent-profiles.json` | 无密钥、跨机、唯一映射 |
| CLI 启动命令 / ready / live / transcript 策略 | `feishu/agent_runtime.py` | Claude、Codex、future/custom 的唯一 driver 分叉点 |
| 回传格式 | `_autopilot/bridge-outbox-<bot>.jsonl` | `answer/progress/ask` 记录是跨 CLI 合约；飞书发送层不关心来源 |
| Claude hook | `_autopilot/bridge-hooks.json` + `feishu/hooks/bridge_*.py` | Claude 支持 per-session `--settings`，所以桥 spawn 时临时挂 hook |
| Codex hook | `CODEX_HOME/hooks.json` + `feishu/hooks/codex_bridge_*.py` | Codex 从 CODEX_HOME / project `.codex` 发现 hook；用 `install_codex_bridge_hooks.py --write` 合并安装 |
| Kimi hook | `KIMI_CODE_HOME/config.toml` + `feishu/hooks/bridge_userprompt.py` / `bridge_workline_stop.py` | `profile_bootstrap.py` 合并安装原生 `UserPromptSubmit` + 同步 Stop 闸；只在桥 env 命中时确认输入、钉路由、显式触发工作行 skill，并验收回执 |
| Kimi 进度与终答 | Kimi native Wire 1.5 + `kimi_native_worker.py` / `kimi_events.py` | observer 只发布 main agent 的公开 text、todo、工具白名单摘要和 final；`think`、工具参数/结果与错误原文不进入 outbox |

**Codex 启动命令**（由 `agent_runtime.py` 生成，不手写到多处）：

```bash
LINK16_AGENT_PROFILE=cxp FEISHU_BRIDGE_SESSION=<bot> FEISHU_BRIDGE_OUTBOX_DIR="<repo>/_autopilot" CODEX_HOME="<registry-derived-home>" codex --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust --no-alt-screen -C "<cwd>"
```

注意：`--dangerously-bypass-approvals-and-sandbox` **不要**再叠 `-a never` / `-s danger-full-access`，Codex CLI 会拒绝这种组合。`--dangerously-bypass-hook-trust` 只跳过 hook trust，不跳过项目目录 trust；首次进新目录若出现 `Do you trust the contents of this directory?`，桥会自动按一次 Enter 继续。远程终端**恢复已有会话**时，Codex 故意不让这个参数跳过启动时的 hook 审阅（源码 `is_persistent_resume`）；所以 app-server worker 在终端启动前，用 TUI「Trust all and continue」同一条 `config/batchWrite` 把 `untrusted` / `modified` hook 的当前哈希写进 `hooks.state`，写后复查，写入的键记进启动记录 `hook_trust_written`（v0.33.4）。

**Codex 回复解析**：不要复刻 Claude JSONL parser。默认 app-server 路径由 typed observer 直接把 `agentMessage.phase=final_answer` 写成最终回复；`cli-legacy` 才使用官方 Stop payload 的 `last_assistant_message`。两条路都不依赖 Codex transcript JSONL 的非稳定格式，也不会影响 Claude 的 race-guard JSONL 解析。

**安装 Codex hooks**（默认 dry-run，`--write` 才写全局 Codex 配置）：

```bash
python feishu/install_codex_bridge_hooks.py
python feishu/install_codex_bridge_hooks.py --write
```

该脚本合并到 `CODEX_HOME/hooks.json`，按 command 去重并保留已有 hook（例如个人 Stop 声音提醒）。Codex hook 脚本自身仍用 `FEISHU_BRIDGE_SESSION` 守门，所以即使全局安装，也只对桥 spawn 的 Codex 会话写 outbox；普通 Codex 会话 env 不命中即 no-op。**bot 里再起的智能体不算 bot**（v0.33.6）：这个变量会被 bot 派生的一切继承，bot 在 shell 里跑的 `codex exec` 也带着它。所有桥 hook 先调 `bridge_env.nested_agent(payload)`：环境里外层智能体的会话戳（`CLAUDE_CODE_SESSION_ID` / `CODEX_THREAD_ID`）与本 hook 的会话号不同 → 直接 no-op，不开 turn、不改路由、不发进度、不判工作行失败。桥启动 bot 时清掉这些戳（`agent_runtime.BOT_LAUNCH_SCRUB_KEYS`），bot 自己的 hook 只会看到自己的戳。边界：Codex bot 里再起 Codex、Kimi 里再起 Codex/Kimi 时内层会覆盖或不带戳，识别不到。

**Kimi 原生 hook 与 Wire observer**：`profile_bootstrap.py --profile <kimi-profile> --apply` 用 `install_kimi_bridge_hooks.py` 把 `UserPromptSubmit`、`Stop` 与 `PreToolUse` 三条 bridge hook 合并进该 profile 的 `config.toml`，保留已有 `[[hooks]]`，重复执行不增副本；`service_doctor.py` 同时检查 hook、worker 和 reducer。Kimi 0.41 的 `prompt` 是 `ContentPart[]`，`bridge_userprompt.py` 只拼接其中的 text part 来确认 inbox 与解析最末路由信封，图片等 part 不落状态。hook 以 exit-0 stdout 显式触发 `feishu-workline`；Wire observer 用 prompt digest 复用 UserPromptSubmit 已建立的 turn key，避免同一轮长出两份回执。普通 Kimi 会话没有 `FEISHU_BRIDGE_SESSION` 时立即 no-op。

飞书/wmux 托管的 Kimi 禁止交互提问：UserPromptSubmit 在每轮上下文开头声明不得调用 `AskUserQuestion`，`bridge_kimi_pretool.py` 再在工具执行前以 exit 2 硬拦截；确需主人决定时改用普通文字，不弹终端 picker。该拦截只检查桥会话环境标识与工具名，桥外 Kimi、Codex、Claude 均不受影响。桥内 TUI 使用 `KIMI_CODE_WATCH=0`，因此新安装或升级的 PreToolUse hook 从下一次原生进程启动起生效，不能冒称已热加载进旧进程。

Kimi 原生进程异常消失时，worker 将退出码与 stderr 留在本机，按原 session 自动重启；活动回合先核验新 native PID 存活与画面代际变化，再通过现有注入链发送带唯一 recovery ID 和原路由的“先只读核对、不得重放最后工具”恢复提示；提交只认本次 Wire 回执，旧 composer 或空输入框不算成功。空闲退出不创建新任务。恢复提示未确认时保留新原生进程受监督并报警，不留下孤儿进程；每次稳定运行不足 5 分钟而连续退出 3 次则熔断。主动 `/close` / `/new` 先结束 worker，不受自动恢复影响。完整生命周期合同见 ARCH-120 §11.1。

Kimi 可能在 composer 前弹出可选升级菜单。ready loop 只在同时看到 `Kimi Code Update Available`、两个选项和 `Esc continue` 时发送一次 Escape，选择继续当前已验证版本；不使用 `Down+Enter`，避免丢键后误触升级，也不把 worker 已启动误判成 composer 可注入。

hook 不承担“读取思维链”。桥会话里的 Kimi 把可公开的当前动作写成 Wire `content.part(type=text)`；同一步随后发生工具调用时，observer 把这段 text 当 commentary，再附安全工具摘要。原生 `content.part(type=think)`、工具参数、工具结果和错误正文全部丢弃。`turn.ended` 只把未归入工具步骤的公开 text 组成 final。这样用户能看到“现在在做什么”和阶段发现，但看不到模型私有推理。

**当前边界**：Claude 与 Kimi 都在桥会话中禁止 AskUserQuestion，不再把终端 picker 转发到飞书；Codex 的交互问题样式需等真实 payload 后再补 adapter。桥的 `/screen`、`/stop`、`/close`、`/cd`、附件下载、飞书发送路径已 runtime-neutral。

### § 2.4.2 · Codex typed milestone canary（PLAN-915 · 2026-07-17）

Codex commentary 不从 transcript 猜，也不从终端 scrollback 抓。**2026-07-23 起这是所有 Codex profile 会话的默认路**（`agent_runtime.codex_transport()`：名册没写 = `app-server-canary`；只有显式写 `cli-legacy` 才回退到已弃用的裸 CLI + hook「命令原文」路）。拓扑：

`官方 Codex TUI --remote` ↔ `本机透明 WebSocket 网关` ↔ `该 bot 私有 app-server`；网关将 TUI 收到的允许事件镜像给独立 observer → `milestone-v1 outbox` → 共享 drainer。

- TUI 仍是官方 TUI，wmux 注入、slash command、resume 体验不由 Link16 重写。
- **启动合同（PLAN-1110）**：新会话由官方 remote TUI 自己 `thread/start`，启动期间不发送模型预热任务；已有会话沿用 `thread/resume`。本机网关核对 TUI 请求 ID 与对应成功响应中的 thread.id/cwd，将根线程交给已连接的独立观察进程；观察进程确认绑定后才向 TUI 放行成功响应。不能拿 `thread/started` 代替这道闸：实测它不保证另一条原生连接收到后续回答。观察者消费的是 TUI 同一连接里的事件，原生帧原样转发，只有通过现有 milestone 白名单的事件进入有界队列；未收到序号确认的事件保留至观察者重连重放，不持久化原始 prompt、reasoning 或工具输入输出。保留旧 worker 的已有线程直连观察入口以兼容独立回程修复。
- `app-server-canary` 的就绪证据是本次启动标识、TUI 会话成功响应、同线程观察者绑定以及活的 worker/TUI/observer 进程。桥不再把模型标记、banner、推荐文案或输入框字符当作 app-server 就绪合同；协议字段缺失、线程不符、观察连接未绑定或进程退出均不可放行。等待上限只约束故障，不规定最短等待，已确认失败不得再重发启动命令。启动阶段与错误写入本地状态并显示具体进度。`ready_timeout_sec` 及调用方显式 `timeout` 保留覆盖能力；其它 runtime 保留各自合同。
- 本地控制连接明确绕过代理：Python WebSocket 使用 `proxy=None`，remote TUI 的专属环境移除 HTTP/HTTPS/ALL_PROXY 的大小写变体并保留 loopback NO_PROXY；模型流量所在的 app-server 保留原代理。失效外网代理不能再阻塞本地会话接入。RPC 连接关闭会立即唤醒等待中的请求；进程已退出时不等满监听超时。终端接管屏幕前逐阶段输出短提示，接管后由桥读取结构化状态并回传具体阶段与已用时间；提示协程显式接收当前 handler 的 reply，避免作用域错误导致无进度。
- observer 只接 root thread 的 typed item；collab child thread 不进入主人卡，root collab item 只渲完成度。
- `agentMessage.phase=commentary` 原文进入进行中卡；`final_answer` 同时写脱敏 ledger 和 answer outbox，typed observer 是 app-server 模式的唯一最终回复 producer。
- `reasoning`、命令全文、tool input/output、等待 UI、token transport 事件全部丢弃。命令字段只允许在 producer 内存中做一次保守分类，raw 值不得进入 ledger、outbox、progress-state 或卡片。
- 相邻工具输出仍聚合实际调用数、类别计数和安全路径摘要供本地排障；进行中卡正文不再铺工具 label，只在 header 保留实际工具总数。plan 以同一 event id 增 revision，原位更新。
- app-server canary 中 PostToolUse 与 Stop hook 都 no-op，避免工具/最终回复双写；observer 只接 root thread，因此子 agent final 不会进入主人卡。这样切换 `CODEX_HOME` 时即使新账号没有安装 hooks，最终回复也不会丢。
- `codex_transport` 只允许放机器本地 `bridge-bots.local.json`；Codex 省略字段即走默认 app-server，只有显式 `cli-legacy` 才回退旧路。Claude 不消费该字段。

共享 envelope：`contract=milestone-v1, runtime, session, root_turn, steps[{event_id,revision,kind,label,...safe_metadata}], route`。生产协议依赖 app-server typed item，不依赖 Codex session JSONL。

**PLAN-916 安全公开元数据白名单**：

- 单个 tool event 只允许 `tool_family`（固定枚举）、`program`（固定显示名）、`status`（固定状态）及 `access_paths/write_paths/create_paths`。
- 路径只允许当前 workspace 内、无 `..` 的仓库相对路径；工作区外路径、变量路径、`.env`、私钥/凭据类文件名直接丢弃。路径在 producer 内去重并设硬上限，未知字段默认不透传。
- 聚合 tool step 只允许 `tool_count`、`tool_types[{family,program,count}]`、三组安全路径及其数值 total、`source_event_ids`；持久化路径每组最多 50 个，供本地历史与排障使用。卡片正文过滤全部 tool label，header 只累计 `tool_count`。继续复用 `tools:<first_event_id>` 稳定键与 revision 原位更新。
- plan step 可携带 `plan_completed/plan_total`，供 header 显示“计划 2/3”；renderer 不从中文 label 反向解析结构数据。
- event ledger、progress outbox、`bridge-progress-state-<bot>.json` 和最终卡片是同一防泄漏边界，四层都必须通过 raw command/output/secret-marker=0 的回归；tool-derived 路径与群 route 继续要求 absolute-home=0。Owner `p2a` commentary/final 可携带 agent 明确交付且已核对存在的本地产物绝对路径，这不是 tool metadata 白名单的放宽。

当时 rollout 记录 `PLAN-2026-06-18-bridge-multi-agent-runtime.md` 已归档并移出活跃文档树；
当前运行契约以本 ARCH 和 `ARCH-120-agent-profile-runtime.md` 为准。

---

### § 2.4.3 · 入站消息账本：会话起不来也能查到原消息（PLAN-960）

`bridge-session-<bot>.json` 钉住的 runtime transcript 只记录“成功注入某一轮会话”的提示词；它不是飞书入站历史的真源。斜杠命令会在桥内提前返回，冷启动失败时消息还没进入 transcript，切会话后旧 transcript 也不再是当前文件。因此，查询历史不能继续把“当前一份 transcript”当成全部入站。

Link16 对每只 bot 维护 `feishu/_state/bridge-inbound-<bot>.jsonl`：

- **边界**：只记录 SDK 已接纳并派发、且通过 Link16 路由门的消息。群里未 @ bot 的旁观消息与未授权私聊不进入账本；这既符合“这只 bot 实际收到的任务”语义，也避免静默扩大群聊留存范围。
- **时序**：在任何 slash 分支、会话创建、附件下载与 TUI 注入之前同步追加。故群 @、`/account` 等桥内命令、首启失败的长消息都先落盘，再做后续动作。
- **内容**：保留稳定 `message_id`、飞书创建时间与本机接收时间、bot/chat/sender/type、完整原始文字、去掉本 bot @ 后的处理文字，以及不含下载凭据的附件类型/文件名摘要。不得持久化 app secret、tenant/user token、临时授权码或原始鉴权头；附件 `file_key` 也不进入历史账本。
- **并发与损坏恢复**：append 在按 bot 的跨进程文件锁内完成，一条 JSON + 换行作为一个写入单元，并 flush/fsync；reader 对单个坏行降级跳过，不让一条半写记录遮住其余历史。SDK 重投由 `message_id` 确定性去重，同文但不同 message ID 必须保留。
- **历史合并**：账本是部署后的入站 SSOT；旧 transcript 仅补账本 cutover 之前的历史。`source=backfill` 的人工/API 可证记录不改变 cutover。禁止按“文本相同 + 时间接近”模糊去重，因为用户在失败后重发同一句是两条真实消息。

`bridge_history.py` 继续把入站账本与出站 outbox/receipts 合成一条秒级时间线；没有账本的旧 bot 仍兼容读取当前 transcript。这个账本用于历史查询；可恢复的待办消费另由下节收件箱负责，不能把“查得到历史”当作“会自动继续处理”。

### § 2.4.4 · 入站持久交接与重启恢复（PLAN-1120）

`bridge_inbox_channel.py` 在 SDK 原始同步回调内先完成身份、群 @、私聊 owner/白名单与 SDK policy 检查，再将消息 ID、正文、消息类型和附件引用提交到 `bridge_inbox.py` 的每 bot SQLite 收件箱。提交使用 `synchronous=FULL`；成功后才返回，让 WebSocket 应答成功。保存失败直接向 SDK 抛错，实际帧返回 500，不确认未保存的消息。鉴权头、app secret 和 header token 不写入收件箱；未授权私聊与未 @ 的群旁观消息不留存。

SQLite 锁是局部等待状态，不是桥崩溃条件（PLAN-1220）。收件库使用 WAL 和 30 秒 busy timeout；schema 完整且已是 WAL 时，创建 `Inbox` 只读检查，不再重复执行 `BEGIN IMMEDIATE` 抢写锁。首次 `PRAGMA journal_mode=WAL` 在并发切换时可能绕过 busy timeout 立即报锁，因此这一处另按 50ms 间隔、同一 30 秒预算做有界重试，不新增业务锁。操作等待超过 1 秒或最终失败时记录 bot、操作名、PID、耗时和结果，不写消息正文或凭据。消费者的 recover/claim/finish/fail 通过工作线程执行；锁超时后保留原状态并退避重试，停止请求可结束等待。命令已越过 `command` 边界时，即使完成记账暂时受阻，也不得为恢复而再次执行 `/close` 或 `/account`。

原 SDK 内存队列不再承担消息派发。磁盘消费者依原消息 ID 去重并按收到顺序领取；使用 SDK 的内容归一化与附件解析，但已接纳待办恢复时不再经过按消息年龄丢弃的闸。正常新消息由事件唤醒立即处理；失败准备按退避重试，不挡住后面的 `/stop`。下载完成的附件路径持久化复用，不同消息的同名文件使用不同目录；长文本保存失败保留完整待办，不能截断后假装提交。

首次切换到收件箱时，旧历史账本的接收 ID 导入为 `legacy_received`，用于阻止重连补投把旧任务当新任务再执行；不将没有完成凭据的历史记录伪记为 done，也不主动重投历史。收件箱已有的当前待办优先，不被导入覆盖。迁移水位只在历史读取和导入成功后保存；读失败不能当作空历史继续上线。

| 状态 | 重启后的行为 |
|---|---|
| queued / processing | 尚未提交，或驱动已证明零写入／未提交残稿已完整清除；自动恢复准备与投递 |
| submitting | 已准备开始粘贴/回车；异常退出后转 uncertain，不能直接再次粘贴 |
| awaiting_confirmation | 桥已完成注入操作，等待真实输入确认；不自动重贴 |
| done | 实际输入 hook 已确认或桥内命令处理完成；不重贴原输入，清空队列中的原始 payload；不等同业务回合已经完成 |
| received_modified | 目标会话的原生用户消息包含同一 bot/mid，但正文摘要有变化；记录实际摘要、保留原文，不重投 |
| command / uncertain | 强制结束恰好跨越命令或终端副作用时，保留结果不明记录；不盲目执行第二次 |
| cancelled | `/stop`、已确认 `/close`、`/clear`、`/new` 等撤销此前待办；不恢复旧任务 |

重启接续（PLAN-1230，PLAN-1260修订）区分运行进程、原生对话和业务回合。**同一次Wmux daemon运行内**，已退出进程只释放窗口绑定，保留匹配profile/cwd的原生对话；单独重启桥同样保留。**关机或Wmux daemon重启后**，旧/当前daemon指纹都存在且不同才取消自动恢复：删除Codex自动thread指针、关闭Kimi自动指针、解除Claude transcript绑定，阻止旧任务自动注入“继续”；历史档案和出站ACK不删。释放旧进程时保留daemon指纹，避免丢失随后判断重启的依据；指纹未知不猜测变化。显式 `/close`、`/new`、账号/目录切换仍清恢复指针。Cron 默认沿用当前对话，逐任务开启的新会话规则见 [ARCH-150 §4.1](ARCH-150-agent-cron.md#41-codex原生接收回执才算投递成功)。保留历史不会自动重放所有消息。自动继续目前只接入显式启用 `resume_interrupted` 的Codex主人私聊，Claude/Kimi只覆盖同daemon会话保留，不宣称自动继续。原生事件明确仍在执行、无结束/取消/待答证据，旧实例已死亡且daemon未变化时，doctor才登记一次中断恢复；后来用户消息优先。恢复输入先核已有产物和外部操作回执，不逐字重贴旧任务。接收以原生回执为准；证据不足、草稿不完整或结果未知时保留待核，不盲目重复提交。恢复启动失败最多三次；已注入但三分钟仍未确认接收时保留现场并告警一次，不无限补交。输入交接去重不等于跨系统业务绝对只执行一次。

Codex 在空闲和执行中都用 Enter 提交飞书来信。执行中提交的消息可以进入当前回合，已进入旧版后续队列的原单仍按原编号核收。桥按输入框与状态栏之间的最后一个空行识别草稿，保留正文中的换行。恢复时读屏后再核对会话绑定，只补交仍在输入框的完整原稿。压缩、待答或状态未知时保留原单。原生回执用于确认接收。

普通提示词提交前保存精确内容摘要，信封带该条飞书消息 ID；Codex 同时绑定目标 thread。现有 `UserPromptSubmit` hook 对本次真实输入求摘要，匹配且会话一致后完成交接；换行仅规范 CRLF/CR。它证明会话接收了这条输入，不代表模型已经回答。桥先退出而 hook 后到时，hook 仍能独立提交同一条确认。用户在终端补字导致摘要不同但信封和会话一致时，记 `received_modified`，不能冒充正文完全一致，也不能继续误报未接收。

Codex 缺少 hook 回执时，现有 doctor 通过同一 worker 的 app-server 只读查询目标 thread 最近最多 30 个 turn，仅以 `userMessage` 核对；assistant 引用与其它 thread 均不计接收，未查到也不盲目重投。历史接口不支持时保留未知，正常确认使用 `UserPromptSubmit` 或新 worker 的正式 `turn/start` 成功响应。`/delivery` 与 CLI `status` 显示落盘状态、真实接收会话和正文核对结果。

Codex 普通消息的 `handoff` 在写入前保存完整原稿、workspace/PTY/profile、原会话以及恢复次数。桥与 Cron 共用 `cron_delivery` 的回执、绑定和完整草稿检查，按上述 idle/active 合同经受保护的 Wmux 输入接口补交；最多 3 次、间隔至少 20 秒，尝试前先落盘，重启不能清零。两条路径均在读屏后再核原生回执及绑定；Cron 同时复核取消与停止状态。零写入失败仍由原收件队列退避重试；读不到完整空输入框产生 `InputSurfaceUnavailable`，Cron 记入等待而不消耗实际提交次数。部分草稿、其它草稿和不可读输入框不清除、不重贴，后续消息也不能追加进去。没有 handoff 绑定的历史记录只读核对，不自动接管。`waiting_reason` 记录最近一次检查的具体等待原因；检查失败不能覆盖已保存的初始提交错误。

普通 Codex 消息的点赞只表示原生已接收本次精确交接提示；文件交接仍要求智能体读取原文，不等同业务已执行。提交到输入框不触发点赞。原生回执确认正文被修改时保留原文并提示，不重复输入。每个 bot 仅一个串行恢复任务访问终端；独立通知循环只读取持久账本，不等待读屏或注入锁。已知 Enter 失败直接告警；其它未确认输入在 30 秒后显示“尚未取得接收确认”，持续 120 秒仍无回执则升级为带具体原因和消息 ID 的告警，包括停在 `submitting` 的记录。Cron 到点记录同样在 120 秒未确认时使用稳定消息 UUID 通知一次，`pending_notice` 不停止恢复、不重置预算或退避时间；耗尽预算或真实停止仍走原终止通知。同一阶段的通知状态持久保存，迟到回执继续核对并在成功后点赞，取消不复活。持续压缩或终端查询阻塞不能吞掉未确认提示。

Windows Codex 通过一次受 Wmux 审批和信任检查的 `input.send` 写入原文。Shift+Enter 的按下和释放保留连续空行。飞书本人、A2A 和 Cron 的普通消息按原文进入会话历史，行数和输入框的折叠显示不改变正文。超过 1000 字的粘贴先等输入框呈现完整草稿或与原稿一致的折叠字数，再首次提交。后续重试仍须核对完整草稿，原生回执确认送达。含 TAB 或超过 16000 个 UTF-16 单元时，桥完整保存消息专属 UTF-8 文件，再提交路径及原消息 ID。Cron 在到点登记时固定提示，恢复使用当时的记录。文件名包含原文摘要，同一分钟编辑任务可保留两份原稿。Wmux 后台渲染、闲置工作区和默认 Git Bash 的配置见 SOP-100 §4。上游拒绝输入时保留原消息并告警。网络响应丢失时等待原生回执，避免重复提交。

受控 `start` / `stop` 给当前 handler 3 秒宽限，超时直接结束进程；强杀、断电恰好跨越不可查询的 TUI/斜杠副作用时，仍有无法自动判定的窗口，这是保留 uncertain 的明确边界（最坏是那一条需要重发，不会重复执行）。正常的桥重启不靠重复发任务解决它。入站未收到平台事件、磁盘损坏和平台撤回资源不属于本地收件确认保证。

SDK 适配只封装一个原始回调与 normalize 入口；缺少必要接口时启动报错。升级验收必须运行真实 WebSocket 帧“保存成功→200 / 保存失败→500”和原生 Codex 输入 hook 探针，不能以启动页面文案或包版本号替代语义验证。当前实测 lark-channel-sdk 1.0.0、Codex 0.154.0，证据见 RESEARCH-090。

---

## § 2.5 · 回复怎么回到你飞书（v8 · hook→outbox→drainer · 2026-06-16 回传重构）

> 一句话：**不再由发送层轮询 transcript 猜「这轮答完没」**。Claude 用 Stop/PostToolUse hook，Codex 用 app-server typed event，Kimi 用原生 Wire observer；三者都投影成同一个 milestone/answer outbox，再由 **drainer** 发飞书。

- **为什么换掉旧轮询**（v7 的 `mirror_tailer` 轮询已退役·实证根因见 `_autopilot/_BRIDGE-HARDENING-LOG.md`）：旧法靠后台 tailer 轮询钉死的 jsonl + 等「带文字的 end_turn」+ **单线程发送**，三个结构性病：① 单发送引擎被一个长 turn **队头阻塞**（`REPLY_TIMEOUT=24h`）② 流式进度卡飞书侧 ~10min 强关后**不再刷** ③ 持续运行的 autopilot turn **永不干净 end_turn** → 永远等不到。且**只认 `promptSource=typed` 的真人键入当锚点** → **background-shell 完成唤醒的那一轮**（系统注入·非 typed）**结构上必丢**。
- **v8 怎么做（4 件）**：
  1. **作用域**：桥 spawn worker 时带 `--settings <_autopilot/bridge-hooks.json>`（运行时生成·绝对路径·跨 repo 安全）+ env `FEISHU_BRIDGE_SESSION=<bot>` / `FEISHU_BRIDGE_OUTBOX_DIR`。hook **只作用桥起的会话**（env 不命中即 `exit 0`）→ **永不进你日常 ccp / 不写项目 `.claude/settings.json` / 零额外开销**。
  2. **Stop hook**（`feishu/hooks/bridge_stop.py`）：一轮结束 → 读 transcript，**只取 anchor(末条真用户消息)之后【终结态消息】(`stop_reason ∈ {end_turn, max_tokens, stop_sequence, refusal}`)的 assistant 文本拼接**（结构上排除 `tool_use`/`pause_turn` 的过渡话）→ 追 `{"kind":"answer",…}` 到 `_autopilot/bridge-outbox-<bot>.jsonl`。⚠️ **竞态防护（2026-06-18 · 详见 `_BRIDGE-HARDENING-LOG.md §9`）**：hook 开火与「最终答案落盘」几乎同刻，为防读在写前、抓到上一块过渡文本（实证：tb25-speech 把调工具前的「Now let me publish…」当答案发），**在 15s timeout 内短轮询（~200ms/次）直到终结态文本出现再写**；到点仍空 → 不发（宁缺勿错）。**每轮都触发**：首轮 / autopilot 每轮 / **background-shell 唤醒轮** —— 全覆盖（旧轮询漏掉的就是这些）。
     - **🔒 turn cursor（2026-08-16 加 · 结构性防「整段历史重发」）**：Stop 每次只看 `行号 > cursor` 的记录，`cursor` = 上一次 Stop **真正取走正文的最后一行**（写在 `_state/bridge-stop-cursor-<bot>.json`·和 outbox 同目录·原子落盘·换 session 自动作废）。**anchor 只是「turn 从哪开始」的启发式，会随 Claude Code 记录形状变化失灵；cursor 是硬保证——上一次 Stop 扫过的正文，下一次结构上再也够不着。** 竞态超时（没等到终结态）那条路**不推进** cursor → 晚落盘的 wrap-up 下轮照样补发（自愈不破）。
     - **turn 边界判据（`_is_real_user_message`）只把「带 `sourceToolUseID` 的注入」排除在外**：`/loop` 定时开火与 a2a 注入（`isMeta:true` + `promptSource:"system"` + `queuePriority`，**无** `sourceToolUseID`）**是**真 turn 起点，必须推进 anchor；技能/工具注入（`Base directory for this skill:` 等·带 `sourceToolUseID`）不是。⚠️ 2026-06-21 那版写成「isMeta 一律不算边界」，把定时/a2a 两类真 turn 一起挡了 → anchor 冻在几十轮以前 → Stop 把这期间**所有** `end_turn` 收尾拼成一张越滚越大的卡、**每轮把全部历史重发一遍**（实证 tb24-voiceover 08-16 22:00 前后：anchor 冻在 L1210，收尾卡 1099 → 21176 字、连发 21 轮；主人只发了一句话，收到的是整条链的全量回放）。
  3. **PostToolUse / typed / Wire milestone producer**：Claude 保留 `bridge_posttool.py` transcript race-guard；Codex app-server typed observer 写 `milestone-v1`；Kimi 的 session-pinned Wire observer 写相同合同。公开 commentary、plan/todo 与相邻工具安全摘要可进入 outbox；raw reasoning/think、command、tool input/output 在写 ledger/outbox 前丢弃或完成 allowlist 投影。
  4. **drainer**（`bridge_outbox.outbox_drainer`·桥进程后台 task·**唯一发送引擎**）：byte-offset HWM 增量读 outbox → answer 按 route 立即发 interactive/text、progress 限流合并。answer 使用稳定 fragment ID + durable ACK，全部片段确认后才推进 HWM；长答案按半开区间切分。新 answer 正常只用 2790 字符，2800 是硬上限，中间 10 字符只作异常 guard。首次发网前把无正文分片 manifest 落 answer-state，重启按 manifest 原样补片，不重新猜边界。`milestone-v1` 另持久化 message id、当前卡 event ids、acked revision 与 route。edit 失败/卡满时只从 dirty event 续，不复制旧 snapshot。**不再等 turn、不被任何长 turn 阻塞**。
- **SSOT / 隔离**：hook 只写 outbox 文件（**不碰飞书凭据**）；唯一持飞书 WS + 凭据的是桥进程；outbox **单写（hook）单读（drainer）**。
- **⚠️ 过渡铁律**：hook 只在会话 **spawn 那一刻**（`--settings`）挂上 → **重启桥不会给已在跑的旧会话补 hook**。新会话自动带 v8；已在跑的会话（旧桥裸 ccp 起的）要 **respawn**（`/close`+re-@ 或自然重启）才获 v8 auto-mirror（总控下次巡航自动获得）。
- _(jsonl 钉死 / 唤醒判别那套是 v7 防串台机制·v8 outbound 已不依赖 jsonl·现仅 `/screen`、`cmd_doctor` 显示用·`on_message` 里 re-pin 循环标 vestigial·下轮清理删)_

### § 2.5.1 · 回信送哪（路由元数据信封 · 2026-06-29 根治「旧便签串台」）

> **一句话**：「这条回复该回 DM 还是回某群+@谁」= 焊在【消息本体】的结构化信封里、跟消息绑死；hook 直接从本条消息解析，**不再靠会过期的旁路便签**。

- **信封格式**（桥 `on_message` 注入时缀在消息末尾·人读 + 机读合一·**三极模型 · SSOT = [`ARCH-140 §3`](ARCH-140-a2a-comm-protocol.md) / §7**）：
  - 真人 DM（**p2a**）：`[飞书 from=host to=<bot> via=DM route=p2a]` → 回主人 DM。
  - 群内 **peer bot**（同租户与 webhook 共用 a2a 戳）：`[飞书 from=<peer名> to=<bot> via=群:<群名> route=a2a peer=<peer名> dest=<群chat_id> at=<事件sender> mid=<入站ID> reply_to=<可选原请求ID>]` → 无 `reply_to` 的请求自动回逻辑 peer；带 `reply_to` 的结果注入会话后只本地消费，不自动回信、不 DM 主人。回信解析名册的真实 peer，不 @webhook 事件 sender。
  - 群内**真人**（无戳·**含 owner 本人**·**p2a-ext**·2026-07-05 主人拍板）：`[飞书 from=<真名> to=<bot> via=群:<群名> · route=p2a-ext dest=<群chat_id> at=<发信open_id>]` → 回**原群 + @他**
  - （`from=` 是群成员真名或末尾 peer 戳中的逻辑名；`via=` 带名册群名，见 `ARCH-140 §7`。）
- **hook**（`bridge_userprompt.py`）每轮通过共享 `turn_delivery_guard.route_from_prompt` 取本条 prompt 里**最末**信封，原子写 `bridge-turn-route-<bot>.json`。公开字段是 `{kind,dest?,at?,peer?,mid?,reply_to?}`；`active/turn_key/session/started_at` 只用于同轮防双发，final producer 按 turn_key compare-and-clear，旧轮不得清掉新轮。drainer/outbox 不泄漏内部生命周期字段。

**2026-08-26 当前出站合同**（覆盖本文后方所有“群一律纯文字”或“final 永远一张”的历史表述；精确字段见 [`SPEC-210`](SPEC-210-outbound-delivery.md)）：

- `p2a` final → DM interactive；`p2a-ext` final → 原群 1～N 张 interactive + @发起真人；`a2a` → 纯文字 + @peer。
- progress/answer 用显式 `purpose` 区分，不再根据正文是否以 `🤖` 开头猜。隐藏推理、命令全文、tool input/output 不进入最终卡片。
- answer 先生成稳定 `answer_id`，再按安全容量切成稳定 `fragment_id` 与 `part/total`。每片确认后落 durable ACK，进程重启只补未确认片；超时不得推进 HWM 冒充成功。
- 自动与主动成功发送都写 `bridge-outbound-<bot>.jsonl`，携带真实 message_id；history 只按非空 message_id 合并，正文相同但 message_id 不同仍保留。
- `send_feishu_msg.py` 在网络前检查 active route；向本轮自动回址重复投递默认拒绝，真正额外通知必须显式 `--proactive`。
- **编码与 prompt 合同**：Claude/Codex/Kimi hook 的 stdin 都是 UTF-8 JSON 字节流；所有读取 hook 必须从 `sys.stdin.buffer` 明确按 UTF-8（容忍 BOM）解码，不能交给中文 Windows 的 CP936 text wrapper。Claude/Codex 的 `prompt` 是 string，Kimi 0.41 是 `ContentPart[]`；路由层只消费 Kimi 的 text part。用户级 `PYTHONUTF8=1` 仍由装机脚本和 preflight 负责，但只是全进程防御层，路由正确性不依赖系统 locale。
- **根因（实证 2026-06-29）**：旧机制把「回哪」写在**单独的 `bridge-next-route-<bot>.json` 便签**（per-bot 旁路文件），靠「下一轮 hook 消费即删」。但群消息那轮若没干净跑 hook（回信失败 / 会话冷重启 / env 丢），**便签不被消费就成地雷**——一张 23:18 tb25-ccp 在群 @arch 写的便签躺了 ~21h，被次日 20:46 主人的「注册 bot」DM 踩中 → arch 的 DM 回复漏进群 + @错 bot（哨兵挡住没成回环）。信封把回址跟消息绑死 → **按消息原子化，跨会话 / 交错 / 冷重启都不串、不过期**。
- **防 spoof = 取【最末】（2026-06-30 · TB25-link16 review 复现）**：必须 `re.findall(...)[-1]` 取最末、不能 `re.search` 取最左。否则正文里**先**出现的假信封（如智能体之间**转引 / 讨论这套协议**时写的 `route=a2a dest=oc_X`）会盖过末尾真信封、**劫持路由**（实测：正文塞假 a2a + 末尾真 p2a → 旧码回错地方）。a2a bot 本就会互相转引此格式 → **无意碰撞也中招，非必恶意**。
- **没信封 → 安全默认 p2a**：terminal 直敲 / 末尾信封被截断 → 解析为空 → 回 owner DM。**旧 `bridge-next-route` 便签 + `_write_next_route` 已连根删**（不再「盖住地雷」而是拔掉·避免截断回退时旧 bug 复活）。隔离测试 8 场景全过（含两个 spoof：假信封被忽略、取末真信封 / 旧便签存在也不再被读）。
- **自查身份**：bot 不确定「我是谁」→ `python feishu/whoami.py`（读 `FEISHU_BRIDGE_SESSION` env + 名册 + 会话记录）。信封里的 `to=<bot>` 就是桥按这个身份钉的。

---

### § 2.5.2 · 回信送达保证（at-least-once · 2026-06-30 根治网络抽风丢消息）

> **一句话**：网络/DNS 抽一下时，回信不再被【丢】——发不出去就【留着、网络回来自动补发】，且不重复。

- **病（实证 2026-06-29 夜）**：DNS 抽了约 2 分钟，drainer 发卡撞 `getaddrinfo failed`；但旧逻辑「读一条 → 发一条 → **不管成没成都推 HWM（书签）+ 标 sent**」→ 那几条（含注册链接）被**跳过、再不回头**，网络恢复也不补。WS（入站）本就自动重连、**你发的我始终收得到**；丢的只在**出站**。
- **当前修法（2026-08-26 取代 `sent + partial`）**：answer 先生成稳定 `answer_id/fragment_id`，每片取得 message_id 后立刻写 durable ACK；任一片失败即 `RetrySend` 且不推 HWM，重启只补未 ACK 片。ask 仍用兼容 partial 状态。
- **不再超时放弃**：旧 `GIVE_UP_SEC=600` 会把未送达 answer 当成功推进 HWM，已删除。永久错误保持可见 backlog，交给 doctor/人工修复，绝不静默丢答案。
- **永久逻辑异常不再静默**：仍保持 drainer 不崩、HWM 不推进，但按实际出错 record 写一次 `bot/offset/kind/error_type/error`；未知异常只留 digest，不落正文或 secret。同一错误签名在 HWM 未变化时去重，防毒记录每轮刷日志。
- **`_send_plain` 返回送达布尔**（True=发出 / False=失败），drainer 据此判要不要重试。**progress** 仍 best-effort（临时进度·可丢，不 hold 队列）。
- **验**：网络场景继续覆盖断网恢复补发、在线恰一次与恢复后不重复；逻辑异常另用临时 outbox 注入连续两轮同一 poison，证明 HWM 前进 `0B`、实际 kind 正确、未知错误不泄正文且日志回调只触发一次。

---

### § 2.5.3 · DM 目标怎么定 · 以及【降级投递必须留痕｜⚠️ 降级投递已于 2026-08-30 拆除】（2026-08-02 根治「新 bot 把 peer 当主人 → 刷群」）

> 🚩 **读之前先知道（2026-08-30）：本节描述的「降级投递」已经不存在了。** 兜底通道整条拆除
> （`_webhook_fallback` / `notify.py` / 看门狗 `notify_webhook` 全部删除），现在 DM 投不出去就是
> `delivered=false`／`via=null`，不会再改投任何地方。下面保留的是**事故史与当时的判断**——
> 「DM 目标怎么定」那部分仍然有效，「降级怎么留痕」已被「未送达怎么留痕」取代。

> **一句话**：新 bot 在**主人私聊它一次之前**没有 owner；旧码会拿【群里 @ 过它的那个 peer bot】当主人发私聊 → 飞书拒收 → 全部降级刷进群。而降级**成功**时上层看不出任何异常——**「兜底成功了，所以没人知道 DM 是坏的」**。

- **病（实证 2026-08-02 · tb25-phd-taoci-7 刷屏事故）**：`tb25-phd-taoci-7/8/9/10` 建号后**只在群里被 peer @ 过、主人从没私聊过**。
  1. `on_message` 无条件 `_merge_session({chat_id, open_id: sender})` 存「DM 坐标」——但**群消息的 `sender` 是 @我的那个 peer bot**。
  2. peer 派活带 a2a 戳 ⇒ 信封 `route=p2a`（§2.5.1 三极模型·**这是对的**，防 bot↔bot 环）⇒ 回信要投 owner DM。
  3. `mirror_target` 的兜底链 `load_owner() or sess["open_id"] or sess["chat_id"]`：没 owner 文件 → **直接取到 peer bot 的 open_id**。
  4. bot 给 bot 发私聊 → 飞书 **`230013 Bot has NO availability to this user`**（**非 retryable**）→ `guaranteed_send` 判「真失败」→ 退 `_webhook_fallback` → **投进群**。
  - 规模：四个 bot 合计 **18 万+ 次 230013**；taoci-7 单独刷进交流水吧 **767 条**（另 3785 次连 webhook 都被喇叭的关键词闸 `19024 Key Words Not Found` 挡掉）。**主人是靠肉眼看群刷屏发现的。**
  - **`is_allowed` 早在 2026-06-18 就修过同一个坑**（「群消息**绝不** auto-claim owner」，否则 peer 夺 owner → 回信不可达）；但 `_merge_session` 是**同一个坑的后门**——owner 文件守住了，**会话 open_id 没守住**，兜底链照样把 peer 当主人。
  - **自然实验（钉死因果·非推测）**：`taoci-4/5/6` 同一份代码、同样症状，主人 2026-07-30 12:50:50 私聊它们 → **12:51:11 自动认主人写下 owner 文件 → 230013 当场归零、之后 3 天干净**。差别只有「有没有 owner 文件」。
- **修**（`feishu_bridge.py`）：
  1. **群坐标绝不进 DM 坐标**：`_merge_session` 只在 `not is_group` 时写。三个消费方（`mirror_target` / `send` CLI / 文档授权）要的都是**主人的私聊坐标**。群里被 @ 但还没认主 → 日志明说「请主人私聊它一句完成认主」，不再静默降级。
  2. **未送达必留痕**：`_record_undelivered()` 收 `reason`（真实报错）+ `intended`（本该投的 DM 目标），写 receipts（`delivered:false`/`via:null`）。`guaranteed_send` 把 `_send_checked` 的真实错误一路带进来。
     > **2026-08-30 契约反转**：原来这里是 `_webhook_fallback`——降级投进群、并把原因印在群消息头上。主人拍板**整条拆除**：兜底给失败开了一条特殊通道，让「没送到」长得像「送到了」。现在只留痕、不改投，`guaranteed_send` 真失败一律回 `'failed'`。
  3. **drainer `_send_plain` 补回执**：旧版这里**一行 return、零回执**，`card_send` 回 `'webhook'`（=投错地方了）被折成 `True` → HWM 照推 → outbox 一片干净。现在把 `via` 原样记下（`failed` = 没送到，肉眼一看就知道；`degraded` 字段随 webhook 一起退休）。
  4. **顺带修一个必炸的空指针**：`_route_to_dest` 的 `ALLOWED_OPEN_IDS[0]` —— 该常量是 **`set`**（`_load_allowed` 返回 set），取下标必抛 `TypeError: 'set' object is not subscriptable`。它**只在 mirror_target 为空时才走到**，此前一直被「会话 open_id 恒有值（哪怕是错的 peer）」挡着没暴露；修掉污染后它就是 no-owner 新 bot 的必经路 → 一并改成 `next(iter(sorted(...)), None)`。
- **验**：① 单测 `tests/test_dm_fallback_traceability.py` 6 项（兜底成功也留痕 / 原因印进群消息 / 真实报错一路带到底 / owner 盖过被污染的 session）；全仓 111 项通过。② **线上热修**：`load_owner` 每次现读盘、**不缓存** → 直接补写 `bridge-owner-<bot>.json` 即**热生效、无需重启桥**。四个 bot 补写后最后一次 230013 都在补写**前 2–5 秒**，之后 **200 条回执全部 delivered、0 条降级**。
- **预防（新 bot 上线清单）**：注册完 **主人必须私聊它一句**完成认主（同 `SOP-125` 改名后那条）。否则该 bot 的 `route=p2a` 回信无处可投。**只在群里 @ 它不算认主**（群消息按设计绝不 auto-claim owner）。

---

## § 2.6 · 回复用什么格式发给你（route-aware · 2026-08-26）

> **当前铁律**：呈现由 route 决定，而不是由目标 ID 的 `oc_` 前缀决定。真人的 `p2a`/`p2a-ext` final 用互动卡片；peer 的 a2a 用纯文字。单卡满约 2800 字时无损拆成 1～N 张有序卡；卡片发送失败降级文字并在 receipt 标明原因。下方较早版本记录只用于解释演进，不得覆盖本段与 `SPEC-210`。

- **进度卡（原地长大 + 满则轮换）**：PostToolUse/typed event 把【当前轮结构化 steps】写 outbox；drainer 持久化当前卡 message_id、已确认事件版本及冻结 route，重启后继续 `update_card` **原地刷新同一张卡**。正文只展示 commentary/plan 的进展、下一份交付和 agent 写出的绝对完成点，header 保留计划完成度与实际工具总数；工具 label 不铺正文。卡满 ~2800 字或 provider 明确确认旧卡已撤回／达到编辑上限时才轮换；临时网络失败保留原卡等待同一次更新成功。每次新卡先保存创建意图与请求 ID，再调用网络，逐片确认，状态保存失败不推进发送位置；具体合同见 SPEC-210 §2.1。**`update_card` = `im.message.patch` 普通消息编辑，不需要在桥重启时重建流式连接**；卡数随信息量有界增长。
- **计划不是 prose 推断（PLAN-1000）**：`📋 当前计划` 只在收到真实 `kind=plan` / `turn/plan/updated` 后出现；renderer 不从“计划已更新”之类 commentary 反向合成。Codex 长任务必须调用 `update_plan`，Claude 长任务必须更新其 task/todo surface，Kimi 长任务必须更新其 `todo` store；否则本地 ledger、progress state 和飞书卡都不会凭空得到计划。
- **Claude 计划适配（PLAN-1000 S10）**：PostToolUse 重放 transcript 中成功的 TodoWrite/TaskCreate/TaskUpdate，恢复同 session 的历史任务 ID，再把当前轮公开正文与计划输出为 `milestone-v1`。它与 Codex、Kimi 共用 Stage/Step、缩进、状态和 outbox 修订逻辑；正文不再经过旧 140 字单行预览。失败或尚未返回的任务调用不会改变计划，隐藏 thinking 和 final 不进入该进度投影。
- **Kimi 进度适配（Wire 1.5）**：`tools.update_store(key=todo)` 映射为 plan；同一步中先出现的公开 text 在后续 tool.call 到达后映射为 commentary；tool.call 只保留类别、固定显示名与工作区内安全路径；`turn.ended` 产生 final。`part.type=think`、子 agent journal、工具参数/结果、错误正文与 hook 注入文本都不进入卡片。没有公开 commentary/plan、只有工具变化时，不新建“思考中”占位卡。
- **计划卡格式与有效心跳（PLAN-1001）**：plan adapter 不再在 Stage 外追加 Markdown `1. / 2. / 3.`。顶层逐行呈现 `✅ Stage 1｜…`、`🔄 Stage 2｜…`、`⏳ Stage 3｜…`；Step 逐行呈现全角缩进的 `　2.1 …`。计划块内部只有单换行，和随后 commentary 之间保留一个空行。adapter 在迁移期可去掉旧输入自带的 `1.`，并把没有 Stage 身份的裸 item 补成所在位置的 `Stage N｜`，但不编造对象、状态、时间或 ETA。连续执行 10 分钟无其他事件时，agent 的心跳必须给出当前 Stage/Step、比 Step 更细的具体动作、已用有效执行时间、绝对 ETA 和下一个可验证结果。工具事件不是心跳；milestone 卡在只有工具变化时保留最近的 plan/commentary 上下文，没有任何用户可见上下文时不发“思考中”占位卡。当前卡只是因为这段上下文本身超过一张卡而无法原地编辑时，工具变化不再开新卡，等下一段 plan/commentary 或满 1 小时封卡；换卡时重放的上下文只取末尾、限一张卡（2026-10-01 tb26-baseball-2 曾把 1.1 万字的正文加计划按每次工具计数拆成 5 条新消息重发）。超过一张卡的正文与工具步同批到达时，工具步并入该正文所在的组，不另发“末尾重放”卡。Claude Stop hook 给回合中途的实质正文记 `mid_turn`；drainer 只在该正文已作为新进度消息整段送达且每片都有回执时跳过这条 answer，原地编辑并入旧卡、进度卡被路由关闭或回执不全的仍照发，终结态收尾不带此标记、永不跳过。
- **原生计划能力以实际工具面为准（2026-09-22 真机验收）**：`tb26-ccp` 的 Kimi 0.41.0 真实暴露 TodoList，Wire 输出已在 owner DM 通过三项 Stage/时间/ETA、两次 commentary、工作行标题、原位编辑与 final 闭环。同次冷启动的 Claude 2.1.278 未暴露 TodoWrite，Codex 0.155.1 独立 TUI 未暴露 `update_plan`；它们的标题、公开进度、只读工具和 final 均可送达，但没有结构化 plan 事件时 renderer 不会从 prose 伪造一份。这是 provider/harness 当前能力边界，不是通过增加第二套解析器来“修复”的桥 bug；支持 TaskCreate/TaskUpdate 的 Claude 面与支持 `update_plan` 的 Codex harness 仍走现有 adapter。
- **两个 renderer 的边界（PLAN-1001）**：用户口语里的“统一 renderer”是一条治理链，但代码上有两个窄职责。`$agent-profile-governance` 是配置 renderer，只把审核过的共享沟通块和 provider adapter 物化进 `CLAUDE.md` / `AGENTS.md`；`bridge_events.py` + `bridge_outbox.py` 是飞书 renderer，只把三种 native 公开事件投影成同一张卡。前者不改卡片，后者不改用户入口、skills 或系统提示。二者以共享沟通合同和跨 runtime 黄金测试对齐，不能互相覆盖职责。
- **思考、里程碑、交付三层分开（PLAN-1000）**：普通 commentary 原样显示且保持无色；agent 显式发出的 `🟡`（方向锁定/阶段结论）、`🟢`（已验证 Step 或产物完成）、`🔴`（blocker/验收失败/紧急风险）原样保留。renderer 不自动补色，也不猜绿/红。产生可审阅产物的 Step 由 agent 在同轮更新 plan 并发带入口的结果回执；桥只传递、原位增量和交付，不把思考伪造成产物。
- **本地打开属于 Step 交付，不属于桥（PLAN-1000）**：agent 在当前渠道完成本地路径与按策略存在的在线 URL 回执后，若是有人直接参与的本机会话，或 route 是 owner `p2a`，则立即用系统默认应用打开已核对的那一份产物，再进入下一 Step；禁止把多份打开动作攒到 final。owner `p2a` 的默认打开来自用户 standing instruction，不用“是否在桌前”推断，也不要求每轮重复授权；本轮明确说“后台/无人值守/不要打开”时跳过。`p2a-ext`、cron 与 a2a 默认不打开，除非 owner 当前任务明确授权。bridge/drainer 不启动 GUI，也不把“已发链接”伪装成“本地已打开”。
- **在线产物开关只认 Link16 本机策略（PLAN-1000 S7）**：`feishu/artifact-delivery.local.json` 是这台机器所有 profile/bot 共用的唯一可变值，缺失即 off；committed 样例只定义 schema。`artifact_delivery.py status/set-online/decide` 是查询与切换入口。`send --doc` 和 `send_feishu_media.py` 在任何飞书网络请求前过闸；全局 off 时退出，用户本轮明确要求在线稿才允许 `--explicit-online` 单次覆盖。`set-online` 是持久偏好，不用于“临时 on → shell finally 恢复”的单次事务：外层执行器超时会跳过恢复；单次交付始终走不改配置的 override。profile registry、Skill、CLAUDE/AGENTS 只负责路由到该策略，不复制开关值。
- **四级绝对 ETA 不加协议字段（PLAN-1000）**：总计划/当前全部 P0、当前 P0、当前 Stage、当前 Step 的绝对完成点，以及下一 Step 的绝对时间段，都由 Claude/Codex/Kimi 按共享沟通规则写进 commentary。用户可见文字使用 `ETA HH:mm（预计 HH:mm 完成）`，时长范围只能括号补充。每个 runtime plan Step 自身也携带 `实际完成 HH:mm` 或 `预计 HH:mm 完成`；桥只原样保存，不从中文 label 反向解析时间，也不替 agent 读钟、计算或猜测。
- **跨 runtime 工具摘要（PLAN-916/1000）**：commentary 保持原样；每个相邻工具段仍聚合实际调用次数、类别和安全仓库相对路径，供本地 ledger 与排障使用。卡片正文过滤 tool label，只在 header 累计 `tool_count`。完整命令、参数、输出、tool-derived 绝对路径和 reasoning/think 不进入卡片。
- **答案卡（同款·超长拆连续多卡）**：Stop/typed final 把该轮最终回复写 outbox；新 answer 超过正常 target `2790` 即无损拆成带 part/total 的连续多卡。`回复 i/N` 标题计入 target；`2800` hard limit 前的 10 字符不分给正文，只容纳 splitter 的小幅异常并强制留 `guard_chars` 回执。首次发送前持久化 fragment manifest，重启只补 manifest 中未 ACK 的片；旧 state 无 manifest 时按 legacy 2800 规则回填。不附隐藏推理或工具流水账。
- **逐级降级（始终同一个目标）**：interactive 创建失败或返回空 message_id 时降级为同目标 text；text 仍失败则保留 outbox/HWM 等待重试，**不退群 webhook**。
  > **2026-08-30 主人拍板：兜底通道整条拆除**（`_webhook_fallback` / `notify.py` / 看门狗 `notify_webhook` 全部删除）。理由：兜底给失败开了条特殊通道，让「没送到」长得像「送到了」——taoci-7 刷群 767 条、洪水时医生朝着被关键词校验拒收 748 次的群喇叭喊「需人工」，主人 42 分钟一无所知。发不到主人自己会察觉，届时直接找 link16 或上机器看。
- **发出前链接检查（PLAN-921/1000）**：卡片、markdown/text 兜底与群纯文字共用 `outbound_links.sanitize_outbound_links`。本地绝对路径、`/D:/...`、`file:///`、UNC、仓库相对路径从 Markdown 链接解除，改成“标签 + 普通可复制路径”，不用代码块，也不假装飞书客户端能打开；普通行内网页链接不动；独占一行的外链及飞书 docx / Cloudflare Pages 会另露原始 URL。代码区、锚点和图片 Markdown 保持既有语义。处理幂等，多级 fallback 重跑不会重复加 URL。
- **drainer deps**（注入·见 `feishu_bridge.run()`）：`new_card(text,route,purpose,fragment)`（按 route 发 interactive/text）· `edit_card(mid,text)->bool`（DM progress 原位更新）· `send_plain(...)`（同目标 text fallback）· `on_error(event)`（per-bot 脱敏逻辑异常）。`coalesce_sec` 只作相邻 progress update 的批量间隔，answer 轮换只靠容量与逐片 ACK。
- **裸 URL 自动 `_linkify`** 成 `[url](url)` 可点（飞书卡片不自动 linkify 裸网址）。
- **🔒 机械闸 `_seal_bare_urls`（2026-06-24）**：卡片路径走 `_linkify` 已包链接·**但 `guaranteed_send`(markdown/text 必达兜底/镜像直发) 不经 `_linkify`** → 裸 URL 紧贴 CJK/全角时飞书**原生 autolink 贪婪**把后续中文整段吞进 href（实证：`https://x.com/…872（中文…)` 渲成一整条超链接·href 里 `%EF%BC%88…`）。修：在**最低发送收口 `_send_checked`**（覆盖 guaranteed_send 的 markdown+text）+ `_send_group_text`（a2a 群）对 payload 跑 `_seal_bare_urls`——裸 URL 紧跟非 ASCII 时插一个空格强制 autolink 在 URL 真末尾终止（只在该精确危险态触发·8 例单测过·URL 本身不改·已 `[](){}` 包的靠负 lookbehind 跳过）。软规则（链接单独成行）只是兜底·这道闸才是确定性保证。**改桥代码需重启桥才生效**（别在活会话中途重启）。

### § 2.6.1 · 每张卡片顶部的「工作行」（📌 项目 · 任务 · 2026-09-19 主人定）

> **要解决的事**：十几个 bot 并排在飞书里，翻聊天记录时靠 bot 名认不出它在做哪个项目（TC101P / TC101S 长得太像，主人把消息发反过）。飞书应用名是平台级静态属性，开放 API（`PATCH application/v6/applications/:app_id`）只能改分组/回调，改名只能后台发版；所以不改名，把「当前项目 + 当前任务」焊进**每张卡片的第一行**。

- **样子（主人 2026-09-19 二次定：对象、项目名、要做的动作都要写清，不限一行，先不抠长度；2026-09-20 改成真·标题条，正文里的两行文字主人看不出变化）**：
  · 卡片 `header`（飞书标题组件，带颜色底）：左侧 carmine 色项目 pill `TC101P` + 标题 `📌 TC101P · 给 TC101P 的 PRD 补可行性章节，交付改好的 PRD.md`（项目 · 对象 + 动作 + 交付结果；plain_text 自动折行）。颜色跟进度走：Stage 链里有 🔴 → red，全 ✅ → green，其余 → blue。
  · 正文首行 `找素材 ✅ → 写帖子 🔄 → 得出结论 ⏳`（Stage 链带状态；飞书副标题只给一行所以不放 header），下面一条分割线，再是原正文。
  · `config.summary.content`（飞书客户端**会话列表预览行 / 推送通知**用的就是它）= `📌 TC101P · <对象> ｜ <正文第一句>`，进度链不塞预览。
  进度卡、答案卡、桥的短回复（`card_send`）三条卡片路都过同一个 `session_work.apply_banner`；已有 `header` 的卡不重复加；a2a 群纯文字不加（peer 协议不动）。
- **两份状态、一个语义真源**：`session-work-<bot>.json` 保存当前可渲染工作行（`contract/revision/project/task/progress/source/updated`）；`session-work-gate-<bot>.json` 保存最近 64 个 turn 的 `pending / ready / failed-ready` 回执与当轮快照。卡片永远使用该 turn 的快照，不会被下一轮刚改的新标题串写。旧 `set` 命令保持兼容；正常桥 turn 由 `decide --action keep|replace|progress --turn-key <key>` 原子提交，bot 身份仍过 `assert_sender_identity`。
- **字段归属**：LM 只判断 `keep / replace / progress`，并在需要时写 `project`、具体的 `task`（对象 + 动作 + 交付结果）和 `progress`（Stage 链）；桥机械填写 bot/session/runtime/profile/cwd/route/turn key/timestamps/revision/status、卡片结构、颜色、摘要与裁切。`keep` 只允许复用已有 LM 状态；`replace` 必须有 project + task；`progress` 必须有已有语义状态 + 新 Stage 链；旧 turn 或 revision 不符一律拒绝。
- **机械触发与放行**：repo-owned `.agents/skills/feishu-workline` 只在收到 Link16 turn contract 时执行；Codex metadata 另设 `allow_implicit_invocation=false`。真正的必触发保证不依赖 runtime 是否支持某个私有 frontmatter：`bridge_userprompt.py` 先创建 pending，再把 skill 正文、turn key 和精确命令作为 developer context 注入三种 runtime；Codex 不再是“只靠 AGENTS.md 记得写”。outbox 对带 `session-work-gate-v1` 的 answer/progress/ask 在 ready 前保留 HWM、不做网络调用；ready 后把当轮快照随 fragment 交给 renderer。Kimi observer 只复用 hook 已创建的 pending 作为合同存在证据，不再为无合同的 Wire `turn.prompt` 自行制造 pending；wmux 手输、后台通知和看门狗恢复没有该合同时直接回传并沿用当前工作行。
- **规则更新推送**：三种 runtime 都只在会话开局读一次入口规则（profile home 的 CLAUDE.md／AGENTS.md，及仓库从 Git 根到 cwd 的同名文件），桥续用的长会话看不到之后的修改（2026-09-29 tb26-baseball-4 仍按 09-28 旧版“每步写一行”压缩计划）。`bridge_userprompt.py` 每轮按 `LINK16_AGENT_PROFILE` 从 registry 取平台与入口文件名，与 `_state/rules-seen-<bot>.json` 记下的该会话已知版本比对：变了就把改动后的原文按所在小节注入（旧版取自 `_state/rules-cache/`），无旧版或超过 8000 字则请会话分段重读整份文件；没有记录时以会话记录首条时间判断开局读的是不是当前版本。每个版本每个会话只提示一次。runtime 字段同样取自 profile，不再用 `transcript_path` 猜（Codex 也带这个字段）。
- **Stop 完成闸**：同步 `bridge_workline_stop.py` 在第一次缺回执时返回 `decision=block`，要求 runtime 补做 skill；异步 Claude/legacy producer 和 Codex typed final 同时拒绝产出 pending final。第二次仍缺时不再循环，机械写入 `🔴 feishu-workline 回执连续缺失` 的故障工作行并标为 `failed-ready`，让答案保留且故障显眼。即使 Stop 尚未到来，pending 超过 120 秒也走同一失败放行，不让正文被回执永久堵死。普通成功路径不会增加额外模型服务或守护进程。
- **兜底边界**：cwd + Claude `ai-title` 只供入站 `project_hint`、旧记录与停用开关兼容，不能让新 gated turn 的 `keep` 通过。`LINK16_WORK_LINE=off` 会同时关闭 skill 注入与新回执闸，恢复升级前行为。
- **清理**：`/new`、`/clear`、`/cd` 都清掉工作行（上下文没了 / 换目录 = 旧行作废），下一个会话自己再写。
- **容量**：标题 ≤400 字且不占正文预算；正文首行的 Stage 链按 `CARD_HARD 2980 − 正文` 只裁自己尾巴、正文一字不动，所以叠在 `CARD_BUDGET 2800` 上仍在飞书单卡 ~3000 之内；不动分片规则（分片 ID / ACK 不变）。长度还没打磨，先把内容写清再收。

---

## § 2.7 · 怎么监控 / 出问题去哪查（每道闸都有痕迹）

> 目标：任何一条消息从「飞书进」到「回复出」，每一道关卡都留痕，出问题能回溯卡在哪一环。

- **日志在哪**：每个 bot 一个文件 `feishu/_logs/bridge-<bot>.log`（**追加不覆盖**·重启不清空·能查历史·每次重启有 `===== restart 时间 =====` 分隔）。
- **trace id 贯穿全链路**：每条消息分一个 6 位短码，一条消息从进到出按顺序打这几行——

  | 日志行 | 含义（这道闸过了） |
  |---|---|
  | `[id] 收到 <谁>: <前80字>` | 消息进来 + 通过鉴权（owner/白名单） |
  | `[id] 已注入 pty=… pinned=有/无` | 已把话发进 bot 会话；`pinned` = 这会话的 jsonl 是否已钉死 |
  | `[id] 📌 钉定 transcript …xxx.jsonl` | （首轮/换会话）探测并钉死了它自己的 jsonl |
  | `[id] 回复 <谁> via=card/markdown/text/failed stream_ok=… len=… 耗时` | 最终怎么发出去、走第几级、多少字、花多久 |
  | `drainer logic error offset=… kind=… <type>: <digest>` | outbox 队头逻辑异常；HWM 未推进，同一签名只记一次 |

- **怎么一眼判断健不健康**：
  - 正常 = 看到「收到 → 已注入 →（必要时📌钉定）→ 回复 via=…」闭环。
  - `via=card stream_ok=True` = 流式卡片正常送达 ✅
  - `via=markdown` / `via=text` = 卡片那级出问题但**已降级送达**（你手机仍收到）⚠️ 可观察
  - `via=failed` = 三级全失败、**消息没送到**（该查飞书应用权限 / 网络）🔴 —— 已无兜底通道，这是刻意的
  - 只看到「收到 + 已注入」却**迟迟没有「回复」那行** = 这轮还没答完（长任务正常）或卡在解析（配合 `status` + `/screen` 看现场）。
- **进程 / 会话活性**：`python feishu/feishu_bridge.py status`（看每 bot 进程在不在、会话活没活）。
- **outbox 投递健康（v8）**：`python feishu/bridge_doctor.py`（每 bot outbox backlog / 是否 stuck·doctor_loop 已在桥内自愈·这是手动巡检版）。
- 🔑 **飞书 API 探针（调试别只看日志！）**：`python feishu/bridge_feishu_probe.py --all --recent 3` 直读**各 bot 聊天真实消息历史**（飞书官方记录·非 SDK 自报 success）→ 核对「桥说发了用户到底收没收到」。`--bot arch --verify "片段"` 验某条是否真落到 DM。**怀疑「发了不回 / 卡到没到」时，日志 + 这个 API 探针双管齐下**（注：流式卡片正文 API 读到的是「请升级客户端」占位·只能确认到没到+时机·正文在 App 看）。详见 `docs/TOOLS.md §14`。

---

## § 2.8 · 两边同步（terminal ⇄ 飞书）· ⚠️ v8 已重构 · 机制见 §2.5 · 下面 v7 细节仅备查

> 一句话：不管你在**手机飞书 @/私聊** bot，还是**直接在电脑 terminal 里打字**，你的每条话 + Claude 的每条回复，**两边都看得到完整对话**。

**为什么需要**：§2 的 @-驱动路径只搬运「桥自己注入的那一轮」（`on_message` 触发）。你**直接在终端敲字**时 `on_message` 不触发 → 那一轮飞书侧完全看不到。本节补上**镜像器**，把终端原生的轮次也搬到飞书。

**架构（v8 · 2026-06-16）**：不再有独立 `mirror_tailer`。每个 bot 进程在 `runner()` 起 **`outbox_drainer` = 唯一发送引擎** + `doctor_loop` 自愈。terminal 轮、@ 轮、**bg-shell 唤醒轮**的回复**统一由 worker 会话的 Stop/PostToolUse hook 写 outbox → drainer 发**（§2.5）。`on_message` 只「收→👍→注入」。**v7「轮询 jsonl + 等 end_turn + 单线程发送」整套已删**（队头阻塞/10min 卡死/漏 bg 轮的病根见 §2.5）。⚠️ 下面 v7.14 细节**仅备查·不代表现状**：
- 盯**钉死的那个 jsonl**（`bridge-session-<bot>.json` 的 `jsonl` · 和 §2.5 同一个文件 · 零额外猜测），用 **byte-offset 高水位（HWM）** 增量读新行，**绝不重放历史**（重启 / 换会话从文件末尾 EOF 接续）。
- 每条新记录分类（复用 `jsonl_reply_extract` 的 `_is_real_user_message` / `_user_text` / `_assistant_texts`）：
  - **真用户消息**：带 `[飞书-<bot>]` 标记 = 飞书来的（你已在飞书里打过）→ **丢弃不回搬**；无标记 = 终端敲的 → 搬到飞书 DM（`🧑 你（终端）`）。
  - **assistant 终答**（`end_turn` 且有文本）：归属「飞书来的轮」→ **跳过**（@-路径已发 · 防重发）；归属「终端轮」→ 搬到飞书 DM（`🖥 [终端会话]` · 长文 SDK 自动分条）。
- **搬到哪**：bot 的 **owner open_id（私聊 DM）**（`bridge-owner-<bot>.json` · 首个 @ 它的人即 owner · 开机即有 ·「优先私聊」满足）。
- **用什么发**：镜像 / 主动推送 / 短回复一律走 **`card_send`** = 飞书**互动卡片**（CardKit `channel.stream` · 和 @-路径同款好看可交互排版）· 卡片装不下（>`CARD_SAFE_CHARS`）或失败才退 `guaranteed_send`（markdown→text）。**不发裸文字消息。**
- **进度卡 与 答案 分家 `_deliver_turn`**（v7.16 · 2026-06-15）：① 一张**流式进度卡**实时刷 💭思考 / 🔧工具 / 🪙token（`channel.stream` + emit·答完定格「✅ 完成·见下↓」·**绝不放答案**）；② 答案**永远只走 `card_send` 发一张卡**（一次性·瞬间·任何时长可靠·≤容量单卡 / 超容量分条）。卡片不碰答案 → **结构上不可能双发**，又**保留实时进度**。每轮 2 张卡（进度卡 + 答案卡）。**裸 URL 自动 `_linkify` 成 `[url](url)` 可点**（飞书卡片不自动 linkify 裸网址）。（v7.15 曾砍掉进度卡=过度化简·v7.16 撤回）

**防回环 + 防重发（两道独立闸 · 原则「宁漏不重」）**：
1. 飞书来的用户行带标记 → 镜像器直接 `continue`，**永不回搬**；而且「搬出去」是一次 outbound `send`，不产生新 inbound、不写 jsonl → 无反馈边、数学上转不起圈。
2. 每一轮 assistant 终答按「最近的前一条真用户消息有没有标记」归属：有标记 = @-路径负责，无标记 = 镜像器负责，两路按**轮次来源**划分互不重叠。HWM 未知来源时默认按「飞书来的」跳过（安全侧）。
3. **👀 收到回执（a2a 可见性 · 2026-06-30）**：群里收到**另一个 bot 的桥回复**（带哨兵 `PEER_LOOP_MARK`）→ 按防回环规则**不自动回**，但给那条消息点一个 **👀（`GLANCE` reaction · `feishu_bridge.py` on_message 跳过前）** → 让人**直观看到「收到了·只是按规则没自动回」**，不必去切群/读日志才知道 a2a 在流动。**点表情 ≠ 发消息**（不产生 inbound、不触发对端）→ **零回环风险**。emoji key 实测：`GLANCE`=👀（`EYES/OBSERVE/SEEN/WATCH` 都报 `231001 reaction type is invalid`）。e2e 验证：explore @arch 发带哨兵消息 → arch 日志「👀 回执 + 跳过」+ `list_reactions` 见 `GLANCE`（operator=arch app·跨 app）。

**新增持久化字段**（`bridge-session-<bot>.json` · `_merge_session` 读改写 · 不覆盖 `pty/jsonl`）：`chat_id` / `open_id`（每条 inbound 刷新 · 给主动推送用）+ `mirror:{jsonl, offset}`（镜像器 HWM）。

**配套 · 主动推送 CLI**（解决「我在终端让你发到飞书」· 走 DM 不走群喇叭）：
```
python feishu/feishu_bridge.py send --bot <name> --file-as-text reply.md [--to <chat_id/open_id>] --json
```
→ 独立短进程重建 `FeishuChannel`（REST · 不依赖常驻桥）→ 推到持久化的 `chat_id` / owner open_id → 复用 `guaranteed_send` 逐级降级 → 打印 `{delivered, via, to}`。**这是 Claude 在终端会话里主动发飞书的唯一正道**（群喇叭 `notify.py` 已于 2026-08-30 删除）。

**配套 · 送达回执**（解决「我只知道写了不知道发没发」）：桥每发一条往 `_autopilot/bridge-receipts-<bot>.jsonl` 追加一行 `{tid, ts, kind, delivered, via, len, …}`。终端会话 `Read` 这文件尾巴即可确认「我上一条到底送达没、走第几级」（事后确认 · 非同轮）。

**历史边界（仅 v7 tailer，已被 v8 取代）**：当时 @ 轮统一发 owner DM。当前合同不同：真人群 `p2a-ext` 自动回原群 + @发起人，peer 请求 `a2a` 自动回请求方，关联结果不反射；以 §2.5.1 与 `SPEC-210` 为准。

**激活**：改完需 `python feishu/feishu_bridge.py stop && python feishu/feishu_bridge.py start` 重启桥（常驻进程不会热加载新代码）。

---

## § 2.9 · 多媒体通道（你发图/文件 → 我 · 我发图 → 你 · 2026-06-16）

> 一句话：**你在飞书发图/文件**，桥真把字节下载到本地、注入【本地路径】给会话（不再是没用的占位）；**会话也能主动发图到你手机 DM**（`send --image`）。两端全走 `lark-channel-sdk` 一等公民 API，不手搓 token/multipart。

**入站（你发图/文件 → 桥下载 → 注入本地路径）**
- **根因（修的是什么）**：飞书 SDK 把图/文件消息渲成 `content_text` 占位 `![image](<飞书资源key>)` / `<file key=.. name=../>`。资源 key **不是路径、不是 URL**，旧桥把它**原样注入**会话 → ① 会话拿不到真图 ② 占位**以 `!` 开头**，Claude Code TUI 把行首 `!` 当 **bash 命令模式** → 拿 `[image](..)` 喂 bash 报 `syntax error near '('`（2026-06-16 twitter 桥日志原样坐实）。
- **怎么修**：`on_message` 捕获 `msg.resources`（SDK 给的附件描述符 `file_key`+`type`）→ 用 SDK `channel.download_resource_to_file(file_key, resource_type, message_id=msg.id, dest_dir=…)` **真下载字节**。**带 `message_id` → 走 `im/v1/messages/{id}/resources` 入站正确端点**（不是只能下机器人自己上传图的 `image.get`/`file.get`·nanobot PR#986 坑）。
- **落地哪**：`_autopilot/inbox/<bot>/<日期>/`（`INBOX_ROOT` 派生自 `PROJECT`·不硬编码盘符/用户名）。文件名取 `file_name` 或 `<file_key><自动后缀>`（SDK 按 content-type 补 `.png`/`.jpg`）。
- **注入什么**：`_strip_media_markup` 剥掉 `![image](key)` / `<file .../>` 噪声 → 注入「📎 收到 N 个附件（已存本地·可直接 Read·按需移到目标资产目录）+ 绝对路径」。**既消 `!` 开头的 bash 坑，又让会话能直接 `Read`。** 纯文本路径占位剥离是 no-op·行为零变化。
- **会话拿到后**：路径在手 → `Read` 看图 / 移到目标资产目录（如某 note 的 assets）/ 继续处理。桥只负责「收下 + 给路径」，**不猜该归到哪篇**（归属是会话的 taste 决策）。

**出站（会话主动发图 → 你手机 DM）**
- `python feishu/feishu_bridge.py send --bot <name> --image <图路径> [--text "说明"]`（`--image` 可与 `--text` 同用）。
- 走 SDK `OutboundImage(source=MediaSource(kind="file", path=…))` + `ch.send`（底层 `im/v1/images` 出站上传·与 `scripts/send_card_feishu.py` 同款能力）。封面 / 截图 / 图表 / 架构图直达手机。
- 实测：`send --bot explore --image …` → `{"delivered": true, "image_ok": true}`。

**出站（会话主动发语音 → 你手机 DM · 可拖动进度条 · 2026-06-18）**
- `python feishu/send_feishu_voice.py --bot <name> --audio <音频> [--to oc_/ou_] [--text "说明"]`（任意格式·默认 ffmpeg 转 Ogg/Opus）。
- 🚨 **根因（为什么不能直接用 SDK `OutboundAudio`）**：飞书语音进度条要能拖动，**上传 opus 时必须带 `duration`（毫秒·与实际一致）**——飞书官方 Audio 文档：「指定音频时长，否则**播放进度展示不准确**」；Upload File API：「duration… **If this field is not specified, no specific duration is displayed.**」。而 lark-channel SDK 的 `driver.upload_file()` 只传 `file_type`/`file_name`、**从不传 duration**（`parse_opus_duration` 被导出却从没被调用）→ 飞书拿不到时长 → **点播放直接跳结尾、进度条不可拖动**（2026-06-18 [飞书-explore] 实证·**这不是飞书组件 bug，是 SDK 漏了 duration**）。
- **怎么修**：`send_feishu_voice.py` 绕开 SDK、直接走 REST：ffmpeg 转单声道 48k Ogg/Opus（飞书语音唯一认的编码）→ **读末页 OggS granule 算真实 duration（零依赖·本机无 ffprobe·granule/48 = ms）** → `im/v1/files` 上传带 `file_type=opus + duration` → `msg_type=audio` 发。复用 `send_card_feishu.api/tenant_token/send_msg`（REST SSOT）。
- 实测：`--bot explore --audio …` → `{"voice_ok": true, "duration_ms": 6006}`·进度条可拖动显示 0:06。

**激活**：入站在常驻桥 `on_message` 里 → 改完需 `stop`+`start` 重启桥（**只重启桥进程·wmux 会话原样不动**·2026-06-16 实测 6 会话 daemon-id 全不变）。出站 `send` 是独立短进程·即改即用。

**SSOT / 边界**：入站 + 出站图全用 SDK 一等公民 API（`download_resource_to_file` / `OutboundImage`）· 不手搓 HTTP。**出站语音例外走 REST**（`send_feishu_voice.py`·因 SDK `OutboundAudio` 漏 duration·见上「出站语音」根因）。当前覆盖 image/file/voice。**在线查看 md/代码/HTML**（不走「发文件」）= 见 **§2.11**（已选飞书云文档路线·Tailscale 已否）。**在线查看图片/视频/任意媒体**（不发到手机·只给链接）= **§2.11b 已建**（`send_feishu_media.py`·图嵌 docx + 视频/文件嵌 docx → 发文档链接）。

---

## § 2.10 · 交互弹窗转发（AskUserQuestion → 你回答 → 桥驱动 · 2026-06-17 检测端升级 PreToolUse 结构化）

> 🚫 **本节整体已停用（2026-06-22 用户决议 · AskUserQuestion 在飞书桥【硬禁用】）**。
> **怎么禁**：`write_hooks_settings`（`bridge_outbox.py`）生成的 `bridge-hooks.json` 里加 `"permissions": {"deny": ["AskUserQuestion"]}` —— 裸工具名 deny = 把它从模型上下文整个拿掉，模型压根看不到、不会调 → **自动改用「普通文字 + 编号选项」**（你回数字/文字即可）。**仅作用桥 spawn 的会话**（`--settings` 指它）·你日常 ccp/终端的 AskUserQuestion 不受影响。实测（v2.1.183 throwaway）：模型回「这个环境里没有 AskUserQuestion 工具可用」+ 优雅降级成文字选项·无 picker。
> **为什么禁**：picker 在飞书纯文字 chat 里得不偿失，且有三个结构性坑根治不掉/不值得修——① **问前分析/收尾无法先于 ask 卡送达**（平台硬限·根因在此）② **ask 挂着时你打字被答题模式打成「选项N」mangling** ③ **死会话残留 picker 劫持下一条**（曾用 Y1 补·见下）。全砍 picker = 三坑无源可生。
> **① 的根因（jsonl 落盘时机·2026-06-22 live 实测 v2.1.183 双态钉死）**：模型在调 AskUserQuestion 前写的那段分析/收尾 prose，**只渲染到终端屏幕、不写进 jsonl 文件**——直到你【答完那道题】才落盘。实测：picker 挂着未答时 jsonl 里 **assistant 记录 = 0 条**（prose 只在屏上）；一旦答题 →prose+ask 才进文件（assistant 记录 4 条）。桥读的是 **jsonl 文件**不是屏幕 → 你答之前桥根本拿不到那段 prose → **没法把它发在 ask 卡之前**，只能等你答完随收尾补发。这就是用户反复遇到「只看到问题卡、看不到前面那条收尾」的根。读屏抓 prose 这条退役已久（正文含编号/ASCII 会串台）。**∴ 平台层无解 → 改走「普通文字消息带编号选项」(整条消息先到、顺序天然正确)。**
> **想恢复**：删那行 `deny` 重启桥即可——下面整套检测/答题机制（PreToolUse 写 `kind:ask` + drainer 渲卡 + `_drive_picker` + Y1 死会话闸）**原样保留只是 dormant**，删 deny 即复活。**下面内容仅作 dormant 参考 / 恢复时的实现真相。**

> 一句话：会话调 **AskUserQuestion**（终端弹选择题）时，**PreToolUse hook 在弹窗前开火、直接拿结构化 `tool_input`** → 写 `kind:"ask"` 进 outbox → drainer 渲卡发你飞书 → 你回数字/文字 → 桥驱动按键替你选。

**关键事实（2026-06-17 实测纠正 v1 假设）**：pending AskUserQuestion 的整条 assistant 消息（分析正文+问题+选项）在你回答前**不落盘 jsonl**、Stop/PostToolUse 也不开火——但 **PreToolUse 对 AskUserQuestion 会开火，且 payload 带完整结构化 `tool_input`**：`{questions:[{header,question,options:[{label,description}],multiSelect}]}`。这是**零读屏、零正则**的真源。（v1 的「读屏 + find_ask_picker 正则」检测已退役——正文含编号列表/ASCII 时会把正文当选项串台，见 git 史 2026-06-17 修。）

**A · 发现 + 转发（PreToolUse 结构化 · 检测端）**：`hooks/bridge_pretool.py`（PreToolUse · matcher `AskUserQuestion` · `FEISHU_BRIDGE_SESSION` env 守门 · import 走 `parents[1]` 自身 feishu/）→ 读 `tool_input.questions` → 写 `{kind:"ask", questions:[...], context}` 进 outbox（**弹窗瞬间·无延迟**）。drainer 的 `kind:"ask"` 分支用 `render_ask_card(questions, context)` 从结构化数据渲卡（题面 + 编号选项 1..N + 每选项 description + 多 question 都渲）→ 发飞书；`_ask_key` 指纹去抖。**结构化数据天生免疫**：正文里的有序/无序列表、ASCII 画图、emoji、奇符号、多段长文——一概不污染选项（它是工具原始入参·不是猜屏）。2026-06-17 高保真 fixture 验过：乱正文 + 多 question + emoji/箭头 → 抓到的结构化全干净。
> _**ask 卡只发问题本身（`context` 恒空）**：问之前的「实时思考 / 自言自语旁白」属【进度卡】(PostToolUse·实时刷)，不混进问题卡（Publisher 2026-06-18 实证：有 Ask 时卡上带一堆英文自言自语旁白，没 Ask 的普通回复反而干净——根因 = `bridge_pretool` 旧版抓 `progress().texts` = 本轮【全部】文本含旁白）。真正的「收尾结论」(紧贴问题前那段·**回答前不落盘 jsonl**·实证 9188 字/10 段、AskUserQuestion 那条消息无 text 兄弟块·PreToolUse 结构上抓不到) 由 **Stop hook 在 turn 结束时干净补发**（`_final_turn_reply` 的 `_asst_has_ask` 只取「问前结论 + 终结 wrap-up」·排除「文本→普通工具」的中途旁白）。2026-06-18 演进：先删旧 `[-1800:]` 截断 + `_clean_screen_text`（毁 markdown 表格），再去掉 `progress().texts` 抓取本身（旁白污染根治）。_

**B · 你回答 → 桥驱动（结构化状态机 + 开环确定性驱动 · 零读屏 · 2026-06-18 根治中 · living plan `feishu/_PLAN-askq-answer-robust.md`）**

> ⚠️ **病根（2026-06-18 explore 实证）**：旧 B 段「`on_message` 注入前读屏 → `find_ask_picker` 认 picker → `_answer_picker` 移光标后**再读屏回读确认 `cursor_num==target`**」对**高(多问题 / 长描述 / 上方有大表)的 picker 失效**——光标移到末项「Type something」时，页脚特征串(`Enter to select / to navigate / Esc to cancel`)被挤出读窗(实测 tail=250 都没有)→ 回读返 None → 在按 enter/打字前就放弃 → 回「没确认选到你要的项」。**读屏回读这条链是最脆的，整段退役。**

新设计 = 答题侧也以结构化信号为唯一真相，键盘只做确定性开环驱动：

- **B-1 答题模式判定（删读屏）**：drainer 发 ask 卡时，把每问算好的选项映射写进 `bridge-picker-<bot>.json`（真选项 `1..K` + `K+1=✍️自己打字` + `K+2=💬换个聊法` + `multiSelect` + session/ts）；收到下一条 `progress`/`answer`/新 `ask`（= 回合恢复）就清掉。`on_message` **不再读屏**——读这文件：在且新鲜 → 答题模式；否则普通注入。
- **B-1.5 死会话残留 picker 闸（Y1 · 2026-06-22 catvpn 实证）**：会话停在 AskUserQuestion 等你回答时，若 **wmux daemon / 桥重启把会话整个杀死**（关机重开 / 装 wmux / 手动重启桥 / daemon 崩 …），picker 文件**不会随会话一起清**。下一条消息进来时 `ensure_session` 已判旧会话失效并**重生新会话**（`created=True`，且已回你「🆕 上个会话已失效·起新的」）——此时**任何残留 picker 必属那个已死会话**（新会话刚生、啥都没跑过、不可能写过 picker）。`on_message` 在驱动前加闸：**`created=True` → 作废残留 picker（`picker_clear`）、不驱动、把这条当普通新消息处理**。不加闸的后果（catvpn 实证）：你回的内容被当成对【废题】的答案、被打成「选项 K+1·自己打字」**劫持注入新会话**（日志 `🅰️ picker 驱动 ✓ nums:[K+1]`）。会话活着复用（`created=False`）时此闸不触发 → 正常答题路径一行不变（零回归）。⚠️ 注：会话已死 → **那一轮的「收尾结论」物理上找不回**（prose 只活在死掉的会话内存里、从没落盘 jsonl·见 §2.10 A 与 `bridge_pretool` 注释 F3）；此闸只做到「失败干净、不劫持下一句话」，不（也无法）补发收尾。
- **B-2 编号无硬编码**：内置项号 `K+1`/`K+2` 一律按 `len(options)` 算（Q 有 3 真选项→自己打字=4；只有 2 个→自己打字=3）。**绝不写死 4/5**。卡片(`render_ask_card`)逐问把「几号=什么」明列 + 回复说明。
- **B-3 回复协议**：纯数字 `N` → 选第 N 项提交；`N 文本` → 选第 N 项（若 N=自己打字号则把文本打进去）；纯文字（无前导数字）→ 默认选「自己打字」把文本打进去。**多问**：逐行（第 i 行=第 i 问）或按序；缺的问用默认。`parse_picker_reply(text, picker_meta)` 解析。
- **B-4 数字直选驱动 + 闭环校验提交（2026-06-19 改：选项用结构信号·提交加读屏闭环）**：每问 select（数字直选·自动进下一问）→ 自由项 select+送字+enter → 末问后**自动跳到「Review your answers / ❯ 1. Submit answers」确认屏** → 末尾 `key enter` 提交。`_drive_picker(pty, ws, answers, picker_meta)`。
  - ⚠️ **生产偶发卡 Submit 根因（用户实证「卡 Submit answers 自己去点」）= 那一 enter 在高负载/渲染竞态下被丢**（干净 throwaway 复现不出·零延迟 enter 都能提交=TUI 缓冲键队列；只在生产丢键）。→ **闭环 verify-retry**：发完末 enter 读屏，只要还有确认屏标记(`Submit answers`/`Ready to submit`·新问题屏没有·不误触)就**重按 enter**(≤6 次)直到它消失。返回 **True=确认屏消失(已真提交) / False=重按多次仍卡**。
- **B-5 确认走【屏幕校验】(2026-06-19 取代 `_await_picker_resolved`·已删)**：`_drive_picker` 闭环校验提交成功→回「✓ 已替你选并提交」；校验没通过(仍卡确认屏)→**诚实**回「⚠️ 没能确认提交成功·去终端看一眼或重发」（**不再谎报「已提交·它接着在跑」**——旧软化话术把真卡也说成功·误导你·issue②c）。最终回复照常 Stop hook→outbox→drainer 发回。

**D · 终端键序（throwaway 会话实测钉死 · 2026-06-19 复验 · Claude Code v2.1.181）**：
- **布局/编号真相 = PreToolUse `kind:ask` 结构化 questions**（全新会话实测**真开火**·验过地基）。屏上每问编号 = `1..K`（结构化 `options`）+ `K+1 = Type something`（自由文本）+ `K+2 = Chat about this`。**号按 `len(options)` 算**（K=3→自由文本=4；K=2→=3），不写死。
- **选普通项 N** → `send "N"`（**按编号直选**·实测光标在别处也精确选 N）→ **自动进下一问**。
- **自由文本（`K+1`）** → `send "K+1"`（高亮 Type something·不前进）→ `send "<文本>"`（**行内输入·替换 label**）→ `key enter`（提交该文本·进下一问）。⚠️ **空文本直接 Enter = decline**（必须先打字）。实测自由文本居中(Q2)·下一问数字(Q3)不被吞。
- **提交（2026-06-19 实测钉死两层真相）** → **末问 send 数字后【自动跳到】「Review your answers / ❯ 1. Submit answers / 2. Cancel」确认屏**（光标已在 1.Submit answers·不是先到 ✔ Submit tab）→ **`key enter` 提交全部**。单问无此确认屏(直接提交)。⚠️ 那一 enter 生产偶发被丢→卡这屏=用户实证 bug → `_drive_picker` **闭环 verify-retry**：读屏还见 `Submit answers`/`Ready to submit` 就重按 enter(≤6 次·B-4)。
- **不可靠 → 不用**：`↑` 到顶**回绕**(1→K)非钳住 → **永不靠方向键归零/计数**，一律数字直选。`Tab` 只前进且在 Submit 钳住；`←` 回退。
- **确认走【屏幕校验】**：提交成功 = 读屏确认屏标记消失(`_drive_picker` 闭环判 ✓·取代旧 `bridge-picker` 清/`_await_picker_resolved`)。

**C · 看门狗安全闸**：看门狗（纯兜底）`nudge_pane` 前若处于 picker（优先查 `bridge-picker-<bot>.json`；兜底 `find_ask_picker(屏)`）→ 跳过 nudge（那是「在等你回答」不是卡死·回车会乱选）。

**SSOT / 无硬编码**：**检测 + 答题布局 = PreToolUse 结构化 `tool_input`**（零解析·`bridge_pretool.py` → `bridge-picker-<bot>.json`）；内置项号按 `len(options)` 算（不写死）；键序常量一处集中；pty/chat_id 读 `bridge-session-<bot>.json`。`find_ask_picker`/`PICKER_SIGNATURES` **退居看门狗兜底闸**——答题侧不再依赖读屏。

**激活**：① 桥 `stop`+`start`（`write_hooks_settings` 重生 `bridge-hooks.json` 含 PreToolUse）② **PreToolUse hook 在会话 spawn 那刻挂上 → 已在跑的旧会话要 respawn（`/close`+re-@ 或自然重启）才获得**（explore 22:56 起、hook 23:24 才 commit `3c4d5e7` → 没加载 → 7 bot `kind:ask` 记录全 0·全新会话才有）；新会话自动带。看门狗重跑生效。

---

## § 2.11 · 在线查看（本地 md/HTML → 飞书云文档链接 · 2026-06-16 · ROADMAP §11 路线 2）

> 一句话：会话把本地 `.md`/`.html` 文件转成飞书在线文档并发链接——访问者需要登录飞书；能否编辑取决于是否成功加为协作者，组织内凭链接默认是只读。

**入口**：先用 `python feishu/artifact_delivery.py status` 看本机全局值。开关 on 时调用 `python feishu/feishu_bridge.py send --bot <name> --doc <file.md|.html> [--text "说明"] [--name "文档标题"]`；用户本轮明确要求在线稿但不改变全局值时追加 `--explicit-online`。

**卡片正文（SPEC-210 固定三行回执 · 2026-09-11）**：`send --doc` 发出的卡片、`send_feishu_media.py` 的媒体卡和 drainer 追加到 final 的“本轮在线文档”块，都由 `artifact_delivery.render_artifact_receipt` 渲染成同一块三行：`📄 <标题>（飞书在线文档·登录飞书查看）：` / 真实 URL / 本机绝对路径。`doc_delivery` outbox 记录新增 `local_path` 字段供 drainer 补第三行；旧记录没有该字段时第三行写 `（本地无此文件，仅在线文档）`，不省行。

**生产链路（全 `tenant_access_token` · 始终使用当前 bot 身份）**：
1. Markdown/TXT 先走原生 docx：建文档 → Markdown 转块 → 分批写入 → 设组织内凭链接可读；不依赖 `drive:drive`。失败才试 upload/import 兼容链。
2. HTML/Office 只走 upload/import；它需要 `drive:drive` 或等价窄口权限。
3. 在线链全部失败就如实失败并留下 `online_doc_failed` receipt；**绝不自动发送本地原文件附件**，`file-as-text` 也永不参与自动降级。只有用户明确要“附件/原文件”时，agent 才另行使用 `send_feishu_file.py`。
4. 在线文档成功必须同时拿到 URL，并证实“组织内凭链接可读”或 owner 协作者授权成功；否则不报送达。
5. 飞书 `anyone_readable` 的“任何人”仍要求登录飞书（PLAN-980 E25），不是匿名公网访问；真匿名交付走静态站。
6. **final 对账（PLAN-921）**：同 bot 的 p2a 回合取得 URL 后写 `kind=doc_delivery`；drainer 去重、持久化并在下一条匹配 answer 追加标题和原始 URL。显式 `--to`、手工 terminal、别的 bot 与 a2a 不登记，避免串收件人。

**支持**：`.md`/`.markdown`/`.mark`/`.txt` 同时有 import 与原生链；`.html`/`.doc`/`.docx` 只走 import。旧链单次上传上限 20MB。

原生文字文档发送使用应用身份的 docx 创建、写入、块转换及分享权限。导入或嵌入媒体还要核对应接口的细分权限。注册时的业务清单和两次回读见 [SOP-120 §2](SOP-120-feishu-register.md)。

**边界（诚实）**：① 飞书侧修改不会自动回灌本地源文件。② 每次发布都会在飞书云产生一篇新文档；没有“先清空旧文档再重写”的危险原地更新。③ 企业策略可能禁止外部分享；组织内可见与协作者授权都失败时，桥不会把不可读 URL 当成功。

**SSOT / 不硬编码**：发布原语在 `feishu_docs.py`，在线链选择与失败收口在 `feishu_bridge.py`；显式原文件附件只由 `send_feishu_file.py` 承担。owner open_id 取桥持久状态。`send` 是独立短进程、代码即改即用；CLI/receipt 记录链路类型、源字符/字节、错误与 URL。

## § 2.11b · 在线查看媒体（本地【图片 / 视频 / 任意文件】→ 嵌进 docx → 发链接 · 2026-06-19）

> 一句话：会话把本地**图片 / 视频 / pdf / 任意媒体**塞进一篇飞书在线文档，发**一条文档链接**到你 DM——你点链接在飞书里**看图、放视频、预览文件**，**不点就不下载、不占手机内存**。「图片在线 / 视频在线」都走它。

**入口**：全局在线产物开关 on 后调用 `python feishu/send_feishu_media.py --bot <name> --media <图/视频/文件> [--media <更多> …] [--caption "说明"] [--title "标题"] [--text "前言"] [--to oc_/ou_]`；本轮明确要求在线稿时可追加 `--explicit-online`。`--media` 可重复，一篇里混排多个；引擎为 `feishu_docs.publish_media_as_doc`。

**为什么不能照搬 §2.11 的 import**：import 只吃 md/html/txt/docx、**吃不下图/视频**；也不能「图当独立网盘文件传上去拿链接」——**bot 是应用身份、没有个人「我的空间」根目录**（`drive/v1/files/root_folder_meta` 对 tenant token 返 **404**·2026-06-18 实证）。唯一通路 = **docx 块 API**。

**链路（全 `tenant_access_token` · bot 身份 · 需 `drive:drive` + `docx:document`(:create)·见 §2.11 修正）**：
1. **建空文档** `POST /docx/v1/documents`（bot 无需 folder_token·建在 bot 云空间）→ `data.document.document_id`。⚠️ **此步需 `docx:document` / `docx:document:create` scope**（光 `drive:drive` 不够·会报 `99991672`）。（**它同时是根页面块 block_id**·作后续 append 的 parent）。
2. **逐个媒体**（顺序 append）：
   - **图片**（jpg/png/gif/webp/bmp/heic…）→ 建空 `block_type:27 image:{}` 块 → 上传 `medias/upload_all`（`parent_type=docx_image` · **`parent_node=图片块 block_id`** · multipart 带 `size`）→ `PATCH …/blocks/{id}` `{"replace_image":{"token":file_token}}`。
   - **其他**（视频/音频/pdf/任意）→ 建空 `block_type:23 file:{}` 块（飞书生成**两层**：外 `33` View · 内 `23` file·取**内层 block_id**）→ 上传（`parent_type=docx_file` · **`parent_node=内层文件块 block_id`**·⚠️ **不是 document_id**·fan-sun 参考实现用 doc_id 会撞 `1770013 relation mismatch`·2026-06-19 实证修正）→ `PATCH` `{"replace_file":{"token":file_token}}`。视频/音频/pdf 在文档里**自带内联播放器/预览**。
3. **取链接** `POST /drive/v1/metas/batch_query`（`request_docs:[{doc_token,doc_type:"docx"}]` · `with_url:true`）→ `data.metas[0].url`（如 `https://my.feishu.cn/docx/…`）。
4. **授权 owner**（同 §2.11·`permissions/{token}/members?type=docx`·`perm` 默认 `view`）→ **设【任何人凭链接可读】**（同 §2.11 第 5 步·`set_public_link()`·2026-07-29 起默认开）→ **发裸 URL**（单独一行·不进代码块·才可点）。

**坑备忘**：① 建空块 `image:{}`/`file:{}` **必须为空**（带 name/token → `1770001`）。② `docx_file` 上传点 `parent_node` = **内层文件块 block_id**（与图片对称·非 document_id）。③ docx 块写接口限频 3/秒·多媒体批量注意。④ 媒体存进 bot 云空间那篇 docx（不在你个人盘·不乱你视野·可定期清）。

---

## § 2.12 · 起会话怎么把命令喂进终端（分行发 + 读屏探就绪 · 2026-06-18 根治）

> Codex app-server：`workspace.new` → 一条短命令 `bash "<本次启动脚本>"` 与一次 Enter；脚本按顺序确认 cwd、设置 registry 生成的环境并执行 worker，后续按 §2.4.2 的协议回执推进。其它 runtime 保留分行 `bash` → `cd "<cwd>"` → launcher，各行读屏等 shell 提示符。最后一条启动命令不再附加固定 0.4 秒等待。

**根因（2026-06-18 实测 · 两个症状同一病根）**：`wmux_session.spawn` 旧版每发一行只 `time.sleep(0.4)` 就发下一行。冷机上嵌套 git-bash 这 0.4s 还没起到可接收输入，下一行糊到没就绪的终端 → 被吞。两个看似无关的症状其实同根：

- **进错目录**：`cd` 被吞、claude 那行侥幸落 → claude 在默认目录起（实测 tb25-speech 落到 xhs-card-gen 而非 solo-podcast-video）。
- **起会话空等 1 分钟**：整行（含 claude）被吞 → claude 压根没起 → `_wait_claude_ready` 干等满写死的 60s 才「补发」一次，补发（此时 shell 早就绪）才真起 claude（日志铁证：4 次冷起「收到→未就绪」全是 66s，补发后 +11s 才出 ❯）。**所以你看到 +1min 才出现的那行命令，其实是补发，不是首发。**

**不是传输慢**（曾怀疑 · 实测排除）：单次 `node wmux-rpc.js` RPC ~40–70ms、命名管道瞬连成功（`wmux-daemon-<user>` 与 `wmux-<user>` 两个管道都在 → SETUP §64「管道名失配走 TCP」已过时）、TCP 回退代价 ≈ 0、30s subprocess 超时从没被触及。

**修法（SSOT 在 `wmux_session.py`）**：

- `spawn` 创建工作区后先通过 `enable_autonomy` 调用 Wmux 自身 `deck.mode.set(..., 'danger')` 并回读，再启动终端命令；独立 worker 的 `cmd_start` 共用该设置入口。Wmux 3.55/4.3 的设置接口只在 renderer 暴露，优先从存活进程的本地 CDP claim 定位；3.55 没有 claim 时仅探测其官方固定 18800–18899 本机端口范围，限定打包 Wmux 页面且必须唯一。不直写设置文件；原生 setter 同时刷新审批缓存，单改 JSON 不足以生效。Wmux 4.10 原版删除了公开 `deck.mode` 而保留输入守卫，须应用 [4.10 原生设置入口补丁](../wmux/patches/wmux-4.10-autonomy-settings.patch) 后构建主程序包；补丁仅恢复原 store get/set 和通知链，限定主窗口/frame及存活工作区，不恢复 brain/loop。TB24 已验证正常 Quit 保留 daemon/PTY 后换包、现有工作区及隔离 spawn 自动 on，并以真实输入验证 off→on 的守卫变化。未装补丁的 4.10 仍明确报缺接口并保留启动恢复点；未来 Wmux 更新需重核入口，不能假定自动继承本机补丁。主人 2026-10-25 已选择受管会话统一 Autonomy on。
- `spawn` 的 `send_line` 改「发一行 → `_wait_shell_ready` 轮询读屏到提示符回来 → 再发下一行」。提示符判定 `_PROMPT_TAIL_RE`（行尾 `$`/`>`/`❯`）+ 超时/间隔常量（`SHELL_READY_TIMEOUT=30` / `SHELL_POLL_SEC=0.3` / `SEND_SETTLE_SEC`）集中一处。
- **cd 行的落地铁证**：git-bash 提示符含 cwd → 探就绪时要求新提示符**含目标目录尾段**，cd 真落进对的目录才算就绪。
- **分行不合并**（曾试过 `cd "X" && claude` 合并一行 · 已撤回）：要每行清清楚楚、顶层 shell 本身停在对目录。`_worker_cmd` 只回 launch 命令（不含 cd），cwd 交给 `spawn` 单独发 cd 行。
- 配套 `feishu_bridge._wait_agent_ready`：**先检查后等待**，并按 runtime 分启动窗口。legacy Codex/custom 仍为 30s；Claude 为 90s；Codex app-server 默认上限为 60s，就绪或已确认失败即返回。三平台的官方更新检查先经 `agent_update.ensure` 完成，随后才开始原生就绪计时；Codex 发现新版后按安装阶段连续 120 秒未观察到新进度退出，Claude 和 Kimi 沿用 5 秒，失败继续启动当前版本，不挤占原生启动窗口。app-server 分支只按协议确认就绪，不等待模型预热。已授权且未过期的文本 `/close /new /stop` 在持久收件箱优先于普通消息、控制之间保持接收顺序；更新、shell和原生就绪等待协作取消，释放原启动锁后由原控制路径处理。终端正文仍串行提交，不并发注入。网络调用、OS查询和正在完成的原子提交不被强行中断，因此不承诺端到端零等待。
- Codex 启动期的 `account/read` 若返回 `-32603 / workspace routing discovery timed out` 或 `workspace routing discovery failed`，仅在尚未请求 thread 且 `refreshToken` 未启用时，在同一连接内原样重试只读账号查询，整次启动最多 3 次查询，两次重试分别等待0.5/1秒；仍受原有 60s 启动窗口约束。原生 CLI 省略的 `refreshToken` 按协议默认 false 处理。展示账号查询与重试阶段，保留第一条具体错误；认证拒绝、主动刷新、已接入会话和业务 `turn/start` 不适用。就绪仍须真实 thread 成功响应及观察连接，不预提交模型任务。持续网络故障耗尽预算后明确报原始原因，不承诺离线可启动。
- Codex 未取得本次 worker 回执时，若工作区仍是无 agent 标签的 shell、系统核对 shell 的进程创建时间且没有子进程、输入行是空 `$` 或本次完整 launcher，则自动恢复一次：空行重发 launcher，完整草稿只补 Enter。慢 worker、未知读屏、其他草稿或原生失败不重贴。恢复后仍须同一 startup_id 的原生 ready；失败当前提示可清除，但 `bridge-startup-failures-<bot>.jsonl` 保留现场历史。
- **尚未提交 launcher 的超时**：保留工作区、pty、命令和 startup_id 到原会话记录的 `pending_launch`；持久队列在同一工作区续等，不报永久启动失败、不要求主人重发、不另建窗口。launcher 已提交后的响应不确定仍按原生启动回执判断，不能套用此安全重试分支。
- **已确认启动失败的工作区**：保存现场后将精确workspace/pty/startup/profile/daemon钉入`failed_launch`，普通关闭失败不再吞掉并丢弃绑定。仅核实工作区未增换面板且系统进程树只剩shell时，才允许清理该失败空壳；工作进程仍在或观察未知则保留，下次先处理同一工作区，不能再开第二个。历史thread、失败快照及Inbox不删除。

**2026-08-26 新机冷启修正**：Claude Code 2.1.240 在同一台 Windows 新机上的真实 wmux 冷启用了约 **42s**，旧 30s 判据会把“还在正常启动”误报成失败，并把整条 launcher 再塞进同一 PTY。现在只有 `pty_state.agentName` 为空且屏尾明确是裸 Git Bash 提示符时才允许补发一次；Claude splash、未知 modal、空屏或读屏失败一律不重复注入。最终仍失败时，桥在关闭 throwaway workspace 前把有界屏尾写入 `bridge-startup-failure-<bot>.json`；`/screen` 在没有活会话时回显这份最近现场，不再让用户查看一个已经被销毁的 pane。手动 `/handoff` 另以 `bridge-handoff-attempt-<bot>.json` 记录 pending/failed/complete：旧会话已经关掉但新会话没起成时，6 小时内再次发 `/handoff` 会复用原快照重试，不会要求已经不存在的旧会话再活一次；complete 后同一快照不可重放。

**向后兼容**：`spawn(name, cmd, cwd, shell_init)` 签名 / 返回值不变 → autopilot（走 `spawn_worker.py` 的 split-here · 不经 `wmux_session.spawn`）零影响。

**验证（2026-06-18）**：开新 workspace 真 claude 端到端 —— `cd "D:/410_VibeCoding/Yoach"` 独立一行、顶层 shell 与 claude 都落在 Yoach、就绪 **5.76s**（旧 bug 起步空等 66s）。

---

## § 2.12a · 新目录首启：Claude 的信任弹窗不能当就绪（2026-08-17 根治「新仓第一条消息必丢」· PLAN-927）

> 一句话：Claude Code 的目录信任弹窗**用和空输入框同一个 `❯` 画选择光标**，桥的 ready 判据被它骗过 → 消息被弹窗吞掉、回车顺手把「信任」按了 → 会话停在开屏页、主人以为消息发出去了。现在 ready 判据先排除弹窗，桥自动按一次回车接受信任再等真 composer。

**弹窗真容（v2.1.233 真机抓屏）**——注意实际文案是 `Yes, I trust this folder`，不是老版的 `Do you trust the files…`：

```
 Quick safety check: Is this a project you created or one you trust? …
 ❯ 1. Yes, I trust this folder
   2. No, exit
 Enter to confirm · Esc to cancel
```

**为什么会静默丢消息**（每个新 cwd 的**第一条**必丢·确定性、非偶发）：

1. `--dangerously-skip-permissions` **不跳目录信任**，新目录首启必弹。
2. `is_ready()` 只认 `❯` → spawn 后 ~3s 就判就绪。
3. `_inject()` paste 的正文被选择菜单整段吞掉（屏幕都不显示），紧跟的回车选中默认项「Yes, I trust this folder」→ 目录被静默信任、Claude 正常启动、**输入框空的**。
4. `_inject()` 的闭环校验在最后一个 `❯` 之后找不到 marker → 判「已提交」→ **不重试、不喊人**（§2.12b 那套保证在这里正好反向失效）。

**契约（SSOT 在 `agent_runtime.py`）**：

- `is_ready(claude, screen)`：屏上有 `Enter to confirm` 这个弹窗 footer，或命中信任文案 → **一律不就绪**。
- `claude_trust_modal(claude, screen)`：最后一行是 `Enter to confirm` 且上方有信任文案，才算活弹窗。**桥绝不回答它**：Claude 2.1.278 起默认项改成「No, exit」，按回车 = 退出（v0.33.4 起）。目录信任由启动前写入所选账号 `.claude.json` 的 `projects[<cwd>].hasTrustDialogAccepted` 负责（Claude 报错文案自己给出的免交互写法）；弹窗仍出现 = 预写没被认，`_wait_agent_ready` 立即返回失败，启动失败记 `claude-trust-modal` 并写明配置文件与目录键。`needs_trust_confirmation` 只对 Codex 生效（其默认项仍是 Yes, continue）。
- **其它未知启动弹窗**（如 CLAUDE.md external includes 审批）→ 判未就绪、让它超时 DM 喊主人。**不知道哪个选项安全就绝不盲按**：宁可报错，绝不静默吞消息。
- 文案匹配同时留了老版 `Do you trust the files in this folder`，Claude Code 改措辞不至于把判据打漂。

**验证（2026-08-17 · throwaway workspace 真机红→绿）**：全新目录 A 用旧码 → 消息 `TRUSTLAB-PROBE` 人间蒸发、屏幕停在开屏页、`_inject` 却返回 True；全新目录 B 用新码 → 弹窗被自动按掉、4.0s 就绪在真 composer、注入落地、Claude 真回 `● 信道通畅`。

---

## § 2.12b · 注入消息怎么保证【真提交】（线性分档 settle + 回车后闭环校验 + 喊人 · 2026-07-16 根治「消息卡输入框没发出去」）

> 现行入口（2026-12-08 `v0.50.0` 退役常规 `[桥转交]`）：全四平台（Claude / Codex / Kimi / AGY）入站正文统一经 `sanitize_tui_text` 净化（CRLF/CR 归一、剥离 ANSI CSI/OSC 与危险 C0/DEL 控制字节、`\t` 转 4 空格、行首交互菜单游标 `›`/`❯`/`▸` 与 `> 数字.` 规范为 `· `），并通过 `wmux("paste", ...)` 透明走 `wmux-rpc.js --stdin` 管道传输，取消 TAB、4000 字及 16000 命令行参数上限；**35,000 UTF-16 单元以内全部原文直贴**。仅超 35,000 单元的极端文本才原子落盘原件并在正文保留前 1,200 字预览防止压缩归零；保存失败不进入注入边界、不截断提交。Windows AGY 与 Kimi 使用 `--cr-paste`（≤2048B 单次原子 RPC，>2048B 自动按 ≤1024B UTF-8 码点分块 + 80ms 节流，根治 ConPTY 4KB 缓冲溢出与 Kimi 换行 `[13;5u` 乱码）；Windows Codex 使用 `--win32-input` 单次原子写入；`wmux-rpc.js` 传输边界同步剥离裸 `\x1b[200~`/`\x1b[201~`。

**编号长文截断（2026-10-11 baseball-2）**：5716 单元正文没有触发原来的 16000 命令行上限策略；分块粘贴到第 3800 字时，Wmux 3.66.0 将输入框中的 `› 6. 录制与存储` 当成审批，拒绝剩余输入，桥因 paste 抛错没有发送 Enter。长度计数没有算错，旧策略只覆盖命令行容量与 TAB，没有覆盖终端解析和审批误判。隔离 Codex 0.162.1 验证：仅加 raw 或一次完整粘贴均不能保证原文，后者仍丢失 `•`、`±`、`°`、弯引号等字符；这两个候选已撤回。2026-10-12 曾以多行这一输入结构触发现有文件交接；主人 2026-10-24 明确普通换行应直接发送，现行规则不再以换行作为文件交接理由。

**贴前草稿分类与主人随手草稿自动清空（2026-12-08 主人定，四平台共享 `feishu/composer_draft_guard.py`）**：RPC `paste` 自身不盲发 Ctrl+C；旧 `--replace-draft` 仅被消费并忽略。四平台（Claude Code / Codex / Kimi Code / Antigravity CLI）在 `_inject_unlocked` 贴入前先识别终端输入框现行未提交草稿并做确定性分类：凡含桥／A2A 注入特征（`[飞书`、`[桥转交`、`route=`、`mid=om_`、`tb/tx/tuf\d\d-` 机名智能体、`<agent> → <agent>` 箭头路由、名册已登记智能体前缀、`[Pasted text`/`[Pasted Content` 折叠粘贴或 `[CRON`/定时任务前缀）一律保留不清空并零写入阻塞（Codex/AGY 滞留原 handoff 继续按原恢复路径处置）；不含上述特征的主人随手手打草稿（如「为什么没反应？」）自动执行有界安全清空序列（先闭合 bracketed-paste，再发非打断原始控制字节 `\x05\x15` 与 `\x01\x0b\x15`，仅在核实会话空闲且草稿仍非空时才补单次 `ctrl+c` 及可选 `escape`，活跃回合绝不发 `ctrl+c`），每次按键后重读屏确认框空，清空成功后将草稿原文写入桥日志与 `feishu/_state/bridge-cleared-drafts-<bot>.jsonl` 留痕并立即注入队列消息；若清空后未确认变空则回退 `InputSurfaceUnavailable` 零写入，绝不把队列消息拼在旧草稿后。明确 `/stop` 仍走 §2.12c。受管启动入口的 Autonomy 设置不变。

paste 由 Link16 包裹唯一一层 bracketed-paste，分块使用 `raw:true`，防止 Wmux 重复包装。Windows Codex 使用 `--win32-input`：非 BMP 字符按两个连续 key-down 的 UTF-16 单元编码，换行编码为 Shift+Enter；CRLF 在分块前归一，避免跨块成为两次换行。只改传输编码，消息正文、信封与回执摘要不变。166／3781 字编号原文（含 `📄🧭`、换行、`±10°`、弯引号）均在 Codex 0.164.0 真机取得精确原生回执。该编码依据 [Microsoft Win32 输入格式](https://github.com/microsoft/terminal/blob/main/src/terminal/input/terminalInput.cpp)，字符丢失机制与 [crossterm 的代理对事件缺陷](https://github.com/crossterm-rs/crossterm/issues/1072) 一致；Claude／Kimi 不启用此编码，本轮仅覆盖共享回归。

任一块失败都不发送 Enter，尝试闭合粘贴并保留已写入内容，不再清理失败残稿或产生 `cleared_unsubmitted` 证明。仅工作区守卫拒绝、首次写入被服务端明确拒绝等可证明未写入的情况返回 `not_written`；部分写入或响应丢失沿用收件箱的投递不确定处理，不重复该块、不自动重放整条消息。提交检查识别 Codex `›` 与 `[Pasted Content …]`，最终接收仍以同一会话的原生正文回执为准。此改动不依赖私人 Wmux 接口。

**文件交接合同**：三个 runtime 共用同一入口；文件名按 bot 与原 message id 摘要隔离，正文用 `write_bytes(text.encode('utf-8'))` 避免 Windows 换行改写。先用原文确定 sender / A2A / 群路由，再替换正文，保留同一 mid。文件交接信封省去会在 Windows Codex 输入中丢失的装饰性中点，使输入回执摘要一致。真机验收覆盖 Codex：原始 5809 字符测试材料文件字节一致，231 字符读取指令导出回读也字节一致；Claude / Kimi 仅覆盖共享入口回归，未声称三平台真机全测。需要重启对应 bot 的桥进程加载 Python 改动，不需重启 Wmux 或业务会话；未确认消息不自动重投。

**短输入提交**：`_inject` paste 后按字数等待，再按 runtime 状态提交并检查 composer。Kimi 按 `bridge_activity` 的结构状态分流：`active` 时直接发送一次 Ctrl+S 的增强键盘 CSI-u 序列 `\x1b[115;5u`，让主人、Cron、看门狗等所有来源的新输入 steer 进当前回合，不先 Enter 入队；`idle` / `waiting` / `unknown` 只发送 Enter。Codex 与 Claude 不发送 Ctrl+S。Wmux 命名键不支持 ctrl+s；CSI-u 路径已取得真实原生 steer 回执。Kimi 用 Wire `turn.prompt` / `turn.steer` 精确文本或已清空 composer 确认提交；活跃时消息仍在 composer 就不能以忙屏幕冒充成功，也不重复提交。长前台工具后的 Wire 回执可能延迟，验收必须覆盖完整回合。受管 Kimi 交互启动默认 `--auto`（Never Ask），plan 退出自动批准；`--yolo` 不跳过该审批，不能用于无人值守会话。既有 PreToolUse 继续硬拦 AskUserQuestion，确需主人决定时只以普通文字说明。以下是该机制的历史证据；Codex 是否消费仍以原生 prompt 回执和入站 digest 为准，不能用 RPC 成功或输入框空代替。

**病根（2026-07-16 用户实证 + 真机复现）**：旧 `_inject` = `paste → time.sleep(0.3) → enter`，固定 0.3s 是**唯一赌注**。paste 是分块限速的（`wmux paste` 100字/块·长文本 paste 本身要 4~5s），paste 返回只代表「字节已交 daemon」，**不代表 Claude 的 TUI 已把粘贴消化+提交进输入框**。长文本 / 后台命令刚完 TUI 正忙时，0.3s 不够 → 回车抢在消化完成前按下 → 被吞 → 文字卡输入框。**是负载相关的偶发竞态**（干净环境真 paste+0.3+enter 复现不出·印证用户「有的时候」）→ 修法必须走**闭环自愈**，不是把 0.3 调大赌一个够用的值。

**为什么不能靠 agentStatus / 每条读屏轮询（实测定的取舍）**：
- **agentStatus 废**：2026-07-16 真机实测 Claude Code v2.1.211——空闲/卡输入框/在跑**全程报 `running`**，根本分不清「卡住」和「在处理」（这也解释了 §2.13 旧兜底为什么对卡输入框无效）。
- **开销实测**（真机中位数）：`read_screen`=112ms/次（每次 spawn node）、`extract` 查 transcript=130~250ms 且**随会话膨胀无上限**、paste 短=200ms / 长=5180ms。→ **不能每条消息都读屏轮询 / 查 transcript**（平白拖慢 99% 的常态短消息、还额外 spawn node 抢资源反使 TUI 更忙）。

**结构化信号 · 检测「消息还卡输入框吗」（2026-07-16 亲验）**：读屏取【最后一个 `❯` 之后的内容】= 输入框(composer)现况——
- **卡住**：长消息折叠成 `❯ [Pasted text #N]`；短消息内联 `❯ …route=p2a]`（marker 尾段在）。
- **已提交**：`❯` 后空（仅 "Try" 灰占位）+ 原文进 scrollback（scrollback **不带 `❯`**·只有活输入框带）→ 取最后一个 `❯` 之后就干净避开 scrollback 误判。

**三层修法（SSOT 在 `feishu_bridge.py._inject` + `_composer_holds_paste`）**：
1. **第一层·线性分档 settle（所有消息·零额外 I/O）**：`settle = min(CAP, BASE + PER_CHUNK×块数)`（块数=字数÷100·发消息时就知道·不用探测）。短消息 1 块→~0.3s（跟旧版一样快）；长消息 51 块→~1.8s（它本就需要）。治主要病因（长文本）、短消息零代价。
2. **第二层·回车后闭环校验（真兜底·+112ms 一次读屏/条）**：enter 后 `read_screen` 看 `_composer_holds_paste`——还卡就重按 enter，最多 `INJECT_VERIFY_TRIES` 次直到输入框空。用「我的消息还躺在框里吗」这个**直接信号**，不是「Claude 忙不忙」那个分不清的 agentStatus。参照 §2.10 `_drive_picker` 已验证的闭环模式。
3. **第三层·极兜底（仅 N 次全失败才触发）**：重按 N 次仍卡 → `_inject` 返回 False → 主调用点 `card_send` DM 喊主人「上一条注入后没提交成功·请重发 / @我 /screen」。根治静默黑洞。

**常量**（`feishu_bridge.py`·e2e 调）：`INJECT_SETTLE_BASE=0.3` / `INJECT_SETTLE_PER_CHUNK=0.03` / `INJECT_SETTLE_CAP=3.0` / `INJECT_VERIFY_TRIES=5` / `INJECT_VERIFY_POLL=0.4`。

**成本**：短消息 ~600ms→~712ms（+112 一次校验·换「永不静默卡住」）；长消息 ~5600ms(常卡)→~7200ms(可靠·多的相对本就 5s 的 paste 是零头)。

**和 §2.13 的分工**：本节（§2.12b）治「消息**从没提交**·卡输入框」（同步·`_inject` 内自愈）；§2.13 治「消息**已提交但撞 auto-compact 被吃**」（异步·doctor 兜）——两个不同失败，各管各。

---

## § 2.12c · /stop 清输入框：有界轮询 + 复用 §2.12b 检测（2026-07-18 根治「慢会话漏清 + 措辞时有时无」）

> Codex的`/stop`使用原生`turn/interrupt`，在生命周期与输入锁内核对当前thread及turn，空闲或已失败结束只回报并保留会话，未知状态不回退到退出按键。已失败回合被主人停止后记为cancelled，不能被看门狗再开新会话；后续新回合单独判断。Claude/Kimi仍沿用下面既有输入清理路径；其历史验证范围不得冒充Codex保证。

**历史验证范围（2026-07-18 · Claude throwaway 逐键验，仅用于显式 /stop）**：
- **能清空整个输入框的键只有【单 `ctrl+c`】**（框非空 → 清空且不退出）。`escape` 实测**清不掉**；`ctrl+u` wmux **根本不支持发**（支持键仅 enter/tab/ctrl+c/ctrl+d/ctrl+z/ctrl+l/escape/方向键）→ 旧注释提 `ctrl+u` 作废。
- 当时 Claude 样本中，单次 Ctrl+C 清稿、快速连按才退出；这不是跨平台安全保证。2026-10-29 已证 Codex 普通投递中的自动 Ctrl+C 会触发回合中断，不能将本节经验用于自动清稿；该投递路径已按 §2.12b 移除。
- **旧 `_composer_draft`（只认【行首】❯）有渲染漏判**：composer 的 `❯` 有时黏在 ─── 分隔线**行尾**（不在行首）→ 旧检测漏看草稿、误判「空」→ 不清。已退役，换成 §2.12b 的 `_composer_holds_paste`（`rfind("❯")`·rendering-robust）。

**修法（SSOT：`feishu_bridge._stop_clear_composer` + `/stop` 分支）**：
1. Claude/Kimi的`/stop`先从pending账本取「被打断消息原文」当marker（在B1清账之前）→ ctrl+c打断 → `_stop_clear_composer`有界轮询（`STOP_CLEAR_TRIES=10 × STOP_CLEAR_POLL=0.4s ≈ 4s`窗口）。Codex不进入此分支。
2. 每轮读屏 `_composer_holds_paste(scr, marker)`：残留在 → 补【单】ctrl+c → 下轮确认；见过残留后变空 = **cleared** / 整窗没见 = **empty**（消息没退回框/本就空）/ 窗末仍在 = **residual**（顽固·喊人去看）。
3. **措辞反映实际结果**：Claude/Kimi清稿分支带`已清空` / `本就是空的` / `仍有残留`；Codex分别报告已请求停止、回合已结束或停止尚未确认，不声称清除了草稿。marker检测避开占位符「Try …」误判。

**验证**：真机 e2e 3 例（基本清 / 空框 / **慢会话草稿 1.8s 晚退回·旧固定 0.8s 必漏·轮询仍 catch = RED→GREEN**）+ CI 单测 5 例（`tests/test_stop_clear_composer.py`）。⚠️ 需**重启桥**才生效（进程持旧码）。

---

## § 2.13 · 注入投递保证（撞 auto-compact 不再静默黑洞 · 2026-06-18 根治）

**当前边界（2026-09-13）**：新飞书消息由 §2.4.4 收件箱负责交接，不再写旧 pending 以触发静默重投。Codex app-server 路径即使读到 cron/旧版本留下的 pending，也只检查与提示，不凭 outbox 零增长再次提交。下面保留非 app-server 的旧 pending/cron 路径及历史事故依据；不能用这些历史判据替代当前入站交接合同。

> 一句话：桥注入一条消息后**记一笔 pending**；若那一轮被 **auto-compact 吃掉**（上下文满时提交触发压缩、消息没被当成 turn 处理、会话回 idle、零回复），doctor 会**检测到并必达重投 + 通知你**——不再像以前那样无声丢失、你干等不到回复。

**病根（twitter 实证 · 2026-06-18）**：注入是 fire-and-forget·假设 hook→outbox→drainer 必回。但消息撞 auto-compact → 被吃 → turn 没发生 → 零 outbox 活动 → 无 answer → **静默黑洞**（桥日志还写「已注入·回复走 drainer」当作交付）。以前没会话在「桥等回复时」撞过 compact·这条路从没走过。

**结构化信号 · 纯桥侧（无新 hook · 只需重启桥 · 免 respawn）**：
- **记 pending**：`on_message` 正常注入后 → `bridge-pending-<bot>.json{ts, size0=注入时 outbox 字节数, attempts}`（`bridge_outbox.pending_write`）。
- **活动 = outbox 字节增长**：每 bot 独立 outbox 文件 → 只有它自己的 hook(progress/answer)写入才让它变大 → `getsize` 涨 = 那一轮真发生了（O(1)·精确·无同秒 ts 歧义）。
- **检测**（`bridge_outbox.pending_status`·doctor 每 30s per-bot 调）：`size 涨`=**active**(turn 发生/进行中 → 信任 drainer → 清 pending) / `零活动 + 超 PENDING_TIMEOUT_SEC(120s)`=**stuck**(疑被吃/卡) / 否则 **waiting**。
- 🚨 **重投前【结构闸】`_pending_reinject_blocked`（2026-06-19 根治频繁误报·用户最烦）**：「outbox 零活动 + 超时」**≠ 真撞 compact**——**长思考开场 / 纯文字回答 / 等你答题** 都零 outbox 却在跑（实证 cartoonMV 长思考 127s 被冤判重投）。判 stuck 后**两道结构信号确认真没在处理才放行重投**：① **picker 待答**(`bridge-picker` 在)=正常暂停等答→不重投；② **wmux `agentStatus != 'idle'`**(`running`/`waiting`/`working`)=会话还活着在跑→不重投（实证：活跃 turn 全程非 idle·哪怕长思考 115s 也不翻 idle；~~只有真回空闲提示符/死壳才 `idle`~~【⚠️ 此假设 **2026-07-18 实测证伪**·见本节末表：`idle` 只代表「无 agent 裸壳」·活会话在跑/空闲都非 idle】）。只有 picker 无【且】`agentStatus=='idle'`/读不到 → 才算真撞 compact·放行重投（**注：此闸建在被证伪的假设上·档2 将换 transcript 信号·见本节末**）。
- **必达恢复**（`_recover_pending` closure）：过闸后 stuck 且 attempts<1 → **重投**那条消息(compact 后上下文已空) + DM「已为你自动重投」+ 重置计时(attempts=1)；重投后仍 stuck → DM「重投仍无响应·请手动重发 / `/close` 重开」+ 清 pending（**给 guard·不循环**）。
- 🔴 **重投不撒谎（B2·2026-07-18 根治）**：`_inject` 的返回/异常**当真**——注入抛错(会话已关/死壳)时**绝不再吞异常后照发「已为你自动重投·稍等回复」**（旧 bug·让你干等永不来的回复·yoach 日志实证）；改为**清账 + DM「⚠️ 没能重投·会话可能已关·请手动重发 / `/close` 重开」**。卡的数量不变·只是内容变成真的。
- 🔴 **控制命令清账（B1·2026-07-18 根治「/stop 后又乱重投」）**：`/stop` `/clear` `/close` `/new` = 主人明确「这活不要了 / 换会话」= **撤销投递契约** → 各分支开头 `bridge_outbox.pending_clear`。病根：`/stop` 以前只 ctrl+c + 回「已打断」，**从不碰 pending 账本** → 那笔「等回传」的账变成永久 stuck 雷（M 已被杀·永不回传·outbox 永远零活动+超时）→ doctor 每 30s 拿它掷骰子。**「有时候才触发」的真相 = M 在被 /stop 前有没有回传过任何东西**（有→size 涨→判 active→自动清账→无事；一个字节没回就被停→留雷）——跟你停没停无关·跟你停得早不早有关。

**实现**：`bridge_outbox.py`(pending_path/write/load/clear/status 纯函数) + `feishu_bridge.py`(on_message 记 pending · `_recover_pending` · `PENDING_TIMEOUT_SEC=120`) + `bridge_doctor.py`(doctor_loop 加 `recover_pending` dep·每轮 per-bot 调·异常不拖垮)。验证：pending_status 六态单测 + doctor 调用/抗异常 + 真会话挂真 hooks e2e（正常→active 不误投 / 打断模拟被吃→stuck / 重投真答出来）。

**已知边界（诚实·v2 · 2026-06-19）**：① ~~纯思考 >120s 误判重投一次~~ **已被 `_pending_reinject_blocked` 结构闸根治**（agentStatus 非 idle → 不重投）② 进度流过后 mid-turn 才 compact 卡死（size 已涨→判 active）→ 本机制不覆盖·由 §2.5 drainer 发卡超时 + §3 outbox backlog 自愈部分兜底 ③ 真撞 compact 那一刻 agentStatus 恰好还没回 idle（极短窗）→ 下一轮 doctor(30s 后)再判·最终仍会重投(不漏)。

> ✅ **agentStatus 假设【已证伪·结案】（2026-07-18 本机 4-workspace 同时采样实测·结原 2026-07-16 的「待复核」）**：旧假设「只有真空闲/死壳才 `idle`、非 idle = 在跑」**是错的**——
>
> | workspace | agentStatus | 真实状态 |
> |---|---|---|
> | `bot-tb25-link16`（采样时正在真跑） | **`waiting`** | 在跑 |
> | `bot-tb25-phd-taoci`（空闲） | **`running`** | 空闲 |
> | `Workspace 1`（裸壳·agentName 空） | **`idle`** | 无 agent |
>
> **结论**：`idle` 只出现在【压根没 agent 的裸壳】上；任何活着的 Claude 会话不管在跑还是空闲都报 `waiting`/`running`、**永不 idle**（我在跑却报 waiting、别人空闲却报 running·两个方向同时证伪）。→ `_pending_reinject_blocked` 的 agentStatus 闸实际只判「这 pty 还有没有 agent」，**判不了「在跑 vs 空闲」**（拿「会话死没死」的信号答「消息被吃了没」·问错问题）。
> **推论**：§2.13 想治的「真撞 compact 重投」因**活会话永不 idle → agentStatus 闸永远 block → 原始目的其实几乎从未生效**（只是没人发现）。
> **修法分档（SSOT：`docs/PLAN-918` Part B）**：**档1（本次 2026-07-18·B1/B2）** 先消灭「/stop 留雷」这个天天骚扰人的真实雷源 + 重投不再撒谎（不依赖 agentStatus·靠「控制命令即撤销契约」这条确定语义）；**档2（后续）** 把闸判据从「Claude 忙不忙」换成直接问 ground truth「M 到底进没进 transcript」+ fail-open 改 fail-closed（成本论据不成立：那是否决「每条都查」·这里每 120s 且只在已判 stuck 的罕见路径查一次）。

---

## § 2.14 · 会话死活判别（daemon 重启指纹 + agentName 软闸 · 2026-06-19 根治「关机重开后注进死壳」）

> 一句话：判一条会话能不能复用，**不再只看「pty 还在不在 `workspace.list`」**（这条被 wmux 重启恢复骗过）——而是 ① 先比 **daemon 实例指纹**（变了 = 这会话的 claude 已随旧 daemon 全死）② 再看 wmux 自报的 **agentName**（空 = 裸壳无 agent）。两道结构信号·不靠读屏。SSOT：`feishu_bridge._reuse_check` + `wmux_session.{pty_state,daemon_fingerprint}`。

**病根（2026-06-18 实证）**：你**关掉 wmux → 关机 → 开机 → 重开 wmux → 重启桥**后 @ bot，消息被**注进一个裸 bash 死壳**（飞书侧看到 shell 报 `command not found`·桥日志「已注入 pty=daemon-36ef7d9b」复用了重启前的老 pty）。根因 = `ensure_session` 的两道旧闸全被骗过：
- **`pty_alive`**：wmux 把 workspace **连同同一个 pty id + 屏幕 buffer 一起从 `~/.wmux/sessions.json` 恢复** → 老 pty 仍在 `workspace.list` → 返回「活」。**pty id 重启后被原样复活，结构上分不出死活。**
- **`_agent_live`(读屏)**：恢复的 pane 显示**冻结的旧 claude 屏幕 buffer**（含 `❯`）→ 读屏判「活」。读屏本就是最脆一环。
- **开机时间为什么救不了**：Windows **快速启动(Fast Startup)** 走混合休眠，关机→开机**不刷新** `LastBootUpTime`/`GetTickCount64`（实测停在 4 天前）→ 开机时间判死不可靠。

**修法 = `_reuse_check` 三道闸，全过才复用（任一不过即关掉重生）**：
1. **pty 仍在 `workspace.list`**（`wmux_session.pty_state` 一次 list 同时拿 alive + agentName）。
2. **daemon 指纹未变（主闸）**：spawn 时把 `~/.wmux/daemon.pid` 的 `pid:mtime` 盖进会话记录 `daemon_fp`；复用前比当前值。daemon **每次启动**（真重启 / 关机重开 / 快速启动开机 / 关掉 wmux 重开）都重写 `daemon.pid`（实测 mtime 钉在启动那刻、3h 不动 = 启动写一次·非心跳）→ 指纹一变 = 旧 daemon 底下的 claude 全死 → 作废重生。**指纹缺失（读不到 / 老记录无 `daemon_fp`）→ 跳过该闸·零回归**，绝不因读不到就误杀活会话。
3. **agentName 非空（软闸·辅）**：`workspace.list` 每 workspace `metadata.agentName` = wmux 自报在跑的 agent（`Claude Code`/`Codex CLI` = 活；`''` = 裸/死壳）。**只在 agentName 空 + 读屏也判裸 shell 时才判死壳**（双印证）——agentName 标签偶抖（实测会把 Claude 误标 Codex CLI、活会话偶尔闪空），故绝不靠它单独误杀。

**只重启桥不会误杀活会话**：单纯重启 python 桥**不重启 wmux daemon** → `daemon.pid` 不变 → 指纹匹配 → 正在跑的会话照常复用。daemon明确变化时，按PLAN-1260同时终止旧对话的自动恢复资格；下一条消息建全新对话，历史仍可手动恢复。未知身份不误杀，旧工作区未确认关闭时不得创建第二个工作区。

**过渡补强**：本修复前建的老记录无 `daemon_fp` → 首次「确认存活复用」时惰性补盖当前指纹（`ensure_session` 里·只在判定可复用=确认活时盖·绝不把死壳误盖成当前 daemon）→ 不必等它被重新 @ 才有指纹保护。

**激活**：改的是常驻桥代码 → `stop`+`start` 重启桥生效（**只重启桥进程·wmux 会话原样不动**）。新老会话都立即受保护（老会话靠过渡补强）。

---

## § 3 · robustness（你最关心的 · 四类情况全自愈）

| 情况 | 桥的自动处理 |
|---|---|
| @ 一个还没会话的 bot | 自动 `workspace.new` + ccp（首次 ~10-20s 起会话，桥先回「正在起…」） |
| 手关了某 bot 的 workspace/面板 | 下次 @它 → 检测 pty 没了 → **自动重生**，不用来电脑收拾 |
| 关了桥的 python 进程 | 重开 `start` → 单实例锁顶替 + 重连飞书 + 读注册表恢复；wmux daemon 没动 → 会话照常复用（指纹匹配·§2.14） |
| 重启电脑 / 关机重开 / 重开 wmux | wmux 持久化恢复 workspace（**连同同 pty id + 屏幕 buffer**）→ 但里面的 claude 已死。桥据 **daemon 重启指纹**（`daemon.pid` 变）判这些会话失效 → 下次 @ 自动关掉死壳重生（**不再注进裸 shell**·§2.14 · 2026-06-19 根治） |
| **wmux GUI 没开** | 桥回「wmux 没开，请先打开 wmux」（没 wmux 无法 spawn）→ 你开了 wmux 再 @ 即自动起会话 |
| **outbox 投递卡 / drainer 死（v8）** | `doctor_loop` 检出（backlog 久不推进）→ **自动重启 drainer**；连续多轮仍卡才 `notify` 喊人（保守自愈 · `bridge_doctor.py`） |

> **铁律（PTY 单向）**：桥能托管的会话**必须在 wmux 里**（要有 pty）。这正是 owned-session 的好处——会话由桥在 wmux 里亲手造，天然满足。
>
> **⚠️ v8 hook 过渡铁律**：hook 只在会话 **spawn 那一刻**（`--settings`）挂上 → **重启桥不会给已在跑的旧会话补 hook**。新会话自动带 v8 mirror；已在跑的会话要 respawn（`/close`+re-@ 或自然重启）才获得（§2.5）。

---

## § 4 · 配置与凭证（多 bot = 多飞书应用）

- **配置表** `feishu/bridge-bots.json`：每个 bot 一行 `{name, app_id_env, app_secret_env, at_name, cwd?}`（密钥不入表，只存 `.env` 键名；**不再有 pty_file**——pty 由桥 spawn 得到）。
- **每个 bot = 一个飞书自建应用**（一条长连接）：`python feishu/register_feishu_app.py --name "xhs-botN" --bot botN`（OAuth 扫码 · 预置权限+事件+长连接 · 凭据写 `.env` 各自键名）。**扫码只有你能做。**
- **白名单**：`.env` `FEISHU_BRIDGE_ALLOWED_OPEN_IDS`（你的 open_id · 全 bot 共享）。
- N 个 bot 都加进同一个群，群里 `@对应 bot` 说话。

---

## § 4.1 · 跨机可移植（多台电脑各跑各的桥 · 2026-06-16 · 方案 A）

> 📖 **装到新机器的完整 runbook**（requirements.txt / 怎么拿 wmux handler / 为什么之前拿不到 / **开机自启** / 排错速查）→ [`SOP-100-new-machine-setup.md`](SOP-100-new-machine-setup.md)。下面只讲可移植机制本身。

> 一句话：桥本来把 `.env` 路径和 bot 名册都写死成**一台机**的绝对路径（`E:\…\.env` + committed `bridge-bots.json` 里全是 `E:`/`machine-b`）。换台机（盘符/用户名不同）就读不到凭据、改名册又跟另一台机 git 打架。现在两处都改成「**不写死盘符 + 机器本地优先**」，每台电脑能各跑各的桥、各管各的 bot，互不冲突。

**① `.env` 路径跨机解析**（`feishu/bridge_env.py:resolve_env_path` · 桥/register/probe 三个入口共用）：
优先级 `XHS_ENV_FILE`（显式全路径）→ `VIBECODING_ROOT/.env`（每台机一次性设·权威位置）→ 从仓库逐级上溯找到的第一个 `.env`（无需任何 env var·兼容 `Post/xhs-card-gen` 与 `Post/tools/xhs-card-gen` 两种布局）→ legacy `E:\410_VibeCoding\.env` 兜底（绝不破坏老机器）。**不再写死盘符**（符合用户 CLAUDE.md 跨机铁律）。

**② 机器本地 bot 名册**（`feishu/bridge-bots.local.json` · gitignore · `bridge_env.bots_config_path`）：
- 该文件**存在 = 整盘接管**——桥**只跑**它列的 bot，整盘覆盖 committed `bridge-bots.json`（**不合并**）。理由：同一飞书应用两台机各连一条 WS 会撞，所以本机必须只连自己的 bot；且本机不碰入了 git 的共享文件 → **跨机零冲突**。
- 该文件**不存在 = 桥拒绝启动**（2026-08-17 事故后改 · PLAN-928）。committed `bridge-bots.json` 已降级成**空模板**（`bots: []`），只给人看 schema，绝不能再放真 bot。旧行为是「没有 local 就拿 committed 兜底跑」，而 committed 里当时躺着 7 只真 tb24 bot + 真 `.env` 键名，`.env` 又是跨机同步的 → **新机器一起桥就连上别人的飞书应用抢消息**（tuf19 抢了 tb24 六个半小时才被发现）。现在没名册 = `load_bots()` 打印可照做的引导后停住。
- 模板：`feishu/bridge-bots.local.example.json`（committed）。

**这台机挂个本地 bot 的完整步骤**（不需要把桥拆成独立仓库）：
1. `cp feishu/bridge-bots.local.example.json feishu/bridge-bots.local.json`
2. `python feishu/register_feishu_app.py --name 本机助手 --bot local1` → **你扫码**（凭据写进本机 `.env` 的 `FEISHU_BRIDGE_LOCAL1_APP_ID/SECRET`）
3. 编辑 `bridge-bots.local.json`：`cwd` 指向本机要驱动的仓库绝对路径（驱动哪个本地仓库就填哪个·不限 xhs）
4. `python feishu/feishu_bridge.py stop && python feishu/feishu_bridge.py start` 重启桥
5. 群里 `@本机助手` 说话 → 桥在本机 `workspace.new` + 按名册 profile 启动主 session 落在该 cwd → 驱动本机仓库

> **注**：`/cd` 书签（`bridge-cd-bookmarks.json`）暂仍 committed 指另一台机；本机要本地化它，同样放 `bridge-cd-bookmarks.local.json`（已 gitignore·目前桥未读 local 版·需要时再补一行解析）。挂本地 bot 不依赖 `/cd` 书签——cwd 在 bot 名册里直接指定。

---

## § 4.2 · bot 默认登录账号（Agent Profile SSOT · 2026-07-31）

> 一句话：名册只选择 `profile`；`feishu/agent-profiles.json` 唯一决定该 profile 的 runtime、home 和 launcher。任何 bot、手工主 session、独立 wmux worker 都不再自己映射账号路径。

**机制链（spawn 时账号怎么定）**：
`bridge-bots.local.json` 的 bot `profile`（或 `defaults.profiles.<runtime>`）
→ `feishu_bridge.load_bots()` 校验 profile
→ `agent_runtime.profile_spec()` 从 registry 派生 runtime/home/launcher
→ spawn 注入 `LINK16_AGENT_PROFILE=<profile>` 和 provider 所需 home
→ 该主 session 后续 spawn 的独立 wmux worker 继续使用完全相同的 profile。

```jsonc
{
  "defaults": {
    "profiles": { "claude": "ccp2", "codex": "cxp" }
  },
  "bots": [
    { "name": "tb24-xhs-arch", "cwd": "...省略其他非身份字段..." },
    { "name": "tb24-xhs-autopilot", "cwd": "...", "profile": "cxp" }
  ]
}
```

- 默认 bot 不写任何身份字段；provider 默认只在 `defaults.profiles` 写一次。
- 例外 bot 只写一个 `"profile": "<name>"`。禁止新写 `agent/account/claude_config_dir/codex_home`。
- `cxp` 是本机推荐/默认 Codex profile；`cx` 保留为独立可选 profile。
- `/account <profile>` 先做 registry + 本机可启动 doctor，失败不关当前会话；成功后用加锁原子写只持久化 `profile`，并清理旧 identity 字段。
- 新 profile、新 bot、用户级入口或仓库 worker 统一走 `$agent-profile-governance`。

**懒启动（lazy launch）：`/cd` `/account` 都【只选·不起会话】，发第一条正式消息才冷启（2026-06-26 改）**。
- **动机**：旧模型里 `/cd` 选目录、`/account` 切账号都【各自立刻起一个会话】，且 `/account` 还会把 `/cd` 的选择清掉 → 想「又切账号、又走 `/cd` 交互选目录」时，先输哪个哪个就先起会话、另一个被冲掉，根本没法叠加。
- **新模型（与「没有任何命令、直接发第一条消息就自动起会话」对齐）**：`/cd <选中>` / `/account <profile>` 只做**暂存**——关旧会话 + 分别持久化 `cwd` / `profile` 并清掉 runtime 字段，**都不 `spawn`**。真正起会话推迟到下一条正式消息，由 `ensure_session` 一次冷启。
- **互不清除**：目录和 profile 是不同字段；先 `/cd 74`、再 `/account cxp`，下一条正式消息仍在目录 74 用 CXP 冷启。
- **不挑就直接发消息** → `ensure_session` 在「当前（暂存的或默认）目录 + 当前账号」冷启，零额外步骤。`/close` 仍清空全部暂存 + 账号回名册默认。
- **代价**：~15s 冷启从「`/account` 后台预热」挪到「发消息之后」；换来「切目录 + 切账号任意叠加、互不抢起空会话」。没有任何后台 watchdog/doctor 会主动 spawn 无会话的 bot（实证：`spawn`/`ensure_session` 只在 `on_message` 触发），故暂存态不会被提前点火。

**注册新 bot 自动选 profile**：`register_feishu_app.py --profile <name>` 在 OAuth 前 doctor，并在注册成功后 upsert 本机名册。未显式传时只继承同 runtime 主 session 的 `LINK16_AGENT_PROFILE`，否则用 `defaults.profiles.<runtime>`；绝不从 provider home 反推。

---

## § 4.3 · 注册 Monitor：人工动作完成后跨 turn 唤醒发起 bot

Device Grant 的 SDK 会在注册命令内部同步轮询授权结果；它能证明 OAuth 已完成，却不能在调用它的 Claude/Codex turn 已结束后主动再开一轮。Link16 因此把“平台回调”和“agent 唤醒”分成两层：

1. `register_feishu_app.py --background` 在等待 OAuth 前创建无密钥注册状态，并分别启动独立的 Device Grant worker 与 `registration_monitor.py`；发起 tool/turn 退出不会杀掉轮询。
2. 新建时 SDK 使用 `create_only=True`，在 `addons.scopes` 一次预填两种身份的目标。续接固定原 App ID，已能读取原应用时先核缺口。安装会话核对账号、组织和发布条件，通过 `links --job <id> --watch` 读取有效的官方页面。
3. 注册器只在 SDK 返回完整 `client_id/client_secret`、凭据落盘、registry 与本机 roster 都成功后，把 OAuth 里程碑写为 `registered`；`polling` 不是成功。
4. `registered` 后，Monitor 独立回读原应用已生效权限。传播期后仍有已证缺口才产生 `permissions_review` 事件。已齐的应用直接进入下一项核验。
5. Monitor 独立于发起 turn 存活，继续机械检查权限、owner 与所选群；默认在权限两次核验后用所选账号和 bot cwd 真启动 `--version` 探针，再以 `start --bot <name> --only-missing` 补缺失桥和守护进程。现有健康进程保持，连接控制状态就绪才记 `bridge_ready` 并提示私聊认主；模型回复仍需真实往返验证。
6. 有 `notify_bot` 时里程碑经原 `ensure_session()` + `_inject()` 注回发起 bot，三 runtime 共用这条链。首 bot 没有该通道时安装会话持续读本地 `links`，不声称无回调也能自动唤醒；Monitor 本身的检查与补起不依赖会话在线。

状态文件位于 `feishu/_state/bridge-registration-<job-id>.json`，状态机为：

```text
armed → oauth_waiting → registered → manual_pending → ready
                                    ↳ permissions_review（已核实有缺口）
未完成的任务可进入 failed / expired / cancelled
```

每个里程碑使用稳定事件 ID `<job-id>:<stage>`。投递语义是 **at-least-once**：正常轮询与进程重启不会重复已确认事件；若进程恰在 TUI 已提交、receipt 尚未落盘之间崩溃，可能带同一 event ID 重投，接收方必须把该 ID 当幂等键。不得宣称 exactly-once。

### 企业注册的完成条件

注册器和 Monitor 使用相同的权限清单。企业后台以权限名和身份两次回读；选用共享群时还须核实际成员关系。桥连接就绪并完成认主后，Monitor 在该应用的 CLI profile 中启动本人授权，分批回读已授项目。完整范围和实际姓名检索都通过后，企业任务才进入 `ready`。真实私聊往返和文档读取用业务样本另验。注册命令与企业目标集合见 [SOP-120](SOP-120-feishu-register.md) 和 [SPEC-220](SPEC-220-feishu-scope-baseline.md)。

### 并发、持久化与秘密边界

- “查 session → `ensure_session` → `_inject`”整体持有按目标 bot 的跨进程锁；桥真人消息、cron、watchdog 与 Monitor 使用同一把锁，防双 spawn 和 paste 交错。
- 注册器与 Monitor 更新同一 job 时必须锁内重读、合并，以唯一临时文件 + `os.replace` 原子替换。
- 长期 job 状态与日志只允许 app ID、env 键名、bot/profile/capability、群 ID、阶段、时间和脱敏错误；严禁 app secret、tenant/user token、Device Grant 临时码与授权 URL。唯一短期交接文件 `feishu/_state/registration-links/<job>.json` 仅保存官方 HTTPS 授权 URL 与过期时间，登记成功、过期或终止即删除；不进入 Git、日志或普通诊断。第二阶段权限链接现读权限后重建，不落盘。
- scopes API 或群 API 报错属于 `unknown/retry`，不得伪装成“未授权/未入群”；owner 文件必须存在且含有效 open_id 才算完成。
- 应用 owner、应用审核管理员、企业超级管理员是三个概念。API 只能返回哪一层就标哪一层，查不到姓名时写“不可判定”，禁止用 app owner 冒充企业管理员。

---

## § 5 · 验收测试（owned-session 端到端）

- **T1 冷启动自动起会话**：啥都不开 → 建第 2 bot → 群里 @它发一句 → 桥自动 `workspace.new` + ccp → claude 处理 → 回飞书。
- **T2 自动重生**：T1 通后，手动 `workspace.close` 那个 bot 的 workspace → 再 @它 → 自动重建 + 回话。
- **T3 桥重启**：kill 桥 python → `start` → @它 → 仍能用（复用或重生会话）。
- **T4 多 bot 隔离**：两个 bot 各自独立会话，同群分别 @ 各下指令，互不串台。
- **T5 Kimi 原生回传**：把测试 bot 切到 Kimi profile 后从 owner DM 发一个“公开当前动作 → 只读工具 → final”任务；验收 `config.toml` 原生 hook 被加载、Wire observer 产出 commentary/tool/final、互动卡标题取当前 `session_work`，且 outbox/卡片不含 `think` 与工具原文。

---

## § 6 · 实现状态（v8 回传重构 · 2026-06-16 已部署 + 真机验证）

全部 ✅ 已实现并跑通（v8 三层测试全绿 + 真飞书 live 验证 · 详 `_autopilot/_BRIDGE-HARDENING-LOG.md` / `_BRIDGE-V8-PLAN.md`）：

- **owned-session 多 bot**：`feishu_bridge.py` 接 `wmux_session`，每 bot 一进程一飞书长连接（lark_channel 单进程只能跑一条 WS，故每 bot 各起一个隐藏进程）+ 会话死自动重生 + 桥重启自恢复。
- **已删旧物**：`supervisor.pty` 单指针 / `register_supervisor.py` / 认领 / wsid8 全删；`bridge-bots.json` 去 pty_file 加 cwd。**v8 又删**：`mirror_tailer`/`_deliver_turn`/`_drive_turn`/进度卡渲染 + 5 常量（−190 行·feishu_bridge.py 1132→942）。
- **斜杠命令**：桥自己认 `/clear /cd /screen /stop /close /help`；**其余 `/xxx` verbatim 透传进 ccp**（`/resume`/`/rename`/`/model`…·不缀 `[飞书]` 标记）。普通消息的 `[飞书-<bot>]` 标记移到**末尾**（不挡 slash·v8 回传不依赖它·仅人读 + 总控 notify 抑制 + vestigial pin 子串匹配）。
- **回复管线（v8）**：**Stop hook 写 outbox（答案）+ PostToolUse hook 写 outbox（进度）→ `outbox_drainer` 唯一发送引擎读 outbox 发**（§2.5）+ **飞书互动卡片**（§2.6）+ **必达四级降级**（§2.6）+ **`doctor_loop` 机械自愈**（§3）+ trace id 日志（§2.7）。覆盖首轮 / 长 turn / autopilot 永不结束 / **background-shell 唤醒轮** / 补发不淹没（旧轮询全挂的 5 场景·v8 测试台实证）。
- **Kimi 原生回传（2026-09-21）**：`KIMI_CODE_HOME/config.toml` 的 `UserPromptSubmit` 负责输入确认、路由和工作行上下文；session-pinned Wire observer 把公开 text/todo/tool/final 投影到同一 milestone/answer outbox。Kimi 0.41 真实 CLI、真实 Wire、可选升级菜单消除与完整 owner DM T5 均已验证：`tb26-ccp` 使用 `kp` 在 session `session_4ac972b0-2169-46bc-ac97-9ba40110c2d1` 产生两段公开 commentary、Todo 0/3→3/3、安全工具摘要与 final；进度卡 `om_x100b6420ca5cd4b0b1d57789fb24344` 创建后原地编辑 4 次，终答卡 `om_x100b6420c95c80a4b4aaee428b64d21` 送达 owner DM。安全表面未出现 `think`、工具入参/结果、命令正文或工作目录输出，工作行标题在首卡创建前已切成当前验收任务。
- **新增文件**：`feishu/hooks/{bridge_stop,bridge_posttool}.py` · `feishu/bridge_outbox.py`（drainer）· `feishu/bridge_doctor.py`（自愈）· `feishu/bridge_feishu_probe.py`（验真送达 tool）· `jsonl_reply_extract.last_turn_reply()`。运行时生成 `_autopilot/bridge-hooks.json`。
- **消息串行锁** + **owner 自动信任**（§7）。
- **多媒体通道（§2.9 · 2026-09-18）**：入站 `on_message` 的图片沿用 SDK；文件、音频和视频统一按官方 `type=file`，通过 message-resource 端点以 8 MiB `Range` 分片下载（逐片核对 `Content-Range`，先写 `.part`，完成后原子改名），因此不再受完整 GET 的 100 MB 限制。附件落到 `feishu/_state/inbox/<bot>/<日期>/` 后只向 agent 注入【本地路径】；出站路径不变。
- **配套**：喇叭瘦身（`scripts/notify.py` 只发告警+里程碑）+ 看门狗 v0.10（ARCH-310）+ SOP-005（起总控流程不再手写 supervisor.pty）。

---

## § 7 · bot 的自助能力（被飞书桥 spawn 的 Claude 该知道的）

> 你（`feishu_bridge.py` 在 wmux 里 spawn 出来的 Claude）= 某个飞书 bot 的后端会话。除了干活，你天生还能：

- **自查「我是谁 / 在哪个群 / 谁是 owner」**：用 `.env` 里本 bot 的 `FEISHU_BRIDGE_<BOT>_APP_ID/SECRET` 调飞书 open-apis（`https://open.feishu.cn/open-apis`，绕代理 `NO_PROXY=feishu.cn`）—— 拿 tenant_access_token → 查 bot 显示名 / 所在群(chat list) / owner。**这是你本来就能做的，别绕半天**（2026-06-15 实证：default bot 被问「在哪个群叫什么」时绕了半天才想到调 API）。封装见 ROADMAP「飞书 API 工具」。
- **自助建 bot**：`python feishu/register_feishu_app.py --name X --bot Y`（扫码建新智能体应用）。删 / 改名 / 改头像 = 待 ROADMAP 调研（飞书 API 或手机端）。
- **消息串行**：同一 bot 同时收多条消息 → per-bot `asyncio.Lock` 串行处理（Zara 式「运行中消息排队下一轮」· 防并发注入交错丢回复 · 2026-06-15 修）。
- **owner 自动信任**：每个 bot **首个 @ 它的人自动成 owner**（之后只认它 · 免手维护白名单 · open_id 是 per-app 的故必须如此 · 保留 `.env` 全局白名单兼容）。
- **消息样式**：回复走**飞书互动卡片流式发**（实时进度 + 最终答案 + 过程小结），超长自动转分条普通消息，详见 §2.6——你（bot 会话）不用自己管发送格式，桥统一处理；你只管把答案写好（markdown 写法即可）。
- **🔑 主动发 DM + 自查送达（档1 自助协议 · v7.14）**：你看到对话里 `[飞书-<bot>]` 标记 → 你就是那个 bot 的后端（不确定就看最近的 `[飞书-X]`，X 即 bot 名）。① **默认 tailer 已自动把你的回复回传 DM**，你不用管；**只在用户显式说「走 DM 发给我」或你怀疑没送达时**手动发：`python feishu/feishu_bridge.py send --bot <bot> --file-as-text reply.md --json`（这是明确把正文发进聊天框；要发原始附件用 `send_feishu_file.py --file`）。旧 `send --file` 会机械报错，防止把附件误拆成消息。② **自查上一条送没送**：Read `_autopilot/bridge-receipts-<bot>.jsonl` 尾部（`delivered`/`via`/`timed_out`），或跑 `python feishu/feishu_bridge.py doctor`。

---

*ARCH-101 · owned-session · 2026-06-15 P140（多 bot 每进程一 WS + 串行锁 + owner 自动信任 + bot 自助能力 + **互动卡片流式回复 §2.6 + jsonl 钉死防串台 §2.5 + 必达四级降级 + trace 日志监控 §2.7**）· 2026-06-16 加 **多媒体通道 §2.9（入站收图真下载+注入本地路径 / 出站 send --image · SDK 原生 API）** + **交互弹窗转发 §2.10（AskUserQuestion 读屏发现→飞书列选项→你回数字/文字→桥驱动按键·不盲选·看门狗 picker 安全闸）**· 取代 inject-supervisor.pty。配套 ARCH-310（看门狗 v0.10）/ ARCH-320 / SOP-005 / ROADMAP-remote-agent-control。*
