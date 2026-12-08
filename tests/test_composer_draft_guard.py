import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "feishu"))
import composer_draft_guard as cdg  # noqa: E402
import feishu_bridge as fb  # noqa: E402

MARK = "队列里的飞书消息 [飞书 from=host to=tb26-baseball via=DM · route=p2a mid=om_new_001]"


class ComposerDraftClassifierTests(unittest.TestCase):
    def test_owner_casual_drafts_classified_as_owner(self):
        for draft in (
            "为什么没反应？",
            "继续",
            "为什么没反应？\n怎么回事，刚发完没动静",
            "check status please",
            "步骤一 → 步骤二",
            "帮我把第三列改短一点",
        ):
            with self.subTest(draft=draft):
                kind, reason = cdg.classify_composer_draft(draft, bot_name="tb26-baseball", known_agents={"tb26-baseball", "tb26-link16"})
                self.assertEqual(kind, "owner", (draft, kind, reason))

    def test_bridge_and_a2a_drafts_strictly_protected(self):
        for draft in (
            "tb26-baseball-2 → tb26-baseball\n任务已完成",
            "tx26-3d-model -> tb26-baseball 建模完成",
            "主人消息 [飞书 from=host to=tb26-baseball via=DM · route=p2a mid=om_12345]",
            "转发正文 [飞书_from_tb26-baseball_to_tb26-link16]",
            "[桥转交] 请先读取 UTF-8 文件 /tmp/a.txt",
            "[Pasted text #1 +135 lines]",
            "[Pasted Content 5000 chars]",
            "tb26-baseball 帮我看下这个",
            "@custom-helper 请验收",
            "[CRON] 09:00 巡检",
            "定时任务：日报汇总",
            "新派单 dec08-link16-wmux-clear-owner-draft 请执行",
        ):
            with self.subTest(draft=draft):
                kind, reason = cdg.classify_composer_draft(
                    draft,
                    bot_name="tb26-baseball",
                    known_agents={"tb26-baseball", "tb26-link16", "custom-helper"},
                )
                self.assertEqual(kind, "bridge", (draft, kind, reason))


class FourPlatformOwnerDraftClearTests(unittest.TestCase):
    def test_agy_clears_owner_single_line_draft_logs_audit_and_injects(self):
        agy_owner = (
            "────────────────────────────────────────\n"
            "> 为什么没反应？\n"
            "────────────────────────────────────────\n"
            "? for shortcuts   auto · Gemini 4 Neon · xhigh\n"
        )
        agy_empty = (
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "? for shortcuts   auto · Gemini 4 Neon · xhigh\n"
        )
        screens = [agy_owner, agy_empty, agy_empty]
        calls = []
        logs = []
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = {"name": "tb26-baseball", "agent": "agy"}
            with mock.patch.object(fb, "STATE_DIR", sd), \
                 mock.patch.object(fb, "blog", side_effect=lambda b, m: logs.append((b, m))), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
                 mock.patch.object(fb, "read_screen", side_effect=lambda *_a: screens.pop(0) if len(screens) > 1 else screens[0]), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch("time.sleep"):
                ok = fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertTrue(ok)
            self.assertEqual(calls[0][0], "rpc")
            self.assertEqual(calls[1][0], "rpc")
            self.assertEqual(json.loads(calls[1][2])["text"], "\x05\x15")
            self.assertEqual(calls[2][0], "paste")
            self.assertEqual(calls[3][0], "enter")
            self.assertTrue(any("为什么没反应？" in msg for _b, msg in logs))
            audit = sd / "bridge-cleared-drafts-tb26-baseball.jsonl"
            self.assertTrue(audit.is_file())
            rec = json.loads(audit.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(rec["draft"], "为什么没反应？")
            self.assertEqual(rec["runtime"], "agy")
            self.assertEqual(rec["method"], "ctrl+e_ctrl+u")

    def test_agy_clears_multiline_owner_draft_via_idle_ctrl_c_fallback(self):
        agy_multi = (
            "────────────────────────────────────────\n"
            "> 为什么没反应？\n"
            "  怎么还没回我\n"
            "────────────────────────────────────────\n"
            "? for shortcuts\n"
        )
        agy_empty = (
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "? for shortcuts\n"
        )
        screens = [agy_multi, agy_multi, agy_multi, agy_empty, agy_empty]
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "tb26-baseball", "agent": "agy"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
                 mock.patch.object(fb, "read_screen", side_effect=lambda *_a: screens.pop(0) if len(screens) > 1 else screens[0]), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch("time.sleep"):
                ok = fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertTrue(ok)
            self.assertIn(("key", "pty", "ctrl+c", "--allow-ws", "ws"), calls)
            self.assertEqual(calls[-2][0], "paste")
            self.assertEqual(calls[-1][0], "enter")

    def test_agy_preserves_bridge_draft_with_zero_writes(self):
        agy_bridge = (
            "────────────────────────────────────────\n"
            "> tb26-baseball-2 → tb26-baseball 请看验收回执 [飞书 from=tb26-baseball-2 route=a2a]\n"
            "────────────────────────────────────────\n"
            "? for shortcuts\n"
        )
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "tb26-baseball", "agent": "agy"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
                 mock.patch.object(fb, "read_screen", return_value=agy_bridge), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch("time.sleep"):
                with self.assertRaises(fb.bridge_inbox.InputSurfaceUnavailable) as cm:
                    fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertEqual(calls, [])
            self.assertIn("受保护的桥", str(cm.exception))

    def test_agy_clear_failure_never_pastes_onto_uncleared_draft(self):
        agy_stuck_owner = (
            "────────────────────────────────────────\n"
            "> 为什么没反应？\n"
            "────────────────────────────────────────\n"
            "? for shortcuts\n"
        )
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "tb26-baseball", "agent": "agy"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
                 mock.patch.object(fb, "read_screen", return_value=agy_stuck_owner), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch("time.sleep"):
                with self.assertRaises(fb.bridge_inbox.InputSurfaceUnavailable) as cm:
                    fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertNotIn("paste", [c[0] for c in calls])
            self.assertIn("未确认变空", str(cm.exception))

    def test_codex_clears_owner_draft_protects_bridge_and_never_ctrl_c_when_active(self):
        codex_owner = "› 为什么没反应？\n\n  gpt-6 · status"
        codex_empty = "› Ask Codex to do anything\n\n  gpt-6 · status"
        codex_pasted = f"› {MARK}\n\n  gpt-6 · status"
        screens = [codex_owner, codex_empty, codex_pasted, codex_pasted]
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "cx-bot", "agent": "codex"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: calls.append(a)), \
                 mock.patch.object(fb, "read_screen", side_effect=lambda *_a: screens.pop(0) if len(screens) > 1 else screens[0]), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch("time.sleep"):
                ok = fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertTrue(ok)
            self.assertNotIn(("key", "pty", "ctrl+c", "--allow-ws", "ws"), calls)
            self.assertEqual(calls[2][0], "paste")
            self.assertEqual(calls[3][0], "enter")

        active_calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "cx-bot", "agent": "codex"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: active_calls.append(a)), \
                 mock.patch.object(fb, "read_screen", return_value=codex_owner), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "active"}), \
                 mock.patch("time.sleep"):
                with self.assertRaises(fb.bridge_inbox.InputSurfaceUnavailable):
                    fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertNotIn(("key", "pty", "ctrl+c", "--allow-ws", "ws"), active_calls)
            self.assertNotIn("paste", [c[0] for c in active_calls])

        codex_bridge = "› [Pasted Content 5000 chars]\n\n  gpt-6 · status"
        bridge_calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "cx-bot", "agent": "codex"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: bridge_calls.append(a)), \
                 mock.patch.object(fb, "read_screen", return_value=codex_bridge), \
                 mock.patch("time.sleep"):
                with self.assertRaises(fb.bridge_inbox.InputSurfaceUnavailable):
                    fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertEqual(bridge_calls, [])

    def test_claude_and_kimi_clear_owner_draft_and_preserve_bridge_draft(self):
        claude_owner = (
            "────────────────────────\n"
            "❯ 为什么没反应？\n"
            "────────────────────────\n"
            "? for shortcuts\n"
        )
        claude_empty = (
            "────────────────────────\n"
            '❯ Try "…"\n'
            "────────────────────────\n"
            "? for shortcuts\n"
        )
        claude_screens = [claude_owner, claude_empty, claude_empty]
        claude_calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "cc-bot", "agent": "claude"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: claude_calls.append(a)), \
                 mock.patch.object(fb, "read_screen", side_effect=lambda *_a: claude_screens.pop(0) if len(claude_screens) > 1 else claude_screens[0]), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch("time.sleep"):
                ok = fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertTrue(ok)
            self.assertEqual(claude_calls[1][0], "rpc")
            self.assertEqual(claude_calls[2][0], "paste")
            self.assertEqual(claude_calls[3][0], "enter")

        claude_bridge = (
            "────────────────────────\n"
            "❯ tb26-baseball → cc-bot 请检查\n"
            "────────────────────────\n"
            "? for shortcuts\n"
        )
        claude_b_calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "cc-bot", "agent": "claude"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: claude_b_calls.append(a)), \
                 mock.patch.object(fb, "read_screen", return_value=claude_bridge), \
                 mock.patch("time.sleep"):
                with self.assertRaises(fb.bridge_inbox.InputSurfaceUnavailable):
                    fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertEqual(claude_b_calls, [])

        kimi_owner = "╭──────────────╮\n│ > 为什么没反应？ │\n╰──────────────╯\ncontext: 10%"
        kimi_empty = "╭──────────────╮\n│ > │\n╰──────────────╯\ncontext: 10%"
        kimi_screens = [kimi_owner, kimi_empty, kimi_empty]
        kimi_calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "km-bot", "agent": "kimi"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: kimi_calls.append(a)), \
                 mock.patch.object(fb, "read_screen", side_effect=lambda *_a: kimi_screens.pop(0) if len(kimi_screens) > 1 else kimi_screens[0]), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch.object(fb.bridge_activity, "kimi_prompt_submitted", return_value=True), \
                 mock.patch("time.sleep"):
                ok = fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertTrue(ok)
            self.assertEqual(kimi_calls[1][0], "rpc")
            self.assertEqual(kimi_calls[2][0], "paste")
            self.assertEqual(kimi_calls[3][0], "enter")

        kimi_bridge = "╭──────────────────────────────╮\n│ > [飞书 from=host route=p2a] │\n╰──────────────────────────────╯\ncontext: 10%"
        kimi_b_calls = []
        with tempfile.TemporaryDirectory() as tmp:
            bot = {"name": "km-bot", "agent": "kimi"}
            with mock.patch.object(fb, "STATE_DIR", Path(tmp)), \
                 mock.patch.object(fb, "wmux", side_effect=lambda *a: kimi_b_calls.append(a)), \
                 mock.patch.object(fb, "read_screen", return_value=kimi_bridge), \
                 mock.patch.object(fb.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                 mock.patch("time.sleep"):
                with self.assertRaises(fb.bridge_inbox.InputSurfaceUnavailable):
                    fb._inject("pty", "ws", MARK, runtime_bot=bot)
            self.assertEqual(kimi_b_calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
