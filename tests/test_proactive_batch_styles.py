import json
import sys
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import proactive_business_contract as contract
import proactive_contacts as contacts
import proactive_dispatch as dispatch
import proactive_scanner as scanner
from proactive_mobile import pack
from proactive_styles import check_definition_card, check_definition_row, check_purchase_card


REFERENCE = ('<table><tr><td class="c2" id="feature-3-1-2"><span class="number">3.1.2</span> 外置 Type-C 收音</td>'
             '<td class="c1">正常</td><td class="c3">USB Type-C 外置麦克风<br>与内置音源同时采集<br>'
             '独立启用、静音<br>采集输出：双声道，48 kHz 采样率，16 bit 位深</td></tr></table>')


def test_definition_with_actual_reference_structure():
    candidate = REFERENCE.replace("feature-3-1-2", "candidate").replace("3.1.2", "3.1.3").replace("独立启用、静音", "独立启用")
    check_definition_row(REFERENCE, "feature-3-1-2", candidate, "candidate")
    for bad in (candidate.replace('class="c2"', 'class="c3"'), candidate.replace("3.1.3", ""),
                candidate.replace("独立启用", "独立启用<br>段外说明"), candidate.replace("正常", "")):
        with pytest.raises(ValueError):
            check_definition_row(REFERENCE, "feature-3-1-2", bad, "candidate")


def table(names, cells):
    keys = [f"v{i}" for i in range(len(names))]
    return dict(tag="table", columns=[dict(name=k, display_name=n) for k,n in zip(keys,names)],
                rows=[dict(zip(keys, cells))])


def test_one_tier_native_purchase_card_and_counterexamples():
    spec = table(["需求规格", "取值"], ["重量", "12 g"])
    finance = table(["预计年产量","零售价","售价∶成本","预估成本"], ["100 件","60 元","3.0","20 元"])
    card = lambda *elements: {"schema":"2.0", "body":{"elements":list(elements)}}
    check_purchase_card(card(spec, finance))
    for bad in (card(finance), card(finance, spec), card(spec, dict(tag="markdown", content="|量|价|")),
                card(table(["需求规格","取值"],["配件清单","电池"]), finance),
                card(spec, table(["预计年产量","零售价","预估成本","售价成本比"], ["100 件","60 元","15–20 元","3.0"])),
                card(spec, table(["预计年产量","零售价","预估成本","售价成本比"], ["100 件","60","20 元","3.0"])),
                card(spec, table(["预计年产量","零售价","预估成本","售价成本比"], ["100 件","60 元","20 元","3.01∶1"])),
                card(spec, table(["预计年产量","零售价","预估成本","备注"], ["100 件","60 元","20 元","已核"]))):
        with pytest.raises(ValueError):
            check_purchase_card(bad)


def test_native_card_against_definition_reference():
    native = table(["功能点","状态","定义"], ["3.1.4 外置音源","正常","独立启用\n双声道采集"])
    card = {"schema":"2.0", "body":{"elements":[native]}}
    check_definition_card(REFERENCE, "feature-3-1-2", card, "3.1.4")
    with pytest.raises(ValueError, match="唯一"):
        check_definition_card(REFERENCE, "feature-3-1-2", card, "3.1.44")
    native["columns"].reverse()
    with pytest.raises(ValueError, match="三列"):
        check_definition_card(REFERENCE, "feature-3-1-2", card, "3.1.4")


def test_purchase_matrix_takes_its_title_from_the_card():
    title = dict(tag="markdown", content="**简要规格**")
    spec = table(["项目","型号甲","型号乙"],["展开高度","5 m","7 m"])
    finance = table(["预计年产量","零售价","预估成本","售价成本比"],["100 套","60 元","20 元","3.0"])
    accessory = table(["配件"],["收纳包"])
    def check(*elements):
        check_purchase_card({"schema":"2.0","body":{"elements":list(elements)}})
    check(title,spec,finance,accessory)
    for bad in ((title,finance,accessory), (finance,title,spec,accessory),
                (dict(tag="markdown",content="供应商进展"),spec,finance),
                (title,dict(tag="markdown",content="其他资料"),spec,finance)):
        with pytest.raises(ValueError):
            check(*bad)
    spec["rows"].append(dict(v0="收纳包",v1="1 个",v2="1 个"))
    with pytest.raises(ValueError,match="配件"):
        check(title,spec,finance,accessory)


def test_batch_checks_original_receipts_before_render_and_rechecks_for_pack(tmp_path, monkeypatch):
    monkeypatch.setattr(contacts, "PRIVATE", tmp_path / "proactive")
    monkeypatch.setattr(dispatch, "STATE", tmp_path)
    root = contacts.PRIVATE / "sample"
    directory = root / "runs" / "order"
    directory.mkdir(parents=True)
    assignments = [dict(id=f"task{i}", request_mid=f"om_{i}", peer=f"agent-{i}") for i in (1,2)]
    (directory/"followup.json").write_text(json.dumps(assignments), encoding="utf-8")
    ledger = {r["id"]:dict(r, closed=True, acceptance_receipt="ok"+r["id"], preview="preview"+r["id"])
              for r in assignments}
    def save():
        (root/"followup.json").write_text(json.dumps({"tasks":ledger}), encoding="utf-8")
    plan = dict(dispatch_bot="sample", date="2026-11-27", owner="负责人", previous=[],
                items=[dict(id=r["id"], agent=r["peer"], name="需求规格", expected="规格结论") for r in assignments],
                receipts={r["id"]:dict(agent=r["peer"], source="ok"+r["id"],
                          results=[dict(type="status",text="已核对原稿")]) for r in assignments},
                publication_batch={"register":"runs/order/followup.json"})
    def render():
        return scanner.render_html({"owner_name":"负责人"}, {"business_round":plan, "business_rows":[]})
    ledger["task2"]["closed"] = False
    save()
    with pytest.raises(ValueError, match="task2"):
        render()
    plan["publication_batch"]["deferred"] = {"task2":"作者正在完成长测，收到同版预览后补交。"}
    html = render()
    assert BeautifulSoup(html, "html.parser").select_one("#business[data-publication-batch]")
    with pytest.raises(ValueError, match="批次登记"):
        contract.validate_html(html)
    ledger["task2"]["closed"] = True
    save()
    with pytest.raises(ValueError, match="纳入本批"):
        render()
    del plan["publication_batch"]["deferred"]
    html = render()
    contract.validate_html(html, plan)
    source = tmp_path / "board.html"
    source.write_text(html, encoding="utf-8")
    output = tmp_path / "mobile"
    assert pack(source, output, round_plan=plan)["version"]
    incomplete = BeautifulSoup(html, "html.parser")
    incomplete.select_one("#business-task2 .outcomes").clear()
    with pytest.raises(ValueError, match="成果行"):
        contract.validate_html(incomplete, plan)
    ledger["task1"]["preview"] = ""
    save()
    with pytest.raises(ValueError, match="task1"):
        pack(source, tmp_path / "incomplete", round_plan=plan)
    ledger["task1"]["request_mid"] = "om_Different"
    save()
    with pytest.raises(ValueError, match="原消息"):
        render()
