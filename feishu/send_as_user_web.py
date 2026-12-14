#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


FEISHU_WEB_MESSENGER_URL = (
    os.environ.get("LINK16_FEISHU_WEB_MESSENGER_URL")
    or "https://www.feishu.cn/next/messenger/"
)
PREFERRED_AUTO_BROWSER_NAME = "link16-feishu-auto"
FILE_MSG_TYPES = frozenset({"file", "audio", "media", "image"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})

HEADLESS_NOTIFICATION_SHIM = """
(() => {
  if (typeof window.Notification === 'undefined') {
    class Link16NotificationShim {
      constructor(title, options) {
        this.title = title;
        this.options = options || {};
      }
      close() {}
      addEventListener() {}
      removeEventListener() {}
    }
    Link16NotificationShim.permission = 'denied';
    Link16NotificationShim.maxActions = 0;
    Link16NotificationShim.requestPermission = function(cb) {
      if (typeof cb === 'function') cb('denied');
      return Promise.resolve('denied');
    };
    Object.defineProperty(window, 'Notification', {
      value: Link16NotificationShim,
      configurable: true,
      writable: true,
    });
  }
})();
"""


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


def run_cmd(
    args: list[str], *, timeout: int = 60, stdin_text: str | None = None
) -> tuple[int, str, str]:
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


def list_browser_act_browsers(ba_path: str | None = None) -> dict[str, Any]:
    ba = ba_path or browser_act_bin()
    if not Path(ba).exists() and shutil.which(ba) is None:
        return {"ok": False, "error": f"browser-act binary not found: {ba}"}
    rc, out, err = run_cmd([ba, "browser", "list"], timeout=25)
    if rc != 0:
        return {"ok": False, "error": (err or out or f"rc={rc}").strip()}
    browsers: list[dict[str, Any]] = []
    managed_standalone: list[dict[str, Any]] = []
    legacy_chrome_direct: list[dict[str, Any]] = []
    for line in out.splitlines():
        m = re.match(
            r'^id=(\S+)\s+name="([^"]*)"\s+type=(\S+)\s+state=(\S+)',
            line.strip(),
        )
        if not m:
            continue
        item = {
            "ok": True,
            "browser_id": m.group(1),
            "name": m.group(2),
            "type": m.group(3),
            "state": m.group(4),
        }
        browsers.append(item)
        if item["type"] == "chrome":
            managed_standalone.append(item)
        elif item["type"] == "chrome-direct":
            legacy_chrome_direct.append(item)
    return {
        "ok": True,
        "browsers": browsers,
        "managed_standalone": managed_standalone,
        "legacy_chrome_direct": legacy_chrome_direct,
    }


def discover_chrome_direct_browser(
    ba_path: str | None = None,
    *,
    allow_chrome_direct: bool = False,
    preferred_name: str = PREFERRED_AUTO_BROWSER_NAME,
) -> dict[str, Any]:
    listed = list_browser_act_browsers(ba_path)
    if not listed.get("ok"):
        return {"ok": False, "error": listed.get("error")}
    for item in listed["managed_standalone"]:
        if item["name"] == preferred_name:
            return item
    if allow_chrome_direct and listed["legacy_chrome_direct"]:
        return listed["legacy_chrome_direct"][0]
    if listed["legacy_chrome_direct"]:
        return {
            "ok": False,
            "blocked_type": "chrome-direct",
            "chrome_direct_candidates": listed["legacy_chrome_direct"],
            "error": (
                f"standalone '{preferred_name}' (type=chrome) not found; refusing silent fallback to "
                "popup-prone chrome-direct. Run: python feishu/feishu_oauth_auto.py setup --apply --headed-login"
            ),
        }
    return {
        "ok": False,
        "error": (
            f"no standalone '{preferred_name}' (type=chrome) browser configured in browser-act; "
            "run: python feishu/feishu_oauth_auto.py setup --apply --headed-login"
        ),
    }


discover_managed_browser = discover_chrome_direct_browser


def validate_file_paths(files: tuple[str | Path, ...] | list[str | Path]) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    for raw in files:
        text = str(raw or "").strip()
        if not text:
            raise ValueError("empty --file path")
        path = Path(text).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"attachment file not found: {path}")
        if not path.is_file():
            raise ValueError(f"attachment path is not a regular file: {path}")
        size = path.stat().st_size
        if size <= 0:
            raise ValueError(f"attachment file is empty (0 bytes): {path}")
        resolved.append({
            "path": str(path),
            "name": path.name,
            "size_bytes": size,
        })
    return resolved


def header_matches_target(
    headers: list[dict[str, Any]], *, target_name: str, target_type: str
) -> tuple[bool, str]:
    if not headers:
        return False, "no active right-pane chat header observed"
    needle = target_name.strip().lower()
    if not needle:
        return False, "empty target_name"
    needle_tokens = [tok.strip() for tok in re.split(r"[()（）]+", needle) if tok.strip()]

    for h in headers:
        text = str(h.get("t") or "").strip()
        first_line = text.splitlines()[0].strip() if text else ""
        low_first = first_line.lower()
        has_count = bool(re.search(r"[（(]\d+[)）]", first_line))
        if target_type == "dm":
            first_tokens = [
                tok.strip() for tok in re.split(r"[()（）]+", low_first) if tok.strip()
            ]
            if (
                low_first == needle
                or low_first in needle_tokens
                or needle in first_tokens
            ):
                if has_count:
                    continue
                if "群" in first_line and "群" not in target_name:
                    continue
                return True, first_line
        else:
            stripped_group = re.sub(r"\s*[（(]\d+[)）]$", "", low_first).strip()
            if needle == stripped_group:
                return True, first_line
    return (
        False,
        f"no header matched target_name={target_name!r} target_type={target_type!r}: "
        f"{[h.get('t', '')[:40] for h in headers[:3]]}",
    )


def _extract_attachment_name(content: str) -> str:
    raw = str(content or "").strip()
    if not raw:
        return ""
    m_xml = re.search(r'name="([^"]+)"', raw)
    if m_xml:
        return html.unescape(m_xml.group(1)).strip()
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                for key in ("file_name", "name", "title"):
                    if isinstance(obj.get(key), str) and obj[key].strip():
                        return obj[key].strip()
        except ValueError:
            pass
    return ""


def parse_readback_match(
    raw_json: str, expected_text: str, *, owner: str, chat: str, after: int
) -> dict[str, Any]:
    try:
        payload = json.loads(raw_json)
    except Exception as exc:
        return {"verified": False, "error": f"invalid readback json: {exc}"}
    from proactive_message_review import verify

    matches = []
    messages = (payload.get("data") or {}).get("messages", []) if payload.get("ok") is True else []
    for msg in messages:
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


def parse_file_readback_matches(
    raw_json: str, expected_filenames: list[str], *, owner: str, chat: str, after: int
) -> dict[str, Any]:
    try:
        payload = json.loads(raw_json)
    except Exception as exc:
        return {
            "verified": False,
            "error": f"invalid readback json: {exc}",
            "matched_files": [],
            "missing_files": list(expected_filenames),
        }
    from proactive_message_review import verify_origin

    messages = (payload.get("data") or {}).get("messages", []) if payload.get("ok") is True else []
    candidates: list[dict[str, Any]] = []
    for msg in messages:
        if not str(msg.get("message_position")).isdecimal() or int(msg["message_position"]) <= after:
            continue
        mtype = str(msg.get("msg_type") or "")
        if mtype not in FILE_MSG_TYPES:
            continue
        mid = str(msg.get("message_id") or "")
        if not mid:
            continue
        try:
            verify_origin(msg, mid=mid, owner=owner, chat=chat, kind=mtype)
        except (KeyError, ValueError):
            continue
        sender = msg.get("sender") or {}
        candidates.append({
            "message_id": mid,
            "message_position": str(msg.get("message_position") or ""),
            "message_app_link": str(msg.get("message_app_link") or ""),
            "create_time": str(msg.get("create_time") or ""),
            "msg_type": mtype,
            "file_name": _extract_attachment_name(str(msg.get("content") or "")),
            "content": str(msg.get("content") or ""),
            "sender_name": str(sender.get("name") or ""),
            "sender_id": str(sender.get("id") or ""),
            "sender_type": str(sender.get("sender_type") or ""),
            "is_agent": bool(sender.get("is_agent")),
        })
    candidates.sort(key=lambda r: int(r["message_position"]))

    used_mids: set[str] = set()
    matched: list[dict[str, Any]] = []
    missing: list[str] = []
    for fname in expected_filenames:
        ext = Path(fname).suffix.lower()
        hit = None
        for cand in candidates:
            if cand["message_id"] in used_mids:
                continue
            if cand["file_name"] and cand["file_name"] == fname:
                hit = cand
                break
        if hit is None and ext in IMAGE_EXTENSIONS:
            for cand in candidates:
                if cand["message_id"] in used_mids:
                    continue
                if cand["msg_type"] == "image":
                    hit = cand
                    break
        if hit is not None:
            used_mids.add(hit["message_id"])
            matched.append({**hit, "expected_file_name": fname})
        else:
            missing.append(fname)

    if not missing and len(matched) == len(expected_filenames):
        return {
            "verified": True,
            "matched_count": len(matched),
            "expected_count": len(expected_filenames),
            "matched_files": matched,
            "missing_files": [],
            "message_ids": [m["message_id"] for m in matched],
            "message_app_links": [m["message_app_link"] for m in matched],
        }
    return {
        "verified": False,
        "matched_count": len(matched),
        "expected_count": len(expected_filenames),
        "matched_files": matched,
        "missing_files": missing,
        "error": f"file readback incomplete: missing {missing}",
    }


class _CdpPageSession:
    def __init__(self, cdp_url: str):
        from websockets.sync.client import connect

        self._ws = connect(cdp_url, open_timeout=12, close_timeout=3, max_size=None, proxy=None)
        self._seq = 0
        self.events: list[dict[str, Any]] = []
        self.session_id = ""
        res = self.call("Target.getTargets")
        pages = [t for t in res["result"]["targetInfos"] if t.get("type") == "page"]
        if not pages:
            self.close()
            raise RuntimeError("no page target exposed by CDP endpoint")
        att = self.call("Target.attachToTarget", {"targetId": pages[0]["targetId"], "flatten": True})
        self.session_id = att["result"]["sessionId"]
        self.call("Page.enable", {}, self.session_id)
        self.call("DOM.enable", {}, self.session_id)
        self.call("Runtime.enable", {}, self.session_id)

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:  # noqa: BLE001
            pass

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        session_id: str | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        self._seq += 1
        req_id = self._seq
        msg: dict[str, Any] = {"id": req_id, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self._ws.send(json.dumps(msg))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self._ws.recv(timeout=min(5.0, max(0.5, deadline - time.time())))
            data = json.loads(raw)
            if data.get("id") == req_id:
                if data.get("error"):
                    raise RuntimeError(f"CDP {method} error: {data['error']}")
                return data
            if data.get("method"):
                self.events.append(data)
        raise TimeoutError(f"CDP {method} timed out")

    def eval_json(self, expression: str, timeout: float = 20.0) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            self.session_id,
            timeout=timeout,
        )
        val = ((res.get("result") or {}).get("result") or {}).get("value")
        if isinstance(val, str):
            try:
                return json.loads(val)
            except ValueError:
                return val
        return val

    def wait_event(self, method: str, timeout: float = 8.0) -> dict[str, Any] | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            for idx, ev in enumerate(self.events):
                if ev.get("method") == method:
                    return self.events.pop(idx)
            try:
                raw = self._ws.recv(timeout=min(0.4, max(0.05, deadline - time.time())))
                data = json.loads(raw)
                if data.get("method") == method:
                    return data
                if data.get("method"):
                    self.events.append(data)
            except TimeoutError:
                continue
            except Exception:  # noqa: BLE001
                continue
        return None


def _open_messenger_with_shim(
    ba: str, browser_id: str, session: str, messenger_url: str, trace: list[str]
) -> tuple[_CdpPageSession | None, bool, str]:
    opened = False
    for attempt in range(3):
        rc, out, err = run_cmd(
            [ba, "browser", "open", browser_id, "about:blank", "--session", session],
            timeout=60,
        )
        if rc == 0:
            opened = True
            break
        trace.append(f"open attempt {attempt + 1} rc={rc}: {(err or out).strip()[:160]}")
        time.sleep(2.5)
    if not opened:
        return None, False, "failed to open browser-act session"

    rc_cdp, cdp_out, cdp_err = run_cmd([ba, "--session", session, "get", "cdp-url"], timeout=20)
    cdp_url = next((ln.strip() for ln in reversed(cdp_out.splitlines()) if ln.strip().startswith("ws://") or ln.strip().startswith("wss://")), "")
    if rc_cdp != 0 or not cdp_url:
        return None, True, f"failed to get CDP URL: {(cdp_err or cdp_out).strip()[:160]}"

    cdp = _CdpPageSession(cdp_url)
    cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": HEADLESS_NOTIFICATION_SHIM}, cdp.session_id)
    cdp.call("Page.setInterceptFileChooserDialog", {"enabled": True}, cdp.session_id)
    cdp.call("Page.navigate", {"url": messenger_url}, cdp.session_id)

    for _ in range(18):
        time.sleep(1.5)
        snap = cdp.eval_json(
            "JSON.stringify({len:(document.body?.innerText||'').length,"
            " hasSearch:!!document.querySelector('.appNavbar-search-input'),"
            " feed:!!document.querySelector('[class*=\"feed-main-list\"]'),"
            " errText:(document.body?.innerText||'').trim().slice(0,80)})"
        )
        if isinstance(snap, dict) and snap.get("hasSearch") and int(snap.get("len") or 0) > 350:
            trace.append(f"hydrated: len={snap.get('len')} feed={snap.get('feed')}")
            return cdp, True, ""
    last_text = snap.get("errText") if isinstance(snap, dict) else ""
    cdp.close()
    return None, True, f"Feishu Web Messenger did not hydrate (body={last_text!r})"


def _locate_and_verify_chat(
    ba: str,
    cdp: _CdpPageSession,
    session: str,
    *,
    target_name: str,
    target_type: str,
    trace: list[str],
) -> tuple[bool, str, dict[str, Any]]:
    run_cmd([ba, "--session", session, "click", "--selector", ".appNavbar-search-input"], timeout=20)
    time.sleep(1.5)
    run_cmd([ba, "--session", session, "input", "--selector", "input", "--text", target_name], timeout=20)
    time.sleep(2.5)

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
    pick_data = cdp.eval_json(pick_js)
    if not isinstance(pick_data, dict):
        pick_data = {"ok": False}
    trace.append(f"pick: {json.dumps(pick_data, ensure_ascii=False)[:240]}")
    if not pick_data.get("ok"):
        return False, f"target not found in search results ({card_selector})", pick_data

    run_cmd([ba, "--session", session, "click", "--selector", "[data-link16-pick='1']"], timeout=20)
    time.sleep(2.8)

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
      const moreBtns = Array.from(document.querySelectorAll('button, [role="button"]')).filter(e => {
        const r = e.getBoundingClientRect();
        return r.left > 600 && r.top > 600 && r.width > 0 && r.width < 80 && (e.innerHTML || '').includes('MoreAddOutlined');
      });
      if (moreBtns.length) moreBtns[moreBtns.length - 1].setAttribute('data-link16-more', '1');
      return JSON.stringify({headers: headers.slice(0, 8), editorCount: editors.length, hasMoreAdd: moreBtns.length > 0});
    })()
    """
    pdata = cdp.eval_json(probe_js)
    if not isinstance(pdata, dict):
        pdata = {"headers": [], "editorCount": 0, "hasMoreAdd": False}
    matched, match_detail = header_matches_target(
        pdata.get("headers") or [], target_name=target_name, target_type=target_type
    )
    trace.append(f"header_gate: matched={matched} detail={match_detail} more={pdata.get('hasMoreAdd')}")
    if not matched or not pdata.get("editorCount"):
        return (
            False,
            f"safety gate held: matched={matched} ({match_detail}), editors={pdata.get('editorCount')}",
            pdata,
        )
    return True, match_detail, pdata


def _upload_files_via_chooser(
    ba: str,
    cdp: _CdpPageSession,
    session: str,
    file_entries: list[dict[str, Any]],
    *,
    target_name: str,
    trace: list[str],
) -> tuple[bool, str]:
    remaining = list(file_entries)
    batch_idx = 0
    while remaining:
        batch_idx += 1
        mark_more_js = r"""
        (() => {
          const moreBtns = Array.from(document.querySelectorAll('button, [role="button"]')).filter(e => {
            const r = e.getBoundingClientRect();
            return r.left > 600 && r.top > 600 && r.width > 0 && r.width < 80 && (e.innerHTML || '').includes('MoreAddOutlined');
          });
          if (!moreBtns.length) return JSON.stringify({ok: false});
          moreBtns[moreBtns.length - 1].setAttribute('data-link16-more', '1');
          return JSON.stringify({ok: true});
        })()
        """
        marked = cdp.eval_json(mark_more_js)
        if not isinstance(marked, dict) or not marked.get("ok"):
            return False, "composer '+' (MoreAddOutlined) button not found"
        run_cmd([ba, "--session", session, "click", "--selector", "[data-link16-more='1']"], timeout=20)
        time.sleep(1.2)

        mark_file_js = r"""
        (() => {
          const cands = Array.from(document.querySelectorAll('*')).filter(e => {
            const t = (e.innerText || '').trim();
            const r = e.getBoundingClientRect();
            return r.width > 20 && r.height > 14 && r.left > 800 && r.top > 200
              && (t === '本地文件' || t === '文件' || t === 'Local file' || t === 'File');
          });
          if (!cands.length) return JSON.stringify({ok: false});
          const el = cands[cands.length - 1];
          el.setAttribute('data-link16-local-file', '1');
          return JSON.stringify({ok: true, label: el.innerText.trim()});
        })()
        """
        file_btn = cdp.eval_json(mark_file_js)
        if not isinstance(file_btn, dict) or not file_btn.get("ok"):
            return False, "local file menu item ('本地文件') not found after clicking '+'"

        cdp.events.clear()
        run_cmd([ba, "--session", session, "click", "--selector", "[data-link16-local-file='1']"], timeout=20)
        chooser = cdp.wait_event("Page.fileChooserOpened", timeout=8.0)
        if not chooser:
            return False, "Page.fileChooserOpened event did not fire after clicking '本地文件'"

        params = chooser.get("params") or {}
        bnid = params.get("backendNodeId")
        if bnid is None:
            return False, "file chooser event missing backendNodeId"
        mode = str(params.get("mode") or "")
        batch = remaining if mode == "selectMultiple" else remaining[:1]
        paths = [item["path"] for item in batch]
        cdp.call("DOM.setFileInputFiles", {"backendNodeId": bnid, "files": paths}, cdp.session_id, timeout=30.0)
        trace.append(f"upload_batch_{batch_idx}: mode={mode} files={[item['name'] for item in batch]}")

        modal_info: dict[str, Any] = {}
        for _ in range(15):
            time.sleep(0.8)
            modal_js = r"""
            (() => {
              const modal = document.querySelector('.file-upload-reconfirm-modal, [role="dialog"], .ud__modal__content');
              if (!modal) return JSON.stringify({ready: false});
              const txt = (modal.innerText || '').trim();
              const btns = Array.from(modal.querySelectorAll('button')).map(b => {
                const t = (b.innerText || '').trim();
                const isSend = /^(发送|Send)(\s*\(\d+\))?$/i.test(t);
                if (isSend) b.setAttribute('data-link16-file-send', '1');
                return {text: t, disabled: !!b.disabled, isSend};
              });
              const sendBtn = btns.find(b => b.isSend);
              return JSON.stringify({ready: !!sendBtn && !sendBtn.disabled, text: txt.slice(0, 600), btns});
            })()
            """
            res = cdp.eval_json(modal_js)
            if isinstance(res, dict) and res.get("ready"):
                modal_info = res
                break
        if not modal_info.get("ready"):
            return False, f"file upload confirmation modal did not become ready: {modal_info}"

        modal_text = str(modal_info.get("text") or "")
        needle_tokens = [tok.strip().lower() for tok in re.split(r"[()（）]+", target_name.strip()) if tok.strip()]
        if not any(tok in modal_text.lower() for tok in needle_tokens):
            return False, f"upload modal recipient mismatch: expected {target_name!r}, modal={modal_text[:160]!r}"

        rc_click, _, err_click = run_cmd(
            [ba, "--session", session, "click", "--selector", "[data-link16-file-send='1']"],
            timeout=25,
        )
        if rc_click != 0:
            return False, f"clicking upload modal Send button failed: {err_click}"

        closed = False
        for _ in range(20):
            time.sleep(0.6)
            still_open = cdp.eval_json(
                "!!document.querySelector('.file-upload-reconfirm-modal [data-link16-file-send=\"1\"]')"
            )
            if not still_open:
                closed = True
                break
        trace.append(f"upload_batch_{batch_idx}_sent: modal_closed={closed}")
        remaining = remaining[len(batch):]
    return True, "ok"


def send_via_feishu_web(
    *,
    target_name: str,
    target_type: str,
    text: str = "",
    files: tuple[str | Path, ...] | list[str | Path] = (),
    bot: str,
    chat_id: str | None = None,
    browser_id: str | None = None,
    messenger_url: str = FEISHU_WEB_MESSENGER_URL,
    apply: bool = False,
    probe_chat: bool = False,
    upload_timeout: int = 90,
    business: str | None = None,
    policy_file: Path | None = None,
    directory_receipt: str | None = None,
    required_names: tuple[str, ...] = (),
) -> dict[str, Any]:
    clean_text = (text or "").strip()
    try:
        file_entries = validate_file_paths(files)
    except (OSError, ValueError) as exc:
        return {"ok": False, "sent": False, "error": str(exc)}

    if not clean_text and not file_entries:
        return {"ok": False, "sent": False, "error": "either --text/--text-file or at least one --file is required"}

    from proactive_taste import check_outgoing

    try:
        if required_names and not directory_receipt:
            raise ValueError("正文实名核验须给出本业务的通讯录回执")
        if directory_receipt:
            from proactive_contacts import check_names

            if target_type != "dm" or not chat_id:
                raise ValueError("个人私聊核名须提供目标私聊编号")
            check_names(
                dict(profile=bot, receipt=directory_receipt, recipient=target_name, required=required_names),
                target_name,
                clean_text,
                chat_id=chat_id,
            )
        if clean_text:
            check_outgoing(
                bot,
                target_name,
                clean_text,
                business,
                chat_id=(chat_id or "") if target_type == "dm" else None,
                policy_file=policy_file,
            )
    except (ValueError, OSError, KeyError) as error:
        return {"ok": False, "sent": False, "error": str(error)}

    ba = browser_act_bin()
    resolved_browser = browser_id
    if not resolved_browser:
        browser_info = discover_chrome_direct_browser(ba)
        if not browser_info.get("ok"):
            return {
                "ok": False,
                "mode": "APPLY" if apply else "DRY_RUN",
                "error": browser_info.get("error"),
            }
        resolved_browser = browser_info["browser_id"]

    plan: dict[str, Any] = {
        "mode": "APPLY" if apply else ("DRY_RUN_PROBE" if probe_chat else "DRY_RUN"),
        "target_name": target_name,
        "target_type": target_type,
        "chat_id": chat_id or "",
        "bot_for_readback": bot,
        "browser_id": resolved_browser,
        "messenger_url": messenger_url,
        "text": clean_text,
        "text_chars": len(clean_text),
        "files": file_entries,
        "file_count": len(file_entries),
    }

    if not apply and not probe_chat:
        return {
            "ok": True,
            **plan,
            "sent": False,
            "verified": False,
            "note": "Dry-run only. Re-run with --send after explicit owner confirmation.",
        }

    if not apply and probe_chat:
        session = f"link16-web-probe-{int(time.time())}"
        opened = False
        cdp: _CdpPageSession | None = None
        trace: list[str] = []
        try:
            cdp, opened, open_err = _open_messenger_with_shim(ba, resolved_browser, session, messenger_url, trace)
            if not cdp:
                return {"ok": False, **plan, "sent": False, "verified": False, "error": open_err, "trace": trace}
            loc_ok, loc_detail, loc_meta = _locate_and_verify_chat(
                ba, cdp, session, target_name=target_name, target_type=target_type, trace=trace
            )
            if not loc_ok:
                return {"ok": False, **plan, "sent": False, "verified": False, "error": loc_detail, "detail": loc_meta, "trace": trace}
            return {
                "ok": True,
                **plan,
                "sent": False,
                "verified": False,
                "header_matched": loc_detail,
                "composer_ready": bool(loc_meta.get("editorCount")),
                "file_upload_trigger_ready": bool(loc_meta.get("hasMoreAdd")),
                "trace": trace,
                "note": "Live browser dry-run probe succeeded without uploading or sending any message.",
            }
        finally:
            if cdp is not None:
                cdp.close()
            if opened:
                run_cmd([ba, "session", "close", session], timeout=20)

    from bridge_env import assert_sender_identity
    from docio_cli import owner_open_id

    assert_sender_identity(bot)
    owner = owner_open_id(bot)
    page_size = str(max(10, len(file_entries) + 6))
    history = [
        lark_bin(),
        "--profile",
        bot,
        "im",
        "+chat-messages-list",
        "--chat-id",
        chat_id or "",
        "--as",
        "user",
        "--order",
        "desc",
        "--page-size",
        page_size,
        "--no-reactions",
    ]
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
    cdp = None
    trace = []
    try:
        cdp, opened, open_err = _open_messenger_with_shim(ba, resolved_browser, session, messenger_url, trace)
        if not cdp:
            return {"ok": False, **plan, "sent": False, "verified": False, "error": open_err, "trace": trace}

        loc_ok, match_detail, loc_meta = _locate_and_verify_chat(
            ba, cdp, session, target_name=target_name, target_type=target_type, trace=trace
        )
        if not loc_ok:
            return {
                "ok": False,
                **plan,
                "sent": False,
                "verified": False,
                "error": match_detail,
                "detail": loc_meta,
                "trace": trace,
            }

        if clean_text:
            run_cmd([ba, "--session", session, "input", "--selector", "[data-link16-composer='1']", "--text", clean_text], timeout=25)
            time.sleep(0.9)
            chk_out = str(cdp.eval_json("document.querySelector('[data-link16-composer=\"1\"]')?.innerText || ''") or "")
            if clean_text[:8] not in chk_out:
                fb_js = f"""
                (() => {{
                  const ed = document.querySelector('[data-link16-composer="1"]');
                  if (!ed) return 'NO_ED';
                  ed.focus();
                  return String(document.execCommand('insertText', false, {json.dumps(clean_text, ensure_ascii=False)}));
                }})()
                """
                cdp.eval_json(fb_js)
                time.sleep(0.8)
            rc_enter, _, err_enter = run_cmd([ba, "--session", session, "keys", "Enter"], timeout=20)
            if rc_enter != 0:
                return {"ok": False, **plan, "sent": False, "verified": False, "error": f"Enter key failed: {err_enter}", "trace": trace}
            time.sleep(2.0)

        if file_entries:
            up_ok, up_err = _upload_files_via_chooser(
                ba, cdp, session, file_entries, target_name=target_name, trace=trace
            )
            if not up_ok:
                return {
                    "ok": False,
                    **plan,
                    "sent": bool(clean_text),
                    "verified": False,
                    "header_matched": match_detail,
                    "error": up_err,
                    "trace": trace,
                }

        total_bytes = sum(f["size_bytes"] for f in file_entries)
        deadline = time.time() + max(int(upload_timeout), 25 + int(total_bytes / (256 * 1024)))
        expected_names = [f["name"] for f in file_entries]
        text_rb: dict[str, Any] = {"verified": True} if not clean_text else {"verified": False}
        file_rb: dict[str, Any] = {"verified": True} if not file_entries else {"verified": False}
        last_rb_err = ""

        time.sleep(3.0)
        while True:
            rc_rb, rb_out, rb_err = run_cmd(history, timeout=25)
            if rc_rb == 0:
                if clean_text:
                    text_rb = parse_readback_match(rb_out, clean_text, owner=owner, chat=chat_id, after=after)
                if file_entries:
                    file_rb = parse_file_readback_matches(rb_out, expected_names, owner=owner, chat=chat_id, after=after)
                if text_rb.get("verified") and file_rb.get("verified"):
                    break
            else:
                last_rb_err = (rb_err or rb_out)[:300]
            if time.time() >= deadline:
                break
            time.sleep(2.5)

        res: dict[str, Any] = {
            "ok": bool(text_rb.get("verified") and file_rb.get("verified")),
            **plan,
            "sent": True,
            "verified": bool(text_rb.get("verified") and file_rb.get("verified")),
            "header_matched": match_detail,
            "trace": trace,
        }
        if clean_text:
            res["text_readback"] = text_rb
            if text_rb.get("verified") and not file_entries:
                res.update(text_rb)
        if file_entries:
            res["file_readback"] = file_rb
            if file_rb.get("verified"):
                res["message_ids"] = file_rb.get("message_ids") or []
                res["message_app_links"] = file_rb.get("message_app_links") or []
        if last_rb_err and not res["verified"]:
            res["readback_error"] = last_rb_err
        return res
    finally:
        if cdp is not None:
            cdp.close()
        if opened:
            run_cmd([ba, "session", "close", session], timeout=20)


def main() -> int:
    parser = argparse.ArgumentParser(description="Send Feishu text and/or file attachments via logged-in Web Messenger.")
    parser.add_argument("--bot", default="tb26-link16", help="Link16 bot profile used for OpenAPI readback")
    parser.add_argument("--target-name", help="Exact colleague name (DM) or group name (group)")
    parser.add_argument("--business", help="Registered human-message business ID")
    parser.add_argument("--policy-file", type=Path, help="本单的索件规则")
    parser.add_argument("--directory-receipt", help="本应用私有业务目录中的通讯录回执")
    parser.add_argument("--require-name", action="append", default=[], help="正文中须出现的通讯录实名，可重复")
    parser.add_argument("--target-type", choices=("dm", "group"), default="dm")
    parser.add_argument("--chat-id", help="Feishu open_chat_id (oc_xxx) for mandatory OpenAPI readback verification")
    parser.add_argument("--text", help="Message body text (optional when --file is given)")
    parser.add_argument("--text-file", help="Read UTF-8 message body from file")
    parser.add_argument("--file", action="append", default=[], help="Local file attachment path (repeatable; allows file-only send)")
    parser.add_argument("--upload-timeout", type=int, default=90, help="Seconds to poll OpenAPI readback after file upload")
    parser.add_argument("--browser-id", help="Explicit browser-act browser id (auto-discovered if omitted)")
    parser.add_argument("--messenger-url", default=FEISHU_WEB_MESSENGER_URL)
    parser.add_argument("--probe-chat", action="store_true", help="Safe live browser dry-run: hydrate messenger and verify target chat without sending")
    parser.add_argument("--send", action="store_true", help="Actually send the message/files (default is safe --dry-run)")
    parser.add_argument("--check", action="store_true", help="Only verify browser-act Feishu browser readiness")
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
    if not body and not args.file:
        parser.error("--text/--text-file or at least one --file is required unless --check is used")

    result = send_via_feishu_web(
        target_name=args.target_name,
        target_type=args.target_type,
        text=body,
        files=tuple(args.file),
        bot=args.bot,
        chat_id=args.chat_id,
        browser_id=args.browser_id,
        messenger_url=args.messenger_url,
        business=args.business,
        policy_file=args.policy_file,
        directory_receipt=args.directory_receipt,
        required_names=tuple(args.require_name),
        apply=bool(args.send),
        probe_chat=bool(args.probe_chat),
        upload_timeout=int(args.upload_timeout),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
