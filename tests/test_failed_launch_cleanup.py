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


@pytest.mark.parametrize("profile", ["ccp", "cxp", "kp", "agy"])
def test_pre_routing_ensure_session_failure_raises_non_retryable_not_peer_route_unbound(
    tmp_path, monkeypatch, profile
):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import bridge_inbox_channel

    bot_cfg = {
        "name": "bot-err",
        "profile": profile,
        "app_id": "cli_test",
        "app_secret": "sec_test",
        "at_name": "@bot-err",
        "cwd": str(tmp_path),
    }
    captured = {}

    class FakeChannel:
        def __init__(self, *args, **kwargs):
            self.dispatched = None

        def on(self, *_args, **_kwargs):
            pass

        def bind_inbox(self, wake):
            pass

        async def start_background(self, timeout=None):
            pass

        async def disconnect(self):
            pass

        async def dispatch_saved(self, payload, received, handler):
            text_val = json.loads(payload["message"]["content"])["text"]
            msg = SimpleNamespace(
                id=payload["message"]["message_id"],
                chat_id=payload["message"]["chat_id"],
                chat_type=payload["message"]["chat_type"],
                sender=SimpleNamespace(
                    id=payload["sender"]["sender_id"]["open_id"],
                    open_id=payload["sender"]["sender_id"]["open_id"],
                    is_bot=False,
                ),
                text=text_val,
                content_text=text_val,
                mentions=[],
                resources=[],
                create_time=payload["message"]["create_time"],
                link16_received=received,
                raw_content_type="text",
            )
            await handler(msg)

    async def fake_consume(inbox, dispatch, wake, stopping, log_fn):
        payload = {
            "message": {
                "message_id": "om_fail_startup",
                "message_type": "text",
                "chat_type": "p2p",
                "chat_id": "oc_dm",
                "content": json.dumps({"text": "hello"}),
                "create_time": str(int(time.time() * 1000)),
            },
            "sender": {"sender_id": {"open_id": "ou_owner"}},
        }
        inbox.receive(payload)
        row = inbox.claim()
        try:
            await dispatch(json.loads(row["payload"]), row["received"])
        except Exception as exc:
            captured["exc"] = exc

    import json
    import time

    sent_cards = []

    async def fake_card_send(_ch, chat_id, text, bname, **_kw):
        sent_cards.append((chat_id, text, bname))
        return "card"

    def run_sync(coro):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    if profile == "agy":
        reg = json.loads(fb.agent_runtime.PROFILE_REGISTRY_PATH.read_text(encoding="utf-8"))
        reg["profiles"]["agy"] = {
            "runtime": "agy", "home": "~/.gemini", "launcher": "direct", "label": "Antigravity CLI",
        }
        reg["default_profiles"]["agy"] = "agy"
        reg_path = tmp_path / "profiles.json"
        reg_path.write_text(json.dumps(reg), encoding="utf-8")
        monkeypatch.setattr(fb.agent_runtime, "PROFILE_REGISTRY_PATH", reg_path)
    monkeypatch.setattr(fb.os, "_exit", lambda code: (_ for _ in ()).throw(AssertionError(f"unexpected os._exit({code})")))
    monkeypatch.setattr(fb, "load_bots", lambda: [dict(bot_cfg)])
    monkeypatch.setattr(fb, "is_allowed", lambda *_a, **_kw: True)
    monkeypatch.setattr(fb, "load_owner", lambda *_a: "ou_owner")
    monkeypatch.setattr(fb, "thumbs_up", lambda *_a, **_kw: None)
    monkeypatch.setattr(fb, "blog", lambda *_a, **_kw: None)
    monkeypatch.setattr(fb, "card_send", fake_card_send)
    monkeypatch.setattr(fb, "_catchup_missed_owner_dm", lambda *_a, **_kw: 0)
    monkeypatch.setattr(fb, "_reuse_check", lambda *_a: (False, False, "无会话记录"))
    monkeypatch.setattr(fb, "current_cwd", lambda *_a: str(tmp_path))
    monkeypatch.setattr(fb, "ensure_session", Mock(side_effect=RuntimeError("模拟启动未完成")))
    def proxy_ok(apply=True, runtime=None, **_kw):
        captured["proxy_runtime"] = runtime
        if runtime == "kimi":
            return {"status": "not_required", "runtime": "kimi"}
        return {"status": "ok"}

    monkeypatch.setattr(fb.network_route, "ensure_agent_proxy", proxy_ok)
    monkeypatch.setattr(fb.bridge_inbox, "consume", fake_consume)
    monkeypatch.setattr(bridge_inbox_channel, "DurableFeishuChannel", FakeChannel)
    monkeypatch.setattr(bridge_inbox_channel, "install_fast_ssl_cafile_loader", lambda: None)
    monkeypatch.setattr(asyncio, "run", run_sync)

    fb._run_bot("bot-err")

    assert isinstance(captured.get("exc"), fb.bridge_inbox.NonRetryableHandoffError)
    assert "模拟启动未完成" in str(captured["exc"])
    assert any("❌ 启动失败：模拟启动未完成" in text for _, text, _ in sent_cards)
    assert not any("准备步骤失败" in text for _, text, _ in sent_cards)
    assert captured["proxy_runtime"] == {"ccp": "claude", "cxp": "codex", "kp": "kimi", "agy": "agy"}[profile]


@pytest.mark.parametrize(
    ("profile", "runtime_name", "screen", "detail", "egress_down", "expect_network"),
    [
        ("ccp", "claude", "Unable to connect to Anthropic services", "", True, True),
        ("cxp", "codex", "model unavailable", "account route failed", True, True),
        ("agy", "agy", "Welcome to the Antigravity CLI. You are currently not signed in.", "", True, True),
        ("kp", "kimi", "dial tcp 1.2.3.4:443: i/o timeout", "worker failed: i/o timeout", False, True),
        ("kp", "kimi", "normal kimi error", "config parse error", True, False),
    ],
)
def test_startup_network_proxy_failure_classified_across_all_four_platforms(
    tmp_path, monkeypatch, profile, runtime_name, screen, detail, egress_down, expect_network
):
    import json

    if profile == "agy":
        reg = json.loads(fb.agent_runtime.PROFILE_REGISTRY_PATH.read_text(encoding="utf-8"))
        reg["profiles"]["agy"] = {
            "runtime": "agy", "home": "~/.gemini", "launcher": "direct", "label": "Antigravity CLI",
        }
        reg["default_profiles"]["agy"] = "agy"
        reg_path = tmp_path / "profiles.json"
        reg_path.write_text(json.dumps(reg), encoding="utf-8")
        monkeypatch.setattr(fb.agent_runtime, "PROFILE_REGISTRY_PATH", reg_path)

    bot = {"name": f"bot-{runtime_name}", "profile": profile, "agent": runtime_name}
    egress_res = (
        {
            "ok": False,
            "kind": "egress_down",
            "proxy": "http://127.0.0.1:7897",
            "error": "TimeoutError: timed out",
            "detail": "网络/代理故障：上游 VPN 节点断流",
        }
        if egress_down
        else {"ok": True, "kind": "ok", "proxy": "http://127.0.0.1:7897", "error": "", "detail": ""}
    )
    monkeypatch.setattr(fb, "_recent_agy_oauth_network_error", lambda *_a, **_kw: None)
    monkeypatch.setattr(fb.network_route, "diagnose_proxy_egress", lambda *_a, **_kw: egress_res)

    stage, reason = fb._diagnose_startup_failure(
        bot,
        "agent-started-not-ready",
        detail or "agent 已在启动或被弹窗阻塞",
        screen,
        account_route_exhausted=(runtime_name == "codex"),
    )
    if expect_network:
        assert stage == "network-proxy-unavailable"
        assert "网络/代理故障" in reason
    else:
        assert stage == "agent-started-not-ready"
        assert "网络/代理故障" not in reason


@pytest.mark.parametrize("profile", ["ccp", "cxp", "agy"])
def test_dm_cold_start_proxy_egress_down_alerts_network_proxy_fault_without_spawning(
    tmp_path, monkeypatch, profile
):
    import asyncio
    import json
    import time
    from types import SimpleNamespace
    import bridge_inbox_channel

    bot_cfg = {
        "name": "bot-net",
        "profile": profile,
        "app_id": "cli_test",
        "app_secret": "sec_test",
        "at_name": "@bot-net",
        "cwd": str(tmp_path),
    }
    captured = {}

    class FakeChannel:
        def __init__(self, *args, **kwargs):
            pass

        def on(self, *_args, **_kwargs):
            pass

        def bind_inbox(self, wake):
            pass

        async def start_background(self, timeout=None):
            pass

        async def disconnect(self):
            pass

        async def dispatch_saved(self, payload, received, handler):
            text_val = json.loads(payload["message"]["content"])["text"]
            msg = SimpleNamespace(
                id=payload["message"]["message_id"],
                chat_id=payload["message"]["chat_id"],
                chat_type=payload["message"]["chat_type"],
                sender=SimpleNamespace(
                    id=payload["sender"]["sender_id"]["open_id"],
                    open_id=payload["sender"]["sender_id"]["open_id"],
                    is_bot=False,
                ),
                text=text_val,
                content_text=text_val,
                mentions=[],
                resources=[],
                create_time=payload["message"]["create_time"],
                link16_received=received,
                raw_content_type="text",
            )
            await handler(msg)

    async def fake_consume(inbox, dispatch, wake, stopping, log_fn):
        payload = {
            "message": {
                "message_id": "om_proxy_down",
                "message_type": "text",
                "chat_type": "p2p",
                "chat_id": "oc_dm",
                "content": json.dumps({"text": "hello"}),
                "create_time": str(int(time.time() * 1000)),
            },
            "sender": {"sender_id": {"open_id": "ou_owner"}},
        }
        inbox.receive(payload)
        row = inbox.claim()
        try:
            await dispatch(json.loads(row["payload"]), row["received"])
        except Exception as exc:
            captured["exc"] = exc

    sent_cards = []

    async def fake_card_send(_ch, chat_id, text, bname, **_kw):
        sent_cards.append((chat_id, text, bname))
        return "card"

    def run_sync(coro):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    if profile == "agy":
        reg = json.loads(fb.agent_runtime.PROFILE_REGISTRY_PATH.read_text(encoding="utf-8"))
        reg["profiles"]["agy"] = {
            "runtime": "agy", "home": "~/.gemini", "launcher": "direct", "label": "Antigravity CLI",
        }
        reg["default_profiles"]["agy"] = "agy"
        reg_path = tmp_path / "profiles.json"
        reg_path.write_text(json.dumps(reg), encoding="utf-8")
        monkeypatch.setattr(fb.agent_runtime, "PROFILE_REGISTRY_PATH", reg_path)
    ensure_mock = Mock(side_effect=AssertionError("ensure_session must not spawn when proxy egress is down"))
    monkeypatch.setattr(fb.os, "_exit", lambda code: (_ for _ in ()).throw(AssertionError(f"unexpected os._exit({code})")))
    monkeypatch.setattr(fb, "load_bots", lambda: [dict(bot_cfg)])
    monkeypatch.setattr(fb, "is_allowed", lambda *_a, **_kw: True)
    monkeypatch.setattr(fb, "load_owner", lambda *_a: "ou_owner")
    monkeypatch.setattr(fb, "thumbs_up", lambda *_a, **_kw: None)
    monkeypatch.setattr(fb, "blog", lambda *_a, **_kw: None)
    monkeypatch.setattr(fb, "card_send", fake_card_send)
    monkeypatch.setattr(fb, "_catchup_missed_owner_dm", lambda *_a, **_kw: 0)
    monkeypatch.setattr(fb, "_reuse_check", lambda *_a: (False, False, "无会话记录"))
    monkeypatch.setattr(fb, "current_cwd", lambda *_a: str(tmp_path))
    monkeypatch.setattr(fb, "ensure_session", ensure_mock)
    monkeypatch.setattr(
        fb.network_route,
        "ensure_agent_proxy",
        lambda apply=True, **_kw: {"status": "listening", "proxy": "http://127.0.0.1:7897"},
    )
    monkeypatch.setattr(
        fb.network_route,
        "diagnose_proxy_egress",
        lambda *_a, **_kw: {
            "ok": False,
            "kind": "egress_down",
            "proxy": "http://127.0.0.1:7897",
            "error": "TimeoutError: timed out",
            "detail": "网络/代理故障：本地代理 http://127.0.0.1:7897 端口虽在监听，但上游 VPN 节点断流/连不上外网（TimeoutError: timed out）；请检查并切换 VPN 节点后重试",
        },
    )
    monkeypatch.setattr(fb.bridge_inbox, "consume", fake_consume)
    monkeypatch.setattr(bridge_inbox_channel, "DurableFeishuChannel", FakeChannel)
    monkeypatch.setattr(bridge_inbox_channel, "install_fast_ssl_cafile_loader", lambda: None)
    monkeypatch.setattr(asyncio, "run", run_sync)

    fb._run_bot("bot-net")

    assert isinstance(captured.get("exc"), fb.network_route.AgentProxyUnavailable)
    ensure_mock.assert_not_called()
    assert any("网络/代理故障" in text and "上游 VPN 节点断流" in text for _, text, _ in sent_cards)
    assert not any("正在用账号" in text for _, text, _ in sent_cards)
