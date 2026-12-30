import asyncio
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import bridge_outbox
import codex_app_server_worker as codex_worker
import turn_delivery_guard as guard
from bridge_events import MilestoneAccumulator


class _FakeCards:
    def __init__(self):
        self.new = []
        self.edits = []

    async def new_card(self, text, route=None, purpose="answer", fragment=None):
        self.new.append((text, route, purpose))
        return {"ok": True, "message_id": f"m{len(self.new)}"}

    async def edit_card(self, mid, text):
        self.edits.append((mid, text))
        return {"ok": True}

    async def send_plain(self, text, route=None, purpose="answer", fragment=None):
        return True


def _fresh_state():
    return {
        "turn": None,
        "steps": [],
        "usage": {},
        "seg_start": 0,
        "cur_mid": None,
        "flushed": 0,
        "last_flush": 0,
        "sent": set(),
        "picker_active": False,
    }


def test_cumulative_milestone_progress_cards_never_trigger_list_no_hierarchy():
    cards, state, rejected = _FakeCards(), _fresh_state(), []
    acc = MilestoneAccumulator()
    blurbs = [
        "第一步核对原件清单。两台电脑的 17 份文档与 301 项附件已经比对完毕。",
        "第二步检查三份在线规格书。DM0001 到 DM0003 的接口定义均已拉取核验。",
        "第三步复查旧头板布线。主控板和影像板分别还有 8 条与 41 条待确认走线。",
        "第四步解码 74 条视频。全长 46 分钟已完成去重，共有 61 条独立内容。",
        "第五步复核结构正片。20,148 帧已完成全片解码，时长 13 分 59.5 秒。",
    ]
    records = []
    for idx, text in enumerate(blurbs, 1):
        acc.apply({
            "event_type": "commentary",
            "event_id": f"msg-{idx}",
            "turn": "turn-long",
            "label": text,
            "payload": {"text": text},
        })
        records.append(acc.progress_record(session="sess-1", route={"kind": "p2a"}))

    asyncio.run(bridge_outbox.drain_batch(
        records,
        state=state,
        new_card=cards.new_card,
        edit_card=cards.edit_card,
        send_plain=cards.send_plain,
        clock=lambda: 100,
        coalesce_sec=0,
        force_flush=True,
        on_text_rejected=lambda r, issues: rejected.append((r, issues)),
    ))
    assert rejected == []
    assert len(cards.new) == 1
    assert "第五步复核结构正片" in cards.new[0][0]


def test_progress_still_rejects_broken_table_while_answer_keeps_hierarchy_gate():
    cards, state, rejected = _FakeCards(), _fresh_state(), []
    bad_table_progress = {
        "kind": "progress",
        "contract": "milestone-v1",
        "turn": "t-table",
        "route": {"kind": "p2a"},
        "steps": [{
            "kind": "commentary",
            "event_id": "bad-tbl-1",
            "revision": 1,
            "label": "|配件|单件预估成本|\n|---|---|\n|三脚架|¥840–1,165|",
        }],
    }
    bad_prose_answer = {
        "kind": "answer",
        "session": "s1",
        "anchor": "a1",
        "route": {"kind": "p2a"},
        "text": (
            "第一段说明网络切换过程。当前测试机仍连接公司内网并保留外网代理。\n\n"
            "第二段说明证书校验现状。当前机器缺少企业根证书但保留校验开关。\n\n"
            "第三段说明后续放行条件。收到明确授权后再安装根证书并复测页面。"
        ),
    }
    asyncio.run(bridge_outbox.drain_batch(
        [bad_table_progress, bad_prose_answer],
        state=state,
        new_card=cards.new_card,
        edit_card=cards.edit_card,
        send_plain=cards.send_plain,
        clock=lambda: 100,
        coalesce_sec=0,
        force_flush=True,
        on_text_rejected=lambda r, issues: rejected.append((r["kind"], issues)),
    ))
    assert len(rejected) == 2
    assert rejected[0][0] == "progress"
    assert any(i.startswith("TABLE.VALUE ") for i in rejected[0][1])
    assert rejected[1][0] == "answer"
    assert any(i.startswith("LIST.NO_HIERARCHY ") for i in rejected[1][1])
    assert cards.new == []


@pytest.mark.parametrize(
    "active_route",
    [
        {"kind": "p2a"},
        {"kind": "p2a-ext", "dest": "oc_work", "at": "ou_human"},
        {"kind": "a2a", "dest": "oc_grp", "at": "ou_peer1", "peer": "peer1", "mid": "om_req"},
    ],
)
def test_passive_a2a_steer_never_downgrades_active_higher_priority_route(tmp_path, active_route):
    bot = "tuf19-agentic-cad"
    first = guard.activate(
        tmp_path, bot, active_route, session="thread-1", turn_key="tk-root",
        preserve_higher_priority=True,
    )
    passive = {
        "kind": "a2a",
        "dest": "oc_grp",
        "at": "ou_peer2",
        "peer": "tb26-baseball",
        "mid": "om_receipt",
        "reply_to": "om_dispatch",
    }
    after = guard.activate(
        tmp_path, bot, passive, session="thread-1", turn_key="tk-passive",
        preserve_higher_priority=True,
    )
    assert after["kind"] == active_route["kind"]
    assert after["turn_key"] == first["turn_key"]
    assert after["active"] is True
    assert after["last_passive_a2a"]["reply_to"] == "om_dispatch"

    guard.compare_and_clear(tmp_path, bot, first["turn_key"])
    standalone = guard.activate(
        tmp_path, bot, passive, session="thread-1", turn_key="tk-standalone",
        preserve_higher_priority=True,
    )
    assert standalone["kind"] == "a2a"
    assert standalone["reply_to"] == "om_dispatch"
    assert standalone["turn_key"] == "tk-standalone"


def test_passive_a2a_on_different_session_still_activates_normally(tmp_path):
    bot = "tuf19-agentic-cad"
    guard.activate(tmp_path, bot, {"kind": "p2a"}, session="thread-old", preserve_higher_priority=True)
    passive = {
        "kind": "a2a",
        "dest": "oc_grp",
        "at": "ou_peer",
        "peer": "tb26-baseball",
        "mid": "om_r2",
        "reply_to": "om_orig",
    }
    after = guard.activate(tmp_path, bot, passive, session="thread-new", preserve_higher_priority=True)
    assert after["kind"] == "a2a"
    assert after["reply_to"] == "om_orig"


def test_codex_milestone_observer_pins_root_turn_p2a_across_passive_a2a_steer(tmp_path):
    bot = "tuf19-agentic-cad"
    outbox = tmp_path / f"bridge-outbox-{bot}.jsonl"
    ledger = tmp_path / f"bridge-event-ledger-{bot}.jsonl"
    guard.activate(tmp_path, bot, {"kind": "p2a"}, session="thr-1", turn_key="tk-dm")

    obs = codex_worker.MilestoneObserver(
        mock.Mock(), bot=bot, root_thread="thr-1", state_dir=tmp_path, workspace_root=tmp_path,
    )
    obs._consume({
        "method": "_link16/event",
        "params": {
            "seq": 1,
            "event": {
                "event_type": "commentary",
                "event_id": "c1",
                "turn": "root-turn-1",
                "label": "阶段一进展",
                "payload": {"text": "阶段一进展"},
            },
        },
    }, outbox, ledger)

    passive_closed = {
        "kind": "a2a",
        "dest": "oc_grp",
        "at": "ou_peer",
        "peer": "tb26-baseball",
        "mid": "om_r",
        "reply_to": "om_orig",
        "active": False,
        "turn_key": "tk-a2a",
        "session": "thr-1",
    }
    guard.route_path(tmp_path, bot).write_text(json.dumps(passive_closed), encoding="utf-8")

    obs._consume({
        "method": "_link16/event",
        "params": {
            "seq": 2,
            "event": {
                "event_type": "commentary",
                "event_id": "c2",
                "turn": "root-turn-1",
                "label": "阶段八正片已交付",
                "payload": {"text": "阶段八正片已交付"},
            },
        },
    }, outbox, ledger)
    obs._consume({
        "method": "_link16/event",
        "params": {
            "seq": 3,
            "event": {
                "event_type": "final",
                "event_id": "f1",
                "turn": "root-turn-1",
                "payload": {"text": "最终交付完成"},
            },
        },
    }, outbox, ledger)

    rows = [json.loads(ln) for ln in outbox.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 3
    assert rows[1]["kind"] == "progress"
    assert rows[1]["route"]["kind"] == "p2a"
    assert rows[2]["kind"] == "answer"
    assert rows[2]["route"]["kind"] == "p2a"
    assert "最终交付完成" in rows[2]["text"]

    obs._consume({
        "method": "_link16/event",
        "params": {
            "seq": 4,
            "event": {
                "event_type": "final",
                "event_id": "f2",
                "turn": "standalone-a2a-turn",
                "payload": {"text": "已关闭的群回执不应重复发"},
            },
        },
    }, outbox, ledger)
    rows_after = [json.loads(ln) for ln in outbox.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows_after) == 3


def test_all_four_platform_route_hooks_enable_higher_priority_preservation():
    targets = [
        ROOT / "feishu" / "hooks" / "bridge_userprompt.py",
        ROOT / "feishu" / "hooks" / "bridge_agy_hook.py",
        ROOT / "feishu" / "kimi_native_worker.py",
    ]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert "preserve_higher_priority=True" in text, str(path)
