import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import feishu_oauth_auto as oa
import send_as_user_web as web_send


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
            with mock.patch("shutil.which", return_value="browser-act"):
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

    def test_discover_refuses_silent_chrome_direct_fallback_by_default(self):
        sample = 'id=direct_local_1 name="link16-feishu-scope-audit" type=chrome-direct state=idle\n'
        with mock.patch.object(web_send, "run_cmd", return_value=(0, sample, "")), \
             mock.patch("shutil.which", return_value="browser-act"):
            blocked = web_send.discover_chrome_direct_browser("browser-act")
            explicit = web_send.discover_chrome_direct_browser("browser-act", allow_chrome_direct=True)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["blocked_type"], "chrome-direct")
        self.assertIn("refusing silent fallback", blocked["error"])
        self.assertTrue(explicit["ok"])
        self.assertEqual(explicit["browser_id"], "direct_local_1")

    def test_detect_oauth_wall_classifies_compliance_walls(self):
        self.assertEqual(
            oa.detect_oauth_wall(
                "https://accounts.feishu.cn/accounts/page/login?app_id=12&force_login=true&no_trap=1",
                "登录",
            ),
            "force_login",
        )
        self.assertEqual(
            oa.detect_oauth_wall("https://accounts.feishu.cn/accounts/page/login?app_id=12", "Sign in"),
            "accounts_login",
        )
        self.assertEqual(
            oa.detect_oauth_wall("https://example.com/verify", "请完成滑块验证安全验证"),
            "captcha_or_mfa",
        )
        self.assertEqual(
            oa.detect_oauth_wall("https://open.feishu.cn/app", "扫码登录 飞书"),
            "qr_or_signin",
        )
        self.assertIsNone(
            oa.detect_oauth_wall(
                "https://accounts.feishu.cn/accounts/security/page/",
                "飞书账号安全中心 你好，朱镇 两步验证 安全设置 登录设备",
            )
        )

    def test_check_auto_browser_rejects_error_shell_false_positive(self):
        error_snap = json.dumps({
            "url": "https://n8r2cr07gk.feishu.cn/next/messenger/",
            "title": "飞书",
            "len": 5,
            "txt": "Error",
        })
        with mock.patch.object(web_send, "browser_act_bin", return_value="browser-act"), \
             mock.patch.object(
                 oa,
                 "_resolve_standalone_browser",
                 return_value={"ok": True, "browser_id": "chrome_local_1", "name": "link16-feishu-auto", "type": "chrome"},
             ), \
             mock.patch.object(oa, "_open_or_navigate", return_value=(True, "")), \
             mock.patch("time.sleep", return_value=None), \
             mock.patch.object(web_send, "run_cmd", return_value=(0, error_snap, "")):
            res = oa.check_auto_browser(check_open_console=False)
        self.assertFalse(res["ok"])
        self.assertFalse(res["logged_in"])
        self.assertEqual(res["wall_reason"], "error_shell")
        self.assertIn("recovery_commands", res)

    def test_check_auto_browser_accepts_verified_accounts_and_open_console(self):
        acc_snap = json.dumps({
            "url": "https://accounts.feishu.cn/accounts/security/page/",
            "title": "飞书账号安全中心",
            "len": 200,
            "txt": "飞书账号安全中心 你好，朱镇 欢迎来到账号安全中心，你可以在这里配置你的 OBSBOT寻影 账号安全设置，查看登录设备与近期操作记录详情",
        })
        open_snap = json.dumps({
            "url": "https://open.feishu.cn/app",
            "title": "开发者后台 - 飞书开放平台",
            "len": 260,
            "txt": "开发者后台 创建飞书智能体应用 企业自建应用 商店应用 OBSBOT寻影提示：应用仅供本企业内部使用，支持创建企业自建应用与权限配置查看操作说明文本填充",
        })
        eval_returns = [(0, acc_snap, ""), (0, open_snap, ""), (0, "", "")]
        with mock.patch.object(web_send, "browser_act_bin", return_value="browser-act"), \
             mock.patch.object(
                 oa,
                 "_resolve_standalone_browser",
                 return_value={"ok": True, "browser_id": "chrome_local_1", "name": "link16-feishu-auto", "type": "chrome"},
             ), \
             mock.patch.object(oa, "_open_or_navigate", return_value=(True, "")), \
             mock.patch("time.sleep", return_value=None), \
             mock.patch.object(web_send, "run_cmd", side_effect=eval_returns):
            res = oa.check_auto_browser(expected_user="朱镇", check_open_console=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["logged_in"])
        self.assertIsNone(res["wall_reason"])

    def test_approve_single_fails_fast_on_force_login_without_clicking(self):
        wall_snap = json.dumps({
            "url": "https://accounts.feishu.cn/accounts/page/login?app_id=12&force_login=true&no_trap=1",
            "title": "飞书登录",
            "len": 60,
            "txt": "扫码登录 飞书",
        })
        calls = []

        def fake_run(cmd, timeout=25, stdin_text=None):
            calls.append(cmd)
            return 0, wall_snap, ""

        with mock.patch.object(oa, "_open_or_navigate", return_value=(True, "")), \
             mock.patch("time.sleep", return_value=None), \
             mock.patch.object(web_send, "run_cmd", side_effect=fake_run):
            opened, res = oa.approve_single_in_session(
                "browser-act",
                "chrome_local_1",
                "sess-1",
                False,
                url="https://accounts.feishu.cn/oauth/v1/device/verify?flow_id=x",
                expected_tenant="",
                expected_user="朱镇",
                bot="tb26-baseball-8",
                device_code="dc_1",
            )
        self.assertTrue(opened)
        self.assertFalse(res["ok"])
        self.assertEqual(res["blocked_by"], "force_login")
        self.assertEqual(len(calls), 1)
        self.assertFalse(any("click" in c for c in calls))

    def test_managed_browsers_lists_standalone_vs_legacy_and_registers_safely(self):
        sample = (
            'id=direct_local_1 name="link16-feishu-scope-audit" type=chrome-direct state=idle\n'
            'id=chrome_local_1 name="link16-feishu-auto" type=chrome state=idle\n'
            'id=chrome_local_2 name="footballia-match-video" type=chrome state=idle\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / "managed-browsers.local.json"
            with mock.patch.object(web_send, "run_cmd", return_value=(0, sample, "")), \
                 mock.patch("shutil.which", return_value="browser-act"):
                listed = oa.list_managed_browsers(ba_path="browser-act", state_path=reg_path)
                bad_reg = oa.register_managed_browser(
                    name="my-chrome-direct",
                    purpose="bad",
                    ba_path="browser-act",
                    state_path=reg_path,
                )
                reg_apply = oa.register_managed_browser(
                    name="footballia-match-video",
                    purpose="Footballia match video download",
                    probe_url="https://footballia.net/",
                    apply=True,
                    ba_path="browser-act",
                    state_path=reg_path,
                )
                listed_after = oa.list_managed_browsers(ba_path="browser-act", state_path=reg_path)
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["managed_count"], 2)
        self.assertEqual(listed["legacy_chrome_direct_count"], 1)
        self.assertTrue(listed["legacy_chrome_direct"][0]["popup_risk"])
        self.assertFalse(bad_reg["ok"])
        self.assertTrue(reg_apply["ok"])
        self.assertFalse(reg_apply["created"])
        fb_row = next(r for r in listed_after["managed_standalone"] if r["name"] == "footballia-match-video")
        self.assertEqual(fb_row["role"], "Footballia match video download")
        self.assertTrue(fb_row["registered"])


if __name__ == "__main__":
    unittest.main()
