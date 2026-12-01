"""Unit tests for online-first cross-machine author sync (proactive_workbench_sync.py)."""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sys

from bs4 import BeautifulSoup
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import proactive_outcomes
import proactive_row_signoff as gate
import proactive_workbench_sync as sync
from proactive_business import render
from proactive_lint import validate_file
from proactive_mobile import pack
from proactive_scanner import _project_timeline


def _save(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _setup_board(tmp_path, monkeypatch):
    root = tmp_path / "tb26-baseball"
    monkeypatch.setattr(gate, "PRIVATE", tmp_path)
    monkeypatch.setattr(proactive_outcomes, "PRIVATE_ROUNDS", tmp_path)
    url = "https://n8r2cr07gk.feishuapp.com/app/app_17jp5a69h73"
    local = tmp_path / "board.html"
    plan_file = root / "morning-business.json"
    items = [
        dict(id="grip", agent="tx26-3d-model-2", name="苏永林", expected="握持与支脚三版动图"),
        dict(id="tripod", agent="tb26-baseball-7", name="三脚架采购", expected="张娟玲采购确认"),
    ]
    outcomes = [
        dict(id="grip", parent="grip", kind="message", name="苏永林", expected="握持与支脚三版动图",
             label="发给永林哥原消息", href="https://applink.feishu.cn/client/chat/open?openChatId=oc_71042c8570c9fce01d6e55407fd18b5d&position=131"),
        dict(id="tripod", parent="tripod", kind="file", name="三脚架采购", expected="张娟玲采购确认",
             label="三脚架原稿", href="https://example.org/tripod"),
    ]
    plan = dict(
        date="2026-11-30", owner="朱镇", dispatch_bot="tb26-baseball", workbench_url=url,
        workbench_local_file=local.name, show_both_entries=True, previous=[], items=items,
        outcomes=outcomes, approval_receipts={},
    )
    tl_cfg = {"months": ["2026-11"], "tracks": ["TC101S · 外观 ID", "TC101S · 三脚架"], "nodes": []}

    def render_plan(data):
        tl = _project_timeline(tl_cfg, {}, [], tmp_path, daily=True, closed_outcomes=data.get("closed_outcomes"))
        return render("朱镇", datetime.fromisoformat("2026-11-30T14:40:00+08:00"),
                      [dict(i, results=[]) for i in items], "", tl, url, data)

    def package(data):
        local.write_text(render_plan(data), encoding="utf-8")
        return pack(local, root / "mobile", archive_paths=True, round_plan=data)

    base = package(plan)
    ver = base["version"]
    ref = root / "mobile" / (ver + ".receipt.json")
    _save(root / "online-target.json", dict(
        bot="tb26-baseball", app_id="app_17jp5a69h73", official_url=url, accepted_release="300",
        private_evidence_relative_to_link16=str(tmp_path / "evidence"),
        last_accepted_workbench=dict(release_id="300", mobile_version=ver,
                                     receipt_sha256=gate.digest(ref.read_bytes())),
    ))
    _save(plan_file, plan)
    return root, url, local, plan_file, plan, render_plan, package


def test_cross_machine_tx26_close_and_online_confirm_without_git(tmp_path, monkeypatch):
    root, url, local, plan_file, plan, render_plan, package = _setup_board(tmp_path, monkeypatch)
    app_map = {
        "tx26-3d-model-2": "cli_aa77f466b3b8dcf0",
        "tb26-baseball-7": "cli_aa4483b459789cf2",
        "tb26-baseball": "cli_aa07d05cbc399cfd",
    }

    def resolve_app(board_bot, author):
        key = gate.normalize_agent(author)
        if key not in app_map:
            raise PermissionError("unknown author")
        return app_map[key]

    # Step 1: On TX26, tx26-3D-model-2 creates & sends a close envelope (zero git sync!)
    close_payload = {
        "deliverable": "三版动图已发苏永林并获确认",
        "counterparty": "苏永林",
        "timeline_node": {
            "id": "close-grip-1130",
            "track": "TC101S · 外观 ID",
            "date": "2026-11-30",
            "kind": "meeting",
            "title": "苏永林握持与支脚三版动图闭环",
            "background": "握持面、桌面防撞与支脚收纳三项动图对齐",
            "question": "苏永林是否确认收到修订三版动图",
            "respondent": "苏永林",
            "result": "三版动图已发苏永林并获确认",
            "source": "https://applink.feishu.cn/client/chat/open?openChatId=oc_71042c8570c9fce01d6e55407fd18b5d&position=131",
        },
    }
    env = sync.build_envelope(
        "close", board_bot="tb26-baseball", board_url=url,
        row="grip", author="tx26-3D-model-2", payload=close_payload,
    )
    dispatched_text = []
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tx26-3D-model-2")

    def fake_runner(cmd):
        dispatched_text.append(cmd[cmd.index("--text") + 1])
        return {"ok": True, "message_id": "om_remoteclose001"}

    sent = sync.send_remote_envelope(env, runner=fake_runner)
    assert sent["ok"] is True and sent["message_id"] == "om_remoteclose001"

    # Step 2: On TB26 host, tb26-baseball verifies Feishu server message & applies atomically
    monkeypatch.setenv("FEISHU_BRIDGE_SESSION", "tb26-baseball")

    def read_close_msg(bot, mid):
        assert mid == "om_remoteclose001"
        return {
            "message_id": mid, "deleted": False, "msg_type": "text",
            "content": dispatched_text[0],
            "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tx26-3d-model-2"]},
            "mentions": [{"id": app_map["tb26-baseball"]}],
        }

    applied = sync.apply_remote_envelope(
        "tb26-baseball", "om_remoteclose001", plan_file, render_plan,
        read_msg=read_close_msg, resolve_app_id=resolve_app, check_mention=False,
    )
    assert applied["ok"] is True and applied["op"] == "close" and applied["row"] == "grip"
    # Idempotent replay of exact same mid succeeds
    replayed = sync.apply_remote_envelope(
        "tb26-baseball", "om_remoteclose001", plan_file, render_plan,
        read_msg=read_close_msg, resolve_app_id=resolve_app, check_mention=False,
    )
    assert replayed["payload_sha256"] == applied["payload_sha256"]

    # Step 3: TB26 builds mobile bundle + online release + refreshes local mirror
    updated = gate.read(plan_file)
    built = package(updated)
    ver = built["version"]
    mobile_html = root / "mobile" / ver / "index.html"
    validate_file(local, plan_file)
    validate_file(mobile_html, plan_file)

    # Online board parsing works purely from online HTML (no TB26 _state needed)
    parsed = gate.parse_online_board(mobile_html.read_bytes())
    assert list(parsed["rows"]) == ["tripod"]
    assert [c["id"] for c in parsed["closed_outcomes"]] == ["grip"]

    deployed = mobile_html.read_bytes().replace(b"<head>", b'<head><base href="/app/app_17jp5a69h73/">', 1)
    _save(tmp_path / "evidence/private-live-301-all-files.json", dict(
        app_id="app_17jp5a69h73", url=url, release_id="301", version=ver,
        html={"status": 200, "sha256": gate.digest(deployed)},
    ))

    # Step 4: TX26 confirms online release over Feishu envelope (no TB26 local disk access!)
    confirm_env = sync.build_envelope(
        "confirm", board_bot="tb26-baseball", board_url=url,
        row="grip", author="tx26-3D-model-2", payload={"release": "301", "version": ver},
    )
    confirm_msg = sync.format_envelope_message(confirm_env)
    sync.apply_remote_envelope(
        "tb26-baseball", "om_remoteconfirm001", plan_file, render_plan,
        read_msg=lambda bot, mid: {
            "message_id": mid, "deleted": False, "msg_type": "text",
            "content": confirm_msg,
            "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tx26-3d-model-2"]},
        },
        resolve_app_id=resolve_app,
        check_mention=False,
    )
    assert gate.Board(updated).released("301", ver) == ["grip"]

    # Online-only release verification works even if local desktop mirror is removed
    local.unlink()
    assert gate.Board(updated).released("301", ver, require_local=False) == ["grip"]


def test_cross_machine_negative_spoofing_tampering_and_zero_seat(tmp_path, monkeypatch):
    root, url, local, plan_file, plan, render_plan, _ = _setup_board(tmp_path, monkeypatch)
    app_map = {
        "tx26-3d-model-2": "cli_aa77f466b3b8dcf0",
        "tb26-baseball-7": "cli_aa4483b459789cf2",
        "tb26-baseball": "cli_aa07d05cbc399cfd",
    }
    resolve_app = lambda bot, author: app_map[gate.normalize_agent(author)]

    close_payload = {
        "deliverable": "三版动图已发苏永林并获确认",
        "counterparty": "苏永林",
        "timeline_node": {
            "id": "close-grip-1130",
            "track": "TC101S · 外观 ID",
            "date": "2026-11-30",
            "kind": "file",
            "title": "苏永林闭环",
            "edition": "终版",
            "source": "https://example.org/grip",
        },
    }

    # 1. 0-seat cannot build an author envelope
    with pytest.raises(ValueError, match="主号（0号位）不能作为业务作者"):
        sync.build_envelope("close", board_bot="tb26-baseball", board_url=url,
                            row="grip", author="tb26-baseball", payload=close_payload)

    valid_env = sync.build_envelope("close", board_bot="tb26-baseball", board_url=url,
                                    row="grip", author="tx26-3D-model-2", payload=close_payload)
    valid_text = sync.format_envelope_message(valid_env)

    # 2. Spoofed Feishu sender app_id (baseball-7 pretending to be tx26-3D-model-2) -> PermissionError
    with pytest.raises(PermissionError, match="远端签收发送方身份不符"):
        sync.apply_remote_envelope(
            "tb26-baseball", "om_forged001", plan_file, render_plan,
            read_msg=lambda bot, mid: {
                "message_id": mid, "deleted": False, "msg_type": "text", "content": valid_text,
                "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tb26-baseball-7"]},
            },
            resolve_app_id=resolve_app, check_mention=False,
        )

    # 3. Tampered payload inside envelope -> digest mismatch
    tampered_env = deepcopy(valid_env)
    tampered_env["payload"]["deliverable"] = "被篡改的交付物"
    tampered_text = f"{sync.BEGIN_MARKER}\n{json.dumps(tampered_env, ensure_ascii=False)}\n{sync.END_MARKER}"
    with pytest.raises(ValueError, match="指纹校验失败"):
        sync.extract_envelope(tampered_text)

    # 4. Authentic app_id of WRONG author (baseball-7 trying to close grip owned by tx26-3d-model-2) -> ValueError
    wrong_author_env = sync.build_envelope("close", board_bot="tb26-baseball", board_url=url,
                                           row="grip", author="tb26-baseball-7", payload=close_payload)
    wrong_author_text = sync.format_envelope_message(wrong_author_env)
    with pytest.raises(ValueError, match="远端签收凭据作者与原行作者不符"):
        sync.apply_remote_envelope(
            "tb26-baseball", "om_wrongauthor001", plan_file, render_plan,
            read_msg=lambda bot, mid: {
                "message_id": mid, "deleted": False, "msg_type": "text", "content": wrong_author_text,
                "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tb26-baseball-7"]},
            },
            resolve_app_id=resolve_app, check_mention=False,
        )

    # 5. Remote update positive (verifying TX26 can also update active rows without git)
    before = deepcopy(plan["outcomes"][0])
    after = dict(before, label="发给永林哥原消息（已核）")
    upd_env = sync.build_envelope("update", board_bot="tb26-baseball", board_url=url,
                                  row="grip", author="tx26-3D-model-2",
                                  payload={"before": before, "after": after})
    upd_text = sync.format_envelope_message(upd_env)
    applied = sync.apply_remote_envelope(
        "tb26-baseball", "om_remoteupd001", plan_file, render_plan,
        read_msg=lambda bot, mid: {
            "message_id": mid, "deleted": False, "msg_type": "text", "content": upd_text,
            "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tx26-3d-model-2"]},
        },
        resolve_app_id=resolve_app, check_mention=False,
    )
    assert applied["ok"] is True and applied["op"] == "update"
    assert gate.read(plan_file)["outcomes"][0]["label"] == "发给永林哥原消息（已核）"


def test_close_from_receipt_merges_existing_timeline_node_and_skips_second_round_signoff(tmp_path, monkeypatch):
    root, url, local, plan_file, plan, render_plan, package = _setup_board(tmp_path, monkeypatch)
    app_map = {"tx26-3d-model-2": "cli_aa77f466b3b8dcf0", "tb26-baseball-7": "cli_aa4483b459789cf2"}
    resolve_app = lambda bot, author: app_map[gate.normalize_agent(author)]

    # Render with a pre-existing timeline node sharing the same id="grip-wings-sent"
    base_tl = {
        "months": ["2026-11"],
        "tracks": ["TC101S · 外观 ID", "TC101S · 三脚架"],
        "nodes": [{
            "id": "grip-wings-sent", "track": "TC101S · 外观 ID", "date": "2026-11-25",
            "kind": "file", "title": "整翼握持下压", "edition": "旧版",
            "links": [{"label": "旧链", "url": "https://example.org/old"}],
        }],
    }

    def render_with_existing(data):
        tl = _project_timeline(base_tl, {}, [], tmp_path, daily=True, closed_outcomes=data.get("closed_outcomes"))
        return render("朱镇", datetime.fromisoformat("2026-11-30T14:55:00+08:00"),
                      [dict(i, results=[]) for i in plan["items"]], "", tl, url, data)

    close_req = {
        "id": "grip",
        "deliverable": "修订三版动图已送达并确认",
        "counterparty": "苏永林",
        "timeline_node": {
            "id": "grip-wings-sent", "track": "TC101S · 外观 ID", "date": "2026-11-25",
            "kind": "file", "title": "整翼握持下压", "edition": "闭环订正版",
            "links": [{"label": "pos 131", "url": "https://applink.feishu.cn/client/chat/open?openChatId=oc_71042c8570c9fce01d6e55407fd18b5d&position=131"}],
        },
    }

    # Negative: wrong sender app_id rejected
    with pytest.raises(PermissionError, match="发送方应用不符"):
        sync.close_from_receipt(
            "tb26-baseball", "om_wrongsender01", close_req, plan_file, render_with_existing,
            read_msg=lambda bot, mid: {
                "message_id": mid, "deleted": False, "msg_type": "text", "content": "closed",
                "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tb26-baseball-7"]},
            },
            resolve_app_id=resolve_app,
        )

    # Positive: authentic tx26-3D-model-2 receipt merges in place (no duplicate node!)
    entry = sync.close_from_receipt(
        "tb26-baseball", "om_realtx26msg01", close_req, plan_file, render_with_existing,
        read_msg=lambda bot, mid: {
            "message_id": mid, "deleted": False, "msg_type": "text", "content": "closed",
            "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tx26-3d-model-2"]},
        },
        resolve_app_id=resolve_app,
    )
    assert entry["id"] == "grip"
    updated = gate.read(plan_file)
    local.write_text(render_with_existing(updated), encoding="utf-8")
    built = pack(local, root / "mobile", archive_paths=True, round_plan=updated)
    ver = built["version"]
    mobile_html = root / "mobile" / ver / "index.html"
    dom = BeautifulSoup(mobile_html.read_bytes(), "html.parser")
    # Exactly 1 merged node (not 2 duplicates), with updated link & data-closed-business-id
    nodes = dom.select('#closed .timeline-node[data-record-id="grip-wings-sent"]')
    assert len(nodes) == 1
    assert nodes[0].get("data-closed-business-id") == "grip"
    assert "position=131" in str(nodes[0])

    # Single-pass release acceptance: Board.released() succeeds without a second post-release round-trip
    deployed = mobile_html.read_bytes().replace(b"<head>", b'<head><base href="/app/app_17jp5a69h73/">', 1)
    _save(tmp_path / "evidence/private-live-302-all-files.json", dict(
        app_id="app_17jp5a69h73", url=url, release_id="302", version=ver,
        html={"status": 200, "sha256": gate.digest(deployed)},
    ))
    assert gate.Board(updated).released("302", ver) == ["grip"]


def test_apply_remote_update_newly_registered_unpublished_row_and_inspect_pending(tmp_path, monkeypatch):
    root, url, local, plan_file, plan, render_plan, package = _setup_board(tmp_path, monkeypatch)
    app_map = {
        "tx26-3d-model-2": "cli_aa77f466b3b8dcf0",
        "tb26-baseball-7": "cli_aa4483b459789cf2",
        "tb26-baseball": "cli_aa07d05cbc399cfd",
    }
    resolve_app = lambda bot, author: app_map[gate.normalize_agent(author)]

    new_row_id = "nov30-dec-firmware-test-align"
    new_item = dict(
        id=new_row_id,
        agent="tx26-3d-model-2",
        name="TC101S 12月底最小验收表",
        expected="待原作者 tx26-3d-model-2 回填 12 月底最小验收表",
        dispatch_mid="om_dispatchnewrow01",
    )
    before_spec = dict(
        id=new_row_id,
        parent=new_row_id,
        kind="file",
        name="TC101S 12月底最小验收表",
        expected="待原作者 tx26-3d-model-2 回填 12 月底最小验收表",
        label="原飞书验收表",
        href="https://example.org/sheet-placeholder",
    )
    after_spec = dict(
        before_spec,
        label="TC101S 12月底最小验收表（终版）",
        href="https://example.org/tc101s-acceptance-final",
    )
    plan["items"].insert(0, new_item)
    plan["outcomes"].insert(0, before_spec)
    _save(plan_file, plan)

    import proactive_followup
    fake_state = tmp_path / "_state"
    monkeypatch.setattr(proactive_followup.dispatch, "STATE", fake_state)
    _save(fake_state / "proactive" / "tb26-baseball" / "followup.json", {
        "tasks": {
            new_row_id: {
                "id": new_row_id,
                "peer": "tx26-3d-model-2",
                "request_mid": "om_dispatchnewrow01",
                "closed": False,
            }
        }
    })

    def render_with_new_item(data):
        tl_cfg = {"months": ["2026-11"], "tracks": ["TC101S · 外观 ID", "TC101S · 三脚架"], "nodes": []}
        tl = _project_timeline(tl_cfg, {}, [], tmp_path, daily=True, closed_outcomes=data.get("closed_outcomes"))
        return render("朱镇", datetime.fromisoformat("2026-12-01T18:30:00+08:00"),
                      [dict(i, results=[]) for i in data["items"]], "", tl, url, data)

    inspected = sync.inspect_board(board_bot="tb26-baseball")
    assert new_row_id not in inspected["rows"]
    assert new_row_id in inspected["pending_rows"]
    assert inspected["pending_rows"][new_row_id]["author"] == "tx26-3d-model-2"
    assert inspected["pending_rows"][new_row_id]["published"] is False

    filtered = sync.inspect_board(board_bot="tb26-baseball", author="tx26-3D-model-2")
    assert list(filtered["pending_rows"]) == [new_row_id]

    wrong_env = sync.build_envelope(
        "update", board_bot="tb26-baseball", board_url=url,
        row=new_row_id, author="tb26-baseball-7",
        payload={"before": before_spec, "after": after_spec},
    )
    wrong_text = sync.format_envelope_message(wrong_env)
    with pytest.raises(ValueError, match="远端签收凭据作者与原行作者不符"):
        sync.apply_remote_envelope(
            "tb26-baseball", "om_wrongnewrow01", plan_file, render_with_new_item,
            read_msg=lambda bot, mid: {
                "message_id": mid, "deleted": False, "msg_type": "text", "content": wrong_text,
                "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tb26-baseball-7"]},
            },
            resolve_app_id=resolve_app, check_mention=False,
        )

    ghost_before = dict(before_spec, id="unregistered-ghost-row", parent="unregistered-ghost-row")
    ghost_after = dict(after_spec, id="unregistered-ghost-row", parent="unregistered-ghost-row")
    ghost_env = sync.build_envelope(
        "update", board_bot="tb26-baseball", board_url=url,
        row="unregistered-ghost-row", author="tx26-3D-model-2",
        payload={"before": ghost_before, "after": ghost_after},
    )
    ghost_text = sync.format_envelope_message(ghost_env)
    with pytest.raises(ValueError, match="只有原行的业务作者可回填"):
        sync.apply_remote_envelope(
            "tb26-baseball", "om_ghostnewrow01", plan_file, render_with_new_item,
            read_msg=lambda bot, mid: {
                "message_id": mid, "deleted": False, "msg_type": "text", "content": ghost_text,
                "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tx26-3d-model-2"]},
            },
            resolve_app_id=resolve_app, check_mention=False,
        )

    valid_env = sync.build_envelope(
        "update", board_bot="tb26-baseball", board_url=url,
        row=new_row_id, author="tx26-3D-model-2",
        payload={"before": before_spec, "after": after_spec},
    )
    valid_text = sync.format_envelope_message(valid_env)
    applied = sync.apply_remote_envelope(
        "tb26-baseball", "om_validnewrow01", plan_file, render_with_new_item,
        read_msg=lambda bot, mid: {
            "message_id": mid, "deleted": False, "msg_type": "text", "content": valid_text,
            "sender": {"sender_type": "app", "id_type": "app_id", "id": app_map["tx26-3d-model-2"]},
        },
        resolve_app_id=resolve_app, check_mention=False,
    )
    assert applied["ok"] is True and applied["row"] == new_row_id
    updated = gate.read(plan_file)
    assert updated["outcomes"][0]["href"] == after_spec["href"]
    local.write_text(render_with_new_item(updated), encoding="utf-8")
    built = pack(local, root / "mobile", archive_paths=True, round_plan=updated)
    validate_file(local, plan_file)
    validate_file(root / "mobile" / built["version"] / "index.html", plan_file)


