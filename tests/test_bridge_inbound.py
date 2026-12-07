import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import bridge_inbound  # noqa: E402
import bridge_inbox  # noqa: E402
import feishu_bridge  # noqa: E402


def _message(mid, text, *, create_time=1_700_000_000_123, chat_type="p2p", resources=None):
    sender = SimpleNamespace(
        open_id="ou_sender", union_id="on_sender", user_id="user_sender",
        display_name="测试用户", sender_type="user", is_bot=False,
    )
    return SimpleNamespace(
        id=mid,
        create_time=create_time,
        chat_id="oc_chat",
        chat_type=chat_type,
        sender=sender,
        content=SimpleNamespace(),
        raw_content_type="text",
        mentioned_bot=chat_type == "group",
        resources=resources or [],
        content_text=text,
    )


class InboundLedgerTests(unittest.TestCase):
    def test_group_slash_and_long_message_survive_without_session(self):
        long_text = "长消息" * 4000
        cases = [
            (_message("om_group", "@_user_1 你是干什么的", chat_type="group"), "你是干什么的"),
            (_message("om_slash", "/account ccp2"), "/account ccp2"),
            (_message("om_long", long_text), long_text),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            for msg, text in cases:
                bridge_inbound.append_message(
                    state, "bot", msg, raw_text=msg.content_text, text=text,
                    received_ts=1_700_000_001,
                )
            rows = bridge_inbound.read_records(state, "bot")
        self.assertEqual([row["message_id"] for row in rows], ["om_group", "om_slash", "om_long"])
        self.assertEqual(rows[0]["text"], "你是干什么的")
        self.assertEqual(rows[1]["text"], "/account ccp2")
        self.assertEqual(rows[2]["text"], long_text)
        self.assertAlmostEqual(rows[0]["ts"], 1_700_000_000.123)

    def test_attachment_summary_excludes_download_key(self):
        resource = SimpleNamespace(
            type="image", file_name="swing.png", duration_ms=None,
            file_key="do-not-persist-this-key",
        )
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            msg = _message("om_media", "", resources=[resource])
            bridge_inbound.append_message(state, "bot", msg, raw_text="", text="")
            raw = bridge_inbound.ledger_path(state, "bot").read_text(encoding="utf-8")
            row = bridge_inbound.read_records(state, "bot")[0]
        self.assertNotIn("do-not-persist-this-key", raw)
        self.assertEqual(row["resources"], [{
            "type": "image", "file_name": "swing.png", "duration_ms": None,
        }])

    def test_redelivery_dedupes_by_id_but_same_text_different_id_survives(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            for mid in ("om_same", "om_same", "om_other"):
                msg = _message(mid, "hi")
                bridge_inbound.append_message(state, "bot", msg, raw_text="hi", text="hi")
            rows = bridge_inbound.read_records(state, "bot")
        self.assertEqual([row["message_id"] for row in rows], ["om_same", "om_other"])

    def test_concurrent_appends_are_complete_and_bad_line_does_not_hide_later_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)

            def write(i):
                msg = _message(f"om_{i}", f"message-{i}")
                bridge_inbound.append_message(state, "bot", msg, raw_text=msg.content_text,
                                              text=msg.content_text)

            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(write, range(60)))
            path = bridge_inbound.ledger_path(state, "bot")
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("{torn-json\n")
                handle.write(json.dumps(bridge_inbound.build_record(
                    "bot", _message("om_after", "after"), raw_text="after", text="after"
                ), ensure_ascii=False) + "\n")
            rows = bridge_inbound.read_records(state, "bot")
        self.assertEqual(len(rows), 61)
        self.assertEqual(len({row["message_id"] for row in rows}), 61)
        self.assertIn("om_after", {row["message_id"] for row in rows})


class TuiTextHandoffTests(unittest.TestCase):
    def test_numbered_multiline_below_hard_limit_stays_inline_without_a_file(self):
        body = ("6. 录制与存储\r\n• 云台 ± 10°：“完整原文” 😀\n" * 250)[:5716]
        expected = body.replace("\r\n", "\n").replace("\r", "\n")
        self.assertLess(feishu_bridge._cmdline_units(expected), feishu_bridge.INLINE_HARD_LIMIT_CHARS)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(feishu_bridge, "STATE_DIR", Path(tmp)):
            self.assertEqual(feishu_bridge._prepare_tui_text("unit", "om_list", body), (expected, ""))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_plain_single_line_stays_inline_without_a_file(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(feishu_bridge, "STATE_DIR", Path(tmp)):
            self.assertEqual(feishu_bridge._prepare_tui_text("unit", "om_short", "继续检查"), ("继续检查", ""))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_emoji_and_tab_and_controls_are_sanitized_inline_without_a_file(self):
        raw = (
            "1. 原文 📄\r\n"
            "col1\tcol2\tcol3\n"
            "› 6. 录制与存储\n"
            "> 2. 引用编号\n"
            "> 普通引用保留\n"
            "行内符号 A › B 保留\n"
            "控制符\x03\x04\x00\x1a\x1b[31m红字\x1b[0m\x1b[201~后文\x1b尾"
        )
        expected = (
            "1. 原文 📄\n"
            "col1    col2    col3\n"
            "· 6. 录制与存储\n"
            "· 2. 引用编号\n"
            "> 普通引用保留\n"
            "行内符号 A › B 保留\n"
            "控制符红字后文尾"
        )
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(feishu_bridge, "STATE_DIR", Path(tmp)):
            got, reason = feishu_bridge._prepare_tui_text("unit", "om_sanitize", raw)
            self.assertEqual(reason, "")
            self.assertEqual(got, expected)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            ctrl_only, ctrl_reason = feishu_bridge._prepare_tui_text("unit", "om_ctrl_only", "\x03\x1b[201~")
            self.assertEqual(ctrl_reason, "")
            self.assertEqual(ctrl_only, "[已过滤终端控制字符]")

    def test_failed_save_on_extreme_overflow_never_returns_partial_handoff(self):
        oversized = "超极限文本\n" * 6500
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(feishu_bridge, "STATE_DIR", Path(tmp)), \
                mock.patch.object(Path, "write_bytes", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(RuntimeError, "没有截断提交"):
                feishu_bridge._prepare_tui_text("unit", "om_full", oversized)

    def test_all_runtimes_keep_up_to_35k_inline_and_overflow_with_preview(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(feishu_bridge, "STATE_DIR", Path(tmp)), \
                mock.patch.object(feishu_bridge.sys, "platform", "win32"):
            big_inline = "保留原文\t分段😀\n" * 2400
            self.assertLessEqual(feishu_bridge._cmdline_units(feishu_bridge.sanitize_tui_text(big_inline)),
                                 feishu_bridge.INLINE_HARD_LIMIT_CHARS)
            for bot in ({"profile": "cxp"}, {"agent": "agy"}, {"agent": "claude"}, {"agent": "kimi"}):
                got, reason = feishu_bridge._prepare_tui_text("unit", "om_35k_ok", big_inline, runtime_bot=bot)
                self.assertEqual(reason, "")
                self.assertEqual(got, feishu_bridge.sanitize_tui_text(big_inline))
                self.assertNotIn("[桥转交]", got)
            self.assertEqual(list(Path(tmp).iterdir()), [])

            extreme = "极端超长文本段落😀\n" * 3800
            self.assertGreater(feishu_bridge._cmdline_units(extreme), feishu_bridge.INLINE_HARD_LIMIT_CHARS)
            pointer, reason = feishu_bridge._prepare_tui_text("unit", "om_extreme", extreme, runtime_bot={"profile": "cxp"})
            self.assertTrue(reason)
            self.assertNotIn("[桥转交]", pointer)
            saved = next(path for path in Path(tmp).glob("*.txt") if path.as_posix() in pointer)
            self.assertEqual(saved.read_bytes(), extreme.encode("utf-8"))
            self.assertIn(feishu_bridge.sanitize_tui_text(extreme)[:400], pointer)

    def test_cron_stays_inline_for_normal_long_prompts_and_preserves_route_on_overflow(self):
        import bridge_cron
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(feishu_bridge, "STATE_DIR", Path(tmp)), \
                mock.patch.object(feishu_bridge.agent_runtime, "uses_app_server", return_value=True):
            normal_long = "定时任务正文\t含制表符😀\n\n" * 600
            job_ok = dict(name="hourly", bot="unit", prompt=normal_long)
            marker_ok = bridge_cron._marker(job_ok, stamp="2026-12-08 01:00", runtime_bot={"profile": "cxp"})
            self.assertEqual(list(Path(tmp).iterdir()), [])
            self.assertIn("定时任务正文    含制表符😀", marker_ok)
            self.assertIn("from=cron:hourly to=unit via=定时 route=p2a mid=cron:hourly:2026-12-08T01:00", marker_ok)

            extreme = "极端长定时任务😀\n\n" * 4000
            job_big = dict(name="nightly", bot="unit", prompt=extreme)
            marker = bridge_cron._marker(job_big, stamp="2026-12-08 02:00", runtime_bot={"profile": "cxp"})
            saved = next(Path(tmp).glob("bridge-inbox-unit-*.txt"))
            self.assertEqual(saved.read_bytes(), extreme.strip().encode("utf-8"))
            self.assertIn(saved.as_posix(), marker)
            self.assertIn("极端长定时任务😀", marker)
            self.assertIn("from=cron:nightly to=unit via=定时 route=p2a mid=cron:nightly:2026-12-08T02:00", marker)
            self.assertEqual(marker, bridge_cron._marker(job_big, stamp="2026-12-08 02:00", runtime_bot={"profile": "cxp"}))
            bridge_cron._marker(dict(job_big, prompt=extreme + "changed"), stamp="2026-12-08 02:00",
                                runtime_bot={"profile": "cxp"})
            self.assertEqual(saved.read_bytes(), extreme.strip().encode("utf-8"))
            self.assertEqual(len(list(Path(tmp).glob("bridge-inbox-unit-*.txt"))), 2)


if __name__ == "__main__":
    unittest.main()
