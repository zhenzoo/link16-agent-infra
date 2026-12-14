---
name: link16-browser-auth
description: Link16 专属无头浏览器管理、官方 OAuth 定时静默保活与全舰队权限推齐入口（跨 Claude/Codex/Kimi/AGY 四平台通用）。覆盖全机官方 refresh_token 静默续期与合并告警（feishu_oauth_keepalive.py）、独立持久化无头浏览器 link16-feishu-auto 与全机受管无头浏览器登记体检（禁用默认回退易弹窗 chrome-direct）、以及飞书 Level 3 免审 OAuth 自动核验点击。遇 force_login/登录墙/CAPTCHA/MFA 或原生安全弹窗即停并交主人一次介入，绝不绕过、绝不请求 Level 4 管理员审批权限。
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
3. **新机器初始化或遇 `force_login=true` 后一次合规续登**：
   ```powershell
   python feishu/feishu_oauth_auto.py setup
   python feishu/feishu_oauth_auto.py setup --apply --headed-login
   python feishu/feishu_oauth_auto.py setup --finish-login
   ```
4. **单条免审授权点击与全舰队 Level 3 权限推齐**：
   ```powershell
   python feishu/feishu_oauth_auto.py approve-url --url "<verification_url>" --bot <bot> --device-code "<dc>"
   python feishu/feishu_oauth_auto.py sync-scopes --all-roster
   python feishu/feishu_oauth_auto.py sync-scopes --all-roster --apply
   ```

## 3. 第三层：高频共享文档优先用机器人协作者写权

- 凡协作群或具体 bot 已有文档/表格可编辑权限的资源，写入统一走 `docio_cli.py --bot <bot>` 默认 bot 身份（`tenant_access_token` 永不触发个人 OAuth 过期）。
- 仅在文档未开放 bot 写权，或业务本身属于个人数据域（本人消息、邮箱、假勤、OKR）时使用 `--as user`，由第一层保活与第二层巡检兜底。

## 4. 合规红线（绝不可绕过）

- 严禁绕过或自动点击飞书 `force_login=true`、登录墙、扫码、MFA、CAPTCHA 或 Chrome/系统远程调试确认弹窗；`approve-url` 检测到上述拦截页后立刻停机关闭会话并回传恢复命令。
- 严禁默认回退到易弹窗的 `chrome-direct`；所有受管任务均使用独立 `type=chrome` 无头浏览器。
- 严禁请求 Level 4 管理员审批权限，严禁跨 bot 复制 OAuth Token，严禁导出浏览器 Cookie。
