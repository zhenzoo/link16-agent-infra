"""Exercise owner-only routing and the uncertain POST boundary without sending messages."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import proactive_report as pr


def incoming(chat="oc_owner", chat_type="p2p"):
    return {"source": "feishu-ws", "bot": "lead", "message_id": "om_in", "chat_id": chat,
            "chat_type": chat_type, "sender": {"type": "user", "is_bot": False, "open_id": "ou_owner"}}


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    monkeypatch.setattr(pr.bridge, "STATE_DIR", tmp_path)
    monkeypatch.setattr(pr, "local_name", lambda bot, **_: bot)
    monkeypatch.delenv("FEISHU_BRIDGE_SESSION", raising=False)
    monkeypatch.setattr(pr.bridge, "load_owner_record", lambda _: {"open_id": "ou_owner"})
    monkeypatch.setattr(pr.bridge_inbound, "read_records", lambda *_, **__: [incoming()])
    monkeypatch.setattr(pr, "_bot_creds", lambda _: ("app_demo", "fixture"))
    monkeypatch.setattr(pr.bridge, "_tenant_token", lambda *_: "fixture")
    monkeypatch.setattr(pr.session_work, "apply_banner", lambda card, *_: card)
    log = {"posts": 0, "gets": 0, "chat": "oc_owner"}

    def post(_app, _secret, target, card, _uuid):
        assert target == "ou_owner"
        log.update(posts=log["posts"] + 1, card=card)
        if log.get("lost_ack"):
            raise TimeoutError("fixture")
        return "om_test"

    def fetch(_token, path, params):
        log["gets"] += 1
        if log.get("offline"):
            raise TimeoutError("fixture")
        msg = {"chat_id": log["chat"], "message_id": "om_test", "msg_type": log.get("type", "interactive"),
               "sender": {"sender_type": "app", "id": "app_demo"},
               "body": {"content": json.dumps(log.get("returned_card", log["card"]))}}
        if path.endswith("/om_test"):
            return {"items": [msg]}
        assert params["container_id"] == "oc_owner"
        return {"items": [msg] if not log.get("no_card") else [], "has_more": False}

    monkeypatch.setattr(pr.bridge, "_send_interactive_message", post)
    monkeypatch.setattr(pr, "fetch", fetch)
    return log


def test_preview_and_repeated_send(sandbox, tmp_path):
    body = "1. First item.\n2. Second item."
    preview = pr.report("lead", "batch", body)
    assert [e["content"] for e in preview["card"]["body"]["elements"]] == ["1. First item.", "2. Second item."]
    assert sandbox["posts"] == sandbox["gets"] == 0
    assert not (tmp_path / "proactive").exists()
    first = pr.report("lead", "batch", body, send=True)
    assert first["status"] == "delivered" and first["history_recorded"]
    assert pr.report("lead", "batch", body, send=True) == first
    with pytest.raises(ValueError, match="同一批次"):
        pr.report("lead", "batch", "Changed body", send=True)
    assert sandbox["posts"] == sandbox["gets"] == 1


def test_legacy_dm_requires_platform_user_identity_and_exact_chat(sandbox, monkeypatch):
    old = incoming()
    old["sender"]["type"] = None
    monkeypatch.setattr(pr.bridge_inbound, "read_records", lambda *_, **__: [old])
    sender = {"sender_type": "user", "id_type": "open_id", "id": "ou_owner"}
    row = {"message_id": "om_in", "chat_id": "oc_owner", "sender": sender}
    monkeypatch.setattr(pr, "fetch", lambda *_: {"items": [row]})
    assert pr.owner_dm("lead") == ("ou_owner", "oc_owner")
    for key, wrong in [("id", "ou_other"), ("id_type", "user_id"), ("sender_type", "app")]:
        with monkeypatch.context() as ctx:
            ctx.setitem(sender, key, wrong)
            with pytest.raises(ValueError):
                pr.owner_dm("lead")
    row["chat_id"] = "oc_other"
    with pytest.raises(ValueError):
        pr.owner_dm("lead")


def test_failed_get_does_not_trigger_another_post(sandbox, tmp_path):
    sandbox["offline"] = True
    with pytest.raises(TimeoutError):
        pr.report("lead", "batch", "done", send=True)
    saved, = (tmp_path / "proactive" / "lead" / "reports").glob("*.json")
    assert json.loads(saved.read_text())["message_id"] == "om_test"
    sandbox["offline"] = False
    assert pr.report("lead", "batch", "done", send=True)["status"] == "delivered"
    assert sandbox["posts"] == 1


def test_timeout_reconciles_in_known_dm_before_any_retry(sandbox):
    sandbox.update(lost_ack=True, no_card=True)
    with pytest.raises(TimeoutError):
        pr.report("lead", "batch", "done", send=True)
    with pytest.raises(RuntimeError, match="未确认"):
        pr.report("lead", "batch", "done", send=True)
    sandbox["no_card"] = False
    assert pr.report("lead", "batch", "done", send=True)["message_id"] == "om_test"
    assert sandbox["posts"] == 1


@pytest.mark.parametrize(("key", "value"), [("chat", "oc_group"), ("type", "text")])
def test_wrong_readback_remains_unverified(sandbox, key, value):
    sandbox[key] = value
    with pytest.raises(RuntimeError, match="不符"):
        pr.report("lead", "batch", "done", send=True)


def test_mid_for_different_card_in_same_dm_cannot_complete_batch(sandbox, tmp_path):
    sandbox["returned_card"] = {"body": {"elements": [{"tag": "markdown", "element_id": "other_batch"}]}}
    with pytest.raises(RuntimeError, match="批次标记不符"):
        pr.report("lead", "batch", "done", send=True)
    saved, = (tmp_path / "proactive" / "lead" / "reports").glob("*.json")
    assert json.loads(saved.read_text())["status"] == "awaiting_readback"
    assert not pr.bridge_outbound.read_records(tmp_path, "lead")
    with pytest.raises(RuntimeError, match="批次标记不符"):
        pr.report("lead", "batch", "done", send=True)
    assert sandbox["posts"] == 1


def test_group_only_and_ordinary_owner_reply_do_not_send(sandbox, monkeypatch):
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "lead")
    monkeypatch.setattr(pr.turn_delivery_guard, "read_route", lambda *_: {"kind": "p2a", "active": True})
    with pytest.raises(ValueError, match="自动发"):
        pr.report("lead", "batch", "done", send=True)
    monkeypatch.setattr(pr.bridge_inbound, "read_records", lambda *_, **__: [incoming("oc_group", "group")])
    with pytest.raises(ValueError, match="尚|还未"):
        pr.report("lead", "batch", "done", send=True)
    assert sandbox["posts"] == 0


def _make_png(path: Path, tag: bytes = b"1") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + tag * 16)
    return path


@pytest.fixture
def image_sandbox(sandbox, monkeypatch):
    import zero_seat_guard

    monkeypatch.setattr(zero_seat_guard, "is_zero_seat", lambda bot, **_: str(bot) == "lead")
    calls = []

    def fake_send_image(app_id, app_secret, target, image_path, message_uuid=None):
        assert app_id == "app_demo" and app_secret == "fixture"
        assert target == "ou_owner"
        calls.append({"path": image_path, "uuid": message_uuid})
        if sandbox.get("fail_on_call") == len(calls):
            raise RuntimeError("transient network error")
        return f"om_img_{len(calls)}"

    monkeypatch.setattr(pr.bridge, "_send_image_message", fake_send_image)
    sandbox["image_calls"] = calls
    return sandbox


def test_zero_seat_send_images_preview_deliver_idempotent_and_history(image_sandbox, tmp_path, monkeypatch):
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "lead")
    img1 = _make_png(tmp_path / "docs" / "assets" / "fov_1.png", b"A")
    img2 = _make_png(tmp_path / "docs" / "assets" / "fov_2.png", b"B")

    preview = pr.send_images("lead", [img1, img2], batch="fov-0930", send=False)
    assert preview["status"] == "preview"
    assert preview["owner"] == "ou_owner" and preview["chat"] == "oc_owner"
    assert [it["name"] for it in preview["images"]] == ["fov_1.png", "fov_2.png"]
    assert image_sandbox["image_calls"] == []
    assert not (tmp_path / "proactive").exists()

    delivered = pr.send_images("lead", [img1, img2], batch="fov-0930", send=True)
    assert delivered["status"] == "delivered"
    assert delivered["message_ids"] == ["om_img_1", "om_img_2"]
    assert delivered["history_recorded"] is True
    assert len(image_sandbox["image_calls"]) == 2
    assert image_sandbox["image_calls"][0]["path"].endswith("/fov_1.png")
    assert image_sandbox["image_calls"][1]["path"].endswith("/fov_2.png")

    records = pr.bridge_outbound.read_records(tmp_path, "lead")
    assert len(records) == 2
    assert [r["message_id"] for r in records] == ["om_img_1", "om_img_2"]
    assert all(r["origin"] == "proactive-image" and r["msg_type"] == "image" for r in records)

    assert pr.send_images("lead", [img1, img2], batch="fov-0930", send=True) == delivered
    assert len(image_sandbox["image_calls"]) == 2

    with pytest.raises(ValueError, match="同一批次"):
        pr.send_images("lead", [img1], batch="fov-0930", send=True)


def test_zero_seat_send_images_allowed_during_active_p2a_turn(image_sandbox, tmp_path, monkeypatch):
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "lead")
    monkeypatch.setattr(pr.turn_delivery_guard, "read_route", lambda *_: {"kind": "p2a", "active": True})
    img = _make_png(tmp_path / "docs" / "assets" / "fov_live.png", b"C")
    res = pr.send_images("lead", [img], send=True)
    assert res["status"] == "delivered"
    assert res["message_ids"] == ["om_img_1"]
    assert len(image_sandbox["image_calls"]) == 1


def test_zero_seat_send_images_partial_failure_resumes_without_duplicate(image_sandbox, tmp_path, monkeypatch):
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "lead")
    img1 = _make_png(tmp_path / "docs" / "assets" / "p1.png", b"1")
    img2 = _make_png(tmp_path / "docs" / "assets" / "p2.png", b"2")
    image_sandbox["fail_on_call"] = 2
    with pytest.raises(RuntimeError, match="transient network error"):
        pr.send_images("lead", [img1, img2], batch="resume-batch", send=True)
    assert len(image_sandbox["image_calls"]) == 2
    image_sandbox["fail_on_call"] = None
    res = pr.send_images("lead", [img1, img2], batch="resume-batch", send=True)
    assert res["status"] == "delivered"
    assert res["message_ids"] == ["om_img_1", "om_img_3"]
    assert len(image_sandbox["image_calls"]) == 3


def test_send_images_blocks_missing_empty_scratch_non_image_and_identity(image_sandbox, tmp_path, monkeypatch):
    missing = tmp_path / "docs" / "missing.png"
    with pytest.raises(ValueError, match="不存在"):
        pr.send_images("lead", [missing], send=True)

    empty = tmp_path / "docs" / "empty.png"
    empty.parent.mkdir(parents=True, exist_ok=True)
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="为空"):
        pr.send_images("lead", [empty], send=True)

    scratch_img = _make_png(tmp_path / "scratch" / "draft.png", b"S")
    with pytest.raises(ValueError, match="scratch"):
        pr.send_images("lead", [scratch_img], send=True)

    md_file = tmp_path / "docs" / "note.md"
    md_file.write_text("not an image", encoding="utf-8")
    with pytest.raises(ValueError, match="不支持的图片格式"):
        pr.send_images("lead", [md_file], send=True)

    real_img = _make_png(tmp_path / "docs" / "ok.png", b"O")
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tb26-baseball-3")
    with pytest.raises(SystemExit, match="身份越界"):
        pr.send_images("lead", [real_img], send=True)

    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "worker")
    with pytest.raises(ValueError, match="仅已登记 0 号位"):
        pr.send_images("worker", [real_img], send=True)

    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "lead")
    monkeypatch.setattr(pr.bridge_inbound, "read_records", lambda *_, **__: [incoming("oc_group", "group")])
    with pytest.raises(ValueError, match="还未收到"):
        pr.send_images("lead", [real_img], send=True)

    assert image_sandbox["image_calls"] == []


def test_cli_standalone_multi_image_without_batch(image_sandbox, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "lead")
    img1 = _make_png(tmp_path / "docs" / "shot1.png", b"1")
    img2 = _make_png(tmp_path / "docs" / "shot2.png", b"2")
    rc = pr.main(["--bot", "lead", "--image", str(img1), "--image", str(img2), "--send"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "delivered"
    assert payload["chat"] == "oc_owner"
    assert payload["message_ids"] == ["om_img_1", "om_img_2"]


def test_zero_seat_guard_allows_proactive_report_image_on_all_four_platforms():
    import zero_seat_guard as zsg

    seats = {"tb26-baseball"}
    ok_cmd = (
        "python feishu/proactive_report.py --bot tb26-baseball "
        "--image C:/410_VibeCoding/OBSBOT/OBSBOT-baseball/docs/assets/fov1.png "
        "--image C:/410_VibeCoding/OBSBOT/OBSBOT-baseball/docs/assets/fov2.png --send"
    )
    blocked_cmd = (
        "python feishu/feishu_bridge.py send --bot tb26-baseball "
        "--image C:/410_VibeCoding/OBSBOT/OBSBOT-baseball/docs/assets/fov1.png"
    )
    for tool_name, arg_key in [
        ("Bash", "command"),
        ("exec_command", "cmd"),
        ("Shell", "command"),
        ("run_command", "CommandLine"),
    ]:
        allowed = zsg.evaluate_tool_call("tb26-baseball", tool_name, {arg_key: ok_cmd}, zero_seats=seats, mode="enforce")
        assert allowed["allow"] is True
        denied = zsg.evaluate_tool_call("tb26-baseball", tool_name, {arg_key: blocked_cmd}, zero_seats=seats, mode="enforce")
        assert denied["allow"] is False


def test_bridge_send_image_message_wrapper(tmp_path, monkeypatch):
    import types

    sent = []

    class FakeChannel:
        def __init__(self, app_id, app_secret):
            self.app_id = app_id
            self.app_secret = app_secret

        async def send(self, target, msg, opts=None):
            sent.append((self.app_id, self.app_secret, target, msg, opts))
            if target == "ou_fail":
                return types.SimpleNamespace(
                    success=False,
                    message_id=None,
                    error=types.SimpleNamespace(code=999, hint="denied"),
                )
            return types.SimpleNamespace(success=True, message_id="om_real_img_1", error=None)

    fake_lark = types.SimpleNamespace(
        FeishuChannel=FakeChannel,
        MediaSource=lambda kind, path: {"kind": kind, "path": path},
        OutboundImage=lambda source: {"source": source},
        SendOpts=lambda uuid=None: {"uuid": uuid},
    )
    monkeypatch.setitem(sys.modules, "lark_channel", fake_lark)
    img = _make_png(tmp_path / "docs" / "real.png", b"R")

    mid = pr.bridge._send_image_message("cli_a", "sec_b", "ou_owner", str(img), "uuid-1")
    assert mid == "om_real_img_1"
    assert sent[0][2] == "ou_owner"
    assert sent[0][3]["source"]["kind"] == "file"
    assert sent[0][4] == {"uuid": "uuid-1"}

    with pytest.raises(RuntimeError, match="飞书发图失败"):
        pr.bridge._send_image_message("cli_a", "sec_b", "ou_fail", str(img), "uuid-2")
