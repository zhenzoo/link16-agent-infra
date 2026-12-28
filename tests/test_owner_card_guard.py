#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
FEISHU = REPO / "feishu"
if str(FEISHU) not in sys.path:
    sys.path.insert(0, str(FEISHU))

import bridge_outbox  # noqa: E402
import feishu_bridge  # noqa: E402
import feishu_rest  # noqa: E402
import owner_card_guard  # noqa: E402
import proactive_report  # noqa: E402
import send_feishu_media  # noqa: E402
import send_feishu_msg  # noqa: E402


class OwnerIdentityResolutionTests(unittest.TestCase):
    def test_resolves_owner_from_owner_file_session_inbound_and_env_without_touching_a2a(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            env_file = sd / ".env"
            env_file.write_text("FEISHU_ALLOWED_OPEN_IDS=ou_env_owner\n", encoding="utf-8")
            (sd / "bridge-owner-botA.json").write_text(
                json.dumps({"open_id": "ou_owner_a"}), encoding="utf-8",
            )
            (sd / "bridge-session-botA.json").write_text(
                json.dumps({"open_id": "ou_owner_a", "chat_id": "oc_dm_a"}), encoding="utf-8",
            )
            (sd / "bridge-owner-botB.json").write_text(
                json.dumps({"open_id": "ou_owner_b"}), encoding="utf-8",
            )
            (sd / "bridge-inbound-botB.jsonl").write_text(
                json.dumps({
                    "chat_type": "p2p",
                    "chat_id": "oc_dm_b_closed",
                    "sender": {"open_id": "ou_owner_b", "is_bot": False},
                }) + "\n",
                encoding="utf-8",
            )
            reg = {
                "groups": [{"chat_id": "oc_collab_group", "name": "obsagent"}],
                "tenants": [{"group_chat_id": "oc_collab_group"}],
                "agents": [{"name": "tx26-3D-model-3", "open_id": "ou_bot_peer"}],
            }

            c_open = owner_card_guard.classify_owner_target(
                "botA", "ou_owner_a", state_dir=sd, env_path=env_file, registry_data=reg,
            )
            self.assertTrue(c_open["is_owner"])
            self.assertEqual(c_open["reason"], "owner_open_id")

            c_dm = owner_card_guard.classify_owner_target(
                "botA", "oc_dm_a", state_dir=sd, env_path=env_file, registry_data=reg,
            )
            self.assertTrue(c_dm["is_owner"])
            self.assertEqual(c_dm["reason"], "owner_dm_chat_id")

            c_closed_dm = owner_card_guard.classify_owner_target(
                "botB", "oc_dm_b_closed", state_dir=sd, env_path=env_file, registry_data=reg,
            )
            self.assertTrue(c_closed_dm["is_owner"])
            self.assertEqual(c_closed_dm["reason"], "owner_dm_chat_id")

            c_env = owner_card_guard.classify_owner_target(
                "botA", "ou_env_owner", state_dir=sd, env_path=env_file, registry_data=reg,
            )
            self.assertTrue(c_env["is_owner"])

            c_p2a = owner_card_guard.classify_owner_target(
                "botA", "oc_unknown_dm", route={"kind": "p2a"}, state_dir=sd, env_path=env_file, registry_data=reg,
            )
            self.assertTrue(c_p2a["is_owner"])
            self.assertEqual(c_p2a["reason"], "p2a_route")

            c_grp_owner = owner_card_guard.classify_owner_target(
                "botA",
                "oc_collab_group",
                route={"kind": "p2a-ext", "dest": "oc_collab_group", "at": "ou_owner_a"},
                state_dir=sd,
                env_path=env_file,
                registry_data=reg,
            )
            self.assertTrue(c_grp_owner["is_owner"])
            self.assertEqual(c_grp_owner["reason"], "owner_group_mention")

            c_manual_grp_owner = owner_card_guard.classify_owner_target(
                "botA",
                "oc_collab_group",
                ats=["ou_owner_a"],
                state_dir=sd,
                env_path=env_file,
                registry_data=reg,
            )
            self.assertTrue(c_manual_grp_owner["is_owner"])
            self.assertEqual(c_manual_grp_owner["reason"], "owner_group_mention")

            c_a2a_agent = owner_card_guard.classify_owner_target(
                "botA", "oc_collab_group", to_agent="tx26-3D-model-3", state_dir=sd, env_path=env_file, registry_data=reg,
            )
            self.assertFalse(c_a2a_agent["is_owner"])
            self.assertEqual(c_a2a_agent["reason"], "a2a_to_agent")

            c_a2a_route = owner_card_guard.classify_owner_target(
                "botA", "oc_collab_group", route={"kind": "a2a", "peer": "tx26-3d-model-3"},
                state_dir=sd, env_path=env_file, registry_data=reg,
            )
            self.assertFalse(c_a2a_route["is_owner"])
            self.assertEqual(c_a2a_route["reason"], "a2a_route")

            c_ext_human = owner_card_guard.classify_owner_target(
                "botA",
                "oc_collab_group",
                route={"kind": "p2a-ext", "dest": "oc_collab_group", "at": "ou_colleague"},
                state_dir=sd,
                env_path=env_file,
                registry_data=reg,
            )
            self.assertFalse(c_ext_human["is_owner"])


class OwnerCardRenderingAndSendMsgTests(unittest.TestCase):
    def test_send_msg_forces_interactive_card_for_owner_and_blocks_bad_text_lint(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            (sd / "bridge-owner-tb26-baseball.json").write_text(
                json.dumps({"open_id": "ou_owner_live"}), encoding="utf-8",
            )
            (sd / "bridge-session-tb26-baseball.json").write_text(
                json.dumps({"open_id": "ou_owner_live", "chat_id": "oc_owner_dm"}), encoding="utf-8",
            )
            sent_cards = []

            def fake_interactive(app_id, app_secret, target, payload, message_uuid=None):
                sent_cards.append((target, payload, message_uuid))
                return f"om_card_{len(sent_cards)}"

            with mock.patch.object(send_feishu_msg, "STATE_DIR", sd), \
                 mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(send_feishu_msg, "_bot_creds", return_value=("cli_x", "sec_x")), \
                 mock.patch.object(feishu_bridge, "_send_interactive_message", side_effect=fake_interactive), \
                 mock.patch.object(send_feishu_msg.urllib.request, "urlopen", side_effect=AssertionError("must not send raw text")):
                ok1, mid1 = send_feishu_msg.send_msg(
                    "tb26-baseball",
                    "ou_owner_live",
                    "已完成检查，**结果通过**，入口为 `feishu/bot_control.py`。",
                    [],
                )
                self.assertTrue(ok1)
                self.assertEqual(mid1, "om_card_1")

                ok2, mid2 = send_feishu_msg.send_msg(
                    "tb26-baseball",
                    "oc_owner_dm",
                    "第二条 DM 汇报，同样走交互卡片。",
                    [],
                )
                self.assertTrue(ok2)
                self.assertEqual(mid2, "om_card_2")

                with self.assertRaises(owner_card_guard.OwnerCardEnforcementError):
                    send_feishu_msg.send_msg(
                        "tb26-baseball",
                        "ou_owner_live",
                        "包含违规行内编号：① 第一项；② 第二项；③ 第三项。",
                        [],
                    )

            self.assertEqual(len(sent_cards), 2)
            self.assertEqual(sent_cards[0][0], "ou_owner_live")
            self.assertEqual(sent_cards[0][1]["schema"], "2.0")
            self.assertEqual(sent_cards[1][0], "oc_owner_dm")

    def test_owner_card_failure_never_falls_back_to_plain_text_and_long_text_splits_into_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            (sd / "bridge-owner-bot1.json").write_text(
                json.dumps({"open_id": "ou_owner_1"}), encoding="utf-8",
            )
            long_text = "\n\n".join(
                f"- **第 {i} 项汇报**\n  - 确认测试结果已完整记录。\n  - 确认验证结论已同步落盘。"
                for i in range(1, 85)
            )
            payloads = owner_card_guard.build_owner_card_payloads(
                long_text, bot_name="bot1", state_dir=sd, enforce_text_lint=True,
            )
            self.assertGreaterEqual(len(payloads), 2)
            for payload in payloads:
                self.assertEqual(payload["schema"], "2.0")
                self.assertTrue(payload["body"]["elements"])

            res = owner_card_guard.send_owner_card(
                "cli_x",
                "sec_x",
                "ou_owner_1",
                "单张汇报正文。",
                bot_name="bot1",
                state_dir=sd,
                sender_fn=lambda *_a: (_ for _ in ()).throw(TimeoutError("network down")),
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["msg_type"], "interactive")
            self.assertIn("已禁止降级纯文本", res["err"])

    def test_send_feishu_media_and_feishu_rest_and_proactive_report_enforce_owner_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            (sd / "bridge-owner-botM.json").write_text(
                json.dumps({"open_id": "ou_owner_m"}), encoding="utf-8",
            )
            captured = []

            with mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(
                     feishu_bridge,
                     "_send_interactive_message",
                     side_effect=lambda app, sec, tgt, payload, uid=None: captured.append((tgt, payload)) or "om_m1",
                 ), \
                 mock.patch.object(send_feishu_media, "api", side_effect=AssertionError("must not call text api")):
                ok = send_feishu_media._send_text(
                    "cli_m", "sec_m", "ou_owner_m", "🖼 样例文档\nhttps://example.feishu.cn/docx/abc\nC:/tmp/a.png",
                    bot_name="botM",
                )
            self.assertTrue(ok)
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0][1]["schema"], "2.0")

            with mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(feishu_rest, "api", side_effect=AssertionError("must not post plain text")):
                with self.assertRaises(owner_card_guard.OwnerCardEnforcementError):
                    feishu_rest.send_msg("tok", "open_id", "ou_owner_m", "text", {"text": "raw"})

            with mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(feishu_rest, "api", return_value={"code": 0}) as m_api:
                resp = feishu_rest.send_msg("tok", "open_id", "ou_owner_m", "audio", {"file_key": "fk_1"})
                self.assertEqual(resp["code"], 0)
                m_api.assert_called_once()

            with mock.patch.object(proactive_report, "local_name", return_value="botM"), \
                 mock.patch.object(feishu_bridge, "assert_sender_identity", return_value=None):
                with self.assertRaises(ValueError):
                    proactive_report.report("botM", "batch-1", "包含违规行内编号：① 第一项；② 第二项；③ 第三项。", send=False)


class BridgeAndOutboxNoPlainTextDegradationTests(unittest.IsolatedAsyncioTestCase):
    async def test_card_send_and_guaranteed_send_never_degrade_to_plain_text_for_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            (sd / "bridge-owner-bot1.json").write_text(
                json.dumps({"open_id": "ou_owner_1"}), encoding="utf-8",
            )
            (sd / "bridge-session-bot1.json").write_text(
                json.dumps({"open_id": "ou_owner_1", "chat_id": "oc_owner_dm"}), encoding="utf-8",
            )

            class FakeChannel:
                def __init__(self, succeed: bool):
                    self.succeed = succeed
                    self.snapshots = []

                async def _ensure_card_snapshot(self, target, rit, *, snapshot, reply_to, reply_in_thread):
                    self.snapshots.append((target, rit, snapshot))
                    return f"om_snap_{len(self.snapshots)}" if self.succeed else None

            long_body = "\n\n".join(f"长汇报段落 {i}，核验详情如下。" * 6 for i in range(1, 35))
            ch_ok = FakeChannel(succeed=True)
            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge, "guaranteed_send", side_effect=AssertionError("must not degrade")):
                via = await feishu_bridge.card_send(ch_ok, "oc_owner_dm", long_body, "bot1")
            self.assertEqual(via, "card")
            self.assertGreaterEqual(len(ch_ok.snapshots), 2)

            ch_fail = FakeChannel(succeed=False)
            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge, "CARD_SEND_RETRY_WAIT", 0), \
                 mock.patch.object(feishu_bridge, "blog"), \
                 mock.patch.object(feishu_bridge, "_record_undelivered") as m_undeliv, \
                 mock.patch.object(feishu_bridge, "guaranteed_send", side_effect=AssertionError("must not degrade")):
                via_fail = await feishu_bridge.card_send(ch_fail, "ou_owner_1", "重要告警", "bot1")
            self.assertEqual(via_fail, "failed")
            m_undeliv.assert_called_once()

            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge, "blog"), \
                 mock.patch.object(feishu_bridge, "_record_undelivered") as m_undeliv2, \
                 mock.patch.object(feishu_bridge, "_send_checked", side_effect=AssertionError("must not send text")):
                res_gs = await feishu_bridge.guaranteed_send(ch_fail, "ou_owner_1", "文本", "bot1")
            self.assertEqual(res_gs, "failed")
            m_undeliv2.assert_called_once()

    async def test_deliver_routed_plain_and_outbox_block_owner_plain_fallback_but_allow_a2a(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            (sd / "bridge-owner-bot1.json").write_text(
                json.dumps({"open_id": "ou_owner_1"}), encoding="utf-8",
            )
            bot = {"name": "bot1", "app_id": "cli_1", "app_secret": "sec_1"}
            receipts = []

            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge, "blog"), \
                 mock.patch.object(feishu_bridge, "receipt", side_effect=lambda _b, r: receipts.append(r)), \
                 mock.patch.object(feishu_bridge, "_send_text_message", side_effect=AssertionError("must not send text")):
                res_dm = await feishu_bridge._deliver_routed_plain(
                    bot, "bot1", "汇报", {"kind": "p2a", "dest": "oc_dm"}, "answer", None,
                    lambda r: (r["dest"], None),
                )
                self.assertFalse(res_dm["ok"])
                self.assertEqual(receipts[-1]["blocked_by"], "owner_card_enforcement")

                res_grp_owner = await feishu_bridge._deliver_routed_plain(
                    bot, "bot1", "群回复主人", {"kind": "p2a-ext", "dest": "oc_grp", "at": "ou_owner_1"}, "answer", None,
                    lambda r: (r["dest"], r.get("at")),
                )
                self.assertFalse(res_grp_owner["ok"])
                self.assertEqual(receipts[-1]["blocked_by"], "owner_card_enforcement")

            plain_calls = []

            async def fail_card(*_a, **_kw):
                return {"ok": False, "message_id": None}

            async def spy_plain(*a, **kw):
                plain_calls.append((a, kw))
                return {"ok": True, "message_id": "om_bad"}

            state = {
                "turn": None, "steps": [], "usage": {}, "seg_start": 0, "cur_mid": None,
                "flushed": 0, "last_flush": 0, "sent": set(), "picker_active": False,
            }
            rec = {"kind": "answer", "session": "s", "anchor": "a", "text": "给主人的结果", "route": {"kind": "p2a"}}
            with self.assertRaises(bridge_outbox.RetrySend):
                await bridge_outbox.drain_batch(
                    [rec], new_card=fail_card, edit_card=None, send_plain=spy_plain,
                    state=state, coalesce_sec=0, clock=lambda: 100, force_flush=True,
                )
            self.assertEqual(plain_calls, [])

            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(owner_card_guard, "STATE_DIR", sd):
                with self.assertRaises(owner_card_guard.OwnerCardEnforcementError):
                    feishu_bridge._send_text_message("cli_1", "sec_1", "ou_owner_1", "raw", bot_name="bot1")


class SendFeishuMsgCliDryRunTests(unittest.TestCase):
    def test_cli_dry_run_for_owner_and_a2a_portable(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            owner_oid = "ou_unit_owner_portable"
            owner_dm = "oc_unit_owner_dm_portable"
            (sd / "bridge-owner-unit-bot.json").write_text(
                json.dumps({"open_id": owner_oid}), encoding="utf-8",
            )
            (sd / "bridge-session-unit-bot.json").write_text(
                json.dumps({"open_id": owner_oid, "chat_id": owner_dm}), encoding="utf-8",
            )
            buf_owner = []
            with mock.patch.object(send_feishu_msg, "STATE_DIR", sd), \
                 mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(send_feishu_msg, "local_name", side_effect=lambda x: x), \
                 mock.patch.object(send_feishu_msg, "assert_sender_identity", return_value=None), \
                 mock.patch.object(send_feishu_msg.turn_delivery_guard, "guard_outbound", return_value={"guarded": False}), \
                 mock.patch("builtins.print", side_effect=lambda *a, **kw: buf_owner.append(" ".join(str(x) for x in a))), \
                 mock.patch.object(
                     sys,
                     "argv",
                     [
                         "send_feishu_msg.py",
                         "--bot", "unit-bot",
                         "--to", owner_oid,
                         "--proactive",
                         "--dry-run",
                         "--json",
                         "--text", "测试交互卡片 **加粗** 与 `代码`。",
                     ],
                 ):
                with self.assertRaises(SystemExit) as cm:
                    send_feishu_msg.main()
            self.assertEqual(cm.exception.code, 0)
            data = json.loads(buf_owner[-1])
            self.assertTrue(data["ok"])
            self.assertTrue(data["dry_run"])
            self.assertEqual(data["msg_type"], "interactive")
            self.assertEqual(data["via"], "interactive")
            self.assertTrue(data["owner_card_enforced"])
            self.assertEqual(data["owner_reason"], "owner_open_id")
            self.assertEqual(data["parts"], 1)
            self.assertEqual(data["payloads"][0]["schema"], "2.0")

            buf_a2a = []
            with mock.patch.object(send_feishu_msg, "STATE_DIR", sd), \
                 mock.patch.object(owner_card_guard, "STATE_DIR", sd), \
                 mock.patch.object(send_feishu_msg, "local_name", side_effect=lambda x: x), \
                 mock.patch.object(send_feishu_msg, "assert_sender_identity", return_value=None), \
                 mock.patch.object(send_feishu_msg, "cross_tenant_route", return_value=None), \
                 mock.patch.object(send_feishu_msg, "peer_address", return_value=("oc_group_a2a", "ou_peer_bot")), \
                 mock.patch.object(send_feishu_msg.turn_delivery_guard, "guard_outbound", return_value={"guarded": False}), \
                 mock.patch("a2a_delivery_guard.validate_group_send_mentions", return_value=None), \
                 mock.patch("builtins.print", side_effect=lambda *a, **kw: buf_a2a.append(" ".join(str(x) for x in a))), \
                 mock.patch.object(
                     sys,
                     "argv",
                     [
                         "send_feishu_msg.py",
                         "--bot", "unit-bot",
                         "--to-agent", "tx26-3D-model-3",
                         "--coordination", "control",
                         "--proactive",
                         "--dry-run",
                         "--json",
                         "--text", "/screen",
                     ],
                 ):
                with self.assertRaises(SystemExit) as cm2:
                    send_feishu_msg.main()
            self.assertEqual(cm2.exception.code, 0)
            data_a2a = json.loads(buf_a2a[-1])
            self.assertTrue(data_a2a["ok"])
            self.assertTrue(data_a2a["dry_run"])
            self.assertEqual(data_a2a["msg_type"], "text")
            self.assertFalse(data_a2a["owner_card_enforced"])
            self.assertEqual(data_a2a["owner_reason"], "a2a_to_agent")


if __name__ == "__main__":
    unittest.main()
