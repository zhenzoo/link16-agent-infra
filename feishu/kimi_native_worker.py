#!/usr/bin/env python3
"""Native Kimi TUI plus a versioned, session-pinned public-event observer."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import a2a_anti_loop
import agent_runtime
import bridge_injection
import turn_delivery_guard
import session_work
from kimi_events import KimiEvents, WIRE_VERSION


class StartupProgress:
    """Small, sanitized startup receipt shared with the Feishu bridge."""

    def __init__(self, state_dir, bot, profile, cwd, startup_id=None):
        self.path = Path(state_dir) / f"bridge-kimi-ready-{bot}.json"
        self.attempt_path = Path(state_dir) / f"bridge-kimi-startup-{bot}.json"
        self.owns_lock = False
        self.started = time.monotonic()
        self.record = {
            "contract": agent_runtime.KIMI_STARTUP_CONTRACT,
            "bot": bot,
            "profile": profile,
            "cwd": str(cwd),
            "worker_pid": os.getpid(),
            "startup_id": startup_id or uuid.uuid4().hex,
        }

    def update(self, stage, detail, *, begin=False, **extra):
        self.record.update(
            stage=stage,
            detail=detail,
            ts=time.time(),
            elapsed_sec=round(time.monotonic() - self.started, 2),
            **extra,
        )
        # A late lazy-binding update from an old owner cannot overwrite a newer
        # failed attempt that the bridge is currently waiting for.
        with bridge_injection.injection_lock(self.path.parent, "kimi-startup", self.record["bot"]):
            try:
                current = json.loads(self.attempt_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                current = {}
            if begin or current.get("startup_id") in (None, self.record["startup_id"]):
                bridge_injection.atomic_write_json(self.attempt_path, self.record)
        if self.owns_lock:
            bridge_injection.atomic_write_json(self.path, self.record)

    @contextmanager
    def claim(self, lock):
        with lock:
            self.owns_lock = True
            try:
                yield
            except Exception as exc:
                self.update("failed", _startup_failure_detail(exc), error_type=type(exc).__name__)
                raise
            finally:
                self.owns_lock = False


def _startup_failure_detail(exc):
    """Return a useful cause without persisting raw model output or secrets."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "启动失败：Kimi 原生会话目录查询在 30 秒内没有完成"
    if isinstance(exc, TimeoutError):
        return "启动失败：已有 Kimi worker 占用这个 bot，请先关闭旧会话"
    if isinstance(exc, RuntimeError) and "session" in str(exc).lower():
        return "启动失败：Kimi 原生会话未就位，请检查原生终端与 session list"
    if isinstance(exc, FileNotFoundError):
        return "启动失败：找不到 Kimi 启动所需的本机文件"
    return f"启动失败：Kimi worker 在就绪前退出（{type(exc).__name__}）"


def _append(path, record):
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def find_wire(home, session):
    if not re.fullmatch(r"session_[a-zA-Z0-9-]+", str(session)):
        raise ValueError("invalid Kimi session id")
    matches = list((Path(home) / "sessions").glob(f"*/{session}/agents/main/wire.jsonl"))
    if len(matches) != 1:
        raise ValueError("Kimi session must resolve to exactly one main journal")
    root = Path(home).resolve()
    matches[0].resolve().relative_to(root)
    return matches[0]


def native_session_ids(profile, cwd):
    """List native session IDs without making a model request."""
    command = agent_runtime.standalone_worker_cmd(
        profile, provider_args=["session", "list", "--cwd", str(cwd), "--json"],
    )
    result = subprocess.run(
        [agent_runtime.resolve_shell(), "-lc", command], cwd=cwd,
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    if result.returncode:
        raise RuntimeError("Kimi native session listing failed")
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Kimi native session listing returned invalid JSON") from exc
    if not isinstance(rows, list):
        raise RuntimeError("Kimi native session listing returned an invalid result")
    return {row["id"] for row in rows if isinstance(row, dict) and row.get("id")}


def bind_new_session(bot, profile, cwd, state_dir, before_ids):
    """Bind a lazy native session after the first real prompt, from Wire byte zero."""
    candidates = native_session_ids(profile.name, cwd) - before_ids
    if len(candidates) > 1:
        raise RuntimeError("Kimi native TUI created ambiguous session candidates")
    if not candidates:
        return None
    session = next(iter(candidates))
    try:
        wire = find_wire(profile.home_path, session)
    except ValueError:
        return None
    binding = {"session": session, "profile": profile.name, "cwd": str(cwd),
               "initial_offset": 0}
    bridge_injection.atomic_write_json(
        Path(state_dir) / f"bridge-kimi-thread-{bot}.json", binding,
    )
    return binding, wire


def ensure_workspace_trust(home, cwd, *, workspace_key=None):
    """Provision the chosen bot workspace using Kimi's documented local store.

    Same boundary as Codex project-trust seeding: only the selected profile and
    exact bot cwd, never parents or all folders. Existing records are preserved.
    Mirrors canonicalWorkspaceRoot/encodeWorkDirKey and TrustRecord upstream.
    """
    root = str(Path(cwd).resolve()).replace("\\", "/").rstrip("/")
    if re.match(r"^[A-Za-z]:/|^//", root):
        root = root.lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", root.rsplit("/", 1)[-1].lower()).strip("-")[:40].strip("-")
    if slug in {"", ".", ".."}:
        slug = "workspace"
    key = f"wd_{slug}_{hashlib.sha256(root.encode()).hexdigest()[:12]}"
    # Kimi 0.38.0 uses the native workspace directory key; newer upstream
    # canonicalizes Windows casing. Prefer the key from the actual native
    # session over recomputing a potentially newer schema on an older binary.
    if workspace_key is not None:
        if not re.fullmatch(r"wd_[a-z0-9._-]+_[0-9a-f]{12}", workspace_key):
            raise ValueError("invalid native Kimi workspace key")
        key = workspace_key
    target = Path(home) / "workspace-trust" / key
    if target.exists():
        existing = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(existing, dict) or not existing.get("root"):
            raise ValueError("existing Kimi workspace trust record is invalid")
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    bridge_injection.atomic_write_json(target, {"root": root, "trustedAt": int(time.time() * 1000)})
    return target


class WireObserver:
    """Replay only for state reconstruction, publish only new pinned records.

    The cursor commits after durable outbox append. Stable source IDs recover
    the append-before-cursor crash window without duplicating final answers.
    """
    def __init__(self, *, bot, session, wire, state_dir, cwd, initial_offset=0):
        self.bot, self.session = bot, session
        self.wire, self.state_dir = Path(wire), Path(state_dir)
        self.initial_offset = initial_offset
        self.reducer = KimiEvents(session, cwd)
        self.outbox = self.state_dir / f"bridge-outbox-{bot}.jsonl"
        self.checkpoint = self.state_dir / f"bridge-kimi-cursor-{bot}.json"
        self.position = 0
        self.committed = initial_offset
        self.published = set()
        self.delivered_turn_keys = set()
        self.timer_history = {}
        self.saved_routes = {}
        self.turn_offset = None
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if self.checkpoint.exists():
            state = json.loads(self.checkpoint.read_text(encoding="utf-8"))
            if state.get("session") == session:
                self.committed = max(initial_offset, int(state["offset"]))
        if self.outbox.exists():
            with self.outbox.open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if item.get("session") == session and item.get("source_event_id"):
                        self.published.add(item["source_event_id"])
                        if item.get("kind") == "progress" and not item.get("steps"):
                            self.saved_routes[item["source_event_id"]] = {
                                "route": item.get("route"), "kimi_prompt_gate": item.get("kimi_prompt_gate"),
                            }
                        diagnostic = item.get("kimi_diagnostic") or {}
                        if diagnostic.get("timer"):
                            self.timer_history.setdefault(diagnostic["offset"], []).append(diagnostic)

    def poll(self, *, now=None):
        if self.wire.stat().st_size < max(self.position, self.committed):
            raise ValueError("Kimi journal truncated; refusing to replay as new")
        count = 0
        with self.wire.open("rb") as handle:
            handle.seek(self.position)
            while True:
                start = handle.tell()
                line = handle.readline()
                if not line or not line.endswith(b"\n"):
                    break
                end = handle.tell()
                # Corrupt completed records fail visibly; a partially flushed
                # trailing line waits for the next poll without moving the cursor.
                record = json.loads(line)
                records = self.reducer.consume(record, start)
                if (record.get("type") == "turn.prompt" and record.get("agentId") == "main"
                        and self.reducer.route):
                    self.turn_offset = start
                    route = self.reducer.route
                    # Reconstruct the hook identity on replay too. Otherwise
                    # observer restart silently replaces it with a byte-offset key.
                    saved = self.saved_routes.get(f"kimi:{self.session}:{start}:0", {})
                    if saved.get("route"):
                        route.update(saved["route"])
                        if saved.get("kimi_prompt_gate"):
                            route["workline_gate"] = saved["kimi_prompt_gate"]
                    else:
                        pending = session_work.turn_for_prompt(
                            self.bot, self.reducer.prompt_digest, self.state_dir,
                        )
                        if pending:
                            route["turn_key"] = pending["turn_key"]
                            route["workline_gate"] = session_work.GATE_CONTRACT
                    self.reducer.turn = route["turn_key"]
                    self.reducer.accumulator.turn = route["turn_key"]
                    if end > self.committed:
                        turn_delivery_guard.activate(
                            self.state_dir, self.bot, route, session=self.session,
                            now=route["started_at"], turn_key=route["turn_key"],
                            metadata={"workline_gate": route["workline_gate"]} if route.get("workline_gate") else None,
                            preserve_higher_priority=True,
                        )
                # Timed notices have no source Wire row. Reinsert the durable
                # notices immediately after their request to reconstruct ACK IDs
                # and recovery state across a restart, without sending history.
                for diagnostic in self.timer_history.get(start, []):
                    self.reducer.diagnostic(start, diagnostic["phase"], diagnostic["label"], timer=True)
                    self.reducer.diagnostics.alerted = True
                if end > self.committed:
                    for index, public in enumerate(records):
                        if record.get("type") == "turn.prompt" and self.reducer.route:
                            public["route"] = dict(self.reducer.route)
                            public["root_turn"] = self.reducer.turn
                            public["turn"] = self.reducer.turn
                            # Empty receipt has no model-authored content. Do
                            # not let it block later infrastructure diagnostics
                            # behind an LM decision that needs the stalled request.
                            if not public.get("steps"):
                                gate = public["route"].pop("workline_gate", None)
                                if gate:
                                    public["kimi_prompt_gate"] = gate
                        identity = f"kimi:{self.session}:{start}:{index}"
                        failed_turn = (public.get("kind") == "answer" and record.get("type") == "turn.ended"
                                       and record.get("reason") in {"failed", "cancelled", "blocked"})
                        if failed_turn:
                            public["route"]["workline_gate"] = session_work.GATE_CONTRACT
                        if identity not in self.published:
                            pub_route = public.get("route")
                            pub_tk = str((pub_route or {}).get("turn_key") or "") if isinstance(pub_route, dict) else ""
                            is_wakeup = bool((pub_route or {}).get("internal_wakeup")) if isinstance(pub_route, dict) else False
                            is_wakeup = is_wakeup or (bool(pub_tk) and pub_tk in self.delivered_turn_keys)
                            if (
                                public.get("kind") == "answer"
                                and not failed_turn
                                and a2a_anti_loop.should_suppress_no_reply(
                                    public.get("text"), pub_route, internal_wakeup=is_wakeup
                                )
                            ):
                                reason = (
                                    "internal_wakeup_no_reply"
                                    if (is_wakeup and a2a_anti_loop.is_p2a_route(pub_route))
                                    else "explicit_no_reply"
                                )
                                a2a_anti_loop.record_audit(
                                    self.state_dir,
                                    self.bot,
                                    event="no_reply_suppressed",
                                    route=pub_route,
                                    reason=reason,
                                    text=str(public.get("text") or ""),
                                    runtime="kimi",
                                )
                                self.published.add(identity)
                            else:
                                if (
                                    public.get("kind") == "answer"
                                    and not failed_turn
                                    and a2a_anti_loop.should_block_p2a_no_reply(
                                        public.get("text"), pub_route, internal_wakeup=is_wakeup
                                    )
                                ):
                                    a2a_anti_loop.record_audit(
                                        self.state_dir,
                                        self.bot,
                                        event="p2a_no_reply_blocked",
                                        route=pub_route,
                                        reason="p2a_no_reply_forbidden",
                                        text=str(public.get("text") or ""),
                                        runtime="kimi",
                                    )
                                    public["text"] = a2a_anti_loop.P2A_NO_REPLY_FALLBACK_ALERT
                                public.update(source_event_id=identity, ts=int(record.get("time", 0) / 1000))
                                _append(self.outbox, public)
                                if public.get("kind") == "answer" and pub_tk:
                                    self.delivered_turn_keys.add(pub_tk)
                                self.published.add(identity)
                                count += 1
                        if public.get("kind") == "answer":
                            if failed_turn:
                                for _ in range(2):
                                    session_work.request_stop_repair(
                                        self.bot, public["route"]["turn_key"], state_dir=self.state_dir,
                                    )
                            turn_delivery_guard.compare_and_clear(
                                self.state_dir, self.bot, public["route"]["turn_key"],
                            )
                    bridge_injection.atomic_write_json(
                        self.checkpoint, {"session": self.session, "offset": end,
                                          "protocol_version": WIRE_VERSION},
                    )
                    self.committed = end
                self.position = end
        # Complete the journal scan first: old waits followed by a response or
        # terminal event must never generate a fresh timeout warning on restart.
        active = turn_delivery_guard.read_route(self.state_dir, self.bot)
        if (self.turn_offset is not None and self.turn_offset >= self.initial_offset
                and self.committed > self.initial_offset and active.get("active")
                and active.get("turn_key") == self.reducer.turn):
            failed_id = f"kimi:{self.session}:{self.reducer.turn}:observer-failed:False"
            restored_id = f"kimi:{self.session}:{self.reducer.turn}:observer-restored"
            if failed_id in self.published and restored_id not in self.published:
                public = self.reducer.diagnostic(self.committed, "observer-restored",
                    "🟢 本地 Kimi 日志观察器已恢复读取和回传；任务是否完成仍以原生结果为准。")
                public.update(source_event_id=restored_id, ts=time.time() if now is None else now)
                _append(self.outbox, public)
                self.published.add(restored_id)
                count += 1
            public = self.reducer.waiting(time.time() if now is None else now)
            if public:
                diagnostic = public["kimi_diagnostic"]
                identity = f"kimi:{self.session}:wait:{diagnostic['offset']}:{diagnostic['phase']}"
                if identity not in self.published:
                    public.update(source_event_id=identity, ts=time.time() if now is None else now)
                    _append(self.outbox, public)
                    self.published.add(identity)
                    count += 1
        return count

    def report_failure(self, *, terminal=False, error=None):
        """Report lost observation without declaring that a live TUI has ended."""
        if self.reducer.closed or not self.reducer.route or self.committed <= self.initial_offset:
            # Version/JSON failure can precede turn.prompt. Only an active hook
            # stamped with this exact native session may supply the missing route.
            route = turn_delivery_guard.read_route(self.state_dir, self.bot)
            if not error or not route.get("active") or route.get("session") != self.session:
                return
            self.reducer.route = route
            self.reducer.turn = route["turn_key"]
            self.reducer.accumulator.turn = route["turn_key"]
        identity = f"kimi:{self.session}:{self.reducer.turn}:observer-failed:{terminal}"
        if identity not in self.published:
            if isinstance(error, json.JSONDecodeError):
                detail = "本机 Kimi Wire 日志有一条完整记录不是合法 JSON"
            elif isinstance(error, FileNotFoundError):
                detail = "本机绑定的 Kimi Wire 日志文件已不存在"
            elif isinstance(error, PermissionError):
                detail = "本机观察器没有权限读取日志或写入回传记录"
            elif isinstance(error, ValueError) and "version" in str(error):
                detail = "本机 Kimi Wire 协议版本与桥适配版本不兼容"
            elif isinstance(error, ValueError) and "truncated" in str(error):
                detail = "本机 Kimi Wire 日志被截短，已停止重放以防重复回复"
            elif isinstance(error, OSError):
                detail = "本机观察器读写日志／回传文件失败"
            else:
                detail = "本机 Kimi 日志观察器中断，具体原因尚未由安全字段确认"
            record = {
                "kind": "answer", "runtime": "kimi", "session": self.session,
                "anchor": self.reducer.turn, "route": dict(self.reducer.route),
                "text": f"❌ {detail}。本轮结果尚未确认；这是本地回传链路问题，不能据此判定模型失败。",
            }
            if not terminal:
                record = self.reducer.diagnostic(
                    self.committed, "observer-failed",
                    f"🔴 {detail}。本地回传监督器将重启观察器；原生会话仍可继续工作，结果尚未确认。",
                )
            record.update(source_event_id=identity, ts=time.time())
            _append(self.outbox, record)
            self.published.add(identity)
        if terminal:
            turn_delivery_guard.compare_and_clear(self.state_dir, self.bot, self.reducer.turn)


def handoff_source(bot, profile, cwd, state_dir):
    """Resolve history from the exact live binding, never a newest-file search."""
    spec = agent_runtime.profile_spec(profile)
    pointer = Path(state_dir) / f"bridge-kimi-thread-{bot}.json"
    binding = json.loads(pointer.read_text(encoding="utf-8"))
    if (spec.runtime != "kimi" or binding.get("closed") or binding.get("profile") != profile
            or Path(binding.get("cwd", "")).resolve() != Path(cwd).resolve()):
        raise ValueError("Kimi handoff binding does not match the active profile/workspace")
    wire = find_wire(spec.home_path, binding["session"])
    return {"transcript": str(wire), "session_id": binding["session"], "transcript_runtime": "kimi"}


def start_or_resume(bot, profile, cwd, state_dir, progress=None):
    spec = agent_runtime.profile_spec(profile)
    if spec.runtime != "kimi":
        raise ValueError("Kimi worker requires a Kimi profile")
    pointer = Path(state_dir) / f"bridge-kimi-thread-{bot}.json"
    previous = json.loads(pointer.read_text(encoding="utf-8")) if pointer.exists() else None
    if (previous and not previous.get("closed") and previous.get("profile") == profile
            and previous.get("cwd") == str(cwd)):
        if progress:
            progress.update("session_found", "已找到 Kimi 会话，正在重新连接")
        wire = find_wire(spec.home_path, previous["session"])
        return previous, wire, set()
    if progress:
        progress.update("opening_native", "正在打开原生终端并建立可恢复会话")
    return None, None, native_session_ids(profile, cwd)


def observe(args):
    """Independent producer; restarting this process never terminates the TUI."""
    state_dir, cwd = Path(args.state_dir).resolve(), Path(args.cwd).resolve()
    profile = agent_runtime.profile_from_env()
    with bridge_injection.ProcessFileLock(
        bridge_injection.lock_path(state_dir, "observer", args.bot), timeout=0,
    ):
        source = handoff_source(args.bot, profile.name, cwd, state_dir)
        binding = json.loads((state_dir / f"bridge-kimi-thread-{args.bot}.json").read_text(encoding="utf-8"))
        observer = WireObserver(bot=args.bot, session=binding["session"], wire=source["transcript"],
                                state_dir=state_dir, cwd=cwd, initial_offset=binding["initial_offset"])
        try:
            while True:
                observer.poll()
                time.sleep(0.2)
        except Exception as exc:
            observer.report_failure(error=exc)
            raise


def clear_marker_path(state_dir, bot):
    return Path(state_dir) / f"bridge-kimi-clear-{bot}.json"


def request_session_rebind(state_dir, bot, *, previous_session=None):
    payload = {"bot": bot, "previous_session": previous_session or "", "ts": time.time()}
    bridge_injection.atomic_write_json(clear_marker_path(state_dir, bot), payload)
    return payload


def supervise(native, command, log, bind=None, check_rebind=None):
    """Restart a failed observer; lazy sessions bind after the first real prompt."""
    child, next_start, delay = None, 0, 2
    bound = bind is None
    next_bind = 0
    next_rebind = 0
    try:
        while native.poll() is None:
            try:
                now = time.monotonic()
                if not bound and now >= next_bind:
                    bound = bool(bind())
                    next_bind = now + 1
                if bound and check_rebind is not None and now >= next_rebind:
                    next_rebind = now + 1
                    if check_rebind():
                        if child is not None and child.poll() is None:
                            child.terminate()
                            try:
                                child.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                child.kill()
                        child = None
                        next_start = 0
                        delay = 2
                if bound and (child is None or child.poll() is not None) and now >= next_start:
                    try:
                        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                                 stderr=subprocess.STDOUT)
                    except OSError:
                        child = None
                    next_start = now + delay
                    delay = min(delay * 2, 30)
                time.sleep(0.2)
            except KeyboardInterrupt:
                # Only the native TUI interprets Ctrl-C as cancellation or exit.
                continue
        # Let the native process flush any final journal records before the
        # observer is stopped and the exit supervisor reads the remaining tail.
        time.sleep(0.3)
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            child.wait(timeout=5)


def _record_native_exit(state_dir, bot, native, session, *, started, attempt, recovery, outcome):
    record = {
        "schema": "kimi-native-exit-v1",
        "ts": time.time(),
        "bot": bot,
        "session": session,
        "native_pid": native.pid,
        "exit_code": native.returncode,
        "uptime_sec": round(time.monotonic() - started, 3),
        "attempt": attempt,
        "recovery": recovery,
        "outcome": outcome,
    }
    _append(Path(state_dir) / f"bridge-kimi-exits-{bot}.jsonl", record)
    return record


def _native_recovery_prompt(bot, exit_code, route, recovery_id):
    envelope = turn_delivery_guard.envelope_fields(route)
    return (
        f"【Link16 自动恢复 recovery={recovery_id}】"
        f"Kimi 原生进程意外退出（exit={exit_code}），现已恢复同一个 session。"
        "不要重放最后一个工具调用或命令；先用只读检查确认它是否已经生效，并核对当前计划恢复点，"
        "再从未完成步骤继续。向主人简报本次退出与恢复结果。"
        f" [飞书 from=watchdog:kimi-native-recovery to={bot} via=自动恢复 · {envelope}]"
    )


def _observer_after_native_exit(args, state_dir, cwd, binding, wire, *, terminal=False):
    if binding is None:
        return None
    with bridge_injection.ProcessFileLock(
        bridge_injection.lock_path(state_dir, "observer", args.bot), timeout=2,
    ):
        observer = WireObserver(bot=args.bot, session=binding["session"], wire=wire,
                                state_dir=state_dir, cwd=cwd,
                                initial_offset=binding["initial_offset"])
        try:
            observer.poll()
            if terminal and not observer.reducer.closed:
                observer.report_failure(terminal=True)
        except Exception:
            if terminal:
                observer.report_failure(terminal=True)
            raise
        return observer


def _native_screen_baseline(state_dir, bot):
    try:
        pty = os.environ.get("WMUX_PTY_ID")
        if not pty:
            session = json.loads(
                (Path(state_dir) / f"bridge-session-{bot}.json").read_text(encoding="utf-8"),
            )
            pty = session["pty"]
        if not pty:
            return None
        import feishu_bridge as fb
        screen = fb.read_screen(pty, tail=None)
        return hashlib.sha256(screen.encode("utf-8")).hexdigest()
    except (OSError, ValueError, KeyError, RuntimeError):
        return None


def run(args):
    state_dir, cwd = Path(args.state_dir).resolve(), Path(args.cwd).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    profile_name = str(os.environ.get(agent_runtime.PROFILE_ENV) or "").strip()
    progress = StartupProgress(state_dir, args.bot, profile_name, cwd, getattr(args, "startup_id", None))
    progress.update("worker_started", "启动命令已执行，正在检查 Kimi 会话", begin=True)
    try:
        profile = agent_runtime.profile_from_env()
        with progress.claim(bridge_injection.ProcessFileLock(
            bridge_injection.lock_path(state_dir, "kimi-worker", args.bot), timeout=0,
        )):
            progress.update("worker_started", "已取得 Kimi worker 占用，正在检查会话")
            binding, wire, before_ids = start_or_resume(
                args.bot, profile.name, cwd, state_dir, progress=progress)
            ensure_workspace_trust(profile.home_path, cwd)
            observer_command = [sys.executable, str(Path(__file__).resolve()), "--observe-only",
                                "--bot", args.bot, "--cwd", str(cwd), "--state-dir", str(state_dir)]
            session_accepted = False

            def accept_binding(result):
                nonlocal binding, wire, session_accepted
                if result is None:
                    return False
                binding, wire = result
                ensure_workspace_trust(
                    profile.home_path, cwd, workspace_key=wire.parents[3].name,
                )
                with wire.open("rb") as handle:
                    KimiEvents(binding["session"], cwd).consume(json.loads(handle.readline()), 0)
                progress.update("session_ready", "Kimi 原生终端与会话已绑定",
                                session=binding["session"])
                session_accepted = True
                return True

            with (state_dir / f"bridge-kimi-observer-{args.bot}.log").open("a", encoding="utf-8") as log, \
                    (state_dir / f"bridge-kimi-native-{args.bot}.log").open("a", encoding="utf-8") as native_log:
                crashes = []
                recovery_required = False
                recovery_route = None
                blocked_recovery_turn = None
                previous_exit = None
                while True:
                    started = time.monotonic()
                    import model_catalog
                    kimi_model_args = model_catalog.bot_launch_args(state_dir, args.bot, "kimi", profile.name)
                    command = agent_runtime.standalone_worker_cmd(
                        profile.name,
                        provider_args=kimi_model_args + (["--session", binding["session"]] if binding else []),
                        extra_env={
                            "FEISHU_BRIDGE_SESSION": args.bot,
                            "FEISHU_BRIDGE_OUTBOX_DIR": str(state_dir),
                            "KIMI_CODE_WATCH": "0",
                        },
                    )
                    screen_baseline = _native_screen_baseline(state_dir, args.bot)
                    native = subprocess.Popen(
                        [agent_runtime.resolve_shell(), "-lc", command], cwd=cwd, stderr=native_log,
                    )
                    if binding is not None and not session_accepted:
                        accept_binding((binding, wire))
                    progress.update(
                        "ready", "Kimi 原生终端已启动，正在确认输入框",
                        session=(binding or {}).get("session"), native_pid=native.pid,
                        wire_version=WIRE_VERSION, cli_version=agent_runtime.cli_version("kimi"),
                        recovery=recovery_required, previous_exit=previous_exit,
                        previous_screen_sha256=screen_baseline,
                    )
                    if recovery_required:
                        handed = bridge_injection.inject_bot_prompt(
                            args.bot,
                            _native_recovery_prompt(
                                args.bot, previous_exit, recovery_route, uuid.uuid4().hex[:12],
                            ),
                            wait_ready=True,
                        )
                        if not handed.get("ok"):
                            blocked_recovery_turn = recovery_route.get("turn_key")
                            _observer_after_native_exit(
                                args, state_dir, cwd, binding, wire, terminal=True,
                            )
                            progress.update(
                                "native_recovery_degraded",
                                f"Kimi 原会话恢复提示未确认；新原生进程仍受监督：{handed.get('error')}",
                                exit_code=native.returncode,
                            )
                    known_ids = set(before_ids or ())
                    if binding and binding.get("session"):
                        known_ids.add(binding["session"])

                    def rebind_after_clear():
                        nonlocal known_ids
                        marker = clear_marker_path(state_dir, args.bot)
                        if not marker.is_file():
                            return False
                        current_ids = set(known_ids)
                        if binding and binding.get("session"):
                            current_ids.add(binding["session"])
                        result = bind_new_session(args.bot, profile, cwd, state_dir, current_ids)
                        if result is None:
                            return False
                        if not accept_binding(result):
                            return False
                        known_ids.add(result[0]["session"])
                        try:
                            marker.unlink()
                        except OSError:
                            pass
                        return True

                    supervise(
                        native, observer_command, log,
                        bind=(None if binding is not None else lambda: accept_binding(
                            bind_new_session(args.bot, profile, cwd, state_dir, before_ids)
                        )),
                        check_rebind=rebind_after_clear,
                    )
                    observer = _observer_after_native_exit(args, state_dir, cwd, binding, wire)
                    recovery_required = bool(
                        observer and not observer.reducer.closed and observer.reducer.route
                        and observer.reducer.turn != blocked_recovery_turn,
                    )
                    recovery_route = dict(observer.reducer.route) if recovery_required else None
                    previous_exit = native.returncode
                    if time.monotonic() - started >= 300:
                        crashes = []
                    crashes.append(time.monotonic())
                    outcome = "crash_loop_stopped" if len(crashes) >= 3 else "restart_scheduled"
                    _record_native_exit(
                        state_dir, args.bot, native, (binding or {}).get("session"), started=started,
                        attempt=len(crashes), recovery=recovery_required, outcome=outcome,
                    )
                    if len(crashes) >= 3:
                        if observer and not observer.reducer.closed:
                            observer.report_failure(terminal=True)
                        progress.update(
                            "failed", "Kimi 原生进程未稳定运行 5 分钟而连续退出 3 次，已停止自动恢复",
                            exit_code=native.returncode,
                        )
                        return native.returncode or 1
                    progress.update(
                        "native_restart", "Kimi 原生进程退出，准备恢复原会话",
                        session=(binding or {}).get("session"), native_pid=native.pid,
                        exit_code=native.returncode, recovery=recovery_required,
                    )
                    time.sleep(min(2 ** (len(crashes) - 1), 5))
    except Exception as exc:
        progress.update("failed", _startup_failure_detail(exc), error_type=type(exc).__name__)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bot", required=True)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--startup-id", default=None)
    parser.add_argument("--observe-only", action="store_true", help="Observe the pinned native session; do not launch a TUI")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.bot):
        parser.error("invalid bot name")
    try:
        return observe(args) if args.observe_only else run(args)
    except Exception as exc:
        # Native journals hold details locally. Never print raw errors that can
        # embed model responses, tool arguments or credentials.
        print(f"Kimi bridge startup/observer failed ({type(exc).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
