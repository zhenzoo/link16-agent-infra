#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

FEISHU_DIR = Path(__file__).resolve().parent
if str(FEISHU_DIR) not in sys.path:
    sys.path.insert(0, str(FEISHU_DIR))

import agy_auto_continue
import bridge_env
import codex_startup
import kimi_native_worker
import turn_delivery_guard
from bridge_inbox import Inbox


class ClearDeferredError(RuntimeError):
    pass


def _parse_json_tail(text: str):
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    idx = raw.rfind("{")
    if idx >= 0:
        try:
            data = json.loads(raw[idx:])
            return data if isinstance(data, dict) else None
        except ValueError:
            return None
    return None


def _unquote_win_token(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token


def _resolve_guard_argv(guard_cmd):
    if isinstance(guard_cmd, (list, tuple)):
        argv = [str(part) for part in guard_cmd if str(part)]
    else:
        raw_argv = shlex.split(str(guard_cmd), posix=(os.name != "nt"))
        argv = [_unquote_win_token(part) for part in raw_argv] if os.name == "nt" else raw_argv
    if not argv:
        raise ValueError("clear_guard_cmd 不能为空")
    if argv[0] in ("python", "python3"):
        argv[0] = sys.executable
    return argv


def run_clear_guard(guard_cmd, *, cwd=None, timeout=30):
    argv = _resolve_guard_argv(guard_cmd)
    workdir = str(Path(cwd).expanduser()) if cwd else None
    kwargs = {
        "cwd": workdir,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(argv, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise ClearDeferredError(f"完成标志检查超时（>{timeout}s），暂缓 /clear") from exc
    except OSError as exc:
        raise ClearDeferredError(f"完成标志检查无法启动：{exc}") from exc
    payload = _parse_json_tail(proc.stdout)
    if proc.returncode != 0:
        detail = ""
        if isinstance(payload, dict):
            flag = payload.get("flag") or "not_ready"
            blockers = payload.get("blockers") or []
            if blockers:
                brief = ", ".join(
                    f"{b.get('episode') or b.get('kind')}:{b.get('kind') or b.get('slot_state')}"
                    if isinstance(b, dict) else str(b)
                    for b in blockers[:3]
                )
                detail = f"{flag} ({brief})"
            else:
                detail = str(flag)
        else:
            detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()[:180]
        raise ClearDeferredError(f"业务完成标志未就绪（exit={proc.returncode}）：{detail}")
    return {
        "ok": True,
        "returncode": 0,
        "flag": (payload or {}).get("flag") if isinstance(payload, dict) else "ok",
        "payload": payload,
    }


def _live_binding(fb, bot_name):
    rec = fb.load_session(bot_name) or {}
    ws = rec.get("workspace_id")
    pty = rec.get("pty")
    if not ws or not pty:
        return None, None, rec
    windows = fb.wmux_session.workspaces()
    window = next((w for w in windows if w.get("id") == ws), None)
    if window is None or pty not in (window.get("ptyIds") or []):
        return None, None, rec
    return ws, pty, rec


def _codex_thread_id(fb, bot):
    if not fb.agent_runtime.uses_app_server(bot):
        return None
    if hasattr(fb, "_codex_startup_record"):
        native = fb._codex_startup_record(bot) or {}
        if native.get("thread_id"):
            return str(native["thread_id"])
    ready = codex_startup.read_state(codex_startup.state_path(fb.STATE_DIR, bot["name"], "ready"))
    return str(ready.get("thread_id") or "") or None


def _kimi_session_id(state_dir: Path, bot_name: str):
    path = Path(state_dir) / f"bridge-kimi-thread-{bot_name}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data.get("session") or "") or None
    except (OSError, ValueError):
        return None


def _clear_agy_local_state(state_dir: Path, bot_name: str, reason: str, *, keep_closed_tombstone: bool = False):
    agy_auto_continue.clear(state_dir, bot_name, reason=reason)
    names = (f"bridge-agy-stop-cursor-{bot_name}.json",) if keep_closed_tombstone else (
        f"bridge-agy-session-{bot_name}.json",
        f"bridge-agy-stop-cursor-{bot_name}.json",
    )
    for fname in names:
        target = Path(state_dir) / fname
        try:
            if target.is_file():
                target.unlink()
        except OSError:
            pass


def _is_fresh_empty_session(state_dir: Path, bot_name: str, runtime: str, rec: dict) -> bool:
    if runtime == "agy":
        sess_path = Path(state_dir) / f"bridge-agy-session-{bot_name}.json"
        if not sess_path.is_file():
            return True
        try:
            data = json.loads(sess_path.read_text(encoding="utf-8"))
            return isinstance(data, dict) and data.get("closed") is True
        except (OSError, ValueError):
            return False
    if runtime == "kimi":
        sess_path = Path(state_dir) / f"bridge-kimi-thread-{bot_name}.json"
        if not sess_path.is_file():
            return True
        try:
            data = json.loads(sess_path.read_text(encoding="utf-8"))
            return isinstance(data, dict) and data.get("closed") is True
        except (OSError, ValueError):
            return False
    return False


def refresh_session_context(
    fb,
    bot,
    *,
    guard_cmd=None,
    guard_timeout: int = 30,
    create: bool = True,
    reason: str = "cron:session_refresh",
    check_inbox_blockers: bool = True,
) -> dict:
    bot_name = bot["name"]
    runtime = fb.agent_runtime.runtime_name(bot)
    state_dir = Path(fb.STATE_DIR)

    with fb.bridge_injection.injection_lock(state_dir, "ensure-session", bot_name, timeout=2):
        ws, pty, rec = _live_binding(fb, bot_name)
        if rec.get("pending_launch"):
            raise ClearDeferredError("会话仍在启动中，跳过本轮刷新")
        expected_profile = fb.agent_runtime.profile_name(bot, required=True)
        if ws and pty and rec.get("profile") and rec.get("profile") != expected_profile:
            raise ClearDeferredError("会话账号绑定与当前配置不一致，跳过本轮刷新")

        before_thread = _codex_thread_id(fb, bot)
        if check_inbox_blockers:
            inbox = Inbox(state_dir, bot_name)
            if inbox.has_session_reset_blockers(before_thread):
                raise ClearDeferredError("当前会话有待处理或尚未确认的消息，跳过本轮刷新")
        if fb.bridge_outbox.picker_load(str(state_dir), bot_name):
            raise ClearDeferredError("当前会话正在等待用户选择，跳过本轮刷新")
        route = turn_delivery_guard.read_route(state_dir, bot_name)
        if isinstance(route, dict) and route.get("active"):
            raise ClearDeferredError("当前回合路由仍处于活跃状态，跳过本轮刷新")

        if ws and pty:
            if _is_fresh_empty_session(state_dir, bot_name, runtime, rec):
                return {
                    "ok": True,
                    "refreshed": False,
                    "status": "already_fresh",
                    "bot": bot_name,
                    "runtime": runtime,
                    "workspace_id": ws,
                    "pty": pty,
                    "reason": "当前已是全新空会话，无需重复重启",
                }
            activity = fb.bridge_activity.read_activity(state_dir, bot) or {}
            if activity.get("state") != "idle":
                raise ClearDeferredError(
                    f"当前会话尚未确认空闲：{activity.get('reason') or activity.get('state') or 'unknown'}"
                )

        guard_result = None
        if guard_cmd:
            cwd = rec.get("cwd") or bot.get("cwd")
            if not cwd and hasattr(fb, "default_cwd"):
                cwd = fb.default_cwd(bot)
            guard_result = run_clear_guard(guard_cmd, cwd=cwd, timeout=guard_timeout)

        codex_processes = {}
        if runtime == "codex" and ws:
            native = fb._codex_startup_record(bot) if hasattr(fb, "_codex_startup_record") else {}
            if isinstance(native, dict) and native.get("worker_pid"):
                rows = fb.kimi_process.inventory()
                pids = {native.get(k) for k in ("worker_pid", "observer_pid", "tui_pid") if native.get(k)}
                codex_processes = fb.kimi_process.descendants(rows, {r["pid"]: r for r in rows if r["pid"] in pids})

        close_result = fb._close_session_unlocked(bot)
        if codex_processes:
            deadline = time.monotonic() + 15.0
            while any(
                codex_processes.get(r["pid"], {}).get("birth") == r["birth"]
                for r in fb.kimi_process.inventory()
                if r["pid"] in codex_processes
            ):
                if time.monotonic() >= deadline:
                    raise ClearDeferredError("旧 Codex 进程尚未退出，暂停新建会话")
                time.sleep(0.25)

        if hasattr(fb, "_merge_session"):
            fb._merge_session(bot_name, {
                "workspace_id": None,
                "pty": None,
                "jsonl": None,
                "daemon_fp": None,
                "pending_launch": None,
                "runtime_processes": None,
            })
        else:
            fb.clear_session(bot_name)
        fb.clear_codex_thread(bot_name)
        fb.bridge_outbox.pending_clear(str(state_dir), bot_name)
        fb.session_work.clear(bot_name, state_dir)
        turn_delivery_guard.clear_route(state_dir, bot_name)
        if runtime == "agy":
            _clear_agy_local_state(state_dir, bot_name, reason, keep_closed_tombstone=True)

        new_ws = None
        new_pty = None
        created = False
        if create:
            new_ws, new_pty, created, _ = fb._ensure_session_unlocked(bot)

    return {
        "ok": True,
        "refreshed": True,
        "status": "refreshed",
        "bot": bot_name,
        "runtime": runtime,
        "had_session": bool(close_result.get("had_session")),
        "old_workspace_id": ws,
        "old_pty": pty,
        "workspace_id": new_ws,
        "pty": new_pty,
        "created": bool(created),
        "guard": guard_result,
    }


def clear_session_context(
    fb,
    bot,
    *,
    require_idle: bool = True,
    guard_cmd=None,
    guard_timeout: int = 30,
    wait_timeout: float = 10.0,
    send_delay: float = 0.35,
    settle_sec: float = 0.8,
    reason: str = "/clear",
    check_inbox_blockers: bool = True,
) -> dict:
    bot_name = bot["name"]
    runtime = fb.agent_runtime.runtime_name(bot)
    state_dir = Path(fb.STATE_DIR)
    ws, pty, rec = _live_binding(fb, bot_name)
    if not ws or not pty:
        return {
            "ok": True,
            "cleared": False,
            "status": "no_session",
            "bot": bot_name,
            "runtime": runtime,
            "reason": "没有运行中的会话，无需清空",
        }

    must_be_idle = bool(require_idle or runtime == "codex")
    before_thread = None
    guard_result = None

    with fb.bridge_injection.injection_lock(state_dir, "tui-inject", ws, timeout=2):
        ws2, pty2, rec2 = _live_binding(fb, bot_name)
        if ws2 != ws or pty2 != pty:
            raise ClearDeferredError("清空前会话绑定已变化，暂缓 /clear")
        expected_profile = fb.agent_runtime.profile_name(bot, required=True)
        if rec2.get("profile") and rec2.get("profile") != expected_profile:
            raise ClearDeferredError("会话账号绑定与当前配置不一致，暂缓 /clear")

        before_thread = _codex_thread_id(fb, bot)
        if must_be_idle:
            if check_inbox_blockers:
                inbox = Inbox(state_dir, bot_name)
                if inbox.has_session_reset_blockers(before_thread):
                    raise ClearDeferredError("当前会话有待处理或尚未确认的消息，暂缓 /clear")
            if fb.bridge_outbox.picker_load(str(state_dir), bot_name):
                raise ClearDeferredError("当前会话正在等待用户选择，暂缓 /clear")
            activity = fb.bridge_activity.read_activity(state_dir, bot) or {}
            if activity.get("state") != "idle":
                raise ClearDeferredError(
                    f"当前会话尚未确认空闲：{activity.get('reason') or activity.get('state') or 'unknown'}"
                )
            route = turn_delivery_guard.read_route(state_dir, bot_name)
            if isinstance(route, dict) and route.get("active"):
                raise ClearDeferredError("当前回合路由仍处于活跃状态，暂缓 /clear")

        if guard_cmd:
            cwd = rec2.get("cwd") or bot.get("cwd")
            if not cwd and hasattr(fb, "default_cwd"):
                cwd = fb.default_cwd(bot)
            guard_result = run_clear_guard(guard_cmd, cwd=cwd, timeout=guard_timeout)

        fb.bridge_outbox.pending_clear(str(state_dir), bot_name)
        fb.session_work.clear(bot_name, state_dir)
        turn_delivery_guard.clear_route(state_dir, bot_name)

        if runtime == "agy":
            _clear_agy_local_state(state_dir, bot_name, reason)
        elif runtime == "kimi":
            prev_kimi = _kimi_session_id(state_dir, bot_name)
            kimi_native_worker.request_session_rebind(state_dir, bot_name, previous_session=prev_kimi)

        fb.wmux("send", pty, "/clear", "--allow-ws", ws)
        if send_delay > 0:
            time.sleep(send_delay)
        fb.wmux("enter", pty, "--allow-ws", ws)

    new_thread = None
    thread_switched = None
    if runtime == "codex" and before_thread and wait_timeout > 0:
        deadline = time.monotonic() + wait_timeout
        thread_switched = False
        while time.monotonic() < deadline:
            cur = _codex_thread_id(fb, bot)
            if cur and cur != before_thread:
                new_thread = cur
                thread_switched = True
                break
            time.sleep(0.2)
    elif settle_sec > 0:
        time.sleep(settle_sec)

    return {
        "ok": True,
        "cleared": True,
        "status": "cleared",
        "bot": bot_name,
        "runtime": runtime,
        "workspace_id": ws,
        "pty": pty,
        "previous_thread": before_thread,
        "new_thread": new_thread,
        "thread_switched": thread_switched,
        "guard": guard_result,
    }


def main():
    parser = argparse.ArgumentParser(description="四平台统一清空智能体上下文（/clear + 绑定刷新 + 完成标志守卫）")
    parser.add_argument("--bot", required=True)
    parser.add_argument("--guard-cmd", default=None)
    parser.add_argument("--guard-timeout", type=int, default=30)
    parser.add_argument("--allow-busy", action="store_true")
    parser.add_argument("--wait-timeout", type=float, default=10.0)
    parser.add_argument("--refresh", action="store_true", help="关闭旧会话并冷启全新空会话（/close + /new，不注入 prompt）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    import feishu_bridge as fb

    bot = next((b for b in fb.load_bots() if b.get("name") == args.bot), None)
    if not bot:
        raise SystemExit(f"未在本机名册找到 bot：{args.bot}")
    try:
        if args.refresh:
            res = refresh_session_context(
                fb,
                bot,
                guard_cmd=args.guard_cmd,
                guard_timeout=args.guard_timeout,
                create=True,
                reason="cli:session_refresh",
            )
        else:
            res = clear_session_context(
                fb,
                bot,
                require_idle=not args.allow_busy,
                guard_cmd=args.guard_cmd,
                guard_timeout=args.guard_timeout,
                wait_timeout=args.wait_timeout,
                reason="cli:/clear",
            )
    except ClearDeferredError as exc:
        out = {"ok": False, "cleared": False, "refreshed": False, "deferred": True, "bot": args.bot, "reason": str(exc)}
        print(json.dumps(out, ensure_ascii=False) if args.json else f"⏳ {out['reason']}")
        return 2
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    elif args.refresh:
        if res.get("refreshed"):
            print(f"🔄 已安全关闭并冷启 {args.bot}（{res['runtime']}）全新空会话 ws={res.get('workspace_id')} pty={res.get('pty')}")
        else:
            print(f"🛌 {args.bot}：{res.get('reason', '无需刷新')}")
    elif res["cleared"]:
        print(f"🧹 已重置 {args.bot}（{res['runtime']}）上下文（/clear）")
    else:
        print(f"🛌 {args.bot}：{res.get('reason', '没有活跃会话')}")
    return 0


if __name__ == "__main__":
    try:
        bridge_env.force_utf8_std()
    except Exception:
        pass
    raise SystemExit(main())
