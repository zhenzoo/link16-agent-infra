import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from websockets.sync.client import connect
from websockets.sync.server import serve

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))

import bridge_cron as cron
import bridge_inbox
import codex_startup
import cron_due as due
import kimi_native_worker
import session_clear
import turn_delivery_guard
from tests.test_cron_session_reuse import scene

_REAL_DELIVER = cron._deliver


@pytest.fixture
def clear_scene(scene, monkeypatch):
    due._ALERT_RETRY_AFTER.clear()
    s = scene
    s.fb.bridge_inbox = bridge_inbox
    s.fb.load_owner = Mock(return_value="owner")
    s.fb.load_session = Mock(side_effect=lambda name: json.loads(s.path.read_text()) if s.path.exists() else {})
    s.fb.wmux_session.workspaces = Mock(side_effect=lambda: [
        {"id": "old", "name": "bot-target", "ptyIds": ["pty"]}] if s.path.exists() else [])
    s.fb.bridge_outbox.picker_load = Mock(return_value=None)
    s.fb.wmux = Mock(side_effect=lambda *args: s.events.append(("wmux",) + args))
    s.fb._send_owner_card_message = Mock(return_value="alert-id")
    s.fb._send_text_message = Mock(side_effect=AssertionError("owner cron alert must use interactive card"))
    s.bot.update(app_id="test", app_secret="test", cwd=str(s.fb.STATE_DIR))
    s.job.update(name="daily-clear", cron="0 8 * * *", enabled=True, clear_before=True, _scheduled_stamp="2026-12-12 08:00")
    s.inbox = bridge_inbox.Inbox(s.fb.STATE_DIR, s.bot["name"])
    monkeypatch.setattr(cron, "_deliver", _REAL_DELIVER)
    s.fb._inject.side_effect = lambda *a, **k: s.inbox.confirm(a[2], "native-thread") or True
    return s


@pytest.mark.parametrize("runtime", ["claude", "codex", "kimi", "agy"])
def test_clear_session_context_all_four_platforms(clear_scene, runtime):
    s = clear_scene
    s.bot["agent"] = runtime
    sd = Path(s.fb.STATE_DIR)
    turn_delivery_guard.activate(sd, s.bot["name"], {"kind": "p2a"}, session="old-sess")
    turn_delivery_guard.clear_route(sd, s.bot["name"])
    if runtime == "agy":
        (sd / f"bridge-agy-session-{s.bot['name']}.json").write_text(json.dumps({"conversation_id": "old-cid"}), encoding="utf-8")
        (sd / f"bridge-agy-stop-cursor-{s.bot['name']}.json").write_text(json.dumps({"conversation_id": "old-cid"}), encoding="utf-8")
    if runtime == "codex":
        ready = codex_startup.state_path(sd, s.bot["name"], "ready")
        codex_startup.atomic_write_json(ready, {"thread_id": "old-thread", "stage": "ready"})

        def switch_thread(*args):
            s.events.append(("wmux",) + args)
            if args and args[0] == "enter":
                codex_startup.atomic_write_json(ready, {"thread_id": "new-thread", "stage": "ready"})

        s.fb.wmux.side_effect = switch_thread
        s.fb._codex_startup_record = Mock(side_effect=lambda b: codex_startup.read_state(ready))
    if runtime == "kimi":
        (sd / f"bridge-kimi-thread-{s.bot['name']}.json").write_text(json.dumps({"session": "kimi-s1"}), encoding="utf-8")

    res = session_clear.clear_session_context(
        s.fb, s.bot, require_idle=True, send_delay=0, settle_sec=0, wait_timeout=1.0,
    )
    assert res["ok"] is True
    assert res["cleared"] is True
    assert res["runtime"] == runtime
    assert ("wmux", "send", "pty", "/clear", "--allow-ws", "old") in s.events
    assert ("wmux", "enter", "pty", "--allow-ws", "old") in s.events
    s.fb.session_work.clear.assert_called_once()
    if runtime == "agy":
        assert not (sd / f"bridge-agy-session-{s.bot['name']}.json").exists()
        assert not (sd / f"bridge-agy-stop-cursor-{s.bot['name']}.json").exists()
    elif runtime == "codex":
        assert res["previous_thread"] == "old-thread"
        assert res["new_thread"] == "new-thread"
        assert res["thread_switched"] is True
    elif runtime == "kimi":
        marker = kimi_native_worker.clear_marker_path(sd, s.bot["name"])
        assert marker.is_file()
        assert json.loads(marker.read_text(encoding="utf-8"))["previous_session"] == "kimi-s1"


def test_clear_guard_cmd_blocks_in_flight_post_and_allows_verified_complete(clear_scene):
    s = clear_scene
    s.bot["agent"] = "agy"
    sd = Path(s.fb.STATE_DIR)
    guard_script = sd / "guard.py"
    flag_file = sd / "finished.flag"
    guard_script.write_text(
        "import json, pathlib, sys\n"
        f"p = pathlib.Path({str(flag_file)!r})\n"
        "if p.exists():\n"
        "    print(json.dumps({'ready_to_clear': True, 'flag': 'all_posts_verified_complete'}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'ready_to_clear': False, 'flag': 'post_in_flight', 'blockers': [{'episode': 'P361', 'kind': 'active_submit_lock'}]}))\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    s.job["clear_guard_cmd"] = f'python "{guard_script}"'
    row = s.inbox.due_register(s.job, s.job["_scheduled_stamp"], "test", cron._marker(s.job))

    due.process(s.fb, s.bot, [s.job], cron.fire, lambda m: None)
    assert s.fb.wmux.call_count == 0
    assert s.fb._inject.call_count == 0
    saved = s.inbox.get(row["id"])
    assert saved["state"] == "scheduled"
    assert json.loads(saved["schedule"])["starts"] == 0
    assert "post_in_flight" in (saved["error"] or "")

    flag_file.write_text("done", encoding="utf-8")
    s.inbox.due_update(row["id"], delay=0)
    due.process(s.fb, s.bot, [s.job], cron.fire, lambda m: None)
    assert ("wmux", "send", "pty", "/clear", "--allow-ws", "old") in s.events
    assert ("wmux", "enter", "pty", "--allow-ws", "old") in s.events
    assert s.fb._inject.call_count == 1
    final_row = s.inbox.get(row["id"])
    assert final_row["state"] == "done"
    assert json.loads(final_row["schedule"])["context_cleared"] is True


def test_clear_before_defers_when_active_route_or_busy_without_spending_starts(clear_scene):
    s = clear_scene
    s.bot["agent"] = "agy"
    s.fb.bridge_activity.read_activity.return_value = {"state": "active"}
    row = s.inbox.due_register(s.job, s.job["_scheduled_stamp"], "test", cron._marker(s.job))

    due.process(s.fb, s.bot, [s.job], cron.fire, lambda m: None)
    assert s.fb.wmux.call_count == 0
    assert json.loads(s.inbox.get(row["id"])["schedule"])["starts"] == 0

    s.fb.bridge_activity.read_activity.return_value = {"state": "idle"}
    turn_delivery_guard.activate(Path(s.fb.STATE_DIR), s.bot["name"], {"kind": "p2a"}, session="live")
    s.inbox.due_update(row["id"], delay=0)
    due.process(s.fb, s.bot, [s.job], cron.fire, lambda m: None)
    assert s.fb.wmux.call_count == 0
    assert json.loads(s.inbox.get(row["id"])["schedule"])["starts"] == 0


def test_codex_gateway_switches_thread_after_clear_and_mirrors_new_thread():
    switched = []

    def fake_upstream(ws):
        for raw in ws:
            msg = json.loads(raw)
            if msg.get("method") == "thread/start":
                tid = "thread-1" if msg["id"] == 1 else "thread-2"
                ws.send(json.dumps({"id": msg["id"], "result": {"thread": {"id": tid, "cwd": "/repo"}}}))
                if tid == "thread-2":
                    ws.send(json.dumps({
                        "method": "item/completed",
                        "params": {
                            "threadId": "thread-2",
                            "turnId": "t2",
                            "item": {"id": "i2", "type": "agentMessage", "phase": "final_answer", "text": "fresh reply"},
                        },
                    }))

    up = serve(fake_upstream, "127.0.0.1", 0)
    up_url = f"ws://127.0.0.1:{up.socket.getsockname()[1]}"
    threading.Thread(target=up.serve_forever, daemon=True).start()
    gateway = codex_startup.TuiGateway(
        up_url,
        lambda m, t: None,
        on_session_change=lambda m, t: switched.append((m, t["id"])),
    )
    gw_url = gateway.start()
    try:
        with connect(gw_url + "/events") as obs, connect(gw_url) as tui:
            assert json.loads(obs.recv())["method"] == "_link16/listening"
            tui.send(json.dumps({"id": 1, "method": "thread/start", "params": {}}))
            r1 = json.loads(tui.recv())
            assert r1["result"]["thread"]["id"] == "thread-1"
            s1 = json.loads(obs.recv())
            assert s1["method"] == "_link16/session"
            assert s1["params"]["thread"]["id"] == "thread-1"

            tui.send(json.dumps({"id": 2, "method": "thread/start", "params": {}}))
            r2 = json.loads(tui.recv())
            assert r2["result"]["thread"]["id"] == "thread-2"
            s2 = json.loads(obs.recv())
            assert s2["method"] == "_link16/session"
            assert s2["params"]["thread"]["id"] == "thread-2"
            obs.send(json.dumps({"method": "_link16/ack", "params": {"seq": s2["params"]["seq"]}}))

            ev = json.loads(obs.recv())
            assert ev["method"] == "_link16/event"
            assert ev["params"]["event"]["payload"]["text"] == "fresh reply"
            obs.send(json.dumps({"method": "_link16/ack", "params": {"seq": ev["params"]["seq"]}}))
            assert switched == [("thread/start", "thread-2")]
            assert gateway.thread_info["id"] == "thread-2"
    finally:
        gateway.close()
        up.shutdown()


def test_codex_gateway_ignores_ephemeral_title_thread_and_keeps_mirroring_root():
    switched = []
    turn_results = []
    accepted_efforts = []
    modifier_threads = []

    def modifier(raw):
        msg = json.loads(raw)
        modifier_threads.append((msg.get("params") or {}).get("threadId"))
        return raw

    def fake_upstream(ws):
        for raw in ws:
            msg = json.loads(raw)
            method = msg.get("method")
            params = msg.get("params") or {}
            if method == "thread/start":
                if params.get("ephemeral"):
                    ws.send(json.dumps({
                        "id": msg["id"],
                        "result": {
                            "thread": {
                                "id": "thread-title",
                                "cwd": "/repo",
                                "ephemeral": True,
                                "path": None,
                                "source": "vscode",
                                "canAcceptDirectInput": True,
                            }
                        },
                    }))
                else:
                    ws.send(json.dumps({
                        "id": msg["id"],
                        "result": {
                            "thread": {
                                "id": "thread-root",
                                "cwd": "/repo",
                                "ephemeral": False,
                                "path": "/sessions/root.jsonl",
                                "source": "vscode",
                                "threadSource": "user",
                                "canAcceptDirectInput": True,
                            }
                        },
                    }))
            elif method == "turn/start":
                tid = params.get("threadId")
                if tid == "thread-title":
                    ws.send(json.dumps({"id": msg["id"], "result": {"turn": {"id": "turn-title"}}}))
                    ws.send(json.dumps({
                        "method": "item/completed",
                        "params": {
                            "threadId": "thread-title",
                            "turnId": "turn-title",
                            "item": {
                                "id": "title-msg",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": '{"title":"梳理 CV 项目二和项目三"}',
                            },
                        },
                    }))
                else:
                    ws.send(json.dumps({"id": msg["id"], "result": {"turn": {"id": "turn-root"}}}))
                    ws.send(json.dumps({
                        "method": "item/completed",
                        "params": {
                            "threadId": "thread-root",
                            "turnId": "turn-root",
                            "item": {
                                "id": "root-commentary",
                                "type": "agentMessage",
                                "phase": "commentary",
                                "text": "阶段进展更新",
                            },
                        },
                    }))
                    ws.send(json.dumps({
                        "method": "item/completed",
                        "params": {
                            "threadId": "thread-root",
                            "turnId": "turn-root",
                            "item": {
                                "id": "root-final",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": "主线程最终结论",
                            },
                        },
                    }))

    up = serve(fake_upstream, "127.0.0.1", 0)
    up_url = f"ws://127.0.0.1:{up.socket.getsockname()[1]}"
    threading.Thread(target=up.serve_forever, daemon=True).start()
    gateway = codex_startup.TuiGateway(
        up_url,
        lambda m, t: None,
        turn_modifier=modifier,
        on_turn_accepted=lambda effort, turn_id: accepted_efforts.append((effort, turn_id)),
        on_turn_result=lambda req, turn_id: turn_results.append(((req.get("params") or {}).get("threadId"), turn_id)),
        on_session_change=lambda m, t: switched.append((m, t["id"])),
    )
    gw_url = gateway.start()
    try:
        with connect(gw_url + "/events") as obs, connect(gw_url) as tui:
            assert json.loads(obs.recv(timeout=2))["method"] == "_link16/listening"
            tui.send(json.dumps({"id": 1, "method": "thread/start", "params": {"ephemeral": False}}))
            assert json.loads(tui.recv(timeout=2))["result"]["thread"]["id"] == "thread-root"
            s1 = json.loads(obs.recv(timeout=2))
            assert s1["method"] == "_link16/session"
            assert s1["params"]["thread"]["id"] == "thread-root"

            tui.send(json.dumps({"id": 2, "method": "thread/start", "params": {"ephemeral": True}}))
            assert json.loads(tui.recv(timeout=2))["result"]["thread"]["id"] == "thread-title"
            tui.send(json.dumps({
                "id": 3,
                "method": "turn/start",
                "params": {"threadId": "thread-title", "effort": "low"},
            }))
            assert json.loads(tui.recv(timeout=2))["result"]["turn"]["id"] == "turn-title"
            assert json.loads(tui.recv(timeout=2))["params"]["threadId"] == "thread-title"

            tui.send(json.dumps({
                "id": 4,
                "method": "turn/start",
                "params": {"threadId": "thread-root", "effort": "xhigh"},
            }))
            assert json.loads(tui.recv(timeout=2))["result"]["turn"]["id"] == "turn-root"
            assert json.loads(tui.recv(timeout=2))["params"]["item"]["id"] == "root-commentary"
            assert json.loads(tui.recv(timeout=2))["params"]["item"]["id"] == "root-final"

            ev1 = json.loads(obs.recv(timeout=2))
            assert ev1["method"] == "_link16/event"
            assert ev1["params"]["event"]["event_type"] == "commentary"
            assert ev1["params"]["event"]["payload"]["text"] == "阶段进展更新"
            obs.send(json.dumps({"method": "_link16/ack", "params": {"seq": ev1["params"]["seq"]}}))

            ev2 = json.loads(obs.recv(timeout=2))
            assert ev2["method"] == "_link16/event"
            assert ev2["params"]["event"]["event_type"] == "final"
            assert ev2["params"]["event"]["payload"]["text"] == "主线程最终结论"
            obs.send(json.dumps({"method": "_link16/ack", "params": {"seq": ev2["params"]["seq"]}}))

            assert switched == []
            assert gateway.thread_info["id"] == "thread-root"
            assert modifier_threads == ["thread-root"]
            assert turn_results == [("thread-root", "turn-root")]
            assert accepted_efforts == [("xhigh", "turn-root")]
    finally:
        gateway.close()
        up.shutdown()


def test_is_auxiliary_thread_distinguishes_helper_threads_from_clear():
    assert codex_startup.is_auxiliary_thread({"id": "t", "ephemeral": True}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t"}, {"ephemeral": True}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t", "parentThreadId": "root"}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t", "attachedToThreadId": "root"}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t", "forkedFromId": "root"}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t", "source": {"subAgent": "review"}}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t", "canAcceptDirectInput": False}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t", "agentRole": "explorer"}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t"}, {"serviceName": "title"}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t", "threadSource": "title"}) is True
    assert codex_startup.is_auxiliary_thread({"id": "t"}, {"sessionStartSource": "background"}) is True
    assert codex_startup.is_auxiliary_thread(
        {"id": "t2", "ephemeral": False, "source": "vscode", "threadSource": "user", "canAcceptDirectInput": True},
        {"ephemeral": False, "sessionStartSource": "clear"},
    ) is False


def test_milestone_observer_stops_reattach_when_owner_exits(tmp_path):
    import codex_app_server_worker as worker
    import queue as queue_mod

    class FakeRpc:
        def __init__(self, msgs):
            self.notifications = queue_mod.Queue()
            for m in msgs:
                self.notifications.put(m)
            self.acked = []

        def notify(self, method, params=None):
            self.acked.append((method, params))

    switched = []
    reconnect_calls = []
    rpc = FakeRpc([
        {"method": "_link16/session", "params": {"seq": 1, "thread": {"id": "eph", "ephemeral": True}}},
        {"method": "_link16/session", "params": {"seq": 2, "thread": {"id": "real-2", "cwd": str(tmp_path)}}},
        {"method": "_transport_error", "params": {"message": "worker exited"}},
    ])
    obs = worker.MilestoneObserver(
        rpc,
        bot="bot-test",
        root_thread="real-1",
        state_dir=tmp_path,
        workspace_root=tmp_path,
        reconnect=lambda: reconnect_calls.append(obs.root_thread) or FakeRpc([]),
        on_session_switch=lambda tid, cwd: switched.append(tid),
        should_reattach=lambda: False,
    )
    obs._run()
    assert obs.root_thread == "real-2"
    assert switched == ["real-2"]
    assert reconnect_calls == []
    assert ("_link16/ack", {"seq": 1}) in rpc.acked
    assert ("_link16/ack", {"seq": 2}) in rpc.acked


def test_kimi_supervise_restarts_observer_on_rebind(monkeypatch):
    spawned = []
    terminated = []

    class FakeProc:
        def __init__(self, idx):
            self.idx = idx
            self.dead = False

        def poll(self):
            return 0 if self.dead else None

        def terminate(self):
            self.dead = True
            terminated.append(self.idx)

        def wait(self, timeout=None):
            return 0

    def fake_popen(*args, **kwargs):
        proc = FakeProc(len(spawned) + 1)
        spawned.append(proc)
        return proc

    class FakeNative:
        def __init__(self):
            self.ticks = 0

        def poll(self):
            self.ticks += 1
            return None if self.ticks < 8 else 0

    rebind_calls = {"n": 0}

    def fake_rebind():
        rebind_calls["n"] += 1
        return rebind_calls["n"] == 2

    monkeypatch.setattr(kimi_native_worker.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(kimi_native_worker.time, "sleep", lambda s: None)
    mono = {"t": 0.0}

    def fake_mono():
        mono["t"] += 1.0
        return mono["t"]

    monkeypatch.setattr(kimi_native_worker.time, "monotonic", fake_mono)
    with tempfile.TemporaryFile("w+") as log:
        kimi_native_worker.supervise(FakeNative(), ["obs"], log, bind=None, check_rebind=fake_rebind)
    assert len(spawned) == 2
    assert 1 in terminated


@pytest.mark.parametrize("runtime", ["claude", "codex", "kimi", "agy"])
def test_refresh_session_context_all_four_platforms_closes_and_starts_empty_without_prompt(clear_scene, runtime):
    s = clear_scene
    s.bot["agent"] = runtime
    sd = Path(s.fb.STATE_DIR)
    if runtime == "agy":
        (sd / f"bridge-agy-session-{s.bot['name']}.json").write_text(
            json.dumps({"conversation_id": "old-cid", "transcript_path": str(sd / "old.jsonl")}),
            encoding="utf-8",
        )
        (sd / f"bridge-agy-stop-cursor-{s.bot['name']}.json").write_text(
            json.dumps({"conversation_id": "old-cid"}),
            encoding="utf-8",
        )
    elif runtime == "kimi":
        (sd / f"bridge-kimi-thread-{s.bot['name']}.json").write_text(
            json.dumps({"session": "kimi-old"}),
            encoding="utf-8",
        )
    elif runtime == "codex":
        s.fb._codex_startup_record = Mock(return_value={"thread_id": "codex-old"})

    merged = []
    s.fb._close_session_unlocked = Mock(return_value={"had_session": True, "reaped_pids": []})
    s.fb._merge_session = Mock(side_effect=lambda name, patch: merged.append((name, patch)))
    s.fb.clear_codex_thread = Mock()
    s.fb._ensure_session_unlocked = Mock(return_value=("ws-new", "pty-new", True, {}))

    res = session_clear.refresh_session_context(s.fb, s.bot, create=True, reason="cron:nightly")
    assert res["ok"] is True
    assert res["refreshed"] is True
    assert res["status"] == "refreshed"
    assert res["runtime"] == runtime
    assert res["workspace_id"] == "ws-new"
    assert res["pty"] == "pty-new"
    s.fb._close_session_unlocked.assert_called_once_with(s.bot)
    s.fb.clear_codex_thread.assert_called_once_with(s.bot["name"])
    s.fb._ensure_session_unlocked.assert_called_once_with(s.bot)
    s.fb._inject.assert_not_called()
    assert merged and merged[0][1]["workspace_id"] is None
    if runtime == "agy":
        assert not (sd / f"bridge-agy-stop-cursor-{s.bot['name']}.json").exists()


def test_refresh_session_context_skips_busy_active_route_guard_fail_and_already_fresh(clear_scene):
    s = clear_scene
    s.bot["agent"] = "agy"
    sd = Path(s.fb.STATE_DIR)
    s.fb._close_session_unlocked = Mock(return_value={"had_session": True})
    s.fb._ensure_session_unlocked = Mock(return_value=("ws-new", "pty-new", True, {}))

    already = session_clear.refresh_session_context(s.fb, s.bot, create=True)
    assert already["ok"] is True
    assert already["refreshed"] is False
    assert already["status"] == "already_fresh"
    s.fb._close_session_unlocked.assert_not_called()

    (sd / f"bridge-agy-session-{s.bot['name']}.json").write_text(
        json.dumps({"conversation_id": "live-cid"}),
        encoding="utf-8",
    )
    s.fb.bridge_activity.read_activity.return_value = {"state": "active", "reason": "running"}
    with pytest.raises(session_clear.ClearDeferredError):
        session_clear.refresh_session_context(s.fb, s.bot, create=True)
    s.fb._close_session_unlocked.assert_not_called()

    s.fb.bridge_activity.read_activity.return_value = {"state": "idle"}
    turn_delivery_guard.activate(sd, s.bot["name"], {"kind": "p2a"}, session="live-cid")
    with pytest.raises(session_clear.ClearDeferredError):
        session_clear.refresh_session_context(s.fb, s.bot, create=True)
    turn_delivery_guard.clear_route(sd, s.bot["name"])
    s.fb._close_session_unlocked.assert_not_called()

    guard_script = sd / "busy_guard.py"
    guard_script.write_text(
        "import json, sys; print(json.dumps({'ready_to_clear': False, 'flag': 'post_in_flight'})); sys.exit(2)\n",
        encoding="utf-8",
    )
    with pytest.raises(session_clear.ClearDeferredError, match="post_in_flight"):
        session_clear.refresh_session_context(s.fb, s.bot, guard_cmd=f'python "{guard_script}"', create=True)
    s.fb._close_session_unlocked.assert_not_called()


def test_bridge_cron_tick_runs_session_refresh_once_without_inbox_prompt(clear_scene, monkeypatch):
    s = clear_scene
    s.bot["agent"] = "agy"
    sd = Path(s.fb.STATE_DIR)
    (sd / f"bridge-agy-session-{s.bot['name']}.json").write_text(
        json.dumps({"conversation_id": "old-cid"}),
        encoding="utf-8",
    )
    s.fb._close_session_unlocked = Mock(return_value={"had_session": True})
    s.fb._merge_session = Mock()
    s.fb.clear_codex_thread = Mock()
    s.fb._ensure_session_unlocked = Mock(return_value=("ws-0405", "pty-0405", True, {}))
    s.fb.load_bots = Mock(return_value=[s.bot])
    refresh_job = {
        "bot": s.bot["name"],
        "name": "nightly-refresh",
        "cron": "* * * * *",
        "tz": "Asia/Shanghai",
        "enabled": True,
        "action": "session_refresh",
    }
    monkeypatch.setitem(sys.modules, "feishu_bridge", s.fb)
    monkeypatch.setattr(cron, "load_jobs", lambda: [refresh_job])
    monkeypatch.setattr(cron, "_save_lastfire", lambda d: None)
    monkeypatch.setattr(cron, "_recover_pending", lambda jobs: None)
    monkeypatch.setattr(cron, "_watchdog_waiting_for_short_limit", lambda name: False)

    assert cron.fire(refresh_job, dry_run=True) is True
    s.fb._close_session_unlocked.assert_not_called()

    lastfire = {}
    cron._tick(lastfire)
    assert f"{s.bot['name']}:nightly-refresh" in lastfire
    s.fb._close_session_unlocked.assert_called_once()
    s.fb._ensure_session_unlocked.assert_called_once()
    s.fb._inject.assert_not_called()
    assert s.inbox.due_rows() == []

    cron._tick(lastfire)
    assert s.fb._close_session_unlocked.call_count == 1
