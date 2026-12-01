#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import send_as_user_web as mod  # noqa: E402


class TestSendAsUserWeb(unittest.TestCase):
    def test_header_matches_dm_rejects_group_with_count(self):
        headers = [{"t": "示例项目群 (20)\nChat\nDocs"}]
        ok, _ = mod.header_matches_target(headers, target_name="示例项目群", target_type="dm")
        self.assertFalse(ok)

    def test_header_matches_dm_accepts_english_or_chinese_name(self):
        headers = [{"t": "Ava\nSimple. Real. Results\n产品\nChat"}]
        ok, matched = mod.header_matches_target(headers, target_name="Ava(测试甲)", target_type="dm")
        self.assertTrue(ok)
        self.assertEqual(matched, "Ava")

    def test_header_matches_dm_with_fullwidth_parentheses_and_rejects_partial_prefix(self):
        headers = [{"t": "白雨茜（BITEX1）\n音频算法\n消息\n文件"}]
        ok, matched = mod.header_matches_target(headers, target_name="白雨茜", target_type="dm")
        self.assertTrue(ok)
        self.assertEqual(matched, "白雨茜（BITEX1）")
        ok_partial, _ = mod.header_matches_target(headers, target_name="白雨", target_type="dm")
        self.assertFalse(ok_partial)

    def test_header_matches_group_accepts_group_title(self):
        headers = [{"t": "示例方案确认群 (12)\nChat\nDocs"}]
        ok, _ = mod.header_matches_target(headers, target_name="示例方案确认群", target_type="group")
        self.assertTrue(ok)

    def test_parse_readback_match_verifies_user_message(self):
        raw = json.dumps({
            "ok": True,
            "data": {
                "messages": [
                    {
                        "message_id": "om_test_100",
                        "chat_id": "oc_x",
                        "msg_type": "text",
                        "deleted": False,
                        "message_position": "100",
                        "message_app_link": "https://applink.feishu.cn/client/chat/open?openChatId=oc_x&position=100",
                        "create_time": "2026-11-23 14:16",
                        "content": "测试甲你好，这是一条 Link16 自动发消息联调测试",
                        "sender": {"id": "ou_owner", "name": "测试发送人", "sender_type": "user", "is_agent": False},
                    }
                ]
            },
        })
        body = "测试甲你好，这是一条 Link16 自动发消息联调测试"
        identity = dict(owner="ou_owner", chat="oc_x", after=99)
        rb = mod.parse_readback_match(raw, body, **identity)
        self.assertFalse(mod.parse_readback_match(raw, body + "（改稿）", **identity)["verified"])
        self.assertFalse(mod.parse_readback_match(raw, body, **dict(identity, after=100))["verified"])
        self.assertFalse(mod.parse_readback_match(raw, body, **dict(identity, owner="ou_other"))["verified"])
        self.assertTrue(rb["verified"])
        self.assertEqual(rb["message_id"], "om_test_100")
        self.assertFalse(rb["is_agent"])

    def test_dry_run_never_launches_browser(self):
        with mock.patch.object(mod, "discover_chrome_direct_browser", return_value={"ok": True, "browser_id": "direct_test_1"}):
            with mock.patch.object(mod, "run_cmd") as m_run:
                res = mod.send_via_feishu_web(
                    target_name="测试甲",
                    target_type="dm",
                    text="测试消息",
                    bot="demo-link16",
                    chat_id="oc_test",
                    apply=False,
                )
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "DRY_RUN")
        self.assertFalse(res["sent"])
        m_run.assert_not_called()

    def test_file_only_dry_run_validates_multiple_files_and_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "篮球-短哨声.wav"
            p2 = Path(tmp) / "足球-长哨声.wav"
            p1.write_bytes(b"RIFF1234")
            p2.write_bytes(b"RIFF567890")
            with mock.patch.object(mod, "discover_chrome_direct_browser", return_value={"ok": True, "browser_id": "chrome_auto_1"}):
                with mock.patch.object(mod, "run_cmd") as m_run:
                    res = mod.send_via_feishu_web(
                        target_name="白雨茜",
                        target_type="dm",
                        text="",
                        files=(str(p1), str(p2)),
                        bot="tb26-link16",
                        chat_id="oc_target",
                        apply=False,
                    )
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "DRY_RUN")
        self.assertEqual(res["file_count"], 2)
        self.assertEqual([f["name"] for f in res["files"]], ["篮球-短哨声.wav", "足球-长哨声.wav"])
        self.assertEqual([f["size_bytes"] for f in res["files"]], [8, 10])
        self.assertEqual(res["text"], "")
        m_run.assert_not_called()

    def test_missing_empty_or_no_payload_rejected_before_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.wav"
            empty = Path(tmp) / "empty.wav"
            empty.write_bytes(b"")
            with mock.patch.object(mod, "run_cmd") as m_run:
                r_missing = mod.send_via_feishu_web(
                    target_name="白雨茜", target_type="dm", files=(str(missing),), bot="tb26-link16", apply=False
                )
                r_empty = mod.send_via_feishu_web(
                    target_name="白雨茜", target_type="dm", files=(str(empty),), bot="tb26-link16", apply=False
                )
                r_none = mod.send_via_feishu_web(
                    target_name="白雨茜", target_type="dm", text="", files=(), bot="tb26-link16", apply=False
                )
        self.assertFalse(r_missing["ok"])
        self.assertIn("not found", r_missing["error"])
        self.assertFalse(r_empty["ok"])
        self.assertIn("empty", r_empty["error"])
        self.assertFalse(r_none["ok"])
        m_run.assert_not_called()

    def test_parse_file_readback_matches_multi_file_and_rejects_wrong_owner_or_missing(self):
        raw = json.dumps({
            "ok": True,
            "data": {
                "messages": [
                    {
                        "message_id": "om_f3",
                        "chat_id": "oc_target",
                        "msg_type": "file",
                        "deleted": False,
                        "message_position": "129",
                        "message_app_link": "https://applink.feishu.cn/client/chat/open?openChatId=oc_target&position=129",
                        "create_time": "2026-12-01 18:57",
                        "content": '<file key="file_v3_c" name="美式橄榄球-Fox40哨声-三状态-60秒.wav"/>',
                        "sender": {"id": "ou_owner", "name": "朱镇", "sender_type": "user", "is_agent": False},
                    },
                    {
                        "message_id": "om_f2",
                        "chat_id": "oc_target",
                        "msg_type": "file",
                        "deleted": False,
                        "message_position": "128",
                        "message_app_link": "https://applink.feishu.cn/client/chat/open?openChatId=oc_target&position=128",
                        "create_time": "2026-12-01 18:57",
                        "content": '<file key="file_v3_b" name="篮球-短哨声-三状态-60秒.wav"/>',
                        "sender": {"id": "ou_owner", "name": "朱镇", "sender_type": "user", "is_agent": False},
                    },
                    {
                        "message_id": "om_f1",
                        "chat_id": "oc_target",
                        "msg_type": "audio",
                        "deleted": False,
                        "message_position": "127",
                        "message_app_link": "https://applink.feishu.cn/client/chat/open?openChatId=oc_target&position=127",
                        "create_time": "2026-12-01 18:57",
                        "content": '<file key="file_v3_a" name="足球-长哨声-三状态-60秒.wav"/>',
                        "sender": {"id": "ou_owner", "name": "朱镇", "sender_type": "user", "is_agent": False},
                    },
                ]
            },
        })
        expected = [
            "篮球-短哨声-三状态-60秒.wav",
            "足球-长哨声-三状态-60秒.wav",
            "美式橄榄球-Fox40哨声-三状态-60秒.wav",
        ]
        ok_res = mod.parse_file_readback_matches(raw, expected, owner="ou_owner", chat="oc_target", after=126)
        self.assertTrue(ok_res["verified"])
        self.assertEqual(ok_res["matched_count"], 3)
        self.assertEqual(ok_res["missing_files"], [])
        self.assertEqual(ok_res["message_ids"], ["om_f2", "om_f1", "om_f3"])

        miss_res = mod.parse_file_readback_matches(raw, expected + ["第四份.wav"], owner="ou_owner", chat="oc_target", after=126)
        self.assertFalse(miss_res["verified"])
        self.assertEqual(miss_res["missing_files"], ["第四份.wav"])

        wrong_owner = mod.parse_file_readback_matches(raw, expected, owner="ou_other", chat="oc_target", after=126)
        self.assertFalse(wrong_owner["verified"])

        old_pos = mod.parse_file_readback_matches(raw, expected, owner="ou_owner", chat="oc_target", after=127)
        self.assertFalse(old_pos["verified"])
        self.assertEqual(old_pos["missing_files"], ["足球-长哨声-三状态-60秒.wav"])

    def test_cli_main_allows_file_only_without_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "clip1.wav"
            p2 = Path(tmp) / "clip2.wav"
            p1.write_bytes(b"abc")
            p2.write_bytes(b"defg")
            argv = [
                "send_as_user_web.py",
                "--bot", "tb26-link16",
                "--target-name", "白雨茜",
                "--target-type", "dm",
                "--chat-id", "oc_target",
                "--file", str(p1),
                "--file", str(p2),
            ]
            buf = io.StringIO()
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(mod, "discover_chrome_direct_browser", return_value={"ok": True, "browser_id": "chrome_auto_1"}), \
                 mock.patch.object(sys, "stdout", buf):
                rc = mod.main()
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertEqual(out["file_count"], 2)
            self.assertFalse(out["sent"])


if __name__ == "__main__":
    unittest.main()
