"""Unit and integration tests for 0-seat binary-acceptance deliverable Formal Verification."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import bridge_outbox  # noqa: E402
import check_zero_seat_report_fv as rfv  # noqa: E402
import owner_card_guard  # noqa: E402
import proactive_report  # noqa: E402
import turn_delivery_guard  # noqa: E402
import user_text  # noqa: E402
import zero_seat_guard as zsg  # noqa: E402

ZERO_SEATS = {"tb26-baseball", "tx26-3d-model"}
AGY_HOOK = ROOT / "feishu" / "hooks" / "bridge_agy_hook.py"
CODEX_STOP_HOOK = ROOT / "feishu" / "hooks" / "codex_bridge_stop.py"
CLAUDE_STOP_HOOK = ROOT / "feishu" / "hooks" / "bridge_workline_stop.py"


def test_self_test_and_natural_per_task_binary_report_passes(tmp_path):
    st = rfv.run_self_test()
    assert st["ok"] is True
    assert st["fail_counterexample"]["verdict"] == "FAIL"
    assert st["pass_positive"]["verdict"] == "PASS"
    assert st["covers"] and st["caught"] and st["judge"]

    html_file = tmp_path / "step0930-view.html"
    html_file.write_text("<html></html>", encoding="utf-8")
    fcstd = tmp_path / "tripod.FCStd"
    fcstd.write_bytes(b"FCSTD")
    report = (
        "今日各线最新进展如下：\n\n"
        "1. **三脚架 FreeCAD 与页面**：已合入 6 份新素材并已通过 open-local 在本机打开。\n"
        f"   - 验收：✅ **{html_file.as_posix()}**（模型 **[tripod.FCStd](file:///{fcstd.as_posix()})**）\n\n"
        "2. **室外哨声与音频标注口径调研**：峰值 81 dBA 边界结论如上。\n"
        "   - 验收：✅ 以上正文即验收结果\n\n"
        "3. **云台受力与 STEP0930 集成**：TX26 正在跑验收并准备 git push。\n"
        "   - 验收：❌ 未出成品，预计 13:15\n\n"
        "4. **桌面安装座选型方案**：两套构型已列清差异。\n"
        "   - 验收：❌ 未出成品，等待主人拍板定型\n\n"
        "5. **需求池三视图**：已更新在线多维表格三张视图并回读通过。\n"
        "   - 验收：✅ 已更新在线多维表格，**https://example.feishu.cn/base/bascn12345**\n"
    )
    res = rfv.check_report(report, bot="tb26-baseball", require_report=True, check_fs=True)
    assert res["ok"] is True, res["issues"]
    assert res["verdict"] == "PASS"
    assert res["items_checked"] == 5


def test_blocks_scratch_deliverable_missing_local_file_and_unbolded_path(tmp_path):
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    scratch_note = scratch_dir / "batch-20261207.md"
    scratch_note.write_text("temp note", encoding="utf-8")

    real_file = tmp_path / "real-prd.html"
    real_file.write_text("<html></html>", encoding="utf-8")
    missing_file = tmp_path / "not-pulled-yet.html"

    bad_scratch = (
        "1. **任务一**：已整理交付。\n"
        f"   验收：✅ **{scratch_note.as_posix()}**\n"
    )
    r1 = rfv.check_report(bad_scratch, bot="tb26-baseball", require_report=True, check_fs=True)
    rules1 = {v["rule"] for v in r1["violations"]}
    assert "REPORT.SCRATCH_AS_DELIVERABLE" in rules1
    assert "REPORT.PASS_MISSING_EVIDENCE" in rules1

    bad_missing = (
        "1. **任务一**：TX26 已生成，尚未拉取到本机。\n"
        f"   验收：✅ **{missing_file.as_posix()}**\n"
    )
    r2 = rfv.check_report(bad_missing, bot="tb26-baseball", require_report=True, check_fs=True)
    assert any(v["rule"] == "REPORT.PASS_LOCAL_FILE_MISSING" for v in r2["violations"])

    bad_unbold = (
        "1. **任务一**：已完工。\n"
        f"   验收：✅ {real_file.as_posix()}\n"
    )
    r3 = rfv.check_report(bad_unbold, bot="tb26-baseball", require_report=True, check_fs=True)
    assert any(v["rule"] == "REPORT.PASS_DELIVERABLE_NOT_BOLD" for v in r3["violations"])

    bad_open_only = (
        "1. **任务一**：已通过 open-local 为你打开。\n"
        "   验收：✅ 已本地打开\n"
    )
    r4 = rfv.check_report(bad_open_only, bot="tb26-baseball", require_report=True, check_fs=True)
    assert any(v["rule"] == "REPORT.PASS_MISSING_EVIDENCE" for v in r4["violations"])


def test_blocks_duplicate_acceptance_section_missing_eta_and_unmodified_online_link(tmp_path):
    real_file = tmp_path / "prd-240.html"
    real_file.write_text("<html></html>", encoding="utf-8")

    dup_heading = (
        "1. **任务一**：已完工。\n"
        f"   验收：✅ **{real_file.as_posix()}**\n\n"
        "### 二元验收状态\n\n"
        "1. 任务一：✅\n"
    )
    r_dup1 = rfv.check_report(dup_heading, bot="tb26-baseball", require_report=True, check_fs=True)
    assert any(v["rule"] == "REPORT.DUPLICATE_ACCEPTANCE_SECTION" for v in r_dup1["violations"])

    dup_table = (
        "1. **任务一**：已完工。\n"
        f"   验收：✅ **{real_file.as_posix()}**\n\n"
        "2. **任务二**：执行中。\n"
        "   验收：❌ 未出成品，预计 13:00\n\n"
        "| 任务 | 验收状态 | 产物 |\n"
        "|---|---|---|\n"
        "| 1 | ✅ | prd-240.html |\n"
    )
    r_dup2 = rfv.check_report(dup_table, bot="tb26-baseball", require_report=True, check_fs=True)
    assert any(v["rule"] == "REPORT.DUPLICATE_ACCEPTANCE_SECTION" for v in r_dup2["violations"])

    no_eta = (
        "1. **任务二**：仍在推进。\n"
        "   验收：❌ 未出成品\n"
    )
    r_eta = rfv.check_report(no_eta, bot="tb26-baseball", require_report=True, check_fs=True)
    assert any(v["rule"] == "REPORT.FAIL_MISSING_ETA_OR_DECISION" for v in r_eta["violations"])

    unmod_online_self = (
        "1. **任务一**：本轮未改在线，仅改本地。\n"
        f"   验收：✅ **{real_file.as_posix()}**，旧在线：https://example.feishu.cn/docx/doxcn111\n"
    )
    r_on1 = rfv.check_report(unmod_online_self, bot="tb26-baseball", require_report=True, check_fs=True)
    assert any(v["rule"] == "REPORT.UNMODIFIED_ONLINE_LINK" for v in r_on1["violations"])

    unmod_online_unclaimed = (
        "1. **任务一**：已更新本地文件。\n"
        f"   验收：✅ **{real_file.as_posix()}**，**https://example.feishu.cn/sheets/shtcn222**\n"
    )
    r_on2 = rfv.check_report(unmod_online_unclaimed, bot="tb26-baseball", require_report=True, check_fs=True)
    assert any(v["rule"] == "REPORT.UNMODIFIED_ONLINE_LINK" for v in r_on2["violations"])

    r_on3 = rfv.check_report(
        f"1. **任务一**：已更新在线表格。\n   验收：✅ **{real_file.as_posix()}**，**https://example.feishu.cn/sheets/shtcn222**\n",
        bot="tb26-baseball",
        require_report=True,
        check_fs=True,
        no_online_modified=True,
    )
    assert any(v["rule"] == "REPORT.UNMODIFIED_ONLINE_LINK" for v in r_on3["violations"])


def test_proactive_report_and_owner_card_guard_enforce_zero_seat_fv_without_hurting_casual_chat(tmp_path, monkeypatch):
    monkeypatch.setattr(zsg, "registered_zero_seats", lambda: ZERO_SEATS)
    monkeypatch.setattr(proactive_report.bridge, "STATE_DIR", tmp_path)
    monkeypatch.setattr(proactive_report, "local_name", lambda bot, **_: bot)
    monkeypatch.setattr(proactive_report.bridge, "assert_sender_identity", lambda *_: None)
    monkeypatch.setattr(proactive_report, "owner_dm", lambda *_: ("ou_owner", "oc_owner_dm"))
    monkeypatch.setattr(proactive_report.session_work, "apply_banner", lambda card, *_, **__: card)

    real_file = tmp_path / "final-board.html"
    real_file.write_text("<html></html>", encoding="utf-8")

    with pytest.raises(ValueError, match="REPORT.SCRATCH_AS_DELIVERABLE"):
        proactive_report.report(
            "tb26-baseball",
            "batch-bad-1",
            "1. **三脚架**：交付 scratch/dispatch-20261207.md。\n   验收：✅ **scratch/dispatch-20261207.md**",
            send=False,
        )

    ok_preview = proactive_report.report(
        "tb26-baseball",
        "batch-ok-1",
        f"1. **三脚架**：已完工并本地打开。\n   验收：✅ **{real_file.as_posix()}**",
        send=False,
    )
    assert ok_preview["status"] == "preview"

    casual = owner_card_guard.build_owner_card_payloads(
        "收到，我这就把需求转派给 6 号执行，完成后立刻向你回报。",
        bot_name="tb26-baseball",
        state_dir=tmp_path,
    )
    assert len(casual) == 1

    with pytest.raises(owner_card_guard.OwnerCardEnforcementError, match="REPORT.FAIL_MISSING_ETA_OR_DECISION"):
        owner_card_guard.build_owner_card_payloads(
            "1. **云台受力**：正在跑计算。\n   验收：❌ 未出成品",
            bot_name="tb26-baseball",
            state_dir=tmp_path,
        )


def test_four_platform_stop_and_outbox_gates_enforce_zero_seat_p2a_only(tmp_path, monkeypatch):
    monkeypatch.setattr(zsg, "registered_zero_seats", lambda: ZERO_SEATS)
    bad_report = (
        "1. **任务一**：已发委派书 scratch/dispatch-1207.md。\n"
        "   验收：❌ 未出成品\n"
    )
    fb_p2a = user_text.stop_feedback(bad_report, bot="tb26-baseball", route={"kind": "p2a"})
    assert fb_p2a.get("decision") == "block"
    assert "REPORT.SCRATCH_AS_DELIVERABLE" in fb_p2a["reason"]
    assert "REPORT.FAIL_MISSING_ETA_OR_DECISION" in fb_p2a["reason"]

    fb_a2a = user_text.stop_feedback(bad_report, bot="tb26-baseball", route={"kind": "a2a"})
    assert fb_a2a == {}

    fb_worker = user_text.stop_feedback(bad_report, bot="tb26-link16", route={"kind": "p2a"})
    assert fb_worker == {}

    rejected_hits = []
    state = {
        "turn": None, "steps": [], "usage": {}, "seg_start": 0, "cur_mid": None,
        "flushed": 0, "last_flush": 0, "sent": set(), "picker_active": False,
    }
    rec = {"kind": "answer", "session": "s", "anchor": "a", "text": bad_report, "route": {"kind": "p2a"}}
    asyncio.run(bridge_outbox.drain_batch(
        [rec],
        new_card=lambda *_a, **_k: pytest.fail("bad zero-seat report must not send"),
        edit_card=None,
        send_plain=lambda *_a, **_k: pytest.fail("must not send plain"),
        state=state,
        coalesce_sec=0,
        clock=lambda: 100,
        force_flush=True,
        bot_name="tb26-baseball",
        on_text_rejected=lambda r, issues: rejected_hits.append(issues),
    ))
    assert len(rejected_hits) == 1
    assert any("REPORT.FAIL_MISSING_ETA_OR_DECISION" in x for x in rejected_hits[0])

    env = os.environ.copy()
    env["FEISHU_BRIDGE_SESSION"] = "tb26-baseball"
    env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(tmp_path)
    turn_delivery_guard.activate(tmp_path, "tb26-baseball", {"kind": "p2a"}, session="codex-s1")
    proc_codex = subprocess.run(
        [sys.executable, str(CODEX_STOP_HOOK)],
        input=json.dumps({"last_assistant_message": bad_report}, ensure_ascii=False),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
    )
    assert proc_codex.returncode == 0
    assert json.loads(proc_codex.stdout)["decision"] == "block"

    import session_work
    route_claude = turn_delivery_guard.activate(
        tmp_path, "tb26-baseball", {"kind": "p2a", "workline_gate": session_work.GATE_CONTRACT}, session="claude-s1",
    )
    session_work.begin_turn("tb26-baseball", route_claude["turn_key"], state_dir=tmp_path)
    session_work.decide_work(
        "tb26-baseball", route_claude["turn_key"], "replace",
        project="TC101S", task="汇报进展", progress="汇报🔄", state_dir=tmp_path,
    )
    proc_claude = subprocess.run(
        [sys.executable, str(CLAUDE_STOP_HOOK)],
        input=json.dumps({"last_assistant_message": bad_report}, ensure_ascii=False),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
    )
    assert proc_claude.returncode == 0
    assert json.loads(proc_claude.stdout)["decision"] == "block"
    assert "REPORT.FAIL_MISSING_ETA_OR_DECISION" in json.loads(proc_claude.stdout)["reason"]

    tp = tmp_path / "transcript.jsonl"
    tp.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "汇报进度"}) + "\n"
        + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": bad_report}) + "\n",
        encoding="utf-8",
    )
    route_agy = turn_delivery_guard.activate(
        tmp_path, "tb26-baseball", {"kind": "p2a", "workline_gate": session_work.GATE_CONTRACT}, session="agy-cid-1",
    )
    session_work.begin_turn("tb26-baseball", route_agy["turn_key"], state_dir=tmp_path)
    session_work.decide_work(
        "tb26-baseball", route_agy["turn_key"], "replace",
        project="TC101S", task="汇报进展", progress="汇报🔄", state_dir=tmp_path,
    )
    proc_agy = subprocess.run(
        [sys.executable, str(AGY_HOOK)],
        input=json.dumps({
            "hookEventName": "Stop",
            "conversationId": "agy-cid-1",
            "transcriptPath": str(tp),
            "terminationReason": "NO_TOOL_CALL",
        }, ensure_ascii=False),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
    )
    assert proc_agy.returncode == 0
    agy_out = json.loads(proc_agy.stdout)
    assert agy_out["decision"] == "continue"
    assert "REPORT.SCRATCH_AS_DELIVERABLE" in agy_out["reason"]


def test_bridge_footer_stripped_for_all_four_platforms_and_true_violation_still_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(zsg, "registered_zero_seats", lambda: ZERO_SEATS)
    real_skill = tmp_path / "SKILL.md"
    real_skill.write_text("# skill\n", encoding="utf-8")

    report_body = (
        "截至 **18:22**，四步里前两步已提前验收完成：\n\n"
        "1. **封装仓库级技能（5 号）**。\n"
        f"   - 验收：✅ **{real_skill.as_posix()}**\n\n"
        "2. **38 条语义守恒 FV（2 号）**。\n"
        "   - 验收：✅ 以上正文即验收结果\n\n"
        "3. **6 大主题飞书 Evidence 查证（3 号）**。\n"
        "   - 验收：❌ 未出成品，预计 18:32\n\n"
        "4. **双端一次收口并交付对照要点（5 号）**。\n"
        "   - 验收：❌ 未出成品，预计 18:55\n\n"
        "⏱ 交付时间节点\n"
        "- ⭐ 18:55｜双端收口验收闭环"
    )

    footers = [
        "\n\n---\n✅ 已完成",
        "\n\n---\n✅ 已完成 · 🔧12 💭3 · 🪙出1.4k·入9.8k",
        "\r\n\r\n---\r\n✅ 已完成",
    ]
    for footer in footers:
        with_footer = report_body + footer
        res = rfv.check_report(with_footer, bot="tb26-baseball", require_report=False, check_fs=True)
        assert res["ok"] is True, res["issues"]
        assert user_text.zero_seat_report_problems(with_footer, bot="tb26-baseball", route={"kind": "p2a"}) == []
        assert user_text.stop_feedback(with_footer, bot="tb26-baseball", route={"kind": "p2a"}) == {}
        payloads = owner_card_guard.build_owner_card_payloads(
            with_footer, bot_name="tb26-baseball", state_dir=tmp_path,
        )
        assert len(payloads) >= 1

    casual_with_footer = "收到，任务已转派 2 号查证 PRD，稍后回报。\n\n---\n✅ 已完成"
    assert rfv.is_zero_seat_report_text(casual_with_footer) is False
    assert user_text.zero_seat_report_problems(casual_with_footer, bot="tb26-baseball", route={"kind": "p2a"}) == []

    sent_cards = []

    async def fake_new_card(text, route=None, purpose="answer", fragment=None):
        sent_cards.append((text, route, purpose))
        return {"ok": True, "message_id": f"om_ok_{len(sent_cards)}"}

    state = {
        "turn": None, "steps": [], "usage": {}, "seg_start": 0, "cur_mid": None,
        "flushed": 0, "last_flush": 0, "sent": set(), "picker_active": False,
        "pending_docs": [{
            "url": "https://example.feishu.cn/docx/doxcn123",
            "title": "PRD-124",
            "route": {"kind": "p2a"},
            "local_path": real_skill.as_posix(),
            "ts": 100,
        }],
    }
    rec_with_footer = {
        "kind": "answer",
        "session": "s-footer",
        "anchor": "a-footer",
        "text": report_body + "\n\n---\n✅ 已完成",
        "route": {"kind": "p2a"},
        "turn_key": "tk-footer-pass",
    }
    rejected_hits = []
    asyncio.run(bridge_outbox.drain_batch(
        [rec_with_footer],
        new_card=fake_new_card,
        edit_card=None,
        send_plain=lambda *_a, **_k: pytest.fail("must not downgrade"),
        state=state,
        coalesce_sec=0,
        clock=lambda: 100,
        force_flush=True,
        bot_name="tb26-baseball",
        on_text_rejected=lambda r, issues: rejected_hits.append(issues),
    ))
    assert rejected_hits == []
    assert len(sent_cards) == 1
    assert "✅ 已完成" in sent_cards[0][0]
    assert "https://example.feishu.cn/docx/doxcn123" in sent_cards[0][0]

    true_conflict = (
        "1. **存在真实二元冲突的任务**。\n"
        f"   - 验收：✅ **{real_skill.as_posix()}** / ❌ 未出成品，预计 19:00\n\n"
        "---\n✅ 已完成"
    )
    conflict_issues = user_text.zero_seat_report_problems(true_conflict, bot="tb26-baseball", route={"kind": "p2a"})
    assert any("REPORT.MISSING_BINARY_VERDICT" in x for x in conflict_issues)

    true_missing_eta = (
        "1. **缺少预计时间的未完成项**。\n"
        "   - 验收：❌ 未出成品\n\n"
        "---\n✅ 已完成 · 🔧2 💭1"
    )
    eta_issues = user_text.zero_seat_report_problems(true_missing_eta, bot="tb26-baseball", route={"kind": "p2a"})
    assert any("REPORT.FAIL_MISSING_ETA_OR_DECISION" in x for x in eta_issues)


def test_outbox_drainer_passes_footer_report_and_records_observable_rejection(tmp_path, monkeypatch):
    monkeypatch.setattr(zsg, "registered_zero_seats", lambda: ZERO_SEATS)
    bot = "tb26-baseball"
    good_text = (
        "1. **任务推进中**。\n"
        "   - 验收：❌ 未出成品，预计 18:55\n\n"
        "---\n✅ 已完成"
    )
    bad_text = (
        "1. **任务缺预计时间**。\n"
        "   - 验收：❌ 未出成品\n\n"
        "---\n✅ 已完成"
    )
    assert bridge_outbox.append_record(str(tmp_path), bot, {
        "kind": "answer", "session": "s1", "anchor": "a1",
        "text": good_text, "route": {"kind": "p2a"}, "turn_key": "tk-good",
    })
    assert bridge_outbox.append_record(str(tmp_path), bot, {
        "kind": "answer", "session": "s1", "anchor": "a2",
        "text": bad_text, "route": {"kind": "p2a"}, "turn_key": "tk-bad",
    })
    eof = Path(bridge_outbox.outbox_path(str(tmp_path), bot)).stat().st_size

    async def run_case():
        done = asyncio.Event()
        sent = []
        offsets = []
        reject_events = []

        async def fake_new_card(text, route=None, purpose="answer", fragment=None):
            sent.append((text, route, purpose))
            return {"ok": True, "message_id": f"om_sent_{len(sent)}"}

        async def no_edit(*_a, **_k):
            return {"ok": True}

        async def no_plain(*_a, **_k):
            raise AssertionError("owner p2a must not downgrade to plain text")

        def save_hwm(off):
            offsets.append(off)
            if off >= eof:
                done.set()

        async def asleep(_delay):
            await asyncio.sleep(0)

        task = asyncio.create_task(bridge_outbox.outbox_drainer(
            bot,
            state_dir=str(tmp_path),
            new_card=fake_new_card,
            edit_card=no_edit,
            send_plain=no_plain,
            asleep=asleep,
            hwm_load=lambda: 0,
            hwm_save=save_hwm,
            on_text_rejected=reject_events.append,
            clock=lambda: 1798194217,
            poll=0,
            coalesce_sec=0,
        ))
        try:
            await asyncio.wait_for(done.wait(), timeout=3)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        return sent, offsets, reject_events

    sent, offsets, reject_events = asyncio.run(run_case())
    assert len(sent) == 1
    assert "预计 18:55" in sent[0][0]
    assert offsets[-1] == eof

    assert len(reject_events) == 1
    ev = reject_events[0]
    assert ev["bot"] == bot
    assert ev["kind"] == "answer"
    assert ev["turn_key"] == "tk-bad"
    assert ev["route"] == {"kind": "p2a"}
    assert "REPORT.FAIL_MISSING_ETA_OR_DECISION" in ev["rules"]
    assert Path(ev["receipt_path"]).is_file()
    assert "text" not in ev
    receipts_file = tmp_path / f"bridge-receipts-{bot}.jsonl"
    assert ev["receipts_log"] == str(receipts_file)
    assert receipts_file.is_file()
    rows = [json.loads(ln) for ln in receipts_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["tid"] == "drain"
    assert row["kind"] == "text_rejected"
    assert row["record_kind"] == "answer"
    assert row["delivered"] is False
    assert row["via"] == "text-lint"
    assert row["turn_key"] == "tk-bad"
    assert "REPORT.FAIL_MISSING_ETA_OR_DECISION" in row["err"]
    assert row["lint_receipt"] == ev["receipt_path"]
    assert row["ts"] == 1798194217
