#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Link16 Zero-Touch Headless Browser OAuth Auto-Approver & Fleet Scope Rollout CLI.

Uses the dedicated persistent headless ``browser-act`` Chrome profile
(``link16-feishu-auto``, ``type=chrome``) to automatically verify tenant/owner/app
on official Feishu OAuth consent pages, click ``Authorize``, exchange the
``device_code`` via ``lark-cli``, and read back verified scopes.

Zero desktop Chrome hijacking, zero ``--allow-restart-chrome`` prompts, zero
Level-4 admin-approval scope requests (enforced against ``feishu-scope-levels.json``).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

FEISHU_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(FEISHU_DIR))
import bridge_scope_audit as audit  # noqa: E402
import send_as_user_web as web_send  # noqa: E402

SCOPE_LEVELS_PATH = FEISHU_DIR / "feishu-scope-levels.json"


def load_level3_user_scopes() -> set[str]:
    """Return all user-level 3 (self-serve, no IT admin approval) scopes."""
    data = json.loads(SCOPE_LEVELS_PATH.read_text(encoding="utf-8"))
    out: set[str] = set()
    for rec in data.get("scopes") or []:
        il = rec.get("identity_levels") or {}
        if il.get("user") == 3 and rec.get("scope"):
            out.add(str(rec["scope"]))
    return out


def filter_self_serve_scopes(requested: list[str] | set[str]) -> tuple[list[str], list[str]]:
    """Split requested scopes into (allowed_level3_or_base, blocked_level4)."""
    l3 = load_level3_user_scopes()
    # Always allow baseline OIDC/auth scopes that are not listed as level 4.
    base_ok = {"offline_access", "auth:user.id:read"}
    data = json.loads(SCOPE_LEVELS_PATH.read_text(encoding="utf-8"))
    l4 = {
        str(rec["scope"])
        for rec in (data.get("scopes") or [])
        if (rec.get("identity_levels") or {}).get("user") == 4 and rec.get("scope")
    }
    allowed: list[str] = []
    blocked: list[str] = []
    for s in sorted(set(requested)):
        if s in l4:
            blocked.append(s)
        elif s in l3 or s in base_ok:
            allowed.append(s)
        else:
            # Keep unknown non-L4 baseline scopes only if not explicitly L4
            allowed.append(s)
    return allowed, blocked


def get_bot_user_scopes(bot: str) -> tuple[str, set[str], str]:
    """Return (status, scopes_set, user_name) for a lark-cli bot profile."""
    rc, out, _ = web_send.run_cmd([web_send.lark_bin(), "--profile", bot, "auth", "status", "--json"], timeout=25)
    if rc != 0:
        return "error", set(), ""
    try:
        d = json.loads(out)
    except Exception:
        return "error", set(), ""
    u = (d.get("identities") or {}).get("user") or {}
    raw = u.get("scope") or ""
    sc = set(raw.split()) if isinstance(raw, str) else set(raw)
    uname = str(u.get("userName") or u.get("name") or "")
    return str(u.get("status") or "unknown"), sc, uname


def resolve_default_user(bots: list[str] | None = None) -> str:
    """Auto-discover the current owner's Feishu display name from any authorized local bot."""
    candidates: list[str] = list(bots or [])
    if not candidates:
        try:
            candidates = [name for name, _, _ in audit.roster_bots()]
        except Exception:
            candidates = []
    for bot in candidates:
        if not bot:
            continue
        _, _, uname = get_bot_user_scopes(bot)
        if uname:
            return uname
    return ""


def find_authorize_button(state_text: str) -> str | None:
    """Locate the numeric element index of the official Feishu Authorize button."""
    lines = state_text.splitlines()
    for i, line in enumerate(lines):
        m = re.search(r"\[(\d+)\]<button\b", line)
        if not m:
            continue
        idx = m.group(1)
        snippet = " ".join(ln.strip() for ln in lines[i : i + 3])
        if (
            re.search(r"\bAuthorize\b|确认授权|立即授权|同意授权|允许|(?<![用权已])授权(?!管理|后|页)", snippet)
            and not re.search(r"Reject|拒绝|取消|管理|切换", snippet)
        ):
            return idx
    return None


def verify_consent_identity(body_text: str, *, expected_tenant: str = "", expected_user: str = "", expected_app: str | None = None) -> tuple[bool, str]:
    """Verify full-page consent text matches expected tenant, user, and optional app."""
    if not body_text:
        return False, "empty consent page body"
    if "Authorization successful" in body_text or "授权成功" in body_text:
        return True, "already_authorized"
    if not expected_tenant and not expected_user:
        return False, "missing identity guard: specify --expected-user or --expected-tenant"
    if expected_tenant and expected_tenant not in body_text:
        return False, f"expected tenant {expected_tenant!r} not found"
    if expected_user and expected_user not in body_text:
        return False, f"expected user {expected_user!r} not found"
    if expected_app:
        low_body = body_text.lower()
        tokens = [t for t in re.split(r"[-_\s]+", expected_app.lower()) if len(t) >= 2]
        if expected_app.lower() not in low_body and not any(t in low_body for t in tokens):
            return False, f"expected app hint {expected_app!r} not found"
    return True, "matched"


def _open_or_navigate(ba: str, browser_id: str, session: str, url: str, opened: bool) -> tuple[bool, str]:
    if not opened:
        for attempt in range(2):
            rc, out, err = web_send.run_cmd([ba, "browser", "open", browser_id, url, "--session", session], timeout=60)
            if rc == 0:
                return True, ""
            if attempt == 0:
                time.sleep(2)
        return False, (err or out or "open failed").strip()[:240]
    rc, out, err = web_send.run_cmd([ba, "--session", session, "navigate", url], timeout=45)
    if rc != 0:
        return False, (err or out or "navigate failed").strip()[:240]
    return True, ""


def _wait_for_consent(ba: str, session: str, max_wait: float = 20.0) -> tuple[str, str]:
    deadline = time.time() + max_wait
    last_state = ""
    last_body = ""
    while time.time() < deadline:
        time.sleep(1.5)
        _, st, _ = web_send.run_cmd([ba, "--session", session, "state"], timeout=25)
        _, body, _ = web_send.run_cmd([ba, "--session", session, "eval", "document.body?.innerText || ''"], timeout=20)
        last_state, last_body = st, body
        if "Empty DOM tree" not in st and any(
            k in body for k in ("Authorize", "Authorization successful", "授权成功", "授权", "OBSBOT", "扫码登录", "Sign in", "expired", "过期")
        ):
            return st, body
    return last_state, last_body


def check_auto_browser(browser_id: str | None = None, *, messenger_url: str = web_send.FEISHU_WEB_MESSENGER_URL) -> dict[str, Any]:
    """Verify headless Link16 browser exists and has active Feishu login state."""
    ba = web_send.browser_act_bin()
    if browser_id:
        binfo = {"ok": True, "browser_id": browser_id, "name": "explicit", "type": "chrome"}
    else:
        binfo = web_send.discover_chrome_direct_browser(ba)
    if not binfo.get("ok"):
        return {"ok": False, "browser": binfo, "logged_in": False, "error": binfo.get("error")}

    session = f"link16-oauth-check-{int(time.time())}"
    opened = False
    try:
        opened, err = _open_or_navigate(ba, binfo["browser_id"], session, messenger_url, opened=False)
        if not opened:
            return {"ok": False, "browser": binfo, "logged_in": False, "error": err}
        logged_in = False
        obs_url = ""
        obs_title = ""
        body_len = 0
        for _ in range(10):
            time.sleep(2)
            _, ev_out, _ = web_send.run_cmd(
                [ba, "--session", session, "eval", "--stdin"],
                timeout=25,
                stdin_text="JSON.stringify({url:location.href,title:document.title,len:(document.body?.innerText||'').length,txt:(document.body?.innerText||'').slice(0,500)})",
            )
            try:
                d = json.loads(ev_out.strip().splitlines()[-1])
            except Exception:
                continue
            obs_url = str(d.get("url") or "")
            obs_title = str(d.get("title") or "")
            body_len = int(d.get("len") or 0)
            txt = str(d.get("txt") or "")
            if "accounts.feishu.cn" in obs_url.lower() or "扫码登录" in txt or "Sign in" in txt:
                logged_in = False
                break
            if "messenger" in obs_url.lower() and (body_len > 300 or "Messenger" in obs_title or "飞书" in obs_title):
                logged_in = True
                break
        return {
            "ok": logged_in,
            "browser": binfo,
            "logged_in": logged_in,
            "observed_url": obs_url,
            "title": obs_title,
            "body_len": body_len,
        }
    finally:
        if opened:
            web_send.run_cmd([ba, "session", "close", session], timeout=20)


def approve_single_in_session(
    ba: str,
    browser_id: str,
    session: str,
    opened: bool,
    *,
    url: str,
    expected_tenant: str,
    expected_user: str,
    expected_app: str | None = None,
    bot: str | None = None,
    device_code: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Open/navigate to one OAuth URL, verify identity, click Authorize, optionally exchange token."""
    ok_nav, err_nav = _open_or_navigate(ba, browser_id, session, url, opened)
    if not ok_nav:
        return opened, {"ok": False, "error": f"navigation failed: {err_nav}"}
    opened = True

    st_out, body_text = _wait_for_consent(ba, session)
    ok_id, id_reason = verify_consent_identity(
        body_text,
        expected_tenant=expected_tenant,
        expected_user=expected_user,
        expected_app=expected_app,
    )
    if not ok_id:
        return opened, {"ok": False, "error": f"identity check held: {id_reason}", "body_preview": body_text[:300]}

    clicked = False
    if id_reason != "already_authorized":
        btn = find_authorize_button(st_out)
        if not btn:
            # Fallback: click Authorize button via JS inside full DOM (handles scrolled views!)
            js_click = r"""
            (() => {
              const btns = Array.from(document.querySelectorAll('button'));
              const hit = btns.find(b => {
                const t = (b.innerText || '').trim();
                return /^(Authorize|授权|确认授权|立即授权|同意授权|允许)$/.test(t);
              });
              if (!hit) return 'NO_BTN';
              hit.click();
              return 'CLICKED:' + hit.innerText.trim();
            })()
            """
            _, jc_out, _ = web_send.run_cmd([ba, "--session", session, "eval", "--stdin"], timeout=20, stdin_text=js_click)
            if "CLICKED:" not in jc_out:
                return opened, {"ok": False, "error": f"authorize button not found ({jc_out.strip()[:120]})"}
            clicked = True
        else:
            rc_c, _, err_c = web_send.run_cmd([ba, "--session", session, "click", str(btn)], timeout=20)
            if rc_c != 0:
                return opened, {"ok": False, "error": f"click btn {btn} failed: {err_c}"}
            clicked = True
        time.sleep(2.5)

    res: dict[str, Any] = {"ok": True, "identity": id_reason, "clicked": clicked}
    if bot and device_code:
        rc_e, ex_out, ex_err = web_send.run_cmd(
            [web_send.lark_bin(), "--profile", bot, "auth", "login", "--device-code", device_code, "--json"],
            timeout=30,
        )
        res["exchange_rc"] = rc_e
        if rc_e != 0:
            res["ok"] = False
            res["exchange_error"] = (ex_err or ex_out)[:300]
            return opened, res
        st_after, sc_after, _ = get_bot_user_scopes(bot)
        res["status_after"] = st_after
        res["scope_count_after"] = len(sc_after)
        res["ok"] = st_after in ("ready", "needs_refresh") and len(sc_after) > 0
    return opened, res


def setup_auto_browser(
    *,
    apply: bool = False,
    import_profile: str | None = None,
    headed_login: bool = False,
    finish_login: bool = False,
    browser_name: str = "link16-feishu-auto",
    login_url: str = "https://open.feishu.cn/app",
) -> dict[str, Any]:
    """Inspect or initialize the dedicated persistent headless browser for new machines/users.

    Default (apply=False) is strictly read-only: checks browser-act installation,
    whether ``link16-feishu-auto`` exists, lists importable local profiles, and returns
    the exact next commands for Path A (--headed-login) or Path B (--import-profile).
    """
    ba = web_send.browser_act_bin()
    rc_v, ver_out, ver_err = web_send.run_cmd([ba, "--version"], timeout=15)
    if rc_v != 0:
        return {
            "ok": False,
            "browser_act_installed": False,
            "error": (ver_err or ver_out).strip() or "browser-act not found",
            "install_commands": [
                "python -m pip install --user uv",
                "python -m uv tool install browser-act-cli --python 3.12",
            ],
        }

    if finish_login:
        web_send.run_cmd([ba, "session", "close", "link16-init-login"], timeout=20)
        chk = check_auto_browser()
        return {"ok": bool(chk.get("ok")), "mode": "FINISH_LOGIN", "check": chk}

    binfo = web_send.discover_chrome_direct_browser(ba)
    dedicated_exists = bool(
        binfo.get("ok")
        and binfo.get("type") == "chrome"
        and browser_name.lower() in str(binfo.get("name") or "").lower()
    )

    rc_p, prof_out, _ = web_send.run_cmd([ba, "browser", "list-profiles"], timeout=25)
    profiles_raw = [ln.strip() for ln in prof_out.splitlines() if ln.strip()] if rc_p == 0 else []

    if not apply:
        chk = check_auto_browser(browser_id=binfo["browser_id"]) if dedicated_exists else None
        return {
            "ok": True,
            "mode": "PLAN",
            "browser_act_installed": True,
            "browser_act_version": ver_out.strip(),
            "dedicated_browser_exists": dedicated_exists,
            "dedicated_browser": binfo if dedicated_exists else None,
            "logged_in": bool(chk and chk.get("logged_in")),
            "available_profiles": profiles_raw,
            "recommended_next_steps": {
                "path_a_headed_first_login": [
                    "python feishu/feishu_oauth_auto.py setup --apply --headed-login",
                    "# 在弹出的独立浏览器窗口里登录一次飞书（完全不碰主人主 Chrome），登录完成后运行：",
                    "python feishu/feishu_oauth_auto.py setup --finish-login",
                ],
                "path_b_import_existing_profile": [
                    "python feishu/feishu_oauth_auto.py setup --apply --import-profile <PROFILE_ID>",
                ],
            },
        }

    # --apply: create dedicated browser if missing
    browser_id = binfo["browser_id"] if dedicated_exists else ""
    created = False
    if not browser_id:
        rc_c, c_out, c_err = web_send.run_cmd(
            [ba, "browser", "create", "--type", "chrome", "--name", browser_name, "--desc", "Link16 专属无头持久化飞书浏览器"],
            timeout=30,
        )
        if rc_c != 0:
            return {"ok": False, "mode": "APPLY", "error": f"browser create failed: {(c_err or c_out)[:300]}"}
        binfo2 = web_send.discover_chrome_direct_browser(ba)
        if not binfo2.get("ok"):
            return {"ok": False, "mode": "APPLY", "error": "created browser not discovered", "raw": c_out[:300]}
        browser_id = binfo2["browser_id"]
        created = True

    if import_profile:
        rc_i, i_out, i_err = web_send.run_cmd([ba, "browser", "import-profile", browser_id, import_profile], timeout=120)
        if rc_i != 0:
            return {
                "ok": False,
                "mode": "APPLY_IMPORT",
                "browser_id": browser_id,
                "created": created,
                "error": f"import-profile failed: {(i_err or i_out)[:300]}",
            }
        chk = check_auto_browser(browser_id=browser_id)
        return {
            "ok": bool(chk.get("ok")),
            "mode": "APPLY_IMPORT",
            "browser_id": browser_id,
            "created": created,
            "imported_from": import_profile,
            "check": chk,
        }

    if headed_login:
        rc_o, o_out, o_err = web_send.run_cmd(
            [ba, "browser", "open", browser_id, login_url, "--headed", "--session", "link16-init-login"],
            timeout=60,
        )
        if rc_o != 0:
            return {
                "ok": False,
                "mode": "APPLY_HEADED_LOGIN",
                "browser_id": browser_id,
                "created": created,
                "error": f"headed open failed: {(o_err or o_out)[:300]}",
            }
        return {
            "ok": True,
            "mode": "APPLY_HEADED_LOGIN",
            "browser_id": browser_id,
            "created": created,
            "session": "link16-init-login",
            "action_required": "请在刚打开的独立浏览器窗口中完成一次飞书登录；登录进飞书工作台/开放平台后执行：python feishu/feishu_oauth_auto.py setup --finish-login",
        }

    chk = check_auto_browser(browser_id=browser_id)
    return {
        "ok": True,
        "mode": "APPLY_CREATE_ONLY",
        "browser_id": browser_id,
        "created": created,
        "check": chk,
    }


def sync_scopes_fleet(
    *,
    bots: list[str],
    target_scopes: list[str],
    expected_tenant: str = "",
    expected_user: str = "",
    browser_id: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Sync Level-3 self-serve user scopes across one or more Link16 bots."""
    allowed_target, blocked_l4 = filter_self_serve_scopes(target_scopes)
    plan_rows: list[dict[str, Any]] = []
    for b in bots:
        st, cur, _ = get_bot_user_scopes(b)
        miss = sorted(set(allowed_target) - cur)
        plan_rows.append({
            "bot": b,
            "status_before": st,
            "have_before": len(cur),
            "missing_count": len(miss),
            "missing": miss,
        })

    if not apply:
        return {
            "ok": True,
            "mode": "DRY_RUN",
            "target_scope_count": len(allowed_target),
            "blocked_level4": blocked_l4,
            "bots": plan_rows,
            "note": "Dry-run only. Pass --apply to execute zero-touch headless OAuth rollout.",
        }

    ba = web_send.browser_act_bin()
    if browser_id:
        binfo = {"ok": True, "browser_id": browser_id, "name": "explicit", "type": "chrome"}
    else:
        binfo = web_send.discover_chrome_direct_browser(ba)
    if not binfo.get("ok"):
        return {"ok": False, "mode": "APPLY", "error": binfo.get("error")}

    session = f"link16-fleet-oauth-{int(time.time())}"
    opened = False
    results: list[dict[str, Any]] = []
    try:
        for row in plan_rows:
            bot = row["bot"]
            miss = row["missing"]
            if not miss:
                results.append({**row, "ok": True, "skipped": "already_complete", "have_after": row["have_before"], "remaining_missing": []})
                continue

            # Feishu device grant accepts up to ~60 scopes per request; chunk safely at 50.
            chunks = [miss[i : i + 50] for i in range(0, len(miss), 50)]
            bot_ok = True
            chunk_logs: list[dict[str, Any]] = []
            for ci, chunk in enumerate(chunks, start=1):
                rc_f, f_out, f_err = web_send.run_cmd(
                    [web_send.lark_bin(), "--profile", bot, "auth", "login", "--scope", " ".join(chunk), "--no-wait", "--json"],
                    timeout=30,
                )
                if rc_f != 0:
                    bot_ok = False
                    chunk_logs.append({"chunk": ci, "ok": False, "error": (f_err or f_out)[:240]})
                    break
                flow = json.loads(f_out)
                opened, step_res = approve_single_in_session(
                    ba,
                    binfo["browser_id"],
                    session,
                    opened,
                    url=flow["verification_url"],
                    expected_tenant=expected_tenant,
                    expected_user=expected_user,
                    expected_app=None,  # App display name may differ from internal bot slug; tenant+user+exact device_code URL verified
                    bot=bot,
                    device_code=flow["device_code"],
                )
                chunk_logs.append({"chunk": ci, "requested": len(chunk), **step_res})
                if not step_res.get("ok"):
                    bot_ok = False
                    break

            st_after, cur_after, _ = get_bot_user_scopes(bot)
            rem = sorted(set(allowed_target) - cur_after)
            results.append({
                "bot": bot,
                "ok": bot_ok and len(rem) == 0,
                "partial_ok": bot_ok and len(cur_after) > row["have_before"],
                "status_after": st_after,
                "have_before": row["have_before"],
                "have_after": len(cur_after),
                "added_count": len(cur_after) - row["have_before"],
                "remaining_missing_count": len(rem),
                "remaining_missing": rem,
                "chunks": chunk_logs,
            })
            print(
                f"[{bot}] before={row['have_before']} -> after={len(cur_after)} (+{len(cur_after)-row['have_before']}) rem={len(rem)} ok={bot_ok}",
                flush=True,
            )
    finally:
        if opened:
            web_send.run_cmd([ba, "session", "close", session], timeout=20)

    return {
        "ok": all(r.get("ok") or r.get("partial_ok") for r in results),
        "full_parity": all(r.get("ok") for r in results),
        "mode": "APPLY",
        "browser": binfo,
        "target_scope_count": len(allowed_target),
        "blocked_level4": blocked_l4,
        "bots": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_setup = sub.add_parser("setup", help="Inspect or initialize link16-feishu-auto headless browser for a new machine/user")
    p_setup.add_argument("--apply", action="store_true", help="Create link16-feishu-auto and execute chosen login/import path")
    p_setup.add_argument("--import-profile", help="One-time import from an existing browser profile ID (from browser-act browser list-profiles)")
    p_setup.add_argument("--headed-login", action="store_true", help="Open link16-feishu-auto once with --headed so the new user logs into Feishu directly")
    p_setup.add_argument("--finish-login", action="store_true", help="Close link16-init-login headed session and verify headless Feishu login state")
    p_setup.add_argument("--login-url", default="https://open.feishu.cn/app")

    p_chk = sub.add_parser("check", help="Check dedicated headless browser and Feishu login state")
    p_chk.add_argument("--browser-id")

    p_app = sub.add_parser("approve-url", help="Auto-approve one Feishu OAuth verification URL headlessly")
    p_app.add_argument("--url", required=True)
    p_app.add_argument("--bot")
    p_app.add_argument("--device-code")
    p_app.add_argument("--expected-tenant", default="", help="Optional Feishu tenant/company name guard")
    p_app.add_argument("--expected-user", default="", help="Owner Feishu display name guard (auto-resolved from --bot or roster if omitted)")
    p_app.add_argument("--expected-app")
    p_app.add_argument("--browser-id")

    p_sync = sub.add_parser("sync-scopes", help="Roll out Level-3 self-serve scopes across one or all roster bots")
    p_sync.add_argument("--from-bot", default="", help="Reference bot whose user scopes define the baseline (defaults to first authorized roster bot)")
    p_sync.add_argument("--scopes", help="Explicit space-separated scopes (overrides --from-bot)")
    p_sync.add_argument("--bot", action="append", help="Target bot name (repeatable)")
    p_sync.add_argument("--all-roster", action="store_true", help="Roll out to every bot in local roster")
    p_sync.add_argument("--expected-tenant", default="", help="Optional Feishu tenant/company name guard")
    p_sync.add_argument("--expected-user", default="", help="Owner Feishu display name guard (auto-resolved from --from-bot/roster if omitted)")
    p_sync.add_argument("--browser-id")
    p_sync.add_argument("--apply", action="store_true", help="Execute live headless OAuth approvals (default is dry-run)")
    p_sync.add_argument("--out", help="Save JSON receipt to file")

    args = parser.parse_args()

    if args.cmd == "setup":
        res = setup_auto_browser(
            apply=bool(args.apply),
            import_profile=args.import_profile,
            headed_login=bool(args.headed_login),
            finish_login=bool(args.finish_login),
            login_url=args.login_url,
        )
    elif args.cmd == "check":
        res = check_auto_browser(browser_id=args.browser_id)
    elif args.cmd == "approve-url":
        ba = web_send.browser_act_bin()
        binfo = {"ok": True, "browser_id": args.browser_id} if args.browser_id else web_send.discover_chrome_direct_browser(ba)
        exp_user = args.expected_user or resolve_default_user([args.bot] if args.bot else None)
        if not binfo.get("ok"):
            res = {"ok": False, "error": binfo.get("error")}
        else:
            session = f"link16-oauth-one-{int(time.time())}"
            opened = False
            try:
                opened, res = approve_single_in_session(
                    ba,
                    binfo["browser_id"],
                    session,
                    opened,
                    url=args.url,
                    expected_tenant=args.expected_tenant,
                    expected_user=exp_user,
                    expected_app=args.expected_app,
                    bot=args.bot,
                    device_code=args.device_code,
                )
            finally:
                if opened:
                    web_send.run_cmd([ba, "session", "close", session], timeout=20)
    elif args.cmd == "sync-scopes":
        roster_names = [name for name, _, _ in audit.roster_bots()]
        ref_bot = args.from_bot
        if args.scopes:
            target = args.scopes.split()
        else:
            if not ref_bot:
                for rn in roster_names:
                    _, sc_try, _ = get_bot_user_scopes(rn)
                    if sc_try:
                        ref_bot = rn
                        break
            if not ref_bot:
                parser.error("Provide --from-bot <name> or --scopes '<s1> <s2>' (no authorized roster bot found)")
            _, sc_ref, _ = get_bot_user_scopes(ref_bot)
            target = sorted(sc_ref)
        if args.all_roster:
            bots = roster_names
        elif args.bot:
            bots = list(args.bot)
        else:
            parser.error("Provide --bot <name> or --all-roster")
        exp_user = args.expected_user or resolve_default_user(([ref_bot] if ref_bot else []) + bots)
        res = sync_scopes_fleet(
            bots=bots,
            target_scopes=target,
            expected_tenant=args.expected_tenant,
            expected_user=exp_user,
            browser_id=args.browser_id,
            apply=bool(args.apply),
        )
    else:
        res = {"ok": False, "error": f"unknown cmd {args.cmd}"}

    if getattr(args, "out", None):
        outp = Path(args.out).resolve()
        outp.parent.mkdir(parents=True, exist_ok=True)
        outp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
