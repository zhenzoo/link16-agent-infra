import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "feishu"))

import bot_control


class BotControlTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_state = bot_control.STATE_DIR
        bot_control.STATE_DIR = Path(self._tmp.name)

    def tearDown(self):
        bot_control.STATE_DIR = self._prev_state
        self._tmp.cleanup()

    def _append_inbound(self, sender: str, msg_id: str, raw_text: str, ts: float = 9999999999.0):
        path = Path(self._tmp.name) / f"bridge-inbound-{sender}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"message_id": msg_id, "raw_text": raw_text, "ts": ts}, ensure_ascii=False) + "\n")

    def test_parse_account_and_screen_replies(self):
        acc = bot_control.parse_account_reply(
            "🔑 **当前账号** `agy`（Antigravity CLI）· **名册默认** `agy`\n"
            "**可切**：`ccp` · `cxp` · `agy`\n"
        )
        self.assertEqual(acc["current_account"], "agy")
        self.assertEqual(acc["default_account"], "agy")
        self.assertEqual(acc["available_accounts"], ["ccp", "cxp", "agy"])

        self.assertEqual(bot_control.parse_screen_reply("🛌 你现在没有会话")["session_state"], "cold")
        self.assertEqual(bot_control.parse_screen_reply("⣾ Running command... 2s")["session_state"], "busy")
        self.assertEqual(bot_control.parse_screen_reply("> ready prompt")["session_state"], "idle")

    def test_parse_screen_reply_treats_agy_feedback_bar_and_network_error_as_idle(self):
        err_screen = (
            "```\n"
            "Thought for 12s\n"
            "Running command `pytest tests/test_demo.py`\n"
            "⚠ There was a network issue connecting to the server, please try again.\n"
            "How was this response? [1] Good  [2] Fine  [3] Bad  [0] Skip\n"
            "────────────────────────────────────────\n"
            ">  Auto mode: ... (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "```"
        )
        parsed = bot_control.parse_screen_reply(err_screen)
        self.assertEqual(parsed["session_state"], "idle")
        self.assertTrue(parsed["transient_network_error"])
        self.assertTrue(parsed["feedback_prompt"])

        done_screen = (
            "Thought for 6s\n"
            "已完成检查。\n"
            " How's the CLI experience so far? Help us improve:\n"
            " [1] Good  [2] Fine  [3] Bad  [0] Skip\n"
            "? for shortcuts\n"
        )
        parsed_done = bot_control.parse_screen_reply(done_screen)
        self.assertEqual(parsed_done["session_state"], "idle")
        self.assertFalse(parsed_done["transient_network_error"])
        self.assertTrue(parsed_done["feedback_prompt"])

        resumed_screen = (
            "⚠ There was a network issue connecting to the server, please try again.\n"
            "> 继续\n"
            "⠋ Thinking... (esc to interrupt)\n"
        )
        parsed_busy = bot_control.parse_screen_reply(resumed_screen)
        self.assertEqual(parsed_busy["session_state"], "busy")
        self.assertFalse(parsed_busy["transient_network_error"])

        codex_busy = "Working (14s • esc to interrupt)\n› "
        self.assertEqual(bot_control.parse_screen_reply(codex_busy)["session_state"], "busy")

    def test_run_sequence_stops_on_refusal_without_sending_next_command(self):
        sent_cmds = []

        def fake_send(sender, target, text, *, proactive=False):
            sent_cmds.append(text)
            mid = f"om_req_{len(sent_cmds)}"
            if text == "/close":
                self._append_inbound(
                    sender, "om_rep_1",
                    f"@tb26 tb26-b2 → {sender}\n\n已拒绝 `/close`。权限不符 [飞书_from_tb26-b2_to_{sender} reply_to={mid}]",
                )
            return {"ok": True, "command": text, "request_mid": mid}

        with mock.patch.object(bot_control, "_send_one", side_effect=fake_send):
            res = bot_control.run_sequence("tb26-baseball", "tb26-b2", ["/close", "/account agy", "/new"])
        self.assertFalse(res["ok"])
        self.assertEqual(sent_cmds, ["/close"])
        self.assertEqual(res["failed_step"], "/close")
        self.assertIn("已拒绝", res["reason"])

    def test_switch_with_close_account_new_succeeds_and_returns_all_steps(self):
        sent_cmds = []

        def fake_send(sender, target, text, *, proactive=False):
            sent_cmds.append(text)
            mid = f"om_req_{len(sent_cmds)}"
            replies = {
                "/close": "🗑 已关闭会话",
                "/account agy": "🔑 已选账号 `agy`",
                "/new": "✅ 全新的 Antigravity CLI 已就绪·空的",
            }
            self._append_inbound(
                sender, f"om_rep_{len(sent_cmds)}",
                f"@tb26 {target} → {sender}\n\n{replies[text]} [飞书_from_{target}_to_{sender} reply_to={mid}]",
            )
            return {"ok": True, "command": text, "request_mid": mid}

        with mock.patch.object(bot_control, "_send_one", side_effect=fake_send):
            res = bot_control.switch_target("tb26-baseball", "tx26-3d-model-2", "agy", close_first=True, create_new=True)
        self.assertTrue(res["ok"])
        self.assertEqual(sent_cmds, ["/close", "/account agy", "/new"])
        self.assertEqual(len(res["steps"]), 3)
        self.assertTrue(all(s["status"] == "ok" for s in res["steps"]))

    def test_switch_if_idle_aborts_when_target_is_busy(self):
        sent_cmds = []

        def fake_send(sender, target, text, *, proactive=False):
            sent_cmds.append(text)
            mid = f"om_req_{len(sent_cmds)}"
            self._append_inbound(
                sender, "om_rep_screen",
                f"@tb26 {target} → {sender}\n\n```\n⣾ Running command... 2s\n``` [飞书_from_{target}_to_{sender} reply_to={mid}]",
            )
            return {"ok": True, "command": text, "request_mid": mid}

        with mock.patch.object(bot_control, "_send_one", side_effect=fake_send):
            res = bot_control.switch_target("tb26-baseball", "tx26-3d-model", "agy", close_first=True, if_idle=True)
        self.assertFalse(res["ok"])
        self.assertEqual(sent_cmds, ["/screen"])
        self.assertEqual(res["session_state"], "busy")

    def test_expand_targets_deduplicates_commas_and_repeats(self):
        self.assertEqual(
            bot_control._expand_targets(["tb26-baseball-7,tb26-baseball-8", "tx26-3d-model-2", "tb26-baseball-7"]),
            ["tb26-baseball-7", "tb26-baseball-8", "tx26-3d-model-2"],
        )

    def test_wait_reply_skips_intermediate_ack_and_waits_for_terminal_reply(self):
        mid = "om_req_acc"
        self._append_inbound(
            "tb26-baseball", "om_ack",
            f"@tb26 tb26-b7 → tb26-baseball\n\n🔄 已收到账号切换请求，正在检查账号并关闭旧会话…… [飞书_from_tb26-b7_to_tb26-baseball reply_to={mid}]",
        )
        self._append_inbound(
            "tb26-baseball", "om_final",
            f"@tb26 tb26-b7 → tb26-baseball\n\n🔑 已选账号 `agy` [飞书_from_tb26-b7_to_tb26-baseball reply_to={mid}]",
        )
        hit = bot_control._wait_reply("tb26-baseball", mid, 3.0)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["reply_mid"], "om_final")
        self.assertIn("已选账号", hit["body"])

    def test_wait_reply_uses_group_api_when_local_inbound_lags(self):
        mid = "om_req_api"
        api_rows = [{
            "message_id": "om_api_rep",
            "ts": 9999999999.0,
            "raw_text": f"@_user_1 tb26-b7 → tb26-baseball\n\n🗑 已关闭会话 [飞书_from_tb26-b7_to_tb26-baseball reply_to={mid}]",
        }]
        with mock.patch.object(bot_control, "_tail_group_api", return_value=api_rows):
            hit = bot_control._wait_reply("tb26-baseball", mid, 3.0, chat_id="oc_group")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["reply_mid"], "om_api_rep")
        self.assertIn("已关闭会话", hit["body"])

    def test_inspect_and_send_one_always_pass_proactive_in_group_p2a_ext_turn(self):
        import turn_delivery_guard

        chat_id = "oc_60ea7301c01bb4427bd924a83b2cfb73"
        turn_delivery_guard.activate(
            bot_control.STATE_DIR,
            "tb26-baseball",
            {"kind": "p2a-ext", "dest": chat_id, "at": "ou_someone", "bot": True},
            session="cid-group",
        )
        with self.assertRaises(RuntimeError):
            turn_delivery_guard.guard_outbound(
                bot_control.STATE_DIR,
                "tb26-baseball",
                chat_id,
                bridge_session="tb26-baseball",
                proactive=False,
                to_agent="tx26-3d-model-2",
            )
        override = turn_delivery_guard.guard_outbound(
            bot_control.STATE_DIR,
            "tb26-baseball",
            chat_id,
            bridge_session="tb26-baseball",
            proactive=True,
            to_agent="tx26-3d-model-2",
        )
        self.assertEqual(override["reason"], "proactive-override")
        self.assertTrue(bot_control._needs_proactive("tb26-baseball", "tx26-3d-model-2", False))

        captured_cmds = []

        def fake_subprocess_run(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            idx = len(captured_cmds)
            req_mid = f"om_probe_{idx}"
            text = cmd[cmd.index("--text") + 1]
            reply_body = (
                "🔑 **当前账号** `agy`（Antigravity CLI）· **名册默认** `agy`\n**可切**：`agy`"
                if text == "/account"
                else "> ready prompt"
            )
            self._append_inbound(
                "tb26-baseball",
                f"om_reply_{idx}",
                f"@tb26 tx26-3d-model-2 → tb26-baseball\n\n{reply_body} "
                f"[飞书_from_tx26-3d-model-2_to_tb26-baseball reply_to={req_mid}]",
            )
            proc = mock.Mock()
            proc.returncode = 0
            proc.stdout = json.dumps({"ok": True, "message_id": req_mid, "to": chat_id, "at": "ou_tx26"})
            proc.stderr = ""
            return proc

        with mock.patch.object(bot_control.subprocess, "run", side_effect=fake_subprocess_run):
            res = bot_control.inspect_target("tb26-baseball", "tx26-3d-model-2", proactive=False)

        self.assertTrue(res["ok"])
        self.assertEqual(res["current_account"], "agy")
        self.assertEqual(res["session_state"], "idle")
        self.assertEqual(len(captured_cmds), 2)
        for cmd in captured_cmds:
            self.assertIn("--proactive", cmd)
            self.assertIn("--coordination", cmd)
            self.assertEqual(cmd[cmd.index("--coordination") + 1], "control")

    def test_parse_screen_reply_classifies_fatal_startup_errors_and_agy_busy(self):
        geo_screen = (
            "```\n"
            "API Error: FAILED_PRECONDITION (code 400): User location is not supported for the API use\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "```"
        )
        geo = bot_control.parse_screen_reply(geo_screen)
        self.assertEqual(geo["session_state"], "idle")
        self.assertFalse(geo["is_busy"])
        self.assertEqual(geo["fatal_error_code"], "region_or_precondition")
        self.assertIn("FAILED_PRECONDITION", geo["fatal_error"])
        self.assertIn("User location is not supported", geo["fatal_error_line"])
        self.assertFalse(geo["transient_network_error"])

        nf_screen = (
            "⚠ Error: 404 NOT_FOUND: Requested entity was not found.\n"
            "How was this response? [1] Good  [2] Fine  [3] Bad  [0] Skip\n"
            "> "
        )
        nf = bot_control.parse_screen_reply(nf_screen)
        self.assertEqual(nf["session_state"], "idle")
        self.assertFalse(nf["is_busy"])
        self.assertEqual(nf["fatal_error_code"], "not_found")
        self.assertIn("404", nf["fatal_error"])

        elig_screen = (
            'Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": EOF\n'
            "> "
        )
        elig = bot_control.parse_screen_reply(elig_screen)
        self.assertEqual(elig["fatal_error_code"], "auth_or_eligibility")
        self.assertFalse(elig["is_busy"])

        agy_busy_screen = (
            "```\n"
            "● Explored 2 files\n"
            "⣻  Running command... 3s\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "esc to cancel                                     auto · Gemini 4 Neon · xhigh\n"
            "```"
        )
        agy_busy = bot_control.parse_screen_reply(agy_busy_screen)
        self.assertEqual(agy_busy["session_state"], "busy")
        self.assertTrue(agy_busy["is_busy"])
        self.assertIsNone(agy_busy["fatal_error"])

        code_diff_busy = (
            "  120 +    \"FAILED_PRECONDITION\"\n"
            "  121 +    \"404 NOT_FOUND\"\n"
            "• Working (17s • esc to interrupt)\n"
        )
        diff_parsed = bot_control.parse_screen_reply(code_diff_busy)
        self.assertEqual(diff_parsed["session_state"], "busy")
        self.assertTrue(diff_parsed["is_busy"])
        self.assertIsNone(diff_parsed["fatal_error"])

    def test_case_variant_target_and_clock_skew_reply_matching(self):
        self.assertEqual(
            bot_control._expand_targets(["tx26-3D-model-3", "tx26-3d-model-3", "TX26-3D-MODEL-3"]),
            ["tx26-3D-model-3"],
        )
        sent_at = 1796179068.0
        api_rows = [{
            "message_id": "om_reply_skew",
            "ts": sent_at - 40.0,
            "raw_text": (
                "@_user_1 tx26-3d-model-3 → tb26-baseball\n\n"
                "🔑 **当前账号** `cxp`（Codex）· **名册默认** `cxp`\n"
                "**可切**：`cxp` · `agy` "
                "[飞书_from_tx26-3d-model-3_to_tb26-baseball reply_to=om_req_case]"
            ),
        }]
        with mock.patch.object(bot_control, "_tail_group_api", return_value=api_rows):
            hit = bot_control._wait_reply(
                "tb26-baseball", "om_req_case", 2.0, sent_at=sent_at, chat_id="oc_group",
            )
        self.assertIsNotNone(hit)
        self.assertEqual(hit["reply_mid"], "om_reply_skew")
        self.assertEqual(hit["reply_peer"], "tx26-3d-model-3")

    def test_verify_startup_target_handles_busy_cold_retry_and_fatal_errors(self):
        sleeps = []

        def make_fake_run(replies):
            queue = list(replies)

            def fake_run(sender, target, commands, **kwargs):
                steps = []
                for cmd in commands:
                    body = queue.pop(0)
                    steps.append({"ok": True, "command": cmd, "status": "ok", "reply": body})
                return {"ok": True, "target": target, "steps": steps, "elapsed_sec": 1.2}

            return fake_run

        blocked_default = bot_control.verify_startup_target(
            "tb26-baseball",
            "tx26-3D-model-3",
            wait_sec=25.0,
            sleep_fn=sleeps.append,
        )
        self.assertFalse(blocked_default["ok"])
        self.assertTrue(blocked_default["blocked"])
        self.assertEqual(blocked_default["verdict"], "blocked_by_cooldown")
        self.assertEqual(sleeps, [])

        with mock.patch.object(
            bot_control,
            "run_sequence",
            side_effect=make_fake_run(["🛌 你现在没有会话", "Working (8s • esc to interrupt)\n› "]),
        ):
            res = bot_control.verify_startup_target(
                "tb26-baseball",
                "tx26-3D-model-3",
                wait_sec=25.0,
                retry_if_cold=1,
                retry_interval_sec=10.0,
                sleep_fn=sleeps.append,
                emergency_reason="unit-test-explicit-verify",
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["running"])
        self.assertEqual(res["verdict"], "running")
        self.assertEqual(res["session_state"], "busy")
        self.assertTrue(res["is_busy"])
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(sleeps, [25.0, 10.0])

        sleeps.clear()
        with mock.patch.object(
            bot_control,
            "run_sequence",
            side_effect=make_fake_run([
                "FAILED_PRECONDITION (code 400): User location is not supported for the API use\n> ",
            ]),
        ):
            bad = bot_control.verify_startup_target(
                "tb26-baseball",
                "tx26-3D-model-3",
                wait_sec=20.0,
                retry_if_cold=1,
                sleep_fn=sleeps.append,
                emergency_reason="unit-test-explicit-verify",
            )
        self.assertFalse(bad["ok"])
        self.assertFalse(bad["running"])
        self.assertEqual(bad["verdict"], "fatal_error")
        self.assertEqual(bad["fatal_error_code"], "region_or_precondition")
        self.assertEqual(bad["attempts"], 1)
        self.assertEqual(sleeps, [20.0])

        with mock.patch.object(
            bot_control,
            "run_sequence",
            side_effect=make_fake_run(["🛌 你现在没有会话", "🛌 你现在没有会话"]),
        ):
            cold = bot_control.verify_startup_target(
                "tb26-baseball", "tx26-3D-model-3", wait_sec=0, retry_if_cold=1,
                retry_interval_sec=0, sleep_fn=lambda _: None,
                emergency_reason="unit-test-explicit-verify",
            )
        self.assertFalse(cold["ok"])
        self.assertFalse(cold["running"])
        self.assertEqual(cold["verdict"], "cold")
        self.assertEqual(cold["attempts"], 2)

    def test_switch_and_run_chain_verify_start_when_no_wait(self):
        def fake_send(sender, target, text, *, proactive=False):
            mid = f"om_req_{text[:4]}"
            if text.startswith("/"):
                self._append_inbound(
                    sender,
                    f"om_rep_{text[:4]}",
                    f"@tb26 {target} → {sender}\n\n🔑 已选账号 `cxp` [飞书_from_{target}_to_{sender} reply_to={mid}]",
                )
            return {"ok": True, "command": text, "request_mid": mid}

        fake_verify = {
            "ok": True,
            "running": True,
            "verdict": "running",
            "session_state": "busy",
            "is_busy": True,
            "action_hint": "running",
        }
        with mock.patch.object(bot_control, "_send_one", side_effect=fake_send), \
             mock.patch.object(bot_control, "verify_startup_target", return_value=fake_verify) as m_verify:
            res = bot_control.switch_target(
                "tb26-baseball",
                "tx26-3D-model-3",
                "cxp",
                hello="开始执行任务",
                wait_hello=False,
                verify_start=True,
                verify_wait=22.0,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["startup_verify"]["verdict"], "running")
        m_verify.assert_called_once()
        self.assertEqual(m_verify.call_args.kwargs["wait_sec"], 22.0)


if __name__ == "__main__":
    unittest.main()
