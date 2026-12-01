#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Send or reply to a Feishu message as the owner via logged-in Chrome Web Messenger.

Why this tool exists:
  Feishu OpenAPI ``im:message.send_as_user`` is enterprise Level 4 (requires IT
  admin approval). When the owner has already logged into Feishu Web Messenger
  in a local authorized ``chrome-direct`` browser (managed by ``browser-act``),
  this CLI provides a deterministic, safety-gated send path followed by
  mandatory OpenAPI readback verification via ``lark-cli``.

Safety contract (hard gates):
  1. Default mode is ``--dry-run`` (zero browser automation, zero outbound send).
     Passing ``--send`` is required to transmit a real message.
  2. Never send business messages to colleagues or groups without explicit owner
     confirmation for the exact target and draft text.
  3. Before typing or pressing Enter, the script inspects the active right-pane
     chat header and verifies it matches ``--target-name`` AND ``--target-type``
     (DM refuses group headers; group refuses DM headers).
  4. The ``browser-act`` session is always closed in ``finally:``.
  5. When ``--chat-id`` is supplied, the script reads back the latest messages
     via ``lark-cli --profile <bot> im +chat-messages-list --as user`` to prove
     delivery and return the real ``message_id`` and ``message_app_link``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


FEISHU_WEB_MESSENGER_URL = os.environ.get("LINK16_FEISHU_WEB_MESSENGER_URL") or "https://www.feishu.cn/next/messenger/"


def browser_act_bin() -> str:
    candidate = Path.home() / ".local" / "bin" / "browser-act.exe"
    if candidate.exists():
        return str(candidate)
    found = shutil.which("browser-act")
    if found:
        return found
    return str(candidate)


def lark_bin() -> str:
    return shutil.which("lark-cli") or "lark-cli"


def run_cmd(args: list[str], *, timeout: int = 60, stdin_text: str | None = None) -> tuple[int, str, str]:
    p = subprocess.run(
        args,
        input=stdin_text,
        stdin=None if stdin_text is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return p.returncode, p.stdout, p.stderr


PREFERRED_AUTO_BROWSER_NAME = "link16-feishu-auto"


def discover_chrome_direct_browser(ba_path: str | None = None) -> dict[str, Any]:
    """Find the best authorized local Feishu browser from ``browser-act browser list``.

    Priority:
      1. Dedicated headless persistent ``type=chrome`` browser named
         ``link16-feishu-auto`` (zero popups, never occupies desktop Chrome).
      2. Fallback to ``type=chrome-direct`` on machines that have not created
         ``link16-feishu-auto`` yet.
    """
    ba = ba_path or browser_act_bin()
    if not Path(ba).exists() and shutil.which(ba) is None:
        return {"ok": False, "error": f"browser-act binary not found: {ba}"}
    rc, out, err = run_cmd([ba, "browser", "list"], timeout=25)
    if rc != 0:
        return {"ok": False, "error": (err or out or f"rc={rc}").strip()}
    preferred: dict[str, Any] | None = None
    fallback: dict[str, Any] | None = None
    for line in out.splitlines():
        m = re.match(r'^id=(\S+)\s+name="([^"]*)"\s+type=(\S+)\s+state=(\S+)', line.strip())
        if not m:
            continue
        item = {
            "ok": True,
            "browser_id": m.group(1),
            "name": m.group(2),
            "type": m.group(3),
            "state": m.group(4),
        }
        if item["name"] == PREFERRED_AUTO_BROWSER_NAME and item["type"] == "chrome":
            preferred = item
            break
        if item["type"] == "chrome-direct" and fallback is None:
            fallback = item
    if preferred:
        return preferred
    if fallback:
        return fallback
    return {"ok": False, "error": "no link16-feishu-auto or chrome-direct browser configured in browser-act"}


def header_matches_target(headers: list[dict[str, Any]], *, target_name: str, target_type: str) -> tuple[bool, str]:
    """Deterministic safety gate verifying the right-pane chat header matches target."""
    if not headers:
        return False, "no active right-pane chat header observed"
    needle = target_name.strip().lower()
    if not needle:
        return False, "empty target_name"

    for h in headers:
        text = str(h.get("t") or "").strip()
        first_line = text.splitlines()[0].strip() if text else ""
        low_first = first_line.lower()
        has_count = bool(re.search(r"\(\d+\)", first_line))
        if target_type == "dm":
            # For DM, match either Chinese/English name token and refuse group indicators.
            if low_first == needle or low_first in [tok for tok in re.split(r"[()（）]+", needle) if tok]:
                if has_count:
                    continue
                if "群" in first_line and "群" not in target_name:
                    continue
                return True, first_line
        else:
            if needle == re.sub(r"\s*\(\d+\)$", "", low_first).strip():
                return True, first_line
    return False, f"no header matched target_name={target_name!r} target_type={target_type!r}: {[h.get('t','')[:40] for h in headers[:3]]}"


def parse_readback_match(raw_json: str, expected_text: str, *, owner: str, chat: str, after: int) -> dict[str, Any]:
    """Parse ``lark-cli im +chat-messages-list`` output and locate the sent message."""
    try:
        payload = json.loads(raw_json)
    except Exception as exc:
        return {"verified": False, "error": f"invalid readback json: {exc}"}
    from proactive_message_review import verify
    matches = []
    for msg in (payload.get("data") or {}).get("messages", []) if payload.get("ok") is True else []:
        if not str(msg.get("message_position")).isdecimal() or int(msg["message_position"]) <= after:
            continue
        try:
            mid = msg["message_id"]
            if not mid:
                continue
            verify(msg, mid=mid, owner=owner, chat=chat, kind="text", content=expected_text)
        except (KeyError, ValueError):
            continue
        sender = msg["sender"]
        matches.append({
                "verified": True,
                "message_id": msg.get("message_id") or "",
                "message_position": msg.get("message_position") or "",
                "message_app_link": msg.get("message_app_link") or "",
                "create_time": msg.get("create_time") or "",
                "sender_name": sender.get("name") or "",
                "sender_id": sender.get("id") or "",
                "sender_type": sender.get("sender_type") or "",
                "is_agent": bool(sender.get("is_agent")),
        })
    if len(matches) == 1:
        return matches[0]
    return {"verified": False, "error": "no unique new message matched the owner, chat and complete text"}


def send_via_feishu_web(
    *,
    target_name: str,
    target_type: str,
    text: str,
    bot: str,
    chat_id: str | None = None,
    browser_id: str | None = None,
    messenger_url: str = FEISHU_WEB_MESSENGER_URL,
    apply: bool = False,
    business: str | None = None,
    policy_file: Path | None = None,
    directory_receipt: str | None = None,
    required_names: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Dry-run preview or live send via Feishu Web Messenger + OpenAPI readback."""
    if not text.strip():
        return {"ok": False, "error": "message text is empty"}

    from proactive_taste import check_outgoing
    try:
        if required_names and not directory_receipt:
            raise ValueError("正文实名核验须给出本业务的通讯录回执")
        if directory_receipt:
            from proactive_contacts import check_names
            if target_type != "dm" or not chat_id:
                raise ValueError("个人私聊核名须提供目标私聊编号")
            check_names(dict(profile=bot, receipt=directory_receipt, recipient=target_name, required=required_names),
                        target_name, text, chat_id=chat_id)
        check_outgoing(bot, target_name, text, business, chat_id=(chat_id or "") if target_type == "dm" else None,
                       policy_file=policy_file)
    except (ValueError, OSError, KeyError) as error:
        return {"ok": False, "sent": False, "error": str(error)}

    ba = browser_act_bin()
    resolved_browser = browser_id
    browser_info: dict[str, Any] = {}
    if not resolved_browser:
        browser_info = discover_chrome_direct_browser(ba)
        if not browser_info.get("ok"):
            return {"ok": False, "mode": "APPLY" if apply else "DRY_RUN", "error": browser_info.get("error")}
        resolved_browser = browser_info["browser_id"]

    plan = {
        "mode": "APPLY" if apply else "DRY_RUN",
        "target_name": target_name,
        "target_type": target_type,
        "chat_id": chat_id or "",
        "bot_for_readback": bot,
        "browser_id": resolved_browser,
        "messenger_url": messenger_url,
        "text": text,
        "text_chars": len(text),
    }
    if not apply:
        return {
            "ok": True,
            **plan,
            "sent": False,
            "verified": False,
            "note": "Dry-run only. Re-run with --send after explicit owner confirmation.",
        }

    from bridge_env import assert_sender_identity
    from docio_cli import owner_open_id
    assert_sender_identity(bot)
    owner = owner_open_id(bot)
    history = [lark_bin(), "--profile", bot, "im", "+chat-messages-list", "--chat-id", chat_id or "",
               "--as", "user", "--order", "desc", "--page-size", "5", "--no-reactions"]
    if not chat_id or not owner:
        return {"ok": False, "sent": False, "error": "缺少原聊编号或本应用的本人绑定"}
    rc, raw, _ = run_cmd(history, timeout=25)
    try:
        data = json.loads(raw)
        if rc or not data["ok"]:
            raise ValueError
        after = max((int(m["message_position"]) for m in data["data"]["messages"]), default=-1)
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "sent": False, "error": "发送前无法核准原聊位置"}

    session = f"link16-web-send-{int(time.time())}"
    opened = False
    trace: list[str] = []

    def eval_js(js: str, timeout: int = 25) -> tuple[int, str, str]:
        return run_cmd([ba, "--session", session, "eval", "--stdin"], timeout=timeout, stdin_text=js)

    try:
        for attempt in range(3):
            rc, out, err = run_cmd([ba, "browser", "open", resolved_browser, messenger_url, "--session", session], timeout=60)
            if rc == 0:
                opened = True
                break
            trace.append(f"open attempt {attempt+1} rc={rc}: {(err or out).strip()[:160]}")
            time.sleep(3)
        if not opened:
            return {"ok": False, **plan, "sent": False, "verified": False, "error": "failed to open chrome-direct browser", "trace": trace}

        # 1. Wait for Feishu Web Messenger hydration
        hydrated = False
        for _ in range(15):
            time.sleep(2)
            _, out, _ = eval_js("JSON.stringify({len:(document.body?.innerText||'').length, feed:!!document.querySelector('[class*=\"feed-main-list\"]')})")
            m = re.search(r'"len":(\d+)', out)
            if m and int(m.group(1)) > 350:
                hydrated = True
                break
        if not hydrated:
            return {"ok": False, **plan, "sent": False, "verified": False, "error": "Feishu Web Messenger did not hydrate (check Chrome login state)", "trace": trace}
        time.sleep(1.2)

        # 2. Click global Search & type target_name
        run_cmd([ba, "--session", session, "click", "--selector", ".appNavbar-search-input"], timeout=20)
        time.sleep(2)
        run_cmd([ba, "--session", session, "input", "--selector", "input", "--text", target_name], timeout=20)
        time.sleep(2.5)

        # 3. Pick exact contact (.user-result-card) or group (.group-chat-card)
        card_selector = ".user-result-card" if target_type == "dm" else ".group-chat-card"
        pick_js = f"""
        (() => {{
          const cards = Array.from(document.querySelectorAll({json.dumps(card_selector)}));
          const needle = {json.dumps(target_name.strip().lower(), ensure_ascii=False)};
          const texts = cards.map(c => (c.innerText || '').trim());
          let hit = cards.find(c => (c.innerText || '').toLowerCase().includes(needle));
          if (!hit) return JSON.stringify({{ok: false, selector: {json.dumps(card_selector)}, candidates: texts.slice(0, 6)}});
          hit.setAttribute('data-link16-pick', '1');
          return JSON.stringify({{ok: true, picked: (hit.innerText || '').trim().slice(0, 80)}});
        }})()
        """
        _, pick_out, _ = eval_js(pick_js)
        trace.append(f"pick: {pick_out.strip()[:240]}")
        try:
            pick_data = json.loads(pick_out.strip().splitlines()[-1])
        except Exception:
            pick_data = {"ok": False}
        if not pick_data.get("ok"):
            return {"ok": False, **plan, "sent": False, "verified": False, "error": f"target not found in search results ({card_selector})", "detail": pick_data, "trace": trace}

        run_cmd([ba, "--session", session, "click", "--selector", "[data-link16-pick='1']"], timeout=20)
        time.sleep(3)

        # 4. Verify right-pane active chat header & composer
        probe_js = r"""
        (() => {
          const headers = [];
          for (const el of document.querySelectorAll('[class*="header"], [class*="Header"], [class*="title"], [class*="Title"], [class*="chatName"]')) {
            const t = (el.innerText || '').trim();
            const r = el.getBoundingClientRect();
            if (t && t.length <= 120 && r.left > 480 && r.top < 170) {
              headers.push({t, cls: (el.className||'').toString().slice(0,60), top: Math.round(r.top), left: Math.round(r.left)});
            }
          }
          const editors = Array.from(document.querySelectorAll('[contenteditable="true"], [role="textbox"], .zone-container')).filter(e => {
            const r = e.getBoundingClientRect();
            return r.left > 480 && r.top > 250 && r.width > 150 && r.height >= 16;
          });
          if (editors.length) editors[0].setAttribute('data-link16-composer', '1');
          return JSON.stringify({headers: headers.slice(0, 8), editorCount: editors.length});
        })()
        """
        _, p_out, _ = eval_js(probe_js)
        try:
            pdata = json.loads(p_out.strip().splitlines()[-1])
        except Exception:
            pdata = {"headers": [], "editorCount": 0}
        matched, match_detail = header_matches_target(pdata.get("headers") or [], target_name=target_name, target_type=target_type)
        trace.append(f"header_gate: matched={matched} detail={match_detail}")
        if not matched or not pdata.get("editorCount"):
            return {
                "ok": False,
                **plan,
                "sent": False,
                "verified": False,
                "error": f"safety gate held: matched={matched} ({match_detail}), editors={pdata.get('editorCount')}",
                "trace": trace,
            }

        # 5. Type message & press Enter
        run_cmd([ba, "--session", session, "input", "--selector", "[data-link16-composer='1']", "--text", text], timeout=25)
        time.sleep(1.0)
        _, chk_out, _ = eval_js("document.querySelector('[data-link16-composer=\"1\"]')?.innerText || ''")
        if text.strip()[:8] not in chk_out:
            fb_js = f"""
            (() => {{
              const ed = document.querySelector('[data-link16-composer="1"]');
              if (!ed) return 'NO_ED';
              ed.focus();
              return String(document.execCommand('insertText', false, {json.dumps(text, ensure_ascii=False)}));
            }})()
            """
            eval_js(fb_js)
            time.sleep(0.8)

        rc_enter, _, err_enter = run_cmd([ba, "--session", session, "keys", "Enter"], timeout=20)
        if rc_enter != 0:
            return {"ok": False, **plan, "sent": False, "verified": False, "error": f"Enter key failed: {err_enter}", "trace": trace}
        time.sleep(3.5)

        res: dict[str, Any] = {"ok": True, **plan, "sent": True, "verified": False, "header_matched": match_detail}

        # 6. Mandatory OpenAPI readback when chat_id is provided
        if chat_id:
            rc_rb, rb_out, rb_err = run_cmd(history, timeout=25)
            if rc_rb == 0:
                rb = parse_readback_match(rb_out, text, owner=owner, chat=chat_id, after=after)
                res.update(rb)
                res["ok"] = bool(rb.get("verified"))
            else:
                res["readback_error"] = (rb_err or rb_out)[:300]
                res["ok"] = False
        return res
    finally:
        if opened:
            run_cmd([ba, "session", "close", session], timeout=20)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bot", default="tb26-link16", help="Link16 bot profile used for OpenAPI readback")
    parser.add_argument("--target-name", help="Exact colleague name (DM) or group name (group)")
    parser.add_argument("--business", help="Registered human-message business ID")
    parser.add_argument("--policy-file", type=Path, help="本单的索件规则")
    parser.add_argument("--directory-receipt", help="本应用私有业务目录中的通讯录回执")
    parser.add_argument("--require-name", action="append", default=[], help="正文中须出现的通讯录实名，可重复")
    parser.add_argument("--target-type", choices=("dm", "group"), default="dm")
    parser.add_argument("--chat-id", help="Feishu open_chat_id (oc_xxx) for mandatory OpenAPI readback verification")
    parser.add_argument("--text", help="Message body text")
    parser.add_argument("--text-file", help="Read UTF-8 message body from file")
    parser.add_argument("--browser-id", help="Explicit browser-act chrome-direct id (auto-discovered if omitted)")
    parser.add_argument("--messenger-url", default=FEISHU_WEB_MESSENGER_URL)
    parser.add_argument("--send", action="store_true", help="Actually send the message (default is safe --dry-run)")
    parser.add_argument("--check", action="store_true", help="Only verify chrome-direct browser readiness")
    args = parser.parse_args()

    if args.check:
        info = discover_chrome_direct_browser()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if info.get("ok") else 1

    if not args.target_name:
        parser.error("--target-name is required unless --check is used")
    body = args.text or ""
    if args.text_file:
        body = Path(args.text_file).read_text(encoding="utf-8").strip()
    if not body:
        parser.error("--text or --text-file is required unless --check is used")

    result = send_via_feishu_web(
        target_name=args.target_name,
        target_type=args.target_type,
        text=body,
        bot=args.bot,
        chat_id=args.chat_id,
        browser_id=args.browser_id,
        messenger_url=args.messenger_url,
        business=args.business,
        policy_file=args.policy_file,
        directory_receipt=args.directory_receipt,
        required_names=tuple(args.require_name),
        apply=bool(args.send),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
