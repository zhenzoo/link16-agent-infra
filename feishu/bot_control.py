#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bot_control.py — 0 号位高层会话控制组合 CLI（查现场 / 一键换号与启停 / 任意命令链）。

复用 send_feishu_msg.py --coordination control 与本地入站账本（bridge-inbound-<bot>.jsonl），
把「串行发令 → 等待对端回执 → 失败即停 → 汇总结果」压缩进一次工具调用，消除多轮大模型往返。
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import bridge_env
import registry
import turn_delivery_guard

STATE_DIR = HERE / "_state"
SEND_SCRIPT = HERE / "send_feishu_msg.py"

DEFAULT_CMD_TIMEOUT = 35.0
DEFAULT_NEW_TIMEOUT = 120.0
DEFAULT_HELLO_TIMEOUT = 90.0
POLL_INTERVAL = 0.4
API_CACHE_TTL = 0.8
TOKEN_CACHE_TTL = 1800.0

_API_CACHE_LOCK = threading.Lock()
_API_CACHE: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_TOKEN_CACHE: dict[str, tuple[float, str]] = {}

_ACK_PREFIXES = (
    "🔄 已收到",
)

_REFUSAL_MARKERS = (
    "已拒绝",
    "🚧",
    "⛔",
    "❌",
    "❓",
    "⏰",
    "未登记的跨 bot 控制命令",
    "无法核实",
    "没有账号别名",
)
_BUSY_MARKERS = (
    "Running command...",
    "⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏",
    "⣾", "⣽", "⣻", "⢿", "⡿", "⣟", "⣯", "⣷",
    "Working (",
    "esc to interrupt",
)

_LIVE_BUSY_RE = re.compile(
    r"(?:[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]|esc\s+to\s+interrupt|Working\s*\(|Running\s+command\.{2,})",
    re.IGNORECASE,
)
_FEEDBACK_BAR_RE = re.compile(
    r"(?:\[1\]\s*Good.*(?:\[2\]\s*Fine|\[0\]\s*Skip)|How\s+was\s+this\s+response\?)",
    re.IGNORECASE,
)
_TRANSIENT_NET_ERR_RE = re.compile(
    r"there\s+was\s+a\s+network\s+issue\s+connecting\s+to\s+the\s+server",
    re.IGNORECASE,
)


def _strip_envelope(raw_text: str) -> str:
    """Strip leading @mention / header and trailing Link16 routing stamps."""
    text = str(raw_text or "").strip()
    text = re.sub(r"\s*\[飞书_from_[^\]]+\]\s*$", "", text).strip()
    if "\n\n" in text:
        head, _, body = text.partition("\n\n")
        if "→" in head:
            text = body.strip()
    return text


def _is_error_reply(body: str) -> bool:
    stripped = (body or "").lstrip()
    if not stripped:
        return False
    return any(stripped.startswith(marker) or marker in stripped[:40] for marker in _REFUSAL_MARKERS)


def _is_ack_reply(body: str) -> bool:
    stripped = (body or "").lstrip()
    return any(stripped.startswith(prefix) for prefix in _ACK_PREFIXES)


def _extract_msg_text(msg_type: str, content_raw: str) -> str:
    if not content_raw:
        return ""
    try:
        obj = json.loads(content_raw)
    except ValueError:
        return str(content_raw)
    if msg_type == "text" and isinstance(obj, dict):
        return str(obj.get("text") or "")
    parts: list[str] = []

    def _walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("text"), str):
                parts.append(node["text"])
            if isinstance(node.get("content"), str) and node.get("tag") in ("markdown", "lark_md"):
                parts.append(node["content"])
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)

    _walk(obj)
    return "\n".join(parts)


def _cached_tenant_token(sender: str) -> str | None:
    now = time.monotonic()
    with _API_CACHE_LOCK:
        hit = _TOKEN_CACHE.get(sender)
        if hit and now - hit[0] < TOKEN_CACHE_TTL:
            return hit[1]
    try:
        import send_feishu_msg
        app_id, app_secret = send_feishu_msg._bot_creds(sender)
        token = send_feishu_msg._tenant_token(app_id, app_secret)
    except Exception:  # noqa: BLE001
        return None
    if token:
        with _API_CACHE_LOCK:
            _TOKEN_CACHE[sender] = (time.monotonic(), token)
    return token


def _tail_group_api(sender: str, chat_id: str, page_size: int = 40) -> list[dict]:
    """Read recent messages directly from Feishu group API (bypasses local bridge queue latency)."""
    if not chat_id:
        return []
    key = (sender, chat_id)
    now = time.monotonic()
    with _API_CACHE_LOCK:
        hit = _API_CACHE.get(key)
        if hit and now - hit[0] < API_CACHE_TTL:
            return hit[1]
    token = _cached_tenant_token(sender)
    if not token:
        return []
    qs = urllib.parse.urlencode({
        "container_id_type": "chat",
        "container_id": chat_id,
        "sort_type": "ByCreateTimeDesc",
        "page_size": str(page_size),
    })
    req = urllib.request.Request(
        f"https://open.feishu.cn/open-apis/im/v1/messages?{qs}",
        headers={"Authorization": f"Bearer {token}"},
    )
    rows: list[dict] = []
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("code") == 0:
            items = (data.get("data") or {}).get("items") or []
            for it in items:
                if not isinstance(it, dict):
                    continue
                ct = it.get("create_time")
                try:
                    ts = float(ct) / 1000.0 if ct is not None else 0.0
                except (TypeError, ValueError):
                    ts = 0.0
                raw = _extract_msg_text(
                    str(it.get("msg_type") or ""),
                    str((it.get("body") or {}).get("content") or ""),
                )
                rows.append({
                    "message_id": it.get("message_id"),
                    "ts": ts,
                    "raw_text": raw,
                })
    except Exception:  # noqa: BLE001
        return []
    with _API_CACHE_LOCK:
        _API_CACHE[key] = (time.monotonic(), rows)
    return rows


def _match_reply(rows: list[dict], marker: str, sent_at: float) -> dict | None:
    for row in rows:
        raw = str(row.get("raw_text") or "")
        if marker not in raw:
            continue
        ts = float(row.get("ts") or 0.0)
        if sent_at and ts and ts + 5.0 < sent_at:
            continue
        body = _strip_envelope(raw)
        if _is_ack_reply(body):
            continue
        return {
            "reply_mid": row.get("message_id"),
            "ts": ts,
            "body": body,
            "raw_text": raw,
        }
    return None


def _needs_proactive(sender: str, target: str, explicit: bool) -> bool:
    if explicit:
        return True
    try:
        route = turn_delivery_guard.read_route(STATE_DIR, sender)
    except Exception:  # noqa: BLE001
        return True
    if not isinstance(route, dict):
        return True
    if not route.get("active"):
        return False
    if (route.get("kind") or "p2a") in {"p2a-ext", "a2a"}:
        return True
    peer = str(route.get("peer") or "")
    return bool(peer and peer.casefold() == target.casefold())


def _resolve_sender(bot_arg: str | None) -> str:
    sender = bot_arg or os.environ.get("FEISHU_BRIDGE_SESSION")
    if not sender:
        raise ValueError("缺少发送方 --bot，且当前环境未设置 FEISHU_BRIDGE_SESSION")
    from bot_names import local_name
    return local_name(sender)


def _tail_inbound(sender: str, max_lines: int = 80) -> list[dict]:
    path = STATE_DIR / f"bridge-inbound-{sender}.jsonl"
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines[-max_lines:]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            continue
    return rows


def _wait_reply(sender: str, request_mid: str, timeout: float, *,
                sent_at: float = 0.0, chat_id: str | None = None,
                poll_interval: float = POLL_INTERVAL) -> dict | None:
    """Wait for the peer's terminal reply_to=<request_mid> via local ledger + Feishu group API."""
    deadline = time.monotonic() + max(1.0, float(timeout))
    marker = f"reply_to={request_mid}"
    while True:
        hit = _match_reply(list(reversed(_tail_inbound(sender))), marker, sent_at)
        if hit:
            return hit
        if chat_id:
            hit = _match_reply(_tail_group_api(sender, chat_id), marker, sent_at)
            if hit:
                return hit
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_interval)


def _send_one(sender: str, target: str, text: str, *, proactive: bool = True) -> dict:
    cmd = [
        sys.executable, str(SEND_SCRIPT),
        "--bot", sender,
        "--to-agent", target,
        "--coordination", "control",
        "--text", text,
        "--json",
        "--proactive",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    payload = {}
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
        except ValueError:
            payload = {}
    if proc.returncode != 0 or payload.get("ok") is not True or not payload.get("message_id"):
        err = payload.get("err") or proc.stderr.strip() or proc.stdout.strip() or f"exit={proc.returncode}"
        return {"ok": False, "command": text, "error": err, "send_exit": proc.returncode}
    return {
        "ok": True,
        "command": text,
        "request_mid": payload["message_id"],
        "to": payload.get("to"),
        "at": payload.get("at"),
    }


def _timeout_for(command: str, cmd_timeout: float, new_timeout: float, hello_timeout: float) -> float:
    head = command.strip().split()[0].lower() if command.strip() else ""
    if head in ("/new", "/handoff", "/交接", "/接手"):
        return new_timeout
    if not head.startswith("/"):
        return hello_timeout
    return cmd_timeout


def run_sequence(sender: str, target: str, commands: list[str], *,
                 proactive: bool = False,
                 cmd_timeout: float = DEFAULT_CMD_TIMEOUT,
                 new_timeout: float = DEFAULT_NEW_TIMEOUT,
                 hello_timeout: float = DEFAULT_HELLO_TIMEOUT,
                 wait_last_non_slash: bool = True) -> dict:
    """Execute commands sequentially against one target; stop immediately on send/timeout/refusal."""
    steps = []
    started = time.time()
    for idx, text in enumerate(commands):
        is_last = idx == len(commands) - 1
        is_slash = text.lstrip().startswith("/")
        t0 = time.time()
        sent = _send_one(sender, target, text, proactive=proactive)
        if not sent["ok"]:
            steps.append({**sent, "status": "send_failed", "elapsed_sec": round(time.time() - t0, 2)})
            return {"ok": False, "target": target, "failed_step": text, "reason": sent["error"],
                    "steps": steps, "elapsed_sec": round(time.time() - started, 2)}
        if not is_slash and is_last and not wait_last_non_slash:
            steps.append({**sent, "status": "sent_no_wait", "elapsed_sec": round(time.time() - t0, 2)})
            continue
        timeout = _timeout_for(text, cmd_timeout, new_timeout, hello_timeout)
        reply = _wait_reply(sender, sent["request_mid"], timeout, sent_at=t0, chat_id=sent.get("to"))
        elapsed = round(time.time() - t0, 2)
        if not reply:
            steps.append({**sent, "status": "timeout", "timeout_sec": timeout, "elapsed_sec": elapsed})
            return {"ok": False, "target": target, "failed_step": text,
                    "reason": f"等待回执超时（{int(timeout)}s）", "steps": steps,
                    "elapsed_sec": round(time.time() - started, 2)}
        failed = is_slash and _is_error_reply(reply["body"])
        step = {
            **sent,
            "status": "rejected" if failed else "ok",
            "reply_mid": reply["reply_mid"],
            "reply": reply["body"],
            "elapsed_sec": elapsed,
        }
        steps.append(step)
        if failed:
            return {"ok": False, "target": target, "failed_step": text, "reason": reply["body"],
                    "steps": steps, "elapsed_sec": round(time.time() - started, 2)}
    return {"ok": True, "target": target, "steps": steps, "elapsed_sec": round(time.time() - started, 2)}


def parse_account_reply(body: str) -> dict:
    cur = re.search(r"当前账号\*{0,2}\s*`([^`]+)`", body or "")
    default = re.search(r"名册默认\*{0,2}\s*`([^`]+)`", body or "")
    avail_line = re.search(r"可切\*{0,2}[：:]\s*([^\n]+)", body or "")
    available = re.findall(r"`([^`]+)`", avail_line.group(1)) if avail_line else []
    return {
        "current_account": cur.group(1) if cur else None,
        "default_account": default.group(1) if default else None,
        "available_accounts": available,
    }


def parse_screen_reply(body: str) -> dict:
    text = (body or "").strip()
    if "现在没有会话" in text:
        return {
            "session_state": "cold",
            "tail": text,
            "transient_network_error": False,
            "feedback_prompt": False,
        }
    clean = _strip_envelope(text)
    raw_lines = [
        ln for ln in clean.splitlines()
        if ln.strip() and not ln.strip().startswith("```")
    ]
    tail_lines = raw_lines[-30:]

    last_live_busy_idx = -1
    last_feedback_idx = -1
    last_net_err_idx = -1
    for idx, line in enumerate(tail_lines):
        if _LIVE_BUSY_RE.search(line):
            last_live_busy_idx = idx
        if _FEEDBACK_BAR_RE.search(line):
            last_feedback_idx = idx
        if _TRANSIENT_NET_ERR_RE.search(line):
            last_net_err_idx = idx

    last_turn_end_idx = max(last_feedback_idx, last_net_err_idx)
    if last_live_busy_idx > last_turn_end_idx:
        return {
            "session_state": "busy",
            "tail": text[-600:],
            "transient_network_error": False,
            "feedback_prompt": False,
        }
    return {
        "session_state": "idle",
        "tail": text[-600:],
        "transient_network_error": last_net_err_idx >= 0,
        "feedback_prompt": last_feedback_idx >= 0,
    }


def inspect_target(sender: str, target: str, *, proactive: bool = False,
                   cmd_timeout: float = DEFAULT_CMD_TIMEOUT) -> dict:
    res = run_sequence(sender, target, ["/account", "/screen"], proactive=proactive, cmd_timeout=cmd_timeout)
    out = {"ok": res["ok"], "target": target, "elapsed_sec": res["elapsed_sec"], "steps": res["steps"]}
    if not res["ok"]:
        out["failed_step"] = res.get("failed_step")
        out["reason"] = res.get("reason")
        return out
    acc = parse_account_reply(res["steps"][0]["reply"])
    scr = parse_screen_reply(res["steps"][1]["reply"])
    out.update(acc)
    out.update(scr)
    return out


def switch_target(sender: str, target: str, account: str, *,
                  close_first: bool = False,
                  create_new: bool = False,
                  hello: str | None = None,
                  wait_hello: bool = True,
                  if_idle: bool = False,
                  proactive: bool = False,
                  cmd_timeout: float = DEFAULT_CMD_TIMEOUT,
                  new_timeout: float = DEFAULT_NEW_TIMEOUT,
                  hello_timeout: float = DEFAULT_HELLO_TIMEOUT) -> dict:
    if if_idle:
        pre = run_sequence(sender, target, ["/screen"], proactive=proactive, cmd_timeout=cmd_timeout)
        if not pre["ok"]:
            return pre
        scr = parse_screen_reply(pre["steps"][0]["reply"])
        if scr["session_state"] == "busy":
            return {
                "ok": False, "target": target, "failed_step": "/screen",
                "reason": "目标会话当前正在运行任务（--if-idle 已中止，未关闭旧会话）",
                "session_state": "busy", "steps": pre["steps"], "elapsed_sec": pre["elapsed_sec"],
            }
    commands = []
    if close_first:
        commands.append("/close")
    commands.append(f"/account {account.strip().lower()}")
    if create_new:
        commands.append("/new")
    if hello:
        commands.append(hello)
    return run_sequence(
        sender, target, commands,
        proactive=proactive,
        cmd_timeout=cmd_timeout,
        new_timeout=new_timeout,
        hello_timeout=hello_timeout,
        wait_last_non_slash=wait_hello,
    )


def _expand_targets(raw_targets: list[str]) -> list[str]:
    targets = []
    for item in raw_targets:
        for part in str(item or "").split(","):
            name = part.strip()
            if name and name not in targets:
                targets.append(name)
    if not targets:
        raise ValueError("至少需要一个 --target")
    return targets


def _run_many(targets: list[str], fn, workers: int = 6) -> list[dict]:
    if len(targets) == 1:
        return [fn(targets[0])]
    with ThreadPoolExecutor(max_workers=min(workers, len(targets))) as pool:
        return list(pool.map(fn, targets))


def cmd_status(args) -> int:
    sender = _resolve_sender(args.bot)
    data = registry.load_registry()
    rows = data.get("session_controls") if isinstance(data, dict) else None
    entry = None
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and str(row.get("bot") or "").casefold() == sender.casefold():
                entry = row
                break
    controlled = []
    if entry:
        machines = entry.get("machines")
        allowed = None if (machines is None or machines == "*") else {m.casefold() for m in machines}
        for agent in data.get("agents") or []:
            if not isinstance(agent, dict) or not agent.get("verified"):
                continue
            machine = str(agent.get("machine") or "").casefold()
            if allowed is None or machine in allowed:
                controlled.append({
                    "name": agent.get("name"),
                    "machine": agent.get("machine"),
                    "send_key": agent.get("send_key"),
                    "repo": agent.get("repo"),
                })
    out = {
        "ok": bool(entry),
        "bot": sender,
        "session_control": entry,
        "controlled_count": len(controlled),
        "controlled_agents": controlled,
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        if not entry:
            print(f"❌ {sender} 未登记在 agent-registry.json 的 session_controls 中")
        else:
            print(f"✅ {sender} 为已登记 0 号位 · 群={entry.get('chat_id')} · 受管机器={entry.get('machines')} · 可控执行者 {len(controlled)} 个")
            for a in controlled:
                print(f"  - {a['name']} ({a['machine']} · {a['repo'] or '—'})")
    return 0 if entry else 1


def _print_results(results: list[dict], as_json: bool) -> int:
    all_ok = all(r.get("ok") for r in results)
    if as_json:
        payload = results[0] if len(results) == 1 else {"ok": all_ok, "results": results}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for r in results:
            mark = "✅" if r.get("ok") else "❌"
            extra = ""
            if "current_account" in r:
                extra = f" · 账号={r.get('current_account')} · 会话={r.get('session_state')}"
                if r.get("transient_network_error"):
                    extra += " · ⚠️瞬时网络抖动（可原位发「继续」）"
            elif not r.get("ok"):
                extra = f" · 卡在 {r.get('failed_step')}: {r.get('reason')}"
            else:
                last = (r.get("steps") or [{}])[-1]
                snippet = str(last.get("reply") or last.get("status") or "").splitlines()[0][:80]
                extra = f" · {snippet}"
            print(f"{mark} {r['target']} ({r.get('elapsed_sec')}s){extra}")
    return 0 if all_ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="0 号位高层会话控制组合 CLI（查现场 / 一键换号 / 命令链）")
    ap.add_argument("--bot", default=None, help="发送方 0 号位 bot（默认读 FEISHU_BRIDGE_SESSION）")
    ap.add_argument("--proactive", action="store_true", help="强制传 --proactive 绕过同 peer 活跃回合闸")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    sub = ap.add_subparsers(dest="action", required=True)

    s = sub.add_parser("status", help="只读查看当前 bot 是否在 session_controls 名单及可控执行者")
    s.add_argument("--bot", default=None)
    s.add_argument("--json", action="store_true")

    ins = sub.add_parser("inspect", help="一键查现场：自动串行 /account + /screen（支持多目标并发）")
    ins.add_argument("--bot", default=None)
    ins.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    ins.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    ins.add_argument("--proactive", action="store_true")
    ins.add_argument("--json", action="store_true")

    sw = sub.add_parser("switch", help="一键换号（可选先 /close、后 /new 与打招呼，支持多目标并发）")
    sw.add_argument("--bot", default=None)
    sw.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    sw.add_argument("--account", required=True, help="目标账号（如 agy、cxp、ccp）")
    sw.add_argument("--close", action="store_true", help="先发 /close 关旧会话")
    sw.add_argument("--new", action="store_true", help="切号后立刻发 /new 冷启空会话（不传则懒启动）")
    sw.add_argument("--hello", default=None, help="切号/建会话后追加一条问候或首条任务文本")
    sw.add_argument("--no-wait-hello", action="store_true", help="发完 --hello 即返回，不等待对端终答")
    sw.add_argument("--if-idle", action="store_true", help="先 /screen 确认空闲才切，正在跑任务则中止")
    sw.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    sw.add_argument("--new-timeout", type=float, default=DEFAULT_NEW_TIMEOUT)
    sw.add_argument("--hello-timeout", type=float, default=DEFAULT_HELLO_TIMEOUT)
    sw.add_argument("--proactive", action="store_true")
    sw.add_argument("--json", action="store_true")

    rn = sub.add_parser("run", help="执行任意有序命令链（每步验回执，失败即停，支持多目标并发）")
    rn.add_argument("--bot", default=None)
    rn.add_argument("--target", action="append", required=True, help="目标 bot（可多次或逗号分隔）")
    rn.add_argument("--cmd", action="append", required=True, help="按顺序发送的命令或正文（可多次）")
    rn.add_argument("--timeout", type=float, default=DEFAULT_CMD_TIMEOUT)
    rn.add_argument("--new-timeout", type=float, default=DEFAULT_NEW_TIMEOUT)
    rn.add_argument("--hello-timeout", type=float, default=DEFAULT_HELLO_TIMEOUT)
    rn.add_argument("--no-wait-last", action="store_true", help="最后一条非斜杠消息发出后不等待回执")
    rn.add_argument("--proactive", action="store_true")
    rn.add_argument("--json", action="store_true")

    args = ap.parse_args()
    if args.action == "status":
        return cmd_status(args)
    sender = _resolve_sender(args.bot)
    targets = _expand_targets(args.target)
    if args.action == "inspect":
        results = _run_many(targets, lambda t: inspect_target(
            sender, t, proactive=args.proactive, cmd_timeout=args.timeout))
        return _print_results(results, args.json)
    if args.action == "switch":
        results = _run_many(targets, lambda t: switch_target(
            sender, t, args.account,
            close_first=args.close, create_new=args.new,
            hello=args.hello, wait_hello=not args.no_wait_hello,
            if_idle=args.if_idle, proactive=args.proactive,
            cmd_timeout=args.timeout, new_timeout=args.new_timeout,
            hello_timeout=args.hello_timeout))
        return _print_results(results, args.json)
    if args.action == "run":
        results = _run_many(targets, lambda t: run_sequence(
            sender, t, args.cmd, proactive=args.proactive,
            cmd_timeout=args.timeout, new_timeout=args.new_timeout,
            hello_timeout=args.hello_timeout,
            wait_last_non_slash=not args.no_wait_last))
        return _print_results(results, args.json)
    return 2


if __name__ == "__main__":
    try:
        bridge_env.force_utf8_std()
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(main())
