import json
import sys
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import proactive_outcomes
import proactive_row_signoff as gate
from proactive_business import render
from proactive_lint import validate_file
from proactive_mobile import pack


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")


def test_draft_navigation_requires_each_saved_draft_from_both_published_entries(tmp_path, monkeypatch):
    import feishu_bridge
    import proactive_draft_navigation as navigation
    root = tmp_path / "board"
    monkeypatch.setattr(gate, "PRIVATE", tmp_path)
    monkeypatch.setattr(feishu_bridge, "load_owner_record", lambda author: {"open_id": "test-owner"})
    writer = "expense-author"
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", writer)
    local = tmp_path / "board.html"
    site = "https://tenant.feishuapp.com/app/private"
    items = [dict(id=key, name=key, agent=writer, expected="保存的草稿") for key in ("travel", "games")]
    plan = dict(dispatch_bot=root.name, workbench_url=site, show_both_entries=True, previous=[],
                workbench_local_file=local.name, items=items, date="2025-01-01", owner="负责人",
                outcomes=[dict(id=i["id"], parent=i["id"], name=i["name"], expected=i["expected"],
                               kind="approval", empty=True) for i in items])
    stamp = "2025-01-01T09:00:00+08:00"
    def render_plan(data):
        return render("负责人", datetime.fromisoformat(stamp), [dict(i, results=[]) for i in items],
                      "", "", site, data)

    local.write_text(render_plan(plan), encoding="utf8")
    base = pack(local, root/"mobile", archive_paths=True, round_plan=plan)["version"]
    base_hash = gate.digest((root/"mobile"/(base+".receipt.json")).read_bytes())
    save(root/"online-target.json", dict(bot=root.name, app_id="expense-test", official_url=site,
        accepted_release="100", private_evidence_relative_to_link16=str(tmp_path/"evidence"),
        last_accepted_workbench=dict(release_id="100", mobile_version=base, receipt_sha256=base_hash)))
    plan_file = root/"plan.json"
    save(plan_file, plan)
    href = ("https://applink.feishu.cn/client/mini_program/open?appId=cli_9cb844403dbb9108"
            "&mode=appCenter&path=pc%2Fpages%2Fcreate-form%2Findex%3Fid%3D7572909218064695297")
    drafts = [dict(name="同名草稿", saved_at="2025-01-01T08:0%d:00+08:00" % i) for i in range(3)]
    for old, selection in zip(plan["outcomes"], [drafts[:1], drafts[1:]]):
        new = dict(old, href=href, label=navigation.LABEL, approval_open=dict(kind=navigation.KIND,
                   definition=navigation.EXPENSE_DEFINITION, drafts=selection))
        del new["empty"]
        gate.write_row(plan_file, dict(before=old, after=new), render_plan)
    updated = gate.read(plan_file)
    local.write_text(render_plan(updated), encoding="utf8")
    version = pack(local, root/"mobile", archive_paths=True, round_plan=updated)["version"]
    page = root/"mobile"/version/"index.html"
    for entry in (local, page):
        validate_file(entry, plan_file)
        dom = BeautifulSoup(entry.read_bytes(), "html.parser")
        entries = dom.select("#business-games .draft-locators > li")
        assert [e.get_text() for e in entries] == [navigation.caption(d) for d in drafts[1:]]
        entries[1].string = entries[0].get_text()
        with pytest.raises(ValueError, match="保存时间"):
            proactive_outcomes.validate(dom, updated)
    live = page.read_bytes().replace(b"<head>", b'<head><base href="/app/private/">', 1)
    save(tmp_path/"evidence/private-live-101-all-files.json", dict(app_id="expense-test", url=site,
         release_id="101", version=version, html=dict(status=200, sha256=gate.digest(live))))
    board = gate.Board(updated)
    with pytest.raises(ValueError, match="双端实点"):
        board.released("101", version, sign="games")
    for spec in updated["outcomes"]:
        row = spec["id"]
        proof = dict(release="101", version=version, row=row, observations=[])
        for side, entry in [("local", str(local)), ("online", site)]:
            proof["observations"].append(dict(side=side, entry=entry, href=href, viewer="test-owner",
                definition=navigation.EXPENSE_DEFINITION, drafts=deepcopy(spec["approval_open"]["drafts"]),
                steps=["row_click", "expense_form", "draft_box_click", "draft_box"],
                clicked_at=stamp, observed_at=stamp, writes=[]))
        path = root/"runs/draft-navigation/101"/(row+".json")
        if row == "games":
            for change in [dict(side="local"), dict(entry="https://other.example"), dict(viewer="other"),
                           dict(steps=["row_click"]), dict(writes=["submit"]), dict(drafts=drafts[:1]),
                           dict(clicked_at="2024-01-01T00:00:00Z")]:
                invalid = deepcopy(proof)
                invalid["observations"][1].update(change)
                save(path, invalid)
                with pytest.raises(ValueError):
                    board.released("101", version, sign=row)
            save(path, dict(proof, release="100"))
            with pytest.raises(ValueError):
                board.released("101", version, sign=row)
        save(path, proof)
        board.released("101", version, sign=row)
    assert board.released("101", version) == ["travel", "games"]
    proof["observations"][1]["observed_at"] = "2025-01-01T10:00:00+08:00"
    save(path, proof)
    with pytest.raises(ValueError, match="双端签回"):
        board.released("101", version)


def test_changed_rows_require_their_own_writer_and_both_release_readbacks(tmp_path, monkeypatch):
    root = tmp_path / "tb26-baseball"
    monkeypatch.setattr(gate, "PRIVATE", tmp_path)
    monkeypatch.setattr(proactive_outcomes, "PRIVATE_ROUNDS", tmp_path)
    buyer, clerk = "tb26-baseball-7", "tb26-baseball-8"
    url = "https://tenant.feishuapp.com/app/app_test"
    local = tmp_path / "board.html"
    relative = "approval.json"
    plan_file = root / "morning-business.json"
    items = [dict(id="purchase", agent=buyer, name="采购", expected="采购规格"),
             dict(id="claim", agent=clerk, name="报销", expected="报销单")]
    href = "https://applink.feishu.cn/TestDetail"
    outcomes = [dict(id="purchase", parent="purchase", kind="file", name="采购", expected="采购规格",
                     label="原规格", href="https://example.org/old"),
                dict(id="claim", parent="claim", kind="approval", name="报销", expected="报销单", empty=True)]
    plan = dict(date="2026-11-28", owner="负责人", dispatch_bot=root.name, workbench_url=url,
                workbench_local_file=local.name, show_both_entries=True, previous=[], items=items,
                outcomes=outcomes, approval_receipts={})
    def render_plan(data):
        source = [dict(x, results=[]) for x in items]
        return render("负责人", datetime.now(timezone.utc), source, "", "", url, data)

    def package(data):
        local.write_text(render_plan(data), encoding="utf8")
        return pack(local, root/"mobile", archive_paths=True, round_plan=data)

    base = package(plan)
    version = base["version"]
    reference = root / "mobile" / (version + ".receipt.json")
    bind = dict(bot=root.name, app_id="app_test", official_url=url, accepted_release="100",
                private_evidence_relative_to_link16=str(tmp_path/"evidence"),
                last_accepted_workbench=dict(release_id="100", mobile_version=version,
                                             receipt_sha256=gate.digest(reference.read_bytes())))
    save(root/"online-target.json", bind)
    save(plan_file, plan)
    validate_file(local, plan_file)
    change = dict(before=outcomes[0], after=dict(outcomes[0], href="https://example.org/new"))
    for wrong in (root.name, clerk):
        monkeypatch.setenv("FEISHU_BRIDGE_SESSION", wrong)
        with pytest.raises(ValueError, match="业务作者"):
            gate.write_row(plan_file, change, render_plan)
    assert gate.read(plan_file) == plan
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", buyer)
    gate.write_row(plan_file, change, render_plan)
    gate.write_row(plan_file, change, render_plan)
    with pytest.raises(ValueError, match="读取后"):
        gate.write_row(plan_file, dict(change, after=dict(outcomes[0], href="https://example.org/other")), render_plan)

    target = dict(object_id="321", viewer="用户", business="报销", platform="desktop", href=href,
                  intent="view_instance", serial="2026-123", status="完成")
    trip = dict(origin="workbench", href=href, platform="desktop", row="#business-claim", previous_object_id=None,
                steps=["row_click"], writes=[], clicked_at="2026-11-28T09:00:00+08:00")
    landing = dict(native=True, rendered=True, object_id="321", viewer="用户", business="报销", page="instance_detail",
                   serial=target["serial"], status=target["status"], observed_at="2026-11-28T09:00:01+08:00")
    proof = dict(delivery=dict(expected=target, journey=trip, landing=landing))
    claim = dict(outcomes[1], href=href, approval_id="321", label="报销单")
    del claim["empty"]
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", clerk)
    for destination in ("list", "blank_form", "instance_detail"):
        landing["page"] = destination
        save(root/"runs"/relative, proof)
        claim["approval_open"] = dict(kind="instance", object_id="321", href=href, origin="workbench",
            intent="view_instance", action="view", business_clicks=1, client_prompt=False, owner_match=True,
            fields_match=True, verified_at=landing["observed_at"], receipt_sha256=gate.digest((root/"runs"/relative).read_bytes()))
        edit = dict(before=outcomes[1], after=claim, approval_receipt=relative)
        if destination == "instance_detail":
            gate.write_row(plan_file, edit, render_plan)
        else:
            with pytest.raises((ValueError, AssertionError)):
                gate.write_row(plan_file, edit, render_plan)
            assert gate.read(plan_file)["outcomes"][1]["empty"]
    updated = gate.read(plan_file)
    candidate = package(updated)
    current_version = candidate["version"]
    mobile = root/"mobile"/current_version/"index.html"
    validate_file(local, plan_file)
    validate_file(mobile, plan_file)
    substituted = deepcopy(updated)
    substituted["outcomes"][0]["href"] += "/substitute"
    save(plan_file, substituted)
    other = tmp_path/"other.html"
    other.write_text(render_plan(substituted), encoding="utf8")
    with pytest.raises(ValueError, match="原稿签回"):
        validate_file(other, plan_file)
    save(plan_file, updated)

    board = gate.Board(updated)
    # Advancing a different row on the board does not invalidate this author's unchanged draft.
    purchase_change = board.changes(BeautifulSoup(local.read_bytes(), "html.parser"), only="purchase")
    purchase_change["purchase"]["base"] = "unrelated-release"
    board.receipts(purchase_change, "原稿")
    deployed = mobile.read_bytes().replace(b"<head>", b'<head><base href="/app/app_test/">', 1)
    live = dict(app_id="app_test", url=url, version=current_version, release_id="101",
                html={"status":200, "sha256":gate.digest(deployed)})
    evidence = tmp_path/"evidence/private-live-101-all-files.json"
    with pytest.raises(FileNotFoundError):
        board.released("101", current_version)
    save(evidence, dict(live, version=version))
    with pytest.raises(ValueError, match="线上|在线"):
        board.released("101", current_version)
    save(evidence, live)
    current = local.read_bytes()
    local.write_bytes(current+b" ")
    with pytest.raises(ValueError, match="本地原工作台"):
        board.released("101", current_version)
    local.write_bytes(current)
    for actor, key in [(buyer,"purchase"), (clerk,"claim")]:
        monkeypatch.setenv("FEISHU_BRIDGE_SESSION", actor)
        with pytest.raises(ValueError, match="双端签回"):
            board.released("101", current_version)
        with pytest.raises(ValueError, match="登记作者"):
            board.released("101", current_version, sign="claim" if key=="purchase" else "purchase")
        board.released("101", current_version, sign=key)
    assert board.released("101", current_version) == ["purchase", "claim"]


def _make_lifecycle_board(tmp_path, monkeypatch):
    from proactive_scanner import _project_timeline
    root = tmp_path / "tb26-baseball"
    monkeypatch.setattr(gate, "PRIVATE", tmp_path)
    monkeypatch.setattr(proactive_outcomes, "PRIVATE_ROUNDS", tmp_path)
    url = "https://tenant.feishuapp.com/app/app_lifecycle"
    local = tmp_path / "board.html"
    plan_file = root / "morning-business.json"
    items = [
        dict(id="tripod", agent="tb26-baseball-7", name="三脚架采购", expected="张娟玲签收确认"),
        dict(id="grip", agent="tx26-3d-model-2", name="苏永林", expected="握持与支脚三版动图"),
        dict(id="bag", agent="tx26-3d-model", name="高尔夫收纳包", expected="底盘规格图"),
    ]
    outcomes = [
        dict(id="tripod", parent="tripod", kind="file", name="三脚架采购 · 张娟玲", expected="张娟玲签收确认",
             label="三脚架原稿", href="https://example.org/tripod"),
        dict(id="grip", parent="grip", kind="message", name="苏永林", expected="握持与支脚三版动图",
             label="发给永林哥原消息", href="https://applink.feishu.cn/client/chat/open?openChatId=oc_71042c8570c9fce01d6e55407fd18b5d&position=131"),
        dict(id="bag", parent="bag", kind="file", name="高尔夫收纳包", expected="底盘规格图",
             label="底盘原图", href="https://example.org/bag"),
        dict(id="rolling-base-window", parent="bag", kind="file", name="托板周边开窗", expected="底盘剖面原图",
             label="底盘剖面原图", href="https://example.org/window"),
    ]
    plan = dict(
        date="2026-11-30", owner="朱镇", dispatch_bot=root.name, workbench_url=url,
        workbench_local_file=local.name, show_both_entries=True, previous=[], items=items,
        outcomes=outcomes, approval_receipts={},
    )
    base_timeline = {
        "months": ["2026-11"],
        "tracks": ["TC101S · 三脚架", "TC101S · 外观 ID", "TC101S · 收纳包"],
        "nodes": [],
    }

    def render_plan(data, *, include_closed_timeline=True):
        source = [dict(x, results=[]) for x in items]
        tl = _project_timeline(
            base_timeline, {}, [], tmp_path, daily=True,
            closed_outcomes=data.get("closed_outcomes") if include_closed_timeline else None,
        )
        return render("朱镇", datetime.fromisoformat("2026-11-30T14:30:00+08:00"), source, "", tl, url, data)

    def package(data):
        local.write_text(render_plan(data), encoding="utf8")
        return pack(local, root / "mobile", archive_paths=True, round_plan=data)

    base = package(plan)
    version = base["version"]
    reference = root / "mobile" / (version + ".receipt.json")
    save(root / "online-target.json", dict(
        bot=root.name, app_id="app_lifecycle", official_url=url, accepted_release="200",
        private_evidence_relative_to_link16=str(tmp_path / "evidence"),
        last_accepted_workbench=dict(release_id="200", mobile_version=version,
                                     receipt_sha256=gate.digest(reference.read_bytes())),
    ))
    save(plan_file, plan)
    return root, url, local, plan_file, plan, render_plan, package


def test_close_row_leaves_business_and_lands_in_timeline(tmp_path, monkeypatch):
    root, url, local, plan_file, plan, render_plan, package = _make_lifecycle_board(tmp_path, monkeypatch)
    close_req = {
        "id": "tripod",
        "deliverable": "三脚架采购最终版已发给张娟玲并确认单价",
        "counterparty": "张娟玲",
        "timeline_node": {
            "id": "close-tripod-1130",
            "track": "TC101S · 三脚架",
            "date": "2026-11-30",
            "kind": "meeting",
            "title": "三脚架采购闭环确认",
            "background": "三脚架采购卡报价与规格对齐",
            "question": "张娟玲是否收悉三脚架采购单并确认单价",
            "respondent": "张娟玲",
            "result": "三脚架采购最终版已发给张娟玲并确认单价",
            "source": "https://example.org/tripod-closed",
        },
    }
    # Author isolation: 0-seat and wrong author cannot close tripod
    for wrong in ("tb26-baseball", "tx26-3d-model-2"):
        monkeypatch.setenv("FEISHU_BRIDGE_SESSION", wrong)
        with pytest.raises(ValueError, match="只有原行登记作者可闭环"):
            gate.close_row(plan_file, close_req, render_plan)
    assert gate.read(plan_file) == plan

    # Original author closes tripod (meeting kind)
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tb26-baseball-7")
    entry = gate.close_row(plan_file, close_req, render_plan)
    assert entry["id"] == "tripod"

    # Also test kind="file" close by TX26 author (mixed-case bridge session matches lowercase board agent)
    grip_close = {
        "id": "grip",
        "deliverable": "握持与支脚三版动图已交付并归档终版",
        "counterparty": "苏永林",
        "timeline_node": {
            "id": "close-grip-1130",
            "track": "TC101S · 外观 ID",
            "date": "2026-11-30",
            "kind": "file",
            "title": "握持与支脚三版动图闭环",
            "edition": "闭环终版",
            "source": "https://applink.feishu.cn/client/chat/open?openChatId=oc_71042c8570c9fce01d6e55407fd18b5d&position=131",
        },
    }
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tx26-3D-model-2")
    gate.close_row(plan_file, grip_close, render_plan)

    updated = gate.read(plan_file)
    assert [o["id"] for o in updated["outcomes"]] == ["bag", "rolling-base-window"]
    assert [c["id"] for c in updated["closed_outcomes"]] == ["tripod", "grip"]

    built = package(updated)
    ver = built["version"]
    mobile_html = root / "mobile" / ver / "index.html"
    validate_file(local, plan_file)
    validate_file(mobile_html, plan_file)

    dom = BeautifulSoup(mobile_html.read_bytes(), "html.parser")
    assert {tr["data-business-id"] for tr in dom.select("#business tr[data-business-id]")} == {"bag", "rolling-base-window"}
    assert dom.select_one('#closed .track-row[data-track="TC101S · 三脚架"] .timeline-node[data-record-id="close-tripod-1130"][data-closed-business-id="tripod"]')
    grip_node = dom.select_one('#closed .track-row[data-track="TC101S · 外观 ID"] .timeline-node[data-record-id="close-grip-1130"][data-closed-business-id="grip"]')
    assert grip_node is not None and "苏永林" in grip_node.get_text() and "握持与支脚三版动图已交付并归档终版" in grip_node.get_text()

    # Release verification & dual-entry signoff on closed rows
    deployed = mobile_html.read_bytes().replace(b"<head>", b'<head><base href="/app/app_lifecycle/">', 1)
    save(tmp_path / "evidence/private-live-201-all-files.json", dict(
        app_id="app_lifecycle", url=url, release_id="201", version=ver,
        html={"status": 200, "sha256": gate.digest(deployed)},
    ))
    board = gate.Board(updated)
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tb26-baseball")
    with pytest.raises(ValueError, match="登记作者"):
        board.released("201", ver, sign="tripod")
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tb26-baseball-7")
    board.released("201", ver, sign="tripod")
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tx26-3D-model-2")
    board.released("201", ver, sign="grip")
    assert sorted(board.released("201", ver)) == ["grip", "tripod"]


def test_close_negative_lint_blocks_residue_or_missing_timeline_node(tmp_path, monkeypatch):
    root, url, local, plan_file, plan, render_plan, _ = _make_lifecycle_board(tmp_path, monkeypatch)
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tb26-baseball-7")
    close_req = {
        "id": "tripod",
        "deliverable": "三脚架采购最终版已确认",
        "counterparty": "张娟玲",
        "timeline_node": {
            "id": "close-tripod-1130",
            "track": "TC101S · 三脚架",
            "date": "2026-11-30",
            "kind": "file",
            "title": "三脚架采购闭环",
            "edition": "终版",
            "source": "https://example.org/tripod-closed",
        },
    }
    # 1. Missing timeline node in rendered HTML -> close_row must hard-fail and leave plan untouched
    with pytest.raises(ValueError, match="未在项目时间线对应轨落位节点"):
        gate.close_row(plan_file, close_req, lambda p: render_plan(p, include_closed_timeline=False))
    assert gate.read(plan_file) == plan

    # Perform valid close first so we can mutate DOM/plan for all negative checks
    gate.close_row(plan_file, close_req, render_plan)
    closed_plan = gate.read(plan_file)
    good_html = render_plan(closed_plan)

    # 2. Closed row STILL present in plan["outcomes"] -> hard fail
    stale_plan = deepcopy(closed_plan)
    stale_plan["outcomes"].append(plan["outcomes"][0])
    with pytest.raises(ValueError, match="已闭环业务必须从业务栏彻底移除"):
        proactive_outcomes.validate_lifecycle(BeautifulSoup(good_html, "html.parser"), stale_plan)

    # 3. Closed row STILL present in DOM #business -> hard fail
    dom_residue = BeautifulSoup(good_html, "html.parser")
    fake_tr = dom_residue.new_tag("tr", attrs={"data-business-id": "tripod"})
    dom_residue.select_one("#business tbody").append(fake_tr)
    with pytest.raises(ValueError, match="已闭环业务必须从业务栏彻底移除"):
        proactive_outcomes.validate_lifecycle(dom_residue, closed_plan)

    # 4. Closed timeline node missing deliverable text -> hard fail
    dom_no_deliv = BeautifulSoup(good_html, "html.parser")
    for dd in dom_no_deliv.select('#closed [data-record-id="close-tripod-1130"] dd'):
        if "三脚架采购最终版已确认" in dd.get_text():
            dd.string = "其他文字"
    with pytest.raises(ValueError, match="缺少完成交付物"):
        proactive_outcomes.validate_lifecycle(dom_no_deliv, closed_plan)

    # 5. Closed timeline node missing counterparty -> hard fail
    dom_no_person = BeautifulSoup(good_html, "html.parser")
    for dd in dom_no_person.select('#closed [data-record-id="close-tripod-1130"] dd'):
        if "张娟玲" in dd.get_text():
            dd.string = "未知"
    with pytest.raises(ValueError, match="缺少对齐对象"):
        proactive_outcomes.validate_lifecycle(dom_no_person, closed_plan)

    # 6. Closed timeline node placed on wrong track -> hard fail
    dom_wrong_track = BeautifulSoup(good_html, "html.parser")
    node = dom_wrong_track.select_one('#closed [data-record-id="close-tripod-1130"]')
    node.extract()
    dom_wrong_track.select_one('#closed .track-row[data-track="TC101S · 收纳包"]').append(node)
    with pytest.raises(ValueError, match="未在项目时间线对应轨落位节点"):
        proactive_outcomes.validate_lifecycle(dom_wrong_track, closed_plan)

    # 7. Unaccounted silent deletion (no closed_outcomes / dropped_outcomes) -> hard fail
    silent_plan = deepcopy(plan)
    silent_plan["outcomes"] = [o for o in silent_plan["outcomes"] if o["id"] != "rolling-base-window"]
    silent_html = render_plan(silent_plan)
    with pytest.raises(ValueError, match="业务更新缺少原工作台已有的行"):
        gate.Board(silent_plan).changes(BeautifulSoup(silent_html, "html.parser"))


def test_drop_row_requires_owner_directive_and_forbids_business_and_timeline(tmp_path, monkeypatch):
    root, url, local, plan_file, plan, render_plan, package = _make_lifecycle_board(tmp_path, monkeypatch)
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tb26-link16")

    # Negative 1: missing or invalid owner_directive_mid -> hard fail
    with pytest.raises(ValueError, match="主人明确指令原消息编号"):
        gate.drop_row(plan_file, {"id": "rolling-base-window", "owner_directive_mid": "bad-mid", "reason": "误建"}, render_plan)

    # Negative 2: verifier rejects non-owner message -> hard fail
    def reject_non_owner(bot, mid):
        raise PermissionError("作废指令原消息发送者与本工作台登记主人不符")
    with pytest.raises(PermissionError, match="登记主人不符"):
        gate.drop_row(
            plan_file,
            {"id": "rolling-base-window", "owner_directive_mid": "om_x100b7fe563167ca8dfc63a5ff2162f5", "reason": "直接去掉"},
            render_plan,
            verify_owner_message=reject_non_owner,
        )
    assert gate.read(plan_file) == plan

    # Positive: valid owner directive drops #24 rolling-base-window cleanly
    dropped = gate.drop_row(
        plan_file,
        {
            "id": "rolling-base-window",
            "owner_directive_mid": "om_x100b7fe563167ca8dfc63a5ff2162f5",
            "reason": "主人要求直接去掉，不计闭环或完结",
        },
        render_plan,
        verify_owner_message=lambda bot, mid: {"ok": True},
    )
    assert dropped["id"] == "rolling-base-window"
    updated = gate.read(plan_file)
    assert "rolling-base-window" not in [o["id"] for o in updated["outcomes"]]
    assert [d["id"] for d in updated["dropped_outcomes"]] == ["rolling-base-window"]

    built = package(updated)
    ver = built["version"]
    mobile_html = root / "mobile" / ver / "index.html"
    validate_file(local, plan_file)
    validate_file(mobile_html, plan_file)

    # Negative 3: dropped row mistakenly injected into #closed timeline -> hard fail
    dom_with_tl = BeautifulSoup(mobile_html.read_bytes(), "html.parser")
    fake_node = dom_with_tl.new_tag("article", attrs={"class": "timeline-node", "data-record-id": "rolling-base-window"})
    dom_with_tl.select_one("#closed").append(fake_node)
    with pytest.raises(ValueError, match="作废剔除项不得写入项目时间线"):
        proactive_outcomes.validate_lifecycle(dom_with_tl, updated)

    # Release dual-entry check passes for dropped row (actor or board host confirms)
    deployed = mobile_html.read_bytes().replace(b"<head>", b'<head><base href="/app/app_lifecycle/">', 1)
    save(tmp_path / "evidence/private-live-202-all-files.json", dict(
        app_id="app_lifecycle", url=url, release_id="202", version=ver,
        html={"status": 200, "sha256": gate.digest(deployed)},
    ))
    board = gate.Board(updated)
    board.released("202", ver, sign="rolling-base-window")
    assert board.released("202", ver) == ["rolling-base-window"]
