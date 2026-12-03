"""Unit tests for four-platform A2A anti-silent-drop guard (Vulns A, B, C)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import a2a_delivery_guard as guard  # noqa: E402


def _req(mid="om_req_1", peer="tb26-baseball", dest="oc_group_1", at="ou_zero"):
    return {"kind": "a2a", "peer": peer, "mid": mid, "dest": dest, "at": at}


def test_vuln_a_immediate_injection_failure_notifies_peer_once(tmp_path):
    sent = []

    def fake_send(bot, peer, text, *, reply_to=None, in_chat=None):
        sent.append((bot, peer, text, reply_to, in_chat))
        return {"ok": True, "message_id": "om_alert_1"}

    guard.record_inbound_request(tmp_path, "tb26-baseball-4", _req("om_req_a"), outbox_size=100, now=1000.0)
    first = guard.notify_failure_once(
        tmp_path, "tb26-baseball-4", "om_req_a",
        stage="桥入站注入失败", detail="TimeoutExpired: wmux-rpc.js paste",
        runtime="agy", sender_fn=fake_send, now=1005.0,
    )
    second = guard.notify_failure_once(
        tmp_path, "tb26-baseball-4", "om_req_a",
        stage="桥入站注入失败", detail="duplicate",
        runtime="agy", sender_fn=fake_send, now=1010.0,
    )
    assert first["sent"] is True
    assert second["sent"] is False
    assert len(sent) == 1
    assert sent[0][0] == "tb26-baseball-4"
    assert sent[0][1] == "tb26-baseball"
    assert sent[0][3] == "om_req_a"
    assert sent[0][4] == "oc_group_1"
    assert "TimeoutExpired" in sent[0][2]


def test_passive_a2a_reply_to_is_never_tracked_as_pending_request(tmp_path):
    passive = {**_req("om_reply_1"), "reply_to": "om_earlier"}
    assert guard.record_inbound_request(tmp_path, "tb26-baseball-4", passive) is None
    assert guard.open_requests(tmp_path, "tb26-baseball-4") == []


def test_vuln_b_agy_eligibility_eof_crash_back_to_empty_prompt_alerts_peer(tmp_path):
    sent = []

    def fake_send(bot, peer, text, *, reply_to=None, in_chat=None):
        sent.append((bot, peer, text, reply_to, in_chat))
        return {"ok": True, "message_id": "om_eof_alert"}

    guard.record_inbound_request(tmp_path, "tb26-baseball-2", _req("om_req_eof"), outbox_size=50, now=2000.0)
    guard.mark_injected(tmp_path, "tb26-baseball-2", "om_req_eof", outbox_size=50, now=2002.0)

    crash_screen = (
        'Error: Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": EOF\n'
        "────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────\n"
        "? for shortcuts"
    )
    rows = guard.inspect_pending_requests(
        tmp_path, "tb26-baseball-2",
        activity_state="idle",
        outbox_size=50,
        screen=crash_screen,
        runtime="agy",
        sender_fn=fake_send,
        now=2025.0,  # 23s after inject -> fatal banner triggers early
    )
    assert len(rows) == 1
    assert rows[0]["sent"] is True
    assert rows[0]["trigger"] == "oauth_or_eligibility_eof"
    assert len(sent) == 1
    assert "Eligibility check failed" in sent[0][2]
    assert sent[0][3] == "om_req_eof"


def test_healthy_active_long_turn_never_false_alarms(tmp_path):
    sent = []
    guard.record_inbound_request(tmp_path, "tb26-link16", _req("om_long"), outbox_size=10, now=3000.0)
    guard.mark_injected(tmp_path, "tb26-link16", "om_long", outbox_size=10, now=3001.0)
    rows = guard.inspect_pending_requests(
        tmp_path, "tb26-link16",
        activity_state="active",
        outbox_size=10,
        screen="",
        runtime="agy",
        sender_fn=lambda *a, **k: sent.append(a) or {"ok": True},
        now=3500.0,
    )
    assert rows == []
    assert sent == []


def test_vuln_a_silent_idle_empty_prompt_after_60s_alerts_across_all_4_runtimes(tmp_path):
    screens = {
        "agy": "────────\n>\n────────\n? for shortcuts",
        "claude": 'some log\n❯ Try "edit"',
        "codex": "OpenAI Codex\n› Ask Codex to do anything",
        "kimi": "╭──╮\n│ > │\n╰──╯",
    }
    for rt, scr in screens.items():
        bot = f"worker-{rt}"
        sent = []
        guard.record_inbound_request(tmp_path, bot, _req(f"om_{rt}"), outbox_size=0, now=4000.0)
        guard.mark_injected(tmp_path, bot, f"om_{rt}", outbox_size=0, now=4001.0)
        rows = guard.inspect_pending_requests(
            tmp_path, bot,
            activity_state="idle",
            outbox_size=0,
            screen=scr,
            runtime=rt,
            sender_fn=lambda b, p, t, **k: sent.append((b, p, k.get("reply_to"))) or {"ok": True},
            now=4070.0,
        )
        assert len(rows) == 1 and rows[0]["sent"] is True, rt
        assert sent == [(bot, "tb26-baseball", f"om_{rt}")]


def test_answered_request_clears_pending_and_never_alerts(tmp_path):
    guard.record_inbound_request(tmp_path, "tb26-link16", _req("om_ok"), outbox_size=0, now=5000.0)
    guard.mark_answered(tmp_path, "tb26-link16", "om_ok", now=5020.0)
    assert guard.open_requests(tmp_path, "tb26-link16") == []


def test_vuln_c_orphan_continuation_rebinds_to_sole_open_a2a_request(tmp_path):
    guard.record_inbound_request(tmp_path, "tb26-baseball-4", _req("om_open_c"), outbox_size=0, now=6000.0)
    # Missing route or already-inactive p2a rebinds to the sole open A2A request.
    rebound = guard.resolve_open_return_route(tmp_path, "tb26-baseball-4", None)
    assert rebound == {
        "kind": "a2a", "peer": "tb26-baseball", "mid": "om_open_c",
        "dest": "oc_group_1", "at": "ou_zero",
    }
    # Active owner DM is NEVER hijacked.
    active_dm = {"kind": "p2a", "active": True}
    assert guard.resolve_open_return_route(tmp_path, "tb26-baseball-4", active_dm) == active_dm
    # Explicit a2a or p2a-ext is NEVER overridden.
    explicit_ext = {"kind": "p2a-ext", "dest": "oc_other", "at": "ou_human"}
    assert guard.resolve_open_return_route(tmp_path, "tb26-baseball-4", explicit_ext) == explicit_ext


def test_vuln_c_group_send_blocks_unmentioned_and_literal_at_bot():
    groups = {"oc_collab"}
    agents = {"tb26-baseball", "tb26-link16"}
    # Literal @tb26-baseball without real --at is blocked.
    with pytest.raises(RuntimeError, match="纯文本 `@tb26-baseball`"):
        guard.validate_group_send_mentions(
            bot="tb26-baseball-4", target="oc_collab", text="@tb26-baseball 已完成",
            ats=[], registered_groups=groups, registered_agents=agents,
        )
    # Plain message to registered collaboration group without --at is blocked.
    with pytest.raises(RuntimeError, match="已登记智能体协作群"):
        guard.validate_group_send_mentions(
            bot="tb26-baseball-4", target="oc_collab", text="已完成任务",
            ats=[], registered_groups=groups, registered_agents=agents,
        )
    # Real --at passes cleanly.
    guard.validate_group_send_mentions(
        bot="tb26-baseball-4", target="oc_collab", text="已完成任务",
        ats=["ou_zero"], registered_groups=groups, registered_agents=agents,
    )
    # Explicit broadcast opt-in passes.
    guard.validate_group_send_mentions(
        bot="tb26-baseball-4", target="oc_collab", text="公告",
        ats=[], allow_unmentioned=True, registered_groups=groups, registered_agents=agents,
    )
    # DM (ou_*) is never blocked.
    guard.validate_group_send_mentions(
        bot="tb26-baseball-4", target="ou_owner", text="私聊汇报",
        ats=[], registered_groups=groups, registered_agents=agents,
    )


def test_queued_repeated_surface_unavailable_alerts_once(tmp_path):
    sent = []

    def fake_send(bot, peer, text, *, reply_to=None, in_chat=None):
        sent.append((bot, peer, text, reply_to, in_chat))
        return {"ok": True, "message_id": "om_alert_q"}

    guard.record_inbound_request(tmp_path, "tb25-lab-2", _req("om_qblk"), outbox_size=10, now=7000.0)
    early = guard.inspect_pending_requests(
        tmp_path, "tb25-lab-2",
        activity_state="idle", screen="", outbox_size=10, runtime="agy",
        inbox_row_fn=lambda _mid: {"state": "queued", "attempts": 2, "error": "输入框已有未提交草稿"},
        sender_fn=fake_send,
        start_timeout_sec=120.0, now=7200.0,
    )
    assert early == [] and sent == []
    fired = guard.inspect_pending_requests(
        tmp_path, "tb25-lab-2",
        activity_state="idle", screen="", outbox_size=10, runtime="agy",
        inbox_row_fn=lambda _mid: {"state": "queued", "attempts": 4, "error": "输入框已有未提交草稿"},
        sender_fn=fake_send,
        start_timeout_sec=120.0, now=7200.0,
    )
    assert len(fired) == 1 and fired[0]["trigger"] == "inbox_queued_blocked"
    assert len(sent) == 1 and "已重试 4 次" in sent[0][2]
    again = guard.inspect_pending_requests(
        tmp_path, "tb25-lab-2",
        activity_state="idle", screen="", outbox_size=10, runtime="agy",
        inbox_row_fn=lambda _mid: {"state": "queued", "attempts": 5, "error": "输入框已有未提交草稿"},
        sender_fn=fake_send,
        start_timeout_sec=120.0, now=7260.0,
    )
    assert again == [] and len(sent) == 1
