#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Link16 Fleet Official OAuth refresh_token Silent Keepalive & Proactive Health Patrol CLI.

Rotates alive Feishu user OAuth refresh_tokens before the 7-day sliding window expires
using the official read-only ``/open-apis/authen/v1/user_info`` endpoint (``--as user``),
paired with optional ``link16-feishu-auto`` headless browser health verification and a
single cooldown-deduplicated owner Card 2.0 alert when manual re-login is needed.

Zero browser popups, zero cookie exports, zero cross-bot token copying, and zero bypass
of ``force_login=true`` / CAPTCHA / MFA walls.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

FEISHU_DIR = Path(__file__).resolve().parent
REPO_ROOT = FEISHU_DIR.parent
sys.path.insert(0, str(FEISHU_DIR))
import bridge_scope_audit as audit
import feishu_oauth_auto as oauth_auto
import send_as_user_web as web_send

DEFAULT_STATUS_PATH = FEISHU_DIR / "_state" / "proactive" / "oauth_keepalive_status.json"
DEFAULT_ALERT_STATE_PATH = FEISHU_DIR / "_state" / "proactive" / "oauth_keepalive_alert_state.json"
DEFAULT_TASK_NAME = "Link16-OAuth-Keepalive"
DEFAULT_REFRESH_WITHIN_HOURS = 120.0
DEFAULT_ALERT_COOLDOWN_HOURS = 24.0
OFFICIAL_REFRESH_ENDPOINT = "/open-apis/authen/v1/user_info"


def parse_iso_datetime(raw: str | None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _hours_until(dt: datetime | None, now: datetime) -> float | None:
    if dt is None:
        return None
    return round((dt - now).total_seconds() / 3600.0, 2)


def classify_user_identity(
    user_info: dict[str, Any],
    *,
    now: datetime | None = None,
    refresh_within_hours: float = DEFAULT_REFRESH_WITHIN_HOURS,
) -> dict[str, Any]:
    ref_now = now or datetime.now(timezone.utc)
    status = str(user_info.get("status") or "unknown")
    available = user_info.get("available")
    raw_scope = user_info.get("scope") or ""
    scopes = sorted(set(raw_scope.split())) if isinstance(raw_scope, str) else sorted(set(raw_scope))
    exp_dt = parse_iso_datetime(user_info.get("expiresAt"))
    ref_dt = parse_iso_datetime(user_info.get("refreshExpiresAt"))
    access_hours = _hours_until(exp_dt, ref_now)
    refresh_hours = _hours_until(ref_dt, ref_now)

    if status == "missing" or (available is False and status != "needs_refresh"):
        classification = "expired"
    elif refresh_hours is not None and refresh_hours <= 0:
        classification = "expired"
    elif status == "needs_refresh":
        classification = "refreshable"
    elif status == "ready":
        if refresh_hours is not None and refresh_hours <= refresh_within_hours:
            classification = "refreshable"
        else:
            classification = "healthy"
    else:
        classification = "error"

    return {
        "status": status,
        "available": bool(available),
        "classification": classification,
        "user_name": str(user_info.get("userName") or user_info.get("name") or ""),
        "open_id": str(user_info.get("openId") or ""),
        "scope_count": len(scopes),
        "has_offline_access": "offline_access" in scopes,
        "expires_at": str(user_info.get("expiresAt") or ""),
        "refresh_expires_at": str(user_info.get("refreshExpiresAt") or ""),
        "granted_at": str(user_info.get("grantedAt") or ""),
        "access_remaining_hours": access_hours,
        "refresh_remaining_hours": refresh_hours,
        "message": str(user_info.get("message") or ""),
    }


def inspect_bot_oauth(
    bot: str,
    *,
    now: datetime | None = None,
    refresh_within_hours: float = DEFAULT_REFRESH_WITHIN_HOURS,
) -> dict[str, Any]:
    rc, out, err = web_send.run_cmd([web_send.lark_bin(), "--profile", bot, "auth", "status", "--json"], timeout=25)
    if rc != 0:
        return {
            "bot": bot,
            "ok": False,
            "status": "error",
            "classification": "error",
            "error": (err or out or f"rc={rc}").strip()[:240],
        }
    try:
        payload = json.loads(out)
    except Exception as exc:
        return {
            "bot": bot,
            "ok": False,
            "status": "error",
            "classification": "error",
            "error": f"invalid auth status json: {exc}",
        }
    user_info = (payload.get("identities") or {}).get("user") or {}
    row = classify_user_identity(user_info, now=now, refresh_within_hours=refresh_within_hours)
    return {
        "bot": bot,
        "app_id": str(payload.get("appId") or ""),
        "ok": row["classification"] in ("healthy", "refreshable"),
        **row,
    }


def refresh_bot_oauth(
    bot: str,
    *,
    refresh_within_hours: float = DEFAULT_REFRESH_WITHIN_HOURS,
    now: datetime | None = None,
) -> dict[str, Any]:
    before = inspect_bot_oauth(bot, now=now, refresh_within_hours=refresh_within_hours)
    rc, out, err = web_send.run_cmd(
        [web_send.lark_bin(), "--profile", bot, "api", "GET", OFFICIAL_REFRESH_ENDPOINT, "--as", "user"],
        timeout=25,
    )
    api_ok = False
    api_error = ""
    if rc == 0:
        try:
            body = json.loads(out)
            api_ok = bool(body.get("ok") or body.get("code") == 0)
            if not api_ok:
                api_error = str(body.get("error") or body.get("msg") or out)[:240]
        except Exception:
            api_ok = True
    else:
        api_error = (err or out or f"rc={rc}").strip()[:240]

    after = inspect_bot_oauth(bot, now=now, refresh_within_hours=refresh_within_hours)
    ref_before = parse_iso_datetime(before.get("refresh_expires_at"))
    ref_after = parse_iso_datetime(after.get("refresh_expires_at"))
    extended_hours = None
    if ref_before and ref_after:
        extended_hours = round((ref_after - ref_before).total_seconds() / 3600.0, 2)

    verified = bool(api_ok and after.get("status") == "ready" and after.get("classification") in ("healthy", "refreshable"))
    return {
        "bot": bot,
        "ok": verified,
        "api_rc": rc,
        "api_ok": api_ok,
        "api_error": api_error,
        "status_before": before.get("status"),
        "status_after": after.get("status"),
        "refresh_expires_before": before.get("refresh_expires_at"),
        "refresh_expires_after": after.get("refresh_expires_at"),
        "extended_hours": extended_hours,
        "refresh_remaining_hours_after": after.get("refresh_remaining_hours"),
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def compute_alert_fingerprint(report: dict[str, Any]) -> str:
    expired = sorted(report.get("expired_bots") or [])
    failed = sorted(report.get("failed_refresh_bots") or [])
    browser = report.get("browser_check") or {}
    browser_flag = None
    browser_wall = ""
    if browser:
        browser_flag = bool(browser.get("logged_in"))
        browser_wall = str(browser.get("wall_reason") or browser.get("error") or "")
    payload = json.dumps(
        {
            "expired": expired,
            "failed": failed,
            "browser_logged_in": browser_flag,
            "browser_wall": browser_wall,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_merged_alert_text(report: dict[str, Any]) -> str:
    expired = list(report.get("expired_bots") or [])
    failed = list(report.get("failed_refresh_bots") or [])
    refreshed = list(report.get("refreshed_bots") or [])
    healthy = list(report.get("healthy_bots") or [])
    browser = report.get("browser_check")
    browser_unhealthy = isinstance(browser, dict) and not bool(browser.get("logged_in"))
    if not expired and not failed and not browser_unhealthy:
        return ""

    lines: list[str] = [
        "**Link16 OAuth 保活与无头浏览器健康巡检汇总**",
        "",
        f"- **保活摘要**：正常在线 **{len(healthy) + len(refreshed)}** 只（本轮静默续期 {len(refreshed)} 只），需重新授权 **{len(expired)}** 只，续期失败 **{len(failed)}** 只。",
    ]
    if expired:
        lines.append(f"- **已过期需续期 bot**：{', '.join(expired)}")
    if failed:
        lines.append(f"- **静默续期失败 bot**：{', '.join(failed)}")
    if browser_unhealthy:
        reason = browser.get("wall_reason") or browser.get("error") or "login_unverified"
        lines.append(f"- **无头授权浏览器 `link16-feishu-auto`**：登录态异常（`{reason}`），建议先重登一次恢复全机自动续签。")
    elif isinstance(browser, dict) and browser.get("logged_in"):
        lines.append("- **无头授权浏览器 `link16-feishu-auto`**：账号安全中心与开发者后台登录态正常。")

    lines.extend([
        "",
        "**一次性恢复命令（合并处理，无需逐只点击）**",
    ])
    if browser_unhealthy:
        lines.extend([
            "1. 在独立窗口登录一次飞书：`python feishu/feishu_oauth_auto.py setup --apply --headed-login`",
            "2. 登录完成后固化验证：`python feishu/feishu_oauth_auto.py setup --finish-login`",
        ])
        if expired or failed:
            lines.append("3. 批量恢复全机过期 bot：`python feishu/feishu_oauth_auto.py sync-scopes --all-roster --apply`")
    elif expired or failed:
        lines.extend([
            "1. 预览缺失权限并确认：`python feishu/feishu_oauth_auto.py sync-scopes --all-roster`",
            "2. 若 `accounts.feishu.cn` 触发 `force_login=true`，先重登一次独立浏览器：`python feishu/feishu_oauth_auto.py setup --apply --headed-login` → `--finish-login` 后再执行 `--apply`。",
        ])
    return "\n".join(lines)


def evaluate_alert_gate(
    report: dict[str, Any],
    *,
    alert_state_path: Path = DEFAULT_ALERT_STATE_PATH,
    cooldown_hours: float = DEFAULT_ALERT_COOLDOWN_HOURS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    text = build_merged_alert_text(report)
    if not text:
        return {"needed": False, "suppressed": False, "fingerprint": "", "text": ""}
    fp = compute_alert_fingerprint(report)
    cur_ts = time.time() if now_ts is None else now_ts
    prev = _read_json_safe(alert_state_path)
    last_fp = str(prev.get("fingerprint") or "")
    last_ts = float(prev.get("sent_at") or 0.0)
    elapsed_hours = (cur_ts - last_ts) / 3600.0 if last_ts > 0 else None
    if last_fp == fp and elapsed_hours is not None and elapsed_hours < cooldown_hours:
        return {
            "needed": True,
            "suppressed": True,
            "fingerprint": fp,
            "elapsed_hours": round(elapsed_hours, 2),
            "cooldown_hours": cooldown_hours,
            "text": text,
        }
    return {
        "needed": True,
        "suppressed": False,
        "fingerprint": fp,
        "text": text,
    }


def _send_owner_alert(notify_bot: str, text: str) -> dict[str, Any]:
    import owner_card_guard
    import send_feishu_msg

    app_id, app_secret = send_feishu_msg._bot_creds(notify_bot)
    target = send_feishu_msg._owner_target(notify_bot)
    if not target:
        return {"ok": False, "error": f"owner target not found for bot {notify_bot}"}
    return owner_card_guard.send_owner_card(
        app_id,
        app_secret,
        target,
        text,
        bot_name=notify_bot,
        enforce_text_lint=True,
        dry_run=False,
    )


def run_keepalive(
    *,
    bots: list[str] | None = None,
    apply: bool = False,
    force_all: bool = False,
    refresh_within_hours: float = DEFAULT_REFRESH_WITHIN_HOURS,
    check_browser: bool = False,
    notify_bot: str = "",
    alert_cooldown_hours: float = DEFAULT_ALERT_COOLDOWN_HOURS,
    status_path: Path = DEFAULT_STATUS_PATH,
    alert_state_path: Path = DEFAULT_ALERT_STATE_PATH,
    now: datetime | None = None,
    alert_sender=None,
) -> dict[str, Any]:
    target_bots = list(bots) if bots else [name for name, _, _ in audit.roster_bots()]
    rows: list[dict[str, Any]] = []
    healthy_bots: list[str] = []
    refreshable_bots: list[str] = []
    expired_bots: list[str] = []
    error_bots: list[str] = []

    for bot in target_bots:
        row = inspect_bot_oauth(bot, now=now, refresh_within_hours=refresh_within_hours)
        rows.append(row)
        cls = row.get("classification")
        if cls == "healthy":
            healthy_bots.append(bot)
        elif cls == "refreshable":
            refreshable_bots.append(bot)
        elif cls == "expired":
            expired_bots.append(bot)
        else:
            error_bots.append(bot)

    to_refresh = list(refreshable_bots)
    if force_all:
        to_refresh.extend(b for b in healthy_bots if b not in to_refresh)

    refreshed_bots: list[str] = []
    failed_refresh_bots: list[str] = []
    refresh_results: list[dict[str, Any]] = []

    if apply:
        for bot in to_refresh:
            res = refresh_bot_oauth(bot, refresh_within_hours=refresh_within_hours, now=now)
            refresh_results.append(res)
            if res.get("ok"):
                refreshed_bots.append(bot)
                if bot in refreshable_bots:
                    refreshable_bots.remove(bot)
            else:
                failed_refresh_bots.append(bot)

    browser_check: dict[str, Any] | None = None
    if check_browser:
        exp_user = next((r.get("user_name") for r in rows if r.get("user_name")), "")
        browser_check = oauth_auto.check_auto_browser(expected_user=str(exp_user or ""))

    report: dict[str, Any] = {
        "ok": len(failed_refresh_bots) == 0 and len(error_bots) == 0,
        "mode": "APPLY" if apply else "DRY_RUN",
        "checked_at": (now or datetime.now(timezone.utc)).isoformat(),
        "refresh_within_hours": refresh_within_hours,
        "total_bots": len(target_bots),
        "healthy_bots": healthy_bots,
        "refreshable_bots": refreshable_bots,
        "planned_refresh_bots": to_refresh,
        "refreshed_bots": refreshed_bots,
        "failed_refresh_bots": failed_refresh_bots,
        "expired_bots": expired_bots,
        "error_bots": error_bots,
        "bots": rows,
        "refresh_results": refresh_results,
        "browser_check": browser_check,
    }

    gate = evaluate_alert_gate(
        report,
        alert_state_path=alert_state_path,
        cooldown_hours=alert_cooldown_hours,
    )
    alert_info: dict[str, Any] = {
        "needed": gate["needed"],
        "suppressed": gate["suppressed"],
        "sent": False,
        "fingerprint": gate["fingerprint"],
    }
    if gate["needed"] and not apply:
        alert_info["preview"] = gate["text"]
    elif gate["needed"] and apply and notify_bot and not gate["suppressed"]:
        sender = alert_sender or _send_owner_alert
        send_res = sender(notify_bot, gate["text"])
        alert_info["sent"] = bool(send_res.get("ok"))
        alert_info["notify_bot"] = notify_bot
        alert_info["send_result"] = {k: v for k, v in send_res.items() if k != "payloads"}
        if alert_info["sent"]:
            _atomic_write_json(
                alert_state_path,
                {
                    "fingerprint": gate["fingerprint"],
                    "sent_at": time.time(),
                    "notify_bot": notify_bot,
                    "expired_bots": expired_bots,
                },
            )

    report["alert"] = alert_info
    if apply:
        _atomic_write_json(status_path, report)
        report["status_path"] = str(status_path)
    return report


def _resolve_pythonw() -> str:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    if candidate.is_file():
        return str(candidate)
    return str(exe)


def _run_ps(script: str, env_extra: dict[str, str]) -> tuple[int, str, str]:
    env = os.environ.copy()
    env.update(env_extra)
    p = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=env,
    )
    return p.returncode, p.stdout, p.stderr


def install_keepalive_task(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    daily_at: str = "09:30",
    notify_bot: str = "",
    apply: bool = False,
    unregister: bool = False,
) -> dict[str, Any]:
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", daily_at):
        return {"ok": False, "error": f"invalid --daily-at time {daily_at!r}; expected HH:MM (00:00..23:59)"}
    pythonw = _resolve_pythonw()
    script_path = str(FEISHU_DIR / "feishu_oauth_keepalive.py")
    arg_parts = [f'"{script_path}"', "run", "--apply", "--check-browser"]
    if notify_bot:
        arg_parts.extend(["--notify-bot", notify_bot])
    arguments = " ".join(arg_parts)
    plan = {
        "task_name": task_name,
        "daily_at": daily_at,
        "execute": pythonw,
        "arguments": arguments,
        "working_directory": str(REPO_ROOT),
        "notify_bot": notify_bot,
        "unregister": unregister,
    }
    if not apply:
        return {"ok": True, "mode": "DRY_RUN", **plan}

    if unregister:
        rc, out, err = _run_ps(
            "if (Get-ScheduledTask -TaskName $env:L16_TASK -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $env:L16_TASK -Confirm:$false }",
            {"L16_TASK": task_name},
        )
        return {"ok": rc == 0, "mode": "UNREGISTER", **plan, "error": (err or out).strip()[:240] if rc != 0 else ""}

    reg_script = r'''
$ErrorActionPreference = 'Stop'
$userId = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute $env:L16_EXEC -Argument $env:L16_ARGS -WorkingDirectory $env:L16_WORKDIR
$trigger = New-ScheduledTaskTrigger -Daily -At $env:L16_AT
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $env:L16_TASK -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description "Link16 official OAuth refresh_token silent keepalive and headless browser health patrol" -Force | Out-Null
$t = Get-ScheduledTask -TaskName $env:L16_TASK
@{ exists = $true; state = [string]$t.State; execute = $t.Actions[0].Execute; arguments = $t.Actions[0].Arguments } | ConvertTo-Json -Compress
'''
    rc, out, err = _run_ps(
        reg_script,
        {
            "L16_TASK": task_name,
            "L16_EXEC": pythonw,
            "L16_ARGS": arguments,
            "L16_WORKDIR": str(REPO_ROOT),
            "L16_AT": daily_at,
        },
    )
    if rc != 0:
        return {"ok": False, "mode": "APPLY", **plan, "error": (err or out).strip()[:300]}
    try:
        readback = json.loads(out.strip().splitlines()[-1])
    except Exception:
        readback = {"raw": out.strip()[:240]}
    return {"ok": bool(readback.get("exists")), "mode": "APPLY", **plan, "readback": readback}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Read-only fleet OAuth token status and refresh_token remaining hours")
    p_st.add_argument("--bot", action="append", help="Target bot name (repeatable; defaults to all local roster bots)")
    p_st.add_argument("--refresh-within-hours", type=float, default=DEFAULT_REFRESH_WITHIN_HOURS)

    p_run = sub.add_parser("run", help="Silent keepalive refresh for alive bots + optional headless browser health patrol")
    p_run.add_argument("--bot", action="append", help="Target bot name (repeatable; defaults to all local roster bots)")
    p_run.add_argument("--apply", action="store_true", help="Execute official user_info refresh calls and optional merged alert")
    p_run.add_argument("--force-all", action="store_true", help="Refresh all alive bots regardless of remaining hours")
    p_run.add_argument("--refresh-within-hours", type=float, default=DEFAULT_REFRESH_WITHIN_HOURS)
    p_run.add_argument("--check-browser", action="store_true", help="Also verify link16-feishu-auto headless browser login health")
    p_run.add_argument("--notify-bot", default="", help="Optional bot used to send one merged owner Card 2.0 alert if action is needed")
    p_run.add_argument("--alert-cooldown-hours", type=float, default=DEFAULT_ALERT_COOLDOWN_HOURS)
    p_run.add_argument("--out", help="Optional JSON receipt output path")

    p_inst = sub.add_parser("install-task", help="Preview, install, or unregister daily Link16-OAuth-Keepalive Windows Scheduled Task")
    p_inst.add_argument("--task-name", default=DEFAULT_TASK_NAME)
    p_inst.add_argument("--daily-at", default="09:30")
    p_inst.add_argument("--notify-bot", default="", help="Optional bot for merged owner alert when expired bots or browser walls occur")
    p_inst.add_argument("--apply", action="store_true", help="Register (or unregister) the scheduled task")
    p_inst.add_argument("--unregister", action="store_true", help="Remove the scheduled task instead of registering it")

    args = parser.parse_args()
    if args.cmd == "status":
        res = run_keepalive(
            bots=args.bot,
            apply=False,
            refresh_within_hours=args.refresh_within_hours,
            check_browser=False,
        )
    elif args.cmd == "run":
        res = run_keepalive(
            bots=args.bot,
            apply=bool(args.apply),
            force_all=bool(args.force_all),
            refresh_within_hours=args.refresh_within_hours,
            check_browser=bool(args.check_browser),
            notify_bot=args.notify_bot,
            alert_cooldown_hours=args.alert_cooldown_hours,
        )
        if args.out:
            outp = Path(args.out).resolve()
            _atomic_write_json(outp, res)
    elif args.cmd == "install-task":
        res = install_keepalive_task(
            task_name=args.task_name,
            daily_at=args.daily_at,
            notify_bot=args.notify_bot,
            apply=bool(args.apply),
            unregister=bool(args.unregister),
        )
    else:
        res = {"ok": False, "error": f"unknown cmd {args.cmd}"}

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
