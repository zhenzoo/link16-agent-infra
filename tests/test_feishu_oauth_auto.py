import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import feishu_oauth_auto as oa  # noqa: E402
import send_as_user_web as web_send  # noqa: E402


class TestFeishuOAuthAuto(unittest.TestCase):
    def test_filter_self_serve_scopes_blocks_level4_and_keeps_level3(self):
        allowed, blocked = oa.filter_self_serve_scopes([
            "approval:instance:read",
            "spark:app:read",
            "im:message.send_as_user",
            "attendance:task:readonly",
            "okr:okr:readonly",
            "offline_access",
        ])
        self.assertIn("approval:instance:read", allowed)
        self.assertIn("spark:app:read", allowed)
        self.assertIn("offline_access", allowed)
        self.assertIn("im:message.send_as_user", blocked)
        self.assertIn("attendance:task:readonly", blocked)
        self.assertIn("okr:okr:readonly", blocked)

    def test_verify_consent_identity_checks_tenant_user_and_already_authorized(self):
        ok, why = oa.verify_consent_identity(
            "demo-bot\n示例租户\n张三\nAuthorize",
            expected_tenant="示例租户",
            expected_user="张三",
            expected_app="demo-bot",
        )
        self.assertTrue(ok)
        self.assertEqual(why, "matched")

        bad, _ = oa.verify_consent_identity(
            "OtherOrg\n陌生人\nAuthorize",
            expected_tenant="示例租户",
            expected_user="张三",
        )
        self.assertFalse(bad)

        ok2, why2 = oa.verify_consent_identity("Authorization successful", expected_tenant="示例租户", expected_user="张三")
        self.assertTrue(ok2)
        self.assertEqual(why2, "already_authorized")

        ok3, why3 = oa.verify_consent_identity("Acme Corp\nAlice\nAuthorize", expected_tenant="", expected_user="Alice")
        self.assertTrue(ok3)
        self.assertEqual(why3, "matched")

        bad_empty, reason_empty = oa.verify_consent_identity("Acme Corp\nAlice\nAuthorize", expected_tenant="", expected_user="")
        self.assertFalse(bad_empty)
        self.assertIn("identity guard", reason_empty)

    def test_get_bot_user_scopes_reads_username_field(self):
        payload = '{"identities":{"user":{"status":"ready","userName":"Alice","scope":"im:chat:read offline_access"}}}'
        with mock.patch.object(web_send, "run_cmd", return_value=(0, payload, "")):
            st, sc, uname = oa.get_bot_user_scopes("demo-bot")
        self.assertEqual(st, "ready")
        self.assertEqual(uname, "Alice")
        self.assertIn("im:chat:read", sc)

    def test_setup_auto_browser_plan_mode_for_new_user(self):
        with mock.patch.object(web_send, "browser_act_bin", return_value="browser-act"):
            with mock.patch.object(
                web_send,
                "run_cmd",
                side_effect=[
                    (0, "browser-act 2.0.2", ""),
                    (0, "No browsers found", ""),
                    (0, "local:chrome:Default  Chrome Default", ""),
                ],
            ):
                res = oa.setup_auto_browser(apply=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "PLAN")
        self.assertFalse(res["dedicated_browser_exists"])
        self.assertIn("path_a_headed_first_login", res["recommended_next_steps"])
        self.assertIn("path_b_import_existing_profile", res["recommended_next_steps"])

    def test_find_authorize_button_ignores_reject(self):
        state = (
            "[31]<button type=button />\n\tReject\n"
            "[32]<button type=button />\n\tAuthorize\n"
        )
        self.assertEqual(oa.find_authorize_button(state), "32")
        state_zh = (
            "[25]<button type=button />\n\t应用授权管理\n"
            "[35]<button type=button />\n\t拒绝\n"
            "[36]<button type=button />\n\t授权\n"
        )
        self.assertEqual(oa.find_authorize_button(state_zh), "36")

    def test_discover_prefers_dedicated_headless_link16_browser(self):
        sample = (
            'id=direct_local_1 name="link16-feishu-scope-audit" type=chrome-direct state=idle\n'
            'id=chrome_local_99 name="link16-feishu-auto" type=chrome state=idle\n'
        )
        with mock.patch.object(web_send, "run_cmd", return_value=(0, sample, "")):
            with mock.patch.object(web_send, "browser_act_bin", return_value="browser-act"):
                with mock.patch("shutil.which", return_value="browser-act"):
                    res = web_send.discover_chrome_direct_browser("browser-act")
        self.assertTrue(res["ok"])
        self.assertEqual(res["browser_id"], "chrome_local_99")
        self.assertEqual(res["type"], "chrome")


if __name__ == "__main__":
    unittest.main()
