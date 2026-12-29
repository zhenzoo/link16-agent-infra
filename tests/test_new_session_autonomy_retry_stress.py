import asyncio
import concurrent.futures
import json
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import agent_update
import bridge_inbox
import feishu_bridge as fb
import text_lint
import wmux_session


class _FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _setup_new_env(tmp_path, monkeypatch, profile="cxp", runtime_name="codex"):
    bot = {
        "name": f"bot-{profile}",
        "profile": profile,
        "agent": runtime_name,
        "cwd": str(tmp_path),
        "_update_progress": mock.Mock(),
    }
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    monkeypatch.setattr(fb, "blog", mock.Mock())
    monkeypatch.setattr(fb.wmux_session, "daemon_fingerprint", lambda: "daemon-1")
    monkeypatch.setattr(fb.agent_runtime, "profile_name", lambda b, required=True: b["profile"])
    monkeypatch.setattr(fb.agent_runtime, "runtime_name", lambda b: b["agent"])
    monkeypatch.setattr(fb.agent_runtime, "display_name", lambda b: b["agent"])
    monkeypatch.setattr(fb.agent_runtime, "uses_app_server", lambda b: b["agent"] == "codex")
    monkeypatch.setattr(fb.agent_runtime, "reset_account", lambda b, d: None)
    monkeypatch.setattr(fb.agent_runtime, "ensure_launch_cwd_trust", mock.Mock())
    monkeypatch.setattr(fb.agent_runtime, "profile_login_state", lambda _spec: {"status": "ok"})
    monkeypatch.setattr(fb.agent_runtime, "profile_spec", lambda name: SimpleNamespace(name=name, runtime=runtime_name))
    monkeypatch.setattr(fb.codex_startup, "verify_recovery_contract", mock.Mock())
    monkeypatch.setattr(fb, "_project_jsonls", lambda _b: [])
    monkeypatch.setattr(fb, "_detect_new_jsonl", lambda _b, _before: None)
    monkeypatch.setattr(fb, "_resumable_claude_jsonl", lambda _b, _cwd: None)
    monkeypatch.setattr(fb, "_prepare_worker_update", mock.Mock())
    monkeypatch.setattr(fb, "_release_exited_session_unlocked", mock.Mock())
    monkeypatch.setattr(fb, "_worker_launcher", lambda _b, _cwd: "launch-cmd")
    monkeypatch.setattr(fb, "_finish_worker_startup", mock.Mock(return_value=True))
    monkeypatch.setattr(fb.session_work, "clear", mock.Mock())
    clock = _FakeClock()
    monkeypatch.setattr(fb, "time", clock)
    return bot, clock


def test_win32_port_owners_live_concurrency_and_fallback(monkeypatch):
    if os.name == "nt":
        latencies = []
        for _ in range(25):
            t0 = time.perf_counter()
            snap = wmux_session._wmux_port_owners()
            latencies.append((time.perf_counter() - t0) * 1000.0)
            assert snap["ok"] is True
            assert isinstance(snap["windows"], list)
            assert isinstance(snap["wmux"], list)
            assert isinstance(snap["listeners"], list)
        latencies.sort()
        assert latencies[int(len(latencies) * 0.95)] < 500.0

        def _worker(_idx):
            s = wmux_session._wmux_port_owners()
            assert s["ok"] is True
            return len(s["listeners"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_worker, range(40)))
        assert len(results) == 40

    fallback_result = {"ok": True, "windows": [123], "wmux": [123], "listeners": []}
    with mock.patch.object(wmux_session, "_wmux_port_owners_win32", side_effect=OSError("boom")), \
            mock.patch.object(wmux_session, "_wmux_port_owners_powershell", return_value=fallback_result) as ps_mock, \
            mock.patch.object(wmux_session.os, "name", "nt"):
        assert wmux_session._wmux_port_owners() == fallback_result
        ps_mock.assert_called_once_with(timeout=25)

    timeout_err = subprocess.TimeoutExpired(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference = 'Stop'"],
        25,
    )
    import bridge_process
    with mock.patch.object(bridge_process, "_powershell", side_effect=timeout_err):
        with pytest.raises(RuntimeError, match="Wmux 端口归属查询超时（25 秒）") as exc_info:
            wmux_session._wmux_port_owners_powershell(timeout=25)
    assert "powershell" not in str(exc_info.value).lower()


@pytest.mark.parametrize(
    ("profile", "runtime_name"),
    [("ccp", "claude"), ("cxp2", "codex"), ("kp", "kimi"), ("agy", "agy")],
)
def test_new_auto_retries_autonomy_timeout_across_all_four_platforms(
    tmp_path, monkeypatch, profile, runtime_name
):
    bot, _clock = _setup_new_env(tmp_path, monkeypatch, profile=profile, runtime_name=runtime_name)
    live_ws = {}
    created_ids = []
    sent = []

    def fake_create(name):
        ws_id = f"ws-{len(created_ids) + 1}"
        created_ids.append(ws_id)
        live_ws[ws_id] = {"id": ws_id, "name": name, "ptyIds": [f"pty-{ws_id}"]}
        return live_ws[ws_id]

    autonomy_calls = []

    def fake_autonomy(ws_id):
        autonomy_calls.append(ws_id)
        if len(autonomy_calls) == 1:
            raise subprocess.TimeoutExpired(["powershell", "-NoProfile", "-Command", "$ErrorActionPreference='Stop'"], 10)
        return {"supported": False, "changed": False, "mode": None, "reason": "official_api_removed"}

    monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
    monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
    monkeypatch.setattr(wmux_session, "workspaces", lambda: list(live_ws.values()))
    monkeypatch.setattr(wmux_session, "enable_autonomy", fake_autonomy)
    monkeypatch.setattr(wmux_session, "_wait_first_pty", lambda ws_id, **kw: live_ws[ws_id]["ptyIds"][0])
    monkeypatch.setattr(wmux_session, "_wait_shell_ready", lambda pty, **kw: True)
    monkeypatch.setattr(wmux_session, "send_command", lambda pty, ws_id, cmd: sent.append((pty, ws_id, cmd)))
    monkeypatch.setattr(wmux_session, "close", lambda ws_id, force=False: live_ws.pop(ws_id, None) or {"closed": True})

    result = fb.replace_session(bot, {}, create=True)
    ws_id, pty, created, _jsonl = result["session"]
    assert created is True
    assert ws_id == "ws-1"
    assert created_ids == ["ws-1"]
    assert autonomy_calls == ["ws-1", "ws-1"]
    assert len(sent) == 1
    assert sent[0] == ("pty-ws-1", "ws-1", "launch-cmd")
    rec = fb.load_session(bot["name"])
    assert rec["workspace_id"] == "ws-1"
    assert rec["pty"] == pty
    assert rec["pending_launch"] is None
    assert bot["_update_progress"].call_count == 1
    event = bot["_update_progress"].call_args.args[0]
    assert event["status"] == "launch_retry"
    assert event["attempt"] == 1
    assert event["recreate"] is False
    rendered = agent_update.status_text(event)
    assert "powershell" not in rendered.lower()
    assert text_lint.inspect(rendered, "markdown") == []


def test_new_recreates_empty_workspace_on_third_retry_and_cleans_up_on_exhaustion(tmp_path, monkeypatch):
    bot, _clock = _setup_new_env(tmp_path, monkeypatch)
    live_ws = {}
    created_ids = []
    closed_ids = []
    sent = []

    def fake_create(name):
        ws_id = f"ws-{len(created_ids) + 1}"
        created_ids.append(ws_id)
        live_ws[ws_id] = {"id": ws_id, "name": name, "ptyIds": [f"pty-{ws_id}"]}
        return live_ws[ws_id]

    def fake_close(ws_id, force=False):
        closed_ids.append((ws_id, force))
        live_ws.pop(ws_id, None)
        return {"closed": True}

    def fake_autonomy(ws_id):
        if ws_id == "ws-1":
            raise RuntimeError("Wmux 设置窗口尚未唯一就绪（0 个），未更改 Autonomy")
        return {"ok": True, "mode": "danger"}

    monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
    monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
    monkeypatch.setattr(wmux_session, "workspaces", lambda: list(live_ws.values()))
    monkeypatch.setattr(wmux_session, "enable_autonomy", fake_autonomy)
    monkeypatch.setattr(wmux_session, "_wait_first_pty", lambda ws_id, **kw: live_ws[ws_id]["ptyIds"][0])
    monkeypatch.setattr(wmux_session, "_wait_shell_ready", lambda pty, **kw: True)
    monkeypatch.setattr(wmux_session, "send_command", lambda pty, ws_id, cmd: sent.append((pty, ws_id, cmd)))
    monkeypatch.setattr(wmux_session, "close", fake_close)

    result = fb.replace_session(bot, {}, create=True)
    assert result["session"][0] == "ws-2"
    assert created_ids == ["ws-1", "ws-2"]
    assert closed_ids == [("ws-1", False)]
    assert len(live_ws) == 1 and "ws-2" in live_ws
    assert len(sent) == 1 and sent[0][1] == "ws-2"
    recreate_events = [c.args[0] for c in bot["_update_progress"].call_args_list if c.args[0].get("recreate")]
    assert len(recreate_events) == 1
    assert text_lint.inspect(agent_update.status_text(recreate_events[0]), "markdown") == []

    live_ws.clear()
    created_ids.clear()
    closed_ids.clear()
    sent.clear()
    monkeypatch.setattr(
        wmux_session,
        "enable_autonomy",
        mock.Mock(side_effect=RuntimeError("Wmux 设置窗口尚未唯一就绪（0 个），未更改 Autonomy")),
    )
    with pytest.raises(RuntimeError, match="自动重试 4 次后仍未就绪.*已清理未启动的空工作区"):
        fb.replace_session(bot, {}, create=True)
    assert live_ws == {}
    assert sent == []
    rec = fb.load_session(bot["name"]) or {}
    assert rec.get("workspace_id") is None
    assert rec.get("pending_launch") is None


@pytest.mark.parametrize(
    "permanent_error",
    [
        RuntimeError("Wmux 缺少原生 deck.mode 设置接口；未更改 Autonomy"),
        RuntimeError("Wmux Autonomy 开启未取得设置回执"),
        ValueError("invalid workspace id"),
    ],
)
def test_permanent_autonomy_errors_fail_fast_without_retrying(tmp_path, monkeypatch, permanent_error):
    bot, clock = _setup_new_env(tmp_path, monkeypatch)
    live_ws = {}
    calls = []

    def fake_create(name):
        live_ws["ws-1"] = {"id": "ws-1", "name": name, "ptyIds": ["pty-1"]}
        return live_ws["ws-1"]

    def fake_autonomy(ws_id):
        calls.append(ws_id)
        raise permanent_error

    monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
    monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
    monkeypatch.setattr(wmux_session, "enable_autonomy", fake_autonomy)
    with pytest.raises(bridge_inbox.RetryableHandoffError):
        fb._new_session_unlocked(bot)
    assert len(calls) == 1
    assert clock.sleeps == []
    bot["_update_progress"].assert_not_called()


def test_never_force_closes_non_idle_pending_workspace_and_never_duplicates(tmp_path, monkeypatch):
    bot, _clock = _setup_new_env(tmp_path, monkeypatch)
    live_ws = {}
    created = []
    close_calls = []

    def fake_create(name):
        ws_id = f"ws-{len(created) + 1}"
        created.append(ws_id)
        live_ws[ws_id] = {"id": ws_id, "name": name, "ptyIds": [f"pty-{ws_id}"]}
        return live_ws[ws_id]

    def fake_close(ws_id, force=False):
        close_calls.append((ws_id, force))
        raise RuntimeError("active process detected")

    monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
    monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
    monkeypatch.setattr(wmux_session, "enable_autonomy", mock.Mock(side_effect=RuntimeError("Wmux 设置窗口尚未唯一就绪（0 个）")))
    monkeypatch.setattr(wmux_session, "close", fake_close)
    monkeypatch.setattr(wmux_session, "shell_tree_idle", lambda _pty: False)

    with pytest.raises(RuntimeError, match="无法确认关闭空工作区"):
        fb._new_session_unlocked(bot)
    assert created == ["ws-1"]
    assert close_calls == [("ws-1", False)]
    rec = fb.load_session(bot["name"])
    assert rec["workspace_id"] == "ws-1"
    assert rec["pending_launch"]["workspace_id"] == "ws-1"


def test_cancel_during_retry_backoff_preempts_immediately(tmp_path, monkeypatch):
    bot, clock = _setup_new_env(tmp_path, monkeypatch)
    live_ws = {}
    cancelled = {"flag": False}

    def fake_create(name):
        live_ws["ws-1"] = {"id": "ws-1", "name": name, "ptyIds": ["pty-1"]}
        return live_ws["ws-1"]

    orig_sleep = clock.sleep

    def sleep_and_cancel(sec):
        orig_sleep(sec)
        cancelled["flag"] = True

    clock.sleep = sleep_and_cancel
    bot["_startup_cancelled"] = lambda: cancelled["flag"]
    monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
    monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
    monkeypatch.setattr(wmux_session, "enable_autonomy", mock.Mock(side_effect=RuntimeError("Wmux 设置窗口尚未唯一就绪（0 个）")))

    with pytest.raises(bridge_inbox.StartupCancelled):
        fb._new_session_unlocked(bot)
    assert clock.now == pytest.approx(0.25)


def test_takeover_or_profile_change_during_retry_aborts_without_duplicate(tmp_path, monkeypatch):
    for mode in ("takeover", "profile_change"):
        bot, clock = _setup_new_env(tmp_path, monkeypatch, profile=f"cxp-{mode}")
        live_ws = {}
        autonomy_calls = []

        def fake_create(name):
            live_ws["ws-1"] = {"id": "ws-1", "name": name, "ptyIds": ["pty-1"]}
            return live_ws["ws-1"]

        def fake_autonomy(ws_id):
            autonomy_calls.append(ws_id)
            raise RuntimeError("Wmux 设置窗口尚未唯一就绪（0 个）")

        orig_sleep = clock.sleep

        def mutate_on_sleep(sec, _mode=mode, _bot=bot):
            orig_sleep(sec)
            if _mode == "takeover":
                fb._merge_session(_bot["name"], {"pty": "pty-external", "pending_launch": None})
            else:
                fb._merge_session(_bot["name"], {"profile": "other-profile"})

        clock.sleep = mutate_on_sleep
        monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
        monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
        monkeypatch.setattr(wmux_session, "enable_autonomy", fake_autonomy)

        expected = "会话已被其他流程接管" if mode == "takeover" else "账号已变化"
        with pytest.raises(RuntimeError, match=expected):
            fb._new_session_unlocked(bot)
        assert len(autonomy_calls) == 1


def test_randomized_200_trial_chaos_stress_invariants(tmp_path, monkeypatch):
    rng = random.Random(20261230)
    bot, _clock = _setup_new_env(tmp_path, monkeypatch)

    for trial in range(200):
        fb.clear_session(bot["name"])
        live_ws = {}
        created = []
        sent = []
        ws_counter = [0]

        fail_autonomy_left = rng.randint(0, 3)
        fail_pty_left = rng.randint(0, 1)
        fail_shell_left = rng.randint(0, 1)
        state = {
            "autonomy": fail_autonomy_left,
            "pty": fail_pty_left,
            "shell": fail_shell_left,
        }

        def fake_create(name):
            ws_counter[0] += 1
            ws_id = f"ws-{trial}-{ws_counter[0]}"
            created.append(ws_id)
            live_ws[ws_id] = {"id": ws_id, "name": name, "ptyIds": [f"pty-{ws_id}"]}
            return live_ws[ws_id]

        def fake_autonomy(ws_id):
            if state["autonomy"] > 0:
                state["autonomy"] -= 1
                if rng.random() < 0.5:
                    raise subprocess.TimeoutExpired(["powershell"], 10)
                raise RuntimeError("Wmux 设置窗口尚未唯一就绪（0 个），未更改 Autonomy")
            return {"supported": False, "changed": False, "mode": None, "reason": "official_api_removed"}

        def fake_wait_pty(ws_id, **kw):
            if state["pty"] > 0:
                state["pty"] -= 1
                return None
            return live_ws[ws_id]["ptyIds"][0]

        def fake_wait_shell(pty, **kw):
            if state["shell"] > 0:
                state["shell"] -= 1
                return False
            return True

        def fake_close(ws_id, force=False):
            live_ws.pop(ws_id, None)
            return {"closed": True}

        monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
        monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
        monkeypatch.setattr(wmux_session, "workspaces", lambda: list(live_ws.values()))
        monkeypatch.setattr(wmux_session, "enable_autonomy", fake_autonomy)
        monkeypatch.setattr(wmux_session, "_wait_first_pty", fake_wait_pty)
        monkeypatch.setattr(wmux_session, "_wait_shell_ready", fake_wait_shell)
        monkeypatch.setattr(wmux_session, "send_command", lambda pty, ws_id, cmd: sent.append((pty, ws_id, cmd)))
        monkeypatch.setattr(wmux_session, "close", fake_close)
        monkeypatch.setattr(wmux_session, "shell_tree_idle", lambda _pty: True)

        total_faults = fail_autonomy_left + fail_pty_left + fail_shell_left
        if total_faults <= len(fb.PENDING_LAUNCH_RETRY_BACKOFF):
            result = fb.replace_session(bot, {}, create=True)
            assert len(sent) == 1
            assert len(live_ws) == 1
            assert result["session"][0] in live_ws
            assert (fb.load_session(bot["name"]) or {}).get("pending_launch") is None
        else:
            with pytest.raises(RuntimeError):
                fb.replace_session(bot, {}, create=True)
            assert sent == []
            assert live_ws == {}
            assert (fb.load_session(bot["name"]) or {}).get("workspace_id") is None


def test_composition_with_codex_route_recovery(tmp_path, monkeypatch):
    bot, _clock = _setup_new_env(tmp_path, monkeypatch)
    live_ws = {}
    created = []
    sent = []
    autonomy_hits = [0]
    startup_hits = [0]

    def fake_create(name):
        ws_id = f"ws-{len(created) + 1}"
        created.append(ws_id)
        live_ws[ws_id] = {"id": ws_id, "name": name, "ptyIds": [f"pty-{ws_id}"]}
        return live_ws[ws_id]

    def fake_autonomy(ws_id):
        autonomy_hits[0] += 1
        if autonomy_hits[0] in (1, 3):
            raise RuntimeError("Wmux 设置窗口尚未唯一就绪（0 个），未更改 Autonomy")
        return {"ok": True, "mode": "danger"}

    def fake_finish(worker, ws, pty, cwd, started=0):
        startup_hits[0] += 1
        rec = dict(
            contract=fb.codex_startup.CONTRACT,
            bot=bot["name"],
            startup_id=worker["_startup_id"],
            stage="failed",
            profile=bot["profile"],
            account_route_exhausted=True,
        )
        fb.codex_startup.atomic_write_json(fb.codex_startup.state_path(tmp_path, bot["name"]), rec)
        return startup_hits[0] == 2

    monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
    monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
    monkeypatch.setattr(wmux_session, "workspaces", lambda: list(live_ws.values()))
    monkeypatch.setattr(wmux_session, "enable_autonomy", fake_autonomy)
    monkeypatch.setattr(wmux_session, "_wait_first_pty", lambda ws_id, **kw: live_ws[ws_id]["ptyIds"][0])
    monkeypatch.setattr(wmux_session, "_wait_shell_ready", lambda pty, **kw: True)
    monkeypatch.setattr(wmux_session, "send_command", lambda pty, ws_id, cmd: sent.append((pty, ws_id, cmd)))
    monkeypatch.setattr(wmux_session, "close", lambda ws_id, force=False: live_ws.pop(ws_id, None) or {"closed": True})
    monkeypatch.setattr(wmux_session, "shell_tree_idle", lambda _pty: True)
    monkeypatch.setattr(fb, "_load_startup_failure", lambda _n: {"workspace_id": "ws-1", "pty": "pty-ws-1"})
    monkeypatch.setattr(fb, "_finish_worker_startup", fake_finish)
    monkeypatch.setattr(fb.network_route, "proxy_url", lambda: "http://127.0.0.1:7890")
    monkeypatch.setattr(fb.network_route, "probe_route", mock.Mock(return_value=fb.network_route.ProbeResult("proxy", True)))

    result = fb.replace_session(bot, {}, create=True)
    assert result["session"][0] == "ws-2"
    assert created == ["ws-1", "ws-2"]
    assert autonomy_hits[0] == 4
    assert len(sent) == 2
    assert list(live_ws.keys()) == ["ws-2"]


def test_handoff_ensure_session_with_retry_and_worker_autonomy_retry(tmp_path, monkeypatch):
    bot, _clock = _setup_new_env(tmp_path, monkeypatch)
    live_ws = {}
    calls = [0]

    def fake_create(name):
        live_ws["ws-h"] = {"id": "ws-h", "name": name, "ptyIds": ["pty-h"]}
        return live_ws["ws-h"]

    def fake_autonomy(ws_id):
        calls[0] += 1
        if calls[0] < 3:
            raise RuntimeError("Wmux 设置窗口尚未唯一就绪（0 个），未更改 Autonomy")
        return {"ok": True, "mode": "danger"}

    monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
    monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
    monkeypatch.setattr(wmux_session, "enable_autonomy", fake_autonomy)
    monkeypatch.setattr(wmux_session, "_wait_first_pty", lambda ws_id, **kw: "pty-h")
    monkeypatch.setattr(wmux_session, "_wait_shell_ready", lambda pty, **kw: True)
    monkeypatch.setattr(wmux_session, "send_command", mock.Mock())

    ws_id, pty, created, _ = fb.ensure_session_with_retry(bot)
    assert (ws_id, pty, created) == ("ws-h", "pty-h", True)
    assert calls[0] == 3

    worker_calls = [0]

    def flaky_worker_autonomy(ws_id):
        worker_calls[0] += 1
        if worker_calls[0] < 3:
            raise subprocess.TimeoutExpired(["powershell"], 10)
        return {"ok": True, "mode": "danger"}

    with mock.patch.object(wmux_session, "enable_autonomy", side_effect=flaky_worker_autonomy), \
            mock.patch.object(wmux_session.time, "sleep"):
        assert wmux_session.enable_autonomy_with_retry("ws-worker") == {"ok": True, "mode": "danger"}
    assert worker_calls[0] == 3

    with mock.patch.object(
        wmux_session,
        "enable_autonomy",
        side_effect=RuntimeError("Wmux 缺少原生 deck.mode 设置接口；未更改 Autonomy"),
    ) as hard_mock, mock.patch.object(wmux_session.time, "sleep") as sleep_mock:
        with pytest.raises(RuntimeError, match="缺少原生 deck.mode"):
            wmux_session.enable_autonomy_with_retry("ws-worker")
    assert hard_mock.call_count == 1
    sleep_mock.assert_not_called()


def test_concurrent_new_and_ensure_serialization_under_retry(tmp_path, monkeypatch):
    bot, _clock = _setup_new_env(tmp_path, monkeypatch)
    monkeypatch.setattr(fb, "time", time)
    monkeypatch.setattr(fb, "PENDING_LAUNCH_RETRY_BACKOFF", (0.05, 0.05, 0.05, 0.05))
    lock = threading.Lock()
    live_ws = {}
    counter = [0]
    autonomy_count = [0]
    sent = []

    def fake_create(name):
        with lock:
            counter[0] += 1
            ws_id = f"ws-conc-{counter[0]}"
            live_ws[ws_id] = {"id": ws_id, "name": name, "ptyIds": [f"pty-{ws_id}"]}
            return live_ws[ws_id]

    def fake_autonomy(ws_id):
        with lock:
            autonomy_count[0] += 1
            if autonomy_count[0] % 2 == 1:
                raise RuntimeError("Wmux 设置窗口尚未唯一就绪（0 个），未更改 Autonomy")
            return {"ok": True, "mode": "danger"}

    def fake_close(ws_id, force=False):
        with lock:
            live_ws.pop(ws_id, None)
            return {"closed": True}

    monkeypatch.setattr(wmux_session, "_create_workspace", fake_create)
    monkeypatch.setattr(wmux_session, "_ws", lambda ws_id: live_ws.get(ws_id))
    monkeypatch.setattr(wmux_session, "workspaces", lambda: list(live_ws.values()))
    monkeypatch.setattr(wmux_session, "enable_autonomy", fake_autonomy)
    monkeypatch.setattr(wmux_session, "_wait_first_pty", lambda ws_id, **kw: live_ws[ws_id]["ptyIds"][0])
    monkeypatch.setattr(wmux_session, "_wait_shell_ready", lambda pty, **kw: True)
    monkeypatch.setattr(wmux_session, "send_command", lambda pty, ws_id, cmd: sent.append((pty, ws_id)))
    monkeypatch.setattr(wmux_session, "close", fake_close)
    monkeypatch.setattr(wmux_session, "pty_state", lambda pty: (any(pty in w["ptyIds"] for w in live_ws.values()), "Codex CLI"))

    new_errors = []
    ensure_unexpected = []

    def run_new():
        try:
            fb.replace_session(dict(bot), {}, create=True)
        except Exception as exc:
            new_errors.append(exc)

    def run_handoff_ensure():
        try:
            fb.ensure_session(dict(bot), retry_pending=True)
        except Exception as exc:
            new_errors.append(exc)

    def run_normal_ensure():
        try:
            fb.ensure_session(dict(bot))
        except bridge_inbox.RetryableHandoffError:
            pass
        except Exception as exc:
            ensure_unexpected.append(exc)

    targets = [run_new, run_handoff_ensure, run_normal_ensure]
    threads = [
        threading.Thread(target=targets[i % 3])
        for i in range(9)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    fb.ensure_session(dict(bot), retry_pending=True)
    assert new_errors == []
    assert ensure_unexpected == []
    assert len(live_ws) == 1
    rec = fb.load_session(bot["name"])
    assert rec["workspace_id"] in live_ws
    assert rec["pending_launch"] is None


def test_slash_new_handler_distinguishes_cancel_old_close_and_new_launch_errors(tmp_path):
    from tests.test_slash_gate import nested_bridge_function

    async def _run(mode):
        replies = []

        async def fake_reply(_chat_id, text=None, md=None):
            replies.append(md if md is not None else text)

        state = {"rec": {"workspace_id": "ws-old"}}

        def fake_replace(_bot, _defaults, create=False):
            if mode == "cancel":
                raise bridge_inbox.StartupCancelled("启动已让位给待处理的控制命令")
            if mode == "old_close_fail":
                raise RuntimeError("wmux 返回后目标工作区仍存在")
            if mode == "new_fail":
                state["rec"] = None
                raise RuntimeError("自动重试 4 次后仍未就绪（Autonomy 端口探测超时），已清理未启动的空工作区")
            state["rec"] = {"workspace_id": "ws-new"}
            return {"had_session": True, "session": ("ws-new", "pty-new", True, None)}

        env = dict(fb.__dict__)
        env.update(
            asyncio=asyncio,
            time=time,
            Path=Path,
            bridge_inbox=bridge_inbox,
            bot={"name": "unit"},
            account_default={},
            default_account=lambda: "cxp2",
            default_cwd=lambda _b: "D:/repo",
            load_session=lambda _n: state["rec"],
            replace_session=fake_replace,
            durable_inbox=mock.Mock(),
            bridge_outbox=mock.Mock(),
            STATE_DIR=tmp_path,
            agent_runtime=SimpleNamespace(display_name=lambda _b: "Codex"),
            _gate_verdict=mock.Mock(return_value=(True, "主人")),
            receipt=mock.Mock(),
            blog=mock.Mock(),
            reply=fake_reply,
            startup_window={"start": 0, "end": 0},
            close_confirm={"at": 0},
        )
        handler = nested_bridge_function("handle_slash", env)
        await handler("chat-1", "/new", sender="owner", arrived=time.time(), inbound_id="mid-1")
        return replies

    cancel_replies = asyncio.run(_run("cancel"))
    assert any("已让位给新的控制命令" in r for r in cancel_replies)

    old_fail_replies = asyncio.run(_run("old_close_fail"))
    assert any("旧会话未成功关闭，未继续新建" in r for r in old_fail_replies)

    new_fail_replies = asyncio.run(_run("new_fail"))
    assert any("直接重新发 /new" in r for r in new_fail_replies)
    assert not any("旧会话未成功关闭" in r for r in new_fail_replies)

    ok_replies = asyncio.run(_run("ok"))
    assert any("全新的 Codex 已就绪" in r for r in ok_replies)
