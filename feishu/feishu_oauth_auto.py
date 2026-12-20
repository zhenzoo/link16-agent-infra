#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Link16 Zero-Touch Headless Browser OAuth Auto-Approver, Managed Browser Registry & Fleet Scope Rollout CLI.

Uses the dedicated persistent headless ``browser-act`` Chrome profile
(``link16-feishu-auto``, ``type=chrome``) to verify tenant/owner/app
on official Feishu OAuth consent pages, click ``Authorize``, exchange the
``device_code`` via ``lark-cli``, and read back verified scopes.

Zero desktop Chrome hijacking, zero silent fallback to popup-prone
``chrome-direct``, zero bypass of ``force_login=true``/CAPTCHA/MFA walls,
and zero Level-4 admin-approval scope requests (enforced against
``feishu-scope-levels.json``).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

FEISHU_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(FEISHU_DIR))
import bridge_scope_audit as audit
import browser_session
import send_as_user_web as web_send

SCOPE_LEVELS_PATH = FEISHU_DIR / "feishu-scope-levels.json"
MANAGED_BROWSERS_STATE_PATH = FEISHU_DIR / "_state" / "managed-browsers.local.json"
DEFAULT_ACCOUNTS_CHECK_URL = "https://accounts.feishu.cn/"
DEFAULT_OPEN_CONSOLE_URL = "https://open.feishu.cn/app"

HEADED_RECOVERY_COMMANDS = (
    "python feishu/feishu_oauth_auto.py recover",
    "python feishu/feishu_oauth_auto.py recover --apply",
)

CAPTCHA_OR_MFA_MARKERS = (
    "captcha",
    "turnstile",
    "recaptcha",
    "hcaptcha",
    "verify you are human",
    "滑块验证",
    "人机验证",
    "请完成安全验证",
    "输入短信验证码",
    "请输入验证码",
    "two-step verification code",
    "enter verification code",
)

QR_OR_SIGNIN_MARKERS = (
    "扫码登录",
    "scan qr code",
    "sign in to feishu",
    "手机号登录",
    "账号密码登录",
    "使用飞书移动端扫描",
    "登录飞书",
)

OPEN_CONSOLE_MARKERS = (
    "开发者后台",
    "企业自建应用",
    "创建企业自建应用",
    "developer console",
    "custom apps",
)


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


def detect_oauth_wall(url: str, body_text: str) -> str | None:
    """Detect Feishu compliance/login walls that automation must never bypass."""
    low_url = (url or "").lower()
    low_body = (body_text or "").lower()
    if "force_login=true" in low_url:
        return "force_login"
    if any(m in low_url or m in low_body for m in CAPTCHA_OR_MFA_MARKERS):
        return "captcha_or_mfa"
    if "/accounts/page/login" in low_url or (
        "accounts.feishu.cn" in low_url
        and "/accounts/security/" not in low_url
        and "/oauth/" not in low_url
    ):
        return "accounts_login"
    if any(m in low_body for m in QR_OR_SIGNIN_MARKERS):
        return "qr_or_signin"
    return None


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


def verify_consent_identity(
    body_text: str,
    *,
    expected_tenant: str = "",
    expected_user: str = "",
    expected_app: str | None = None,
) -> tuple[bool, str]:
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
        if not re.search(r"(?<![\w-])" + re.escape(expected_app) + r"(?![\w-])", body_text, re.I):
            return False, f"expected app hint {expected_app!r} not found"
    return True, "matched"


def _resolve_standalone_browser(ba: str, browser_id: str | None = None) -> dict[str, Any]:
    if browser_id:
        listed = web_send.list_browser_act_browsers(ba)
        if listed.get("ok"):
            for item in listed.get("browsers") or []:
                if item.get("browser_id") == browser_id:
                    if item.get("type") == "chrome-direct":
                        return {
                            "ok": False,
                            "blocked_type": "chrome-direct",
                            "error": (
                                f"browser {browser_id} is type=chrome-direct, which triggers native Chrome "
                                "remote-debugging popups and is forbidden for Link16 OAuth automation"
                            ),
                        }
                    return item
        return {"ok": True, "browser_id": browser_id, "name": "explicit", "type": "chrome"}
    return web_send.discover_chrome_direct_browser(ba, allow_chrome_direct=False)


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


def _eval_page_snapshot(ba: str, session: str, *, preview_limit: int = 800) -> dict[str, Any] | None:
    expr = (
        "JSON.stringify({"
        "url:location.href,"
        "title:document.title,"
        "len:(document.body?.innerText||'').trim().length,"
        f"txt:(document.body?.innerText||'').trim().slice(0,{preview_limit})"
        "})"
    )
    rc, ev_out, _ = web_send.run_cmd([ba, "--session", session, "eval", "--stdin"], timeout=25, stdin_text=expr)
    if rc != 0 or not ev_out.strip():
        return None
    for line in reversed(ev_out.strip().splitlines()):
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict) and "url" in parsed:
                return parsed
        except Exception:
            continue
    return None


def _wait_for_consent(ba: str, session: str, max_wait: float = 20.0) -> tuple[str, str, str, str | None]:
    deadline = time.time() + max_wait
    last_state = ""
    last_body = ""
    last_url = ""
    while time.time() < deadline:
        time.sleep(1.5)
        snap = _eval_page_snapshot(ba, session, preview_limit=2400)
        if snap:
            last_url = str(snap.get("url") or "")
            last_body = str(snap.get("txt") or "")
            wall = detect_oauth_wall(last_url, last_body)
            if wall:
                return "", last_body, last_url, wall
            if any(
                k in last_body
                for k in ("Authorize", "Authorization successful", "授权成功", "确认授权", "立即授权", "同意授权", "允许", "expired", "过期")
            ):
                _, st, _ = web_send.run_cmd([ba, "--session", session, "state"], timeout=25)
                last_state = st
                if "Empty DOM tree" not in st:
                    return st, last_body, last_url, None
        else:
            _, body, _ = web_send.run_cmd([ba, "--session", session, "eval", "document.body?.innerText || ''"], timeout=20)
            last_body = body
            wall = detect_oauth_wall(last_url, last_body)
            if wall:
                return "", last_body, last_url, wall
    return last_state, last_body, last_url, detect_oauth_wall(last_url, last_body)


def _probe_accounts_page(ba: str, session: str, *, expected_user: str = "", max_polls: int = 6) -> dict[str, Any]:
    obs_url = ""
    obs_title = ""
    body_len = 0
    txt = ""
    wall: str | None = None
    for _ in range(max_polls):
        time.sleep(1.5)
        snap = _eval_page_snapshot(ba, session, preview_limit=600)
        if not snap:
            continue
        obs_url = str(snap.get("url") or "")
        obs_title = str(snap.get("title") or "")
        body_len = int(snap.get("len") or 0)
        txt = str(snap.get("txt") or "")
        wall = detect_oauth_wall(obs_url, txt)
        if wall:
            return {
                "ok": False,
                "wall_reason": wall,
                "observed_url": obs_url,
                "title": obs_title,
                "body_len": body_len,
                "body_preview": txt[:200],
            }
        if body_len >= 80 and txt.strip().lower() != "error":
            user_matched = (not expected_user) or (expected_user in txt)
            sec_route = "/accounts/security/" in obs_url.lower() or "安全中心" in obs_title or "security" in obs_title.lower()
            if sec_route and user_matched and obs_url.startswith("https://accounts.feishu.cn/"):
                return {
                    "ok": True,
                    "wall_reason": None,
                    "observed_url": obs_url,
                    "title": obs_title,
                    "body_len": body_len,
                    "user_matched": user_matched,
                }
            if sec_route and not user_matched:
                return {
                    "ok": False,
                    "wall_reason": "user_mismatch",
                    "observed_url": obs_url,
                    "title": obs_title,
                    "body_len": body_len,
                    "user_matched": False,
                }
    return {
        "ok": False,
        "wall_reason": wall or ("error_shell" if txt.strip().lower() == "error" or body_len < 80 else "accounts_unverified"),
        "observed_url": obs_url,
        "title": obs_title,
        "body_len": body_len,
        "body_preview": txt[:200],
    }


def _probe_open_console(ba: str, session: str, *, max_polls: int = 6) -> dict[str, Any]:
    obs_url = ""
    obs_title = ""
    body_len = 0
    txt = ""
    wall: str | None = None
    for _ in range(max_polls):
        time.sleep(1.5)
        snap = _eval_page_snapshot(ba, session, preview_limit=600)
        if not snap:
            continue
        obs_url = str(snap.get("url") or "")
        obs_title = str(snap.get("title") or "")
        body_len = int(snap.get("len") or 0)
        txt = str(snap.get("txt") or "")
        wall = detect_oauth_wall(obs_url, txt)
        if wall:
            return {
                "ok": False,
                "wall_reason": wall,
                "observed_url": obs_url,
                "title": obs_title,
                "body_len": body_len,
                "body_preview": txt[:200],
            }
        low_txt = txt.lower()
        if (obs_url.startswith("https://open.feishu.cn/") and body_len >= 120
                and txt.strip().lower() != "error" and any(m in low_txt for m in OPEN_CONSOLE_MARKERS)):
            return {
                "ok": True,
                "wall_reason": None,
                "observed_url": obs_url,
                "title": obs_title,
                "body_len": body_len,
            }
    return {
        "ok": False,
        "wall_reason": wall or ("error_shell" if txt.strip().lower() == "error" or body_len < 120 else "open_console_unverified"),
        "observed_url": obs_url,
        "title": obs_title,
        "body_len": body_len,
        "body_preview": txt[:200],
    }


def check_auto_browser(
    browser_id: str | None = None,
    *,
    accounts_url: str = DEFAULT_ACCOUNTS_CHECK_URL,
    open_console_url: str = DEFAULT_OPEN_CONSOLE_URL,
    expected_user: str = "",
    check_open_console: bool = True,
) -> dict[str, Any]:
    """Verify standalone headless Link16 browser exists and has real rendered Feishu login state."""
    ba = web_send.browser_act_bin()
    binfo = _resolve_standalone_browser(ba, browser_id)
    if not binfo.get("ok"):
        return {
            "ok": False,
            "browser": binfo,
            "logged_in": False,
            "error": binfo.get("error"),
            "recovery_commands": list(HEADED_RECOVERY_COMMANDS),
        }

    session = f"link16-oauth-check-{int(time.time())}"
    opened = False
    try:
        opened, err = _open_or_navigate(ba, binfo["browser_id"], session, accounts_url, opened=False)
        if not opened:
            return {
                "ok": False,
                "browser": binfo,
                "logged_in": False,
                "error": err,
                "recovery_commands": list(HEADED_RECOVERY_COMMANDS),
            }
        acc_res = _probe_accounts_page(ba, session, expected_user=expected_user)
        open_res: dict[str, Any] | None = None
        if check_open_console:
            nav_ok, nav_err = _open_or_navigate(ba, binfo["browser_id"], session, open_console_url, opened=True)
            if nav_ok:
                open_res = _probe_open_console(ba, session)
            else:
                open_res = {"ok": False, "wall_reason": "navigate_failed", "error": nav_err}

        logged_in = bool(acc_res.get("ok") and (open_res.get("ok") if open_res is not None else True))
        wall_reason = acc_res.get("wall_reason") or (open_res.get("wall_reason") if open_res else None)
        out: dict[str, Any] = {
            "ok": logged_in,
            "browser": binfo,
            "logged_in": logged_in,
            "wall_reason": wall_reason,
            "accounts_probe": acc_res,
            "open_console_probe": open_res,
            "observed_url": acc_res.get("observed_url") or "",
            "title": acc_res.get("title") or "",
            "body_len": acc_res.get("body_len") or 0,
        }
        if not logged_in:
            out["recovery_commands"] = list(HEADED_RECOVERY_COMMANDS)
        return out
    finally:
        if opened:
            web_send.run_cmd([ba, "session", "close", session], timeout=20)


def recover_session(*, apply=False, index=1, expected_user=""):
    user = expected_user or resolve_default_user()
    check = check_auto_browser(expected_user=user)
    if check.get("logged_in") and user:
        return {"ok": True, "mode": "dedicated", "identity_verified": True}
    wall = check.get("wall_reason")
    if wall == "captcha_or_mfa":
        return {"ok": False, "blocked_by": wall}
    try:
        routes = browser_session.discover(DEFAULT_OPEN_CONSOLE_URL, launch=apply, index=index)
    except OSError:
        return {"ok": False, "error": "local_browser_unavailable"}
    return {**routes, "ok": False, "mode": "verify_local_identity", "blocked_by": wall or "unverified"}


def trusted_consent(url):
    try:
        parsed = urlsplit(url)
        return parsed.scheme == "https" and parsed.netloc in {"accounts.feishu.cn", "open.feishu.cn"}
    except ValueError:
        return False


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
    """Open/navigate to one OAuth URL, fail fast on login/CAPTCHA walls, verify identity, click Authorize."""
    if not trusted_consent(url):
        return opened, {"ok": False, "error": "untrusted consent origin"}
    ok_nav, err_nav = _open_or_navigate(ba, browser_id, session, url, opened)
    if not ok_nav:
        return opened, {"ok": False, "error": f"navigation failed: {err_nav}"}
    opened = True

    st_out, body_text, obs_url, wall_reason = _wait_for_consent(ba, session)
    if wall_reason:
        return opened, {
            "ok": False,
            "blocked_by": wall_reason,
            "error": f"Feishu verification required ({wall_reason})",
            "recovery_commands": [] if wall_reason == "captcha_or_mfa" else list(HEADED_RECOVERY_COMMANDS),
        }

    if not trusted_consent(obs_url):
        return opened, {"ok": False, "error": "untrusted consent redirect"}
    ok_id, id_reason = verify_consent_identity(
        body_text,
        expected_tenant=expected_tenant,
        expected_user=expected_user,
        expected_app=expected_app or bot,
    )
    if not ok_id:
        return opened, {
            "ok": False,
            "observed_url": obs_url,
            "error": f"identity check held: {id_reason}",
            "body_preview": body_text[:300],
        }

    clicked = False
    if id_reason != "already_authorized":
        btn = find_authorize_button(st_out)
        if not btn:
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

    res: dict[str, Any] = {"ok": True, "identity": id_reason, "clicked": clicked, "observed_url": obs_url}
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


def _load_managed_registry(state_path: Path = MANAGED_BROWSERS_STATE_PATH) -> dict[str, Any]:
    if not state_path.is_file():
        return {"browsers": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("browsers"), dict):
            return data
    except Exception:
        pass
    return {"browsers": {}}


def _save_managed_registry(data: dict[str, Any], state_path: Path = MANAGED_BROWSERS_STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(state_path)


def list_managed_browsers(
    *,
    ba_path: str | None = None,
    state_path: Path = MANAGED_BROWSERS_STATE_PATH,
) -> dict[str, Any]:
    """List standalone managed headless browsers and flag popup-prone legacy chrome-direct profiles."""
    ba = ba_path or web_send.browser_act_bin()
    listed = web_send.list_browser_act_browsers(ba)
    if not listed.get("ok"):
        return {"ok": False, "error": listed.get("error")}
    reg = _load_managed_registry(state_path).get("browsers") or {}
    standalone_rows: list[dict[str, Any]] = []
    for item in listed["managed_standalone"]:
        meta = reg.get(item["name"]) or {}
        standalone_rows.append({
            **item,
            "popup_risk": False,
            "role": meta.get("purpose") or ("Link16 Feishu OAuth & Web Workbench" if item["name"] == web_send.PREFERRED_AUTO_BROWSER_NAME else ""),
            "probe_url": meta.get("probe_url") or (DEFAULT_ACCOUNTS_CHECK_URL if item["name"] == web_send.PREFERRED_AUTO_BROWSER_NAME else ""),
            "registered": item["name"] in reg or item["name"] == web_send.PREFERRED_AUTO_BROWSER_NAME,
        })
    legacy_rows: list[dict[str, Any]] = []
    for item in listed["legacy_chrome_direct"]:
        legacy_rows.append({
            **item,
            "popup_risk": True,
            "recommended_action": "do not use by default; migrate to a standalone type=chrome managed browser",
        })
    return {
        "ok": True,
        "managed_standalone": standalone_rows,
        "legacy_chrome_direct": legacy_rows,
        "managed_count": len(standalone_rows),
        "legacy_chrome_direct_count": len(legacy_rows),
        "registry_path": str(state_path),
    }


def register_managed_browser(
    *,
    name: str,
    purpose: str,
    probe_url: str = "",
    apply: bool = False,
    ba_path: str | None = None,
    state_path: Path = MANAGED_BROWSERS_STATE_PATH,
) -> dict[str, Any]:
    """Register or create a standalone type=chrome managed browser in browser-act and local registry."""
    clean_name = (name or "").strip()
    if not clean_name:
        return {"ok": False, "error": "browser --name is required"}
    if "chrome-direct" in clean_name.lower():
        return {"ok": False, "error": "refusing chrome-direct naming; managed browsers must use standalone type=chrome"}
    ba = ba_path or web_send.browser_act_bin()
    listed = web_send.list_browser_act_browsers(ba)
    if not listed.get("ok"):
        return {"ok": False, "error": listed.get("error")}
    existing = next((b for b in listed["managed_standalone"] if b["name"] == clean_name), None)
    if not apply:
        return {
            "ok": True,
            "mode": "DRY_RUN",
            "name": clean_name,
            "purpose": purpose,
            "probe_url": probe_url,
            "already_exists": existing is not None,
            "browser": existing,
            "would_create": existing is None,
        }
    created = False
    browser_obj = existing
    if browser_obj is None:
        rc_c, c_out, c_err = web_send.run_cmd(
            [ba, "browser", "create", "--type", "chrome", "--name", clean_name, "--desc", purpose or f"Managed headless browser {clean_name}"],
            timeout=30,
        )
        if rc_c != 0:
            return {"ok": False, "mode": "APPLY", "error": f"browser create failed: {(c_err or c_out)[:300]}"}
        listed2 = web_send.list_browser_act_browsers(ba)
        browser_obj = next((b for b in (listed2.get("managed_standalone") or []) if b["name"] == clean_name), None)
        if browser_obj is None:
            return {"ok": False, "mode": "APPLY", "error": "created browser not discovered in browser-act list"}
        created = True
    reg = _load_managed_registry(state_path)
    reg.setdefault("browsers", {})[clean_name] = {
        "browser_id": browser_obj["browser_id"],
        "type": "chrome",
        "purpose": purpose,
        "probe_url": probe_url,
        "updated_at": int(time.time()),
    }
    _save_managed_registry(reg, state_path)
    return {
        "ok": True,
        "mode": "APPLY",
        "created": created,
        "browser": browser_obj,
        "purpose": purpose,
        "probe_url": probe_url,
        "registry_path": str(state_path),
    }


def setup_auto_browser(
    *,
    apply: bool = False,
    import_profile: str | None = None,
    headed_login: bool = False,
    finish_login: bool = False,
    browser_name: str = "link16-feishu-auto",
    login_url: str = "https://open.feishu.cn/app",
) -> dict[str, Any]:
    """Inspect or initialize the dedicated persistent headless browser for new machines/users."""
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

    binfo = web_send.discover_chrome_direct_browser(ba, allow_chrome_direct=False, preferred_name=browser_name)
    dedicated_exists = bool(
        binfo.get("ok")
        and binfo.get("type") == "chrome"
        and browser_name.lower() in str(binfo.get("name") or "").lower()
    )

    rc_p, prof_out, _ = web_send.run_cmd([ba, "browser", "list-profiles"], timeout=25)
    profiles_raw = re.findall(r"^\s*(local_profile_[\w-]+)\s", prof_out, re.M) if rc_p == 0 else []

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
            "check": chk,
            "available_profiles": profiles_raw,
            "recommended_next_steps": {
                "existing_session": list(HEADED_RECOVERY_COMMANDS),
                "path_a_headed_first_login": [
                    "python feishu/feishu_oauth_auto.py setup --apply --headed-login",
                    "python feishu/feishu_oauth_auto.py setup --finish-login",
                ],
                "path_b_import_existing_profile": [
                    "python feishu/feishu_oauth_auto.py setup --apply --import-profile <PROFILE_ID>",
                ],
            },
        }

    browser_id = binfo["browser_id"] if dedicated_exists else ""
    created = False
    if not browser_id:
        rc_c, c_out, c_err = web_send.run_cmd(
            [ba, "browser", "create", "--type", "chrome", "--name", browser_name, "--desc", "Link16 专属无头持久化飞书浏览器"],
            timeout=30,
        )
        if rc_c != 0:
            return {"ok": False, "mode": "APPLY", "error": f"browser create failed: {(c_err or c_out)[:300]}"}
        binfo2 = web_send.discover_chrome_direct_browser(ba, allow_chrome_direct=False, preferred_name=browser_name)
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
    binfo = _resolve_standalone_browser(ba, browser_id)
    if not binfo.get("ok"):
        return {"ok": False, "mode": "APPLY", "error": binfo.get("error")}

    session = f"link16-fleet-oauth-{int(time.time())}"
    opened = False
    results: list[dict[str, Any]] = []
    stopped_by_wall: str | None = None
    try:
        for row in plan_rows:
            bot = row["bot"]
            miss = row["missing"]
            if not miss:
                results.append({**row, "ok": True, "skipped": "already_complete", "have_after": row["have_before"], "remaining_missing": []})
                continue
            if stopped_by_wall:
                results.append({**row, "ok": False, "skipped": f"halted_by_{stopped_by_wall}"})
                continue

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
                    expected_app=None,
                    bot=bot,
                    device_code=flow["device_code"],
                )
                chunk_logs.append({"chunk": ci, "requested": len(chunk), **step_res})
                if not step_res.get("ok"):
                    bot_ok = False
                    if step_res.get("blocked_by"):
                        stopped_by_wall = str(step_res["blocked_by"])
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

    out: dict[str, Any] = {
        "ok": all(r.get("ok") or r.get("partial_ok") for r in results),
        "full_parity": all(r.get("ok") for r in results),
        "mode": "APPLY",
        "browser": binfo,
        "target_scope_count": len(allowed_target),
        "blocked_level4": blocked_l4,
        "bots": results,
    }
    if stopped_by_wall:
        out["blocked_by"] = stopped_by_wall
        out["recovery_commands"] = list(HEADED_RECOVERY_COMMANDS)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    recovery = sub.add_parser("recover", help="Check Feishu first and locate a local console for identity verification")
    recovery.add_argument("--apply", action="store_true")
    recovery.add_argument("--index", type=int, default=1)
    recovery.add_argument("--expected-user", default="")
    p_setup = sub.add_parser("setup", help="Inspect or initialize link16-feishu-auto headless browser for a new machine/user")
    p_setup.add_argument("--apply", action="store_true", help="Create link16-feishu-auto and execute chosen login/import path")
    p_setup.add_argument("--import-profile", help="One-time import from an existing browser profile ID (from browser-act browser list-profiles)")
    p_setup.add_argument("--headed-login", action="store_true", help="Open link16-feishu-auto once with --headed so the new user logs into Feishu directly")
    p_setup.add_argument("--finish-login", action="store_true", help="Close link16-init-login headed session and verify headless Feishu login state")
    p_setup.add_argument("--login-url", default="https://open.feishu.cn/app")

    p_chk = sub.add_parser("check", help="Check dedicated headless browser and verified Feishu login state")
    p_chk.add_argument("--browser-id")
    p_chk.add_argument("--expected-user", default="", help="Optional expected Feishu user name on accounts.feishu.cn")
    p_chk.add_argument("--skip-open-console", action="store_true", help="Only probe accounts.feishu.cn without checking open.feishu.cn/app")

    p_br = sub.add_parser("browsers", help="Audit or register standalone managed headless browsers (banning silent chrome-direct)")
    p_br.add_argument("--register", action="store_true", help="Register or create a standalone type=chrome browser")
    p_br.add_argument("--name", default="", help="Standalone browser name for --register")
    p_br.add_argument("--purpose", default="", help="Short purpose description for --register")
    p_br.add_argument("--probe-url", default="", help="Optional health-probe URL for --register")
    p_br.add_argument("--apply", action="store_true", help="Execute browser creation and registry write (default is dry-run)")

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

    if args.cmd == "recover":
        res = recover_session(apply=args.apply, index=args.index, expected_user=args.expected_user)
    elif args.cmd == "setup":
        res = setup_auto_browser(
            apply=bool(args.apply),
            import_profile=args.import_profile,
            headed_login=bool(args.headed_login),
            finish_login=bool(args.finish_login),
            login_url=args.login_url,
        )
    elif args.cmd == "check":
        exp_u = args.expected_user or resolve_default_user()
        res = check_auto_browser(
            browser_id=args.browser_id,
            expected_user=exp_u,
            check_open_console=not bool(args.skip_open_console),
        )
    elif args.cmd == "browsers":
        if args.register:
            res = register_managed_browser(
                name=args.name,
                purpose=args.purpose,
                probe_url=args.probe_url,
                apply=bool(args.apply),
            )
        else:
            res = list_managed_browsers()
    elif args.cmd == "approve-url":
        ba = web_send.browser_act_bin()
        binfo = _resolve_standalone_browser(ba, args.browser_id)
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
