import json
import sys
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
                        "chat_id": "oc_x", "msg_type": "text", "deleted": False,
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


if __name__ == "__main__":
    unittest.main()
