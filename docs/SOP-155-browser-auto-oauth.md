---
doc_type: SOP
doc_id: SOP-155
title: Link16 三层防授权卡死、无头浏览器治理与全舰队权限推齐流程
status: active
purpose: 建立「官方 OAuth refresh_token 静默保活 + 独立无头浏览器统一登记与真实体检 + 高频文档 bot 写权分流」三层合规闭环，彻底替代易弹窗 chrome-direct，避免智能体交付收尾卡死在授权环节。
owns:
  - 全机官方 OAuth refresh_token 定时静默保活与合并冷却告警（feishu/feishu_oauth_keepalive.py）
  - 独立持久化无头浏览器 link16-feishu-auto 与受管浏览器清单（type=chrome，禁默认回退 chrome-direct）
  - feishu/feishu_oauth_auto.py 接口规范（setup / check / browsers / approve-url / sync-scopes）
  - 合规边界与高频文档 bot 写权 vs --as user 分流口径
does_not_own:
  - 飞书应用首次注册建应用流程（见 SOP-120）
  - Proactive 业务巡检与工作台规则（见 SOP-150）
read_when:
  - 需要防止本机全部 bot 因超过 7 天未调用 --as user 而静默过期
  - 需要体检或一次续登独立无头浏览器 link16-feishu-auto，或登记其他业务无头浏览器
  - 需要自动点击飞书 Level 3 免审 OAuth / Device Grant 或全机批量推齐权限
  - 新机器首次配置 Link16 网页端与 OAuth 自动执行环境
last_reviewed: 2026-12-14
---

# SOP-155 · Link16 三层防授权卡死与无头浏览器治理

> **核心原则**：靠第一层官方 `refresh_token` 定时静默保活避免令牌过期；靠第二层独立 `type=chrome` 无头浏览器与真实登录态体检消除桌面 Chrome 弹窗与假阳性；靠第三层高频文档 bot 写权减少个人 OAuth 单点依赖。遇 `force_login=true`、CAPTCHA、MFA 或原生安全弹窗一律立刻停机交主人一次合规操作，绝不绕过。

---

## 1. 第一层：全机官方 OAuth `refresh_token` 静默保活

飞书用户 OAuth `access_token` 有效期 2 小时，`refresh_token` 为 7 天滑动窗口。实测通过官方只读接口 `/open-apis/authen/v1/user_info --as user` 换票时，服务端同时顺延 `refreshExpiresAt` +7 天，全程零浏览器、零弹窗。

| 子命令 | 作用 | 示例 |
|---|---|---|
| `status` | 只读盘点本机名册全部 bot 的 `status`、`refreshExpiresAt` 与剩余小时数 | `python feishu/feishu_oauth_keepalive.py status` |
| `run` | 对存活且需续期 bot 调官方 `user_info --as user` 静默顺延 7 天并回读验真；可选联动无头浏览器体检与单条合并告警（24 小时冷却防刷屏） | 预演：`python feishu/feishu_oauth_keepalive.py run`<br>执行：`python feishu/feishu_oauth_keepalive.py run --apply --check-browser --notify-bot tb26-link16` |
| `install-task` | 预览、注册或卸载每日静默运行的 Windows 计划任务 `Link16-OAuth-Keepalive`（使用 `pythonw.exe`，零控制台弹窗，支持休眠补跑） | 预览：`python feishu/feishu_oauth_keepalive.py install-task --notify-bot tb26-link16`<br>注册：`... --daily-at 09:30 --apply`<br>卸载：`... --unregister --apply` |

- 默认刷新阈值 `--refresh-within-hours 120`（剩余不足 5 天或状态为 `needs_refresh` 时刷新），每天巡检一次即可让每只存活 bot 稳定每 2 天顺延一次 7 天窗口。
- 发现已过期 bot 或 `link16-feishu-auto` 登录态失效时，仅向主人合并发 1 张 Card 2.0 通知并记录指纹，24 小时内同状态不重复打扰。

---

## 2. 第二层：受管无头浏览器治理与零弹窗约束

- **禁用默认回退 `chrome-direct`**：`feishu/send_as_user_web.py` 的 `discover_chrome_direct_browser()` 默认仅发现独立的 `link16-feishu-auto`（`type=chrome`），找不到时明确 fail-closed 报错，不再静默回退到会触发 Chrome 远程调试弹窗的 `chrome-direct`。`feishu/feishu_oauth_auto.py` 全面禁止 `chrome-direct`。
- **真实双端点体检**：`feishu/feishu_oauth_auto.py check` 依次验证 `https://accounts.feishu.cn/`（确认跳转 `/accounts/security/`、正文长度 ≥ 80 且含本人姓名）与 `https://open.feishu.cn/app`（确认正文长度 ≥ 120 且含开发者后台标识），彻底杜绝此前无头 `next/messenger` 渲染 `"Error"`（`body_len=5`）仍凭标题「飞书」误报已登录的假阳性。
- **合规墙秒停**：`approve-url` 与 `sync-scopes` 在每次轮询先读 `location.href` 与正文，命中 `force_login=true`、`/accounts/page/login`、CAPTCHA、MFA 或扫码登录墙立即中止并关闭会话，返回 `blocked_by` 与两步续登命令，不再挂死 90 秒或误点页面。

### 2.1 一次初始化或续登（新机器 / 遇 `force_login=true` 时）

1. **安装 `browser-act-cli`（若本机尚未安装）**：
   ```powershell
   python -m pip install --user uv
   python -m uv tool install browser-act-cli --python 3.12
   ```
2. **只读自检**：
   ```powershell
   python feishu/feishu_oauth_auto.py setup
   ```
3. **经主人确认后二选一完成一次登录**：
   - **路径 A（推荐，不碰主 Chrome）**：
     ```powershell
     python feishu/feishu_oauth_auto.py setup --apply --headed-login
     python feishu/feishu_oauth_auto.py setup --finish-login
     ```
   - **路径 B（经确认复用本机已有 Chrome Profile，可能短暂关闭主 Chrome）**：
     ```powershell
     python feishu/feishu_oauth_auto.py setup --apply --import-profile <PROFILE_ID>
     ```

### 2.2 五个标准 CLI 接口（`feishu/feishu_oauth_auto.py`）

| 子命令 | 作用 | 示例 |
|---|---|---|
| `setup` | 体检、建 `link16-feishu-auto`、拉起一次 `--headed-login` 或 `--import-profile` 并验活 | `python feishu/feishu_oauth_auto.py setup` |
| `check` | 双端点真实无头体检 `accounts.feishu.cn` 与 `open.feishu.cn/app` 登录态 | `python feishu/feishu_oauth_auto.py check` |
| `browsers` | 列出本机全部独立受管 `type=chrome` 浏览器与遗留 `chrome-direct` 风险项；支持登记新的专用无头浏览器 | 审计：`python feishu/feishu_oauth_auto.py browsers`<br>登记：`... browsers --register --name <名> --purpose "<用途>" --apply` |
| `approve-url` | 核验全页本人身份后点击官方免审 `Authorize`，遇合规墙立刻中止；附 `--bot` + `--device-code` 自动换票回读 | `python feishu/feishu_oauth_auto.py approve-url --url "<URL>" --bot <bot> --device-code "<dc>"` |
| `sync-scopes` | 以基准 bot 或 `--scopes` 自动过滤全部 Level 4 权限，单无头会话批量推齐单只或全机 bot 并回读验真 | 预演：`python feishu/feishu_oauth_auto.py sync-scopes --all-roster`<br>执行：`... --apply` |

---

## 3. 第三层：高频共享文档与表格权限分流

| 类别 | 推荐写入身份 | 原因与落点 |
|---|---|---|
| 团队协作 PRD、规格书、验收表、周报表 | 优先 `--as bot`（给协作群或对应执行 bot 授予文档可编辑权限） | 使用 `tenant_access_token` 自动签发，永不因 7 天 OAuth 过期或 `force_login=true` 卡死 |
| 他人所有且无法开放 bot 写权的文档/表、本人聊天、假勤、邮箱、OKR | 保留 `--as user` | 受第一层每日静默保活 + 第二层无头浏览器体检与合规续登闭环兜底 |

---

## 4. 硬安全闸门（绝不可绕过）

1. **绝不绕过合规拦截页**：遇 `force_login=true`、扫码登录、MFA、CAPTCHA 或 Chrome/系统安全确认弹窗立即停止自动化并交主人手动处理。
2. **绝不触碰 Level 4 管理员审批权限**：`sync-scopes` 内置读取 `feishu/feishu-scope-levels.json`，自动剔除任何 `user=4` 权限，仅同步企业免审 Level 3 权限。
3. **逐页核对全页文本身份**：每次点击 `Authorize` 前核实本人姓名或租户锚点；缺锚点、不符或命中拦截页立即中止。
4. **会话强制关闭且不导出凭据**：所有调用在 `finally:` 关闭 `browser-act` 会话，绝不导出 Cookie 或跨 bot 复制 OAuth Token。
