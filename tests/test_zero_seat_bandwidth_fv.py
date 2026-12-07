"""Formal Verification tests for 0-seat probe cooldown, group bandwidth cap, and AGY false-alarm closure."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import a2a_anti_loop  # noqa: E402
import a2a_delivery_guard  # noqa: E402
import bot_control  # noqa: E402
import check_group_bandwidth_fv as fv  # noqa: E402
import proactive_dispatch as dispatch  # noqa: E402
import proactive_followup as followup  # noqa: E402
import send_feishu_msg as sender  # noqa: E402
import zero_seat_guard as zsg  # noqa: E402

ZERO_SEATS = {"tb26-baseball", "tx26-3d-model"}
HOOK_SCRIPT = ROOT / "feishu" / "hooks" / "bridge_zero_seat_pretool.py"
CHAT_ID = "oc_60ea7301c01bb4427bd924a83b2cfb73"


def test_per_target_30m_cooldown_blocks_post_dispatch_repeat_probe_and_recent_reply(tmp_path):
    t0 = 1_796_620_000.0
    first = zsg.check_probe_gate(
        tmp_path, "tb26-baseball", "tx26-3d-model-2", ["/account", "/screen"],
        now=t0, zero_seats=ZERO_SEATS, mode="enforce",
    )
    assert first["allow"] is True and first["code"] == "allowed"

    zsg.record_dispatch(tmp_path, "tb26-baseball", "tx26-3d-model-2", now=t0 + 10, message_id="om_d1")
    blocked_dispatch = zsg.check_probe_gate(
        tmp_path, "tb26-baseball", "tx26-3d-model-2", ["/screen"],
        now=t0 + 600, zero_seats=ZERO_SEATS, mode="enforce",
    )
    assert blocked_dispatch["allow"] is False
    assert blocked_dispatch["code"] == "dispatch_silence_window_not_elapsed"
    assert 1200 <= blocked_dispatch["retry_after_sec"] <= 1220

    allowed_after_30m = zsg.check_probe_gate(
        tmp_path, "tb26-baseball", "tx26-3d-model-2", ["/screen"],
        now=t0 + 1811, zero_seats=ZERO_SEATS, mode="enforce",
    )
    assert allowed_after_30m["allow"] is True

    zsg.record_control_event(
        tmp_path, "tb26-baseball", "tx26-3d-model-2", "/screen",
        now=t0 + 1811, message_id="om_p1",
    )
    blocked_repeat = zsg.check_probe_gate(
        tmp_path, "tb26-baseball", "tx26-3d-model-2", ["/account"],
        now=t0 + 2100, zero_seats=ZERO_SEATS, mode="enforce",
    )
    assert blocked_repeat["allow"] is False
    assert blocked_repeat["code"] == "probe_cooldown_target"
    assert blocked_repeat["retry_after_sec"] > 1500

    zsg.record_reply(tmp_path, "tb26-baseball", "tx26-3d-model-3", now=t0 + 3000, message_id="om_r1")
    blocked_reply = zsg.check_probe_gate(
        tmp_path, "tb26-baseball", "tx26-3d-model-3", ["/screen"],
        now=t0 + 3500, zero_seats=ZERO_SEATS, mode="enforce",
    )
    assert blocked_reply["allow"] is False
    assert blocked_reply["code"] == "recent_reply_active"
    assert blocked_reply["retry_after_sec"] == 1300


def test_sliding_window_hard_cap_prevents_multi_target_probe_flood(tmp_path):
    t0 = 1_796_630_000.0
    zsg.record_control_event(tmp_path, "tb26-baseball", "worker-a", "/account", now=t0, message_id="om_w1")
    zsg.record_control_event(tmp_path, "tb26-baseball", "worker-a", "/screen", now=t0 + 5, message_id="om_w2")
    blocked = zsg.check_probe_gate(
        tmp_path, "tb26-baseball", "worker-b", ["/account", "/screen"],
        now=t0 + 120, zero_seats=ZERO_SEATS, mode="enforce",
    )
    assert blocked["allow"] is False
    assert blocked["code"] == "group_probe_rate_limit"
    assert blocked["window_probes"] == 2

    released = zsg.check_probe_gate(
        tmp_path, "tb26-baseball", "worker-b", ["/account", "/screen"],
        now=t0 + 610, zero_seats=ZERO_SEATS, mode="enforce",
    )
    assert released["allow"] is True

    for idx in range(zsg.GLOBAL_CONTROL_WINDOW_MAX):
        zsg.record_control_event(
            tmp_path, "tb26-baseball", f"worker-{idx}", "/close",
            now=t0 + 700 + idx, message_id=f"om_sw_{idx}",
        )
    burst_blocked = zsg.check_probe_gate(
        tmp_path, "tb26-baseball", "worker-extra", ["/close"],
        now=t0 + 750, zero_seats=ZERO_SEATS, mode="enforce",
    )
    assert burst_blocked["allow"] is False
    assert burst_blocked["code"] == "group_control_burst_limit"


def test_cross_machine_normal_dispatch_emits_zero_account_or_screen(tmp_path, monkeypatch, capsys):
    reg_data = {
        "machines": {"tb26": {"hostname": "THIS"}, "tx26": {"hostname": "REMOTE"}},
        "agents": [{"name": "tx26-3D-model-2", "machine": "tx26", "verified": True}],
        "session_controls": [
            {"bot": "tb26-baseball", "app_id": "cli_primary", "chat_id": CHAT_ID, "machines": ["tb26", "tx26"]}
        ],
    }
    monkeypatch.setattr(sender, "STATE_DIR", tmp_path)
    monkeypatch.setattr(sender, "local_name", lambda name: name)
    monkeypatch.setattr(sender, "assert_sender_identity", lambda _: None)
    monkeypatch.setattr(dispatch.registry, "load_registry", lambda: reg_data)
    monkeypatch.setattr(dispatch.socket, "gethostname", lambda: "THIS")
    monkeypatch.setattr(zsg.registry, "load_registry", lambda: reg_data)
    monkeypatch.setattr(bot_control, "inspect_target", lambda *a, **kw: pytest.fail("must not send /account or /screen"))
    monkeypatch.setattr(sender, "cross_tenant_route", lambda *_: None)
    monkeypatch.setattr(sender, "peer_address", lambda *_: (CHAT_ID, "ou_remote"))
    monkeypatch.setattr(sender.bridge_outbound, "append_delivery", lambda *a, **kw: True)
    sent_texts = []

    def fake_send_agent(bot, peer, text, **kw):
        sent_texts.append((bot, peer, text))
        return {"ok": True, "message_id": "om_biz_remote_1", "mirror": None}

    monkeypatch.setattr(sender, "send_agent_message", fake_send_agent)
    monkeypatch.setattr(sys, "argv", [
        "send_feishu_msg.py", "--bot", "tb26-baseball", "--to-agent", "tx26-3D-model-2",
        "--item", "tripod-model", "--task-id", "dec07-t1", "--size", "long",
        "--text", "请更新三脚架模型并提交推送 main。", "--json",
    ])
    with pytest.raises(SystemExit) as exited:
        sender.main()
    assert exited.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["dispatch_check"]["bridge"]["probe"] == "registry-passive"
    assert len(sent_texts) == 1
    assert not sent_texts[0][2].startswith("/")

    post_gate = zsg.check_probe_gate(
        tmp_path, "tb26-baseball", "tx26-3D-model-2", ["/account", "/screen"],
        zero_seats=ZERO_SEATS, mode="enforce",
    )
    assert post_gate["allow"] is False
    assert post_gate["code"] == "dispatch_silence_window_not_elapsed"


def test_send_feishu_msg_blocks_verify_start_and_cooldown_control_for_zero_seat(tmp_path, monkeypatch, capsys):
    reg_data = {
        "session_controls": [
            {"bot": "tb26-baseball", "app_id": "cli_primary", "chat_id": CHAT_ID, "machines": ["tb26", "tx26"]}
        ],
    }
    monkeypatch.setattr(sender, "STATE_DIR", tmp_path)
    monkeypatch.setattr(sender, "local_name", lambda name: name)
    monkeypatch.setattr(sender, "assert_sender_identity", lambda _: None)
    monkeypatch.setattr(zsg.registry, "load_registry", lambda: reg_data)
    monkeypatch.setattr(sender, "send_agent_message", lambda *a, **kw: pytest.fail("blocked before Feishu"))

    monkeypatch.setattr(sys, "argv", [
        "send_feishu_msg.py", "--bot", "tb26-baseball", "--to-agent", "tx26-3d-model-2",
        "--item", "tripod", "--task-id", "t1", "--text", "派单正文", "--verify-start", "--json",
    ])
    with pytest.raises(SystemExit) as exited:
        sender.main()
    assert exited.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert out["blocked"] is True and out["code"] == "verify_start_disabled"

    zsg.record_dispatch(tmp_path, "tb26-baseball", "tx26-3d-model-2", message_id="om_recent")
    monkeypatch.setattr(sys, "argv", [
        "send_feishu_msg.py", "--bot", "tb26-baseball", "--to-agent", "tx26-3d-model-2",
        "--coordination", "control", "--text", "/screen", "--json",
    ])
    with pytest.raises(SystemExit) as exited2:
        sender.main()
    assert exited2.value.code == 2
    out2 = json.loads(capsys.readouterr().out)
    assert out2["blocked"] is True and out2["code"] == "dispatch_silence_window_not_elapsed"


def test_bot_control_multi_target_inspect_blocked_before_sending(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_control, "STATE_DIR", tmp_path)
    monkeypatch.setattr(zsg, "registered_zero_seats", lambda: ZERO_SEATS)
    monkeypatch.setattr(bot_control, "_send_one", lambda *a, **kw: pytest.fail("must not send any command"))

    blocked_batch = bot_control._check_multi_target_burst(
        "tb26-baseball", ["tx26-3d-model-2", "tx26-3d-model-3"], ["/account", "/screen"],
    )
    assert blocked_batch is not None
    assert len(blocked_batch) == 2
    assert all(row["blocked"] is True and row["code"] == "group_probe_rate_limit" for row in blocked_batch)

    zsg.record_dispatch(tmp_path, "tb26-baseball", "tx26-3d-model-2", message_id="om_d2")
    res = bot_control.inspect_target("tb26-baseball", "tx26-3d-model-2")
    assert res["ok"] is False and res["blocked"] is True
    assert res["code"] == "dispatch_silence_window_not_elapsed"


@pytest.mark.parametrize("runtime", ["agy", "claude", "codex", "kimi"])
def test_four_platform_pretool_hook_blocks_bulk_inspect_verify_start_and_cooldown(tmp_path, runtime):
    zsg.record_dispatch(tmp_path, "tb26-baseball", "tx26-3d-model-2", message_id="om_d_hook")
    env = os.environ.copy()
    env["FEISHU_BRIDGE_SESSION"] = "tb26-baseball"
    env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(tmp_path)
    env["LINK16_ZERO_SEAT_GUARD"] = "enforce"

    blocked_commands = [
        "python feishu/bot_control.py inspect --target tx26-3d-model-2,tx26-3d-model-3",
        "python feishu/bot_control.py --bot tb26-baseball inspect --target tx26-3d-model-2",
        "python feishu/send_feishu_msg.py --bot tb26-baseball --to-agent tx26-3d-model-2 --item x --task-id y --text hi --verify-start",
        "python feishu/bot_control.py verify-start --target tx26-3d-model-3",
    ]
    for cmd in blocked_commands:
        if runtime == "agy":
            payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
        elif runtime == "kimi":
            payload = {"client_type": "kimi_code_cli", "tool_name": "Shell", "tool_input": {"command": cmd}}
        else:
            payload = {"tool_name": "Bash", "tool_input": {"command": cmd}}
        proc = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT), "--runtime", runtime],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
        )
        if runtime == "agy":
            assert proc.returncode == 0
            assert json.loads(proc.stdout)["decision"] == "deny"
        elif runtime == "claude":
            assert proc.returncode == 0
            assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
        elif runtime == "codex":
            assert proc.returncode == 2
            assert json.loads(proc.stdout)["decision"] == "block"
        else:
            assert proc.returncode == 2
            assert proc.stderr.strip()


def test_proactive_followup_enforces_30m_minimum_interval_for_zero_seat(tmp_path, monkeypatch):
    monkeypatch.setattr(zsg, "registered_zero_seats", lambda: ZERO_SEATS)
    tracker = followup.Followup("tb26-baseball", tmp_path)
    tracker.register([{
        "id": "task-short",
        "peer": "tx26-3d-model-2",
        "request_mid": "om_1",
        "next_check": "2026-12-07T12:00:00+08:00",
        "interval_seconds": 120,
    }])
    row = tracker.read()["tasks"]["task-short"]
    assert row["interval"] == 1800

    non_zero = followup.Followup("tb26-link16", tmp_path)
    non_zero.register([{
        "id": "task-worker",
        "peer": "worker-1",
        "request_mid": "om_2",
        "next_check": "2026-12-07T12:00:00+08:00",
        "interval_seconds": 120,
    }])
    assert non_zero.read()["tasks"]["task-worker"]["interval"] == 120


def test_agy_live_busy_screen_and_no_reply_never_false_alarm_a2a_delivery_guard(tmp_path):
    agy_busy = (
        "⣻  Constraints strictly prohibit version control interactions. Packaging t... 1s\n"
        "────────────────────────────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────────────────────────────\n"
        "esc to cancel                                       auto · Gemini 4 Neon · xhigh\n"
    )
    assert a2a_delivery_guard.screen_is_busy(agy_busy) is True
    assert a2a_delivery_guard.screen_has_empty_prompt(agy_busy) is False

    agy_idle = (
        "────────────────────────────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────────────────────────────\n"
        "? for shortcuts                                     auto · Gemini 4 Neon · xhigh\n"
    )
    assert a2a_delivery_guard.screen_is_busy(agy_idle) is False
    assert a2a_delivery_guard.screen_has_empty_prompt(agy_idle) is True

    sent = []
    req = {"kind": "a2a", "peer": "tb26-baseball", "mid": "om_agy_live", "dest": CHAT_ID, "at": "ou_zero"}
    a2a_delivery_guard.record_inbound_request(tmp_path, "tx26-3d-model-3", req, outbox_size=0, now=1000.0)
    a2a_delivery_guard.mark_injected(tmp_path, "tx26-3d-model-3", "om_agy_live", outbox_size=0, now=1002.0)
    res = a2a_delivery_guard.inspect_pending_requests(
        tmp_path, "tx26-3d-model-3",
        activity_state="idle",
        outbox_size=0,
        screen=agy_busy,
        runtime="agy",
        sender_fn=lambda *a, **kw: sent.append(a) or {"ok": True},
        now=1090.0,
    )
    assert res == [] and sent == []

    req_nr = {"kind": "a2a", "peer": "tb26-baseball", "mid": "om_no_reply_1", "dest": CHAT_ID, "at": "ou_zero"}
    a2a_delivery_guard.record_inbound_request(tmp_path, "tx26-3d-model-2", req_nr, outbox_size=0, now=2000.0)
    assert len(a2a_delivery_guard.open_requests(tmp_path, "tx26-3d-model-2")) == 1
    a2a_anti_loop.record_audit(
        tmp_path, "tx26-3d-model-2",
        event="no_reply_suppressed",
        route=req_nr,
        reason="explicit_no_reply",
        text="[NO_REPLY]",
        runtime="agy",
        now=2010.0,
    )
    assert a2a_delivery_guard.open_requests(tmp_path, "tx26-3d-model-2") == []


def test_group_bandwidth_fv_self_test_and_real_20261207_counterexample():
    self_res = fv.run_self_test()
    assert self_res["ok"] is True
    assert self_res["fail_counterexample"]["verdict"] == "FAIL"
    assert "BANDWIDTH.PROBE_BURST_10M" in self_res["fail_counterexample"]["violation_rules"]
    assert "BANDWIDTH.REMOTE_PREFLIGHT_PROBE" in self_res["fail_counterexample"]["violation_rules"]
    assert "BANDWIDTH.TARGET_COOLDOWN_30M" in self_res["fail_counterexample"]["violation_rules"]
    assert "BANDWIDTH.POST_DISPATCH_PROBE" in self_res["fail_counterexample"]["violation_rules"]
    assert self_res["pass_positive"]["verdict"] == "PASS"
    assert self_res["pass_positive"]["violation_rules"] == []
    assert self_res["covers"] and self_res["caught"] and self_res["judge"]

    out_path = ROOT / "feishu" / "_state" / "bridge-outbound-tb26-baseball.jsonl"
    in_path = ROOT / "feishu" / "_state" / "bridge-inbound-tb26-baseball.jsonl"
    if out_path.is_file():
        report = fv.evaluate_ledger(
            fv._load_jsonl(out_path),
            fv._load_jsonl(in_path),
            bot="tb26-baseball",
            chat_id=CHAT_ID,
            since_ts=fv._parse_ts("2026-12-07T10:25:00+08:00"),
            until_ts=fv._parse_ts("2026-12-07T11:40:00+08:00"),
            expected_business_count=13,
        )
        assert report["verdict"] == "FAIL"
        assert report["outbound"]["total"] == 136
        assert report["outbound"]["business"] == 13
        assert report["outbound"]["remote_preflight_probes"] == 12
        assert report["outbound"]["verify_start_probes"] == 6
        assert report["outbound"]["manual_inspect_probes"] == 79
        assert report["outbound"]["switch_lifecycle"] == 26
        assert report["inbound"]["a2a_delivery_guard_alerts"] == 5
        rules = {v["rule"] for v in report["violations"]}
        assert {
            "BANDWIDTH.PROBE_BURST_10M",
            "BANDWIDTH.CONTROL_BURST_10M",
            "BANDWIDTH.REMOTE_PREFLIGHT_PROBE",
            "BANDWIDTH.TARGET_COOLDOWN_30M",
            "BANDWIDTH.POST_DISPATCH_PROBE",
            "BANDWIDTH.NOISE_RATIO_EXCEEDED",
            "BANDWIDTH.ALIGNMENT_EXCESS",
        }.issubset(rules)
