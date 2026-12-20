import json
from pathlib import Path
import sqlite3
import sys
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import browser_session as bs
import feishu_oauth_auto as oa
import registration_tenant as tenant


@pytest.mark.parametrize("site", [
    "http://example.com", "https://a@b.com", "https://example.com:444/",
    "https://example.com?secret", "https://example.com/#a", "https://example.com/\n",
    "https://example.com/../", "https://example.com/*", "file:///tmp", "chrome://quit",
])
def test_reject_unsafe_launch(site):
    with pytest.raises(ValueError):
        bs.target(site)


def test_rank_without_leaking_profile_or_query(tmp_path, monkeypatch):
    rows = []
    for i, host in enumerate(("example.com.evil.org", "example.com", "example.com")):
        path = tmp_path / f"Profile {i}"
        path.mkdir()
        cx = sqlite3.connect(path / "History")
        cx.execute("CREATE TABLE urls(url,last_visit_time,visit_count)")
        part = "app" if i != 1 else "docs"
        cx.execute("INSERT INTO urls VALUES(?,?,?)",
                   (f"https://{host}/{part}?private", 12999999999999999 - i, 2))
        cx.commit()
        cx.close()
        rows.append(bs.Profile("Chrome", Path("chrome.exe"), path))
    monkeypatch.setattr(bs, "profiles", lambda: rows)
    with mock.patch.object(bs.subprocess, "Popen") as launch:
        data = bs.discover("https://example.com/app")
        assert [item["site_match"] for item in data["candidates"]] == [True, True, False]
        assert "private" not in json.dumps(data) and "Profile" not in json.dumps(data)
        assert not bs.discover("https://example.com/app", launch=True, index=0)["ok"]
        launch.assert_not_called()
        assert not bs.discover("https://example.com/app", launch=True)["identity_verified"]
        assert launch.call_args.args[0][1] == "--profile-directory=Profile 2"


def test_healthy_no_gui_and_failed_fallback_never_claims_login():
    with mock.patch.object(oa, "check_auto_browser") as check, mock.patch.object(bs, "discover") as find:
        check.return_value = {"logged_in": True}
        assert oa.recover_session(apply=True, expected_user="A")["ok"]
        check.return_value = {"wall_reason": "captcha_or_mfa"}
        assert not oa.recover_session(apply=True, expected_user="A")["ok"]
        find.assert_not_called()
        check.return_value = {"wall_reason": "accounts_login"}
        find.return_value = {"ok": True, "identity_verified": False}
        assert not oa.recover_session(apply=True, index=2, expected_user="A")["ok"]
        find.assert_called_once_with(oa.DEFAULT_OPEN_CONSOLE_URL, launch=True, index=2)


def test_consent_confusable_apps_and_origins():
    for i in range(10000):
        app = f"tb25-lab-{i}"
        page = f"Alice\n{app}0\nAuthorize"
        assert not oa.verify_consent_identity(page, expected_user="Alice", expected_app=app)[0]
        assert not oa.trusted_consent(f"https://accounts.feishu.cn.attacker{i}.com/login")
    assert oa.trusted_consent("https://accounts.feishu.cn/oauth/v1/device/verify")
    assert not oa.trusted_consent("https://accounts.feishu.cn@other.com")


def test_redirect_cannot_trigger_click():
    with mock.patch.object(oa, "_open_or_navigate", return_value=(True, "")), \
         mock.patch.object(oa, "_wait_for_consent", return_value=("", "Alice\ndemo\nAuthorize", "https://example.com", None)), \
         mock.patch.object(oa.web_send, "run_cmd") as execute:
        _, result = oa.approve_single_in_session("ba", "browser", "s", False,
            url="https://accounts.feishu.cn/oauth/v1/device/verify",
            expected_tenant="", expected_user="Alice", expected_app="demo")
        assert not result["ok"]
        execute.assert_not_called()


def test_registration_uses_next_candidate_only_after_readback():
    first, second = mock.Mock(family="Chrome"), mock.Mock(family="Edge")
    wrong = {"window": 7, "path": "/app", "organization": "other"}
    right = dict(wrong, window=11, organization="target")
    browser = tenant.RegistrationBrowser({"organization": "target"}, lambda: None)
    with mock.patch.object(bs, "candidates", return_value=[(1, first), (0, second)]), \
         mock.patch.object(tenant, "browser_pages", side_effect=[[], [wrong], [], [wrong], [right]]), \
         mock.patch.object(tenant.time, "sleep"), \
         mock.patch.object(tenant.time, "monotonic", side_effect=[0, 1, 14, 15]):
        browser.select_console()
    assert browser.window == 11
    first.launch.assert_called_once_with(tenant.CONSOLE)
    second.launch.assert_called_once_with(tenant.CONSOLE)
