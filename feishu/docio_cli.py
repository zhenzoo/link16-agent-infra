#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Link16 飞书文档 IO 入口（ARCH-130 · SPEC-220 · SOP-140）。

对外只有少数几个动词；内部把"谁在干活"、"用哪把钥匙"和"失败属于哪一层"收在一起。
vendor lark-cli 是执行引擎，本文件不重造它的命令面，只负责身份、分派与如实归类。

身份规则（ARCH-130 §2）：谁在对话就用谁的应用。解析不出身份直接失败，
绝不回退默认 profile —— 共用一个应用外壳会让权限开在 A 身上、活由 B 干，
并且文档里的编辑记录署名错人。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import uuid
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge_scope_audit as audit  # noqa: E402
import feishu_rest as rest  # noqa: E402
from bridge_env import bots_config_path  # noqa: E402
from doc_xml_structure import xml_contract, verify_xml
from doc_structure import DocStructureError

PROJECT = Path(__file__).resolve().parent.parent
SESSION_ENV = "FEISHU_BRIDGE_SESSION"


CMD_METACHARACTERS = "&|<>^"


def lark_cli() -> list:
    """Return argv that runs lark-cli WITHOUT going through cmd.exe.

    On Windows `lark-cli` resolves to a .CMD shim, and Python runs a .cmd via
    cmd.exe — which then splits arguments on `&`, `|`, `<`, `>`. A perfectly
    ordinary Feishu link (`...?from=auth_notice&hash=...`) therefore arrived
    truncated at the `&`, and everything after it was executed as a command
    (2026-09-07: stderr showed cmd.exe trying to run `hash`). That is both a
    silent-truncation bug and a command-injection surface on attacker-supplied
    URLs, so resolve the Node entry point the shim wraps and call it directly.
    """
    exe = shutil.which("lark-cli")
    if not exe:
        raise SystemExit("找不到 lark-cli：按 SOP-140 §0 先装 vendor CLI")
    base = Path(exe).resolve().parent
    run_js = base / "node_modules" / "@larksuite" / "cli" / "scripts" / "run.js"
    node = base / "node.exe"
    node_exe = str(node) if node.is_file() else shutil.which("node")
    if run_js.is_file() and node_exe:
        return [node_exe, str(run_js)]
    return [exe]


def _guard_shim_args(argv, args):
    """A cmd.exe shim may only receive arguments it cannot misinterpret."""
    if len(argv) != 1 or not argv[0].lower().endswith(".cmd"):
        return
    unsafe = [a for a in args if any(ch in str(a) for ch in CMD_METACHARACTERS)]
    if unsafe:
        raise SystemExit(
            "拒绝把含 cmd 元字符的参数交给 lark-cli.cmd（会被截断或当命令执行）："
            + ", ".join(str(a)[:80] for a in unsafe)
        )


def roster():
    """名册里的 (bot, app_id_env, app_secret_env)。身份只从这里来。"""
    config = json.loads(Path(bots_config_path(PROJECT)).read_text(encoding="utf-8"))
    return [
        (bot["name"], bot.get("app_id_env"), bot.get("app_secret_env"))
        for bot in config.get("bots", [])
        if bot.get("name")
    ]


def app_id_of(bot: str):
    for name, id_env, _ in roster():
        if name == bot:
            return audit._env_val(id_env)  # noqa: SLF001 — 同包内的 .env 读取器
    return None


def resolve_bot(explicit=None) -> str:
    """当前该用谁的身份。fail closed：宁可报错，也不借别人的壳。"""
    names = [name for name, _, _ in roster()]
    if explicit:
        if explicit not in names:
            from bot_names import local_name
            explicit = local_name(explicit)
        if explicit not in names:
            raise SystemExit(f"名册里没有 bot：{explicit}")
        return explicit
    session = os.environ.get(SESSION_ENV, "").strip()
    if not session:
        raise SystemExit(
            f"解析不出身份：{SESSION_ENV} 未设置。桥起的会话会自带它；"
            "在普通终端里请显式加 --bot <name>。绝不回退默认账号。"
        )
    if session not in names:
        raise SystemExit(f"{SESSION_ENV}={session} 不在名册里；拒绝猜账号")
    return session


def credential_environment(bot=None, *, with_token=False):
    """Build a child-only credential projection. Never persist or log secrets."""
    env = os.environ.copy()
    for key in ("LARKSUITE_CLI_APP_ID", "LARKSUITE_CLI_APP_SECRET",
                "LARKSUITE_CLI_USER_ACCESS_TOKEN", "LARKSUITE_CLI_TENANT_ACCESS_TOKEN",
                "LARKSUITE_CLI_TENANT_ACCESS_TOKEN_SOURCE", "LARKSUITE_CLI_PROFILE"):
        env.pop(key, None)
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    if bot:
        entry = next((entry for entry in roster() if entry[0] == bot), None)
        if entry is None:
            raise SystemExit(f"名册里没有 bot：{bot}")
        app_id, secret = (audit._env_val(key) for key in entry[1:])
        if not app_id or not secret:
            raise SystemExit(f"{bot} 凭据不全：请检查名册指定的环境变量；未启动CLI")
        env.update({"LARKSUITE_CLI_APP_ID": app_id,
                    "LARKSUITE_CLI_APP_SECRET": secret,
                    "LARKSUITE_CLI_BRAND": "feishu",
                    "LARKSUITE_CLI_DEFAULT_AS": "bot",
                    "LARKSUITE_CLI_STRICT_MODE": "bot"})
        if with_token:
            # The vendor env provider accepts tokens but does not exchange the
            # secret itself. Reuse Link16's existing exchange, never a cached
            # token inherited from another bot or a persisted CLI account.
            env["LARKSUITE_CLI_TENANT_ACCESS_TOKEN"] = _tenant_token_with_retry(app_id, secret)
    return env



def _tenant_token_with_retry(app_id, secret, attempts=3):
    """Exchange the tenant token, retrying transient network faults.

    open.feishu.cn DNS resolution failed four separate times on 2026-09-07 and
    each failure aborted the whole command with a stack trace that looked like a
    permission problem. A transient lookup failure is not an authorization
    result, so retry with backoff and only then surface it as a network fault.
    """
    import time as _time
    last = None
    for attempt in range(attempts):
        try:
            return rest.tenant_token(app_id, secret)
        except (OSError, ValueError) as exc:
            last = exc
            if attempt < attempts - 1:
                _time.sleep(2 ** attempt)
    raise SystemExit(f"换取 tenant token 失败（网络类，与权限无关）：{type(last).__name__}: {last}")

# Explicit user lane for `read --as-user` (ARCH-130 §2 rule 3): documents shared
# with the owner but not with the bot. Set only by cmd_read; every `--as bot`
# call of that read then runs as the user on this profile, so the resource
# adapters stay identity-agnostic and nothing else ever falls back silently.
_READ_AS_USER = None
_EXPLICIT_USER_PROFILE = None
_VERIFIED_REMOTE_USER_PROFILES = set()


def run_lark(args, *, profile=None, stdin=None, timeout=180, cwd=None):
    argv = lark_cli()
    args = list(args)
    if _READ_AS_USER:
        for i in range(len(args) - 1):
            if args[i:i + 2] == ["--as", "bot"]:
                args[i + 1], profile = "user", _READ_AS_USER
    as_bot = any(args[i:i + 2] == ["--as", "bot"] for i in range(len(args)))
    # Bot commands use fresh SSOT credentials, not a second persisted secret.
    env = credential_environment(profile if as_bot else None,
                                 with_token=as_bot and "--dry-run" not in args and "--help" not in args)
    if as_bot and not profile:
        raise SystemExit("bot命令缺少Link16身份；拒绝回退CLI默认应用")
    if profile and not as_bot:
        require_profile_identity(profile)
    tail = ([] if as_bot else (["--profile", profile] if profile else [])) + args
    _guard_shim_args(argv, tail)
    cmd = argv + tail
    return subprocess.run(
        cmd, input=stdin, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env, cwd=cwd,
    )


def profile_names():
    result = run_lark(["profile", "list"])
    try:
        return {row.get("name"): row for row in json.loads(result.stdout) if row.get("name")}
    except (ValueError, TypeError, AttributeError):
        return {}


def require_profile_identity(bot):
    """Persistent profiles are only used explicitly, and must match the roster."""
    entry = profile_names().get(bot)
    expected = app_id_of(bot)
    if (not expected and entry and bot == _EXPLICIT_USER_PROFILE
            and bot not in {name for name, *_ in roster()}):
        _verify_registered_user_profile(bot, entry)
        return entry
    if not expected or not entry or entry.get("appId") != expected:
        raise SystemExit(f"{bot} 的CLI profile缺失或应用身份不一致；拒绝使用该配置")
    return entry


def _verify_registered_user_profile(profile, entry):
    """Validate an explicitly selected user OAuth app without starting its bot.

    The bridge roster is a process ownership list, not a list of all apps for
    which this person may grant OAuth. Cross-machine user apps must still match
    the global registry's live bot identity. Never add them to the local roster.
    """
    from registry import find
    registered = find(profile)
    if not registered or not registered.get("verified") or not registered.get("open_id"):
        raise SystemExit(f"{profile} 不在已核全局名册；拒绝使用个人授权")
    key = (profile, entry.get("appId"), registered["open_id"])
    if key in _VERIFIED_REMOTE_USER_PROFILES:
        return
    argv = lark_cli()
    tail = ["--profile", profile, "auth", "status", "--json", "--verify"]
    _guard_shim_args(argv, tail)
    result = subprocess.run(
        argv + tail, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=credential_environment(),
    )
    try:
        status = json.loads(result.stdout)
        identities = status.get("identities") or {}
        app = identities.get("bot") or {}
        user = identities.get("user") or {}
        valid = (result.returncode == 0 and status.get("appId") == entry.get("appId")
                 and app.get("verified") is True
                 and app.get("openId") == registered["open_id"]
                 and user.get("verified") is True and user.get("available") is True)
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise SystemExit(f"{profile} 的应用身份或本人OAuth实查未通过；拒绝使用该配置")
    _VERIFIED_REMOTE_USER_PROFILES.add(key)


def cmd_profiles(args):
    """把每只 bot 自己的应用注册成同名 lark-cli profile。

    密钥经 stdin 传入，不出现在命令行、进程列表或日志里。已存在的同名 profile
    跳过而不是覆盖：覆盖会静默改掉一只 bot 的身份，属于本文件明令禁止的动作。
    """
    existing = profile_names()
    # lark-cli refuses a second profile for an app it already holds, so a
    # legacy profile named after the raw app id blocks the bot-named one. Adopt
    # it by rename instead of adding a duplicate: same app, same stored token,
    # and the name finally says which bot it belongs to.
    by_app = {row.get("appId"): name for name, row in existing.items() if row.get("appId")}
    planned, skipped, adopt, failed = [], [], [], []
    entries = roster()
    selected = getattr(args, "bot", None)
    if selected:
        entries = [entry for entry in entries if entry[0] == selected]
        if not entries:
            raise SystemExit("指定bot不在本机名册；未配置任何CLI profile")
    for bot, id_env, sec_env in entries:
        app_id = audit._env_val(id_env)  # noqa: SLF001
        secret = audit._env_val(sec_env)  # noqa: SLF001
        if not app_id or not secret:
            failed.append((bot, "凭据不全（.env 缺 app_id 或 app_secret）"))
            continue
        if bot in existing:
            if existing[bot].get("appId") != app_id:
                failed.append((bot, "同名CLI profile的App ID与名册不一致；未覆盖"))
                continue
            skipped.append((bot, existing[bot].get("appId")))
            continue
        if app_id in by_app:
            adopt.append((bot, app_id, by_app[app_id]))
            continue
        planned.append((bot, app_id, secret))

    mode = "（dry-run·零写入）" if args.dry_run else "sync"
    print(f"=== docio profiles {mode} ===")
    for bot, app_id in skipped:
        print(f"  已存在  {bot:<22} {app_id}")
    for bot, app_id, _ in planned:
        print(f"  待注册  {bot:<22} {app_id}")
    for bot, app_id, old in adopt:
        verb = "待改名" if args.adopt else "需改名"
        tail = "" if args.adopt else "（加 --adopt 才改名，默认不动你已有的 profile）"
        print(f"  {verb}  {bot:<22} {app_id}  现名 {old}{tail}")
    for bot, why in failed:
        print(f"  跳过    {bot:<22} {why}")
    if args.dry_run or not (planned or (adopt and args.adopt)):
        return 0 if not failed else 2

    for bot, app_id, old in (adopt if args.adopt else []):
        result = run_lark(["profile", "rename", "--from", old, "--to", bot])
        if result.returncode != 0:
            result = run_lark(["profile", "rename", old, bot])
        ok = result.returncode == 0
        detail = "" if ok else "  " + (result.stderr or result.stdout).strip()[:160]
        print(f"  {'OK' if ok else 'FAIL'}  {bot:<22} {app_id}  ← 原名 {old}{detail}")
        if not ok:
            failed.append((bot, "profile rename 失败"))

    for bot, app_id, secret in planned:
        result = run_lark([
            "profile", "add", "--name", bot, "--app-id", app_id,
            "--app-secret-stdin", "--brand", "feishu",
        ], stdin=secret)
        ok = result.returncode == 0
        detail = "" if ok else "  " + (result.stderr or result.stdout).strip()[:160]
        print(f"  {'OK' if ok else 'FAIL'}  {bot:<22} {app_id}{detail}")
        if not ok:
            failed.append((bot, "profile add 失败"))
    return 0 if not failed else 2


def user_identity(profile):
    """user 身份的剩余寿命 —— 它 7 天就会过期，必须播报而不是等它突然失败。"""
    result = run_lark(["auth", "status"], profile=profile)
    try:
        user = json.loads(result.stdout).get("identities", {}).get("user") or {}
    except (ValueError, TypeError, AttributeError):
        return None
    return {
        "status": user.get("status"),
        "user": user.get("userName"),
        "expires_at": user.get("expiresAt"),
        "refresh_expires_at": user.get("refreshExpiresAt"),
        "scopes": len((user.get("scope") or "").split()),
    }


def user_read_profile(requested):
    """Pick the registered profile that holds a live user login for `read --as-user`."""
    global _EXPLICIT_USER_PROFILE
    _EXPLICIT_USER_PROFILE = None if requested == "auto" else requested
    if requested == "auto":
        try:
            logged = {row.get("appId") for row in json.loads(run_lark(["auth", "list"]).stdout)}
        except (ValueError, TypeError, AttributeError):
            logged = set()
        candidates = [name for name, *_ in roster() if app_id_of(name) in logged]
    else:
        candidates = [requested]
    for name in candidates:
        user = user_identity(name)
        if user and user.get("status") in ("ready", "needs_refresh"):
            return name, user
    raise SystemExit("没有可用的用户授权：先在一只 bot 的应用上登录你的账号 "
                     "`lark-cli auth login --profile <bot>`（设备码流程，需要你本人点确认）")


def baseline_entry(bot):
    for name, id_env, sec_env in roster():
        if name == bot:
            return audit.audit_entry(id_env, sec_env, None, False, False, True)
    return None


def cmd_doctor(args):
    """三层逐层报告：身份 → 权限基线 → （给了 url 时）资源可达性。"""
    bot = resolve_bot(args.bot)
    app_id = app_id_of(bot)
    profiles = profile_names()
    registered = profiles.get(bot, {}).get("appId") == app_id and bool(app_id)
    print(f"=== docio doctor · {bot} ===")
    credential_environment(bot)  # Check both required fields without printing them.
    profile_state = "一致" if registered else "未登记或不一致（bot读写不依赖它）"
    print(f"  身份      应用 {app_id or '(读不到)'} · 真源逐进程注入")
    print(f"  旧CLI配置 {profile_state}")

    entry = baseline_entry(bot) or {}
    gap = entry.get("baseline") or {}
    if gap.get("ok"):
        print(f"  权限基线  已开满（{entry.get('total_scopes')} 条 scope）")
    else:
        if gap.get("self_serve"):
            print(f"  权限基线  缺 {len(gap['self_serve'])} 条（可自助开通）: "
                  + ", ".join(gap["self_serve"]))
            for url in gap.get("links") or []:
                print(f"            开通链: {url}")
        if gap.get("needs_approval"):
            print(f"  权限基线  {len(gap['needs_approval'])} 条需管理员审批 → 基线不依赖它")

    if registered:
        user = user_identity(bot)
        if user and user.get("status") == "ready":
            print(f"  兜底身份  user={user['user']} · {user['scopes']} 条 scope · "
                  f"到期 {user['expires_at']} · 刷新窗口 {user['refresh_expires_at']}")
        else:
            print("  兜底身份  user 未授权（只用应用身份；文档必须分享给该应用）")

    if args.url:
        info = inspect_url(args.url, bot)
        print(f"  资源      {info['verdict']}")
        if info.get("hint"):
            print(f"            {info['hint']}")
    return 0


SCOPE_DENIED = {"missing_scope"}
RESOURCE_DENIED = {"permission_denied", "forbidden", "no_permission"}
RESOURCE_CODES = {131006, 40403, 1770032}

ERROR_CODES_PATH = Path(__file__).resolve().parent / "feishu-error-codes.json"
_ERROR_CODES = {}


def error_codes():
    """Observed Feishu error codes → lane + official message + exact next action.

    Only codes actually seen on this machine are registered, with the message the
    API itself returned. An unregistered code degrades to the structured
    type/subtype rules below; it is never guessed into a permission verdict.
    """
    if not _ERROR_CODES:
        try:
            data = json.loads(ERROR_CODES_PATH.read_text(encoding="utf-8"))
            _ERROR_CODES.update(data.get("codes") or {})
        except (OSError, ValueError, TypeError):
            _ERROR_CODES["__unavailable__"] = {}
    return {k: v for k, v in _ERROR_CODES.items() if k != "__unavailable__"}


def classify_failure(text, bot):
    """ARCH-130 §3：任何一次失败必须落到三格之一，不许含糊成"没权限"。

    优先读 lark-cli 的结构化 error.type/subtype/code —— 各接口的错误措辞并不统一
    （wiki 说 "lacks permission"、drive 说 "no permission … DENY"），只匹配字面
    会把资源层错报成"未分类"，正是主人要求避免的"乱报权限"。字面匹配保留为兜底。
    """
    payload = {}
    start = text.find("{")
    if start >= 0:
        try:
            payload = json.loads(text[start:])
        except (ValueError, TypeError):
            payload = {}
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    subtype = str(error.get("subtype") or "").lower()
    etype = str(error.get("type") or "").lower()
    code = error.get("code")
    scope_hint = "按 SPEC-220 基线开通；需审批的 scope 换免审批替代"
    resource_hint = f"主人能看就加 --as-user 用主人账号读；bot 自己的文档才把 {bot} 加为协作者。加再多 scope 都没用"

    if subtype in SCOPE_DENIED or error.get("missing_scopes"):
        missing = ", ".join(error.get("missing_scopes") or []) or "见原始报错"
        return {"verdict": f"denied(scope) · 权限清单不够（{missing}）", "hint": scope_hint,
                "lane": "scope"}

    # 查表优先：登记过的码带官方原文与精确动作，能区分"没分享给你"(resource)
    # 和"能访问但角色不够"(role) —— 这两者动作完全不同，混成一句"没权限"就会
    # 让人去开根本不缺的 scope。
    entry = error_codes().get(str(code)) if code is not None else None
    if entry:
        lane = entry.get("lane")
        labels = {"scope": "denied(scope) · 权限清单不够",
                  "resource": f"denied(resource) · 这份资源没分享给 {bot}",
                  "role": f"denied(role) · {bot} 能访问，但这次操作需要更高角色",
                  "input": "参数/用法错误 · 与权限无关",
                  "network": "网络失败 · 与权限无关"}
        return {"verdict": f"{labels.get(lane, '未分类失败')}（code {code}）",
                "hint": entry.get("action") or entry.get("message") or "",
                "lane": lane, "code": code}

    if "export permission" in str(error.get("message") or ""):
        return {"verdict": f"denied(role) · {bot} 能阅读，但密级或文档设置不给下载",
                "hint": "L3 需给 bot 可编辑、L4 需可管理；或由所有者放开下载设置",
                "lane": "role", "code": code}
    if subtype in RESOURCE_DENIED or (etype == "authorization" and code in RESOURCE_CODES):
        return {"verdict": f"denied(resource) · 这份资源没分享给这只 bot（code {code}）",
                "hint": resource_hint, "lane": "resource", "code": code}
    if "missing required scope" in text or "99991672" in text:
        return {"verdict": "denied(scope) · 权限清单不够", "hint": scope_hint, "lane": "scope"}
    if any(mark in text for mark in ("1770032", "40403", "DENY", "no permission",
                                     "lacks permission")):
        return {"verdict": "denied(resource) · 这份资源没分享给这只 bot",
                "hint": resource_hint, "lane": "resource"}
    if etype in ("network", "dns", "timeout"):
        return {"verdict": f"网络失败（{subtype or etype}）· 与权限无关",
                "hint": "重试；持续失败查 DNS / 代理，不要误当权限问题", "lane": "network"}
    if etype == "validation":
        return {"verdict": f"参数/用法错误（{subtype or 'validation'}）· 与权限无关",
                "hint": str(error.get("message") or "")[:200], "lane": "input"}
    return {"verdict": "未分类失败", "hint": text.strip()[:300], "lane": None, "code": code}


def inspect_url(url, bot):
    """L1 Resolver + 资源可达性。"""
    result = run_lark(["drive", "+inspect", "--url", url, "--as", "bot"], profile=bot)
    text = (result.stdout or "") + (result.stderr or "")
    try:
        payload = json.loads(result.stdout)
    except (ValueError, TypeError):
        payload = {}
    if result.returncode == 0 and isinstance(payload, dict) and payload.get("ok") is True:
        data = payload.get("data") or payload
        return {"ok": True, "verdict": "可达",
                "type": data.get("type"), "token": data.get("token"),
                "title": data.get("title")}
    failure = classify_failure(text, bot)
    failure["ok"] = False
    return failure


def cmd_inspect(args):
    bot = resolve_bot(args.bot)
    info = inspect_url(args.url, bot)
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if info.get("ok") else 2
    parsed = urllib.parse.urlparse(args.url)
    print(f"=== docio inspect · {bot} ===")
    print(f"  链接      {parsed.netloc}{parsed.path}")
    print(f"  结果      {info['verdict']}")
    for key in ("type", "token", "title"):
        if info.get(key):
            print(f"  {key:<9} {info[key]}")
    if info.get("hint"):
        print(f"  下一步    {info['hint']}")
    return 0 if info.get("ok") else 2


def _api_pages(path, bot, page_size):
    """GET every page of an open-api list through lark-cli; raise on any gap."""
    items, cursor, seen = [], None, set()
    while True:
        params = {"page_size": page_size, **({"page_token": cursor} if cursor else {})}
        result = run_lark(["api", "GET", path, "--params", json.dumps(params), "--as", "bot"],
                          profile=bot, timeout=300)
        payload = _json_out(result)
        data = payload.get("data")
        if result.returncode != 0 or payload.get("ok") is not True or not isinstance(data, dict):
            # Keep the raw envelope so classify_failure can read its code/subtype.
            raise ValueError((result.stdout or "") + (result.stderr or ""))
        if not isinstance(data.get("items"), list) and data.get("has_more"):
            raise ValueError("分页数据缺失")
        items.extend(data.get("items") or [])
        if not data.get("has_more"):
            return items
        cursor = data.get("page_token")
        if not cursor or cursor in seen:
            raise ValueError("分页游标缺失或重复")
        seen.add(cursor)


def _read_bitable(url, token, bot, out_dir, manifest):
    """多维表格：先列出所有数据表，再逐表把记录读全。

    走 lark-cli api 调 bitable/v1：bot 基线已有 bitable:app(:readonly)；lark-cli 新版
    base +table-list / +record-list 要求另开 base:table:read、base:record:read，且参数
    已改为 --base-token / --offset / --limit（2026-09-30 实测），旧写法整条失败。
    任何一页失败都进 missing，绝不用"第一页读到了"当成整表读全。
    """
    base = f"/open-apis/bitable/v1/apps/{token}/tables"
    try:
        tables = _api_pages(base, bot, 100)
    except ValueError as exc:
        manifest["missing"].append({"kind": "bitable", **classify_failure(str(exc), bot)})
        return
    manifest["inventory"] = {"complete": True, "source": "bitable.tables", "tables": len(tables)}
    summary = []
    for table in tables:
        table_id = table.get("table_id")
        try:
            rows, ok = _api_pages(f"{base}/{table_id}/records", bot, 500), True
        except ValueError as exc:
            rows, ok = [], False
            manifest["missing"].append({"kind": "bitable-records", "table_id": table_id,
                                        **classify_failure(str(exc), bot)})
        summary.append({"table_id": table_id, "name": table.get("name"),
                        "records": len(rows), "complete": ok})
        (out_dir / f"bitable-{table_id}.json").write_text(
            json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    manifest["resources"]["bitable"] = {
        "declared": len(tables), "fetched": sum(1 for t in summary if t["complete"]),
        "tables": summary}


def _read_whiteboard(url, token, bot, out_dir, manifest):
    """白板：保留原始节点及原生预览，避免读到节点却交付空白图。"""
    manifest["resources"]["whiteboard"] = {"declared": None, "fetched": 0, "complete": False}
    target = out_dir / "whiteboard.json"
    result = run_lark(["whiteboard", "+export", "--whiteboard-token", token,
                       "--output-type", "raw", "--output", target.name, "--as", "bot"],
                      profile=bot, timeout=300, cwd=str(out_dir))
    payload = _json_out(result)
    if (result.returncode == 0 and payload.get("ok") is True
            and isinstance(payload.get("data"), dict)
            and payload["data"].get("msg") == "whiteboard is empty"):
        # The native CLI confirms an empty board without writing an export.
        # Only this exact successful response may supply an empty node list.
        target.write_text(json.dumps({"nodes": []}), encoding="utf-8")
    if result.returncode != 0 or not target.exists() or target.stat().st_size == 0:
        manifest["missing"].append({"kind": "whiteboard",
                                    **classify_failure((result.stdout or "") + (result.stderr or ""), bot)})
        manifest["resources"]["whiteboard"] = {"declared": None, "fetched": 0}
        return
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except ValueError:
        manifest["missing"].append({"kind": "whiteboard", "verdict": "白板导出不是有效 JSON"})
        manifest["resources"]["whiteboard"] = {"declared": None, "fetched": 0}
        return
    nodes = data.get("nodes") if isinstance(data, dict) else data
    if not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes):
        manifest["missing"].append({"kind": "whiteboard", "verdict": "白板导出缺少有效节点列表，不能当作空白板"})
        return
    count = len(nodes)
    manifest["inventory"] = {"complete": True, "source": "whiteboard.export", "nodes": count}
    manifest["resources"]["whiteboard"] = {"declared": count, "fetched": count, "complete": True}
    if not count:
        manifest["resources"]["whiteboard"]["empty"] = True
    if count:
        # Native previews may be JPEG or PNG. Omit the extension so the CLI
        # chooses it, and use a new name so a stale export cannot pass a retry.
        preview = out_dir / ("whiteboard-preview-" + uuid.uuid4().hex[:12])
        rendered = run_lark(["whiteboard", "+export", "--whiteboard-token", token,
                             "--output-type", "preview", "--output", preview.name, "--as", "bot"],
                            profile=bot, timeout=300, cwd=str(out_dir))
        preview = next((p for p in (preview, preview.with_suffix(".jpg"), preview.with_suffix(".png"))
                        if p.is_file()), preview)
        header = preview.read_bytes()[:24] if preview.is_file() else b""
        valid = (header.startswith(b"\xff\xd8\xff") or
                 (len(header) == 24 and header.startswith(b"\x89PNG\r\n\x1a\n")
                 and header[12:16] == b"IHDR"
                 and int.from_bytes(header[16:20], "big") > 0
                 and int.from_bytes(header[20:24], "big") > 0))
        if rendered.returncode == 0 and valid:
            manifest["resources"]["whiteboard"]["preview_path"] = preview.name
        else:
            failure = (classify_failure((rendered.stdout or "") + (rendered.stderr or ""), bot)
                       if rendered.returncode else {"verdict": "白板预览不是PNG/JPEG图像"})
            manifest["missing"].append({"kind": "whiteboard-preview", "token": token, **failure})


def _read_docx_whiteboards(blocks, bot, out_dir, assets, manifest):
    """Read embedded boards through the same identity and exporter as standalone boards."""
    boards = [block for block in blocks if "board" in block]
    if not boards:
        return
    records = []
    for index, block in enumerate(boards, 1):
        board = block.get("board") or {}
        token = board.get("token") if isinstance(board, dict) else None
        record = {"block_id": block.get("block_id"), "token": token, "complete": False}
        records.append(record)
        if not token:
            manifest["missing"].append({"kind": "whiteboard", "block_id": block.get("block_id"),
                                        "verdict": "原生白板块缺少token"})
            continue
        folder = assets / f"whiteboard-{index:04d}"
        folder.mkdir(parents=True)
        child = {"inventory": {"complete": False}, "resources": {}, "missing": []}
        _read_whiteboard(manifest["url"], token, bot, folder, child)
        fetched = child["resources"].get("whiteboard", {})
        record.update(complete=fetched.get("complete") is True,
                      nodes=fetched.get("fetched", 0))
        if fetched.get("empty"):
            record["empty"] = True
        if record["complete"]:
            record["path"] = (folder / "whiteboard.json").relative_to(out_dir).as_posix()
        if fetched.get("preview_path"):
            record["preview_path"] = (folder / fetched["preview_path"]).relative_to(out_dir).as_posix()
        manifest["missing"].extend({**item, "block_id": block.get("block_id"), "token": token}
                                   for item in child["missing"])
    manifest["resources"]["whiteboard"] = {
        "declared": len(boards), "fetched": sum(record["complete"] for record in records),
        "complete": all(record["complete"] for record in records), "boards": records}


MANIFEST_SCHEMA = "link16-docio-manifest-v2"


def _now():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")


def _json_out(result):
    # lark-cli writes its failure envelope to stderr with an empty stdout;
    # reading stdout alone turned every real API error into "no JSON".
    for stream in (result.stdout, result.stderr):
        try:
            value = json.loads(stream)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            return value
    return {"ok": False, "error": {"type": "response", "message": "CLI未返回有效JSON对象"}}


def _data(result):
    payload = _json_out(result)
    if result.returncode != 0 or payload.get("ok") is not True or not isinstance(payload.get("data"), dict):
        error = payload.get("error") or {}
        raise ValueError(f"CLI读取失败：{error.get('type', 'response')} / {error.get('message', '缺少成功数据')}")
    return payload["data"]


class _DocMarkup(HTMLParser):
    def __init__(self, content):
        super().__init__(convert_charrefs=True)
        self.images, self.tags = [], []
        self.feed(content)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        attrs = dict(attrs)
        if tag == "img":
            token = attrs.get("token") or attrs.get("src")
            if token:
                self.images.append((token, attrs.get("name", "")))


def _img_refs(html_text):
    return _DocMarkup(html_text).images


def _col_letter(index):
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters or "A"


def _read_comments(url, bot, manifest, out_dir=None):
    pages, items, seen, cursor = [], [], set(), None
    record = {"declared": None, "fetched": 0, "complete": False}
    manifest["resources"]["comments"] = record
    try:
        while True:
            args = ["drive", "+list-comments", "--url", url, "--solved-status", "all",
                    "--page-size", "100", "--as", "bot"]
            if cursor:
                args += ["--page-token", cursor]
            result = run_lark(args, profile=bot, timeout=240)
            data = _data(result)
            pages.append(data)
            batch = data.get("items", data.get("comments"))
            if not isinstance(batch, list) or not isinstance(data.get("has_more"), bool):
                raise ValueError("评论列表缺少items/comments或明确分页状态")
            items.extend(batch)
            record["fetched"] = len(items)
            if not data["has_more"]:
                record.update(declared=len(items), complete=True)
                break
            cursor = data.get("page_token") or data.get("next_page_token")
            if not cursor or cursor in seen:
                raise ValueError("评论分页游标缺失或重复")
            seen.add(cursor)
    except ValueError as exc:
        manifest["missing"].append({"kind": "comments", "verdict": str(exc)})
    if out_dir:
        (out_dir / "comments.json").write_text(json.dumps(pages, ensure_ascii=False, indent=2), encoding="utf-8")


_TEXT_BLOCKS = {"page", "text", "bullet", "ordered", "code", "quote", "todo", "callout",
                "divider", "grid", "grid_column", "table", "table_cell", "quote_container"}
_TEXT_BLOCKS.update(f"heading{n}" for n in range(1, 10))


def _docx_inventory(token, revision, bot, out_dir, manifest):
    """Enumerate native blocks at the fetched revision, including unsupported kinds.

    Blocks are listed at the latest revision (-1), then the document's current
    revision is checked against the text's. Pinning document_revision_id
    directly is refused (1770032) for read-only collaborators, which silently
    dropped every image of documents shared view-only. Revisions only grow, so
    an unchanged revision after the listing proves every page came from it.
    """
    inventory = {"complete": False, "source": "docx.blocks", "blocks": 0}
    manifest["inventory"] = inventory
    blocks, seen, cursor = [], set(), None
    try:
        if revision is None:
            raise ValueError("正文没有revision，不能绑定资源盘点版本")
        while True:
            params = {"page_size": 500, "document_revision_id": -1}
            if cursor:
                params["page_token"] = cursor
            result = run_lark(["api", "GET", f"/open-apis/docx/v1/documents/{token}/blocks",
                               "--params", json.dumps(params), "--as", "bot"], profile=bot)
            data = _data(result)
            if not isinstance(data.get("items"), list) or not isinstance(data.get("has_more"), bool):
                raise ValueError("原生块列表或分页状态缺失")
            blocks.extend(data["items"])
            if not data["has_more"]:
                break
            cursor = data.get("page_token")
            if not cursor or cursor in seen:
                raise ValueError("原生块分页游标缺失或重复")
            seen.add(cursor)
        info = _data(run_lark(["api", "GET", f"/open-apis/docx/v1/documents/{token}", "--as", "bot"], profile=bot))
        current = (info.get("document") or {}).get("revision_id")
        if current != revision:
            raise ValueError(f"读取期间文档已改动：正文为 revision {revision}，块清单读完时为 {current}；请重读")
        inventory.update(complete=True, blocks=len(blocks))
    except ValueError as exc:
        manifest["missing"].append({"kind": "inventory", "verdict": str(exc)})
    (out_dir / "blocks.json").write_text(json.dumps(blocks, ensure_ascii=False, indent=2), encoding="utf-8")
    for block in blocks:
        kinds = set(block) - {"block_id", "block_type", "parent_id", "children"}
        # `view` only wraps another block for playback; the real resource is its
        # child, which is accounted for on its own row. `file` is a downloadable
        # attachment handled by _download_files. Counting either as unfetched
        # made a fully-read document look incomplete (2026-09-07: 12 MP4 files
        # and their 12 view wrappers produced 24 phantom "missing" rows).
        unhandled = kinds - _TEXT_BLOCKS - {"image", "file", "view", "board"}
        if not kinds or unhandled:
            manifest["missing"].append({"kind": ",".join(sorted(unhandled)) or "unknown-block",
                                        "block_id": block.get("block_id"),
                                        "verdict": "资源已发现但未完整取得：" + ",".join(sorted(unhandled or {"unknown"}))})
        if "view" in kinds and not block.get("children"):
            manifest["missing"].append({
                "kind": "view", "block_id": block.get("block_id"),
                "verdict": "view 容器没有子块，无法定位它承载的资源"})
    return blocks


def _fetch_media(media_token, target, bot, out_dir, timeout):
    """Fetch one document image/attachment; return (record, failure_text).

    Download needs export rights, which secure labels withhold from readers
    (L3 below edit, L4 below full_access). Preview is the reader's own path and
    returns the same bytes (sha256-equal on images and MP4, 2026-09-30), so a
    download refused for export rights retries once through preview.
    """
    result = run_lark(["docs", "+media-download", "--token", media_token,
                       "--output", target.relative_to(out_dir).as_posix(), "--as", "bot"],
                      profile=bot, timeout=timeout, cwd=str(out_dir))
    payload, via, saved = _json_out(result), "download", target
    if payload.get("ok") is not True and "export permission" in str((payload.get("error") or {}).get("message")):
        result = run_lark(["docs", "+media-preview", "--token", media_token,
                           "--output", target.with_suffix("").relative_to(out_dir).as_posix(), "--as", "bot"],
                          profile=bot, timeout=timeout, cwd=str(out_dir))
        payload, via = _json_out(result), "preview"
        saved = out_dir / str((payload.get("data") or {}).get("saved_path") or "")
    if result.returncode == 0 and payload.get("ok") is True and saved.is_file() and saved.stat().st_size > 0:
        return {"token": media_token, "via": via,
                "path": saved.resolve().relative_to(out_dir.resolve()).as_posix(),
                "bytes": saved.stat().st_size,
                "sha256": hashlib.sha256(saved.read_bytes()).hexdigest()}, ""
    return None, (result.stdout or "") + (result.stderr or "")


def _download_files(blocks, bot, out_dir, assets, manifest):
    """Download `file` blocks (attachments: video, audio, documents).

    They are separate from images: a doc can render an MP4 through a `view`
    wrapper, and reading only the images silently drops it.
    """
    files = [b for b in blocks if isinstance(b.get("file"), dict)]
    assets.mkdir(parents=True, exist_ok=True)
    got, records = 0, []
    for index, block in enumerate(files):
        info = block["file"]
        file_token, name = info.get("token"), info.get("name") or ""
        if not file_token:
            manifest["missing"].append({"kind": "file", "block_id": block.get("block_id"),
                                        "verdict": "file 块没有 token，无法下载"})
            continue
        record, failure = _fetch_media(file_token, assets / f"file-{index + 1:04d}.bin", bot, out_dir, 900)
        if record:
            got += 1
            records.append({**record, "name": name})
        else:
            manifest["missing"].append({
                "kind": "file", "token": file_token, "name": name, **classify_failure(failure, bot)})
    manifest["resources"]["files"] = {"declared": len(files), "fetched": got, "assets": records}
    return got


def _read_docx(url, token, bot, out_dir, manifest):
    result = run_lark(["docs", "+fetch", "--doc", token or url, "--detail", "full", "--scope", "full", "--as", "bot"],
                      profile=bot, timeout=300)
    payload = _json_out(result)
    if result.returncode != 0 or payload.get("ok") is not True:
        manifest["missing"].append({"kind": "text",
                                    **classify_failure((result.stdout or "") + (result.stderr or ""), bot)})
        return
    (out_dir / "document.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    doc = (payload.get("data") or {}).get("document") or {}
    content = doc.get("content")
    if not isinstance(content, str):
        manifest["missing"].append({"kind": "text", "verdict": "正文content缺失或类型错误"})
        return
    manifest["revision"] = doc.get("revision_id")
    (out_dir / "content.html").write_text(content, encoding="utf-8")
    markup = _DocMarkup(content)
    manifest["resources"]["text"] = {"declared": None, "fetched": len(content), "complete": True}
    if "fragment" in markup.tags or "excerpt" in markup.tags:
        manifest["missing"].append({"kind": "text", "verdict": "全文请求返回fragment/excerpt局部片段"})
    blocks = _docx_inventory(doc.get("document_id") or token, manifest["revision"], bot, out_dir, manifest)
    tables = [block for block in blocks if "table" in block]
    manifest["resources"]["tables"] = {"declared": len(tables), "fetched": markup.tags.count("table")}
    refs = [(block["image"].get("token"), "") for block in blocks if "image" in block]
    assets = out_dir / "assets" / uuid.uuid4().hex
    assets.mkdir(parents=True)
    got = 0
    asset_records = []
    for index, (img_token, name) in enumerate(refs):
        if not img_token:
            manifest["missing"].append({"kind": "image", "verdict": "原生图片块缺少token"})
            continue
        record, failure = _fetch_media(img_token, assets / f"image-{index + 1:04d}.bin", bot, out_dir, 300)
        if record:
            got += 1
            asset_records.append(record)
        else:
            manifest["missing"].append({
                "kind": "image", "token": img_token, "name": name, **classify_failure(failure, bot)})
    manifest["resources"]["images"] = {"declared": len(refs), "fetched": got, "assets": asset_records}
    _download_files(blocks, bot, out_dir, assets, manifest)
    _read_docx_whiteboards(blocks, bot, out_dir, assets, manifest)


def _read_sheet(url, token, bot, out_dir, manifest):
    info = run_lark(["sheets", "+workbook-info", "--spreadsheet-token", token, "--as", "bot"],
                    profile=bot, timeout=240)
    payload = _json_out(info)
    if info.returncode != 0 or payload.get("ok") is not True:
        manifest["missing"].append({"kind": "workbook",
                                    **classify_failure((info.stdout or "") + (info.stderr or ""), bot)})
        return
    data = payload.get("data") or {}
    (out_dir / "workbook.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest["revision"] = data.get("revision")
    if not isinstance(data.get("sheets"), list) or not data["sheets"]:
        manifest["missing"].append({"kind": "workbook", "verdict": "工作表清单缺失或为空"})
        return
    manifest["inventory"] = {"complete": True, "source": "workbook-info", "sheets": len(data["sheets"])}
    sheets = []
    for index, sheet in enumerate(data["sheets"]):
        sheet_id = sheet.get("sheet_id")
        rows = int(sheet.get("row_count") or 0)
        cols = int(sheet.get("column_count") or 0)
        record = {"sheet_id": sheet_id, "name": sheet.get("title") or sheet.get("sheet_name"),
                  "declared_rows": rows, "declared_cols": cols, "fetched_rows": 0,
                  "complete": False, "windows": []}
        sheets.append(record)
        for key in ("chart_count", "pivot_table_count", "float_image_count"):
            if key not in sheet or sheet[key]:
                manifest["missing"].append({"kind": key, "sheet_id": sheet_id,
                                            "verdict": f"{key} 尚未盘点或包含未读取对象"})
        if not sheet_id or rows <= 0 or cols <= 0:
            manifest["missing"].append({"kind": "sheet", "sheet_id": sheet_id,
                                        "verdict": "非网格子表或行列尺寸缺失；未执行错误范围"})
            continue
        try:
            # Bounded windows; fail explicitly if any window is clipped.
            height = max(1, min(200, 5000 // cols))
            revision = None
            for first in range(1, rows + 1, height):
                last = min(rows, first + height - 1)
                rng = f"A{first}:{_col_letter(cols)}{last}"
                body = _read_range_data(token, bot, sheet_id, rng)
                if revision is None:
                    revision = body.get("revision")
                elif revision != body.get("revision"):
                    raise ValueError("分段读取期间表格revision改变；本轮不是同一快照")
                path = out_dir / f"sheet-{index + 1:03d}-{first:06d}.json"
                path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
                record["windows"].append({"range": rng, "path": path.name})
                record["fetched_rows"] += last - first + 1
            record.update(complete=True, revision=revision)
        except ValueError as exc:
            manifest["missing"].append({"kind": "sheet", "sheet_id": sheet_id, "verdict": str(exc)})
    manifest["resources"]["sheets"] = sheets


def cmd_read(args):
    """一条命令读全，并把"读到多少 / 没读到什么"写进 manifest。

    这里从不下"读全了"的结论：结论由 coverage 用 manifest 里的 declared/fetched
    机械判定。正文成功不等于图片二进制、单元格和评论都到手。
    """
    global _READ_AS_USER
    bot = resolve_bot(args.bot)
    identity = f"bot {bot}"
    if args.as_user:
        profile, user = user_read_profile(args.as_user)
        _READ_AS_USER = profile
        identity = f"user {user['user']}（经 {profile} 的授权）"
        print(f"  用户身份  {identity} · 刷新凭据到期 {user['refresh_expires_at']}")
    user_hint = "  这份没分享给 bot、但你本人能看：加 --as-user 用你的账号读"
    info = inspect_url(args.url, bot)
    if not info.get("ok"):
        print(f"读取中止 · {info['verdict']}")
        if info.get("hint"):
            print(f"  {info['hint']}")
        if info.get("lane") == "resource" and not args.as_user:
            print(user_hint)
        return 2
    out_dir = Path(args.into).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": MANIFEST_SCHEMA, "url": args.url, "bot": bot, "identity": identity,
        "type": info.get("type"), "token": info.get("token"), "title": info.get("title"),
        "fetched_at": _now(), "revision": None, "inventory": {"complete": False},
        "resources": {}, "missing": [], "notes": [],
    }
    kind = (info.get("type") or "").lower()
    if kind in ("docx", "doc"):
        _read_docx(args.url, info.get("token"), bot, out_dir, manifest)
    elif kind in ("sheet", "sheets", "spreadsheet"):
        _read_sheet(args.url, info.get("token"), bot, out_dir, manifest)
    elif kind in ("bitable", "base"):
        _read_bitable(args.url, info.get("token"), bot, out_dir, manifest)
    elif kind in ("whiteboard", "board"):
        _read_whiteboard(args.url, info.get("token"), bot, out_dir, manifest)
    else:
        manifest["missing"].append({"kind": kind or "unknown",
                                    "verdict": f"unsupported({kind}) · 该资源类型的适配器还没实现",
                                    "hint": "先用 inspect 确认类型；已实现 docx / sheet / bitable / whiteboard"})
    if not args.no_comments:
        _read_comments(args.url, bot, manifest, out_dir)
    else:
        manifest["missing"].append({"kind": "comments", "verdict": "调用方选择跳过评论，未覆盖全部资源"})
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"=== docio read · {identity} ===")
    print(f"  标题      {manifest['title']}")
    print(f"  类型      {manifest['type']} · revision {manifest['revision']}")
    print(f"  产物      {out_dir}")
    for name, value in manifest["resources"].items():
        print(f"  {name:<9} {json.dumps(value, ensure_ascii=False)[:150]}")
    print(f"  未取到    {len(manifest['missing'])} 项")
    status = coverage_report(manifest, quiet=False)
    if not args.as_user and any(row.get("lane") == "resource" for row in manifest["missing"]):
        print(user_hint)
    return status


def coverage_report(manifest, quiet=False):
    """declared 与 fetched 对不上就是没读全 —— 机械判定，不接受自述。"""
    problems = []
    if manifest.get("inventory", {}).get("complete") is not True:
        problems.append("资源盘点未完成")
    res = manifest.get("resources") or {}
    for kind in ("images", "files", "tables", "comments", "bitable", "whiteboard"):
        record = res.get(kind) or {}
        if record.get("declared") is not None and record.get("declared") != record.get("fetched"):
            problems.append(f"{kind} {record.get('fetched')}/{record['declared']}")
        if record.get("complete") is False:
            problems.append(f"{kind} 未完成")
    for sheet in res.get("sheets") or []:
        name = sheet.get("name")
        declared = sheet.get("declared_rows", 0)
        fetched = sheet.get("fetched_rows", 0)
        if declared and fetched < declared:
            problems.append(f"表 {name} {fetched}/{declared} 行")
        if sheet.get("truncated") or sheet.get("has_more"):
            problems.append(f"表 {name} 被接口截断（truncated/has_more）")
        if sheet.get("complete") is False:
            problems.append(f"表 {name} 未完成")
    if not res:
        problems.append("没有任何资源被取回")
    problems += [m.get("verdict", "未知") for m in manifest.get("missing") or []]
    if not quiet:
        print("  覆盖率    " + ("✅ 全部取到" if not problems
                                else "❌ 未读全 · " + " · ".join(problems[:6])))
    return 0 if not problems else 2


def _cell_value(cell):
    """Content projection for conflict checks; keeps links and formulas."""
    if not isinstance(cell, dict):
        return {"value": None if cell == "" else cell}
    if cell.get("formula"):
        return {"formula": cell["formula"]}
    if cell.get("rich_text"):
        return {"rich_text": cell["rich_text"]}
    value = cell.get("value")
    return {"value": None if value == "" else value}


def _range_axes(rng):
    match = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)(?::([A-Z]+)([1-9][0-9]*))?", rng.upper())
    if not match:
        raise ValueError("range必须是无sheet前缀的有限A1范围，例如A1:C4")
    first_col, first_row, last_col, last_row = match.groups()
    def number(col):
        result = 0
        for char in col:
            result = result * 26 + ord(char) - ord("A") + 1
        return result
    c1, c2 = number(first_col), number(last_col or first_col)
    r1, r2 = int(first_row), int(last_row or first_row)
    if c2 < c1 or r2 < r1 or (c2 - c1 + 1) * (r2 - r1 + 1) > 50000:
        raise ValueError("range逆序或超过本工具单窗口50000格；请拆分")
    return list(range(r1, r2 + 1)), [_col_letter(col) for col in range(c1, c2 + 1)]


def _read_range_data(token, bot, sheet_ref, rng):
    rows, cols = _range_axes(rng)
    selector = ["--sheet-id", sheet_ref] if not sheet_ref.startswith("name:") else \
               ["--sheet-name", sheet_ref[5:]]
    result = run_lark(["sheets", "+cells-get", "--spreadsheet-token", token,
                       *selector, "--range", rng, "--include", "value,formula", "--skip-hidden=false", "--as", "bot"],
                      profile=bot, timeout=240)
    body = _data(result)
    ranges = body.get("ranges")
    if body.get("has_more") is not False or body.get("truncated") or body.get("complete") is False:
        raise ValueError("范围读取被截断或没有明确的分页结束信号")
    if not isinstance(ranges, list) or len(ranges) != 1:
        raise ValueError("回读缺少唯一范围")
    block = ranges[0]
    if block.get("truncated") is not False:
        raise ValueError("范围截断或截断状态未知")
    if _range_axes(block.get("actual_range", "")) != (rows, cols):
        raise ValueError("actual_range与请求范围不一致")
    if block.get("row_indices") != rows or block.get("col_indices") != cols:
        raise ValueError("实际行列坐标与请求范围不一致")
    cells = block.get("cells")
    if not isinstance(cells, list) or len(cells) != len(rows) or any(
            not isinstance(row, list) or len(row) != len(cols) or
            any(not isinstance(cell, dict) for cell in row) for row in cells):
        raise ValueError("回读矩阵缺格或单元格格式错误")
    if body.get("revision") is None:
        raise ValueError("表格回读缺少revision")
    return body


def _read_range(token, bot, sheet_ref, rng):
    """读回一个区域的当前值（写前快照 / 写后核验共用同一条路径）。"""
    return _read_range_data(token, bot, sheet_ref, rng)["ranges"][0]["cells"]


def _validate_writes(writes, apply):
    if not isinstance(writes, list) or not 1 <= len(writes) <= 100:
        raise ValueError("writes必须含1至100个区域")
    changed = False
    occupied = set()
    for item in writes:
        if not isinstance(item, dict) or set(item) - {"sheet_id", "sheet_name", "range", "cells", "expected"}:
            raise ValueError("写入区域包含未知字段")
        if bool(item.get("sheet_id")) == bool(item.get("sheet_name")):
            raise ValueError("每个区域必须且只能指定sheet_id或sheet_name")
        rows, cols = _range_axes(item.get("range", ""))
        cells = item.get("cells")
        matrices = [cells]
        if apply and "expected" not in item:
            raise ValueError("apply缺少expected原值快照；先dry-run并使用回执中的prepared_patch")
        if "expected" in item:
            matrices.append(item["expected"])
        for matrix in matrices:
            if not isinstance(matrix, list) or len(matrix) != len(rows) or any(
                    not isinstance(row, list) or len(row) != len(cols) or
                    any(not isinstance(cell, dict) for cell in row) for row in matrix):
                raise ValueError("cells/expected维度必须与range完全一致，单元格必须是对象")
        ref = item.get("sheet_id") or "name:" + item["sheet_name"]
        for row_index, row in enumerate(cells):
            for col_index, cell in enumerate(row):
                coordinate = (ref, rows[row_index], cols[col_index])
                if coordinate in occupied:
                    raise ValueError("写入区域重叠；请合并后重试")
                occupied.add(coordinate)
                if not cell:  # Vendor {} is an explicit no-op.
                    continue
                changed = True
                if len(cell) != 1 or not set(cell) <= {"value", "formula", "rich_text"}:
                    raise ValueError("本工具仅核验value/formula/文字或链接rich_text；其他字段写前拒绝")
                if "value" in cell:
                    value = cell["value"]
                    if not isinstance(value, (str, int, float, bool)) or isinstance(value, str) and value.startswith("="):
                        raise ValueError("value须为普通标量，清空用空字符串；公式必须用formula")
                elif "formula" in cell:
                    if not isinstance(cell["formula"], str) or not cell["formula"].startswith("="):
                        raise ValueError("formula须为以=开头的字符串")
                else:
                    parts = cell["rich_text"]
                    if not isinstance(parts, list) or not parts:
                        raise ValueError("rich_text必须是非空文字/链接段列表；清空用value空字符串")
                    for part in parts:
                        if not isinstance(part, dict) or part.get("type") not in ("text", "link"):
                            raise ValueError("未支持该富文本段类型的写后核验")
                        keys = {"type", "text", "link"} if part["type"] == "link" else {"type", "text"}
                        if set(part) != keys or any(not isinstance(part[k], str) for k in keys):
                            raise ValueError("富文本段字段不完整或包含未支持样式")
    if not changed:
        raise ValueError("补丁没有实际内容修改")


def _same_content(left, right):
    return json.dumps([[_cell_value(c) for c in row] for row in left], sort_keys=True, ensure_ascii=False) == \
           json.dumps([[_cell_value(c) for c in row] for row in right], sort_keys=True, ensure_ascii=False)


def _matches_cell(want, got):
    if not want:
        return True
    if "formula" in want:
        return got.get("formula") == want["formula"]
    if "rich_text" in want:
        actual = got.get("rich_text")
        expected = want["rich_text"]
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            isinstance(found, dict) and all(found.get(key) == value for key, value in part.items())
            for part, found in zip(expected, actual))
    value, actual = want["value"], got.get("value")
    if got.get("formula"):
        return False
    if value == "":
        return actual in (None, "") and not got.get("rich_text")
    if isinstance(value, bool) != isinstance(actual, bool):
        return False
    return value == actual


DOCX_COMMANDS = ("append", "overwrite", "str_replace", "block_insert_after", "block_replace", "block_move_after")


def _write_docx(args, bot, info, patch):
    from docio_edit import write_docx
    return write_docx(sys.modules[__name__], args, bot, info, patch)


def _write_identity(args):
    """Explicit user lane, shared by single writes and text batches; never auto-fallback."""
    global _READ_AS_USER
    _READ_AS_USER = None
    if getattr(args, "as_user", None):
        profile, user = user_read_profile(args.as_user)
        _READ_AS_USER = profile
        print(f"用户身份 {user['user']}（经{profile}授权），刷新凭据到期 {user['refresh_expires_at']}")


def cmd_edit_text(args):
    from docio_edit import edit_text
    _write_identity(args)
    try:
        bot = resolve_bot(args.bot)
        info = inspect_url(args.url, bot)
        if not info.get("ok") or info.get("type") not in ("doc", "docx"):
            print("批改中止：目标须为可读取的Docx/Wiki正文；先docio doctor")
            return 2
        return edit_text(sys.modules[__name__], args, bot, info)
    finally:
        global _READ_AS_USER
        _READ_AS_USER = None


def cmd_migrate_comments(args):
    """评论迁移副本入口：原评论保留优先；仅迁移副本降级 mention，禁止触发真实 @ 通知。"""
    global _READ_AS_USER
    from docio_comments import migrate_comments, migration_names, read_comments
    _write_identity(args)
    try:
        bot = resolve_bot(args.bot)
        identity = "user" if _READ_AS_USER else "bot"
        info = inspect_url(args.to_url, bot)
        if not info.get("ok") or info.get("type") not in ("doc", "docx"):
            print(f"迁移中止：目标须为可访问的 Docx/Wiki（{info.get('verdict')}）")
            return 2
        if args.from_json:
            raw = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
            comments = raw["items"] if isinstance(raw, dict) and isinstance(raw.get("items"), list) else raw
            source_same_target = False
        elif args.from_url:
            src_info = inspect_url(args.from_url, bot)
            if not src_info.get("ok") or src_info.get("type") not in ("doc", "docx"):
                print(f"迁移中止：源文档不可访问（{src_info.get('verdict')}）")
                return 2
            comments = read_comments(run_lark, args.from_url, bot)
            source_same_target = src_info.get("token") == info.get("token")
        else:
            print("迁移中止：须提供 --from-url 或 --from-json")
            return 2

        if args.comment_id:
            wanted = {c.strip() for raw_id in args.comment_id for c in raw_id.split(",") if c.strip()}
            comments = [r for r in comments if str(r.get("comment_id")) in wanted]
        user_names = migration_names(args.user_names or os.environ.get("LINK16_COMMENT_USER_NAMES"))
        result = migrate_comments(
            run_lark,
            target_url=args.to_url,
            bot=bot,
            comments=comments,
            target_block_id=args.block_id,
            full_comment=bool(args.full_comment),
            user_names=user_names,
            include_quote=not args.no_quote,
            separator=args.separator,
            apply=bool(args.apply),
            identity=identity,
            source_same_target=source_same_target,
            allow_same_block=bool(args.allow_same_block),
        )
        if args.receipt:
            Path(args.receipt).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (DocStructureError, ValueError, KeyError, TypeError, OSError) as exc:
        print(f"评论迁移停止：{exc}")
        return 2
    finally:
        _READ_AS_USER = None


def cmd_write(args):
    """写回：默认 dry-run；--apply 之后【独立回读逐格核验】，不核验不算写成功。"""
    _write_identity(args)
    try:
        return _cmd_write(args)
    finally:
        global _READ_AS_USER
        _READ_AS_USER = None


def _cmd_write(args):
    bot = resolve_bot(args.bot)
    patch = json.loads(Path(args.patch).read_text(encoding="utf-8"))
    writes = patch.get("writes") or []
    if not writes and not patch.get("docx"):
        print("写前拒绝 · 补丁既没有表格 writes，也没有 docx 段")
        return 2
    # Sheet-shape validation only applies to a sheet patch; a docx patch has its
    # own required fields and would otherwise be rejected for the wrong reason.
    if writes:
        try:
            _validate_writes(writes, args.apply)
        except ValueError as exc:
            print(f"写前拒绝 · {exc}")
            return 2
    info = inspect_url(args.url, bot)
    if not info.get("ok"):
        print(f"写入中止 · {info['verdict']}")
        return 2
    kind = (info.get("type") or "").lower()
    if kind in ("docx", "doc"):
        if not patch.get("docx"):
            print("写前拒绝 · 目标是文档，但补丁里没有 docx 段")
            return 2
        return _write_docx(args, bot, info, patch)
    if kind not in ("sheet", "sheets", "spreadsheet") or not writes:
        print(f"write 还没有 {kind or 'unknown'} 的适配器；先用 inspect 确认类型")
        return 2
    if getattr(args, "recover", False):
        print("--recover只适用于Docx写入；表格请依据原逐格回执检查")
        return 2
    token = info.get("token")

    receipt_path = Path(args.patch).with_name(Path(args.patch).stem + "." + uuid.uuid4().hex[:12] + ".receipt.json")
    receipt = {"bot": bot, "url": args.url, "at": _now(), "state": "preflight",
               "before": [], "prepared_patch": {"writes": []}}
    def save(state):
        receipt["state"] = state
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"=== docio write · {bot} · {'apply' if args.apply else 'dry-run（零写入）'} ===")
    print(f"  本机回执 {receipt_path.resolve()}")
    try:
        for item in writes:
            ref = item.get("sheet_id") or ("name:" + item.get("sheet_name", ""))
            before = _read_range(token, bot, ref, item["range"])
            if "expected" in item and not _same_content(item["expected"], before):
                raise ValueError(f"{item['range']} 原值已变化，未覆盖人工修改")
            receipt["before"].append(before)
            receipt["prepared_patch"]["writes"].append({**item, "expected": before})
        if args.apply:
            for item, before in zip(writes, receipt["before"]):
                ref = item.get("sheet_id") or ("name:" + item.get("sheet_name", ""))
                if not _same_content(before, _read_range(token, bot, ref, item["range"])):
                    raise ValueError(f"{item['range']} 在预检期间变化，未发写入请求")
    except ValueError as exc:
        receipt["error"] = str(exc)
        save("preflight_failed_zero_write")
        print(f"  写前拒绝 {exc}")
        return 2
    save("prepared")

    cmd = ["sheets", "+cells-set", "--spreadsheet-token", token,
           "--writes", "-", "--as", "bot"]
    if not args.apply:
        cmd.append("--dry-run")
    vendor_writes = [{k: v for k, v in item.items() if k != "expected"} for item in writes]
    save("write_in_flight" if args.apply else "dry_run_in_flight")
    result = run_lark(cmd, profile=bot, stdin=json.dumps(vendor_writes, ensure_ascii=False), timeout=300)
    payload = _json_out(result)
    if result.returncode != 0 or payload.get("ok") is not True:
        save("write_failed_state_unknown" if args.apply else "dry_run_failed_zero_write")
        print("  结果      失败 · " + json.dumps(payload.get("error") or
                                                 (result.stderr or "")[:200], ensure_ascii=False)[:300])
        return 2
    if not args.apply:
        save("prepared_zero_write")
        print("  结果      dry-run 通过（未写入）。确认无误后加 --apply")
        print("  下一步    将回执prepared_patch保存为补丁后apply；无需重新手填原值")
        return 0

    mismatches = []
    receipt["after"] = []
    try:
        for item in writes:
            ref = item.get("sheet_id") or ("name:" + item.get("sheet_name", ""))
            got = _read_range(token, bot, ref, item["range"])
            receipt["after"].append(got)
            for r, row in enumerate(item["cells"]):
                for c, cell in enumerate(row):
                    if not _matches_cell(cell, got[r][c]):
                        mismatches.append(f"{item['range']}[{r},{c}] 内容字段不一致")
    except (ValueError, IndexError) as exc:
        mismatches.append(str(exc))
    if mismatches:
        receipt["mismatches"] = mismatches
        save("written_unverified")
        print(f"  回读核验  ❌ {len(mismatches)} 处不一致：" + " · ".join(mismatches[:5]))
        return 2
    save("verified")
    print("  回读核验  ✅ 声明修改的内容字段逐格一致（含链接和公式）")
    return 0


COLLAB_CHAT_ENV = "FEISHU_DOC_COLLAB_CHAT_ID"


def collab_chat_id(explicit=None, bot=None):
    """The chat whose members inherit document access (SPEC-220 §8).

    Uses the effective registry's tenant group, verified by the current app.
    Missing owner/group identity fails instead of skipping the share.
    """
    if explicit:
        return explicit
    if bot:
        import document_access, feishu_rest
        from send_feishu_msg import _creds_for
        app, secret = _creds_for(bot)
        return document_access.resolve_policy(app, feishu_rest.tenant_token(app, secret))["group_id"]
    chat = None
    if not chat:
        raise SystemExit(
            "没有协作群：请提供 bot 身份，并核 registry.tenants 的 group_chat_id，或用 --group 显式指定。"
            "挂群而不是逐只挂 bot —— 新 bot 进群即自动继承（SPEC-220 §8）"
        )
    return chat


def cmd_share(args):
    """把承载全部 bot 的群挂为该资源的协作者。默认 dry-run。"""
    bot = resolve_bot(args.bot)
    chat = collab_chat_id(args.group, bot)
    info = inspect_url(args.url, bot)
    if not info.get("ok"):
        print(f"分享中止 · {info['verdict']}")
        if info.get("hint"):
            print(f"  {info['hint']}")
        return 2
    kind, token = (info.get("type") or "docx"), info.get("token")
    print(f"=== docio share · {bot} · {'apply' if args.apply else 'dry-run（零写入）'} ===")
    print(f"  资源      {kind} · {info.get('title') or token}")
    print(f"  将把群    {chat}  加为 {args.perm} 协作者")

    listed = run_lark(["drive", "+member-list", "--token", token, "--type", kind, "--as", "bot"],
                      profile=bot, timeout=240)
    members = ((_json_out(listed).get("data") or {}).get("items")) or []
    already = [m for m in members
               if m.get("member_type") == "openchat" and m.get("member_id") == chat]
    if already:
        print(f"  现状      群已是协作者，权限 {already[0].get('perm')}"
              + ("（无需操作）" if already[0].get("perm") == args.perm else "（权限不同，可重挂调整）"))
        if already[0].get("perm") == args.perm:
            return 0
    else:
        print(f"  现状      群还不是协作者（当前协作者 {len(members)} 条）")
    if not args.apply:
        print("  结果      dry-run（未改动）。确认后加 --apply")
        return 0

    # Adding a collaborator is a high-risk write in the vendor CLI; it only runs
    # here because --apply is an explicit human decision on this exact resource.
    result = run_lark(["drive", "+member-add", "--token", token, "--type", kind,
                       "--member-type", "openchat", "--member-id", chat,
                       "--perm", args.perm, "--as", "bot", "--yes"], profile=bot, timeout=300)
    payload = _json_out(result)
    if result.returncode != 0 or payload.get("ok") is not True:
        verdict = classify_failure((result.stdout or "") + (result.stderr or ""), bot)
        print(f"  结果      ❌ {verdict['verdict']}")
        if verdict.get("hint"):
            print(f"            {verdict['hint']}")
        return 2
    checked = run_lark(["drive", "+member-list", "--token", token, "--type", kind, "--as", "bot"], profile=bot)
    readback = _json_out(checked)
    if checked.returncode or readback.get("ok") is not True or not any(
            m.get("member_type") == "openchat" and m.get("member_id") == chat and m.get("perm") == args.perm
            for m in (readback.get("data") or {}).get("items", [])):
        print("  结果      ❌ 群权限写入后未回读通过")
        return 2
    print(f"  结果      ✅ 已回读群协作者为 {args.perm}")
    return 0


def owner_open_id(bot):
    """The human this bot answers to, as the bridge persisted it (`bridge-owner-<bot>.json`).

    open_id is per-app, so only the creating bot's own owner file names the right
    person for a document that bot created. No file → None; never guess a person.
    """
    state = os.environ.get("FEISHU_BRIDGE_OUTBOX_DIR")
    base = Path(state) if state and os.path.isdir(state) else Path(__file__).resolve().parent / "_state"
    f = base / f"bridge-owner-{bot}.json"
    try:
        rec = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return rec.get("open_id") if isinstance(rec, dict) else None


def _doc_owner_id(bot, token, kind):
    """Read back the document's owner via drive metas (empty string when unreadable)."""
    try:
        import send_feishu_msg as sfm
        creds = sfm._creds_for(bot)  # noqa: SLF001 — same resolver the bridge uses
    except Exception:  # noqa: BLE001
        creds = None
    if not creds:
        return ""
    try:
        tok = rest.tenant_token(*creds)
        d = rest.api("POST", "https://open.feishu.cn/open-apis/drive/v1/metas/batch_query?user_id_type=open_id",
                     token=tok,
                     body={"request_docs": [{"doc_token": token, "doc_type": kind}], "with_url": False})
        metas = (d.get("data") or {}).get("metas") or []
        return (metas[0].get("owner_id") or "") if metas else ""
    except Exception:  # noqa: BLE001
        return ""


def cmd_govern(args):
    """One policy for docx/sheet/bitable/apps; dry-run is the default."""
    import document_access
    from send_feishu_msg import _creds_for
    import feishu_rest
    bot = resolve_bot(args.bot)
    user_profile = None
    if args.as_user:
        user_profile, _ = user_read_profile(args.as_user)
        bot = user_profile
    app_id, secret = _creds_for(bot)
    token = feishu_rest.tenant_token(app_id, secret)
    policy = document_access.resolve_policy(app_id, token,
        visibility="external" if args.external_reason else "tenant", external_reason=args.external_reason)
    if user_profile:
        from miaoda_access import UserDrive
        logged = (_json_out(run_lark(["auth", "status"], profile=bot)).get("identities") or {}).get("user") or {}
        if logged.get("openId") != policy["owner_id"]:
            raise SystemExit("用户授权不是已认主人，拒绝变更权限")
        response = _json_out(run_lark(["drive", "+inspect", "--url", args.url, "--as", "user"], profile=bot))
        info = dict(response.get("data") or {}, ok=response.get("ok"))
        transport = UserDrive(bot)
    else:
        info = inspect_url(args.url, bot)
        transport = token
    if not info.get("ok"):
        raise SystemExit(f"资源解析失败：{info.get('verdict')}")
    bot_info = feishu_rest.api("GET", document_access.BASE + "/bot/v3/info", token=token)
    creator = (bot_info.get("bot") or {}).get("open_id")
    if bot_info.get("code") != 0 or not creator:
        raise SystemExit("创建者身份不可核实")
    result = document_access.enforce(transport, info["token"], info["type"], policy,
        apply=args.apply, allowed_owner=creator if not user_profile else None, receipt=args.receipt)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_transfer_owner(args):
    """把 bot 建的文档所有权交给主人（bot 保留 full_access）。默认 dry-run。

    Documents a bot creates through the tenant token are owned by the app, so a
    human's permission request goes to nobody. Handing ownership to the bot's
    owner puts the share panel and requests in the human's hands; keeping the
    old owner at full_access leaves every Link16 update path intact. Nothing
    else on the document changes (no extra collaborators, no share settings).
    """
    bot = resolve_bot(args.bot)
    target = args.to or owner_open_id(bot)
    if not target:
        raise SystemExit(f"{bot} 还没有 owner 文件（主人私聊它一次即认主），也没给 --to <open_id>；不猜人")
    info = inspect_url(args.url, bot)
    if not info.get("ok"):
        print(f"移交中止 · {info['verdict']}")
        if info.get("hint"):
            print(f"  {info['hint']}")
        return 2
    kind, token = (info.get("type") or "docx"), info.get("token")
    print(f"=== docio transfer-owner · {bot} · {'apply' if args.apply else 'dry-run（零写入）'} ===")
    print(f"  资源      {kind} · {info.get('title') or token}")
    print(f"  新所有者  {target}{'（--to 指定）' if args.to else '（本 bot 的主人）'}")
    print(f"  原所有者  保留 {args.old_owner_perm}，不通知")
    current = _doc_owner_id(bot, token, kind)
    if current and current == target:
        print("  现状      所有者已经是目标人（无需移交）")
        transfer_needed = False
    else:
        print(f"  现状      当前所有者 {current or '（读不到）'}")
        transfer_needed = True
    if not args.apply:
        print("  结果      dry-run（未改动）。确认后加 --apply")
        return 0

    if transfer_needed:
        # Ownership transfer is a high-risk write in the vendor CLI; --apply is
        # the explicit human decision that authorises --yes for this resource.
        result = run_lark(["drive", "permission.members", "transfer_owner",
                           "--token", token, "--type", kind,
                           "--data", json.dumps({"member_type": "openid", "member_id": target}),
                           "--old-owner-perm", args.old_owner_perm,
                           "--params", json.dumps({"need_notification": False, "stay_put": True}),
                           "--as", "bot", "--yes"], profile=bot, timeout=300)
        payload = _json_out(result)
        if result.returncode != 0 or payload.get("ok") is not True:
            verdict = classify_failure((result.stdout or "") + (result.stderr or ""), bot)
            print(f"  结果      ❌ 移交失败 · {verdict['verdict']}")
            if verdict.get("hint"):
                print(f"            {verdict['hint']}")
            return 2
        after = _doc_owner_id(bot, token, kind)
        if after != target:
            print(f"  结果      ❌ 接口返回成功但回读所有者仍是 {after or '（读不到）'}；不报成功")
            return 2
        print("  结果      ✅ 所有者已回读为目标人；本 bot 保留 " + args.old_owner_perm)
    return 0


def cmd_coverage(args):
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise SystemExit(f"不是 {MANIFEST_SCHEMA} manifest：{args.manifest}")
    print(f"=== docio coverage · {manifest.get('title')} ===")
    return coverage_report(manifest, quiet=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Link16 飞书文档 IO 入口（ARCH-130）")
    parser.add_argument("--bot", help="显式指定身份；缺省从 FEISHU_BRIDGE_SESSION 解析")
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="原生表格创建：固定bot身份，自动转owner/设群权限并回读")
    p_create.add_argument("kind", choices=("sheet", "bitable"))
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--spec", help="JSON文件：官方sheets/styles/values或Base初始字段等参数")
    p_create.add_argument("--state", required=True, help="本次创建独占目录；失败后保留并续原资源")
    p_create.add_argument("--external-reason", default="", help="仅用户明确external时填写其要求")
    create_action = p_create.add_mutually_exclusive_group()
    create_action.add_argument("--apply", action="store_true", help="执行一次创建与权限治理；缺省仅预检")
    create_action.add_argument("--resume", action="store_true", help="只恢复原资源权限，不重发创建")
    def create(args):
        import docio_create
        return docio_create.run(args, sys.modules[__name__])
    p_create.set_defaults(func=create)

    p_prof = sub.add_parser("profiles", help="把每只 bot 的应用注册成同名 lark-cli profile")
    p_prof.add_argument("--apply", dest="dry_run", action="store_false", default=True,
                        help="真正注册；缺省只预览")
    p_prof.add_argument("--adopt", action="store_true",
                        help="把已存在但名字不是 bot 名的同应用 profile 改名认领（默认不动）")
    p_prof.set_defaults(func=cmd_profiles)

    p_doc = sub.add_parser("doctor", help="身份 / 权限基线 / 资源可达性逐层体检")
    p_doc.add_argument("url", nargs="?", help="可选：顺便检查这个文档链接")
    p_doc.set_defaults(func=cmd_doctor)

    p_ins = sub.add_parser("inspect", help="解析链接并报告可达性")
    p_ins.add_argument("url")
    p_ins.add_argument("--json", action="store_true")
    p_ins.set_defaults(func=cmd_inspect)

    p_read = sub.add_parser("read", help="一条命令读全：正文/表格/图片/评论 + manifest")
    p_read.add_argument("url")
    p_read.add_argument("--into", required=True, help="产物目录")
    p_read.add_argument("--no-comments", action="store_true", help="跳过评论（默认取）")
    p_read.add_argument("--as-user", nargs="?", const="auto", metavar="PROFILE",
                        help="资源没分享给 bot 时显式改用主人账号读；缺省自动选本机已登录用户授权的 profile")
    p_read.set_defaults(func=cmd_read)

    p_write = sub.add_parser("write", help="写回正文/表格；正文默认保护评论，写后独立回读")
    p_write.add_argument("url")
    p_write.add_argument("--patch", required=True, help="补丁 JSON：{\"writes\":[{sheet_id,range,cells}]}")
    write_action = p_write.add_mutually_exclusive_group()
    write_action.add_argument("--apply", action="store_true", help="真正写入（缺省只预览）")
    write_action.add_argument("--recover", action="store_true", help="只读核对上次不确定写入，绝不重发")
    p_write.add_argument("--as-user", nargs="?", const="auto", metavar="PROFILE",
                         help="显式使用已授权主人身份；不得跨身份续跑")
    p_write.set_defaults(func=cmd_write)

    p_edit = sub.add_parser("edit-text", help="带评论文档的批量行内改稿：自动小补丁、逐处回读、断点续跑")
    p_edit.add_argument("url")
    p_edit.add_argument("--changes", required=True, help="JSON：{changes:[{block_id,old,new}]}")
    p_edit.add_argument("--state", required=True, help="本次批改独占目录，保存预演与恢复记录")
    p_edit.add_argument("--apply", action="store_true", help="执行已授权修改，缺省零写入预演")
    p_edit.add_argument("--resume", action="store_true", help="核对已有批次后续跑，不重发不确定写入")
    p_edit.add_argument("--as-user", nargs="?", const="auto", metavar="PROFILE")
    p_edit.set_defaults(func=cmd_edit_text)

    p_mig = sub.add_parser("migrate-comments",
                           help="迁移评论副本（原评论优先保留；迁移副本强制降级 mention，禁止触发真实 @ 通知）")
    src_group = p_mig.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--from-url", help="源文档 URL（读取真实评论列表）")
    src_group.add_argument("--from-json", help="本地原生评论列表 JSON 文件（items 数组）")
    p_mig.add_argument("--to-url", required=True, help="目标文档 URL")
    p_mig.add_argument("--comment-id", action="append", default=[], help="仅迁移指定 comment_id（可重复或逗号分隔）")
    p_mig.add_argument("--block-id", help="目标局部评论 block_id；缺省走全文评论")
    p_mig.add_argument("--full-comment", action="store_true", help="显式写入全文评论（多条回复自动折叠保留）")
    p_mig.add_argument("--user-names", help="可选 JSON 映射文件：{open_id: 显示名}，仅用于降级文本显示，不触发通知")
    p_mig.add_argument("--separator", default="/", help="mention 降级分隔符（默认 '/' -> '@/人名'）")
    p_mig.add_argument("--no-quote", action="store_true", help="不在迁移首条附加原文引用前缀")
    p_mig.add_argument("--allow-same-block", action="store_true", help="仅测试/显式覆盖：允许目标块与存活原评论同块")
    p_mig.add_argument("--apply", action="store_true", help="真正写入迁移副本并回读核验（缺省 dry-run 零写入）")
    p_mig.add_argument("--receipt", help="保存迁移预演/执行回执 JSON 路径")
    p_mig.add_argument("--as-user", nargs="?", const="auto", metavar="PROFILE")
    p_mig.set_defaults(func=cmd_migrate_comments)

    p_share = sub.add_parser("share", help="把协作群挂为该资源的协作者（默认 dry-run）")
    p_share.add_argument("url")
    p_share.add_argument("--group", help="群 chat_id；缺省读 registry 中该 bot 租户的 group_chat_id")
    p_share.add_argument("--perm", default="edit", choices=("view", "edit", "full_access"))
    p_share.add_argument("--apply", action="store_true", help="真正挂上（缺省只预览）")
    p_share.set_defaults(func=cmd_share)

    p_govern = sub.add_parser("govern", help="统一 owner/组织内链接/租户协作群，并回读验收")
    p_govern.add_argument("url")
    p_govern.add_argument("--apply", action="store_true")
    p_govern.add_argument("--external-reason", default="", help="仅用户明确 external 时填写其要求")
    p_govern.add_argument("--receipt", help="新回执 JSON 路径；默认自动保存")
    p_govern.add_argument("--as-user", nargs="?", const="auto", help="显式使用已授权主人身份；可指定 CLI profile")
    p_govern.set_defaults(func=cmd_govern)

    p_own = sub.add_parser("transfer-owner",
                           help="把 bot 建的文档所有权交给主人，bot 保留可管理（默认 dry-run）")
    p_own.add_argument("url")
    p_own.add_argument("--to", help="新所有者 open_id（本 app 视角）；缺省 = 本 bot 的主人（owner 文件）")
    p_own.add_argument("--old-owner-perm", default="full_access", choices=("view", "edit", "full_access"),
                       help="移交后 bot 自己保留的权限（默认 full_access）")
    p_own.add_argument("--apply", action="store_true", help="真正移交（缺省只预览）")
    p_own.set_defaults(func=cmd_transfer_owner)

    p_cov = sub.add_parser("coverage", help="按 manifest 机械判定是否读全")
    p_cov.add_argument("manifest")
    p_cov.set_defaults(func=cmd_coverage)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    try:
        from bridge_env import force_utf8_std as _force_utf8
        _force_utf8()
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(main())
