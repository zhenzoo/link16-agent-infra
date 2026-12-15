"""Failed startup cleanup must never forget a still-owned workspace."""
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'feishu'))
import feishu_bridge as fb


@pytest.fixture
def scene(tmp_path, monkeypatch):
    bot = {'name': 'bot', 'profile': 'cxp', 'agent': 'codex'}
    launch = {'workspace_id': 'ws', 'pty': 'pty', 'startup_id': 'attempt',
              'profile': 'cxp', 'daemon_fp': 'daemon'}
    monkeypatch.setattr(fb, 'STATE_DIR', tmp_path)
    monkeypatch.setattr(fb, 'blog', Mock())
    monkeypatch.setattr(fb.wmux_session, 'daemon_fingerprint', lambda: 'daemon')
    monkeypatch.setattr(fb.wmux_session, 'workspaces', lambda: [{'id': 'ws', 'ptyIds': ['pty']}])
    monkeypatch.setattr(fb, '_load_startup_failure', lambda *args: {'workspace_id': 'ws', 'pty': 'pty'})
    monkeypatch.setattr(fb.wmux_session, 'shell_tree_idle', Mock(return_value=True))
    monkeypatch.setattr(fb.wmux_session, 'close', Mock(side_effect=[RuntimeError('active-agent label'), {}]))
    monkeypatch.setattr(fb.time, 'sleep', lambda _: None)
    fb._merge_session('bot', {**launch, 'failed_launch': launch, 'jsonl': 'original-history'})
    return bot, launch


def test_failed_shell_cleanup_confirms_exit_and_preserves_history(scene):
    bot, launch = scene
    fb._cleanup_failed_launch(bot, launch)
    assert fb.wmux_session.close.call_args_list[1].kwargs == {'force': True}
    rec = fb.load_session('bot')
    assert rec['failed_launch'] is None and rec['workspace_id'] is None
    assert rec['jsonl'] == 'original-history'


def test_live_or_unknown_worker_retains_failed_binding_and_blocks_second_spawn(scene, monkeypatch):
    bot, launch = scene
    fb.wmux_session.shell_tree_idle.return_value = False
    monkeypatch.setattr(fb, '_invalidate_restart_resume_unlocked', lambda *args: False)
    monkeypatch.setattr(fb.wmux_session, 'spawn', Mock())
    with pytest.raises(RuntimeError, match='尚未确认退出'):
        fb._ensure_session_unlocked(bot)
    assert fb.load_session('bot')['failed_launch'] == launch
    fb.wmux_session.spawn.assert_not_called()
    fb.wmux_session.close.assert_called_once_with('ws')


@pytest.mark.parametrize('change', ['profile', 'daemon', 'pane', 'evidence'])
def test_changed_workspace_never_closed(scene, monkeypatch, change):
    bot, launch = scene
    if change == 'profile':
        launch['profile'] = 'cxp2'
    elif change == 'daemon':
        launch['daemon_fp'] = 'different'
    elif change == 'pane':
        monkeypatch.setattr(fb.wmux_session, 'workspaces', lambda: [{'id': 'ws', 'ptyIds': ['other']}])
    else:
        monkeypatch.setattr(fb, '_load_startup_failure', lambda *args: {})
    with pytest.raises(RuntimeError):
        fb._cleanup_failed_launch(bot, launch)
    fb.wmux_session.close.assert_not_called()


@pytest.fixture
def route_scene(scene, monkeypatch, tmp_path):
    bot, _ = scene
    bot.update(cwd=str(tmp_path), _update_progress=Mock())
    fb.clear_session(bot["name"])
    for key in ("_project_jsonls", "_detect_new_jsonl", "_prepare_worker_update",
                "_release_exited_session_unlocked", "_worker_launcher", "_resumable_claude_jsonl"):
        monkeypatch.setattr(fb, key, Mock(return_value=[] if key == "_project_jsonls" else None))
    monkeypatch.setattr(fb.agent_runtime, "ensure_launch_cwd_trust", Mock())
    monkeypatch.setattr(fb.agent_runtime, "profile_login_state", Mock(return_value={"status": "ok"}))
    monkeypatch.setattr(fb.wmux_session, "close", Mock())
    monkeypatch.setattr(fb.wmux_session, "spawn", Mock(return_value={"workspace_id": "ws", "pty": "pty"}))
    monkeypatch.setattr(fb.network_route, "proxy_url", lambda: "http://127.0.0.1:7890")
    clock = Mock()
    clock.now = 0
    clock.monotonic.side_effect = lambda: clock.now
    clock.sleep.side_effect = lambda remaining: setattr(clock, "now", clock.now + remaining)
    monkeypatch.setattr(fb, "time", clock)
    probe = Mock(return_value=fb.network_route.ProbeResult("proxy", True))
    monkeypatch.setattr(fb.network_route, "probe_route", probe)
    attempts = []
    failure = {"stage": "failed", "profile": "cxp", "account_route_exhausted": True}

    def start(worker, *args, **kwargs):
        attempts.append(worker["_startup_id"])
        record = dict(contract=fb.codex_startup.CONTRACT, bot="bot", startup_id=attempts[-1])
        fb.codex_startup.atomic_write_json(fb.codex_startup.state_path(tmp_path, "bot"), {**record, **failure})
        return len(attempts) == 2

    monkeypatch.setattr(fb, "_finish_worker_startup", start)
    return bot, probe, attempts, failure


def test_new_waits_for_two_consecutive_successes_then_starts_once(route_scene):
    bot, probe, attempts, _ = route_scene
    probe.side_effect = [fb.network_route.ProbeResult("proxy", ok) for ok in (False, True, False, True, True)]
    result = fb.replace_session(bot, fb.agent_runtime.account_snapshot(bot), create=True)
    assert result["session"][:3] == ("ws", "pty", True)
    assert len(set(attempts)) == len(attempts) == 2
    assert probe.call_count == 5
    assert all(c.args[1:] == ("proxy", "http://127.0.0.1:7890") for c in probe.call_args_list)
    fb.wmux_session.close.assert_called_once_with("ws")
    bot["_update_progress"].assert_called_once()


@pytest.mark.parametrize("change", [{"profile": "cxp2"}, {"startup_id": "stale"}, {"stage": "ready"},
                                    {"thread_id": "old"}, {"account_route_exhausted": False}])
def test_unrelated_failure_does_not_retry(route_scene, change):
    bot, probe, attempts, failure = route_scene
    failure.update(change)
    with pytest.raises(RuntimeError):
        fb._new_session_unlocked(bot)
    probe.assert_not_called()
    assert len(attempts) == 1


@pytest.mark.parametrize("case", ["offline", "cancel", "new_owner", "thread", "busy", "normal", "twice"])
def test_route_wait_does_not_duplicate_work(route_scene, case, monkeypatch):
    bot, probe, attempts, _ = route_scene
    if case == "offline":
        probe.return_value = fb.network_route.ProbeResult("proxy", False)
    elif case == "cancel":
        bot["_startup_cancelled"] = lambda: probe.called
    elif case == "new_owner":
        probe.side_effect = lambda *a, **kw: (fb._merge_session("bot", {"pty": "new"}), probe.return_value)[1]
    elif case == "thread":
        fb.codex_startup.state_path(fb.STATE_DIR, "bot", "thread").write_text("{}")
    elif case == "busy":
        fb.wmux_session.close.side_effect = RuntimeError("still running")
        fb.wmux_session.shell_tree_idle.return_value = False
    elif case == "twice":
        start = fb._finish_worker_startup
        monkeypatch.setattr(fb, "_finish_worker_startup", lambda *a, **kw: start(*a, **kw) and False)
    with pytest.raises(fb.bridge_inbox.StartupCancelled if case == "cancel" else RuntimeError):
        (fb.ensure_session if case == "normal" else fb._new_session_unlocked)(bot)
    assert len(attempts) == (2 if case == "twice" else 1)
    if case in ("normal", "busy"):
        probe.assert_not_called()
    if case == "offline":
        assert fb.time.now == fb.CODEX_ROUTE_WAIT_SEC
