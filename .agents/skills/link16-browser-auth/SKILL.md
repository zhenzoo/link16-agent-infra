---
name: link16-browser-auth
description: 四平台通用的飞书登录态核验与自主恢复、原应用免审权限补齐、OAuth 续签、授权回读。专用会话失效先调用 browser-act 寻找已登录的本机资料，真实本人验证或管理员审批按官方流程处理。
---

# Link16 Browser Auth — 三层防授权卡死与无头浏览器统一入口

这是 Link16 基础设施级薄路由（跨 Claude / Codex / Kimi / Antigravity 四平台通用），实现与标准流程均在 Link16 仓库内（先定位 `LINK16_AGENT_INFRA_ROOT` 或当前 Link16 仓根）：

- **标准 SOP**：`docs/SOP-155-browser-auto-oauth.md`
- **第一层（官方 OAuth 静默保活）**：`feishu/feishu_oauth_keepalive.py`
- **第二层（受管无头浏览器与自动点击授权）**：`feishu/feishu_oauth_auto.py`
- **底层共享浏览器**：`browser-act` 托管的独立持久化无头 Chrome `link16-feishu-auto`（`type=chrome`，零弹窗、不占桌面 Chrome，默认禁止静默回退到 `chrome-direct`）

## 1. 第一层：全机官方 OAuth `refresh_token` 定时静默保活

飞书用户 `access_token` 有效期 2 小时，`refresh_token` 为 7 天滑动窗口。凡存活 bot 定期调官方只读 `/open-apis/authen/v1/user_info --as user` 即可自动顺延 7 天，全程零浏览器、零弹窗。

```powershell
python feishu/feishu_oauth_keepalive.py status
python feishu/feishu_oauth_keepalive.py run --apply --check-browser
python feishu/feishu_oauth_keepalive.py install-task --daily-at 09:30 --notify-bot tb26-link16 --apply
```

- 巡检发现已过期 bot 或 `link16-feishu-auto` 登录态异常时，仅经 `--notify-bot` 合并发 1 条 Card 2.0 提醒（默认 24 小时冷却防刷屏）。

## 2. 第二层：受管无头浏览器统一登记与真实登录态体检

1. **查看全机独立无头浏览器与遗留 `chrome-direct` 风险项**：
   ```powershell
   python feishu/feishu_oauth_auto.py browsers
   python feishu/feishu_oauth_auto.py browsers --register --name <名称> --purpose "<用途>" --probe-url "<URL>" --apply
   ```
2. **真实体检 `link16-feishu-auto` 登录态**（双端点实测 `accounts.feishu.cn` 与 `open.feishu.cn/app`，拒绝 `body_len < 80` 或 `Error` 空壳误报）：
   ```powershell
   python feishu/feishu_oauth_auto.py check
   ```
3. **专用浏览器失效或新机器初始化**
   ```powershell
   python feishu/feishu_oauth_auto.py recover
   python feishu/feishu_oauth_auto.py recover --apply
   ```
   先核专用浏览器。返回 verify_local_identity 时按 browser-act 的本机流程继续，--apply 只打开候选控制台，不表示已经登录。核本人、租户和登记应用，未匹配则按 --index 选择下一份。用可用的同身份窗口办理，必要时按 SOP-155 恢复专用浏览器。已授权资料选择和正常退出恢复，不再询问。只能本人完成的挑战按原流程等待回调。
4. **单条免审授权点击与全舰队 Level 3 权限推齐**
   ```powershell
   python feishu/feishu_oauth_auto.py approve-url --url "<verification_url>" --bot <bot> --device-code "<dc>"
   python feishu/feishu_oauth_auto.py sync-scopes --all-roster
   python feishu/feishu_oauth_auto.py sync-scopes --all-roster --apply
   ```

5. **应用权限与本人同意分别验收**
   - 用 `python feishu/bridge_scope_audit.py --bot <bot> --baseline --user-identity` 查原应用，按 SPEC-220 与 registration_scope_plan 区分租户、应用和用户权限。应用身份缺项在同一 App ID 的官方权限页按完整 scope 与身份精确勾选，只处理任务必要且无需审批的差集。核分页、滚动后已选集合、最终应用与租户。名称前缀相同不能合并。
   - 群成员和群消息分别核 im:chat.members:read、im:message.group_msg，核 bot 实际入群和数据范围。权限回读后实测原群成员查询和消息读取，勿打印消息。缺本人同意才走原应用 OAuth，过期链接原应用重发。只读验收不得代发消息。

## 3. 第三层：高频共享文档优先用机器人协作者写权

- 凡协作群或具体 bot 已有文档/表格可编辑权限的资源，写入统一走 `docio_cli.py --bot <bot>` 默认 bot 身份（`tenant_access_token` 永不触发个人 OAuth 过期）。
- 仅在文档未开放 bot 写权，或业务本身属于个人数据域（本人消息、邮箱、假勤、OKR）时使用 `--as user`，由第一层保活与第二层巡检兜底。

## 4. 合规红线（绝不可绕过）

- 结束失效会话，先按第二层恢复。不得绕过强制重新登录、本人扫码、MFA、CAPTCHA 或系统安全提示。
- 受管无头任务默认独立 type=chrome，禁止静默降级到 chrome-direct。原生已登录窗口按 browser-act 核身份后操作。
- 严禁请求 Level 4 管理员审批权限，严禁跨 bot 复制 OAuth Token，严禁导出浏览器 Cookie。
