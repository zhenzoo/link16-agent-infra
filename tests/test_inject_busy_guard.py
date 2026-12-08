"""§2.12b 修复：_inject 忙时注入不再误报「没提交成功」（2026-07-20）。

病根：往【正忙(生成中)】的会话注入消息 → Claude Code 把它【排队】(等这轮干完再处理·正常)，
但注入校验读屏 6 次都见消息还在 → 当成「卡死没提交」→ 误报「请重发」(还重按回车·可能重复入队)。
真机(zz-busy-test)证：干净场景已 True；误报是【负载相关的偶发竞态】(读屏正撞上「消息还在活 composer、
尚未落进排队」的瞬间)——干净环境复现不出。故本单测在【逻辑层】红→绿：脚本化「忙时消息仍在」的屏序列。

异构覆盖：① 竞态(忙+消息仍在)→ 不误报 + 不重按(红→绿) ② 回归:空闲卡死 → 照旧喊人 + 重按到上限
③ 干净提交 → 立即 True ④ _busy_or_queued 检测器 sanity。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "feishu"))
import feishu_bridge as fb  # noqa: E402

MARK = "被注入的消息内容 [飞书 from=host to=zz via=DM · route=p2a]"
STUCK = "some scrollback\n──────❯ " + MARK          # 消息仍卡在【活 composer】(rfind ❯ 后含 marker)
BUSY_STUCK = "✶ Ideating… (12s · ↓ 1.1k tokens)\n──────❯ " + MARK   # 同上·但屏上有【生成中】状态
CLEAR = 'some scrollback\n──────❯ Try "…"'          # composer 已空(无 marker)


class InjectBusyGuardTest(unittest.TestCase):
    def _run(self, screens):
        """mock 掉 wmux/read_screen/sleep，跑真 _inject，返回 (结果, enter 次数)。"""
        seq = list(screens)
        calls = {"enter": 0}

        def fake_wmux(action, *a, **k):
            if action == "enter":
                calls["enter"] += 1

        def fake_read(pty, n):
            return seq.pop(0) if len(seq) > 1 else seq[0]

        with mock.patch.object(fb, "wmux", side_effect=fake_wmux), \
             mock.patch.object(fb, "read_screen", side_effect=fake_read), \
             mock.patch("time.sleep"):
            res = fb._inject("pty", "ws", MARK)
        return res, calls["enter"]

    # ① 竞态红→绿：忙 + 消息仍在 → 不误报·且不重按(防重复入队) --------------
    def test_busy_stuck_not_false_escalated(self):
        res, enters = self._run([BUSY_STUCK])       # 每次读都是「忙+消息还在」
        self.assertTrue(res, "忙时消息仍在=排队(正常)·不该返回 False 误报")
        self.assertEqual(enters, 1, "忙时不该重按回车(只有最初那一次)·防重复入队")

    # ② 回归：空闲卡死 → 照旧喊人(False) + 重按到上限 ----------------------
    def test_idle_stuck_still_escalates(self):
        res, enters = self._run([STUCK])            # 每次读都是「消息还在·但不忙」
        self.assertFalse(res, "空闲卡死必须照旧返回 False 喊人·绝不能被修法咽掉")
        self.assertEqual(enters, 1 + fb.INJECT_VERIFY_TRIES, "空闲卡死应重按到上限")

    # ③ 干净提交：composer 空 → 立即 True ---------------------------------
    def test_clean_submit(self):
        res, enters = self._run([CLEAR])
        self.assertTrue(res)
        self.assertEqual(enters, 1, "已提交·不重按")

    # ④ 检测器 sanity（防夹具假绿）----------------------------------------
    def test_detector(self):
        self.assertTrue(fb._busy_or_queued(BUSY_STUCK))                       # 有生成中耗时锚
        self.assertTrue(fb._busy_or_queued("✻ Actioning…\n❯"))                # 有 spinner
        self.assertTrue(fb._busy_or_queued("❯ Press up to edit queued messages"))  # 排队指示
        self.assertFalse(fb._busy_or_queued(STUCK))                           # 纯卡死·无忙信号
        self.assertFalse(fb._busy_or_queued(""))                             # 空屏

    def test_kimi_angle_composer_is_not_mistaken_for_submitted(self):
        self.assertTrue(fb._composer_holds_paste("╭──╮\n│ > " + MARK + "\n╰──╯", MARK))
        self.assertFalse(fb._composer_holds_paste("╭──╮\n│ > │\n╰──╯", MARK))

    def test_codex_stuck_input_retries_enter_and_stops_when_cleared(self):
        res, enters = self._run(["› " + MARK, "›\n GPT-6-Astra"])
        self.assertTrue(res)
        self.assertEqual(enters, 2)

    def test_codex_paste_placeholder_and_empty_prompt_after_history(self):
        self.assertTrue(fb._composer_holds_paste("› [Pasted Content 5000 chars]", MARK))
        self.assertFalse(fb._composer_holds_paste("› " + MARK + "\nanswer\n›\nstatus", MARK))
        self.assertFalse(fb._composer_holds_paste("❯ " + MARK + "\nanswer\n›\nstatus", MARK))

    def test_wmux_paste_upgrades_to_stdin_and_scales_timeout(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return mock.Mock(returncode=0, stdout='{"pasted":35000}', stderr="")

        big = "测" * 35000
        with mock.patch.object(fb.subprocess, "run", side_effect=fake_run):
            fb.wmux("paste", "pty-1", big, "--allow-ws", "ws-1", "--cr-paste")
        self.assertEqual(captured["cmd"][2:7], ["paste", "pty-1", "--stdin", "--allow-ws", "ws-1"])
        self.assertEqual(captured["cmd"][7], "--cr-paste")
        self.assertEqual(captured["kwargs"]["input"], big)
        self.assertGreaterEqual(captured["kwargs"]["timeout"], 180)

    def test_agy_composer_matches_folded_pasted_text_line_count(self):
        prompt = "\n".join(f"行 {i}" for i in range(135))
        folded_screen = "────────────────\n> [Pasted text #1 +135 lines]\n────────────────"
        wrong_screen = "────────────────\n> [Pasted text #1 +12 lines]\n────────────────"
        self.assertTrue(fb._agy_composer_matches_prompt(folded_screen, prompt))
        self.assertFalse(fb._agy_composer_matches_prompt(wrong_screen, prompt))

    def test_paste_failure_requires_explicit_safe_retry_proof(self):
        for state in ('not_written', 'cleared_unsubmitted', 'unknown'):
            with self.subTest(state=state):
                result = mock.Mock(returncode=1, stderr='LINK16_HANDOFF {"state":"' + state + '"}', stdout='')
                with mock.patch.object(fb.subprocess, 'run', return_value=result):
                    with self.assertRaises(RuntimeError) as caught:
                        fb.wmux('paste', 'pty', 'hello')
                self.assertEqual(isinstance(caught.exception, fb.bridge_inbox.RetryableHandoffError), state != 'unknown')

    def _run_runtime(self, runtime, state):
        calls = []
        bot = {"name": "unit-bot", "agent": runtime}
        def screen(*_args):
            if runtime != 'codex':
                return CLEAR
            if not calls:
                return '› Ask Codex to do anything\n\nstatus'
            footer = 'tab to queue message' if state == 'active' else 'status'
            return f'› {MARK}\n\n{footer}'
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", side_effect=screen), \
             mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": state}) as activity, \
             mock.patch.object(fb.bridge_activity, "kimi_prompt_submitted", return_value=True), \
             mock.patch("time.sleep"):
            result = fb._inject("pty", "ws", MARK, runtime_bot=bot)
        return result, calls, activity

    def test_kimi_native_receipt_overrides_stale_composer(self):
        calls = []
        bot = {"name": "unit-bot", "agent": "kimi"}
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", return_value=STUCK), \
             mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "active"}), \
             mock.patch.object(fb.bridge_activity, "kimi_prompt_submitted", return_value=True), \
             mock.patch("time.sleep"):
            result = fb._inject("pty", "ws", MARK, runtime_bot=bot)
        self.assertTrue(result)
        self.assertEqual([call[0] for call in calls], ["paste", "send"])

    def test_kimi_active_without_native_receipt_never_repeats_enter(self):
        calls = []
        bot = {"name": "unit-bot", "agent": "kimi"}
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", return_value=STUCK), \
             mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "active"}), \
             mock.patch.object(fb.bridge_activity, "kimi_prompt_submitted", return_value=False), \
             mock.patch("time.sleep"):
            result = fb._inject("pty", "ws", MARK, runtime_bot=bot)
        self.assertFalse(result)
        self.assertEqual([call[0] for call in calls], ["paste", "send"])

    def test_kimi_clear_screen_means_steer_submitted_before_delayed_wire(self):
        calls = []
        bot = {"name": "unit-bot", "agent": "kimi"}
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", return_value=CLEAR), \
             mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "active"}), \
             mock.patch.object(fb.bridge_activity, "kimi_prompt_submitted", return_value=False), \
             mock.patch("time.sleep"):
            result = fb._inject("pty", "ws", MARK, runtime_bot=bot)
        self.assertTrue(result)
        self.assertEqual([call[0] for call in calls], ["paste", "send"])

    def test_kimi_busy_composer_without_native_receipt_is_not_success(self):
        calls = []
        bot = {"name": "unit-bot", "agent": "kimi"}
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", return_value=BUSY_STUCK), \
             mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "active"}), \
             mock.patch.object(fb.bridge_activity, "kimi_prompt_submitted", return_value=False), \
             mock.patch("time.sleep"):
            result = fb._inject("pty", "ws", MARK, runtime_bot=bot)
        self.assertFalse(result)
        self.assertEqual([call[0] for call in calls], ["paste", "send"])

    def test_kimi_recovery_never_uses_empty_composer_as_receipt(self):
        calls = []
        bot = {"name": "unit-bot", "agent": "kimi"}
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", return_value=CLEAR), \
             mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
             mock.patch.object(fb.bridge_activity, "kimi_prompt_submitted", return_value=False), \
             mock.patch("time.sleep"):
            result = fb._inject("pty", "ws", MARK, runtime_bot=bot, require_native_receipt=True)
        self.assertFalse(result)
        self.assertEqual([call[0] for call in calls], ["paste", "enter"])

    def test_kimi_active_steers_without_enter_or_queue(self):
        result, calls, _ = self._run_runtime("kimi", "active")
        self.assertTrue(result)
        self.assertEqual([call[0] for call in calls], ["paste", "send"])
        self.assertEqual(calls[-1][2], "\x1b[115;5u")

    def test_kimi_non_active_does_not_steer(self):
        for state in ("idle", "waiting", "unknown"):
            with self.subTest(state=state):
                result, calls, _ = self._run_runtime("kimi", state)
                self.assertTrue(result)
                self.assertEqual([call[0] for call in calls], ["paste", "enter"])

    def test_claude_uses_its_normal_submit_key(self):
        result, calls, activity = self._run_runtime("claude", "active")
        self.assertTrue(result)
        self.assertEqual([call[0] for call in calls], ["paste", "enter"])
        activity.assert_not_called()

    def test_all_runtimes_paste_without_automatic_draft_replacement(self):
        for runtime in ("claude", "codex", "kimi"):
            for state in ("active", "idle"):
                with self.subTest(runtime=runtime, state=state):
                    result, calls, _ = self._run_runtime(runtime, state)
                    self.assertTrue(result)
                    expected = ("paste", "pty", MARK, "--allow-ws", "ws")
                    if os.name == "nt" and runtime == "codex":
                        expected += ("--win32-input",)
                    elif os.name == "nt" and runtime in ("agy", "kimi"):
                        expected += ("--cr-paste",)
                    self.assertEqual(calls[0], expected)

    def test_agy_composer_holds_paste_and_ignores_submitted_history(self):
        agy_stuck = (
            "────────────────────────────────────────\n"
            f"> {MARK}\n"
            "────────────────────────────────────────\n"
            "? for shortcuts   auto · Gemini 4 Neon · xhigh"
        )
        agy_submitted = (
            "────────────────────────────────────────\n"
            f"> {MARK}\n"
            "⣷  Reviewing files... 2s\n"
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "esc to cancel   auto · Gemini 4 Neon · xhigh"
        )
        agy_placeholder = (
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "? for shortcuts   auto · Gemini 4 Neon · xhigh"
        )
        self.assertTrue(fb._composer_holds_paste(agy_stuck, MARK))
        self.assertFalse(fb._composer_holds_paste(agy_submitted, MARK))
        self.assertTrue(fb._agy_empty_composer(agy_submitted))
        self.assertTrue(fb._agy_empty_composer(agy_placeholder))
        self.assertFalse(fb._agy_empty_composer(agy_stuck))
        self.assertFalse(fb._agy_empty_composer("partial unreadable screen"))

    def test_agy_pre_paste_blocks_when_existing_draft_present_with_zero_writes(self):
        agy_existing = (
            "────────────────────────────────────────\n"
            "> tb26-baseball-2 → unit-agy 前一条还没提交的桥草稿 [飞书 from=tb26-baseball-2 route=a2a]\n"
            "────────────────────────────────────────\n"
            "? for shortcuts"
        )
        calls = []
        bot = {"name": "unit-agy", "agent": "agy"}
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", return_value=agy_existing), \
             mock.patch("time.sleep"):
            with self.assertRaises(fb.bridge_inbox.InputSurfaceUnavailable):
                fb._inject("pty", "ws", MARK, runtime_bot=bot)
        self.assertEqual(calls, [], "已有受保护的桥／A2A 未提交草稿时必须零写入，禁止清空或拼接")

    def test_agy_stuck_composer_retries_enter_until_cleared(self):
        agy_empty = (
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "? for shortcuts"
        )
        agy_stuck = (
            "────────────────────────────────────────\n"
            f"> {MARK}\n"
            "────────────────────────────────────────\n"
            "? for shortcuts"
        )
        screens = [agy_empty, agy_stuck, agy_empty]
        calls = []
        bot = {"name": "unit-agy", "agent": "agy"}
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", side_effect=lambda *_a: screens.pop(0) if len(screens) > 1 else screens[0]), \
             mock.patch("time.sleep"):
            ok = fb._inject("pty", "ws", MARK, runtime_bot=bot)
        self.assertTrue(ok)
        self.assertEqual([c[0] for c in calls], ["paste", "enter", "enter"])

    def test_markdown_blockquote_does_not_hijack_claude_or_codex_composer(self):
        claude_screen = "output:\n> quoted line\n──────❯ " + MARK
        self.assertTrue(fb._composer_holds_paste(claude_screen, MARK))
        claude_clear = "output:\n> quoted " + MARK + "\n──────❯ "
        self.assertFalse(fb._composer_holds_paste(claude_clear, MARK))

    def test_agy_wrapped_divider_and_extended_mode_placeholders_remain_injectable(self):
        wrapped_b5 = (
            "────────────────────────────────────────────────────────────\n"
            "> 历史旧消息\n"
            "● Ran (python check.py)\n"
            "  已完成。\n"
            "───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────\n"
            "─\n"
            ">\n"
            "───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────\n"
            "─\n"
            "? for shortcuts   auto · Gemini 4 Neon · xhig\n"
            "h\n"
        )
        self.assertTrue(fb._agy_empty_composer(wrapped_b5))

        task_bar_b4 = (
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "  ● [17:30:23] python docio_cli.py running\n"
            "────────────────────────────────────────\n"
            "  Press up to edit queued messages   auto · Gemini 4 Neon · xhigh · 1 task(s)\n"
        )
        self.assertTrue(fb._agy_empty_composer(task_bar_b4))

        for placeholder in (
            "Accept-edits mode: file edits auto-approved (shift+tab to cycle)",
            "Best-of-N mode: parallel arms, /model to pick models (shift+tab to cycle)",
        ):
            scr = f"────────────────────────────────────────\n> {placeholder}\n────────────────────────────────────────\n? for shortcuts\n"
            self.assertTrue(fb._agy_empty_composer(scr), msg=placeholder)

    def test_agy_feedback_survey_overlay_is_auto_skipped_and_never_deadlocks_injection(self):
        survey_screen = (
            "────────────────────────────────────────────────────────────\n"
            "> [桥转交] 上一条已提交的消息\n"
            "● Ran (python session_work.py decide)\n"
            "──────\n"
            "⚠ NOT_FOUND (code 404): Requested entity was not found.\n"
            "Error ID: ce56ef96-cf00-4d2e-8150-d662605261aa-723\n"
            "\n"
            " How's the CLI experience so far? Help us improve:\n"
            " [1] Good  [2] Fine  [3] Bad  [0] Skip\n"
            "\n"
            "? for shortcuts   auto · Gemini 4 Neon · xhigh\n"
        )
        recovered_empty = (
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "? for shortcuts   auto · Gemini 4 Neon · xhigh\n"
        )
        self.assertTrue(fb._agy_feedback_survey_active(survey_screen))
        self.assertFalse(fb._agy_empty_composer(survey_screen))

        screens = [survey_screen, recovered_empty, recovered_empty]
        calls = []
        bot = {"name": "unit-agy", "agent": "agy"}
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", side_effect=lambda *_a: screens.pop(0) if len(screens) > 1 else screens[0]), \
             mock.patch("time.sleep"):
            ok = fb._inject("pty", "ws", MARK, runtime_bot=bot)
        self.assertTrue(ok)
        self.assertEqual(calls[0], ("send", "pty", "0", "--allow-ws", "ws"))
        self.assertEqual(calls[1][0], "paste")
        self.assertEqual(calls[2][0], "enter")

        revealed_bridge_draft = (
            "────────────────────────────────────────\n"
            "> tb26-baseball-2 → unit-agy 尚未提交的桥消息 [飞书 from=tb26-baseball-2 route=a2a]\n"
            "────────────────────────────────────────\n"
            "? for shortcuts\n"
        )
        screens2 = [survey_screen, revealed_bridge_draft]
        calls2 = []
        with mock.patch.object(fb, "wmux", side_effect=lambda *a: calls2.append(a)), \
             mock.patch.object(fb, "read_screen", side_effect=lambda *_a: screens2.pop(0) if len(screens2) > 1 else screens2[0]), \
             mock.patch("time.sleep"):
            with self.assertRaises(fb.bridge_inbox.InputSurfaceUnavailable) as cm:
                fb._inject("pty", "ws", MARK, runtime_bot=bot)
        self.assertEqual(calls2, [("send", "pty", "0", "--allow-ws", "ws")])
        self.assertIn("受保护的桥", str(cm.exception))

    def test_windows_agy_uses_cr_paste_and_detects_wrapped_envelope(self):
        empty = (
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
        )
        wrapped = (
            "────────────────────────────────────────\n"
            "> 第一行\n"
            "  第二行 [飞书 from=host to=b via=DM · route=p2a\n"
            "  mid=om_wrapped_12345]\n"
            "────────────────────────────────────────\n"
        )
        marker = "第一行\n第二行 [飞书 from=host to=b via=DM · route=p2a mid=om_wrapped_12345]"
        self.assertTrue(fb._composer_holds_paste(wrapped, marker))
        calls = []
        read_tails = []
        screens = [empty, wrapped, empty]
        with mock.patch.object(fb.os, "name", "nt"), \
             mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
             mock.patch.object(fb, "read_screen", side_effect=lambda _p, tail=None: (read_tails.append(tail), screens.pop(0) if len(screens) > 1 else screens[0])[1]), \
             mock.patch("time.sleep"):
            ok = fb._inject("pty", "ws", marker, runtime_bot={"name": "unit-agy", "agent": "agy"})
        self.assertTrue(ok)
        self.assertEqual(calls[0], ("paste", "pty", marker, "--allow-ws", "ws", "--cr-paste"))
        self.assertEqual(calls[1], ("enter", "pty", "--allow-ws", "ws"))
        self.assertEqual(calls[2], ("enter", "pty", "--allow-ws", "ws"))
        self.assertIn(30, read_tails)

    def test_resolve_wmux_rpc_always_uses_repo_copy_and_ignores_home_copy(self):
        import tempfile
        from pathlib import Path
        import bridge_env

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            repo_rpc = root / "wmux" / "wmux-rpc.js"
            repo_rpc.parent.mkdir(parents=True)
            repo_rpc.write_text("// repo latest", encoding="utf-8")
            home = Path(tmp) / "home"
            home.mkdir(parents=True)
            stale_home = home / "wmux-rpc.js"
            stale_home.write_text("// stale home", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "WMUX_RPC_PATH"}
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(Path, "home", return_value=home):
                self.assertEqual(bridge_env.resolve_wmux_rpc(root), repo_rpc)
                repo_rpc.unlink()
                self.assertEqual(bridge_env.resolve_wmux_rpc(root), repo_rpc)
            override = str(Path(tmp) / "custom-rpc.js")
            with mock.patch.dict(os.environ, {"WMUX_RPC_PATH": override}, clear=False), \
                 mock.patch.object(Path, "home", return_value=home):
                self.assertEqual(bridge_env.resolve_wmux_rpc(root), Path(override))

    def test_agy_recovers_wrapped_uncertain_prompt_without_codex_handoff(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot_name = "unit-agy-wrap"
            mid = "om_wrap_001"
            inbox = fb.bridge_inbox.Inbox(sd, bot_name)
            inbox.receive({"message": {"message_id": mid, "chat_id": "oc_1"}})
            inbox.claim()
            full_prompt = (
                "[桥转交] 请先读取 UTF-8 文件 "
                "D:/410_VibeCoding/Post/tools/link16-agent-infra/feishu/_state/"
                "bridge-inbox-unit-agy-wrap-fe76e404113e49d2d48ab742.txt 中的完整用户原文（155 字），"
                f"按原文处理本条消息。 [飞书 from=tb25-link16 to={bot_name} via=群:tb24-25交流水吧 route=a2a mid={mid}]"
            )
            inbox.boundary(mid, prompt=full_prompt, session=None, handoff=None)
            inbox.fail(mid, RuntimeError("TimeoutExpired"), retryable=True)
            self.assertEqual(inbox.get(mid)["state"], "uncertain")
            self.assertIsNone(inbox.get(mid)["handoff"])

            wrapped_screen = (
                "────────────────────────────────────────\n"
                "> [桥转交] 请先读取 UTF-8 文件 D:/410_VibeCoding/Post/tools/link16-agent-\n"
                "  infra/feishu/_state/bridge-inbox-unit-agy-wrap-fe76e404113e49d2d48ab742.txt\n"
                "  中的完整用户原文（155 字），按原文处理本条消息。 [飞书 from=tb25-link16\n"
                f"  to={bot_name} via=群:tb24-25交流水吧 route=a2a mid={mid}]\n"
                "────────────────────────────────────────\n"
                "? for shortcuts\n"
            )
            empty_screen = (
                "────────────────────────────────────────\n"
                ">\n"
                "────────────────────────────────────────\n"
                "? for shortcuts\n"
            )
            calls = []
            with mock.patch.object(fb, "STATE_DIR", sd), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
                 mock.patch.object(fb, "read_screen", return_value=empty_screen), \
                 mock.patch("time.sleep"):
                res = fb._recover_stuck_agy_uncertain_prompt(
                    "pty", "ws", {"name": bot_name, "agent": "agy"}, wrapped_screen,
                )
            self.assertEqual(res, (mid, "submitted"))
            self.assertEqual(calls[0][0], "rpc")
            self.assertEqual(calls[1][0], "enter")

    def test_agy_clears_and_requeues_truncated_uncertain_prompt_only(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot_name = "unit-agy-trunc"
            mid = "om_trunc_001"
            inbox = fb.bridge_inbox.Inbox(sd, bot_name)
            inbox.receive({"message": {"message_id": mid, "chat_id": "oc_1"}})
            inbox.claim()
            full_prompt = (
                "[桥转交] 请先读取 UTF-8 文件 "
                "D:/410_VibeCoding/Post/tools/link16-agent-infra/feishu/_state/"
                "bridge-inbox-unit-agy-trunc-abcd1234.txt 中的完整用户原文（155 字），"
                f"按原文处理本条消息。 [飞书 from=tb25-link16 to={bot_name} via=DM route=p2a mid={mid}]"
            )
            inbox.boundary(mid, prompt=full_prompt, session=None, handoff=None)
            inbox.fail(mid, RuntimeError("TimeoutExpired"), retryable=True)

            truncated_screen = (
                "────────────────────────────────────────\n"
                "> [桥转交] 请先读取 UTF-8 文件 D:/410_VibeCoding/Post/tools/link16-agent-\n"
                "  infra/feishu/_state/bridge-inbox-unit-agy-trunc\n"
                "────────────────────────────────────────\n"
                "? for shortcuts\n"
            )
            empty_screen = (
                "────────────────────────────────────────\n"
                ">\n"
                "────────────────────────────────────────\n"
                "? for shortcuts\n"
            )
            calls = []
            with mock.patch.object(fb, "STATE_DIR", sd), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
                 mock.patch.object(fb, "read_screen", return_value=empty_screen), \
                 mock.patch("time.sleep"):
                res = fb._recover_stuck_agy_uncertain_prompt(
                    "pty", "ws", {"name": bot_name, "agent": "agy"}, truncated_screen,
                )
            self.assertEqual(res, (mid, "cleared"))
            self.assertEqual(calls[0][0], "rpc")
            self.assertEqual(calls[1], ("key", "pty", "ctrl+c", "--allow-ws", "ws"))
            self.assertEqual(inbox.get(mid)["state"], "queued")

            human_screen = (
                "────────────────────────────────────────\n"
                "> 这是主人自己打到一半还没发出去的一段很长的草稿内容，绝对不能自动清理\n"
                "────────────────────────────────────────\n"
                "? for shortcuts\n"
            )
            human_calls = []
            with mock.patch.object(fb, "STATE_DIR", sd), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: human_calls.append(a)), \
                 mock.patch.object(fb, "read_screen", return_value=empty_screen), \
                 mock.patch("time.sleep"):
                res_human = fb._recover_stuck_agy_uncertain_prompt(
                    "pty", "ws", {"name": bot_name, "agent": "agy"}, human_screen,
                )
            self.assertIsNone(res_human)
            self.assertEqual(human_calls, [])

    def test_idle_wedged_surface_alert_includes_diagnostic_and_recovery_hint(self):
        wedged_msg = fb._format_surface_unavailable_alert(
            "tb25-lab-3", 174, "未识别到输入框边界（末行：esc to cancel）", idle_wedged=True,
        )
        self.assertIn("底层会话已空闲", wedged_msg)
        self.assertIn("/close", wedged_msg)
        normal_msg = fb._format_surface_unavailable_alert(
            "tb25-lab-0", 12, "已有未提交草稿", idle_wedged=False,
        )
        self.assertNotIn("底层会话已空闲", normal_msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
