import inspect
import unittest
from unittest.mock import MagicMock, patch

import app


class SequenceController:
    def __init__(self, states):
        self.states = list(states)
        self.index = 0

    def eval(self, _script):
        state = self.states[min(self.index, len(self.states) - 1)]
        self.index += 1
        return dict(state)

    def close(self):
        pass


class AccountStateTests(unittest.TestCase):
    def test_refresh_all_resets_errors_during_batch_without_browser_operations(self):
        active = {"id": 1, "name": "active", "status": "READY", "runtime_state": "ACTIVE",
                  "detail": "Đang tạo ảnh", "failure_count": 2, "cooldown_until": 9999999999}
        excluded = {"id": 2, "name": "excluded", "status": "LOGIN", "needs_check": True,
                    "health_issue": "LOGIN_REQUIRED", "failure_count": 3}
        disabled = {"id": 3, "name": "disabled", "status": "READY", "disabled": True}
        app.config["accounts"] = [active, excluded, disabled]
        with (
            patch.object(app, "batch_active_accounts", {1}),
            patch.object(app, "batch_available_accounts", {1}),
            patch.object(app, "open_browser") as opened,
            patch.object(app, "verify_linked_flow_account") as verified,
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
        ):
            response = app.app.test_client().post("/api/accounts/refresh-all", json={})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["refreshed"], 2)
            self.assertEqual(app.batch_active_accounts, {1})
            self.assertEqual(app.batch_available_accounts, {1})
            opened.assert_not_called()
            verified.assert_not_called()
        self.assertEqual(active["runtime_state"], "ACTIVE")
        self.assertEqual(active["detail"], "Đang tạo ảnh")
        self.assertEqual(active["cooldown_until"], 0)
        self.assertEqual(excluded["status"], "READY")
        self.assertFalse(excluded["needs_check"])
        self.assertTrue(disabled["disabled"])

    def test_redirected_google_login_is_selected_and_shown_as_needs_login(self):
        account = {"id": 99, "status": "READY"}
        login = {"id": "login", "type": "page", "url": "https://accounts.google.com/v3/signin/identifier"}
        controller = SequenceController([{"loginRequired": True, "authenticated": False}])
        with (patch.object(app, "targets", return_value=[login]),
              patch.object(app, "open_flow_controller", return_value=controller) as opened,
              patch.object(app, "poll_flow_account_state", return_value=controller.states[0])):
            ok, _ = app.verify_linked_flow_account(account)
        self.assertFalse(ok)
        opened.assert_called_once_with(account, login)
        self.assertEqual(account["health_issue"], "LOGIN_REQUIRED")
        self.assertEqual(app.public_account(account)["display_status"], "CẦN ĐĂNG NHẬP")

    def test_login_challenge_is_check_instead_of_login(self):
        account = {"id": 99, "status": "READY"}
        challenge = {"type": "page", "url": "https://accounts.google.com/v3/signin/challenge/pwd"}
        with (patch.object(app, "targets", return_value=[challenge]),
              patch.object(app, "open_flow_controller", return_value=SequenceController([])),
              patch.object(app, "poll_flow_account_state", return_value={"verificationRequired": True})):
            ok, _ = app.verify_linked_flow_account(account)
        self.assertFalse(ok)
        self.assertEqual(app.public_account(account)["display_status"], "CẦN XÁC MINH")

    def test_cleanup_preserves_login_tab(self):
        login = {"id": "login", "type": "page", "url": "https://accounts.google.com/ServiceLogin"}
        with patch.object(app, "targets", return_value=[login]):
            self.assertEqual(app.keep_one_flow_tab({"id": 99, "port": 9101}), login)

    def test_controller_attaches_to_login_after_flow_redirect(self):
        page = MagicMock()
        page.url = "https://accounts.google.com/v3/signin/identifier"
        browser = MagicMock()
        browser.contexts = [MagicMock(pages=[page])]
        playwright = MagicMock()
        playwright.chromium.connect_over_cdp.return_value = browser
        with (patch("playwright.sync_api.sync_playwright") as start,
              patch.object(app.PlaywrightFlowController, "enable_proxy_auth")):
            start.return_value.start.return_value = playwright
            controller = app.PlaywrightFlowController({"id": 99, "port": 9101}, target_url=app.FLOW_URL)
            self.assertIs(controller.page, page)
            controller.close()

    def test_login_host_must_match_exactly(self):
        self.assertTrue(app.is_google_login_url("https://accounts.google.com/ServiceLogin"))
        self.assertFalse(app.is_google_login_url("https://accounts.google.com.example.org/signin"))
        self.assertFalse(app.is_flow_url("https://accounts.google.com/ServiceLogin"))

    def test_manual_link_clears_warning_without_generation_or_extension_check(self):
        account = {"id": 99, "status": "OFFLINE", "needs_check": True,
                   "health_issue": "TECHNICAL"}
        controller = SequenceController([{"authenticated": True}])
        with (patch.object(app, "flow_target", return_value={}),
              patch.object(app, "open_flow_controller", return_value=controller),
              patch.object(app, "verify_flow_extension_bridge") as bridge):
            ok, _ = app.verify_linked_flow_account(account)
        self.assertTrue(ok)
        self.assertEqual(account["status"], "READY")
        self.assertFalse(account["needs_check"])
        self.assertEqual(controller.index, 1)
        bridge.assert_not_called()

    def setUp(self):
        self.old_accounts = app.config.get("accounts", [])

    def tearDown(self):
        app.config["accounts"] = self.old_accounts

    def test_refresh_all_checks_one_account_at_a_time(self):
        accounts = [{"id": i, "name": str(i), "status": "READY"} for i in range(5)]
        app.config["accounts"] = accounts
        events = []

        def verify(account):
            events.append(("verify", account["id"]))
            return True, "ready"

        with (patch.object(app, "targets", return_value=[{}]),
              patch.object(app, "open_browser", side_effect=lambda account, **_: events.append(("open", account["id"]))),
              patch.object(app, "verify_linked_flow_account", side_effect=verify),
              patch.object(app, "save_config")):
            with app.app.test_request_context("/api/accounts/check-sessions", method="POST"):
                response = app.refresh_all_accounts()
        self.assertEqual(events, [(action, i) for i in range(5) for action in ("open", "verify")])
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["refreshed"], 5)
        self.assertEqual(result["checked"], 5)
        self.assertEqual(result["total"], 5)

    def test_one_flow_tab_cleanup_closes_blank_and_duplicate_pages(self):
        account = {"id": 1, "name": "one", "port": 9101, "profile_dir": "profile-one"}
        keep = {"id": "flow-main", "type": "page", "url": "https://flow.google.com/about"}
        blank = {"id": "blank-one", "type": "page", "url": "about:blank"}
        duplicate = {"id": "flow-copy", "type": "page", "url": "https://flow.google.com/project/copy"}
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b""
        with (
            patch.object(app, "targets", side_effect=[[blank, duplicate, keep], [duplicate]]),
            patch.object(app.urllib.request, "urlopen", return_value=response) as close_target,
        ):
            selected = app.keep_one_flow_tab(account)
        self.assertEqual(selected["id"], "flow-copy")
        closed_urls = [call.args[0] for call in close_target.call_args_list]
        self.assertTrue(any("blank-one" in url for url in closed_urls))
        self.assertTrue(any("flow-main" in url for url in closed_urls))

    def test_duplicate_profile_or_port_is_rejected(self):
        first = {"id": 1, "name": "one", "port": 9101, "profile_dir": "same-profile"}
        second = {"id": 2, "name": "two", "port": 9102, "profile_dir": "same-profile"}
        app.config["accounts"] = [first, second]
        with self.assertRaisesRegex(RuntimeError, "Profile trình duyệt đang bị dùng chung"):
            app.assert_isolated_account_runtime(first)

    def test_delayed_session_restore_wins_over_early_login_shell(self):
        controller = SequenceController([
            {"loginRequired": True, "documentReady": True},
            {"loginRequired": False, "authenticated": False, "verificationRequired": False},
            {
                "loginRequired": False,
                "authenticated": True,
                "verificationRequired": False,
                "email": "restored@example.com",
            },
        ])
        state = app.poll_flow_account_state(controller, timeout=1, interval=0)
        self.assertTrue(state["authenticated"])
        self.assertEqual(state["email"], "restored@example.com")

    def test_stable_login_page_is_reported_after_session_restore_window(self):
        login_state = {"loginRequired": True, "documentReady": True}
        controller = SequenceController([login_state, login_state, login_state])
        with patch.object(app.time, "monotonic", side_effect=[0, 0, 5, 10]):
            state = app.poll_flow_account_state(controller, interval=0)
        self.assertTrue(state["loginRequired"])

    def test_about_page_reopens_flow_once_and_accepts_restored_session(self):
        controller = SequenceController([
            {"flowAbout": True, "documentReady": True},
            {"flowAbout": True, "documentReady": True},
            {"authenticated": True},
        ])
        controller.navigate = MagicMock()
        with patch.object(app.time, "sleep"):
            state = app.poll_flow_account_state(controller)
        controller.navigate.assert_called_once_with(app.FLOW_URL)
        self.assertTrue(state["authenticated"])

    def test_cooldown_display_returns_to_account_status_after_expiry(self):
        account = {"status": "READY", "cooldown_until": 125}
        with patch.object(app.time, "time", return_value=100):
            self.assertEqual(app.public_account(account)["display_status"], "ĐANG NGHỈ · 00:25")
        with patch.object(app.time, "time", return_value=125):
            self.assertEqual(app.public_account(account)["display_status"], "READY")

    def test_visible_verification_remains_decisive(self):
        state = app.poll_flow_account_state(
            SequenceController([{"verificationRequired": True, "authenticated": False}]),
            timeout=1,
            interval=0,
        )
        self.assertTrue(state["verificationRequired"])

    def test_unknown_page_is_not_falsely_marked_login_or_ready(self):
        account = {"id": 99, "name": "Account 99", "status": "LOGIN"}
        unknown = {
            "url": "https://flow.google.com/",
            "loginRequired": False,
            "verificationRequired": False,
            "authenticated": False,
            "email": "",
        }
        with (
            patch.object(app, "read_profile_email", return_value=""),
            patch.object(app, "flow_target", return_value={"url": unknown["url"]}),
            patch.object(app, "open_flow_controller", return_value=SequenceController([unknown])),
            patch.object(app, "poll_flow_account_state", return_value=unknown),
        ):
            app.refresh_account(account)
        self.assertEqual(account["status"], "OFFLINE")

    def test_hydrated_authenticated_page_is_ready_and_updates_email(self):
        account = {"id": 100, "name": "Account 100", "status": "LOGIN"}
        ready = {
            "url": "https://flow.google.com/",
            "loginRequired": False,
            "verificationRequired": False,
            "authenticated": True,
            "email": "linked@example.com",
        }

        def set_email(item, email):
            item["name"] = email

        with (
            patch.object(app, "read_profile_email", return_value=""),
            patch.object(app, "flow_target", return_value={"url": ready["url"]}),
            patch.object(app, "open_flow_controller", return_value=SequenceController([ready])),
            patch.object(app, "poll_flow_account_state", return_value=ready),
            patch.object(app, "set_account_email", side_effect=set_email),
        ):
            app.refresh_account(account)
        self.assertEqual(account["status"], "READY")
        self.assertEqual(account["name"], "linked@example.com")

    def test_refresh_all_clears_check_only_after_live_verification(self):
        account = {
            "id": 1, "name": "one", "status": "READY", "runtime_state": "STANDBY",
            "needs_check": True, "health_issue": "TECHNICAL", "pid": 0,
        }
        app.config["accounts"] = [account]

        def verified(item):
            app.clear_account_check(item)
            item.update(status="READY", detail="Flow ready")
            return True, "Flow ready"

        with (
            patch.object(app.threading, "enumerate", return_value=[]),
            patch.object(app, "targets", return_value=[]),
            patch.object(app, "open_browser"),
            patch.object(app, "verify_linked_flow_account", side_effect=verified),
            patch.object(app, "close_managed_browser_gracefully", return_value=True),
            patch.object(app, "cleanup_runtime_profile_clone"),
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
        ):
            with app.app.test_request_context("/api/accounts/check-sessions", method="POST"):
                response = app.refresh_all_accounts()

        self.assertEqual(response.status_code, 200)
        self.assertFalse(account["needs_check"])
        self.assertEqual(account["status"], "READY")

    def test_refresh_all_does_not_mark_saved_email_ready_when_live_check_fails(self):
        account = {
            "id": 2, "name": "two", "status": "READY", "runtime_state": "STANDBY",
            "needs_check": True, "health_issue": "TECHNICAL", "pid": 0,
        }
        app.config["accounts"] = [account]

        with (
            patch.object(app.threading, "enumerate", return_value=[]),
            patch.object(app, "targets", return_value=[]),
            patch.object(app, "open_browser", side_effect=RuntimeError("CDP unavailable")) as open_browser,
            patch.object(app, "read_profile_email", return_value="saved@example.com"),
            patch.object(app, "set_account_email"),
            patch.object(app, "close_managed_browser_gracefully", return_value=True),
            patch.object(app, "cleanup_runtime_profile_clone"),
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
        ):
            with app.app.test_request_context("/api/accounts/check-sessions", method="POST"):
                response = app.refresh_all_accounts()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(account["needs_check"])
        self.assertEqual(account["status"], "OFFLINE")
        self.assertEqual(response.get_json()["refreshed"], 0)
        self.assertEqual(open_browser.call_count, 2)

    def test_refresh_all_recovers_transient_failure_without_second_click(self):
        account = {
            "id": 4, "name": "four", "status": "READY", "runtime_state": "STANDBY",
            "needs_check": True, "health_issue": "TECHNICAL", "pid": 0,
        }
        app.config["accounts"] = [account]

        def verified(item):
            app.clear_account_check(item)
            item.update(status="READY", detail="Flow ready")
            return True, "Flow ready"

        with (
            patch.object(app.threading, "enumerate", return_value=[]),
            patch.object(app, "targets", return_value=[]),
            patch.object(app, "open_browser", side_effect=[RuntimeError("target closed"), None]) as open_browser,
            patch.object(app, "read_profile_email", return_value="saved@example.com"),
            patch.object(app, "set_account_email"),
            patch.object(app, "verify_linked_flow_account", side_effect=verified),
            patch.object(app, "close_managed_browser_gracefully", return_value=True),
            patch.object(app, "cleanup_runtime_profile_clone"),
            patch.object(app.time, "sleep"),
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
        ):
            with app.app.test_request_context("/api/accounts/check-sessions", method="POST"):
                response = app.refresh_all_accounts()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["refreshed"], 1)
        self.assertEqual(response.get_json()["results"][0]["attempts"], 2)
        self.assertEqual(open_browser.call_count, 2)
        self.assertFalse(account["needs_check"])

    def test_verified_account_stays_ready_when_refresh_browser_cannot_close(self):
        account = {
            "id": 3, "name": "three", "status": "READY", "runtime_state": "STANDBY",
            "needs_check": True, "health_issue": "PROFILE_STUCK", "pid": 123,
        }
        app.config["accounts"] = [account]

        def verified(item):
            app.clear_account_check(item)
            item.update(status="READY", detail="Flow ready")
            return True, "Flow ready"

        with (
            patch.object(app.threading, "enumerate", return_value=[]),
            patch.object(app, "targets", return_value=[]),
            patch.object(app, "open_browser"),
            patch.object(app, "verify_linked_flow_account", side_effect=verified),
            patch.object(app, "close_managed_browser_gracefully", return_value=False),
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
        ):
            with app.app.test_request_context("/api/accounts/check-sessions", method="POST"):
                response = app.refresh_all_accounts()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["refreshed"], 1)
        self.assertFalse(account["needs_check"])
        self.assertEqual(account["status"], "READY")
        self.assertEqual(account["pid"], 123)

    def test_cleanup_failure_does_not_replace_live_extension_diagnosis(self):
        account = {
            "id": 30, "name": "thirty", "status": "READY", "runtime_state": "STANDBY",
            "needs_check": False, "health_issue": "", "pid": 0,
        }
        app.config["accounts"] = [account]

        def not_verified(item):
            app.require_account_check(
                item, "EXTENSION_REQUIRED", "THIẾU FLOW EXTENSION 1.4.0", status="READY"
            )
            return False, item["detail"]

        with (
            patch.object(app.threading, "enumerate", return_value=[]),
            patch.object(app, "targets", return_value=[]),
            patch.object(app, "open_browser"),
            patch.object(app, "verify_linked_flow_account", side_effect=not_verified),
            patch.object(app, "close_managed_browser_gracefully", return_value=False),
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
        ):
            with app.app.test_request_context("/api/accounts/check-sessions", method="POST"):
                response = app.refresh_all_accounts()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(account["health_issue"], "EXTENSION_REQUIRED")
        self.assertTrue(account["needs_check"])
        self.assertNotEqual(account["health_issue"], "PROFILE_STUCK")


    def test_public_health_state_keeps_proxy_and_flow_login_separate(self):
        ready = app.public_account({"id": 1, "name": "ready", "profile_dir": "p", "port": 1, "status": "READY"})
        warning = app.public_account({
            "id": 2, "name": "warning", "profile_dir": "p", "port": 2,
            "status": "READY", "needs_check": True, "health_issue": "ABNORMAL_ACTIVITY",
        })
        login = app.public_account({
            "id": 3, "name": "login", "profile_dir": "p", "port": 3,
            "status": "LOGIN", "needs_check": True, "health_issue": "LOGIN_REQUIRED",
        })
        proxy = app.public_account({
            "id": 4, "name": "proxy", "profile_dir": "p", "port": 4,
            "status": "PROXY", "needs_check": True, "health_issue": "PROXY_ERROR",
        })
        self.assertEqual((ready["health_state"], ready["display_status"]), ("READY", "READY"))
        self.assertEqual((warning["health_state"], warning["display_status"]), ("NEEDS_CHECK", "CẦN KIỂM TRA"))
        self.assertEqual((login["health_state"], login["display_status"]), ("NEEDS_LOGIN", "CẦN ĐĂNG NHẬP"))
        self.assertEqual((proxy["health_state"], proxy["display_status"]), ("PROXY_ERROR", "LỖI PROXY"))

    def test_strict_check_marks_proxy_failure_without_marking_flow_logged_out(self):
        account = {
            "id": 14, "name": "proxy", "profile_dir": "p", "port": 14,
            "status": "READY", "proxy": "http://proxy.example:8080",
        }
        controller = SequenceController([{}])
        proxy_state = {
            "url": "chrome-error://chromewebdata/", "authenticated": False,
            "loginRequired": False, "verificationRequired": False,
            "proxyIssue": True, "proxyDetail": "err_proxy_connection_failed",
        }
        with (
            patch.object(app, "flow_target", return_value={"url": app.FLOW_URL}),
            patch.object(app, "open_flow_controller", return_value=controller),
            patch.object(app, "poll_flow_account_state", return_value=proxy_state),
        ):
            ok, _detail = app.verify_live_flow_account(account)

        self.assertFalse(ok)
        self.assertEqual(account["health_issue"], "PROXY_ERROR")
        self.assertEqual(account["status"], "PROXY")
        self.assertNotEqual(account["health_issue"], "LOGIN_REQUIRED")

    def test_strict_check_unknown_page_is_not_misreported_as_logged_out(self):
        account = {"id": 15, "name": "unknown", "profile_dir": "p", "port": 15, "status": "READY"}
        controller = SequenceController([{}])
        unknown = {
            "url": app.FLOW_URL, "authenticated": False, "loginRequired": False,
            "verificationRequired": False, "proxyIssue": False,
        }
        with (
            patch.object(app, "flow_target", return_value={"url": app.FLOW_URL}),
            patch.object(app, "open_flow_controller", return_value=controller),
            patch.object(app, "poll_flow_account_state", return_value=unknown),
        ):
            ok, _detail = app.verify_live_flow_account(account)

        self.assertFalse(ok)
        self.assertEqual(account["health_issue"], "ACCOUNT_STATE_UNKNOWN")
        self.assertNotEqual(account["status"], "LOGIN")

    def test_lightweight_refresh_does_not_hide_saved_warning(self):
        account = {
            "id": 8, "name": "warning", "status": "READY", "needs_check": True,
            "health_issue": "ABNORMAL_ACTIVITY", "detail": "CẦN KIỂM TRA — warning cũ",
        }
        ready = {
            "url": "https://flow.google.com/project/abc", "authenticated": True,
            "loginRequired": False, "verificationRequired": False, "email": "",
        }
        with (
            patch.object(app, "read_profile_email", return_value=""),
            patch.object(app, "flow_target", return_value={"url": ready["url"]}),
            patch.object(app, "open_flow_controller", return_value=SequenceController([ready])),
            patch.object(app, "poll_flow_account_state", return_value=ready),
        ):
            app.refresh_account(account)
        self.assertEqual(account["status"], "READY")
        self.assertTrue(account["needs_check"])
        self.assertEqual(account["detail"], "CẦN KIỂM TRA — warning cũ")

    def test_open_rechecks_warning_when_only_another_account_is_active(self):
        account = {
            "id": 7, "name": "seven", "profile_dir": "p", "port": 7,
            "status": "READY", "runtime_state": "STANDBY", "needs_check": True,
            "health_issue": "ABNORMAL_ACTIVITY",
        }
        app.config["accounts"] = [account]
        old_active = set(app.batch_active_accounts)
        app.batch_active_accounts.clear()
        app.batch_active_accounts.add(99)
        try:
            with (
                patch.object(app, "open_browser"),
                patch.object(app, "ensure_browser_minimized_taskbar", return_value=True),
                patch.object(app, "verify_linked_flow_account", return_value=(True, "ready")) as verify,
                patch.object(app, "save_config"),
            ):
                response = app.app.test_client().post("/api/accounts/7/open", json={})
            self.assertEqual(response.status_code, 200)
            verify.assert_called_once_with(account)
        finally:
            app.batch_active_accounts.clear()
            app.batch_active_accounts.update(old_active)

    def test_open_defers_check_when_the_same_account_is_active(self):
        account = {
            "id": 7, "name": "seven", "profile_dir": "p", "port": 7,
            "status": "READY", "runtime_state": "ACTIVE", "needs_check": True,
            "health_issue": "ABNORMAL_ACTIVITY",
        }
        app.config["accounts"] = [account]
        old_active = set(app.batch_active_accounts)
        app.batch_active_accounts.clear()
        app.batch_active_accounts.add(7)
        try:
            with (
                patch.object(app, "open_browser"),
                patch.object(app, "ensure_browser_minimized_taskbar", return_value=True),
                patch.object(app, "verify_linked_flow_account") as verify,
                patch.object(app, "save_config"),
            ):
                response = app.app.test_client().post("/api/accounts/7/open", json={})
            self.assertEqual(response.status_code, 200)
            verify.assert_not_called()
            self.assertIn("đang bận", account["detail"])
        finally:
            app.batch_active_accounts.clear()
            app.batch_active_accounts.update(old_active)


if __name__ == "__main__":
    unittest.main()
