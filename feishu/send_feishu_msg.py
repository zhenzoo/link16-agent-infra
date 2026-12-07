#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""send_feishu_msg.py — agent 主动往某飞书会话(群/DM)发一条【纯文字】消息·可 @ 人 / @ 别的智能体。

**这是 agent↔agent / agent→你「主动喊话」的原语**：在群里 @ 另一个 bot 让它干活、或给你发条提醒。
**新模型（2026-07-02·见 ARCH-140）：a2a = 普通消息**——发完即返回，对端的回信**由桥自动投进【发起方会话】**
(对方@你→桥注入你会话→你当普通消息处理)，不再需要 `--wait` 守望/轮询。发就完了，回信自然会来。

**为什么纯文字、不发卡片**：飞书把【收到的卡片】渲成占位 `[interactive]` → 对端 bot **读不到正文**
(2026-06-18 实证)。要让对端(人或 bot)读得到、且 @ 真生效(mentions 数组真填、触发对端 mentioned 事件)，
必须 `msg_type=text` + `<at user_id="ou_…">`。卡片只适合给【人】看。

**和别的"发飞书"工具分工**：
  · 发【文件本体】→ `send_feishu_file.py`
  · 发【图片】→ `feishu_bridge.py send --image`
  · 本地 md/HTML 转【在线文档链接】→ `feishu_bridge.py send --doc`(feishu_docs.py)
  · 给 Publisher 审【封面卡】→ `scripts/send_card_feishu.py`
  · 机械【告警/里程碑】→ `scripts/notify.py`(群 webhook)
  · **本工具 = 主动发【文字 + @】到任意会话**(群/DM)

**@ 寻址**：`--at` 收 open_id(ou_…·可多次)。本机可读已登记的地址。
跨机用发送方读取登记群的机器人成员，核对应用和群内收件地址，见 SOP-150。

用法：
  # 【推荐·按名字喊】不用知道 open_id / 群 id：自动解析 + 找共享群 + @ 醒它（回信桥自动投回你会话）
  #   名字来源 = .env 的 FEISHU_BRIDGE_<名字>_APP_ID/SECRET（含 envsync 从别机同步来的）→ 不用名册/不用 commit
  python feishu/send_feishu_msg.py --bot tb25-cartoonMV --to-agent tb25-lab --text "在跑啥？"
  python feishu/send_feishu_msg.py --list-agents          # 看 .env 里有哪些智能体可按名字喊
  # 【原始用法仍在】手填 open_id / 群 id：
  python feishu/send_feishu_msg.py --bot explore --to oc_xxx --text "请把 docs/X.md 发到本群" --at ou_aaa
  python feishu/send_feishu_msg.py --bot explore --text "给你提个醒：P150 ready"   # --to 缺省=该 bot 会话 chat_id
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

ORCH = Path(__file__).resolve().parent
PROJECT = ORCH.parent
sys.path.insert(0, str(ORCH))
from bridge_env import resolve_env_path, bots_config_path, assert_sender_identity  # noqa: E402
import bridge_outbound  # noqa: E402
import turn_delivery_guard  # noqa: E402
import zero_seat_guard  # noqa: E402
from bot_names import find_entry, local_name, display_name

for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)
os.environ.setdefault("NO_PROXY", "feishu.cn,larkoffice.com")

BASE = "https://open.feishu.cn/open-apis"
ENV_PATH = resolve_env_path()
STATE_DIR = PROJECT / "feishu" / "_state"


def _env(*keys):
    vals = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(r"^([A-Z_][A-Z0-9_]*)=(.*)$", line.strip())
            if m and m.group(1) in keys:
                vals[m.group(1)] = m.group(2).strip()
    return vals


def _bot_creds(bot):
    cfg = bots_config_path(PROJECT)
    specs = json.loads(cfg.read_text(encoding="utf-8")).get("bots", []) if cfg.exists() else []
    spec = find_entry(specs, bot)
    if not spec:
        raise SystemExit(f"❌ bot 名册里没有 '{bot}'（{cfg}）")
    ide, sce = spec.get("app_id_env"), spec.get("app_secret_env")
    e = _env(ide, sce)
    aid, asec = e.get(ide), e.get(sce)
    if not aid or not asec:
        raise SystemExit(f"❌ bot '{bot}' 缺凭据：.env 没有 {ide}/{sce}")
    return aid, asec


def _session_chat(bot):
    bot = local_name(bot)
    f = PROJECT / "feishu" / "_state" / f"bridge-session-{bot}.json"
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8")).get("chat_id")
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _tenant_token(app_id, app_secret):
    req = urllib.request.Request(
        f"{BASE}/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
        method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        d = json.loads(r.read().decode("utf-8"))
    if d.get("code") != 0:
        raise SystemExit(f"❌ 取 token 失败 {d.get('code')} {d.get('msg')}")
    return d["tenant_access_token"]


def send_msg(bot, target, text, ats, message_uuid=None, *, a2a_text=False, default_dm=False):
    """Send text for A2A/non-owner routes; force interactive cards for owner targets."""
    import owner_card_guard
    if not a2a_text:
        verdict = owner_card_guard.classify_owner_target(
            bot, target, ats=ats, default_dm=default_dm, state_dir=STATE_DIR,
        )
        if verdict["is_owner"]:
            app_id, app_secret = _bot_creds(bot)
            res = owner_card_guard.send_owner_card(
                app_id,
                app_secret,
                target,
                text or "",
                bot_name=bot,
                ats=ats,
                message_uuid=message_uuid,
                state_dir=STATE_DIR,
                enforce_text_lint=True,
            )
            return bool(res["ok"]), res["message_id"] if res["ok"] else res["err"]
    app_id, app_secret = _bot_creds(bot)
    tok = _tenant_token(app_id, app_secret)
    prefix = "".join(f'<at user_id="{a}"></at> ' for a in (ats or []))
    content = json.dumps({"text": prefix + (text or "")}, ensure_ascii=False)
    payload = {"receive_id": target, "msg_type": "text", "content": content}
    if message_uuid:
        payload["uuid"] = message_uuid
    body = json.dumps(payload).encode("utf-8")
    rit = "chat_id" if str(target).startswith("oc_") else "open_id"
    req = urllib.request.Request(
        f"{BASE}/im/v1/messages?receive_id_type={rit}", data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode("utf-8"))
        if d.get("code") == 0:
            return True, (d.get("data") or {}).get("message_id")
        return False, f"code={d.get('code')} {d.get('msg')}"
    except urllib.error.HTTPError as e:
        return False, f"http={e.code} {e.read().decode('utf-8', 'ignore')[:200]}"


def cross_tenant_route(sender, target):
    """发送方与目标 bot 分属两个飞书租户时，返回目标租户共享群的 webhook 路由；否则 None。

    企业自建应用不能跨租户发消息（对外共享要企业管理员审批），但群里的自定义机器人 webhook
    免审、任何网络都能投，其 @ 会像 peer bot 一样唤醒群里的应用机器人（2026-09-26 tb26 实测）。
    两边都必须在名册里显式登记 tenant_key；缺任一 / 相同 → 走原来的共享群路径，绝不按名字猜。
    目标租户没登记 webhook_env、或本机 .env 没有那个地址 → 当场拒绝，不静默退回别的群。
    """
    try:
        import registry
        tenants = registry.load_registry().get("tenants", [])
        sender_key = (registry.find(sender) or {}).get("tenant_key")
        target_key = (registry.find(target) or {}).get("tenant_key")
    except Exception:  # noqa: BLE001 — 名册读不到 = 不判跨租户，维持原路径
        return None
    if not sender_key or not target_key:
        missing = [name for name, key in ((sender, sender_key), (target, target_key)) if not key]
        print(f"⚠️ 名册缺少 {', '.join(missing)} 的 tenant_key，无法判定跨租户通道；"
              "本次仅尝试共享群。请在该 bot 所在机器运行 "
              "`python feishu/tenant_probe.py --bot <bot> --apply` 补齐。", file=sys.stderr)
        return None
    if sender_key == target_key:
        return None
    tenant = next((t for t in tenants if t.get("tenant_key") == target_key), None) or {}
    url_env = tenant.get("webhook_env")
    if not url_env:
        raise SystemExit(f"❌ {target} 在另一个飞书租户（{target_key}），名册没给该租户登记 webhook_env，发不了。")
    url = _env(url_env).get(url_env) or os.environ.get(url_env)
    if not url:
        raise SystemExit(f"❌ {target} 在另一个飞书租户，本机 .env 缺 {url_env}"
                         f"（「{tenant.get('group_name') or target_key}」群自定义机器人的 webhook 地址）。")
    own = next((t for t in tenants if t.get("tenant_key") == sender_key), None) or {}
    return {"url": url, "tenant_key": target_key,
            "chat_id": tenant.get("group_chat_id") or f"webhook:{target_key}",
            "mirror_chat_id": own.get("group_chat_id")}


def send_webhook(url, text, ats):
    """经群自定义机器人 webhook 原样投一条纯文字(+真 @ 标签) → (ok, 回执 id|err)。

    @ 必须是 `<at user_id>` 标签：手写 "@tb26-link16" 只是文字，mentions 为空，对面桥不会注入
    （09-26 23:46 tb24-link16 手写回信实证）。
    """
    prefix = "".join(f'<at user_id="{a}"></at> ' for a in (ats or []))
    body = {"msg_type": "text", "content": {"text": prefix + (text or "")}}
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        return False, f"http={e.code} {e.read().decode('utf-8', 'ignore')[:200]}"
    except (urllib.error.URLError, OSError) as e:
        return False, f"webhook 请求失败：{e}"
    code = d.get("code", d.get("StatusCode"))
    if code == 0:
        return True, f"webhook-{int(time.time() * 1000)}"
    return False, f"code={code} {d.get('msg') or d.get('StatusMessage')}"


def _roster():
    cfg = bots_config_path(PROJECT)
    return json.loads(cfg.read_text(encoding="utf-8")).get("bots", []) if cfg.exists() else []


def _norm(name):
    return (name or "").lower().replace("_", "-")


def _is_local(name):
    return find_entry(_roster(), name) is not None


def _env_text():
    return ENV_PATH.read_text(encoding="utf-8", errors="ignore") if ENV_PATH.exists() else ""


def _env_bots():
    """.env 里所有 FEISHU_BRIDGE_<SLUG>_APP_ID → {归一化名: SLUG}。"""
    out = {}
    for m in re.finditer(r"^FEISHU_BRIDGE_([A-Z0-9_]+)_APP_ID=", _env_text(), re.M):
        out[_norm(m.group(1))] = m.group(1)
    return out


def _slug_for(name):
    """智能体名字 → .env 里的 <SLUG>（本机名册按 app_id_env 反推；.env 直查；名册 send_key 兜底=方案B）。"""
    key = _norm(name)
    entry = find_entry(_roster(), name)
    if entry:
        m = re.match(r"FEISHU_BRIDGE_(.+)_APP_ID$", entry.get("app_id_env", "") or "")
        if m:
            return m.group(1)
    slug = _env_bots().get(key)
    if slug:
        return slug
    try:
        from registry import send_key_for
        sk = send_key_for(name)
        if sk:
            return _env_bots().get(_norm(sk))
    except Exception:  # noqa: BLE001
        pass
    return None


def _creds_for(name):
    """智能体名字 → (app_id, app_secret)。① 本机名册精确名（大小写不敏感）② .env 里按 SLUG（含名册 send_key 兜底·方案B）。找不到→None。"""
    entry = find_entry(_roster(), name)
    if entry:
        return _bot_creds(entry["name"])
    slug = _slug_for(name)
    if slug:
        e = _env(f"FEISHU_BRIDGE_{slug}_APP_ID", f"FEISHU_BRIDGE_{slug}_APP_SECRET")
        aid, asec = e.get(f"FEISHU_BRIDGE_{slug}_APP_ID"), e.get(f"FEISHU_BRIDGE_{slug}_APP_SECRET")
        if aid and asec:
            return aid, asec
    return None


def _bot_self(app_id, app_secret):
    """bot/v3/info → (open_id, feishu_app_name)。"""
    tok = _tenant_token(app_id, app_secret)
    req = urllib.request.Request(f"{BASE}/bot/v3/info", headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        b = json.loads(r.read().decode("utf-8")).get("bot", {}) or {}
    return b.get("open_id"), b.get("app_name")


def _bot_groups(app_id, app_secret):
    """该 bot 所在的所有群（飞书 im/v1/chats 只返回群·不含人↔bot 单聊）。"""
    tok = _tenant_token(app_id, app_secret)
    out, page = [], None
    while True:
        url = f"{BASE}/im/v1/chats?page_size=100" + (f"&page_token={page}" if page else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode("utf-8")).get("data", {})
        out += [{"chat_id": c.get("chat_id"), "name": c.get("name")} for c in d.get("items", [])]
        if d.get("has_more") and d.get("page_token"):
            page = d["page_token"]
        else:
            break
    return out


def resolve_open_id(name):
    """智能体名字 → open_id。① 已是 ou_ 直接用 ② .env 登记的 _OPEN_ID（门牌号固定·秒回·跨机随 envsync）
    ③ 兜底：用凭据现查 bot/v3/info（没登记/新 bot 也能自愈）。找不到抛错。"""
    if name.startswith("ou_"):
        return name
    slug = _slug_for(name)
    if slug:
        oid = _env(f"FEISHU_BRIDGE_{slug}_OPEN_ID").get(f"FEISHU_BRIDGE_{slug}_OPEN_ID")
        if oid:
            return oid
    creds = _creds_for(name)
    if creds:
        oid, _ = _bot_self(*creds)
        if oid:
            return oid
    try:
        from registry import find as _reg_find
        oid = (_reg_find(name) or {}).get("open_id")
        if oid:
            return oid
    except Exception:  # noqa: BLE001
        pass
    try:
        from registry import load_agents
        reg = {_norm(x.get("name")) for x in load_agents()}
    except Exception:  # noqa: BLE001
        reg = set()
    known = ", ".join(sorted(set(_env_bots()) | {_norm(s.get("name")) for s in _roster()} | reg))
    raise SystemExit(f"❌ 找不到智能体 '{name}'（.env 里没有它的 FEISHU_BRIDGE_*_APP_ID/SECRET）。"
                     f"已知：{known or '(空)'}")


def resolve_app_id(name):
    creds = _creds_for(name)
    return creds[0] if creds else None


def _groups_of(name):
    """该 bot 所在的群 id 列表；**本机没有它的凭据 → 返回 None（= 查不了）**。

    ⚠️ `None`（查不了）与 `[]`（确实一个群都不在）**必须分开**，这是 2026-08-20 一次
    静默误投的根因：原来两种情况都返回 `[]`，调用方无从区分，只能猜。
    """
    creds = _creds_for(name)
    if not creds:
        return None
    return [g["chat_id"] for g in _bot_groups(*creds)]


def shared_group(sender, target, override=None):
    """找发送方与目标都在的群。**查不到就报错，绝不猜。**

    🩸 2026-08-20 事故（fail-open 根治）：原来的兜底是「交集为空 → 就用发送方的唯一群」。
    当时 tb24-link16 只在一个群里、而 `tuf19-*` 的凭据**不在本机 .env**（跨机 bot），
    于是 `_groups_of("tuf19-link16")` 返回 `[]`（其实是「查不了」），交集空 → 兜底命中
    → 消息发进了 tb24↔tb25 那个群、@ 了一个不在群里的 open_id，
    而脚本照样打印 **`✅ 已发 → tuf19-link16`**。
    ⇒ 发送方以为通知到了，收件人根本没收到，**零报错**。本仓最典型的失效形状：
    「跑了、没报错、什么都没送到」。

    现在的规则（fail closed）：
      · 有交集 → 用交集第一个（正常路径，不变）
      · 目标群列表 = None（本机没它凭据、查不了）→ **拒绝**，让人补凭据或显式 `--in`
      · 目标确实不在任何群 / 有群但无交集 → **拒绝**
    宁可发不出去让人当场看见，也不要静默发错地方还报成功。
    """
    if override:
        return override
    target_groups = _groups_of(target)
    sender_groups = _groups_of(sender)
    if sender_groups is None:
        raise SystemExit(f"❌ 本机没有发送方 {sender} 的凭据，发不了。")
    if target_groups is None:
        raise SystemExit(
            f"未核到 {sender} 与 {target} 的共享群。请用 proactive_business_list.py refresh-members "
            f"--bot {sender} 读取登记群后重试；已有可靠群地址时可指定 --in。")
    inter = [g for g in sender_groups if g in set(target_groups)]
    if inter:
        return inter[0]
    raise SystemExit(
        f"❌ {sender} 与 {target} 没有共享群"
        f"（{sender} 在 {len(sender_groups)} 个群 · {target} 在 {len(target_groups)} 个群，无交集）。"
        f"用 `--in <oc_群id>` 指定，或先把它们拉进同一个群。")


def peer_text(bot, peer, text, *, reply_to=None):
    """Show the peer direction up front; keep the trailing routing stamp."""
    for value in (bot, peer, reply_to):
        if value is not None and (not value or re.search(r"[\s\[\]]", value)):
            raise ValueError("peer 身份及 reply_to 必须是无空白的信封字段")
    relation = f" reply_to={reply_to}" if reply_to else ""
    return f"{bot} → {peer}\n\n{text} [飞书_from_{bot}_to_{peer}{relation}]"


def peer_address(bot, peer, xt, in_chat=None):
    if not xt:
        from proactive_business_list import verified_member_address
        entry = {} if peer.startswith("ou_") else find_entry(_roster(), peer) or {}
        key = entry.get("app_id_env")
        app_id = _env(key).get(key) if key else None
        if key and not app_id:
            raise ValueError("本机登记的执行者缺少应用编号")
        if not entry and not peer.startswith("ou_"):
            import registry
            app_id = (registry.find(peer) or {}).get("app_id")
        verified = verified_member_address(bot, peer, in_chat, app_id=app_id)
        if verified:
            return verified
    return (xt["chat_id"] if xt else shared_group(bot, peer, in_chat)), resolve_open_id(peer)


def send_agent_message(bot, peer, text, *, reply_to=None, in_chat=None,
                       message_uuid=None, resolved=None):
    """Shared transport for CLI requests and bridge automatic peer results.

    No turn guard or ledger here: callers own their existing delivery gate/ACK.
    Returned evidence never contains webhook URLs or credentials.
    """
    primary_binding = None
    if not reply_to:
        from agent_grant import primary_binding as resolve_primary_binding, primary_command, primary_policy
        policy = primary_policy() if primary_command(text) else None
        if policy is not None:
            session = os.environ.get("FEISHU_BRIDGE_SESSION")
            primary_binding = resolve_primary_binding(policy, bot)
            if not primary_binding or (session and local_name(session) != local_name(bot)):
                raise ValueError("会话控制必须由指定的 0 号位以自己的应用身份发送")
        from user_text import require_text
        require_text(text)
    if resolved is None:
        xt = cross_tenant_route(bot, peer)
        target, member = peer_address(bot, peer, xt, in_chat)
        ats = [member]
    else:
        xt, ats, target = resolved["xt"], resolved["ats"], resolved["target"]
    if primary_binding and (xt or primary_binding != (resolve_app_id(bot), target)):
        raise ValueError("发件应用或协作群与机器策略指定的 0 号位不符")
    stamped = peer_text(bot, peer, text, reply_to=reply_to)
    mirror = None
    if xt:
        ok, info = send_webhook(xt["url"], stamped, ats)
        if ok and xt.get("mirror_chat_id"):
            try:
                mirror_ok, mirror_info = send_msg(bot, xt["mirror_chat_id"], stamped, [], a2a_text=True)
            except (Exception, SystemExit) as exc:
                mirror_ok, mirror_info = False, str(exc)[:120]
            mirror = {"chat_id": xt["mirror_chat_id"], "ok": mirror_ok, "info": mirror_info}
    elif message_uuid:
        ok, info = send_msg(bot, target, stamped, ats, message_uuid, a2a_text=True)
    else:
        ok, info = send_msg(bot, target, stamped, ats, a2a_text=True)
    route = {"kind": "a2a-webhook" if xt else "a2a", "dest": target,
             "at": ats[-1] if ats else None, "peer": peer}
    if xt:
        route["tenant_key"] = xt["tenant_key"]
    if reply_to:
        route["reply_to"] = reply_to
    return {"ok": ok, "to": target, "to_agent": peer, "at": ats,
            "via": "webhook" if xt else "app", "mirror": mirror,
            "message_id": info if ok else None, "err": None if ok else info,
            "route": route}


def main():
    ap = argparse.ArgumentParser(description="主动往飞书会话发文字 + @ —— 可【按名字】喊别的智能体(--to-agent)")
    ap.add_argument("--bot", help="发送方 bot（用它的飞书应用凭据发）")
    ap.add_argument("--text", help="正文")
    ap.add_argument("--to", default=None, help="原始目标 chat_id(oc_)/open_id(ou_)；不给=该 bot 会话 chat_id")
    ap.add_argument("--to-agent", dest="to_agent", default=None,
                    help="按【名字】喊另一个智能体：自动解析它的 open_id + 找共享群 + @ 醒它（零 open_id/群 id）")
    ap.add_argument("--at", action="append", default=[], help="被 @ 的 open_id(ou_…)·可多次")
    ap.add_argument("--at-agent", dest="at_agent", action="append", default=[],
                    help="按名字 @（可多次·自动解析 open_id；可与 --to 共用）")
    ap.add_argument("--in", dest="in_chat", default=None, help="发到哪个群 chat_id（配 --to-agent/--at-agent 用）")
    ap.add_argument("--list-agents", dest="list_agents", action="store_true",
                    help="列出 .env 里所有可按名字喊的智能体（名字大小写/-↔_ 不敏感）")
    ap.add_argument("--json", action="store_true", help="机器可读 JSON 输出")
    ap.add_argument("--proactive", action="store_true",
                    help="明确这是本轮自动回复之外的额外通知；允许发到相同回址并记入历史")
    ap.add_argument("--reply-to", help="显式回信所关联的原消息 mid；收到回信不自动反射回复")
    ap.add_argument("--item", help="Proactive 生产派单的物品或业务事项；同一成品沿用一个标识")
    ap.add_argument("--task-id", help="同一事项的原任务或续单标识")
    ap.add_argument("--size", choices=["short", "long"], default="long", help="按任务时长核执行者额度，默认 long")
    ap.add_argument("--round-json", type=Path, help="按本人原消息逐段核对本批派单")
    ap.add_argument("--coordination", choices=["handoff","receipt","publish","compute","control"],
                    help="只做停笔交接、收回执、发布已验版本、运行既定计算或平台控制")
    ap.add_argument("--allow-unmentioned", dest="allow_unmentioned", action="store_true",
                    help="明确允许在已登记协作群发无 @ 广播（默认拦截，防漏收）")
    ap.add_argument("--verify-start", dest="verify_start", action="store_true",
                    help="派单成功后验屏（0 号位常规派单默认禁用）")
    ap.add_argument("--verify-wait", dest="verify_wait", type=float, default=25.0,
                    help="配合 --verify-start 的冷启动等待秒数（默认 25s）")
    ap.add_argument("--verify-timeout", dest="verify_timeout", type=float, default=60.0,
                    help="配合 --verify-start 的控制命令回执超时秒数（默认 60s）")
    ap.add_argument("--emergency-probe-reason", dest="emergency_probe_reason", default="",
                    help="主人当轮明确紧急指令旁路说明（仍受全局滑动窗口硬上限约束）")
    ap.add_argument("--probe-batch-id", dest="probe_batch_id", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--dry-run", dest="dry_run", action="store_true",
                    help="只预演路由、主人卡片门禁与最终 payload，不向飞书发出消息")
    a = ap.parse_args()

    if a.list_agents:
        local = _roster()
        roster = {_norm(s.get("name")) for s in local}
        for entry in local:
            print(f"{display_name(entry):26} 本机 · 内部代号={entry['name']}")
        for h in sorted(_env_bots()):
            if h not in roster:
                print(f"{h:26} 别处(凭据已在你 .env)")
        return

    if not a.bot:
        raise SystemExit("❌ 需要 --bot <发送方>")
    if not a.text:
        raise SystemExit("❌ 需要 --text <正文>")
    if a.reply_to and not a.to_agent:
        raise SystemExit("❌ --reply-to 必须配 --to-agent")
    if a.round_json and not (a.to_agent and a.item and a.task_id):
        raise SystemExit("分段派单需要 --to-agent、--item 和 --task-id")
    if a.coordination and (not a.to_agent or a.item or a.task_id or a.reply_to):
        raise SystemExit("--coordination 仅用于独立的非生产联络")
    marker = re.match(r"^\s*\[Proactive\s+([^\]\s]+)\]", a.text, re.I)
    if (a.item or a.task_id or (marker and a.to_agent and not a.reply_to)):
        if not a.to_agent or a.reply_to or not a.item or not (a.task_id or marker):
            raise SystemExit("Proactive 生产派单需 --to-agent、--item 和 --task-id")
        if marker and a.task_id and a.task_id != marker[1]:
            raise SystemExit("正文原单 ID 与 --task-id 不一致")
        a.task_id = a.task_id or marker[1]
    a.bot = local_name(a.bot)
    assert_sender_identity(a.bot)
    if a.verify_start and zero_seat_guard.is_zero_seat(a.bot) and not str(a.emergency_probe_reason or "").strip():
        reason = (
            f"🚫 [0号位带宽保护] `{a.bot}` 常规派单默认禁用 `--verify-start` 截屏探测，"
            "避免向群发 `/screen` 占消息带宽；派完请静候执行者主动回报。"
        )
        if a.json:
            print(json.dumps({
                "ok": False, "sent": False, "blocked": True,
                "blocked_by": "zero_seat_probe_guard", "code": "verify_start_disabled",
                "reason": reason, "err": reason,
            }, ensure_ascii=False))
        else:
            print(reason, file=sys.stderr)
        raise SystemExit(2)
    if a.to_agent and not a.reply_to and a.text.lstrip().startswith("/") and zero_seat_guard.is_zero_seat(a.bot):
        probe_gate = zero_seat_guard.check_probe_gate(
            STATE_DIR,
            a.bot,
            a.to_agent,
            [a.text],
            emergency_reason=a.emergency_probe_reason,
            batch_id=a.probe_batch_id,
        )
        if not probe_gate["allow"]:
            if a.json:
                print(json.dumps({
                    "ok": False,
                    "sent": False,
                    "blocked": True,
                    "blocked_by": "zero_seat_probe_guard",
                    "code": probe_gate["code"],
                    "retry_after_sec": probe_gate["retry_after_sec"],
                    "reason": probe_gate["reason"],
                    "err": probe_gate["reason"],
                }, ensure_ascii=False))
            else:
                print(probe_gate["reason"], file=sys.stderr)
            raise SystemExit(2)
    from proactive_ownership import ItemOwners, product_brief
    ownership_registry = ItemOwners(STATE_DIR)
    if a.item:
        a.text = product_brief(a.text)
    from user_text import require_text
    source_mid = None
    try:
        require_text(a.text)
        if a.item:
            from proactive_business_list import pending_round, review_outgoing
            batch = pending_round(STATE_DIR, a.bot, a.item)
            if batch and a.round_json and batch.resolve() != a.round_json.resolve():
                raise ValueError("该事项已登记另一派单批次")
            if batch or a.round_json:
                source_mid = review_outgoing(batch or a.round_json, a.bot, a.item, a.to_agent, a.text)
    except (ValueError, KeyError, OSError, TypeError) as exc:
        raise SystemExit(str(exc)) from exc
    if a.to_agent and not (a.item or a.coordination or a.reply_to):
        from agent_grant import primary_policy
        if ownership_registry.manages(a.bot) or a.bot in (primary_policy() or {}):
            raise SystemExit("此主号的生产派单须给 --item 和 --task-id。交接、询证、上架、既定计算或平台控制请标 --coordination。")

    preflight = None
    if a.item or a.coordination in {"compute", "publish"}:
        from proactive_dispatch import check
        try:
            checked = check(a.to_agent, a.size, a.bot)
        except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
            checked = {"ready": False, "reason": f"执行者状态核验失败（{type(exc).__name__}）"}
        identity = checked.get("target", {})
        preflight = dict(ready=checked["ready"], reason=checked["reason"], size=a.size,
                         checked_at=checked.get("checked_at"), peer=identity.get("peer", a.to_agent),
                         machine=identity.get("machine"), profile=identity.get("profile"), runtime=identity.get("runtime"),
                         bridge=checked.get("bridge"), session=(checked.get("session") or {}).get("state"),
                         quota=checked.get("quota"))
        if not preflight["ready"]:
            if a.json:
                print(json.dumps(dict(ok=False, sent=False, dispatch_check=preflight), ensure_ascii=False))
            else:
                print(f"派单已暂缓 · {preflight['peer']} · {preflight['profile'] or '账号待核'} · {preflight['reason']}")
                for key, window in (preflight["quota"] or {}).get("windows", {}).items():
                    if window["remaining_percent"] is not None:
                        print(f"{key} 剩余 {window['remaining_percent']}%，恢复时间 {window['reset'] or '待服务端返回'}")
            raise SystemExit(2)

    ats = list(a.at) + [resolve_open_id(nm) for nm in a.at_agent]
    target = a.to
    xt = cross_tenant_route(a.bot, a.to_agent) if a.to_agent and not a.in_chat else None
    if xt and a.coordination == "control":
        raise SystemExit("会话控制需要可由目标验证的应用身份。此跨租户 webhook 无法提供该身份。")
    if a.to_agent:
        try:
            target, member = peer_address(a.bot, a.to_agent, xt, a.in_chat)
        except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
            raise SystemExit(f"收件人核验失败：{exc}") from exc
        ats.append(member)
    default_dm = False
    if not target:
        if a.in_chat:
            target = a.in_chat
        else:
            target = _session_chat(a.bot)
            default_dm = bool(target)
    if not target:
        raise SystemExit(f"❌ 没有可发目标（给 --to/--to-agent/--in，或 bridge-session-{a.bot}.json 要有 chat_id）")
    ats = list(dict.fromkeys(ats))

    try:
        import a2a_delivery_guard
        a2a_delivery_guard.validate_group_send_mentions(
            bot=a.bot,
            target=target,
            text=a.text,
            ats=ats,
            allow_unmentioned=a.allow_unmentioned,
        )
        guard = turn_delivery_guard.guard_outbound(
            STATE_DIR, a.bot, target,
            bridge_session=os.environ.get("FEISHU_BRIDGE_SESSION"),
            proactive=a.proactive,
            to_agent=a.to_agent,
        )
    except RuntimeError as exc:
        raise SystemExit(f"❌ {exc}") from exc

    import owner_card_guard
    owner_verdict = owner_card_guard.classify_owner_target(
        a.bot,
        target,
        ats=ats,
        to_agent=a.to_agent,
        default_dm=default_dm,
        state_dir=STATE_DIR,
    )
    send_text = peer_text(a.bot, a.to_agent, a.text, reply_to=a.reply_to) if a.to_agent else a.text

    mirror = None
    msg_type = "text"
    via_label = "webhook" if xt else "app"
    card_parts = None
    card_payloads = None
    if a.to_agent:
        if a.dry_run:
            ok, info = True, None
        else:
            from contextlib import nullcontext
            ownership = (ownership_registry.author(a.bot, a.item, a.to_agent, a.task_id, ats[-1])
                         if a.item else nullcontext())
            try:
                with ownership:
                    options = {}
                    if source_mid:
                        import uuid
                        if any(r["route"].get("source_mid") == source_mid and r["route"].get("item") == a.item
                               for r in bridge_outbound.read_records(STATE_DIR, a.bot)):
                            raise ValueError("该段原文已有飞书派单回执，请沿原消息核对")
                        options["message_uuid"] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"link16:{a.bot}/{source_mid}/{a.item}"))
                    sent = send_agent_message(a.bot, a.to_agent, a.text, reply_to=a.reply_to,
                                              resolved={"target": target, "ats": ats, "xt": xt}, **options)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
            ok, info, mirror = sent["ok"], sent["message_id"] or sent["err"], sent["mirror"]
    elif owner_verdict["is_owner"]:
        msg_type = "interactive"
        via_label = "interactive"
        try:
            app_id, app_secret = ("dry-run", "dry-run") if a.dry_run else _bot_creds(a.bot)
            card_res = owner_card_guard.send_owner_card(
                app_id,
                app_secret,
                target,
                send_text,
                bot_name=a.bot,
                ats=ats,
                state_dir=STATE_DIR,
                enforce_text_lint=True,
                dry_run=a.dry_run,
            )
        except owner_card_guard.OwnerCardEnforcementError as exc:
            raise SystemExit(f"❌ {exc}") from exc
        ok = bool(card_res["ok"])
        info = card_res["message_id"] if ok else card_res["err"]
        card_parts = card_res.get("parts")
        if a.dry_run:
            card_payloads = card_res.get("payloads")
    elif a.dry_run:
        ok, info = True, None
    else:
        ok, info = send_msg(a.bot, target, send_text, ats)
    if xt:
        route = {"kind": "a2a-webhook", "dest": target, "at": ats[-1] if ats else None,
                 "tenant_key": xt["tenant_key"]}
    elif a.to_agent:
        route = {"kind": "a2a", "dest": target, "at": ats[-1] if ats else None}
    elif owner_verdict["is_owner"]:
        route = {"kind": "p2a", "dest": target, "msg_type": "interactive"}
    else:
        route = {"kind": "direct", "dest": target}
    if a.to_agent:
        route.update({"peer": a.to_agent})
        if preflight:
            route["dispatch_check"] = preflight
        if a.item:
            route.update(item=a.item, task_id=a.task_id)
        if source_mid:
            route["source_mid"] = source_mid
        if a.coordination:
            route["coordination"] = a.coordination
        if a.reply_to:
            route["reply_to"] = a.reply_to
    history_recorded = False
    if not a.dry_run and ok and info:
        history_recorded = bridge_outbound.append_delivery(
            STATE_DIR, a.bot, origin="send_feishu_msg", route=route,
            target=target, text=a.text, message_id=info,
            proactive_override=a.proactive,
        )
        if a.to_agent and not a.reply_to and zero_seat_guard.is_zero_seat(a.bot):
            if a.text.lstrip().startswith("/"):
                zero_seat_guard.record_control_event(
                    STATE_DIR, a.bot, a.to_agent, a.text,
                    message_id=info, batch_id=a.probe_batch_id,
                )
            else:
                zero_seat_guard.record_dispatch(STATE_DIR, a.bot, a.to_agent, message_id=info)
    out = {"ok": ok, "dry_run": a.dry_run, "bot": a.bot, "to": target, "to_agent": a.to_agent, "at": ats,
           "msg_type": msg_type, "via": via_label, "owner_card_enforced": owner_verdict["is_owner"],
           "owner_reason": owner_verdict["reason"], "mirror": mirror,
           "message_id": info if ok else None, "err": None if ok else info,
           "proactive_override": a.proactive, "guard": guard,
           "history_recorded": history_recorded if ok else False}
    if card_parts is not None:
        out["parts"] = card_parts
    if card_payloads is not None:
        out["payloads"] = card_payloads
    if preflight:
        out["dispatch_check"] = preflight
    startup_verify = None
    if not a.dry_run and ok and a.to_agent and a.verify_start and not a.reply_to:
        from proactive_dispatch import verify_startup
        startup_verify = verify_startup(
            a.bot,
            a.to_agent,
            wait_sec=a.verify_wait,
            cmd_timeout=a.verify_timeout,
            task_id=a.task_id,
            emergency_reason=a.emergency_probe_reason,
        )
        out["startup_verify"] = startup_verify
        out["startup_verified"] = bool(startup_verify.get("running"))
    if a.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        tgt = f"{a.to_agent}（{target}）" if a.to_agent else target
        tgt += "（跨租户·群 webhook）" if xt else ""
        mode = "（预演·未发送）" if a.dry_run else ""
        tag = f" [msg_type={msg_type}]" if owner_verdict["is_owner"] or a.dry_run else ""
        print(f"{'✅ 已发' if ok else '❌ 失败'}{mode}{tag} → {tgt}"
              + (f" @{len(ats)}个" if ats else "") + (f" · {info}" if not ok else ""))
        if mirror and not mirror["ok"]:
            print(f"⚠️ 已投进对方群，但抄送到本方群失败（{mirror['info']}）；对方已收到，不要重发。")
        if not a.dry_run and ok and not history_recorded:
            print("⚠️ 消息已发出，但本地历史账本写入失败；不要重发，请修复账本后按 message_id 补记。")
        if startup_verify is not None:
            vmark = "✅" if startup_verify.get("running") else "⚠️"
            verdict = startup_verify.get("verdict")
            detail = startup_verify.get("fatal_error") or startup_verify.get("reason") or startup_verify.get("action_hint") or ""
            print(f"{vmark} 派后验屏：{verdict}（会话={startup_verify.get('session_state')}）· {detail}")
    if not ok:
        sys.exit(1)
    if startup_verify is not None and not startup_verify.get("running"):
        sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    try:
        from bridge_env import force_utf8_std as _f8; _f8()
    except Exception:  # noqa: BLE001
        pass
    main()
