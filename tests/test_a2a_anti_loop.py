#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
FEISHU = REPO / "feishu"
HOOKS = FEISHU / "hooks"
for _p in (str(FEISHU), str(HOOKS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import a2a_anti_loop  # noqa: E402
import agy_events  # noqa: E402
import bridge_outbox  # noqa: E402
import codex_app_server_worker  # noqa: E402
import feishu_bridge  # noqa: E402
import kimi_native_worker  # noqa: E402
import session_work  # noqa: E402
import turn_delivery_guard  # noqa: E402

AGY_HOOK = HOOKS / "bridge_agy_hook.py"
CLAUDE_STOP_HOOK = HOOKS / "bridge_stop.py"
CODEX_STOP_HOOK = HOOKS / "codex_bridge_stop.py"
WORKLINE_STOP_HOOK = HOOKS / "bridge_workline_stop.py"


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _run_hook(script: Path, payload: dict, *, bot: str | None, state_dir: Path, extra_env: dict | None = None) -> tuple[int, dict, str]:
    env = os.environ.copy()
    env.pop("FEISHU_BRIDGE_SESSION", None)
    env.pop("FEISHU_CODEX_EVENT_STREAM", None)
    if bot:
        env["FEISHU_BRIDGE_SESSION"] = bot
    env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(state_dir)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        timeout=20,
        check=False,
    )
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    parsed = json.loads(out) if out.startswith("{") else {}
    return proc.returncode, parsed, out


class TestNoReplySentinel(unittest.TestCase):
    def test_variants_and_footer(self):
        positives = [
            "[NO_REPLY]",
            "NO_REPLY",
            "[no_reply]",
            "`[NO_REPLY]`",
            "**[NO_REPLY]**",
            "[NO_REPLY]\n\n---\n✅ 已完成",
            "[NO_REPLY]（已派 tb26-link16 根治双桥自动 @ 回环）",
            "[NO_REPLY](done)",
            "[NO_REPLY]: 已验收无需回群",
        ]
        for text in positives:
            with self.subTest(text=text):
                self.assertTrue(a2a_anti_loop.is_no_reply(text))
                self.assertTrue(a2a_anti_loop.should_suppress_no_reply(text, {"kind": "a2a", "dest": "oc_1"}))
                self.assertTrue(a2a_anti_loop.should_suppress_no_reply(text, {"kind": "p2a-ext", "dest": "oc_1", "at": "ou_1"}))
                self.assertFalse(a2a_anti_loop.should_suppress_no_reply(text, {"kind": "p2a"}))
                self.assertFalse(a2a_anti_loop.should_suppress_no_reply(text, None))

    def test_substantive_prose_mentioning_no_reply_never_suppressed(self):
        negatives = [
            "",
            "已完成 [NO_REPLY] 功能落地并推送。",
            "[NO_REPLY]\n1. 第一项已修复\n2. 第二项已验证",
            "1. 已支持 [NO_REPLY] 静默结单。\n2. 已新增互回熔断。",
            "NO_REPLY 仅用于群聊静默结单，不用于私聊。",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertFalse(a2a_anti_loop.is_no_reply(text))
                self.assertFalse(a2a_anti_loop.should_suppress_no_reply(text, {"kind": "p2a-ext", "dest": "oc_1"}))


class TestLiveIncidentAntiLoop(unittest.TestCase):
    def test_envelope_bot_and_bot_card_flags(self):
        prompt = (
            "📨 [转发的卡片]\n收到，保持只读待命 "
            "[飞书 from=tx26-3D-model-3 to=tb26-baseball via=群:obsagent 大乱斗 · "
            "route=p2a-ext dest=oc_60ea at=ou_13eaec bot=1 bot_card=1 mid=om_1]"
        )
        route = turn_delivery_guard.route_from_prompt(prompt)
        self.assertEqual(route["kind"], "p2a-ext")
        self.assertTrue(route["bot"])
        self.assertTrue(route["bot_card"])
        self.assertIn("bot=1", turn_delivery_guard.envelope_fields(route))
        self.assertIn("bot_card=1", turn_delivery_guard.envelope_fields(route))

    def test_1633_card_ping_pong_repro_and_human_exemption(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = "tb26-baseball"
            chat_id = "oc_60ea7301c01bb4427bd924a83b2cfb73"
            peer_bot = "ou_13eaec1f5c9ca0e8e68e549e29316512"
            human_id = "ou_human_owner"
            bot_route = {"kind": "p2a-ext", "dest": chat_id, "at": peer_bot, "bot": True, "bot_card": True}
            human_route = {"kind": "p2a-ext", "dest": chat_id, "at": human_id}

            msg_bot = SimpleNamespace(
                link16_sender_type="bot",
                sender=SimpleNamespace(open_id=peer_bot, is_bot=True, sender_type="app"),
            )
            self.assertTrue(a2a_anti_loop.is_bot_sender(msg_bot, "[interactive]"))

            a2a_anti_loop.record_inbound_bot_message(
                sd, bot, chat_id=chat_id, peer_id=peer_bot, is_card=True, mid="om_1", now=1000.0,
            )

            res_stop = a2a_anti_loop.check_outbound_bot_reply(
                sd, bot, bot_route, "已验收结单，无需回复，请勿再触发回环。", now=1010.0,
            )
            self.assertFalse(res_stop["allow"])
            self.assertEqual(res_stop["reason"], "courtesy_ack_loop_guard")

            res_ack = a2a_anti_loop.check_outbound_bot_reply(
                sd, bot, bot_route, "收到，保持只读待命。", now=1020.0,
            )
            self.assertFalse(res_ack["allow"])
            self.assertEqual(res_ack["reason"], "courtesy_ack_loop_guard")

            res1 = a2a_anti_loop.check_outbound_bot_reply(
                sd, bot, bot_route, "第一轮完整盘点报告：文件 A、B、C 指标已核对并落盘，具体差异见条目清单与校验输出。" * 4, now=1030.0,
            )
            self.assertTrue(res1["allow"])

            res_dup = a2a_anti_loop.check_outbound_bot_reply(
                sd, bot, bot_route, "第一轮完整盘点报告：文件 A、B、C 指标已核对并落盘，具体差异见条目清单与校验输出。" * 4, now=1040.0,
            )
            self.assertFalse(res_dup["allow"])
            self.assertEqual(res_dup["reason"], "duplicate_bot_reply_loop_guard")

            res2 = a2a_anti_loop.check_outbound_bot_reply(
                sd, bot, bot_route, "第二轮补充盘点报告：已补查目录 D 与寄存器映射差异，数据偏差 0.2mm，详情列于本段正文。" * 4, now=1050.0,
            )
            self.assertTrue(res2["allow"])

            res3 = a2a_anti_loop.check_outbound_bot_reply(
                sd, bot, bot_route, "第三轮继续交互卡片回复：再次核对并重申结构清单及各项变更摘要。" * 4, now=1060.0,
            )
            self.assertFalse(res3["allow"])
            self.assertEqual(res3["reason"], "bot_card_ping_pong_circuit_breaker")

            for idx in range(5):
                res_human = a2a_anti_loop.check_outbound_bot_reply(
                    sd, bot, human_route, "收到，马上处理。", now=1070.0 + idx,
                )
                self.assertTrue(res_human["allow"])

            res_dm = a2a_anti_loop.check_outbound_bot_reply(
                sd, bot, {"kind": "p2a"}, "收到，已处理。", now=1080.0,
            )
            self.assertTrue(res_dm["allow"])

            a2a_anti_loop.record_human_reset(sd, bot, chat_id=chat_id, now=1090.0)
            res_after_human = a2a_anti_loop.check_outbound_bot_reply(
                sd, bot, {"kind": "p2a-ext", "dest": chat_id, "at": peer_bot, "bot": True},
                "请读 brief_new_task.md 并执行新的核验任务。", now=1100.0,
            )
            self.assertTrue(res_after_human["allow"])

    def test_technical_status_receipts_not_blocked_as_courtesy_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = "tx26-link16"
            chat_id = "oc_60ea7301c01bb4427bd924a83b2cfb73"
            peer_bot = "ou_20cfb0e7029c9ec11835acc9b0793e46"
            route = {"kind": "p2a-ext", "dest": chat_id, "at": peer_bot, "bot": True}

            first = a2a_anti_loop.check_outbound_bot_reply(
                sd, bot, route, "首次同步回执：已拉取 main。", now=2000.0,
            )
            self.assertTrue(first["allow"])

            allowed_receipts = [
                "account ok",
                "doctor ok",
                "status ok · HEAD e693d84",
                "bridge sync ok (182/182 passed)",
                "收到，已完成拉取与重启，SHA a9a97861",
            ]
            for idx, msg in enumerate(allowed_receipts):
                with self.subTest(allowed=msg):
                    self.assertEqual(a2a_anti_loop.is_courtesy_ack(msg), (False, False))
                    res = a2a_anti_loop.check_outbound_bot_reply(
                        sd, bot, route, msg, now=2010.0 + idx, record_if_allowed=False,
                    )
                    self.assertTrue(res["allow"], msg=f"unexpected block for {msg!r}: {res}")

            blocked_courtesy = [
                "OK",
                "ok.",
                "ACK",
                "Roger, standing by.",
                "收到，保持只读待命。",
                "好的，已验收结单，辛苦了！",
                "已验收结单，无需回复，请勿再触发回环。",
            ]
            for idx, msg in enumerate(blocked_courtesy):
                with self.subTest(blocked=msg):
                    is_ack, _ = a2a_anti_loop.is_courtesy_ack(msg)
                    self.assertTrue(is_ack, msg=f"expected courtesy ack for {msg!r}")
                    res = a2a_anti_loop.check_outbound_bot_reply(
                        sd, bot, route, msg, now=2050.0 + idx, record_if_allowed=False,
                    )
                    self.assertFalse(res["allow"], msg=f"expected block for {msg!r}")
                    self.assertEqual(res["reason"], "courtesy_ack_loop_guard")


class TestFourPlatformNoReplyAndAgyDeadlock(unittest.TestCase):
    def test_agy_stop_no_reply_suppresses_group_and_guards_p2a(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = "tb26-baseball"
            tp = sd / "transcript.jsonl"
            _write_jsonl(tp, [
                {"step_index": 0, "type": "USER_INPUT", "content": "hi [飞书 from=peer to=tb26-baseball via=群:test · route=p2a-ext dest=oc_1 at=ou_p bot=1 mid=om_1]"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "[NO_REPLY]（已验收结单）"},
            ])
            active = turn_delivery_guard.activate(
                sd, bot, {"kind": "p2a-ext", "dest": "oc_1", "at": "ou_p", "bot": True},
                session="cid-1", metadata={"workline_gate": session_work.GATE_CONTRACT},
            )
            session_work.begin_turn(bot, active["turn_key"], session="cid-1", runtime="agy", state_dir=sd)

            rc, out, _raw = _run_hook(
                AGY_HOOK,
                {"hookEventName": "Stop", "conversationId": "cid-1", "transcriptPath": str(tp), "terminationReason": "NO_TOOL_CALL"},
                bot=bot, state_dir=sd,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.get("decision"), "stop")
            self.assertFalse((sd / f"bridge-outbox-{bot}.jsonl").exists())
            self.assertFalse(turn_delivery_guard.read_route(sd, bot)["active"])
            self.assertTrue(a2a_anti_loop.audit_path(sd, bot).is_file())

            tp_dm = sd / "transcript_dm.jsonl"
            _write_jsonl(tp_dm, [
                {"step_index": 0, "type": "USER_INPUT", "content": "hi [飞书 from=host to=tb26-baseball via=DM · route=p2a mid=om_2]"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "[NO_REPLY]"},
            ])
            turn_delivery_guard.activate(sd, bot, {"kind": "p2a"}, session="cid-dm")
            decisions = []
            for _ in range(3):
                rc2, out2, _raw2 = _run_hook(
                    AGY_HOOK,
                    {"hookEventName": "Stop", "conversationId": "cid-dm", "transcriptPath": str(tp_dm), "terminationReason": "NO_TOOL_CALL"},
                    bot=bot, state_dir=sd,
                )
                self.assertEqual(rc2, 0)
                decisions.append(out2.get("decision"))
            self.assertEqual(decisions, ["continue", "continue", "stop"])
            outbox_lines = (sd / f"bridge-outbox-{bot}.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(outbox_lines), 1)
            delivered_text = json.loads(outbox_lines[0])["text"]
            self.assertNotIn("[NO_REPLY]", delivered_text)
            self.assertIn("非法静默标记", delivered_text)

    def test_agy_0138_p2a_inline_task_wakeup_no_reply_preserves_real_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = "tb26-baseball"
            cid = "9cda93c3-c0d0-490a-b0fb-b33d1125850b"
            tp = sd / "transcript_0138.jsonl"
            real_reply = (
                "1. **已接收与云台同事对齐后的新方向，并单线派发 `tb26-baseball-3` 核查实证。**\n"
                "   - 验收：❌ 未出成品，预计 01:50。"
            )
            _write_jsonl(tp, [
                {"step_index": 2430, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
                 "content": "<USER_REQUEST>\n云台对接确认 [飞书 from=host to=tb26-baseball via=DM · route=p2a mid=om_x100b7ef702d33ca4ce4ce64c065c2e3]\n</USER_REQUEST>"},
                {"step_index": 2431, "type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "status": "DONE",
                 "content": f"<SYSTEM_MESSAGE>\n{agy_events.INVOCATION_POLICY_TAG} policy\n</SYSTEM_MESSAGE>"},
                {"step_index": 2437, "type": "GENERIC", "source": "MODEL", "status": "RUNNING",
                 "content": f"Tool is running as a background task with task id: {cid}/task-2437"},
                {"step_index": 2438, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                 "content": real_reply},
                {"step_index": 2439, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE",
                 "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T17:38:35Z sender={cid}/task-2437 priority=MESSAGE_PRIORITY_HIGH content=Task id \"{cid}/task-2437\" finished with result:\nDuration: 11s\nCommand exited with code 0.\n</SYSTEM_MESSAGE>"},
                {"step_index": 2440, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                 "content": "[NO_REPLY]"},
            ])
            turn_delivery_guard.activate(sd, bot, {"kind": "p2a"}, session=cid)
            rc, out, _ = _run_hook(
                AGY_HOOK,
                {"hookEventName": "Stop", "conversationId": cid, "transcriptPath": str(tp), "terminationReason": "NO_TOOL_CALL"},
                bot=bot, state_dir=sd,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.get("decision"), "stop")
            rows = [json.loads(ln) for ln in (sd / f"bridge-outbox-{bot}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows), 1)
            self.assertIn("已接收与云台同事对齐后的新方向", rows[0]["text"])
            self.assertNotIn("[NO_REPLY]", rows[0]["text"])
            self.assertEqual(rows[0]["answer_step"], 2440)
            self.assertFalse(turn_delivery_guard.read_route(sd, bot)["active"])

            rc_dup, out_dup, _ = _run_hook(
                AGY_HOOK,
                {"hookEventName": "Stop", "conversationId": cid, "transcriptPath": str(tp), "terminationReason": "NO_TOOL_CALL"},
                bot=bot, state_dir=sd,
            )
            self.assertEqual(rc_dup, 0)
            self.assertEqual(out_dup.get("decision"), "stop")
            rows2 = [json.loads(ln) for ln in (sd / f"bridge-outbox-{bot}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows2), 1)

    def test_agy_p2a_inline_wakeup_followup_and_post_delivery_and_pre_invocation_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = "tb26-baseball"
            cid = "cid-followup"
            tp = sd / "transcript_followup.jsonl"
            _write_jsonl(tp, [
                {"step_index": 10, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "开始 [飞书 from=host to=tb26-baseball via=DM · route=p2a mid=om_10]"},
                {"step_index": 11, "type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": f"{agy_events.INVOCATION_POLICY_TAG} policy"},
                {"step_index": 12, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "第一段完整回复给主人。"},
                {"step_index": 13, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T17:38:35Z sender={cid}/task-12 content=Task finished\n</SYSTEM_MESSAGE>"},
                {"step_index": 14, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "补充：后台命令回执已确认送达。"},
            ])
            turn_delivery_guard.activate(sd, bot, {"kind": "p2a"}, session=cid)
            rc, out, _ = _run_hook(
                AGY_HOOK,
                {"hookEventName": "Stop", "conversationId": cid, "transcriptPath": str(tp), "terminationReason": "NO_TOOL_CALL"},
                bot=bot, state_dir=sd,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.get("decision"), "stop")
            rows = [json.loads(ln) for ln in (sd / f"bridge-outbox-{bot}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows), 1)
            self.assertIn("第一段完整回复给主人。", rows[0]["text"])
            self.assertIn("补充：后台命令回执已确认送达。", rows[0]["text"])

            with tp.open("a", encoding="utf-8") as fh:
                for rec in (
                    {"step_index": 15, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T17:39:00Z sender={cid}/task-15 content=Task finished\n</SYSTEM_MESSAGE>"},
                    {"step_index": 16, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "[NO_REPLY]"},
                ):
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            rc_pre, _pre_out, _ = _run_hook(
                AGY_HOOK,
                {"hookEventName": "PreInvocation", "invocationNum": 0, "conversationId": cid, "transcriptPath": str(tp), "lastUserInput": ""},
                bot=bot, state_dir=sd,
            )
            self.assertEqual(rc_pre, 0)
            rc_w, out_w, _ = _run_hook(
                AGY_HOOK,
                {"hookEventName": "Stop", "conversationId": cid, "transcriptPath": str(tp), "terminationReason": "NO_TOOL_CALL"},
                bot=bot, state_dir=sd,
            )
            self.assertEqual(rc_w, 0)
            self.assertEqual(out_w.get("decision"), "stop")
            rows_after = [json.loads(ln) for ln in (sd / f"bridge-outbox-{bot}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows_after), 1)
            audit_rows = [json.loads(ln) for ln in a2a_anti_loop.audit_path(sd, bot).read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(audit_rows[-1]["reason"], "internal_wakeup_no_reply")

            bot2 = "tb26-pre-flush"
            cid2 = "cid-preflush"
            tp2 = sd / "transcript_preflush.jsonl"
            _write_jsonl(tp2, [
                {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "问题 [飞书 from=host to=tb26-pre-flush via=DM · route=p2a mid=om_pf]"},
                {"step_index": 2, "type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": f"{agy_events.INVOCATION_POLICY_TAG} policy"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "未及 Stop 就被唤醒抢占前的正式私聊正文。"},
            ])
            turn_delivery_guard.activate(sd, bot2, {"kind": "p2a"}, session=cid2)
            rc_pf, _out_pf, _ = _run_hook(
                AGY_HOOK,
                {"hookEventName": "PreInvocation", "invocationNum": 0, "conversationId": cid2, "transcriptPath": str(tp2), "lastUserInput": ""},
                bot=bot2, state_dir=sd,
            )
            self.assertEqual(rc_pf, 0)
            pf_rows = [json.loads(ln) for ln in (sd / f"bridge-outbox-{bot2}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(pf_rows), 1)
            self.assertIn("未及 Stop 就被唤醒抢占前的正式私聊正文。", pf_rows[0]["text"])
            with tp2.open("a", encoding="utf-8") as fh:
                for rec in (
                    {"step_index": 4, "type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": f"{agy_events.INVOCATION_POLICY_TAG} policy"},
                    {"step_index": 5, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": f"[Message] sender={cid2}/task-3 finished"},
                    {"step_index": 6, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "[NO_REPLY]"},
                ):
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            rc_pf2, out_pf2, _ = _run_hook(
                AGY_HOOK,
                {"hookEventName": "Stop", "conversationId": cid2, "transcriptPath": str(tp2), "terminationReason": "NO_TOOL_CALL"},
                bot=bot2, state_dir=sd,
            )
            self.assertEqual(rc_pf2, 0)
            self.assertEqual(out_pf2.get("decision"), "stop")
            pf_rows2 = [json.loads(ln) for ln in (sd / f"bridge-outbox-{bot2}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(pf_rows2), 1)

    def test_four_platform_p2a_no_reply_and_wakeup_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)

            bot_c = "claude-p2a"
            tp_c = sd / "claude_p2a.jsonl"
            _write_jsonl(tp_c, [
                {"type": "user", "message": {"role": "user", "content": "请汇报进展"}},
                {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "[NO_REPLY]"}]}},
            ])
            act_c = turn_delivery_guard.activate(sd, bot_c, {"kind": "p2a"}, session="sid-cp2a")
            rc_w, out_w, _ = _run_hook(
                WORKLINE_STOP_HOOK,
                {"session_id": "sid-cp2a", "transcript_path": str(tp_c)},
                bot=bot_c, state_dir=sd,
            )
            self.assertEqual(rc_w, 0)
            self.assertEqual(out_w.get("decision"), "block")
            self.assertIn("主人私聊", out_w.get("reason", ""))

            tp_c_wake = sd / "claude_p2a_wake.jsonl"
            _write_jsonl(tp_c_wake, [
                {"type": "user", "message": {"role": "user", "content": "<task-notification>background task done</task-notification>"}},
                {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "[NO_REPLY]"}]}},
            ])
            rc_cw, out_cw, _ = _run_hook(
                CLAUDE_STOP_HOOK,
                {"session_id": "sid-cp2a-w", "transcript_path": str(tp_c_wake)},
                bot=bot_c, state_dir=sd,
            )
            self.assertEqual(rc_cw, 0)
            self.assertFalse((sd / f"bridge-outbox-{bot_c}.jsonl").exists())

            tp_c_mix = sd / "claude_p2a_mix.jsonl"
            _write_jsonl(tp_c_mix, [
                {"type": "user", "message": {"role": "user", "content": "请给我结论"}},
                {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "这是给主人的完整中文结论。"}]}},
                {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "[NO_REPLY]"}]}},
            ])
            turn_delivery_guard.activate(sd, bot_c, {"kind": "p2a"}, session="sid-cp2a-mix")
            rc_cm, _, _ = _run_hook(
                CLAUDE_STOP_HOOK,
                {"session_id": "sid-cp2a-mix", "transcript_path": str(tp_c_mix)},
                bot=bot_c, state_dir=sd,
            )
            self.assertEqual(rc_cm, 0)
            c_rows = [json.loads(ln) for ln in (sd / f"bridge-outbox-{bot_c}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(c_rows), 1)
            self.assertIn("这是给主人的完整中文结论。", c_rows[0]["text"])
            self.assertNotIn("[NO_REPLY]", c_rows[0]["text"])

            bot_x = "codex-p2a"
            turn_delivery_guard.activate(sd, bot_x, {"kind": "p2a"}, session="sid-xp2a")
            rc_x, out_x, _ = _run_hook(
                CODEX_STOP_HOOK,
                {"session_id": "sid-xp2a", "turn_id": "tx1", "last_assistant_message": "[NO_REPLY]"},
                bot=bot_x, state_dir=sd,
            )
            self.assertEqual(rc_x, 0)
            self.assertEqual(out_x.get("decision"), "block")
            self.assertIn("主人私聊", out_x.get("reason", ""))

            bot_app = "codex-app-p2a"
            act_app = turn_delivery_guard.activate(sd, bot_app, {"kind": "p2a"}, session="thr-p2a")
            obs = codex_app_server_worker.MilestoneObserver(
                rpc=SimpleNamespace(), bot=bot_app, root_thread="thr-p2a", state_dir=sd, workspace_root=sd,
            )
            outbox_app = sd / f"bridge-outbox-{bot_app}.jsonl"
            ledger_app = sd / f"bridge-codex-ledger-{bot_app}.jsonl"
            obs._consume(
                {"method": "_link16/event", "params": {"event": {"event_type": "final", "event_id": "ev-real", "turn": "t-1", "payload": {"text": "Codex 主人私聊正式回复。"}}}},
                outbox_app, ledger_app,
            )
            turn_delivery_guard.activate(sd, bot_app, {"kind": "p2a"}, session="thr-p2a", turn_key=act_app["turn_key"])
            obs._consume(
                {"method": "_link16/event", "params": {"event": {"event_type": "final", "event_id": "ev-wake-nr", "turn": "t-1", "payload": {"text": "[NO_REPLY]"}}}},
                outbox_app, ledger_app,
            )
            app_rows = [json.loads(ln) for ln in outbox_app.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(app_rows), 1)
            self.assertIn("Codex 主人私聊正式回复。", app_rows[0]["text"])

            bot_k = "kimi-p2a"
            wire = sd / "wire_p2a.jsonl"
            _write_jsonl(wire, [
                {"type": "metadata", "protocol_version": "1.5"},
                {"type": "turn.prompt", "agentId": "main", "time": 2000000, "input": [{"type": "text", "text": "hello [飞书 from=host to=kimi-p2a via=DM · route=p2a mid=om_kp2a]"}]},
                {"type": "context.append_loop_event", "agentId": "main", "time": 2001000, "event": {"type": "content.part", "uuid": "u2", "stepUuid": "s2", "part": {"type": "text", "text": "[NO_REPLY]"}}},
                {"type": "turn.ended", "agentId": "main", "time": 2002000, "reason": "completed"},
            ])
            observer = kimi_native_worker.WireObserver(
                bot=bot_k, session="ksess-p2a", wire=wire, state_dir=sd, cwd=sd,
            )
            observer.poll(now=2003.0)
            k_rows = [json.loads(ln) for ln in (sd / f"bridge-outbox-{bot_k}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            k_answers = [r for r in k_rows if r.get("kind") == "answer"]
            self.assertEqual(len(k_answers), 1)
            self.assertNotIn("[NO_REPLY]", k_answers[0]["text"])
            self.assertIn("非法静默标记", k_answers[0]["text"])

            sent_cards = []

            async def fake_new_card(text, **kwargs):
                sent_cards.append(text)
                return {"ok": True, "message_id": f"om_{len(sent_cards)}"}

            async def fake_edit(mid, text, **kwargs):
                return True

            async def fake_plain(text, **kwargs):
                return {"ok": True, "message_id": "om_plain"}

            state = {"turn": None, "steps": [], "usage": {}, "seg_start": 0, "cur_mid": None,
                     "flushed": 0, "last_flush": 0, "sent": set(), "picker_active": False}
            recs = [
                {"kind": "answer", "ts": 1000, "session": "s1", "anchor": "a1", "text": "正常私聊正文", "route": {"kind": "p2a"}, "turn_key": "tk_p2a"},
                {"kind": "answer", "ts": 1001, "session": "s1", "anchor": "a2", "text": "[NO_REPLY]\n\n---\n✅ 已完成", "route": {"kind": "p2a"}, "turn_key": "tk_p2a"},
                {"kind": "answer", "ts": 1002, "session": "s1", "anchor": "a3", "text": "[NO_REPLY]\n\n---\n✅ 已完成", "route": {"kind": "p2a"}, "turn_key": "tk_wake", "internal_wakeup": True},
                {"kind": "answer", "ts": 1003, "session": "s1", "anchor": "a4", "text": "[NO_REPLY]\n\n---\n✅ 已完成", "route": {"kind": "p2a"}, "turn_key": "tk_fresh"},
            ]
            asyncio.run(bridge_outbox.drain_batch(
                recs,
                new_card=fake_new_card,
                edit_card=fake_edit,
                send_plain=fake_plain,
                state=state,
                coalesce_sec=3.0,
                clock=lambda: 1010.0,
            ))
            self.assertEqual(len(sent_cards), 2)
            self.assertEqual(sent_cards[0], "正常私聊正文")
            self.assertIn("非法静默标记", sent_cards[1])
            self.assertTrue(all("[NO_REPLY]" not in card for card in sent_cards))

    def test_agy_stop_prose_repeat_deadlock_fixed_latest_only_and_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = "tb26-baseball"
            tp = sd / "transcript_deadlock.jsonl"
            _write_jsonl(tp, [
                {"step_index": 0, "type": "USER_INPUT", "content": "主线汇报 [飞书 from=host to=tb26-baseball via=DM · route=p2a mid=om_9]"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "后台任务回执第一段内容完全相同。"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "后台任务回执第一段内容完全相同。"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "已改写为全新最终结论，旧段落不再参与本轮文本检查。"},
            ])
            _step, ans = agy_events.build_answer_record(tp, conversation_id="cid-dl")
            self.assertEqual(ans["latest_text"], "已改写为全新最终结论，旧段落不再参与本轮文本检查。")
            self.assertNotIn("第一段内容完全相同", ans["text"])

            turn_delivery_guard.activate(sd, bot, {"kind": "p2a"}, session="cid-dl")
            rc, out, _raw = _run_hook(
                AGY_HOOK,
                {"hookEventName": "Stop", "conversationId": "cid-dl", "transcriptPath": str(tp), "terminationReason": "NO_TOOL_CALL"},
                bot=bot, state_dir=sd,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.get("decision"), "stop")
            outbox_rows = [json.loads(line) for line in (sd / f"bridge-outbox-{bot}.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(outbox_rows), 1)
            self.assertIn("全新最终结论", outbox_rows[0]["text"])
            self.assertNotIn("第一段内容完全相同", outbox_rows[0]["text"])

            tp_cap = sd / "transcript_cap.jsonl"
            _write_jsonl(tp_cap, [
                {"step_index": 0, "type": "USER_INPUT", "content": "测试上限 [飞书 from=host to=tb26-baseball via=DM · route=p2a mid=om_10]"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "同样一句话重复两次。\n\n同样一句话重复两次。"},
            ])
            turn_delivery_guard.activate(sd, bot, {"kind": "p2a"}, session="cid-cap")
            decisions = []
            for _ in range(3):
                _rc, res, _ = _run_hook(
                    AGY_HOOK,
                    {"hookEventName": "Stop", "conversationId": "cid-cap", "transcriptPath": str(tp_cap), "terminationReason": "NO_TOOL_CALL"},
                    bot=bot, state_dir=sd,
                )
                decisions.append(res.get("decision"))
            self.assertEqual(decisions, ["continue", "continue", "stop"])

    def test_claude_codex_kimi_no_reply_suppression(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)

            bot_c = "claude-bot"
            tp_c = sd / "claude.jsonl"
            _write_jsonl(tp_c, [
                {"type": "user", "message": {"role": "user", "content": "ping"}},
                {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "[NO_REPLY]"}]}},
            ])
            act_c = turn_delivery_guard.activate(
                sd, bot_c, {"kind": "a2a", "dest": "oc_1", "peer": "peer-a", "mid": "om_c1"},
                session="sid-c", metadata={"workline_gate": session_work.GATE_CONTRACT},
            )
            session_work.begin_turn(bot_c, act_c["turn_key"], session="sid-c", runtime="claude", state_dir=sd)
            rc_w, out_w, _ = _run_hook(
                WORKLINE_STOP_HOOK,
                {"session_id": "sid-c", "transcript_path": str(tp_c)},
                bot=bot_c, state_dir=sd,
            )
            self.assertEqual(rc_w, 0)
            self.assertEqual(out_w, {})
            rc_c, _out_c, _ = _run_hook(
                CLAUDE_STOP_HOOK,
                {"session_id": "sid-c", "transcript_path": str(tp_c)},
                bot=bot_c, state_dir=sd,
            )
            self.assertEqual(rc_c, 0)
            self.assertFalse((sd / f"bridge-outbox-{bot_c}.jsonl").exists())
            self.assertFalse(turn_delivery_guard.read_route(sd, bot_c)["active"])

            bot_x = "codex-bot"
            act_x = turn_delivery_guard.activate(
                sd, bot_x, {"kind": "p2a-ext", "dest": "oc_1", "at": "ou_peer", "bot": True},
                session="sid-x", metadata={"workline_gate": session_work.GATE_CONTRACT},
            )
            session_work.begin_turn(bot_x, act_x["turn_key"], session="sid-x", runtime="codex", state_dir=sd)
            rc_x, out_x, _ = _run_hook(
                CODEX_STOP_HOOK,
                {"session_id": "sid-x", "turn_id": "t1", "last_assistant_message": "NO_REPLY"},
                bot=bot_x, state_dir=sd,
            )
            self.assertEqual(rc_x, 0)
            self.assertEqual(out_x, {})
            self.assertFalse((sd / f"bridge-outbox-{bot_x}.jsonl").exists())
            self.assertFalse(turn_delivery_guard.read_route(sd, bot_x)["active"])

            bot_app = "codex-app-bot"
            turn_delivery_guard.activate(
                sd, bot_app, {"kind": "a2a", "dest": "oc_1", "peer": "peer-a", "mid": "om_x2"},
                session="thr-1",
            )
            obs = codex_app_server_worker.MilestoneObserver(
                rpc=SimpleNamespace(), bot=bot_app, root_thread="thr-1", state_dir=sd, workspace_root=sd,
            )
            outbox_app = sd / f"bridge-outbox-{bot_app}.jsonl"
            ledger_app = sd / f"bridge-codex-ledger-{bot_app}.jsonl"
            obs._consume(
                {"method": "_link16/event", "params": {"event": {"event_type": "final", "event_id": "ev-1", "turn": "t-1", "payload": {"text": "[NO_REPLY]"}}}},
                outbox_app, ledger_app,
            )
            self.assertFalse(outbox_app.exists())
            self.assertFalse(turn_delivery_guard.read_route(sd, bot_app)["active"])

            bot_k = "kimi-bot"
            wire = sd / "wire.jsonl"
            _write_jsonl(wire, [
                {"type": "metadata", "protocol_version": "1.5"},
                {"type": "turn.prompt", "agentId": "main", "time": 1000000, "input": [{"type": "text", "text": "hello [飞书 from=peer to=kimi-bot via=群:g · route=p2a-ext dest=oc_1 at=ou_p bot=1 mid=om_k1]"}]},
                {"type": "context.append_loop_event", "agentId": "main", "time": 1001000, "event": {"type": "content.part", "uuid": "u1", "stepUuid": "s1", "part": {"type": "text", "text": "[NO_REPLY]"}}},
                {"type": "turn.ended", "agentId": "main", "time": 1002000, "reason": "completed"},
            ])
            observer = kimi_native_worker.WireObserver(
                bot=bot_k, session="ksess-1", wire=wire, state_dir=sd, cwd=sd,
            )
            observer.poll(now=1003.0)
            outbox_k = sd / f"bridge-outbox-{bot_k}.jsonl"
            if outbox_k.exists():
                recs_k = [json.loads(l) for l in outbox_k.read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertFalse(any(r.get("kind") == "answer" for r in recs_k))
            self.assertTrue(a2a_anti_loop.audit_path(sd, bot_k).is_file())


class TestBridgeAndOutboxDefenseInDepth(unittest.TestCase):
    def test_outbox_drain_and_deliver_routed_new_suppress(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = {"name": "tb26-baseball", "app_id": "cli_x", "app_secret": "sec_x"}
            route = {"kind": "p2a-ext", "dest": "oc_1", "at": "ou_peer", "bot": True, "bot_card": True}
            sent_cards = []
            sent_plains = []

            async def fake_new_card(text, **kwargs):
                with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                     mock.patch.object(feishu_bridge, "_send_interactive_message", side_effect=lambda *a, **kw: sent_cards.append(a) or "om_sent"), \
                     mock.patch.object(feishu_bridge, "blog"), \
                     mock.patch.object(feishu_bridge, "receipt"):
                    return await feishu_bridge._deliver_routed_new(
                        bot, bot["name"], text, kwargs.get("route"), kwargs.get("purpose"),
                        kwargs.get("fragment"), lambda r: (r.get("dest"), r.get("at")),
                    )

            async def fake_edit(mid, text, **kwargs):
                return True

            async def fake_plain(text, **kwargs):
                sent_plains.append(text)
                return {"ok": True, "message_id": "om_plain"}

            state = {"turn": None, "steps": [], "usage": {}, "seg_start": 0, "cur_mid": None,
                     "flushed": 0, "last_flush": 0, "sent": set(), "picker_active": False}
            rec = {"kind": "answer", "ts": 1000, "session": "s1", "anchor": "a1",
                   "text": "[NO_REPLY]\n\n---\n✅ 已完成", "route": route, "turn_key": "tk1"}
            asyncio.run(bridge_outbox.drain_batch(
                [rec],
                new_card=fake_new_card,
                edit_card=fake_edit,
                send_plain=fake_plain,
                state=state,
                coalesce_sec=3.0,
                clock=lambda: 1005.0,
                workline_gate=lambda _r: False,
            ))
            self.assertEqual(sent_cards, [])
            self.assertEqual(sent_plains, [])
            answers = state["answer_delivery"]["answers"]
            self.assertEqual(len(answers), 1)
            frag = next(iter(next(iter(answers.values()))["fragments"].values()))
            self.assertTrue(frag["acked"])
            self.assertTrue(frag["suppressed"])

    def test_zero_seat_control_replies_never_suppressed_by_duplicate_or_burst_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = "tx26-3d-model-3"
            chat_id = "oc_60ea7301c01bb4427bd924a83b2cfb73"
            account_body = (
                "🔑 **当前账号** `cxp`（Codex）· **名册默认** `cxp`\n"
                "**可切**：`ccp` · `cxp` · `agy`"
            )
            sent_payloads = []

            def fake_send_agent(bot_name, peer, text, **kwargs):
                sent_payloads.append((bot_name, peer, text, kwargs.get("reply_to")))
                return {
                    "ok": True,
                    "to": chat_id,
                    "message_id": f"om_ctrl_rep_{len(sent_payloads)}",
                    "via": "app",
                    "err": None,
                    "mirror": None,
                    "route": {"kind": "a2a", "dest": chat_id, "peer": peer, "reply_to": kwargs.get("reply_to")},
                }

            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge, "_verified_same_tenant_reply_route", return_value=None), \
                 mock.patch.object(feishu_bridge, "_record_automatic_outbound", return_value=True), \
                 mock.patch.object(feishu_bridge, "blog"), \
                 mock.patch.object(feishu_bridge, "receipt"), \
                 mock.patch("send_feishu_msg.send_agent_message", side_effect=fake_send_agent):
                for idx in range(6):
                    req_mid = f"om_acc_req_{idx}"
                    route = {
                        "kind": "a2a",
                        "peer": "tb26-baseball",
                        "mid": req_mid,
                        "dest": chat_id,
                        "control_reply": True,
                    }
                    fragment = {"fragment_id": f"peer-command:{bot}:{req_mid}"}
                    res = asyncio.run(
                        feishu_bridge._deliver_peer_result(bot, account_body, route, "answer", fragment)
                    )
                    self.assertTrue(res["ok"])
                    self.assertFalse(res.get("suppressed"))
                    self.assertIsNotNone(res["message_id"])

                legacy_route = {
                    "kind": "a2a",
                    "peer": "tb26-baseball",
                    "mid": "om_legacy_ctrl",
                    "dest": chat_id,
                }
                legacy_res = asyncio.run(
                    feishu_bridge._deliver_peer_result(
                        bot,
                        account_body,
                        legacy_route,
                        "answer",
                        {"fragment_id": f"peer-command:{bot}:om_legacy_ctrl"},
                    )
                )
                self.assertTrue(legacy_res["ok"])
                self.assertFalse(legacy_res.get("suppressed"))

            self.assertEqual(len(sent_payloads), 7)
            self.assertFalse(a2a_anti_loop.state_path(sd, bot).exists())

            normal_route = {"kind": "a2a", "peer": "tb26-baseball", "mid": "om_task_1", "dest": chat_id}
            normal_text = "普通业务任务回执正文，核验结论与产物路径已附在下方。"
            self.assertTrue(a2a_anti_loop.check_outbound_bot_reply(sd, bot, normal_route, normal_text, now=1000.0)["allow"])
            dup_res = a2a_anti_loop.check_outbound_bot_reply(sd, bot, normal_route, normal_text, now=1563.0)
            self.assertFalse(dup_res["allow"])
            self.assertEqual(dup_res["reason"], "duplicate_bot_reply_loop_guard")

    def test_peer_slash_request_accepts_case_variants(self):
        std = "tb26-baseball → tx26-3D-model-3\n\n/account [飞书_from_tb26-baseball_to_tx26-3D-model-3]"
        self.assertEqual(feishu_bridge._peer_slash_request(std, "tx26-3d-model-3"), ("tb26-baseball", "/account"))
        legacy = "/screen [飞书_from_tb26-baseball_to_tx26-3D-model-3]"
        self.assertEqual(feishu_bridge._peer_slash_request(legacy, "tx26-3d-model-3"), ("tb26-baseball", "/screen"))

    def test_agy_paste_timeout_and_stuck_uncertain_composer_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = {"name": "tb25-lab-2", "profile": "agy"}
            marker = "[桥转交] 请先读取文件 x.txt [飞书 from=tb26-link16 to=tb25-lab-2 via=群:水吧 route=a2a dest=oc_1 peer=tb26-link16 mid=om_stuck1]"
            wrapped_screen = (
                "────────────────\n"
                "> [桥转交] 请先读取文件 x.txt [飞书 from=tb26-link16\n"
                "  to=tb25-lab-2 via=群:水吧 route=a2a dest=oc_1\n"
                "  peer=tb26-link16 mid=om_stuck1]\n"
                "────────────────\n"
            )
            empty_screen = "────────────────\n> Auto mode: ready (shift+tab to cycle)\n────────────────\n"
            truncated_screen = "────────────────\n> [桥转交] 请先读取文件 x.txt\n────────────────\n"
            human_screen = "────────────────\n> 我自己手打到一半的草稿\n────────────────\n"

            calls = []
            screens = [empty_screen, wrapped_screen, empty_screen]

            def fake_wmux(*args):
                calls.append(args)
                if args[0] == "paste":
                    raise subprocess.TimeoutExpired(cmd=list(args), timeout=55)
                return "{}"

            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge.agent_runtime, "runtime_name", return_value="agy"), \
                 mock.patch.object(feishu_bridge.agent_runtime, "uses_app_server", return_value=False), \
                 mock.patch.object(feishu_bridge, "wmux", side_effect=fake_wmux), \
                 mock.patch.object(feishu_bridge, "read_screen", side_effect=lambda *_a, **_kw: screens.pop(0)), \
                 mock.patch.object(feishu_bridge.time, "sleep"):
                ok = feishu_bridge._inject_unlocked("pty-1", "ws-1", marker, runtime_bot=bot)
            self.assertTrue(ok)
            self.assertTrue(any(c[0] == "rpc" and c[1] == "input.send" and "\\u001b[201~" in c[2] for c in calls))
            self.assertTrue(any(c[0] == "enter" for c in calls))

            trunc_calls = []
            trunc_screens = [empty_screen, truncated_screen]
            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge.agent_runtime, "runtime_name", return_value="agy"), \
                 mock.patch.object(feishu_bridge.agent_runtime, "uses_app_server", return_value=False), \
                 mock.patch.object(feishu_bridge, "wmux", side_effect=lambda *a: trunc_calls.append(a) or (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=list(a), timeout=55))), \
                 mock.patch.object(feishu_bridge, "read_screen", side_effect=lambda *_a, **_kw: trunc_screens.pop(0)), \
                 mock.patch.object(feishu_bridge.time, "sleep"):
                with self.assertRaises(subprocess.TimeoutExpired):
                    feishu_bridge._inject_unlocked("pty-1", "ws-1", marker, runtime_bot=bot)
            self.assertFalse(any(c[0] == "enter" for c in trunc_calls))

            inbox = feishu_bridge.bridge_inbox.Inbox(sd, bot["name"])
            inbox.receive({"message": {"message_id": "om_stuck1", "chat_id": "oc_1"}})
            inbox.claim()
            inbox.boundary("om_stuck1", prompt=marker)
            inbox.fail("om_stuck1", subprocess.TimeoutExpired(cmd=["node"], timeout=55), retryable=True)
            self.assertEqual(inbox.get("om_stuck1")["state"], "uncertain")

            rec_calls = []
            rec_screens = [wrapped_screen, empty_screen]
            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge.agent_runtime, "runtime_name", return_value="agy"), \
                 mock.patch.object(feishu_bridge.agent_runtime, "uses_app_server", return_value=False), \
                 mock.patch.object(feishu_bridge.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch.object(feishu_bridge, "wmux", side_effect=lambda *a: rec_calls.append(a) or "{}"), \
                 mock.patch.object(feishu_bridge, "read_screen", side_effect=lambda *_a, **_kw: rec_screens.pop(0)), \
                 mock.patch.object(feishu_bridge, "blog"), \
                 mock.patch.object(feishu_bridge.time, "sleep"):
                with self.assertRaises(feishu_bridge.bridge_inbox.InputSurfaceUnavailable) as ctx:
                    feishu_bridge._inject_unlocked("pty-1", "ws-1", "新消息", runtime_bot=bot)
            self.assertIn("om_stuck1", str(ctx.exception))
            self.assertTrue(any(c[0] == "enter" for c in rec_calls))

            human_calls = []
            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge.agent_runtime, "runtime_name", return_value="agy"), \
                 mock.patch.object(feishu_bridge.agent_runtime, "uses_app_server", return_value=False), \
                 mock.patch.object(feishu_bridge.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch.object(feishu_bridge, "wmux", side_effect=lambda *a: human_calls.append(a) or "{}"), \
                 mock.patch.object(feishu_bridge, "read_screen", return_value=human_screen):
                with self.assertRaises(feishu_bridge.bridge_inbox.InputSurfaceUnavailable):
                    feishu_bridge._inject_unlocked("pty-1", "ws-1", "新消息", runtime_bot=bot)
            self.assertEqual(human_calls, [])


if __name__ == "__main__":
    unittest.main()
