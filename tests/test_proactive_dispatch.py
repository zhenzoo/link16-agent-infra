"""Proactive dispatch integrity at the machine, provider, receipt and target lease boundaries."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import proactive_dispatch as d
import agent_quota as q
import bridge_process


def test_unreported_window_does_not_become_full_capacity():
    week = {"limit_window_seconds": 7 * 86400, "used_percent": 16}
    row = q._codex_window_usage({"rate_limit": {"allowed": True, "primary_window": week}}, "test")
    assert row["session_percent"] is row["monthly_percent"] is None
    assert row["weekly_percent"] == 16 and row["provider_allows"] is True
    assert q._verdict(row) == "够用"
    zero = {"limit_window_seconds": 18000, "used_percent": 0}
    row = q._codex_window_usage({"rate_limit": {"primary_window": week, "secondary_window": zero}}, "test")
    assert row["session_percent"] == 0 and row["weekly_percent"] == 16
    month = dict(week, limit_window_seconds=30 * 86400, used_percent=91)
    row = q._codex_window_usage({"rate_limit": {"primary_window": month}}, "test")
    assert row["weekly_percent"] is None and row["monthly_percent"] == 91
    assert q._verdict(row) == "紧张"


@pytest.mark.parametrize("window", [{}, {"limit_window_seconds": 18000}, {"limit_window_seconds": 0, "used_percent": 0},
                                     {"limit_window_seconds": 18000, "used_percent": False}])
def test_no_observed_windows_cannot_receive_sufficient_verdict(window):
    data = {"rate_limit": {"primary_window": window}}
    assert q._verdict(q._codex_window_usage(data, "test")) == "问不到"
    assert q._verdict({"status": "ok"}) == "问不到"
    data["rate_limit"]["limit_reached"] = True
    assert q._verdict(q._codex_window_usage(data, "test")) == "满"


def test_remote_identity_stops_before_local_quota_or_native_session(monkeypatch):
    monkeypatch.setattr(d.registry, "load_registry", lambda: {
        "agents": [{"verified": True, "machine": "remote", "name": "worker"}],
        "machines": {"remote": {"hostname": "OTHER"}}})
    monkeypatch.setattr(d.socket, "gethostname", lambda: "THIS")
    monkeypatch.setattr(d, "quota_view", lambda *_: pytest.fail("wrong-machine quota call"))
    monkeypatch.setattr(d, "session_view", lambda *_: pytest.fail("wrong-machine native probe"))
    result = d.check("worker", "long")
    assert not result["ready"] and result["target"]["hostname"] == "OTHER" and "quota" not in result


@pytest.fixture
def case_roster(monkeypatch, tmp_path):
    registered = [dict(name="nodeb-3D-model", machine="nodeb", verified=True),
                  dict(name="nodeb-3D-model-2", machine="nodeb", verified=True, open_id="ou_example")]
    local = [dict(name="nodeb-3d-model", profile="first"), dict(name="nodeb-3d-model-2", profile="second")]
    machine_registry = {"machines": {"nodeb": {"hostname": "TARGET"}}, "agents": registered}
    monkeypatch.setattr(d.registry, "load_registry", lambda: machine_registry)
    monkeypatch.setattr(d.socket, "gethostname", lambda: "TARGET")
    roster_path = tmp_path / "bridge-bots.local.json"
    monkeypatch.setattr(d.bridge_env, "bots_config_path", lambda *_: roster_path)
    def write_roster():
        roster_path.write_text(json.dumps(dict(bots=local)), encoding="utf-8")
    write_roster()
    monkeypatch.setattr(d.agent_runtime, "resolve_profile",
                        lambda bot, **_: SimpleNamespace(name=bot["profile"], runtime="codex"))
    return registered, local, write_roster


@pytest.mark.parametrize("supplied,index", [("nodeb-3d-model", 0), ("NODEB-3D-MODEL-2", 1)])
def test_unique_case_variant_uses_original_local_worker_for_state_profile_and_process(case_roster, monkeypatch, tmp_path, supplied, index):
    import wmux_session
    registered, runtime, _ = case_roster
    peer = runtime[index]["name"]
    config = tmp_path / "profile"
    config.mkdir()
    (config / "config.toml").write_text('model="test-model"', encoding="utf-8")
    monkeypatch.setattr(d.agent_runtime, "profile_spec", lambda _: SimpleNamespace(home_path=config))
    monkeypatch.setattr(d, "STATE", tmp_path)
    monkeypatch.setattr(wmux_session, "workspaces", lambda: [])
    original_read = d.read_object
    seen = []
    def record(path):
        seen.append(path.name)
        return original_read(path)
    monkeypatch.setattr(d, "read_object", record)
    monkeypatch.setattr(q, "collect", lambda names: [dict(profile=names[0], runtime="codex", status="ok", verdict="够用",
                                                           session_percent=12, weekly_percent=41)])
    def require_local_bridge(bot):
        assert bot == peer
        return {"online": True}
    monkeypatch.setattr(d, "bridge_view", require_local_bridge)
    result = d.check(supplied, "long")
    assert result["ready"] and result["target"]["peer"] == peer
    assert result["target"]["registered_peer"] == registered[index]["name"]
    assert result["target"]["profile"] == runtime[index]["profile"]
    assert f"bridge-session-{peer}.json" in seen and f"bridge-codex-app-ready-{peer}.json" in seen
    assert f"bridge-session-{registered[index]['name']}.json" not in seen


@pytest.mark.parametrize("conflict", ["local-case", "local-alias", "separator", "alias-only", "identity", "machine", "registry-case"])
def test_case_matching_refuses_ambiguous_similar_and_conflicting_identities(case_roster, conflict):
    registered, local, write = case_roster
    if conflict == "local-case":
        local.append(dict(name="NODEB-3D-MODEL-2", profile="unrelated"))
    elif conflict == "local-alias":
        local.append(dict(name="different", aliases=["NODEB-3D-MODEL-2"]))
    elif conflict == "separator":
        local[1]["name"] = "nodeb_3d_model_2"
    elif conflict == "alias-only":
        local[1].update(name="other-account", aliases=["nodeb-3d-model-2"])
    elif conflict == "identity":
        local[1].update(open_id="ou_other")
    elif conflict == "machine":
        local[1].update(machine="OTHER")
    else:
        registered.append(dict(registered[1], name="nodeb-3d-model-2"))
    write()
    target, bot, issue = d.target_identity("nodeb-3d-model-2")
    assert issue and bot is None and "profile" not in target


def test_explicit_send_key_binds_unique_local_runtime(case_roster):
    registered, local, write = case_roster
    name = local[1]["name"]
    registered[1].update(name="public-worker", send_key=name)
    local[1]["at_name"] = "@public-worker"
    write()
    for label in ("public-worker", name):
        target, _, reason = d.target_identity(label)
        assert reason is None and target["peer"] == name and target["profile"] == "second"
    registered[0]["aliases"] = [name]
    assert d.target_identity("public-worker")[2]


def test_bridge_checks_sdk_disconnect_even_while_process_and_inbox_stay_ready(tmp_path, monkeypatch):
    import bridge_control
    monkeypatch.setattr(d, "STATE", tmp_path)
    monkeypatch.setattr(d, "HERE", tmp_path)
    pids = ["123"]
    monkeypatch.setattr(bridge_process, "service_pids", lambda *args, **kw: pids)
    record = dict(contract=bridge_control.CONTRACT, pid=123, bot="worker", nonce="run", state="ready")
    bridge_control.control_path(tmp_path, 123).write_text(json.dumps(record), encoding="utf-8")
    (tmp_path / "_logs").mkdir()
    log = tmp_path / "_logs/bridge-worker.log"
    assert d.bridge_view("worker")["online"] is None
    log.write_text("[Lark] [2026-11-27 10:00:01,100] [INFO] connected to wss://example\n", encoding="utf-8")
    assert d.bridge_view("worker")["online"] is True
    with log.open("a", encoding="utf-8") as out:
        out.write("[Lark] [2026-11-27 10:10:01,100] [INFO] disconnected to wss://example\n")
    assert d.bridge_view("worker")["online"] is False
    pids.clear()
    assert d.bridge_view("worker")["online"] is False


@pytest.fixture
def local(monkeypatch, tmp_path):
    target = dict(peer="worker", machine="local", hostname="THIS", observed_on="THIS", profile="p", runtime="codex", cwd=str(tmp_path))
    seen = dict(session="idle", short=10, week=15, allowed=True)
    ledger = {}
    def collect(names):
        assert names == ["p"]
        row = dict(profile="p", runtime="codex", session_percent=seen["short"], weekly_percent=seen["week"],
                   provider_allows=seen["allowed"], status="ok")
        return [dict(row, verdict=q._verdict(row))]
    monkeypatch.setattr(d, "STATE", tmp_path)
    monkeypatch.setattr(d, "target_identity", lambda _: (target, {"name": "worker"}, None))
    monkeypatch.setattr(d, "session_view", lambda *_: dict(state=seen["session"], binding="actual", reason=seen["session"]))
    monkeypatch.setattr(q, "collect", collect)
    monkeypatch.setattr(d, "bridge_view", lambda _: dict(online=True))
    monkeypatch.setattr(d.bridge_history, "_outbound_from_ledger", lambda sender: list(ledger.get(sender, [])))
    monkeypatch.setattr(d.bridge_history.bridge_inbound, "read_records", lambda *_: [])
    monkeypatch.setattr(d.bridge_env, "assert_sender_identity", lambda *_: None)
    return seen, ledger, tmp_path


def test_long_short_unknown_and_busy_decisions(local):
    seen, _, _ = local
    assert d.check("worker", "long")["ready"]
    seen.update(short=None)
    assert d.check("worker", "long")["ready"]
    assert d.check("worker", "long")["quota"]["windows"]["session"]["remaining_percent"] is None
    seen.update(allowed=None)
    assert not d.check("worker", "short")["ready"]
    seen.update(short=84, week=None)
    assert d.check("worker", "short")["ready"] and not d.check("worker", "long")["ready"]
    seen.update(week=80)
    assert not d.check("worker", "long")["ready"]
    seen.update(short=100, week=12)
    assert not d.check("worker", "short")["ready"]
    seen.update(short=0, allowed=False)
    assert not d.check("worker", "short")["ready"]
    seen.update(allowed=True, session="active")
    assert not d.check("worker", "short")["ready"]


def outgoing(peer="worker", mid="original"):
    return dict(message_id=mid, text="business", ts=1,
                route=dict(kind="a2a", dest="group", at="ou_sdk", peer=peer))


def test_only_sdk_sender_and_trailing_stamp_for_same_request_prove_remote_return(monkeypatch):
    out = outgoing()
    stamp = "[飞书_from_worker_to_manager reply_to=original]"
    reply = dict(message_id="reply", ts=12, raw_text=stamp, source="feishu-ws",
                 sender=dict(is_bot=True, open_id="ou_sdk"), chat_id="group")
    for difference in [dict(raw_text=stamp + " quoted"), dict(source="untrusted"),
                       dict(sender=dict(is_bot=True, open_id="ou_other")), dict(chat_id="other"),
                       dict(raw_text=stamp.replace("original", "earlier")), dict(raw_text=stamp.replace("worker", "other"))]:
        monkeypatch.setattr(d.bridge_history.bridge_inbound, "read_records", lambda *_: [dict(reply, **difference)])
        assert d.remote_reply("manager", "worker", out) is None
    monkeypatch.setattr(d.bridge_history.bridge_inbound, "read_records", lambda *_: [reply])
    assert d.remote_reply("manager", "worker", out)["reply_mid"] == "reply"
    assert d.remote_reply("Manager", "Worker", out)["reply_mid"] == "reply"
    assert "ready" not in d.remote_reply("manager", "worker", out)


def test_read_only_receipt_for_addressed_handoff_separates_original_from_subsequent_reply(monkeypatch):
    target = dict(peer="worker", machine=None, hostname=None, observed_on="THIS")
    monkeypatch.setattr(d, "target_identity", lambda *_: (target, None, "待目标机核验"))
    sent = outgoing(peer="ou_sdk", mid="handoff")
    sent.update(target="group", ts=20)
    sent["route"]["reply_to"] = "parent"
    inbound = dict(source="feishu-ws", sender=dict(open_id="ou_sdk", is_bot=True), chat_id="group",
                   ts=10, message_id="parent", raw_text="hello [飞书_from_worker_to_manager]")
    records = [inbound]
    monkeypatch.setattr(d.bridge_history, "_outbound_from_ledger", lambda *_: [sent])
    monkeypatch.setattr(d.bridge_history.bridge_inbound, "read_records", lambda *_: records)
    monkeypatch.setattr(d, "quota_view", lambda *_: pytest.fail("remote control cannot be enabled by this check"))
    lookup = lambda **kw: d.progress("manager", "worker", "handoff", reconcile=True, **kw)
    status = lookup()
    assert status["state"] == "已向同群原收件人投递，待回" and status["last_signal_at"] == 20
    assert status["in_reply_to"] == "parent" and "reply_mid" not in status and not status["remote_execution_verified"]
    assert d.progress("manager", "worker", "handoff")["state"] == "未找到匹配派单"
    assert lookup(peer_open_id="ou_another")["state"] == "未找到匹配派单"
    records.append(dict(inbound, ts=25, message_id="other", raw_text="[飞书_from_worker_to_manager reply_to=parent]"))
    assert "reply_mid" not in lookup()
    records.append(dict(inbound, ts=29, message_id="reply", raw_text="[飞书_from_worker_to_manager reply_to=handoff]"))
    assert lookup()["reply_mid"] == "reply" and lookup()["last_signal_at"] == 29
    records[:] = [dict(inbound, chat_id="other")]
    assert lookup(peer_open_id="ou_sdk")["state"] == "未找到匹配派单"
    records.clear()
    assert lookup()["state"] == "未找到匹配派单"
    assert "显示名待核" in lookup(peer_open_id="ou_sdk")["delivery_evidence"]
    sent["route"]["kind"] = "a2a-webhook"
    assert lookup(peer_open_id="ou_sdk")["state"] == "未找到匹配派单"


def test_bad_draft_does_not_reserve_task_or_call_sender(local, monkeypatch):
    _, _, root = local
    prompt = root / "prompt.txt"
    prompt.write_text("|配件|成本（元）|\n|---|---|\n|三脚架|840–1165|", encoding="utf-8")
    monkeypatch.setattr(d.subprocess, "run", lambda *_a, **_k: pytest.fail("rejected content cannot be sent"))
    result = d.send("manager", "worker", "stable", "long", prompt, [], item="tripod")
    assert result["ready"] is False and "TABLE.VALUE" in result["reason"]
    assert not d.task_path("manager", "stable").exists()
    assert d.pending_peer_claim("worker", "manager", "stable")[1] is None


def test_concurrent_identifiers_one_target_single_send_and_cross_sender_lease(local, monkeypatch):
    _, ledger, root = local
    prompt = root / "prompt.txt"
    original = "  review sample\r\n\r\nkeep the example and its spacing  \r\n"
    prompt.write_bytes(original.encode("utf-8"))
    calls = []
    def transport(args, **kw):
        assert "--proactive" not in args and "--reply-to" not in args
        sender = args[args.index("--bot") + 1]
        text = args[args.index("--text") + 1]
        assert text.startswith(f"[Proactive {sender}]\n" + original + "\n\n主号补充")
        assert f"在本派单直接答复 {sender}" in text
        calls.append(sender)
        ledger[sender] = [dict(outgoing(), text=text)]
        return SimpleNamespace(stdout=json.dumps({"ok": True, "message_id": "original"}))
    monkeypatch.setattr(d.subprocess, "run", transport)
    def attempt(sender):
        return d.send(sender, "worker", sender, "long", prompt, ["report.html"], item=sender)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, ["one", "two"]))
    assert len(calls) == 1 and sum(r["ready"] for r in results) == 1
    owner = calls[0]
    assert next(r for r in results if not r["ready"])["request_mid"] == "original"
    (root / "report.html").write_text("review", encoding="utf-8")
    report = attempt(owner)
    assert report["request_mid"] == "original" and report["files"][0]["changed_since_dispatch"] is True
    assert len(calls) == 1
    ledger["worker"] = [dict(ts=2, message_id="receipt", route=dict(peer=owner, reply_to="original"))]
    assert attempt(owner)["reply_mid"] == "receipt"
    assert len(calls) == 1
    (root / "bridge-turn-route-worker.json").write_text(json.dumps(dict(mid="original", peer=owner, active=True)), encoding="utf-8")
    assert d.pending_peer_claim("worker", "new", "different")[1]["request_mid"] == "original"
    (root / "bridge-turn-route-worker.json").write_text(json.dumps(dict(mid="original", peer=owner, active=False)), encoding="utf-8")
    assert d.pending_peer_claim("worker", "new", "different")[1] is None
    prompt.write_text("different instructions", encoding="utf-8")
    assert not attempt(owner)["ready"]
    assert len(calls) == 1


def test_dispatch_without_transport_receipt_is_never_automatically_retried(local, monkeypatch):
    _, ledger, root = local
    prompt = root / "prompt"
    prompt.write_text("task", encoding="utf-8")
    calls = []
    def unknown(*args, **kwargs):
        calls.append(1)
        return SimpleNamespace(stdout="", returncode=1)
    monkeypatch.setattr(d.subprocess, "run", unknown)
    assert not d.send("manager", "worker", "stable", "short", prompt, [], item="item-a")["ready"]
    assert not d.send("manager", "worker", "stable", "short", prompt, [], item="item-a")["ready"]
    ledger["manager"] = [dict(outgoing(), text="[Proactive stable]\ntask")]
    assert d.send("manager", "worker", "stable", "short", prompt, [])["request_mid"] == "original"
    assert d.read_object(d.task_path("manager", "stable"))["request_mid"] == "original"
    assert calls == [1]


def test_changed_readiness_before_delivery_can_retry_without_claim(local, monkeypatch):
    _, _, root = local
    prompt = root / "prompt"
    prompt.write_text("task", encoding="utf-8")
    responses = iter([dict(ok=False, sent=False, dispatch_check=dict(ready=False, reason="额度已满")),
                      dict(ok=True, message_id="original")])
    def send(args, **kwargs):
        assert args[args.index("--size") + 1] == "short"
        return SimpleNamespace(stdout=json.dumps(next(responses)), returncode=0)
    monkeypatch.setattr(d.subprocess, "run", send)
    def attempt():
        return d.send("manager", "worker", "stable", "short", prompt, [], item="item-a")
    assert attempt()["reason"] == "额度已满"
    assert not d.ItemOwners(root).read()["items"]
    assert d.pending_peer_claim("worker", "manager", "other")[1] is None
    assert attempt()["request_mid"] == "original"


def test_adopting_existing_mid_checks_peer_and_never_sends_or_invents_baseline(local, monkeypatch):
    _, ledger, root = local
    monkeypatch.setattr(d.subprocess, "run", lambda *_a, **_k: pytest.fail("should not dispatch"))
    ledger["manager"] = [outgoing(peer="somewhere-else")]
    bad = d.send("manager", "worker", "stable", "long", None, [], prior_mid="original")
    assert bad["state"] == "未找到匹配派单" and not d.task_path("manager", "stable").exists()
    ledger["manager"] = [outgoing()]
    (root / "old.html").write_text("before", encoding="utf-8")
    good = d.send("manager", "worker", "stable", "long", None, ["old.html"], prior_mid="original")
    assert good["files"][0]["exists"] and good["files"][0]["changed_since_dispatch"] is None
    assert d.read_object(d.task_path("manager", "stable"))["request_mid"] == "original"
    assert d.pending_peer_claim("worker", "other", "different")[1]["request_mid"] == "original"
    with pytest.raises(ValueError):
        d.files_at(root, ["../outside"])


def test_native_model_is_not_inferred_from_configuration_or_stale_turn(monkeypatch, tmp_path):
    import wmux_session
    import bridge_watchdog
    target = dict(peer="worker", runtime="codex", profile="example")
    bot = dict(name="worker")
    journal = tmp_path / "native.jsonl"
    (tmp_path / "config.toml").write_text('model = "configured"', encoding="utf-8")
    def write(name, record):
        (tmp_path / name).write_text(json.dumps(record), encoding="utf-8")
    write("bridge-session-worker.json", dict(profile="example", agent="codex", pty="p"))
    for name in ["ready", "thread"]:
        write(f"bridge-codex-app-{name}-worker.json", dict(profile="example", thread_id="thread", startup_id="startup"))
    write("native.jsonl", dict(type="turn_context", timestamp="time", payload=dict(model="observed", turn_id="turn")))
    monkeypatch.setattr(d, "STATE", tmp_path)
    monkeypatch.setattr(d.agent_runtime, "profile_spec", lambda _: SimpleNamespace(home_path=tmp_path))
    monkeypatch.setattr(bridge_watchdog, "codex_rollout_path", lambda *a, **k: journal)
    monkeypatch.setattr(wmux_session, "workspaces", lambda: [dict(ptyIds=["p"])])
    for state, key, expected in [("idle", None, None), ("active", ("thread", "other"), None), ("active", ("thread", "turn"), "observed")]:
        monkeypatch.setattr(d.bridge_activity, "read_activity", lambda *_: dict(state=state, key=key))
        view = d.session_view(bot, target)
        assert view["configured_model"] == "configured" and view["last_model"]["name"] == "observed"
        assert view["state"] == state and view["current_model"] == expected
    monkeypatch.setattr(wmux_session, "workspaces", lambda: [])
    assert d.session_view(bot, target)["state"] == "unknown"
    monkeypatch.setattr(d.bridge_activity, "read_activity", lambda *_: dict(state="idle", key=None))
    assert d.session_view(bot, target)["state"] == "cold"


def test_handoff_rechecks_identity_before_sending(local, monkeypatch):
    _, _, root = local
    prompt = root / "prompt"
    prompt.write_text("test", encoding="utf-8")
    first = d.target_identity("worker")
    changed = (dict(first[0], profile="changed"), first[1], None)
    answers = iter([first, first, changed])
    monkeypatch.setattr(d, "target_identity", lambda *_: next(answers))
    monkeypatch.setattr(d.subprocess, "run", lambda *_a, **_k: pytest.fail("changed identity cannot receive"))
    report = d.send("manager", "worker", "new", "short", prompt, [])
    assert report["ready"] is False and not d.task_path("manager", "new").exists()


def test_agy_preflight_requires_local_assets_bridge_and_idle_without_faking_quota(monkeypatch, tmp_path):
    home = tmp_path / ".gemini"
    (home / "config").mkdir(parents=True)
    hooks_file = home / "config" / "hooks.json"
    hooks_file.write_text(json.dumps({"link16-bridge": {"enabled": True}}), encoding="utf-8")

    state = dict(session="cold", bridge=True, doctor_ok=True, doctor_errors=[], login_status="ok")
    target = dict(peer="agy-worker", machine="tb26", hostname="THIS", observed_on="THIS",
                  profile="agy", runtime="agy", cwd=str(tmp_path))

    monkeypatch.setattr(d, "target_identity", lambda _: (dict(target), {"name": "agy-worker"}, None))
    monkeypatch.setattr(d, "session_view", lambda *_: dict(state=state["session"], binding="actual", reason=state["session"]))
    monkeypatch.setattr(d, "bridge_view", lambda _: dict(online=state["bridge"], reason="offline" if not state["bridge"] else None))
    monkeypatch.setattr(q, "collect", lambda names: [dict(
        profile=names[0], runtime="agy", status="unknown", verdict="问不到",
        session_percent=None, weekly_percent=None, note="Antigravity CLI 暂无已验收的实时额度 API；不参与自动选号")])
    monkeypatch.setattr(d.agent_runtime, "profile_spec",
                        lambda name: SimpleNamespace(name=name, runtime="agy", home="~/.gemini", home_path=home))
    monkeypatch.setattr(d.agent_runtime, "profile_doctor",
                        lambda name, check_execution_env=True: dict(
                            ok=state["doctor_ok"], errors=list(state["doctor_errors"]),
                            login=dict(status=state["login_status"], evidence="test")))

    for session_state, size in (("cold", "short"), ("idle", "long")):
        state["session"] = session_state
        res = d.check("agy-worker", size)
        assert res["ready"] is True
        assert res["quota"]["status"] == "unknown"
        assert res["quota"]["verdict"] == "问不到"
        assert res["quota"]["windows"]["session"]["remaining_percent"] is None
        assert res["quota"]["note"] == d.AGY_NO_QUOTA_NOTE
        assert res["reason"] == d.AGY_NO_QUOTA_NOTE

    state["session"] = "active"
    assert d.check("agy-worker", "short")["ready"] is False
    state["session"] = "cold"

    state["bridge"] = False
    assert d.check("agy-worker", "short")["ready"] is False
    state["bridge"] = True

    state["doctor_ok"] = False
    state["doctor_errors"] = ["CLI 不可用：agy"]
    bad_cli = d.check("agy-worker", "short")
    assert bad_cli["ready"] is False and "CLI 不可用" in bad_cli["reason"]
    state["doctor_ok"] = True
    state["doctor_errors"] = []

    state["login_status"] = "missing"
    bad_login = d.check("agy-worker", "short")
    assert bad_login["ready"] is False and "尚未登录" in bad_login["reason"]
    state["login_status"] = "ok"

    hooks_file.write_text("{broken json", encoding="utf-8")
    assert d.check("agy-worker", "short")["ready"] is False

    hooks_file.unlink()
    missing_cfg = d.check("agy-worker", "short")
    assert missing_cfg["ready"] is False and "本地配置缺失" in missing_cfg["reason"]

    (home / "antigravity-cli").mkdir()
    (home / "antigravity-cli" / "settings.json").write_text(json.dumps({"model": "test"}), encoding="utf-8")
    assert d.check("agy-worker", "short")["ready"] is True

    monkeypatch.setattr(d.agent_runtime, "profile_spec",
                        lambda name: SimpleNamespace(name=name, runtime="agy", home="~/.gemini-missing",
                                                     home_path=tmp_path / "absent"))
    missing_home = d.check("agy-worker", "short")
    assert missing_home["ready"] is False and "home 不存在" in missing_home["reason"]


@pytest.mark.parametrize("runtime", ["claude", "codex", "kimi"])
def test_non_agy_platforms_keep_strict_quota_gate_when_quota_unknown(monkeypatch, tmp_path, runtime):
    target = dict(peer="worker", machine="tb26", hostname="THIS", observed_on="THIS",
                  profile=f"{runtime}-p", runtime=runtime, cwd=str(tmp_path))
    monkeypatch.setattr(d, "target_identity", lambda _: (dict(target), {"name": "worker"}, None))
    monkeypatch.setattr(d, "session_view", lambda *_: dict(state="idle", binding="actual", reason="idle"))
    monkeypatch.setattr(d, "bridge_view", lambda _: dict(online=True))
    monkeypatch.setattr(q, "collect", lambda names: [dict(
        profile=names[0], runtime=runtime, status="unknown", verdict="问不到",
        session_percent=None, weekly_percent=None)])
    for size in ("short", "long"):
        res = d.check("worker", size)
        assert res["ready"] is False


def test_bridge_view_cross_integrity_fallback_and_negatives(tmp_path, monkeypatch):
    import bridge_control
    import codex_startup

    monkeypatch.setattr(d, "STATE", tmp_path)
    monkeypatch.setattr(d, "HERE", tmp_path)
    pids_box = {"value": None}
    alive_pids = {9496}
    monkeypatch.setattr(bridge_process, "service_pids", lambda *args, **kw: pids_box["value"])
    monkeypatch.setattr(codex_startup, "process_alive", lambda pid: int(pid) in alive_pids)

    # Older stale record and stale recycled-PID stop file with mismatched nonce must not poison the live bridge.
    older = dict(contract=bridge_control.CONTRACT, pid=1111, bot="worker", nonce="old", state="stopped", at=10.0)
    bridge_control.control_path(tmp_path, 1111).write_text(json.dumps(older), encoding="utf-8")
    live = dict(contract=bridge_control.CONTRACT, pid=9496, bot="worker", nonce="live-nonce", state="ready", at=100.0)
    ctrl_path = bridge_control.control_path(tmp_path, 9496)
    ctrl_path.write_text(json.dumps(live), encoding="utf-8")
    stop_path = bridge_control.control_path(tmp_path, 9496, request=True)
    stop_path.write_text(json.dumps({"nonce": "stale-other-nonce"}), encoding="utf-8")

    (tmp_path / "_logs").mkdir()
    log = tmp_path / "_logs" / "bridge-worker.log"
    log.write_text("[Lark] [2026-11-30 11:05:40,100] [INFO] connected to wss://example\n", encoding="utf-8")

    ok_ready = d.bridge_view("worker")
    assert ok_ready["online"] is True and ok_ready["pid"] == 9496 and ok_ready["probe"] == "control-state"

    ctrl_path.write_text(json.dumps({**live, "state": "handling"}), encoding="utf-8")
    assert d.bridge_view("worker")["online"] is True
    ctrl_path.write_text(json.dumps(live), encoding="utf-8")

    # Counterexample 1: dead PID must be rejected even with ready control record and connected log.
    alive_pids.clear()
    dead = d.bridge_view("worker")
    assert dead["online"] is False and "退出" in dead["reason"]
    alive_pids.add(9496)

    # Counterexample 2a: stopped state in latest control record must be rejected.
    ctrl_path.write_text(json.dumps({**live, "state": "stopped"}), encoding="utf-8")
    assert d.bridge_view("worker")["online"] is False
    ctrl_path.write_text(json.dumps(live), encoding="utf-8")

    # Counterexample 2b: matching -stop.json nonce must be rejected.
    stop_path.write_text(json.dumps({"nonce": "live-nonce"}), encoding="utf-8")
    assert d.bridge_view("worker")["online"] is False
    stop_path.unlink()

    # Counterexample 3: disconnected WebSocket log tail must be rejected.
    with log.open("a", encoding="utf-8") as fh:
        fh.write("[Lark] [2026-11-30 11:20:00,000] [INFO] disconnected to wss://example\n")
    disc = d.bridge_view("worker")
    assert disc["online"] is False and "断开" in disc["reason"]

    # Counterexample 4: when service_pids() succeeds with empty list or duplicates, never use fallback.
    log.write_text("[Lark] [2026-11-30 11:25:00,000] [INFO] connected to wss://example\n", encoding="utf-8")
    pids_box["value"] = []
    assert d.bridge_view("worker")["online"] is False
    pids_box["value"] = ["9496", "9497"]
    assert d.bridge_view("worker")["online"] is None

    # Counterexample 5: missing control record for another bot fails closed.
    pids_box["value"] = None
    assert d.bridge_view("unknown-worker")["online"] is None


def test_remote_managed_target_check_via_session_controls(monkeypatch):
    import bot_control

    reg_data = {
        "machines": {
            "tb26": {"hostname": "THIS"},
            "tx26": {"hostname": "REMOTE-TX26"},
            "tb25": {"hostname": "OTHER-TB25"},
        },
        "agents": [
            {"name": "tx26-3D-model-2", "machine": "tx26", "verified": True},
            {"name": "tb25-worker", "machine": "tb25", "verified": True},
            {"name": "tx26-unverified", "machine": "tx26", "verified": False},
        ],
        "session_controls": [
            {
                "bot": "tb26-baseball",
                "app_id": "cli_primary",
                "chat_id": "oc_group",
                "machines": ["tb26", "tx26"],
            }
        ],
    }
    monkeypatch.setattr(d.registry, "load_registry", lambda: reg_data)
    monkeypatch.setattr(d.socket, "gethostname", lambda: "THIS")
    monkeypatch.setattr(d, "quota_view", lambda *_: pytest.fail("must not run local quota for remote target"))
    monkeypatch.setattr(d, "session_view", lambda *_: pytest.fail("must not run local session for remote target"))

    inspect_calls = []
    inspect_result = {
        "value": {
            "ok": True,
            "target": "tx26-3D-model-2",
            "current_account": "agy",
            "default_account": "agy",
            "session_state": "cold",
            "elapsed_sec": 1.4,
        }
    }

    def fake_inspect(sender, target):
        inspect_calls.append((sender, target))
        return dict(inspect_result["value"])

    monkeypatch.setattr(bot_control, "inspect_target", fake_inspect)

    # Positive: cold and idle both pass when sender covers target machine in session_controls.
    for state, size in (("cold", "short"), ("idle", "long")):
        inspect_result["value"]["session_state"] = state
        res = d.check("tx26-3D-model-2", size, sender="tb26-baseball")
        assert res["ready"] is True
        assert res["target"]["peer"] == "tx26-3D-model-2"
        assert res["target"]["profile"] == "agy"
        assert res["bridge"]["online"] is True and res["bridge"]["probe"] == "remote-control"
        assert res["session"]["state"] == state
        assert res["quota"]["status"] == "unknown"
    assert inspect_calls == [("tb26-baseball", "tx26-3D-model-2"), ("tb26-baseball", "tx26-3D-model-2")]

    # Negative 1: remote session busy -> blocked.
    inspect_result["value"]["session_state"] = "busy"
    busy = d.check("tx26-3D-model-2", "short", sender="tb26-baseball")
    assert busy["ready"] is False and busy["session"]["state"] == "busy"

    # Negative 2: timeout -> blocked.
    inspect_result["value"] = {"ok": False, "target": "tx26-3D-model-2",
                               "failed_step": "/screen", "reason": "等待回执超时（35s）", "elapsed_sec": 35.1}
    timeout = d.check("tx26-3D-model-2", "short", sender="tb26-baseball")
    assert timeout["ready"] is False and timeout["bridge"]["online"] is False and "超时" in timeout["reason"]

    # Negative 3: refused -> blocked.
    inspect_result["value"] = {"ok": False, "target": "tx26-3D-model-2",
                               "failed_step": "/account", "reason": "已拒绝 `/account`。权限不符", "elapsed_sec": 0.8}
    refused = d.check("tx26-3D-model-2", "short", sender="tb26-baseball")
    assert refused["ready"] is False and "已拒绝" in refused["reason"]

    # Negative 4/5/6/7: sender missing, not in session_controls, machine uncovered, or target unverified -> never calls inspect_target.
    count_before = len(inspect_calls)
    assert d.check("tx26-3D-model-2", "short")["ready"] is False
    assert d.check("tx26-3D-model-2", "short", sender="tb26-link16")["ready"] is False
    assert d.check("tb25-worker", "short", sender="tb26-baseball")["ready"] is False
    assert d.check("tx26-unverified", "short", sender="tb26-baseball")["ready"] is False
    assert len(inspect_calls) == count_before


def test_verify_startup_remote_and_local_and_send_integration(local, monkeypatch):
    import bot_control
    _, ledger, root = local
    prompt = root / "prompt.txt"
    prompt.write_text("run task", encoding="utf-8")

    monkeypatch.setattr(d, "_read_local_screen", lambda _peer: "Working (12s • esc to interrupt)\n› ")
    seen_waits = []
    ok_local = d.verify_startup("manager", "worker", wait_sec=24.0, sleep_fn=seen_waits.append)
    assert ok_local["ready"] is True and ok_local["running"] is True
    assert ok_local["verdict"] == "running" and ok_local["is_busy"] is True
    assert seen_waits == [24.0]

    monkeypatch.setattr(
        d,
        "_read_local_screen",
        lambda _peer: "⚠ Error: 404 NOT_FOUND: Requested entity was not found.\n> ",
    )
    bad_local = d.verify_startup("manager", "worker", wait_sec=0.0, sleep_fn=lambda _: None)
    assert bad_local["ready"] is False and bad_local["running"] is False
    assert bad_local["verdict"] == "fatal_error" and bad_local["fatal_error_code"] == "not_found"

    def fake_send_cli(args, **kwargs):
        ledger["manager"] = [dict(outgoing(), text=args[args.index("--text") + 1])]
        return SimpleNamespace(stdout=json.dumps({"ok": True, "message_id": "om_sent_v1"}), returncode=0)

    monkeypatch.setattr(d.subprocess, "run", fake_send_cli)
    res_fail_verify = d.send(
        "manager",
        "worker",
        "task-verify-fail",
        "short",
        prompt,
        [],
        item="item-v1",
        verify_start=True,
        verify_wait=0.0,
    )
    assert res_fail_verify["request_mid"] == "om_sent_v1"
    assert res_fail_verify["ready"] is False
    assert res_fail_verify["startup_verified"] is False
    assert res_fail_verify["startup_verify"]["fatal_error_code"] == "not_found"
    saved = d.read_object(d.task_path("manager", "task-verify-fail"))
    assert saved["request_mid"] == "om_sent_v1"
    assert saved["startup_verify"]["verdict"] == "fatal_error"

    reg_data = {
        "machines": {"tb26": {"hostname": "THIS"}, "tx26": {"hostname": "REMOTE-TX26"}},
        "agents": [{"name": "tx26-3D-model-3", "machine": "tx26", "verified": True}],
        "session_controls": [
            {"bot": "tb26-baseball", "app_id": "cli_p", "chat_id": "oc_g", "machines": ["tb26", "tx26"]}
        ],
    }
    monkeypatch.setattr(d.registry, "load_registry", lambda: reg_data)
    monkeypatch.setattr(d.socket, "gethostname", lambda: "THIS")
    monkeypatch.setattr(
        d,
        "target_identity",
        lambda peer: (
            {"peer": "tx26-3D-model-3", "machine": "tx26", "hostname": "REMOTE-TX26", "observed_on": "THIS"},
            None,
            d.REMOTE_VERIFY_REASON,
        ),
    )
    monkeypatch.setattr(
        bot_control,
        "verify_startup_target",
        lambda sender, target, **kw: {
            "ok": True,
            "running": True,
            "verdict": "running",
            "session_state": "busy",
            "is_busy": True,
            "fatal_error": None,
            "fatal_error_code": None,
            "fatal_error_line": None,
            "transient_network_error": False,
            "feedback_prompt": False,
            "tail_summary": "Working (10s)",
            "target": target,
        },
    )
    remote_ok = d.verify_startup("tb26-baseball", "tx26-3d-model-3", wait_sec=0.0)
    assert remote_ok["ready"] is True and remote_ok["running"] is True
    assert remote_ok["probe"] == "remote-control"
    remote_denied = d.verify_startup("tb26-link16", "tx26-3d-model-3", wait_sec=0.0)
    assert remote_denied["ready"] is False and remote_denied["verdict"] == "unverified"
