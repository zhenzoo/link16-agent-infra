---
doc_type: SOP
doc_id: SOP-155
title: Link16 零手动无头浏览器自动授权与全舰队权限推齐流程
status: active
purpose: 用独立持久化无头 browser-act 浏览器（link16-feishu-auto）彻底替代容易冲突弹窗的 chrome-direct，实现飞书 Level 3 免审 OAuth 自动核验点击与全机智能体批量权限同步。
owns:
  - 独立持久化无头浏览器 link16-feishu-auto (type=chrome) 的建立与登录态导入
  - feishu/feishu_oauth_auto.py 接口规范（check / approve-url / sync-scopes）
  - 租户/主人/Level 3 免审安全闸门与回读验真合同
does_not_own:
  - 飞书应用首次注册建应用流程（见 SOP-120）
  - Proactive 业务巡检与工作台规则（见 SOP-150）
read_when:
  - 需要自动点击飞书 OAuth / Device Grant 的 Authorize 按钮且不想打扰桌面 Chrome
  - 需要把基准智能体的免审权限一键同步给本机全部智能体
  - 新机器首次配置 Link16 网页端自动执行环境（发消息/假勤/邮箱/OKR/自动授权）
last_reviewed: 2026-11-24
---

# SOP-155 · Link16 零手动无头浏览器自动授权与全舰队推齐

> **为什么不用 `chrome-direct`**：`chrome-direct` 直接接管主人桌面正在使用的 Chrome，无法无头运行，经常触发 Chrome 远程调试确认弹窗、`--allow-restart-chrome` 或 `Error 230404`。
> **标准解**：在 `browser-act` 内建立一只 Link16 专属的 **独立持久化无头 Chrome（`type=chrome`，固定名 `link16-feishu-auto`）**，一次导入已登录飞书的 Profile 后永久复用，**全程无头、零弹窗、不抢占桌面 Chrome**。

---

## 1. 一次初始化（新机器 / 新用户 · 仅做一次）

> **面向新用户的核心设计**：新用户只在装机阶段完成**一次**飞书登录（或经确认导入本机已有 Chrome 登录态），把登录态固化进独立持久化无头浏览器 `link16-feishu-auto`（`type=chrome`）；之后建 bot、批签 Level 3 免审 OAuth、全舰队推齐权限、以及网页端发消息/假勤/邮箱/OKR 全部**全程无头、零弹窗、零手动点击**，也绝不干扰用户日常主 Chrome。

1. **安装 `browser-act-cli`（若本机尚未安装）**：
   ```powershell
   python -m pip install --user uv
   python -m uv tool install browser-act-cli --python 3.12
   ```
   （必须指定 `--python 3.12`，不能直接用 Python 3.13；安装后如 PATH 未刷新，重启终端或使用 `%USERPROFILE%\.local\bin\browser-act.exe`。）
2. **只读自检并列出可导入的本机 Chrome Profile**：
   ```powershell
   python feishu/feishu_oauth_auto.py setup
   ```
   若已返回 `dedicated_browser_exists: true` 且 `logged_in: true`，直接跳过初始化。
3. **经新用户一次性确认后，二选一完成首次登录态导入/持久化**：
   - **路径 A（推荐 · 零打扰主 Chrome）**：让新用户在独立窗口里**登录一次飞书**，登录后永久无头复用：
     ```powershell
     python feishu/feishu_oauth_auto.py setup --apply --headed-login
     # 新用户在弹出的独立 Chrome 窗口中扫码/账号登录一次飞书；进入飞书页面后执行：
     python feishu/feishu_oauth_auto.py setup --finish-login
     ```
   - **路径 B（复用本机主 Chrome / 已有浏览器登录态）**：先展示 `setup` 列出的 `<PROFILE_ID>` 并告知**导入本机 Chrome Profile 可能短暂关闭主 Chrome**，获用户明确同意后导入一次：
     ```powershell
     python feishu/feishu_oauth_auto.py setup --apply --import-profile <PROFILE_ID>
     ```
4. **验收**：上一步输出 `check.logged_in: true` 即打通。此后 `feishu/feishu_oauth_auto.py`、`feishu/send_as_user_web.py` 与 `feishu/feishu_web_workbench.py` 会**自动优先路由到 `link16-feishu-auto`**（无需手工传 `--browser-id`）。

---

## 2. 四个标准 CLI 接口（`feishu/feishu_oauth_auto.py`）

| 子命令 | 作用 | 示例 |
|---|---|---|
| `setup` | 新机器/新用户一键体检、建 `link16-feishu-auto`、拉起一次 `--headed-login` 或 `--import-profile` 导入并验活 | 预览：`python feishu/feishu_oauth_auto.py setup`<br>首次登录：`... setup --apply --headed-login` → `--finish-login`<br>导入已有：`... setup --apply --import-profile <PROFILE_ID>` |
| `check` | 无头探测 `link16-feishu-auto` 存在性与飞书登录态 | `python feishu/feishu_oauth_auto.py check` |
| `approve-url` | 对任意一条飞书 OAuth / Device Grant 链接自动核验身份并点击 `Authorize` / `授权`；附 `--bot` + `--device-code` 时自动换票回读 | `python feishu/feishu_oauth_auto.py approve-url --url "<verification_url>" --bot <bot> --device-code "<dc>" [--expected-user "<本人姓名>"]` |
| `sync-scopes` | 以本机基准 bot（未传 `--from-bot` 时自动取首个已授权 bot）或显式 `--scopes` 为目标，自动过滤一切 Level 4 权限，**单无头会话批量推齐单只或本机全部智能体**并逐只 API 回读验真 | 预演：`python feishu/feishu_oauth_auto.py sync-scopes --all-roster`<br>执行：`... --apply --out feishu/_state/proactive/fleet_oauth_rollout.json` |

---

## 3. 硬安全闸门（绝不可绕过）

1. **绝不触碰 Level 4 管理员审批权限**：`sync-scopes` 内置读取 `feishu/feishu-scope-levels.json`，自动剔除任何 `user=4` 权限，仅同步企业免审的 Level 3 权限。
2. **逐页核对全页文本身份（零盲点）**：每次点击 `Authorize` / `授权` 前，必须通过 `document.body.innerText` 核实当前本人姓名（默认从本机已授权 bot 的 `lark-cli auth status` 自动解析，或显式传 `--expected-user` / `--expected-tenant`）；未提供任何身份锚点、身份不符或遇到登录墙时立刻中止并如实回报。
3. **会话强制关闭 + 不导出凭据**：所有自动化调用均在 `finally:` 中执行 `browser-act session close`，绝不导出 Cookie 或跨 bot 复制 OAuth Token。
4. **应用后台缺口如实分流**：若某只旧 bot 应用后台尚未开通某项 Level 3 scope，OAuth 换票后 `remaining_missing` 会如实列出未生效项，绝不谎报全部齐平。
