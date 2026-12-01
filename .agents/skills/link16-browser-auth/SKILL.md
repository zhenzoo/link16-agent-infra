---
name: link16-browser-auth
description: Link16 专属无头浏览器自动点击授权与全机智能体权限推齐入口（跨 Claude/Codex/Kimi/AGY 四平台通用）。当需要自动点击飞书 OAuth / Device Grant 的 Authorize 按钮、建立或检查免弹窗的独立无头浏览器 link16-feishu-auto、或把基准智能体的 Level 3 免审权限一键同步到本机所有智能体时使用。直接调用 feishu/feishu_oauth_auto.py，禁止再用会弹窗冲突的 chrome-direct 或手写临时脚本，绝不请求 Level 4 管理员审批权限。
---

# Link16 Browser Auth — 无头自动授权与全舰队权限同步

这是 Link16 基础设施级薄路由（独立于飞书业务 Skill），实现与标准流程均在 Link16 仓库内（先定位 `LINK16_AGENT_INFRA_ROOT` 或当前 Link16 仓根）：

- **标准 SOP**：`docs/SOP-155-browser-auto-oauth.md`
- **确定性 CLI**：`feishu/feishu_oauth_auto.py`
- **底层共享浏览器**：`browser-act` 托管的无头持久化浏览器 `link16-feishu-auto`（`type=chrome`，自动被 `feishu_oauth_auto.py`、`send_as_user_web.py` 与 `feishu_web_workbench.py` 优先复用，零弹窗、不占桌面 Chrome）

## 1. 常用命令（直接调用，不造轮子）

1. **新机器 / 新用户一次初始化（查看状态与可导入 Profile，按确认后执行首次登录或导入）**：
   ```powershell
   # 只读体检 + 列出可导入的本机 Chrome Profile
   python feishu/feishu_oauth_auto.py setup
   # 路径 A（推荐，不碰主 Chrome）：弹出独立窗口让新用户登录一次飞书，完成后固化并无头验活
   python feishu/feishu_oauth_auto.py setup --apply --headed-login
   python feishu/feishu_oauth_auto.py setup --finish-login
   # 路径 B（经确认复用本机已有 Chrome Profile）
   python feishu/feishu_oauth_auto.py setup --apply --import-profile <PROFILE_ID>
   ```
2. **检查无头浏览器与飞书登录态**：
   ```powershell
   python feishu/feishu_oauth_auto.py check
   ```
3. **自动核验并点击单条飞书授权链接**（带 `--bot` + `--device-code` 自动换票验收）：
   ```powershell
   python feishu/feishu_oauth_auto.py approve-url --url "<verification_url>" --bot <bot> --device-code "<dc>"
   ```
4. **一键把本机基准 bot 的 Level 3 免审权限推齐到单只或全机所有智能体**：
   ```powershell
   # 先干跑看每只 bot 缺口（自动过滤一切 Level 4 权限，自动识别当前用户）
   python feishu/feishu_oauth_auto.py sync-scopes --all-roster
   # 确认后执行全自动无头点击授权与 API 回读验真
   python feishu/feishu_oauth_auto.py sync-scopes --all-roster --apply
   ```

## 2. 安全边界

- 只自动点击企业免审（Level 3）普通授权页；点击前强核全页当前本人姓名（从本机 `lark-cli auth status` 自动解析，或显式传 `--expected-user` / `--expected-tenant`），缺身份锚点、不符或遇登录墙/验证码即停并交主人介入。
- 新建独立浏览器或从本机 Chrome 导入登录态均须经用户一次性明确确认（导入本机 Chrome Profile 前提示可能短暂关闭主 Chrome）。
- 严禁请求 Level 4 管理员审批权限，严禁跨 bot 复制 OAuth Token，严禁导出浏览器 Cookie。
