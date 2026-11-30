import json
import sys
from copy import deepcopy
from argparse import Namespace
from pathlib import Path
from subprocess import CompletedProcess

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import proactive_contacts as contacts
import proactive_message_review as review
import proactive_outcomes as outcomes


def native(mid, chat, kind, content):
    return dict(message_id=mid, chat_id=chat, msg_type=kind, content=content, deleted=False,
                sender=dict(id="ou_owner", sender_type="user", is_agent=False), message_position=27,
                message_app_link=f"https://applink.feishu.cn/client/chat/open?openChatId={chat}&position=27")


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(contacts, "PRIVATE", tmp_path)
    rd = tmp_path / "registered" / "runs" / "test"
    rd.mkdir(parents=True)
    (rd / "people.json").write_text(json.dumps(dict(profile="registered", source="contact +search-user",
        people={"林安": dict(open_id="ou_A", dm="oc_A"), "陈宁": dict(open_id="ou_B", dm="oc_B")},
        corrections={"林岸": "林安"})), encoding="utf-8")
    body = rd / "message.txt"
    body.write_text("林安，规格请见原件。", encoding="utf-8")
    args = Namespace(bot="registered", directory="runs/test/people.json", recipient="林安", reviewer="陈宁",
                     chat_id="oc_B", require=["林安"], card_mid=None, text_file=body, business=None,
                     verify_mid=None, request_id=None, send=False, receipt_out=None)
    monkeypatch.setattr(review, "assert_sender_identity", lambda bot: None)
    monkeypatch.setattr(review, "owner_open_id", lambda bot: "ou_owner")
    return args


def mock_cli(monkeypatch, rows, scopes="im:message im:message.send_as_user"):
    calls = []
    def run(cmd, *, profile, stdin=None):
        calls.append((cmd, stdin))
        if cmd[0] == "auth":
            value = {"identities": {"user": {"openId": "ou_owner", "available": True,
                                             "scope":scopes}}}
        elif cmd[1] == "+messages-mget":
            value = {"ok": True, "data": {"messages": [rows[cmd[cmd.index("--message-ids") + 1]]]}}
        elif cmd[1] == "messages":
            value = {"code":0, "data":{"message_id":"om_New"}}
        elif cmd[1] == "+messages-send":
            value = {"ok": True, "data": {"message_id": "om_New"}}
        else:
            pytest.fail(f"unexpected call {cmd[:2]}")
        return CompletedProcess(cmd, 0, json.dumps(value), "")
    monkeypatch.setattr(review, "run_lark", run)
    return calls


def test_first_contact_forwards_once_and_verifies_app_recipient(case, monkeypatch):
    case.first_contact, case.chat_id, case.card_mid = True, None, "om_Source"
    case.send, case.request_id, case.receipt_out = True, "same-source-per-recipient", "runs/test/result.json"
    actual = "oc_NewDM"
    image = "<card>林安 🖼️(img_key:source)</card>"
    rows = {"om_Source": native("om_Source", "oc_source", "interactive", image),
            "om_New": native("om_New", actual, "interactive", image)}
    calls = mock_cli(monkeypatch, rows)
    original = review.run_lark
    def cli(cmd, **kwargs):
        response = original(cmd, **kwargs)
        if "forward" in cmd:
            assert cmd[cmd.index("--receive-id-type")+1] == "open_id"
            assert json.loads(kwargs["stdin"]) == {"receive_id":"ou_B"}
            return CompletedProcess(cmd, 0, json.dumps({"code":0,"data":{"message_id":"om_New","chat_id":actual}}), "")
        return response
    monkeypatch.setattr(review, "run_lark", cli)
    mapped = {"dm":""}
    monkeypatch.setattr(review, "lookup", lambda bot, names, corrections, ids: {names[0]:mapped})
    assert not review.process(case)["verified"]
    mapped["dm"] = "oc_wrong"
    assert not review.process(case)["verified"]
    mapped["dm"] = actual
    result = review.process(case)
    assert result["verified"] and result["chat_id"] == actual and result["delivered_to"] == case.reviewer
    assert result["recipient_open_id"] == "ou_B" and result["recipient"] == case.recipient
    assert sum("forward" in cmd for cmd,_ in calls) == 1
    rows["om_New"]["content"] = image.replace("source", "other")
    assert not review.process(case)["verified"]
    assert sum("forward" in cmd for cmd,_ in calls) == 1


def test_registered_purchase_previews_and_forwards_only_the_verified_native_source(case, monkeypatch):
    import purchase_terms
    case.first_contact, case.chat_id, case.card_mid = True, None, "om_Source"
    case.request_id = "native-purchase"
    content = "<card>林安 原卡</card>"
    rows = {"om_Source": native("om_Source", "oc_origin", "interactive", content),
            "om_New": native("om_New", "oc_B", "interactive", content)}
    calls = mock_cli(monkeypatch, rows)
    monkeypatch.setattr(review, "lookup", lambda *args: {case.reviewer: {"dm": "oc_B"}})
    hydrated = []
    original = ({"body": {}}, {})
    def load(bot, row):
        hydrated.append(row["message_id"])
        return original
    def check(*args, load_native):
        assert load_native() is original
        return "林安 原稿"
    monkeypatch.setattr(review, "read_native_card", load)
    monkeypatch.setattr(purchase_terms, "verified_purchase_source", check)
    monkeypatch.setattr(review, "verify_web_card", lambda bot, src, dst, raw: {"matched": raw is original})
    assert review.process(case)["preview"] == content
    assert not any("forward" in cmd for cmd, _ in calls)
    case.send = True
    def reject(*args, load_native):
        load_native()
        raise ValueError("原卡不符")
    monkeypatch.setattr(purchase_terms, "verified_purchase_source", reject)
    with pytest.raises(ValueError, match="原卡不符"):
        review.process(case)
    assert not any("forward" in cmd for cmd, _ in calls)
    monkeypatch.setattr(purchase_terms, "verified_purchase_source", check)
    monkeypatch.setattr(review, "submit_card", lambda *args: {"message_id": "om_New", "chat_id": "oc_B"})
    result = review.process(case)
    assert result["verified"] and result["native_forward"]["matched"]
    assert hydrated == ["om_Source"] * 3


def test_exact_contact_resolution_and_speech_collision():
    user = dict(open_id="ou_A", localized_name="林安", is_activated=True, is_cross_tenant=False, p2p_chat_id="oc_A")
    data = dict(queries=[dict(query=n, has_more=False) for n in ["林安", "林岸"]], users=[user])
    assert contacts.resolve_people(data, ["林安"], {"林岸": "林安"})["林安"]["dm"] == "oc_A"
    data["users"].append(dict(user, open_id="ou_B"))
    with pytest.raises(ValueError, match="2 个"):
        contacts.resolve_people(data, ["林安"], {"林岸": "林安"})
    assert contacts.resolve_people(data, ["林安"], {"林岸": "林安"}, {"林安":"ou_A"})["林安"]["open_id"] == "ou_A"
    data["users"].append(dict(user, open_id="ou_C", localized_name="林岸"))
    with pytest.raises(ValueError, match="不能自动"):
        contacts.resolve_people(data, ["林安"], {"林岸":"林安"}, {"林安":"ou_A"})


def test_preview_and_wrong_actual_recipient(case, monkeypatch):
    calls = mock_cli(monkeypatch, {})
    result = review.process(case)
    assert result["recipient"] == "林安" and result["delivered_to"] == "陈宁" and result["stage"] == "review"
    assert not result["verified"] and result["preview"] == case.text_file.read_text("utf-8")
    case.chat_id = "oc_A"
    with pytest.raises(ValueError, match="私聊"):
        review.process(case)
    assert all(cmd[0] == "auth" for cmd, _ in calls)


@pytest.mark.parametrize("kind", ["text", "interactive"])
def test_owner_send_and_readback(case, kind, monkeypatch):
    content = case.text_file.read_text("utf-8")
    if kind == "interactive":
        case.card_mid = "om_Source"
        content = "<card>林安的原生卡片</card>"
    rows = {"om_New": native("om_New", case.chat_id, kind, content),
            "om_Source": native("om_Source", "oc_Origin", kind, content)}
    calls = mock_cli(monkeypatch, rows)
    case.send, case.request_id, case.receipt_out = True, "item-review-v1", "runs/test/review.json"
    result = review.process(case)
    assert result["verified"] and result["message_app_link"] == rows["om_New"]["message_app_link"]
    writes = [(cmd, data) for cmd, data in calls if cmd[1] in {"messages", "+messages-send"}]
    assert len(writes) == 1
    command, data = writes[0]
    assert "user" in command and case.request_id in command
    if kind == "interactive":
        assert "forward" in command and case.card_mid in command and json.loads(data)["receive_id"] == case.chat_id
    else:
        assert case.chat_id in command and data == content
    spec = dict(id="purchase", recipient=case.recipient, text_sha256=result["content_sha256"],
                review_message=dict(mid="om_New", reviewer=case.reviewer, url=result["message_app_link"],
                                    source_mid=case.card_mid))
    plan = dict(dispatch_bot=case.bot, review_receipts={"purchase": case.receipt_out}, outcomes=[spec])
    outcomes.check_review_receipts(plan)
    calls.clear()
    assert review.process(case)["message_id"] == "om_New"
    assert all(cmd[0] == "auth" or cmd[1] == "+messages-mget" for cmd, _ in calls)
    spec["review_message"]["mid"] = "om_Older"
    with pytest.raises(ValueError, match="回执"):
        outcomes.check_review_receipts(plan)
    case.verify_mid, case.send = "om_New", False
    calls.clear()
    rows["om_New"]["content"] += "（改稿）"
    assert not review.process(case)["verified"]
    assert all(cmd[0] == "auth" or cmd[1] == "+messages-mget" for cmd, _ in calls)


@pytest.mark.parametrize("field,value", [
    ("chat_id", "oc_A"), ("sender", {"id":"ou_other","sender_type":"user","is_agent":False}),
    ("message_id", "om_Old"), ("deleted", True), ("msg_type", "post"), ("content", "同前缀的另一份原稿"),
    ("message_app_link", "https://applink.feishu.cn/client/chat/open?openChatId=oc_A&position=27"),
    ("message_app_link", "https://applink.feishu.cn/client/chat/open?openChatId=oc_B&position=28"),
])
def test_reject_mismatched_receipt(field, value):
    row = native("om_New", "oc_B", "text", "同前缀的完整原稿")
    expected = dict(mid=row["message_id"], owner="ou_owner", chat=row["chat_id"], kind="text", content=row["content"])
    row[field] = value
    with pytest.raises(ValueError):
        review.verify(row, **expected)


def test_native_batch_get_identifies_owner_by_open_id_without_agent_flag():
    row = native("om_New", "oc_B", "text", "原稿")
    row["sender"] = dict(id="ou_owner", id_type="open_id", sender_type="user")
    expected = dict(mid="om_New", owner="ou_owner", chat="oc_B", kind="text", content="原稿")
    assert review.verify(row, **expected) == row["message_app_link"]
    row["sender"]["is_agent"] = True
    with pytest.raises(ValueError):
        review.verify(row, **expected)


def test_reject_same_mid_and_text_source(case, monkeypatch):
    case.card_mid = case.verify_mid = "om_Source"
    rows = {"om_Source": native("om_Source", case.chat_id, "interactive", "<card>林安</card>")}
    mock_cli(monkeypatch, rows)
    with pytest.raises(ValueError, match="新消息"):
        review.process(case)
    rows["om_Source"]["msg_type"] = "text"
    with pytest.raises(ValueError, match="原生卡片"):
        review.process(case)


def test_web_forward_readback_binds_media_to_both_messages(monkeypatch):
    props = dict(imageID="18", alt={"property":{"content":"原照"}})
    table = dict(tag="table", property={"rows":[{"c1":{"data":"500 套"}}]})
    card = {"body":{"property":{"elements":[table, dict(tag="img", property=props)]}}}
    target_card = deepcopy(card)
    old, new = {"18":{"origin_key":"img_old"}}, {"18":{"origin_key":"img_new"}}
    src = native("om_A", "oc_A", "interactive", "正文\n🖼️ 原照(img_key:img_old)")
    dst = native("om_B", "oc_B", "interactive", "正文\n🖼️ 原照(img_key:img_new)")
    monkeypatch.setattr(review, "read_native_card", lambda bot, row: (target_card, new))
    files = {("om_A", "img_old"):b"photo", ("om_B", "img_new"):b"photo"}
    monkeypatch.setattr(review, "read_photo", lambda bot, mid, key: files[mid, key])
    def verify_web():
        return review.verify_web_card("bot", src, dst, (card, old))
    proof = verify_web()
    assert proof["native_tables"] == 1 and proof["photos"][0]["bytes"] == 5
    target_card["body"]["property"]["elements"][0]["property"]["rows"] = []
    with pytest.raises(ValueError, match="表格"):
        verify_web()
    target_card = deepcopy(card)
    files["om_B", "img_new"] = b"other"
    with pytest.raises(ValueError, match="字节"):
        verify_web()
    files["om_B", "img_new"] = b"photo"
    dst["content"] += "额外正文"
    with pytest.raises(ValueError, match="正文"):
        verify_web()


def test_web_forward_never_sends(case):
    case.web_forward, case.send = True, True
    with pytest.raises(ValueError, match="只读"):
        review.process(case)


def test_missing_owner_text_scope_retains_draft(case, monkeypatch):
    calls = mock_cli(monkeypatch, {}, scopes="im:message")
    case.request_id, case.send = "approved-text", True
    with pytest.raises(ValueError, match="权限"):
        review.process(case)
    assert all(cmd[0] == "auth" for cmd, _ in calls)


def test_reference_request_preview_send_and_verified_readback(case, monkeypatch):
    rules = dict(kind="reference_request", recipient=case.recipient, artifact_names=["审批单"],
                 required=[["门票"]], forbidden_patterns=["支付"])
    case.policy_file = case.text_file.with_name("rule.json")
    case.policy_file.write_text(json.dumps(rules), encoding="utf-8")
    original = "林安，请转一份门票审批单供参考。"
    case.text_file.write_text(original, encoding="utf-8")
    rows = {"om_New": native("om_New",case.chat_id,"text",original)}
    calls = mock_cli(monkeypatch, rows)
    assert review.process(case)["preview"] == original
    case.send, case.request_id = True, "reference-review"
    assert review.process(case)["verified"]
    calls.clear()
    case.text_file.write_text(original+"支付记录也附上。", encoding="utf-8")
    with pytest.raises(ValueError, match="经办"):
        review.process(case)
    assert not any(cmd[1]=="+messages-send" for cmd, _ in calls)
    case.send,case.verify_mid = False,"om_New"
    case.text_file.write_text(original, encoding="utf-8")
    rows["om_New"]["content"] = original+"另附支付记录。"
    assert not review.process(case)["verified"]
    rows["om_New"]["content"] = original
    assert review.process(case)["verified"]
