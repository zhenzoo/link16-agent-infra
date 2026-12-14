import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import feishu_oauth_keepalive as ka
import send_as_user_web as web_send
import user_text


class TestFeishuOAuthKeepalive(unittest.TestCase):
    def test_classify_user_identity_expired_refreshable_healthy(self):
        now = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)

        c_missing = ka.classify_user_identity(
            {"status": "missing", "available": False, "message": "refresh token expired"},
            now=now,
        )
        self.assertEqual(c_missing["classification"], "expired")

        c_needs = ka.classify_user_identity(
            {
                "status": "needs_refresh",
                "available": True,
                "message": "User identity: access token expired, refreshable",
                "refreshExpiresAt": "2026-12-15T03:00:00Z",
                "scope": "offline_access auth:user.id:read",
            },
            now=now,
        )
        self.assertEqual(c_needs["classification"], "refreshable")
        self.assertTrue(c_needs["has_offline_access"])

        c_near = ka.classify_user_identity(
            {
                "status": "ready",
                "available": True,
                "refreshExpiresAt": "2026-12-17T06:00:00Z",
                "scope": "offline_access",
            },
            now=now,
            refresh_within_hours=120.0,
        )
        self.assertEqual(c_near["classification"], "refreshable")

        c_healthy = ka.classify_user_identity(
            {
                "status": "ready",
                "available": True,
                "refreshExpiresAt": "2026-12-21T06:00:00Z",
                "scope": "offline_access",
            },
            now=now,
            refresh_within_hours=120.0,
        )
        self.assertEqual(c_healthy["classification"], "healthy")

        c_past = ka.classify_user_identity(
            {
                "status": "ready",
                "available": True,
                "refreshExpiresAt": "2026-12-13T06:00:00Z",
            },
            now=now,
        )
        self.assertEqual(c_past["classification"], "expired")

    def test_refresh_bot_oauth_calls_official_user_info_and_verifies_extension(self):
        now = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
        before_json = json.dumps({
            "appId": "cli_test",
            "identities": {
                "user": {
                    "status": "needs_refresh",
                    "available": True,
                    "userName": "朱镇",
                    "scope": "offline_access auth:user.id:read",
                    "refreshExpiresAt": "2026-12-15T03:00:00Z",
                }
            },
        })
        api_json = json.dumps({"ok": True, "identity": "user", "data": {"name": "朱镇"}})
        after_json = json.dumps({
            "appId": "cli_test",
            "identities": {
                "user": {
                    "status": "ready",
                    "available": True,
                    "userName": "朱镇",
                    "scope": "offline_access auth:user.id:read",
                    "refreshExpiresAt": "2026-12-21T06:00:00Z",
                }
            },
        })
        calls = []

        def fake_run(cmd, timeout=25, stdin_text=None):
            calls.append(cmd)
            if len(calls) == 1:
                return 0, before_json, ""
            if len(calls) == 2:
                return 0, api_json, ""
            return 0, after_json, ""

        with mock.patch.object(web_send, "lark_bin", return_value="lark-cli"), \
             mock.patch.object(web_send, "run_cmd", side_effect=fake_run):
            res = ka.refresh_bot_oauth("demo-bot", now=now)

        self.assertTrue(res["ok"])
        self.assertEqual(res["status_before"], "needs_refresh")
        self.assertEqual(res["status_after"], "ready")
        self.assertGreater(res["extended_hours"], 140.0)
        self.assertEqual(
            calls[1],
            ["lark-cli", "--profile", "demo-bot", "api", "GET", "/open-apis/authen/v1/user_info", "--as", "user"],
        )

    def test_run_keepalive_dry_run_never_refreshes_or_sends_alert(self):
        now = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
        statuses = {
            "bot-a": {
                "bot": "bot-a",
                "ok": True,
                "status": "needs_refresh",
                "classification": "refreshable",
                "user_name": "朱镇",
            },
            "bot-b": {
                "bot": "bot-b",
                "ok": False,
                "status": "missing",
                "classification": "expired",
                "user_name": "朱镇",
            },
        }
        sender = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(ka, "inspect_bot_oauth", side_effect=lambda b, **kw: statuses[b]), \
                 mock.patch.object(ka, "refresh_bot_oauth") as m_ref:
                res = ka.run_keepalive(
                    bots=["bot-a", "bot-b"],
                    apply=False,
                    notify_bot="bot-a",
                    status_path=Path(tmp) / "status.json",
                    alert_state_path=Path(tmp) / "alert.json",
                    now=now,
                    alert_sender=sender,
                )
        m_ref.assert_not_called()
        sender.assert_not_called()
        self.assertEqual(res["mode"], "DRY_RUN")
        self.assertEqual(res["planned_refresh_bots"], ["bot-a"])
        self.assertEqual(res["expired_bots"], ["bot-b"])
        self.assertTrue(res["alert"]["needed"])
        self.assertFalse(res["alert"]["sent"])
        self.assertIn("bot-b", res["alert"]["preview"])

    def test_run_keepalive_apply_merges_alert_and_respects_cooldown(self):
        now = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
        statuses = {
            "bot-alive": {
                "bot": "bot-alive",
                "ok": True,
                "status": "needs_refresh",
                "classification": "refreshable",
                "user_name": "朱镇",
            },
            "bot-exp1": {
                "bot": "bot-exp1",
                "ok": False,
                "status": "missing",
                "classification": "expired",
                "user_name": "朱镇",
            },
            "bot-exp2": {
                "bot": "bot-exp2",
                "ok": False,
                "status": "missing",
                "classification": "expired",
                "user_name": "朱镇",
            },
        }
        sent_messages = []

        def fake_sender(bot, text):
            sent_messages.append((bot, text))
            return {"ok": True, "message_id": "om_alert_1"}

        with tempfile.TemporaryDirectory() as tmp:
            status_p = Path(tmp) / "status.json"
            alert_p = Path(tmp) / "alert.json"
            with mock.patch.object(ka, "inspect_bot_oauth", side_effect=lambda b, **kw: statuses[b]), \
                 mock.patch.object(ka, "refresh_bot_oauth", return_value={"bot": "bot-alive", "ok": True}), \
                 mock.patch.object(
                     ka.oauth_auto,
                     "check_auto_browser",
                     return_value={"ok": False, "logged_in": False, "wall_reason": "force_login"},
                 ):
                r1 = ka.run_keepalive(
                    bots=["bot-alive", "bot-exp1", "bot-exp2"],
                    apply=True,
                    check_browser=True,
                    notify_bot="bot-alive",
                    alert_cooldown_hours=24.0,
                    status_path=status_p,
                    alert_state_path=alert_p,
                    now=now,
                    alert_sender=fake_sender,
                )
                r2 = ka.run_keepalive(
                    bots=["bot-alive", "bot-exp1", "bot-exp2"],
                    apply=True,
                    check_browser=True,
                    notify_bot="bot-alive",
                    alert_cooldown_hours=24.0,
                    status_path=status_p,
                    alert_state_path=alert_p,
                    now=now,
                    alert_sender=fake_sender,
                )

            self.assertEqual(r1["refreshed_bots"], ["bot-alive"])
            self.assertTrue(r1["alert"]["sent"])
            self.assertEqual(len(sent_messages), 1)
            self.assertIn("bot-exp1, bot-exp2", sent_messages[0][1])
            self.assertIn("force_login", sent_messages[0][1])
            self.assertTrue(r2["alert"]["suppressed"])
            self.assertFalse(r2["alert"]["sent"])
            self.assertTrue(status_p.is_file())
            user_text.require_text(sent_messages[0][1])

    def test_install_keepalive_task_dry_run_and_validation(self):
        bad = ka.install_keepalive_task(daily_at="25:99", apply=False)
        self.assertFalse(bad["ok"])

        plan = ka.install_keepalive_task(daily_at="09:30", notify_bot="tb26-link16", apply=False)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["mode"], "DRY_RUN")
        self.assertIn("run --apply --check-browser --notify-bot tb26-link16", plan["arguments"])


if __name__ == "__main__":
    unittest.main()
