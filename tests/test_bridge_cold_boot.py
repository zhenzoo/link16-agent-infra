#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import bridge_control as bc  # noqa: E402
import bridge_inbox as bi  # noqa: E402
import bridge_inbox_channel as bic  # noqa: E402
import bridge_process as bp  # noqa: E402
import feishu_bridge as fb  # noqa: E402
import owner_card_guard  # noqa: E402
from lark_channel.channel.bot_identity import BotIdentity  # noqa: E402
from lark_channel.channel.config import TransportConfig  # noqa: E402
from lark_channel.event.dispatcher_handler import EventDispatcherHandler  # noqa: E402
from lark_channel.ws.client import Client as RawWSClient  # noqa: E402
from lark_channel.ws.pb.pbbp2_pb2 import Frame  # noqa: E402


def _wire_event_frame(mid: str, text: str, *, sender_id: str = "ou_owner", chat_type: str = "p2p", mentions=None):
    packet = Frame(SeqID=1, LogID=1, service=1, method=1)
    for key, value in dict(message_id=f"wire-{mid}", trace_id=f"tr-{mid}", sum="1", seq="0", type="event").items():
        header = packet.headers.add()
        header.key, header.value = key, value
    msg = {
        "message_id": mid,
        "chat_id": "oc_chat_1",
        "chat_type": chat_type,
        "create_time": str(int(time.time() * 1000)),
        "message_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
        "mentions": list(mentions or []),
    }
    sender = {"sender_id": {"open_id": sender_id}, "sender_type": "user"}
    packet.payload = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": f"evt_{mid}", "event_type": "im.message.receive_v1", "app_id": "cli_unit"},
            "event": {"message": msg, "sender": sender},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    return packet


def _deliver_wire_frames(ch: bic.DurableFeishuChannel, frames: list[Frame]) -> list[int]:
    client = object.__new__(RawWSClient)
    client._conn_id = "unit-conn"
    client._event_handler = (
        EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(ch._on_p2_im_message_receive_v1)
        .build()
    )
    codes: list[int] = []

    async def write(raw: bytes):
        reply = Frame()
        reply.ParseFromString(raw)
        codes.append(int(json.loads(reply.payload)["code"]))

    client._write_message = write

    async def run_all():
        for frame in frames:
            await client._handle_data_frame(frame)

    asyncio.run(run_all())
    return codes


class _FakeWSClient:
    def __init__(self, app_id, app_secret, **kwargs):
        self.app_id = app_id
        self.app_secret = app_secret
        self.kwargs = kwargs
        self._conn = None
        self._reconnect_nonce = 30
        self._reconnect_interval = 120
        self._reconnect_count = -1
        self._ping_interval = 120
        self.on_reconnecting = lambda: None
        self.on_reconnected = lambda: None
        self.started_snapshot = None
        self.stopped = threading.Event()
        self.ready_signal = threading.Event()

    def start(self):
        self.started_snapshot = {
            "nonce": self._reconnect_nonce,
            "interval": self._reconnect_interval,
        }
        self._conn = object()
        self.ready_signal.set()
        self.stopped.wait(timeout=5.0)

    def stop(self):
        self._conn = None
        self.stopped.set()


def test_identity_cache_roundtrip_and_corruption_defense(tmp_path):
    cache = bic.identity_cache_path(tmp_path, "tb26-unit")
    assert bic.load_cached_bot_identity(cache, "cli_a") is None

    ident = BotIdentity(open_id="ou_bot_valid_123", user_id="u_1", name="unit-bot", app_id="cli_a")
    assert bic.save_cached_bot_identity(cache, "tb26-unit", "cli_a", ident) is True
    loaded = bic.load_cached_bot_identity(cache, "cli_a")
    assert loaded is not None
    assert loaded.open_id == "ou_bot_valid_123"
    assert loaded.user_id == "u_1"
    assert loaded.name == "unit-bot"
    assert loaded.app_id == "cli_a"

    assert bic.load_cached_bot_identity(cache, "cli_rotated_other") is None

    bad_app = BotIdentity(open_id="ou_bot_valid_123", app_id="cli_other")
    assert bic.save_cached_bot_identity(cache, "tb26-unit", "cli_a", bad_app) is False
    bad_oid = BotIdentity(open_id="not_an_open_id", app_id="cli_a")
    assert bic.save_cached_bot_identity(cache, "tb26-unit", "cli_a", bad_oid) is False

    for corrupt in (
        b"",
        b"{truncated",
        b"\xff\xfe\xfd",
        b"[]",
        json.dumps({"schema": "wrong", "app_id": "cli_a", "open_id": "ou_ok"}).encode(),
        json.dumps({"schema": bic.IDENTITY_CACHE_SCHEMA, "app_id": "cli_a", "open_id": ""}).encode(),
        json.dumps({"schema": bic.IDENTITY_CACHE_SCHEMA, "app_id": "cli_a", "open_id": "ou_bad space"}).encode(),
    ):
        cache.write_bytes(corrupt)
        assert bic.load_cached_bot_identity(cache, "cli_a") is None


def test_identity_cache_concurrent_read_write_stress(tmp_path):
    cache = bic.identity_cache_path(tmp_path, "tb26-concurrent")
    seed = BotIdentity(open_id="ou_seed_000", name="seed", app_id="cli_stress")
    assert bic.save_cached_bot_identity(cache, "tb26-concurrent", "cli_stress", seed) is True
    errors: list[Exception] = []

    def worker(idx: int):
        try:
            for step in range(25):
                if idx % 2 == 0:
                    ident = BotIdentity(
                        open_id=f"ou_worker_{idx}_{step}",
                        name=f"bot-{idx}-{step}",
                        app_id="cli_stress",
                    )
                    bic.save_cached_bot_identity(cache, "tb26-concurrent", "cli_stress", ident)
                else:
                    got = bic.load_cached_bot_identity(cache, "cli_stress")
                    if got is not None:
                        assert got.open_id.startswith("ou_")
                        assert got.app_id == "cli_stress"
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(worker, i) for i in range(12)]
        for fut in futs:
            fut.result(timeout=15)
    assert errors == []
    final = bic.load_cached_bot_identity(cache, "cli_stress")
    assert final is not None and final.open_id.startswith("ou_")


def test_warm_cache_zero_blocking_fetch_and_zero_nack_on_burst(tmp_path, monkeypatch):
    inbox = bi.Inbox(tmp_path, "tb26-warm")
    cache = bic.identity_cache_path(tmp_path, "tb26-warm")
    bic.save_cached_bot_identity(
        cache,
        "tb26-warm",
        "cli_warm",
        BotIdentity(open_id="ou_warm_bot", name="old-name", app_id="cli_warm"),
    )
    fetch_calls = []
    refreshed = threading.Event()

    async def fake_fetch(config):
        fetch_calls.append(time.monotonic())
        refreshed.set()
        return BotIdentity(open_id="ou_warm_bot", name="fresh-name", app_id="cli_warm")

    created_ws: list[_FakeWSClient] = []

    def make_ws(*args, **kwargs):
        ws = _FakeWSClient(*args, **kwargs)
        created_ws.append(ws)
        return ws

    monkeypatch.setattr(bic, "fetch_bot_identity", fake_fetch)
    monkeypatch.setattr("lark_channel.channel.channel.WSClient", make_ws)

    ch = bic.DurableFeishuChannel(
        inbox=inbox,
        allow_dm=lambda sender: sender == "ou_owner",
        bot_name="tb26-warm",
        identity_cache_path=cache,
        endpoint_probe=lambda: True,
        warm_refresh_delay=0.05,
        app_id="cli_warm",
        app_secret="sec_warm",
        transport=TransportConfig(kind="ws", trust_env_proxy=False),
    )
    assert ch.bot_identity is not None
    assert ch.bot_identity.open_id == "ou_warm_bot"
    ch._store_bot_identity(None)
    assert ch.bot_identity is not None and ch.bot_identity.open_id == "ou_warm_bot"

    t = threading.Thread(target=ch.start, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while not created_ws or not created_ws[0].ready_signal.is_set():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert fetch_calls == []
        assert created_ws[0].started_snapshot["nonce"] <= bic.INITIAL_WS_RECONNECT_NONCE_SEC
        assert created_ws[0].started_snapshot["interval"] <= bic.INITIAL_WS_RECONNECT_INTERVAL_SEC

        frames = [
            _wire_event_frame("om_close", "/close", sender_id="ou_owner"),
            _wire_event_frame("om_acc", "/account cxp2", sender_id="ou_owner"),
            _wire_event_frame("om_self", "echo", sender_id="ou_warm_bot"),
            _wire_event_frame("om_stranger", "spam", sender_id="ou_stranger"),
            _wire_event_frame(
                "om_grp_hit",
                "@bot hi",
                sender_id="ou_peer",
                chat_type="group",
                mentions=[{"key": "@_user_1", "id": {"open_id": "ou_warm_bot"}, "name": "bot"}],
            ),
            _wire_event_frame("om_grp_miss", "other", sender_id="ou_peer", chat_type="group", mentions=[]),
        ]
        for i in range(94):
            frames.append(_wire_event_frame(f"om_burst_{i}", f"msg {i}", sender_id="ou_owner"))
        codes = _deliver_wire_frames(ch, frames)
        assert len(codes) == 100
        assert all(code == 200 for code in codes)
        assert inbox.get("om_close")["state"] == "queued"
        assert inbox.get("om_acc")["state"] == "queued"
        assert inbox.get("om_grp_hit")["state"] == "queued"
        assert inbox.get("om_self") is None
        assert inbox.get("om_stranger") is None
        assert inbox.get("om_grp_miss") is None

        assert refreshed.wait(timeout=3.0)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            updated = bic.load_cached_bot_identity(cache, "cli_warm")
            if updated and updated.name == "fresh-name":
                break
            time.sleep(0.02)
        updated = bic.load_cached_bot_identity(cache, "cli_warm")
        assert updated is not None and updated.name == "fresh-name"
    finally:
        ch.stop()
        t.join(timeout=5.0)

def test_cold_cache_resolves_identity_before_opening_ws_even_under_flaky_boot(tmp_path, monkeypatch):
    inbox = bi.Inbox(tmp_path, "tb26-cold")
    cache = bic.identity_cache_path(tmp_path, "tb26-cold")
    timeline = []
    probe_attempts = [0]
    fetch_attempts = [0]

    def flaky_probe():
        probe_attempts[0] += 1
        timeline.append(f"probe:{probe_attempts[0]}")
        return probe_attempts[0] >= 3

    async def flaky_fetch(config):
        fetch_attempts[0] += 1
        timeline.append(f"fetch:{fetch_attempts[0]}")
        if fetch_attempts[0] == 1:
            return None
        if fetch_attempts[0] == 2:
            raise TimeoutError("cold boot timeout")
        return BotIdentity(open_id="ou_cold_resolved", name="cold-bot", app_id="cli_cold")

    created_ws: list[_FakeWSClient] = []

    def make_ws(*args, **kwargs):
        timeline.append(f"ws_created:has_identity={ch.bot_identity is not None}")
        ws = _FakeWSClient(*args, **kwargs)
        created_ws.append(ws)
        return ws

    monkeypatch.setattr(bic, "fetch_bot_identity", flaky_fetch)
    monkeypatch.setattr("lark_channel.channel.channel.WSClient", make_ws)

    ch = bic.DurableFeishuChannel(
        inbox=inbox,
        allow_dm=lambda sender: sender == "ou_owner",
        bot_name="tb26-cold",
        identity_cache_path=cache,
        endpoint_probe=flaky_probe,
        retry_delays=(0.01, 0.01),
        app_id="cli_cold",
        app_secret="sec_cold",
        transport=TransportConfig(kind="ws", trust_env_proxy=False),
    )
    assert ch.bot_identity is None

    t = threading.Thread(target=ch.start, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while not created_ws or not created_ws[0].ready_signal.is_set():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert "ws_created:has_identity=True" in timeline
        assert ch.bot_identity is not None
        assert ch.bot_identity.open_id == "ou_cold_resolved"
        persisted = bic.load_cached_bot_identity(cache, "cli_cold")
        assert persisted is not None and persisted.open_id == "ou_cold_resolved"
        codes = _deliver_wire_frames(ch, [_wire_event_frame("om_first", "/close")])
        assert codes == [200]
        assert inbox.get("om_first")["state"] == "queued"
    finally:
        ch.stop()
        t.join(timeout=5.0)

def test_offline_cold_boot_is_immediately_interruptible_by_stop(tmp_path, monkeypatch):
    inbox = bi.Inbox(tmp_path, "tb26-offline")
    created_ws = []

    def forbid_ws(*args, **kwargs):
        created_ws.append(True)
        raise AssertionError("WS must never open while offline and identity unresolved")

    monkeypatch.setattr("lark_channel.channel.channel.WSClient", forbid_ws)

    ch = bic.DurableFeishuChannel(
        inbox=inbox,
        allow_dm=lambda _: True,
        bot_name="tb26-offline",
        identity_cache_path=bic.identity_cache_path(tmp_path, "tb26-offline"),
        endpoint_probe=lambda: False,
        retry_delays=(10.0,),
        app_id="cli_off",
        app_secret="sec_off",
    )
    t = threading.Thread(target=ch.start, daemon=True)
    t.start()
    time.sleep(0.08)
    t0 = time.monotonic()
    ch.stop()
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert (time.monotonic() - t0) < 2.0
    assert created_ws == []


def test_warm_background_refresh_failure_never_clobbers_cached_identity(tmp_path, monkeypatch):
    inbox = bi.Inbox(tmp_path, "tb26-refresh-fail")
    cache = bic.identity_cache_path(tmp_path, "tb26-refresh-fail")
    bic.save_cached_bot_identity(
        cache,
        "tb26-refresh-fail",
        "cli_rf",
        BotIdentity(open_id="ou_keep_me", name="keep-me", app_id="cli_rf"),
    )
    attempted = threading.Event()

    async def failing_fetch(config):
        attempted.set()
        raise ConnectionResetError(10054, "transient reset")

    created_ws: list[_FakeWSClient] = []
    monkeypatch.setattr(bic, "fetch_bot_identity", failing_fetch)
    monkeypatch.setattr("lark_channel.channel.channel.WSClient", lambda *a, **k: (created_ws.append(_FakeWSClient(*a, **k)) or created_ws[-1]))

    ch = bic.DurableFeishuChannel(
        inbox=inbox,
        allow_dm=lambda s: s == "ou_owner",
        bot_name="tb26-refresh-fail",
        identity_cache_path=cache,
        endpoint_probe=lambda: True,
        warm_refresh_delay=0.02,
        app_id="cli_rf",
        app_secret="sec_rf",
    )
    t = threading.Thread(target=ch.start, daemon=True)
    t.start()
    try:
        assert attempted.wait(timeout=3.0)
        time.sleep(0.05)
        assert ch.bot_identity is not None and ch.bot_identity.open_id == "ou_keep_me"
        assert _deliver_wire_frames(ch, [_wire_event_frame("om_after_fail", "/account cxp2")]) == [200]
    finally:
        ch.stop()
        t.join(timeout=5.0)

def test_real_socket_endpoint_probe_open_and_closed():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    try:
        assert bic.probe_feishu_endpoint(f"http://127.0.0.1:{port}", timeout=1.0) is True
    finally:
        srv.close()
    assert bic.probe_feishu_endpoint(f"http://127.0.0.1:{port}", timeout=0.3) is False


def test_ws_configure_restores_authoritative_server_intervals():
    ws = RawWSClient("cli_unit", "sec_unit")
    ws._reconnect_nonce = bic.INITIAL_WS_RECONNECT_NONCE_SEC
    ws._reconnect_interval = bic.INITIAL_WS_RECONNECT_INTERVAL_SEC
    ws._configure(SimpleNamespace(ReconnectCount=-1, ReconnectInterval=90, ReconnectNonce=30, PingInterval=120))
    assert ws._reconnect_interval == 90
    assert ws._reconnect_nonce == 30
    assert ws._ping_interval == 120


def test_ensure_no_proxy_merges_existing_values_without_overwriting(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    fb._ensure_no_proxy("feishu.cn", "larkoffice.com")
    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1,feishu.cn,larkoffice.com"
    fb._ensure_no_proxy("feishu.cn", "larkoffice.com")
    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1,feishu.cn,larkoffice.com"


def test_reboot_window_startup_catchup_executes_slash_and_dedupes_5min_ws_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    monkeypatch.setattr(fb, "ALLOWED_OPEN_IDS", set())
    monkeypatch.setattr(owner_card_guard, "_registered_group_chat_ids", lambda *a, **k: set())

    bot = {"name": "tb26-baseball-7", "app_id": "cli_b7", "app_secret": "sec_b7"}
    fb.save_owner("tb26-baseball-7", "ou_owner")
    fb.save_session("tb26-baseball-7", {"chat_id": "oc_dm_b7", "open_id": "ou_owner"})

    inbox = bi.Inbox(tmp_path, "tb26-baseball-7")
    inbox.receive(
        {
            "event_id": "evt_prior",
            "message": {"message_id": "om_prior_handled", "chat_id": "oc_dm_b7", "chat_type": "p2p", "message_type": "text", "content": '{"text":"old"}'},
            "sender": {"sender_id": {"open_id": "ou_owner"}, "sender_type": "user"},
        }
    )
    inbox.claim()
    inbox.finish("om_prior_handled")

    now = 1797251425.0
    close_ts = now - 45.0
    account_ts = now - 28.0
    items = [
        {
            "message_id": "om_prior_handled",
            "chat_id": "oc_dm_b7",
            "create_time": str(int((now - 100.0) * 1000)),
            "deleted": False,
            "msg_type": "text",
            "body": {"content": json.dumps({"text": "old"})},
            "sender": {"id": "ou_owner", "id_type": "open_id", "sender_type": "user"},
        },
        {
            "message_id": "om_reboot_close",
            "chat_id": "oc_dm_b7",
            "create_time": str(int(close_ts * 1000)),
            "deleted": False,
            "msg_type": "text",
            "body": {"content": json.dumps({"text": "/close"})},
            "sender": {"id": "ou_owner", "id_type": "open_id", "sender_type": "user"},
        },
        {
            "message_id": "om_reboot_account",
            "chat_id": "oc_dm_b7",
            "create_time": str(int(account_ts * 1000)),
            "deleted": False,
            "msg_type": "text",
            "body": {"content": json.dumps({"text": "/account cxp2"})},
            "sender": {"id": "ou_owner", "id_type": "open_id", "sender_type": "user"},
        },
    ]

    woke = []
    seen_ids: set[str] = set()
    queued = fb._catchup_missed_owner_dm(
        bot,
        inbox,
        now - fb.STARTUP_CATCHUP_WINDOW_SEC,
        now,
        state_dir=tmp_path,
        seen_ids=seen_ids,
        wake_fn=lambda: woke.append(True),
        fetch_fn=lambda *a, **k: items,
        label="启动补拉",
        skip_replied_when_empty=True,
    )
    assert queued == 2
    assert woke == [True]
    first = inbox.claim()
    second = inbox.claim()
    assert first["id"] == "om_reboot_close"
    assert second["id"] == "om_reboot_account"
    assert fb._stale_slash_lag("/close", close_ts, now) is None
    assert fb._stale_slash_lag("/account", account_ts, now) is None

    late_ws_close = json.loads(first["payload"])
    late_ws_close["event_id"] = "evt_feishu_5min_retry"
    assert inbox.receive(late_ws_close) is False


def test_startup_catchup_empty_state_skips_already_replied_messages_only(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    monkeypatch.setattr(fb, "ALLOWED_OPEN_IDS", set())
    monkeypatch.setattr(owner_card_guard, "_registered_group_chat_ids", lambda *a, **k: set())

    bot = {"name": "tb26-fresh", "app_id": "cli_f", "app_secret": "sec_f"}
    fb.save_owner("tb26-fresh", "ou_owner")
    fb.save_session("tb26-fresh", {"chat_id": "oc_dm_f", "open_id": "ou_owner"})
    inbox = bi.Inbox(tmp_path, "tb26-fresh")

    now = 1797251500.0
    items = [
        {
            "message_id": "om_answered_user",
            "chat_id": "oc_dm_f",
            "create_time": str(int((now - 90.0) * 1000)),
            "deleted": False,
            "msg_type": "text",
            "body": {"content": json.dumps({"text": "/close"})},
            "sender": {"id": "ou_owner", "id_type": "open_id", "sender_type": "user"},
        },
        {
            "message_id": "om_bot_reply",
            "chat_id": "oc_dm_f",
            "create_time": str(int((now - 85.0) * 1000)),
            "deleted": False,
            "msg_type": "interactive",
            "body": {"content": "{}"},
            "sender": {"id": "cli_f", "id_type": "app_id", "sender_type": "app"},
        },
        {
            "message_id": "om_unanswered_user",
            "chat_id": "oc_dm_f",
            "create_time": str(int((now - 20.0) * 1000)),
            "deleted": False,
            "msg_type": "text",
            "body": {"content": json.dumps({"text": "/account cxp2"})},
            "sender": {"id": "ou_owner", "id_type": "open_id", "sender_type": "user"},
        },
    ]

    queued = fb._catchup_missed_owner_dm(
        bot,
        inbox,
        now - fb.STARTUP_CATCHUP_WINDOW_SEC,
        now,
        state_dir=tmp_path,
        fetch_fn=lambda *a, **k: items,
        label="启动补拉",
        skip_replied_when_empty=True,
    )
    assert queued == 1
    assert inbox.get("om_answered_user") is None
    assert inbox.get("om_unanswered_user") is not None


def test_fleet_preflight_waits_for_network_and_falls_back_on_offline():
    calls = [0]
    clock = [0.0]

    def probe_flaky():
        calls[0] += 1
        return calls[0] >= 4

    def fake_sleep(sec):
        clock[0] += sec

    assert fb._wait_fleet_feishu_ready(max_wait=10.0, probe=probe_flaky, sleep_fn=fake_sleep, clock=lambda: clock[0]) is True
    assert calls[0] == 4
    assert clock[0] == pytest.approx(3.0)

    clock2 = [0.0]
    assert (
        fb._wait_fleet_feishu_ready(
            max_wait=3.0,
            probe=lambda: False,
            sleep_fn=lambda s: clock2.__setitem__(0, clock2[0] + s),
            clock=lambda: clock2[0],
        )
        is False
    )
    assert clock2[0] >= 3.0


def test_fleet_wave_start_caps_concurrency_and_isolates_slow_or_crashed_bots(tmp_path, monkeypatch):
    monkeypatch.setattr(bp, "LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(bp, "windows_managed", lambda: True)
    monkeypatch.setattr(bp, "in_restart_worker", True)
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(fb, "LOG_DIR", tmp_path / "logs")
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(fb, "BOOT_WAVE_CONCURRENCY", 3)
    monkeypatch.setattr(fb, "BOOT_WAVE_WAIT_SEC", 0.25)
    monkeypatch.setattr(fb, "BOOT_LAUNCH_STAGGER_SEC", 0.0)
    monkeypatch.setattr(fb, "_wait_fleet_feishu_ready", lambda *a, **k: True)
    monkeypatch.setattr(bp, "query_processes", lambda *a, **k: [])

    bots = [{"name": f"tb26-bot-{i:02d}"} for i in range(1, 21)]
    monkeypatch.setattr(fb, "load_bots", lambda: bots)

    launched_pids: dict[str, int] = {}
    ready_at: dict[int, float] = {}
    active_starting = set()
    peak_in_flight = [0]
    next_pid = [1000]

    def launch_service(script, project, _flag, name):
        pid = next_pid[0]
        next_pid[0] += 1
        launched_pids[name] = pid
        if name == "tb26-bot-02":
            ready_at[pid] = time.monotonic() + 0.40
        else:
            ready_at[pid] = time.monotonic() + 0.03
        active_starting.add(pid)
        cur = sum(1 for p0 in active_starting if time.monotonic() < ready_at[p0])
        peak_in_flight[0] = max(peak_in_flight[0], cur)
        return pid

    def is_ready(name, pid):
        if time.monotonic() >= ready_at[pid]:
            active_starting.discard(pid)
            return True
        return False

    guardians = []
    monkeypatch.setattr(bp, "launch_service", launch_service)
    monkeypatch.setattr(bp, "process_alive", lambda pid: True)
    monkeypatch.setattr(fb, "_is_bridge_ready", is_ready)
    monkeypatch.setattr(fb.subprocess, "run", lambda cmd, **kw: guardians.append(Path(cmd[1]).name))

    fb.cmd_start()
    assert len(launched_pids) == 20
    assert peak_in_flight[0] <= 4
    assert guardians == ["bridge_watchdog.py", "bridge_cron.py"]


def test_fleet_wave_start_continues_when_one_bot_crashes_and_still_starts_guardians(tmp_path, monkeypatch):
    monkeypatch.setattr(bp, "LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(bp, "windows_managed", lambda: True)
    monkeypatch.setattr(bp, "in_restart_worker", True)
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(fb, "LOG_DIR", tmp_path / "logs")
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(fb, "BOOT_WAVE_CONCURRENCY", 2)
    monkeypatch.setattr(fb, "BOOT_WAVE_WAIT_SEC", 0.2)
    monkeypatch.setattr(fb, "BOOT_LAUNCH_STAGGER_SEC", 0.0)
    monkeypatch.setattr(fb, "_wait_fleet_feishu_ready", lambda *a, **k: True)
    monkeypatch.setattr(bp, "query_processes", lambda *a, **k: [])

    bots = [{"name": f"tb26-b{i}"} for i in range(1, 7)]
    monkeypatch.setattr(fb, "load_bots", lambda: bots)

    dead_pid = 2002
    pids = {}

    def launch_service(script, project, _flag, name):
        pid = 2000 + int(name[-1])
        pids[name] = pid
        return pid

    guardians = []
    monkeypatch.setattr(bp, "launch_service", launch_service)
    monkeypatch.setattr(bp, "process_alive", lambda pid: pid != dead_pid)
    monkeypatch.setattr(fb, "_is_bridge_ready", lambda name, pid: pid != dead_pid)
    monkeypatch.setattr(fb.subprocess, "run", lambda cmd, **kw: guardians.append(Path(cmd[1]).name))

    with pytest.raises(bp.ProcessControlError, match="tb26-b2 启动失败"):
        fb.cmd_start()
    assert len(pids) == 6
    assert guardians == ["bridge_watchdog.py", "bridge_cron.py"]


def test_13_bot_parallel_cold_boot_stress_zero_nack(tmp_path, monkeypatch):
    bot_count = 13
    per_bot_probe = {i: 0 for i in range(bot_count)}
    per_bot_fetch = {i: 0 for i in range(bot_count)}
    ws_map: dict[str, _FakeWSClient] = {}
    ws_lock = threading.Lock()

    async def flaky_fetch(config):
        idx = int(config.app_id.split("_")[-1])
        per_bot_fetch[idx] += 1
        if per_bot_fetch[idx] <= 2:
            await asyncio.sleep(0.01)
            return None
        return BotIdentity(open_id=f"ou_bot_{idx:02d}", name=f"bot-{idx:02d}", app_id=config.app_id)

    def make_ws(app_id, app_secret, **kwargs):
        ws = _FakeWSClient(app_id, app_secret, **kwargs)
        with ws_lock:
            ws_map[app_id] = ws
        return ws

    monkeypatch.setattr(bic, "fetch_bot_identity", flaky_fetch)
    monkeypatch.setattr("lark_channel.channel.channel.WSClient", make_ws)

    channels: list[bic.DurableFeishuChannel] = []
    threads: list[threading.Thread] = []
    for i in range(bot_count):
        app_id = f"cli_stress_{i}"
        inbox = bi.Inbox(tmp_path, f"tb26-stress-{i}")
        cache = bic.identity_cache_path(tmp_path, f"tb26-stress-{i}")

        def make_probe(idx=i):
            def _p():
                per_bot_probe[idx] += 1
                return per_bot_probe[idx] >= 2
            return _p

        ch = bic.DurableFeishuChannel(
            inbox=inbox,
            allow_dm=lambda s: s == "ou_owner",
            bot_name=f"tb26-stress-{i}",
            identity_cache_path=cache,
            endpoint_probe=make_probe(),
            retry_delays=(0.01, 0.01),
            app_id=app_id,
            app_secret=f"sec_{i}",
            transport=TransportConfig(kind="ws", trust_env_proxy=False),
        )
        channels.append(ch)
        t = threading.Thread(target=ch.start, daemon=True)
        threads.append(t)
        t.start()

    try:
        deadline = time.monotonic() + 10.0
        while len(ws_map) < bot_count or not all(w.ready_signal.is_set() for w in ws_map.values()):
            assert time.monotonic() < deadline
            time.sleep(0.02)

        total_frames = 0
        for i, ch in enumerate(channels):
            assert ch.bot_identity is not None
            assert ch.bot_identity.open_id == f"ou_bot_{i:02d}"
            cached = bic.load_cached_bot_identity(
                bic.identity_cache_path(tmp_path, f"tb26-stress-{i}"),
                f"cli_stress_{i}",
            )
            assert cached is not None and cached.open_id == f"ou_bot_{i:02d}"
            frames = [
                _wire_event_frame(f"om_{i}_close", "/close"),
                _wire_event_frame(f"om_{i}_acc", "/account cxp2"),
                _wire_event_frame(
                    f"om_{i}_grp",
                    "@bot ping",
                    sender_id="ou_peer",
                    chat_type="group",
                    mentions=[{"key": "@_user_1", "id": {"open_id": f"ou_bot_{i:02d}"}, "name": "bot"}],
                ),
            ]
            for j in range(13):
                frames.append(_wire_event_frame(f"om_{i}_m{j}", f"hello {j}"))
            codes = _deliver_wire_frames(ch, frames)
            assert all(c == 200 for c in codes)
            total_frames += len(codes)
        assert total_frames == bot_count * 16
    finally:
        for ch in channels:
            ch.stop()
        for t in threads:
            t.join(timeout=5.0)


def test_stop_cancels_hanging_cold_identity_fetch_immediately(tmp_path, monkeypatch):
    inbox = bi.Inbox(tmp_path, "tb26-hang-fetch")
    entered = threading.Event()

    async def hanging_fetch(config):
        entered.set()
        await asyncio.sleep(30.0)
        return BotIdentity(open_id="ou_never", app_id=config.app_id)

    created_ws = []
    monkeypatch.setattr(bic, "fetch_bot_identity", hanging_fetch)
    monkeypatch.setattr("lark_channel.channel.channel.WSClient", lambda *a, **k: created_ws.append(True))

    ch = bic.DurableFeishuChannel(
        inbox=inbox,
        allow_dm=lambda _: True,
        bot_name="tb26-hang-fetch",
        identity_cache_path=bic.identity_cache_path(tmp_path, "tb26-hang-fetch"),
        endpoint_probe=lambda: True,
        identity_fetch_timeout=20.0,
        app_id="cli_hang",
        app_secret="sec_hang",
    )
    t = threading.Thread(target=ch.start, daemon=True)
    t.start()
    assert entered.wait(timeout=3.0)
    t0 = time.monotonic()
    ch.stop()
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert (time.monotonic() - t0) < 2.0
    assert created_ws == []


def test_unwritable_identity_cache_still_boots_and_acknowledges_events(tmp_path, monkeypatch):
    inbox = bi.Inbox(tmp_path, "tb26-ro-cache")
    cache = bic.identity_cache_path(tmp_path, "tb26-ro-cache")

    async def ok_fetch(config):
        return BotIdentity(open_id="ou_ro_ok", name="ro-bot", app_id="cli_ro")

    created_ws: list[_FakeWSClient] = []
    monkeypatch.setattr(bic, "fetch_bot_identity", ok_fetch)
    monkeypatch.setattr(bic, "atomic_write_json", lambda *a, **k: (_ for _ in ()).throw(PermissionError("read-only")))
    monkeypatch.setattr(
        "lark_channel.channel.channel.WSClient",
        lambda *a, **k: (created_ws.append(_FakeWSClient(*a, **k)) or created_ws[-1]),
    )

    ch = bic.DurableFeishuChannel(
        inbox=inbox,
        allow_dm=lambda s: s == "ou_owner",
        bot_name="tb26-ro-cache",
        identity_cache_path=cache,
        endpoint_probe=lambda: True,
        app_id="cli_ro",
        app_secret="sec_ro",
    )
    t = threading.Thread(target=ch.start, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while not created_ws or not created_ws[0].ready_signal.is_set():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert ch.bot_identity is not None and ch.bot_identity.open_id == "ou_ro_ok"
        assert _deliver_wire_frames(ch, [_wire_event_frame("om_ro", "/close")]) == [200]
        assert inbox.get("om_ro")["state"] == "queued"
    finally:
        ch.stop()
        t.join(timeout=5.0)

def test_ws_initial_transient_reset_recovers_fast_without_120s_sleep(tmp_path, monkeypatch):
    inbox = bi.Inbox(tmp_path, "tb26-ws-blip")
    cache = bic.identity_cache_path(tmp_path, "tb26-ws-blip")
    bic.save_cached_bot_identity(
        cache,
        "tb26-ws-blip",
        "cli_blip",
        BotIdentity(open_id="ou_blip_bot", name="blip-bot", app_id="cli_blip"),
    )

    class _FlakyStartWS(_FakeWSClient):
        def start(self):
            self.started_snapshot = {
                "nonce": self._reconnect_nonce,
                "interval": self._reconnect_interval,
            }
            assert self._reconnect_nonce <= bic.INITIAL_WS_RECONNECT_NONCE_SEC
            assert self._reconnect_interval <= bic.INITIAL_WS_RECONNECT_INTERVAL_SEC
            self.attempts = 0
            for _ in range(3):
                self.attempts += 1
                if self.attempts >= 2:
                    self._conn = object()
                    self.ready_signal.set()
                    break
                time.sleep(0.02)
            self.stopped.wait(timeout=5.0)

    created_ws: list[_FlakyStartWS] = []
    monkeypatch.setattr(
        "lark_channel.channel.channel.WSClient",
        lambda *a, **k: (created_ws.append(_FlakyStartWS(*a, **k)) or created_ws[-1]),
    )
    ch = bic.DurableFeishuChannel(
        inbox=inbox,
        allow_dm=lambda s: s == "ou_owner",
        bot_name="tb26-ws-blip",
        identity_cache_path=cache,
        endpoint_probe=lambda: True,
        warm_refresh_delay=60.0,
        app_id="cli_blip",
        app_secret="sec_blip",
    )
    t = threading.Thread(target=ch.start, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while not created_ws or not created_ws[0].ready_signal.is_set():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert created_ws[0].attempts == 2
        assert _deliver_wire_frames(ch, [_wire_event_frame("om_after_blip", "/close")]) == [200]
    finally:
        ch.stop()
        t.join(timeout=5.0)

def test_corrupt_control_file_never_crashes_wave_readiness_check(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    monkeypatch.setattr(bp, "LOCK_DIR", tmp_path / "locks")
    (tmp_path / "bridge-control-99999.json").write_text("{broken json", encoding="utf-8")
    assert fb._is_bridge_ready("tb26-corrupt", 99999) is False


def test_fast_ssl_cafile_loader_is_idempotent_valid_and_falls_back_on_missing(tmp_path):
    import certifi
    import ssl

    bic.install_fast_ssl_cafile_loader()
    assert bic.install_fast_ssl_cafile_loader() is False
    t0 = time.perf_counter()
    ctx = ssl.create_default_context(cafile=certifi.where())
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert ctx.cert_store_stats()["x509_ca"] >= 50
    assert elapsed_ms < 1000.0

    with pytest.raises(FileNotFoundError):
        ssl.create_default_context(cafile=str(tmp_path / "missing.pem"))


def test_slow_cold_identity_fetch_does_not_pile_up_duplicate_bg_tasks(tmp_path, monkeypatch):
    inbox = bi.Inbox(tmp_path, "tb26-singleflight")
    cache = bic.identity_cache_path(tmp_path, "tb26-singleflight")
    started_count = [0]

    async def slow_once(config):
        started_count[0] += 1
        await asyncio.sleep(0.18)
        return BotIdentity(open_id="ou_singleflight_ok", name="sf-bot", app_id="cli_sf")

    created_ws: list[_FakeWSClient] = []
    monkeypatch.setattr(bic, "fetch_bot_identity", slow_once)
    monkeypatch.setattr(
        "lark_channel.channel.channel.WSClient",
        lambda *a, **k: (created_ws.append(_FakeWSClient(*a, **k)) or created_ws[-1]),
    )

    ch = bic.DurableFeishuChannel(
        inbox=inbox,
        allow_dm=lambda _: True,
        bot_name="tb26-singleflight",
        identity_cache_path=cache,
        endpoint_probe=lambda: True,
        identity_fetch_timeout=0.05,
        retry_delays=(0.02,),
        app_id="cli_sf",
        app_secret="sec_sf",
    )
    t = threading.Thread(target=ch.start, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while not created_ws or not created_ws[0].ready_signal.is_set():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert started_count[0] == 1
        assert ch.bot_identity is not None and ch.bot_identity.open_id == "ou_singleflight_ok"
    finally:
        ch.stop()
        t.join(timeout=5.0)


def test_inflight_identity_completing_during_retry_delay_is_consumed_not_discarded(tmp_path, monkeypatch):
    inbox = bi.Inbox(tmp_path, "tb26-singleflight-sleep")
    cache = bic.identity_cache_path(tmp_path, "tb26-singleflight-sleep")
    started_count = [0]

    async def finish_during_retry_sleep(config):
        started_count[0] += 1
        await asyncio.sleep(0.08)
        return BotIdentity(open_id="ou_consumed_ok", name="sf-sleep-bot", app_id="cli_sf_sleep")

    created_ws: list[_FakeWSClient] = []
    monkeypatch.setattr(bic, "fetch_bot_identity", finish_during_retry_sleep)
    monkeypatch.setattr(
        "lark_channel.channel.channel.WSClient",
        lambda *a, **k: (created_ws.append(_FakeWSClient(*a, **k)) or created_ws[-1]),
    )

    ch = bic.DurableFeishuChannel(
        inbox=inbox,
        allow_dm=lambda _: True,
        bot_name="tb26-singleflight-sleep",
        identity_cache_path=cache,
        endpoint_probe=lambda: True,
        identity_fetch_timeout=0.03,
        retry_delays=(0.18,),
        app_id="cli_sf_sleep",
        app_secret="sec_sf_sleep",
    )
    t = threading.Thread(target=ch.start, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while not created_ws or not created_ws[0].ready_signal.is_set():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert started_count[0] == 1
        assert ch.bot_identity is not None and ch.bot_identity.open_id == "ou_consumed_ok"
    finally:
        ch.stop()
        t.join(timeout=5.0)
