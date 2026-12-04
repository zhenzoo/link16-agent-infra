#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
import urllib.error

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "feishu"))

import bridge_control as bc  # noqa: E402
import bridge_inbound  # noqa: E402
import bridge_inbox as bi  # noqa: E402
import feishu_bridge as fb  # noqa: E402
import owner_card_guard  # noqa: E402


def _rest_dm_item(
    mid: str,
    text: str,
    *,
    sender_id: str = "ou_owner123",
    sender_type: str = "user",
    chat_id: str = "oc_dm001",
    create_ms: int = 1796368471781,
    deleted: bool = False,
) -> dict:
    return {
        "message_id": mid,
        "chat_id": chat_id,
        "create_time": str(create_ms),
        "update_time": str(create_ms),
        "deleted": deleted,
        "msg_type": "text",
        "body": {"content": json.dumps({"text": text}, ensure_ascii=False)},
        "sender": {
            "id": sender_id,
            "id_type": "open_id",
            "sender_type": sender_type,
            "tenant_key": "0000000000000000",
        },
    }


def test_p0_send_owner_outage_notice_uses_interactive_card_not_plain_text(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    sent_cards = []

    def forbid_text(*args, **kwargs):
        raise AssertionError("outage notice must never call _send_text_message")

    def fake_interactive(app_id, app_secret, target, payload, message_uuid=None):
        sent_cards.append((app_id, app_secret, target, payload))
        return "om_card_001"

    monkeypatch.setattr(fb, "_send_text_message", forbid_text)
    monkeypatch.setattr(fb, "_send_interactive_message", fake_interactive)

    bot = {"name": "tb26-baseball", "app_id": "cli_app", "app_secret": "sec"}
    ok = fb._send_owner_outage_notice(bot, "ou_owner123", "断连超过 1 分钟")
    assert ok is True
    assert len(sent_cards) == 1
    app_id, app_secret, target, payload = sent_cards[0]
    assert (app_id, app_secret, target) == ("cli_app", "sec", "ou_owner123")
    assert payload.get("schema") == "2.0"
    assert "[tb26-baseball] 断连超过 1 分钟" in json.dumps(payload, ensure_ascii=False)

    assert fb._send_owner_outage_notice(bot, "", "无目标") is False

    def broken_interactive(*args, **kwargs):
        raise urllib.error.URLError("network down")

    monkeypatch.setattr(fb, "_send_interactive_message", broken_interactive)
    assert fb._send_owner_outage_notice(bot, "ou_owner123", "断网失败") is False


def test_p0_outage_alert_releases_lock_on_send_failure_and_allows_fallback_bot(tmp_path):
    now = [10000.0]
    events = []

    def make_bot(name: str, should_succeed: bool):
        def tell(msg: str) -> bool:
            events.append((name, should_succeed, msg))
            return should_succeed

        return bc.OutageAlert(
            tell,
            lambda _: None,
            claim=lambda: bc.claim_outage_alert(tmp_path, clock=lambda: now[0], owner=name),
            release=lambda: bc.release_outage_alert(tmp_path, owner=name),
            alert_after=60,
            clock=lambda: now[0],
        )

    bot_a = make_bot("bot-a", False)
    bot_b = make_bot("bot-b", True)
    bot_c = make_bot("bot-c", True)
    for b in (bot_a, bot_b, bot_c):
        b.disconnected()

    now[0] += 70.0
    bot_a.poll()
    assert list(tmp_path.glob("bridge-outage-alert-*.lock")) == []
    assert bot_a.told is False

    bot_b.poll()
    assert len(list(tmp_path.glob("bridge-outage-alert-*.lock"))) == 1
    assert bot_b.told is True

    bot_c.poll()
    assert bot_c.told is False
    assert [(n, ok) for n, ok, _ in events] == [("bot-a", False), ("bot-b", True)]

    now[0] += 120.0
    for b in (bot_a, bot_b, bot_c):
        b.reconnected()
    assert [(n, ok) for n, ok, _ in events] == [("bot-a", False), ("bot-b", True), ("bot-b", True)]
    assert "重新连上" in events[-1][2]


def test_p0_total_outage_fails_during_disconnect_then_sends_single_recovery_card(tmp_path):
    now = [20000.0]
    online = [False]
    delivered = []

    def make_bot(name: str):
        def tell(msg: str) -> bool:
            if not online[0]:
                return False
            delivered.append((name, msg))
            return True

        return bc.OutageAlert(
            tell,
            lambda _: None,
            claim=lambda: bc.claim_outage_alert(tmp_path, clock=lambda: now[0], owner=name),
            release=lambda: bc.release_outage_alert(tmp_path, owner=name),
            alert_after=60,
            clock=lambda: now[0],
        )

    bots = [make_bot(f"bot-{i}") for i in range(4)]
    for b in bots:
        b.disconnected()

    now[0] += 75.0
    for b in bots:
        b.poll()
    assert delivered == []
    assert list(tmp_path.glob("bridge-outage-alert-*.lock")) == []

    now[0] += 825.0
    online[0] = True
    for b in bots:
        b.reconnected()

    assert len(delivered) == 1
    assert delivered[0][0] == "bot-0"
    assert "重新连上" in delivered[0][1]
    assert len(list(tmp_path.glob("bridge-outage-alert-*.lock"))) == 1


def test_p0_release_outage_alert_never_deletes_another_owners_lock(tmp_path):
    now = [30000.0]
    assert bc.claim_outage_alert(tmp_path, clock=lambda: now[0], owner="bot-b") is True
    assert bc.release_outage_alert(tmp_path, owner="bot-a") is False
    assert bc.claim_outage_alert(tmp_path, clock=lambda: now[0], owner="bot-c") is False
    assert bc.release_outage_alert(tmp_path, owner="bot-b") is True
    assert bc.claim_outage_alert(tmp_path, clock=lambda: now[0], owner="bot-c") is True


def test_p1_reconnect_over_30s_catches_up_missed_dm_and_normalizes(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    monkeypatch.setattr(fb, "ALLOWED_OPEN_IDS", set())
    monkeypatch.setattr(owner_card_guard, "_registered_group_chat_ids", lambda *a, **k: {"oc_group999"})

    bot = {"name": "tb26-baseball", "app_id": "cli_app", "app_secret": "sec"}
    fb.save_owner("tb26-baseball", "ou_owner123")
    fb.save_session("tb26-baseball", {"chat_id": "oc_dm001", "open_id": "ou_owner123"})

    inbox = bi.Inbox(tmp_path, "tb26-baseball")
    seen_ids: set[str] = set()
    woke = []
    now = [1796368261.0]

    missed_item = _rest_dm_item(
        "om_missed_151431",
        "固件需求池本地都改好了吗？",
        sender_id="ou_owner123",
        chat_id="oc_dm001",
        create_ms=1796368471781,
    )

    def fake_fetch(app_id, app_secret, chat_id, start_ts, end_ts):
        assert chat_id == "oc_dm001"
        assert start_ts <= 1796368261.0
        assert end_ts >= 1796369149.0
        return [missed_item]

    alert = bc.OutageAlert(
        lambda _: True,
        lambda _: None,
        on_reconnected=lambda since, rec_at, gap: fb._catchup_missed_owner_dm(
            bot,
            inbox,
            since,
            rec_at,
            state_dir=tmp_path,
            seen_ids=seen_ids,
            wake_fn=lambda: woke.append(True),
            fetch_fn=fake_fetch,
        ),
        catchup_after=30,
        alert_after=60,
        clock=lambda: now[0],
    )

    alert.disconnected()
    now[0] = 1796369149.0
    gap = alert.reconnected()

    assert gap == pytest.approx(888.0)
    assert woke == [True]
    assert "om_missed_151431" in seen_ids

    row = inbox.get("om_missed_151431")
    assert row is not None
    assert row["state"] == "queued"
    saved_payload = json.loads(row["payload"])

    from lark_channel.channel.normalize.pipeline import InboundPipeline, PipelineConfig, PipelineDeps

    pipeline = InboundPipeline(PipelineConfig(), PipelineDeps())
    normalized = asyncio.run(
        pipeline.normalize(
            message_event=saved_payload["message"],
            sender=saved_payload["sender"],
            event_id=saved_payload["event_id"],
        )
    )
    assert normalized is not None
    assert normalized.id == "om_missed_151431"
    assert normalized.chat_type == "p2p"
    assert normalized.chat_id == "oc_dm001"
    assert normalized.sender.open_id == "ou_owner123"
    assert normalized.content_text == "固件需求池本地都改好了吗？"


def test_p1_skips_existing_inbound_and_prevents_late_ws_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    monkeypatch.setattr(fb, "ALLOWED_OPEN_IDS", set())
    monkeypatch.setattr(owner_card_guard, "_registered_group_chat_ids", lambda *a, **k: set())

    bot = {"name": "tb26-baseball", "app_id": "cli_app", "app_secret": "sec"}
    fb.save_owner("tb26-baseball", "ou_owner123")
    fb.save_session("tb26-baseball", {"chat_id": "oc_dm001", "open_id": "ou_owner123"})

    bridge_inbound.append_record(
        tmp_path,
        "tb26-baseball",
        {
            "schema": bridge_inbound.SCHEMA,
            "kind": "inbound",
            "source": bridge_inbound.NATIVE_SOURCE,
            "received_ts": 1796368300.0,
            "ts": 1796368300.0,
            "bot": "tb26-baseball",
            "message_id": "om_already_in_ledger",
            "chat_id": "oc_dm001",
            "chat_type": "p2p",
            "sender": {"open_id": "ou_owner123", "is_bot": False},
            "message_type": "text",
            "mentioned_bot": False,
            "raw_text": "旧消息",
            "text": "旧消息",
            "resources": [],
        },
    )

    inbox = bi.Inbox(tmp_path, "tb26-baseball")
    inbox.receive(
        {
            "event_id": "evt_existing",
            "message": {
                "message_id": "om_already_in_inbox",
                "chat_id": "oc_dm001",
                "chat_type": "p2p",
                "message_type": "text",
                "content": '{"text":"已在队列"}',
            },
            "sender": {"sender_id": {"open_id": "ou_owner123"}, "sender_type": "user"},
        }
    )

    items = [
        _rest_dm_item("om_already_in_ledger", "旧消息", create_ms=1796368300000),
        _rest_dm_item("om_already_in_inbox", "已在队列", create_ms=1796368310000),
        _rest_dm_item("om_truly_missed", "真正漏收的新消息", create_ms=1796368400000),
    ]
    seen_ids: set[str] = set()
    woke = []

    queued = fb._catchup_missed_owner_dm(
        bot,
        inbox,
        1796368261.0,
        1796369149.0,
        state_dir=tmp_path,
        seen_ids=seen_ids,
        wake_fn=lambda: woke.append(True),
        fetch_fn=lambda *a, **k: items,
    )
    assert queued == 1
    assert woke == [True]
    assert inbox.get("om_already_in_ledger") is None
    assert inbox.get("om_truly_missed") is not None

    late_ws_payload = json.loads(inbox.get("om_truly_missed")["payload"])
    late_ws_payload["event_id"] = "feishu_late_ws_replay_1h_later"
    assert inbox.receive(late_ws_payload) is False

    queued_again = fb._catchup_missed_owner_dm(
        bot,
        inbox,
        1796368261.0,
        1796369149.0,
        state_dir=tmp_path,
        seen_ids=seen_ids,
        wake_fn=lambda: woke.append(True),
        fetch_fn=lambda *a, **k: items,
    )
    assert queued_again == 0
    assert len(woke) == 1


def test_p1_short_outage_under_30s_never_calls_catchup_api():
    now = [50000.0]
    called = []
    alert = bc.OutageAlert(
        lambda _: True,
        lambda _: None,
        on_reconnected=lambda since, rec_at, gap: called.append((since, rec_at, gap)),
        catchup_after=30,
        alert_after=60,
        clock=lambda: now[0],
    )
    alert.disconnected()
    now[0] += 25.0
    gap = alert.reconnected()
    assert gap == pytest.approx(25.0)
    assert called == []


def test_p1_api_exception_and_filters_never_crash_or_misqueue(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "STATE_DIR", tmp_path)
    monkeypatch.setattr(fb, "ALLOWED_OPEN_IDS", set())
    monkeypatch.setattr(owner_card_guard, "_registered_group_chat_ids", lambda *a, **k: {"oc_group999"})

    bot = {"name": "tb26-baseball", "app_id": "cli_app", "app_secret": "sec"}
    fb.save_owner("tb26-baseball", "ou_owner123")
    fb.save_session("tb26-baseball", {"chat_id": "oc_dm001", "open_id": "ou_owner123"})
    inbox = bi.Inbox(tmp_path, "tb26-baseball")

    def boom(*args, **kwargs):
        raise RuntimeError("im/v1/messages code=99991663 token error")

    assert fb._catchup_missed_owner_dm(
        bot,
        inbox,
        1796368261.0,
        1796369149.0,
        state_dir=tmp_path,
        fetch_fn=boom,
    ) == 0

    filtered_items = [
        _rest_dm_item("om_deleted", "已撤回", deleted=True, create_ms=1796368400000),
        _rest_dm_item("om_bot_card", "bot卡片", sender_type="app", sender_id="cli_app", create_ms=1796368400000),
        _rest_dm_item("om_stranger", "陌生人", sender_id="ou_stranger999", create_ms=1796368400000),
        _rest_dm_item("om_too_old", "窗口外旧消息", create_ms=1796360000000),
    ]
    assert fb._catchup_missed_owner_dm(
        bot,
        inbox,
        1796368261.0,
        1796369149.0,
        state_dir=tmp_path,
        fetch_fn=lambda *a, **k: filtered_items,
    ) == 0
    assert fb.load_owner("tb26-baseball") == "ou_owner123"

    fb.save_session("tb26-baseball", {"chat_id": "oc_group999", "open_id": "ou_owner123"})
    assert fb._resolve_owner_dm_chat_id("tb26-baseball") is None
