"""Check registered business rules on the final artifact and on the actual outgoing text."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import proactive_taste as taste


PAIR = {"title": "成品", "local": "demo.html#review", "online": "https://example.org/demo"}
POLICY = {"kind": "procurement", "salutation": "小何", "required": [["报价"]]}
DRAFT = "小何，\n请报价。\n规格 https://example.org/spec"


def test_prose_checks_repetition_without_forcing_every_sentence_short():
    fact = "收到作者原片后，主号通知原作者。"
    issues = list(taste.prose_findings(f"{fact}\n\n{fact}\n"))
    assert len(issues) == 1 and issues[0][:2] == ("error", 3)
    assert not list(taste.prose_findings(f"{fact}\n\n## 另一业务\n\n{fact}"))
    assert not list(taste.prose_findings("> 进行确认操作\n\n```\n进行处理工作\n```"))
    assert not list(taste.prose_findings("为防止重复付款，如果费用明细与发票金额不同，先问经办人差额的原因，再把原票金额记入报销表。"))
    notes = list(taste.prose_findings("经办人进行了核对工作。"))
    assert len(notes) == 1 and notes[0][0] == "review"


@pytest.mark.parametrize("name", ["SOP-150-proactive-agent-loop.md", "TASTE-010-proactive-dispatch.md"])
def test_workbench_guides_have_no_duplicate_instructions(name):
    guide = Path(__file__).resolve().parents[1] / "docs" / name
    assert not [f for f in taste.prose_findings(guide.read_text("utf-8-sig")) if f[0] == "error"]


def test_hosted_copy_opens_registered_document_route_instead_of_a_machine_path():
    from bs4 import BeautifulSoup
    pair=dict(title="训练验证",local="training.html#panel",online="https://example.org/app/1",
              hosted_local="https://example.org/app/1/review#panel")
    dom=BeautifulSoup('<html data-hosted-workbench><table><tr><td class="outcomes"><div class="result-links">'
                      '<a href="https://example.org/app/1/review#panel">本地 · 训练验证</a>'
                      '<a href="https://example.org/app/1">在线 · 训练验证</a></div></td>'
                      '<td class="attachments"></td></tr></table></html>', "html.parser")
    taste.check_pair_row(dom.tr, "training", pair)
    dom.a["href"]="#local-training"
    with pytest.raises(ValueError):
        taste.check_pair_row(dom.tr, "training", pair)
    for bad in ("https://example.org/app/10/review#panel","https://example.org/app/1/review#other"):
        with pytest.raises(ValueError):
            taste.artifact_links(dict(pair,hosted_local=bad))


def test_pair_checks_rendered_anchors_and_visible_text():
    html = ('<table><tr data-business-id="demo"><td class="outcomes"><div class="result-links">'
            '<a href="demo.html#review">本地 · 成品</a><a href="https://example.org/demo">在线 · 成品</a>'
            '</div></td><td class="attachments"></td></tr></table>')
    plan = {"artifact_pairs": {"demo": PAIR}}
    taste.check_registered_board(html, plan)
    for bad in (html.replace("demo.html", "other.html"), html.replace("org/demo", "org/window"),
                html.replace("</div>", '<a href="other.html">候选</a></div>'),
                html.replace("</div>", "候选一窗</div>"), html.replace("在线 · 成品", "本地 · 成品")):
        with pytest.raises(ValueError):
            taste.check_registered_board(bad, plan)


def test_active_draft_is_identical_to_registered_text():
    html = ('<table><tr data-business-id="order"><td><details class="draft-message">'
            '<summary>拟发给 小何</summary><blockquote>' + DRAFT + '</blockquote></details></td></tr></table>')
    plan = {"message_policies": {"order": {"小何": POLICY}}, "receipts": {"order": {"results": [
        {"type": "draft_message", "text": DRAFT, "recipient": "小何"}]}}}
    taste.check_registered_board(html, plan)
    with pytest.raises(ValueError):
        taste.check_registered_board(html.replace("请报价", "请另行报价"), plan)


def test_outgoing_rules_leave_ordinary_conversation_free(tmp_path, monkeypatch):
    monkeypatch.setattr(taste, "__file__", str(tmp_path / "proactive_taste.py"))
    state = tmp_path / "_state" / "proactive" / "desk"
    state.mkdir(parents=True)
    item = dict(POLICY, subjects=["采购"], author="writer")
    (state / "morning-business.json").write_text(json.dumps({"message_policies": {"order": {"小何": item}}}), "utf8")
    taste.check_outgoing("writer", "小何", DRAFT, "order")
    taste.check_outgoing("desk", "小何", "好，明天见。")
    for body, business in [("采购请报价", None), ("好，明天见。", "order"),
                           (DRAFT + "\n" + "字" * 53, "order"), (DRAFT, "unknown")]:
        with pytest.raises(ValueError):
            taste.check_outgoing("desk", "小何", body, business)


def test_dates_and_quantities_stay_paired():
    policy = dict(POLICY, required_patterns=[r"3月[^\n，]{0,6}(?<!\d)100套", r"6月[^\n，]{0,6}(?<!\d)1万套"])
    body = "小何，\n3月100套，6月1万套。\n请报价。"
    taste.check_message(body, policy)
    for bad in (body.replace("3月100", "3月1100"), body.replace("3月100套，6月1万套", "3月1万套，6月100套")):
        with pytest.raises(ValueError):
            taste.check_message(bad, policy)


def test_reference_request_checks_only_what_the_colleague_needs(tmp_path, monkeypatch):
    monkeypatch.setattr(taste, "__file__", str(tmp_path / "proactive_taste.py"))
    policy = {"kind":"reference_request", "artifact_names":["审批单"],
              "required":[["球场"], ["调研"], ["门票"], ["报过"], ["哪类"]],
              "forbidden_patterns":[r"\d+月\d+日|打车|[两三\d]张票|支付"]}
    good = "去球场拍比赛做调研，门票能报销吗，走哪类报销？你之前报过门票吗？如果报过，麻烦把审批单转我一份，我照着填。"
    rules = tmp_path / "policy.json"
    rules.write_text(json.dumps(policy), encoding="utf-8")
    def check(text):
        taste.check_outgoing("desk", "同事", text, policy_file=rules)
    check(good)
    check("球场拍摄调研。\n\n- 门票能报销吗，走哪类？\n- 你报过门票吗？请发一份审批单供参考。")
    for bad in (good.split("如果报过")[0], good.replace("麻烦把审批单转我一份", "我自己去找审批单"),
                good.replace("麻烦把审批单转我一份", "不用转审批单"), good.replace("哪类", "如何"),
                good.replace("麻烦把审批单转我一份", "麻烦发一下审批单编号"),
                good.replace("麻烦把审批单转我一份", "请转一张审批单的截图"),
                good + "还有三张票和打车的支付项。", good + "\n\n| 项目 | 值 |\n| --- | --- |\n| 询问 | 先例 |"):
        with pytest.raises(ValueError):
            check(bad)
    taste.check_message(good + "\n\n| 单据 | 可参考字段 |\n| --- | --- |\n| 去年审批单 | 费用类型 |",
                        dict(policy, comparison=True))
    # A mounted business uses the same checks through the coordinator's normal entry point.
    state = tmp_path / "_state" / "proactive" / "desk"
    state.mkdir(parents=True)
    (state / "morning-business.json").write_text(json.dumps(
        {"message_policies":{"ticket":{"同事":dict(policy, author="writer", subjects=["门票"])}}}), encoding="utf-8")
    taste.check_outgoing("desk","同事",good,"ticket")
    with pytest.raises(ValueError, match="原件"):
        taste.check_outgoing("writer","同事",good.split("如果报过")[0])

def test_full_draft_checks_people_and_chat_against_directory(tmp_path, monkeypatch):
    import proactive_contacts as contacts

    monkeypatch.setattr(contacts, "PRIVATE", tmp_path)
    policy = {"profile": "desk", "receipt": "runs/review/contacts.json",
              "recipient": "张娟玲", "required": ["朱镇", "时龙"]}
    names = ["朱镇", "时龙", "高深", "张娟玲"]
    aliases = {"朱正": "朱镇", "石龙": "时龙", "高升": "高深"}
    data = {"queries": [{"query": name, "has_more": False} for name in [*names, *aliases]],
            "users": [{"localized_name": name, "open_id": f"ou_{i}", "p2p_chat_id": f"oc_{i}",
                       "is_activated": True, "is_cross_tenant": False} for i, name in enumerate(names)]}
    people = contacts.resolve_people(data, names, aliases)
    contacts.atomic_write_json(contacts.receipt_path("desk", policy["receipt"]),
                               dict(profile="desk", source="contact +search-user", people=people, corrections=aliases))
    draft = {"kind": "procurement_full", "salutation": "娟玲", "directory": policy}
    body = "娟玲你好，我是产品部的朱镇。我已和时龙确认。"
    taste.check_message(body, draft, "张娟玲")
    for error in [body.replace("朱镇", "朱正"), body.replace("时龙", "石龙"), body + "请石龙补充。"]:
        with pytest.raises(ValueError):
            taste.check_message(error, draft, "张娟玲")
    with pytest.raises(ValueError):
        taste.check_message(body, draft, "其他人")
    review = dict(policy, recipient="高深")
    contacts.check_names(review, "高深", body, chat_id="oc_2", user_id="ou_2")
    for name, chat, uid in [("高升", "oc_2", "ou_2"), ("高深", "oc_3", "ou_2"), ("高深", "oc_2", "ou_3")]:
        with pytest.raises(ValueError):
            contacts.check_names(review, name, body, chat_id=chat, user_id=uid)
    ambiguous = dict(data, users=[*data["users"], dict(data["users"][0], open_id="ou_other")])
    with pytest.raises(ValueError, match="2 个"):
        contacts.resolve_people(ambiguous, names, aliases)
    assert contacts.resolve_people(ambiguous, names, aliases, {"朱镇": "ou_0"}) == people
