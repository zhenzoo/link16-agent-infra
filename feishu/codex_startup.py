"""Local Codex startup receipts: observe TUI RPC, never infer readiness from text."""
from __future__ import annotations

import json
from itertools import product
import os
from pathlib import Path
import threading
import time
from collections import deque

from bridge_injection import atomic_write_json, ProcessFileLock
from bridge_events import normalize_codex_notification

CONTRACT = "codex-startup-v2"
STARTUP_TIMEOUT_SEC = 60
ACCOUNT_DISCOVERY_ATTEMPTS = 3


def recovery_action(draft, process_tree, worker_seen):
    """Select the only permitted terminal write for one failed startup."""
    if worker_seen:
        return None
    if process_tree == "leaf":
        if draft == "owned":
            return "enter"
        if draft in ("empty", "rejected"):
            return "launch"
    if process_tree == "shells" and draft == "rejected":
        return "launch"
    return None


def verify_recovery_contract():
    """Check the loaded decision function against the complete allowed relation."""
    permitted = {
        ("owned", "leaf", False): "enter",
        ("empty", "leaf", False): "launch",
        ("rejected", "leaf", False): "launch",
        ("rejected", "shells", False): "launch",
    }
    for state in product(("owned", "empty", "rejected", "other"),
                         ("leaf", "shells", "unverified"), (False, True)):
        if recovery_action(*state) != permitted.get(state):
            raise RuntimeError(f"Codex 启动恢复规则未通过有限状态核验：{state}。停止启动。")


def state_path(state_dir, bot, kind="startup"):
    return Path(state_dir) / f"bridge-codex-app-{kind}-{bot}.json"


def read_state(path):
    try:
        path = Path(path)
        if not path.exists():
            return {}
        # Match the writer's small replace lock: Windows readers otherwise
        # briefly deny ReplaceFile while the JSON handle is open.
        with ProcessFileLock(path.with_name(f".{path.name}.write.lck"), timeout=1):
            value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TimeoutError):
        return {}


def process_alive(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
            finally:
                kernel.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def matches(record, *, bot, startup_id=None, since=0):
    if record.get("contract") != CONTRACT or record.get("bot") != bot:
        return False
    if not record.get("startup_id"):
        return False
    if startup_id is not None:
        return record["startup_id"] == startup_id
    try:
        return float(record.get("ts", 0)) >= since
    except (ValueError, TypeError):
        return False


def ready(record, *, bot, startup_id=None, since=0):
    return (matches(record, bot=bot, startup_id=startup_id, since=since)
            and record.get("stage") == "ready"
            and record.get("source") in {"thread/start", "thread/resume"}
            and bool(record.get("thread_id"))
            and all(process_alive(record.get(key)) for key in ("worker_pid", "tui_pid", "observer_pid")))


class StartupProgress:
    def __init__(self, state_dir, bot, startup_id, cwd, profile):
        self.state_dir, self.bot = Path(state_dir), bot
        self.started = time.monotonic()
        self.record = dict(contract=CONTRACT, bot=bot, startup_id=startup_id,
                           worker_pid=os.getpid(), cwd=str(cwd), profile=profile)
        self.lock = threading.RLock()
        self.terminal = True

    def update(self, stage, detail, **extra):
        with self.lock:
            self.record.update(stage=stage, detail=detail, ts=time.time(),
                               elapsed_sec=round(time.monotonic() - self.started, 2), **extra)
            atomic_write_json(state_path(self.state_dir, self.bot), self.record)
            with (self.state_dir / f"codex-startup-{self.bot}.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(self.record, ensure_ascii=False) + "\n")
            if self.terminal:
                print(f"[Link16 +{self.record['elapsed_sec']:g}s] {detail}", flush=True)


def is_auxiliary_thread(thread, request_params=None) -> bool:
    thread = thread if isinstance(thread, dict) else {}
    params = request_params if isinstance(request_params, dict) else {}
    if thread.get("ephemeral") is True or params.get("ephemeral") is True:
        return True
    if thread.get("forkedFromId") or thread.get("parentThreadId") or thread.get("attachedToThreadId"):
        return True
    if isinstance(thread.get("source"), dict):
        return True
    if thread.get("canAcceptDirectInput") is False:
        return True
    if thread.get("agentRole") or thread.get("agentNickname"):
        return True
    if params.get("serviceName"):
        return True
    for holder in (thread, params):
        thread_source = holder.get("threadSource")
        if isinstance(thread_source, str) and thread_source.strip() and thread_source.strip() != "user":
            return True
    start_source = params.get("sessionStartSource")
    if isinstance(start_source, str) and start_source.strip() and start_source.strip() not in {"startup", "clear"}:
        return True
    return False


class TuiGateway:
    """Forward native frames, optionally override new-turn effort, and correlate receipts.

    before_session runs before the successful response reaches the TUI, allowing
    the independent observer to bind to this exact stream without losing turn 1.
    No prompts, tool arguments, credentials or raw notifications are persisted.
    """
    def __init__(self, upstream_url, before_session, on_request=None, turn_modifier=None,
                 on_turn_accepted=None, on_turn_result=None, on_retry=None, on_session_change=None):
        self.upstream_url = upstream_url
        self.before_session = before_session
        self.on_request = on_request or (lambda method: None)
        self.turn_modifier = turn_modifier or (lambda raw: raw)
        self.on_turn_accepted = on_turn_accepted or (lambda effort, turn_id: None)
        self.on_turn_result = on_turn_result or (lambda request, turn_id: None)
        self.on_retry = on_retry or (lambda method, attempt, limit: None)
        self.on_session_change = on_session_change or (lambda method, thread: None)
        self.account_retries = 0
        self.route_exhausted = False
        self.turn_requested = threading.Event()
        self.session_requested = threading.Event()
        self.attached = threading.Event()
        self.failed = threading.Event()
        self.error = ""
        self.session = {}
        self.server = None
        self.thread_info = None
        self.events = deque()
        self.next_seq = 1
        self.condition = threading.Condition()
        self.stopped = False
        self.event_client_lock = threading.Lock()

    def fail(self, message):
        with self.condition:
            if not self.attached.is_set() and not self.failed.is_set():
                self.error = message
                self.failed.set()

    def start(self):
        from websockets.sync.server import serve
        self.server = serve(self._handle, "127.0.0.1", 0, max_size=None)
        self.url = f"ws://127.0.0.1:{self.server.socket.getsockname()[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.url

    def close(self):
        with self.condition:
            self.stopped = True
            self.condition.notify_all()
        if self.server:
            self.server.shutdown()

    def _set_session(self, thread):
        with self.condition:
            self.thread_info = {"id": thread["id"], "cwd": thread["cwd"]}
            self.condition.notify_all()

    def _targets_active_thread(self, params) -> bool:
        target = (params or {}).get("threadId")
        with self.condition:
            current = (self.thread_info or {}).get("id")
        return not target or not current or target == current

    def _mirror(self, message):
        if not self.thread_info:
            return
        event = normalize_codex_notification(message, self.thread_info["id"],
                                             workspace_root=Path(self.thread_info["cwd"]))
        if not event:
            return
        with self.condition:
            # Retain unacknowledged, allowlisted events across observer restarts.
            # Never retain raw reasoning, requests, tool input or tool output.
            if len(self.events) >= 4096:
                raise RuntimeError("飞书观察者未消费事件，回传队列已满")
            self.events.append((self.next_seq, event))
            self.next_seq += 1
            self.condition.notify_all()

    def _switch_session(self, method, thread):
        new_id = thread.get("id")
        if not new_id:
            return False
        with self.condition:
            old_id = (self.thread_info or {}).get("id")
            cwd = thread.get("cwd") or (self.thread_info or {}).get("cwd") or ""
            if new_id == old_id:
                return False
            updated = {"id": new_id, "cwd": cwd}
            self.thread_info = updated
            self.session = {"source": method, "thread_id": new_id}
            if len(self.events) >= 4096:
                raise RuntimeError("飞书观察者未消费事件，回传队列已满")
            self.events.append((self.next_seq, {"_control": "session_switch", "thread": updated.copy()}))
            self.next_seq += 1
            self.condition.notify_all()
        try:
            self.on_session_change(method, updated.copy())
        except Exception:
            pass
        return True

    def _handle_events(self, client):
        # The worker owns one observer; a reconnect can replace only a released
        # socket. Native TUI clients never use this private endpoint.
        with self.event_client_lock:
            client.send(json.dumps({"method": "_link16/listening"}))
            with self.condition:
                self.condition.wait_for(lambda: self.thread_info is not None or self.stopped)
                if self.stopped:
                    return
                thread = self.thread_info.copy()
            client.send(json.dumps({"method": "_link16/session", "params": {"thread": thread}}))
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.events or self.stopped, timeout=1)
                    if self.stopped:
                        return
                    if not self.events:
                        # A closed idle observer must release the seat so its
                        # replacement can attach before another model event.
                        if client.close_code is not None:
                            return
                        continue
                    seq, event = self.events[0]
                if isinstance(event, dict) and event.get("_control") == "session_switch":
                    client.send(json.dumps({"method": "_link16/session", "params": {"seq": seq, "thread": event["thread"]}}, ensure_ascii=False))
                else:
                    client.send(json.dumps({"method": "_link16/event", "params": {"seq": seq, "event": event}}, ensure_ascii=False))
                ack = json.loads(client.recv())
                if ack.get("method") != "_link16/ack" or (ack.get("params") or {}).get("seq") != seq:
                    raise RuntimeError("观察者未确认对应事件序号")
                with self.condition:
                    self.events.popleft()

    def _handle(self, client):
        if client.request.path == "/events":
            try:
                self._handle_events(client)
            except Exception:
                pass  # Unacked events remain queued for the supervisor's reconnect.
            return
        from websockets.sync.client import connect
        pending = {}
        pending_turns = {}
        pending_accounts = {}
        try:
            with connect(self.upstream_url, proxy=None, max_size=None, open_timeout=5, close_timeout=2) as upstream:
                def responses():
                    try:
                        for raw in upstream:
                            msg = json.loads(raw)
                            account_request = pending_accounts.pop(msg.get("id"), None)
                            if account_request is not None:
                                error = msg.get("error") or {}
                                # Codex 0.167 account/read can spend 15 seconds on
                                # workspace routing discovery, then abort startup.
                                # Retry only that explicit transient, read-only
                                # failure. Never replay auth refreshes or turns.
                                with self.condition:
                                    route = (not self.session_requested.is_set()
                                             and not self.turn_requested.is_set()
                                             and not self.attached.is_set()
                                             and not self.failed.is_set()
                                             and not self.stopped
                                             and client.close_code is None
                                             and (account_request.get("params") or {}).get("refreshToken", False) is False
                                             and error.get("code") == -32603
                                             and error.get("message") in {
                                                 "workspace routing discovery timed out",
                                                 "workspace routing discovery failed"})
                                    retry = route and self.account_retries < ACCOUNT_DISCOVERY_ATTEMPTS - 1
                                    if route and not retry:
                                        self.route_exhausted = True
                                    if retry:
                                        self.account_retries += 1
                                        attempt = self.account_retries + 1
                                if retry:
                                    pending_accounts[msg["id"]] = account_request
                                    self.on_retry("account/read", attempt, ACCOUNT_DISCOVERY_ATTEMPTS)
                                    time.sleep(.5 * self.account_retries)
                                    upstream.send(json.dumps(account_request))
                                    continue
                                if error:
                                    self.fail("account/read: " + error.get("message", "请求被拒绝"))
                            pending_session = pending.pop(msg.get("id"), None)
                            method, req_params = pending_session if pending_session else (None, None)
                            turn_request = pending_turns.pop(msg.get("id"), None)
                            if turn_request:
                                result = {} if msg.get("error") else msg.get("result") or {}
                                steer = turn_request.get("method") == "turn/steer"
                                turn_id = result.get("turnId") if steer else (result.get("turn") or {}).get("id")
                                if steer and turn_id != (turn_request.get("params") or {}).get("expectedTurnId"):
                                    turn_id = None
                                try:
                                    self.on_turn_result(turn_request, turn_id)
                                    if turn_id and not steer:
                                        from bridge_effort import effective_effort
                                        accepted_effort = effective_effort(turn_request.get("params") or {})
                                        self.on_turn_accepted(accepted_effort, turn_id)
                                except (OSError, ValueError, TimeoutError):
                                    pass
                            session = None
                            if method and not self.attached.is_set():
                                if msg.get("error"):
                                    self.fail(f"{method}: {(msg['error'] or {}).get('message', '请求被拒绝')}")
                                else:
                                    thread = (msg.get("result") or {}).get("thread") or {}
                                    if not is_auxiliary_thread(thread, req_params):
                                        if not thread.get("id") or not thread.get("cwd"):
                                            raise RuntimeError(f"{method} 响应缺少 thread.id/cwd，无法确认会话接入")
                                        self._set_session(thread)
                                        self.before_session(method, thread)
                                        session = {"source": method, "thread_id": thread["id"]}
                            elif method and self.attached.is_set() and not msg.get("error"):
                                thread = (msg.get("result") or {}).get("thread") or {}
                                if thread.get("id") and not is_auxiliary_thread(thread, req_params):
                                    self._switch_session(method, thread)
                            self._mirror(msg)
                            client.send(raw)
                            if session:
                                self.session = session
                                self.attached.set()
                    except Exception as exc:
                        self.fail(str(exc))
                    finally:
                        client.close()
                reader = threading.Thread(target=responses, daemon=True)
                reader.start()
                for raw in client:
                    msg = json.loads(raw)
                    if msg.get("method") == "account/read" and "id" in msg and not self.attached.is_set():
                        pending_accounts[msg["id"]] = msg
                        self.on_request("account/read")
                    if msg.get("method") in {"thread/start", "thread/resume"}:
                        req_params = msg.get("params") or {}
                        if not is_auxiliary_thread(None, req_params):
                            if not self.attached.is_set():
                                if "id" not in msg:
                                    raise RuntimeError("TUI 会话请求缺少 request id")
                                pending[msg["id"]] = (msg["method"], req_params)
                                self.session_requested.set()
                                self.on_request(msg["method"])
                            elif "id" in msg:
                                pending[msg["id"]] = (msg["method"], req_params)
                    if msg.get("method") in ("turn/start", "turn/steer") and self._targets_active_thread(msg.get("params")):
                        self.turn_requested.set()
                        forwarded = self.turn_modifier(raw) if msg["method"] == "turn/start" else raw
                        if "id" in msg:
                            pending_turns[msg["id"]] = json.loads(forwarded)
                        upstream.send(forwarded)
                    else:
                        upstream.send(raw)
        except Exception as exc:
            self.fail(str(exc))
        finally:
            self.fail("TUI 在会话接入完成前断开连接")
