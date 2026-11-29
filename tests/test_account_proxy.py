import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class AccountProxyTests(unittest.TestCase):
    def test_proxy_password_is_dpapi_protected_and_round_trips(self):
        protected = app.protect_local_secret("one-time-password")
        self.assertTrue(protected.startswith("dpapi:"))
        self.assertNotIn("one-time-password", protected)
        self.assertEqual(app.unprotect_local_secret(protected), "one-time-password")

    def test_normalize_proxy_accepts_vendor_formats(self):
        self.assertEqual(app.normalize_proxy("10.0.0.8:8080"), "http://10.0.0.8:8080")
        self.assertEqual(
            app.normalize_proxy("10.0.0.8:8080:user_name:p@ss"),
            "http://user_name:p%40ss@10.0.0.8:8080",
        )
        self.assertEqual(
            app.normalize_proxy("socks5://proxy.example:1080"),
            "socks5://proxy.example:1080",
        )

    def test_normalize_proxy_rejects_invalid_values(self):
        for value in (
            "proxy-without-port",
            "ftp://proxy.example:21",
            "http://proxy.example:99999",
            "http://proxy.example:8080/unexpected/path",
            "http://proxy.example:8080?token=secret",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app.normalize_proxy(value)

    def test_authenticated_proxy_uses_safe_launch_argument_without_plaintext_helper(self):
        with tempfile.TemporaryDirectory() as temporary:
            legacy_helper = Path(temporary) / "proxy_auth_extension"
            legacy_helper.mkdir()
            (legacy_helper / "background.js").write_text("old-plaintext-password", encoding="utf-8")
            account = {
                "id": 12,
                "port": 9229,
                "profile_dir": str(Path(temporary) / "browser_profile"),
                "proxy": "http://proxy.example:8080",
                "proxy_username": "alice",
                "proxy_password_secret": app.protect_local_secret("s3cret"),
            }
            arguments = app.browser_launch_args(account, "chrome.exe")

            self.assertIn("--proxy-server=http://proxy.example:8080", arguments)
            self.assertFalse(any("s3cret" in argument for argument in arguments))
            self.assertFalse(any("alice" in argument for argument in arguments))
            self.assertFalse(legacy_helper.exists())
            self.assertFalse(any(arg.startswith("--disable-extensions-except=") for arg in arguments))
            self.assertFalse(any(arg.startswith("--load-extension=") for arg in arguments))
            self.assertEqual(arguments[-1], "about:blank")
            self.assertNotIn(app.FLOW_URL, arguments)

    def test_each_account_gets_its_own_proxy_without_credentials_in_arguments(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = {
                "id": 1,
                "port": 9222,
                "profile_dir": str(root / "account_001" / "browser_profile"),
                "proxy": "http://proxy-one.example:8001",
                "proxy_username": "alice",
                "proxy_password_secret": app.protect_local_secret("secret-one-991"),
            }
            second = {
                "id": 2,
                "port": 9223,
                "profile_dir": str(root / "account_002" / "browser_profile"),
                "proxy": "http://proxy-two.example:8002",
                "proxy_username": "bob",
                "proxy_password_secret": app.protect_local_secret("secret-two-992"),
            }

            first_args = app.browser_launch_args(first, "chrome.exe")
            second_args = app.browser_launch_args(second, "chrome.exe")

            self.assertIn("--proxy-server=http://proxy-one.example:8001", first_args)
            self.assertIn("--proxy-server=http://proxy-two.example:8002", second_args)
            self.assertFalse(any("alice" in arg or "secret-one-991" in arg for arg in first_args))
            self.assertFalse(any("bob" in arg or "secret-two-992" in arg for arg in second_args))

    def test_browser_launch_opens_one_flow_window_instead_of_blank_tabs(self):
        account = {"id": 91, "port": 9291, "profile_dir": "isolated-profile", "proxy": ""}
        arguments = app.browser_launch_args(account, "chrome.exe")
        self.assertIn("--new-window", arguments)
        self.assertEqual(arguments[-1], app.FLOW_URL)
        self.assertNotIn("about:blank", arguments)

    def test_separate_saved_credentials_are_used_without_public_password(self):
        account = {
            "id": 3,
            "port": 9224,
            "profile_dir": "profile",
            "proxy": "http://proxy.example:8080",
            "proxy_username": "saved-user",
            "proxy_password_secret": app.protect_local_secret("saved-password"),
        }
        server, username, password = app.account_proxy_runtime_config(account)
        public = app.public_account(account)
        self.assertEqual((server, username, password), ("http://proxy.example:8080", "saved-user", "saved-password"))
        self.assertTrue(public["proxy_password_saved"])
        self.assertNotIn("proxy_password_secret", public)
        self.assertNotIn("saved-password", json.dumps(public))

    def test_blank_password_keeps_existing_saved_password(self):
        existing = {
            "proxy": "http://proxy.example:8080",
            "proxy_username": "saved-user",
            "proxy_password_secret": app.protect_local_secret("saved-password"),
        }
        server, username, secret = app.parse_account_proxy_payload(
            {
                "proxy": "http://proxy.example:8080",
                "proxy_username": "saved-user",
                "proxy_password": "",
            },
            existing,
        )
        self.assertEqual(server, "http://proxy.example:8080")
        self.assertEqual(username, "saved-user")
        self.assertEqual(secret, existing["proxy_password_secret"])

    def test_cdp_proxy_auth_answers_only_proxy_challenges(self):
        class FakeSession:
            def __init__(self):
                self.handlers = {}
                self.calls = []

            def on(self, event, handler):
                self.handlers[event] = handler

            def send(self, method, payload=None):
                self.calls.append((method, payload))

        class FakeContext:
            def __init__(self, session):
                self.session = session

            def new_cdp_session(self, _page):
                return self.session

        session = FakeSession()
        controller = app.PlaywrightFlowController.__new__(app.PlaywrightFlowController)
        controller.account = {
            "proxy": "http://proxy.example:8080",
            "proxy_username": "saved-user",
            "proxy_password_secret": app.protect_local_secret("saved-password"),
        }
        controller.context = FakeContext(session)
        controller.page = object()
        controller.proxy_auth_session = None

        controller.enable_proxy_auth()
        session.handlers["Fetch.authRequired"]({
            "requestId": "proxy-request",
            "authChallenge": {"source": "Proxy"},
        })
        session.handlers["Fetch.authRequired"]({
            "requestId": "server-request",
            "authChallenge": {"source": "Server"},
        })

        proxy_call = next(payload for method, payload in session.calls if method == "Fetch.continueWithAuth" and payload["requestId"] == "proxy-request")
        server_call = next(payload for method, payload in session.calls if method == "Fetch.continueWithAuth" and payload["requestId"] == "server-request")
        self.assertEqual(proxy_call["authChallengeResponse"], {
            "response": "ProvideCredentials", "username": "saved-user", "password": "saved-password",
        })
        self.assertEqual(server_call["authChallengeResponse"], {"response": "Default"})

    def test_extension_persistence_is_owned_by_each_browser_profile(self):
        arguments = app.browser_launch_args(
            {"id": 1, "port": 9222, "profile_dir": "profile", "proxy": ""},
            "chrome.exe",
        )
        self.assertFalse(any(arg.startswith("--disable-extensions-except=") for arg in arguments))
        self.assertFalse(any(arg.startswith("--load-extension=") for arg in arguments))
        self.assertTrue((app.FLOW_EXTENSION_DIR / "manifest.json").is_file())

    def test_proxy_display_never_exposes_credentials(self):
        display = app.proxy_display("https://alice:s3cret@proxy.example:8443")
        self.assertEqual(display, "https://proxy.example:8443")
        self.assertNotIn("alice", display)
        self.assertNotIn("s3cret", display)

    def test_flow_url_supports_current_and_legacy_routes(self):
        self.assertTrue(app.is_flow_url("https://labs.google/fx/vi/tools/flow/project/abc"))
        self.assertTrue(app.is_flow_url("https://flow.google.com/project/abc"))
        self.assertFalse(app.is_flow_url("https://example.com/tools/flow"))

    def test_selected_flow_preferences_are_applied_in_order(self):
        class FakeController:
            def __init__(self):
                self.calls = []

            def dispatch_key_event(self, event_type, key):
                self.calls.append((event_type, key))

        original = dict(app.config.get("scheduler", {}))
        app.config["scheduler"].update(flow_model="nano-banana-pro", aspect_ratio="16:9", images_per_prompt=1)
        controller = FakeController()
        try:
            with (
                patch.object(app, "flow_preference_active", return_value=False),
                patch.object(app, "click_flow_setting", return_value=True) as click,
            ):
                app.configure_flow_preferences(controller)
            self.assertEqual(
                click.call_args_list,
                [
                    unittest.mock.call(controller, "control"),
                    unittest.mock.call(controller, "image"),
                    unittest.mock.call(controller, "model-dropdown"),
                    unittest.mock.call(controller, "model", "Nano Banana Pro"),
                    unittest.mock.call(controller, "control"),
                    unittest.mock.call(controller, "aspect", "16:9"),
                ],
            )
            self.assertEqual(controller.calls, [("down", "Escape"), ("up", "Escape")])
        finally:
            app.config["scheduler"].clear()
            app.config["scheduler"].update(original)

    def test_default_single_output_does_not_require_a_visible_flow_chip(self):
        original = dict(app.config.get("scheduler", {}))
        app.config["scheduler"].update(flow_model="auto", aspect_ratio="auto", images_per_prompt=1)
        try:
            with (
                patch.object(app, "flow_preference_active", return_value=False) as active,
                patch.object(app, "click_flow_setting") as click,
            ):
                app.configure_flow_preferences(object())
            click.assert_not_called()
            active.assert_not_called()
        finally:
            app.config["scheduler"].clear()
            app.config["scheduler"].update(original)

    def test_flow_preferences_do_not_fail_when_requested_options_are_already_active(self):
        class FakeController:
            def dispatch_key_event(self, *_args):
                raise AssertionError("Không được đóng/mở lại menu khi mọi option đã đúng")

        original = dict(app.config.get("scheduler", {}))
        app.config["scheduler"].update(flow_model="nano-banana-2-lite", aspect_ratio="auto", images_per_prompt=1)
        try:
            with (
                patch.object(app, "flow_preference_active", return_value=True),
                patch.object(app, "click_flow_setting") as click,
            ):
                app.configure_flow_preferences(FakeController())
            click.assert_not_called()
        finally:
            app.config["scheduler"].clear()
            app.config["scheduler"].update(original)

    def test_settings_endpoint_clamps_thread_count_and_saves_flow_choices(self):
        original = dict(app.config.get("scheduler", {}))
        try:
            with patch.object(app, "save_config"):
                response = app.app.test_client().post(
                    "/api/settings",
                    json={
                        "active_threads": 99,
                        "submit_gap": "5-8",
                        "flow_model": "nano-banana-2-lite",
                        "aspect_ratio": "9:16",
                        "images_per_prompt": 4,
                        "browser_run_mode": "minimized_taskbar",
                    },
                )
            self.assertEqual(response.status_code, 200)
            scheduler = response.get_json()["scheduler"]
            self.assertEqual(scheduler["active_threads"], 10)
            self.assertEqual(scheduler["submit_gap"], "5-8")
            self.assertEqual(scheduler["flow_model"], "nano-banana-2-lite")
            self.assertEqual(scheduler["aspect_ratio"], "9:16")
            self.assertEqual(scheduler["images_per_prompt"], 4)
            self.assertEqual(scheduler["browser_run_mode"], "minimized_taskbar")
        finally:
            app.config["scheduler"].clear()
            app.config["scheduler"].update(original)

    def test_browser_run_mode_maps_to_windows_desktop_behavior(self):
        original = dict(app.config.get("scheduler", {}))
        try:
            app.config["scheduler"]["browser_run_mode"] = "hidden_desktop"
            self.assertEqual(app.desired_browser_desktop_mode(), "HIDDEN_DESKTOP")
            app.config["scheduler"]["browser_run_mode"] = "minimized_taskbar"
            self.assertEqual(app.desired_browser_desktop_mode(), "MINIMIZED_TASKBAR")
            self.assertEqual(app.desired_browser_desktop_mode(visible=True), "VISIBLE")
            self.assertEqual(app.desired_browser_desktop_mode(minimized=True), "MINIMIZED_TASKBAR")
        finally:
            app.config["scheduler"].clear()
            app.config["scheduler"].update(original)

    def test_settings_endpoint_rejects_unknown_browser_run_mode(self):
        response = app.app.test_client().post(
            "/api/settings",
            json={"browser_run_mode": "unknown", "submit_gap": "5"},
        )
        self.assertEqual(response.status_code, 400)

    def test_settings_endpoint_clamps_non_positive_thread_count(self):
        response = app.app.test_client().post(
            "/api/settings",
            json={"active_threads": 0, "submit_gap": "5"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["scheduler"]["active_threads"], 1)

    def test_account_api_creates_and_updates_complete_flow_identity(self):
        original_accounts = app.config.get("accounts", [])
        app.config["accounts"] = []
        browsers = [{"key": "chrome", "name": "Chrome", "path": "C:/Chrome/chrome.exe", "installed": True}]
        try:
            with (
                patch.object(app, "available_browsers", return_value=browsers),
                patch.object(app, "save_config"),
                patch.object(app, "close_account_runtime", return_value=True) as close_runtime,
            ):
                client = app.app.test_client()
                created = client.post(
                    "/api/accounts",
                    json={
                        "label": "Account học tập",
                        "email": "student@example.com",
                        "browser_key": "chrome",
                        "proxy": "proxy.example:8080:user:pass",
                    },
                )
                self.assertEqual(created.status_code, 201)
                account = created.get_json()["account"]
                self.assertEqual(account["label"], "Account học tập")
                self.assertEqual(account["email"], "student@example.com")
                self.assertEqual(account["proxy_display"], "http://proxy.example:8080")

                updated = client.patch(
                    f"/api/accounts/{account['id']}",
                    json={**account, "label": "Account ưu tiên", "proxy": "socks5://proxy.example:1080"},
                )
                self.assertEqual(updated.status_code, 200)
                changed = updated.get_json()["account"]
                self.assertEqual(changed["name"], "Account ưu tiên")
                self.assertEqual(changed["proxy"], "socks5://proxy.example:1080")

                close_runtime.return_value = False
                blocked = client.patch(f"/api/accounts/{account['id']}", json={"proxy": ""})
                self.assertEqual(blocked.status_code, 409)
                self.assertEqual(app.find_account(account["id"])["proxy"], changed["proxy"])

                close_runtime.return_value = True
                removed = client.patch(f"/api/accounts/{account['id']}", json={"proxy": ""})
                self.assertEqual(removed.status_code, 200)
                current = app.find_account(account["id"])
                self.assertEqual(app.account_proxy_runtime_config(current), ("", "", ""))
                self.assertEqual(current["proxy_password_secret"], "")
                self.assertEqual(current["browser_key"], "chrome")
                self.assertFalse(removed.get_json()["account"]["proxy_password_saved"])
        finally:
            app.config["accounts"] = original_accounts

    def test_playwright_is_the_only_engine_and_failure_is_explicit(self):
        primary = object()
        account = {"id": 51, "name": "primary", "port": 9511}
        with patch.object(app, "PlaywrightFlowController", return_value=primary) as playwright_controller:
            actual = app.open_flow_controller(account)
        self.assertIs(actual, primary)
        playwright_controller.assert_called_once_with(account, require_flow=True, target_url="")

        account = {"id": 52, "name": "broken", "port": 9512}
        with patch.object(app, "PlaywrightFlowController", side_effect=RuntimeError("driver unavailable")):
            with self.assertRaisesRegex(RuntimeError, "Playwright"):
                app.open_flow_controller(account, {"id": "page"})
        self.assertEqual(account["control_engine"], "PLAYWRIGHT_ERROR")

    def test_runtime_profile_clone_preserves_login_data_and_skips_locks(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "account_007" / "browser_profile"
            default = profile / "Default"
            default.mkdir(parents=True)
            (default / "Preferences").write_text('{"account_info":[]}', encoding="utf-8")
            (default / "Cache").mkdir()
            (default / "Cache" / "cache.bin").write_bytes(b"cache")
            (profile / "SingletonLock").write_text("locked", encoding="utf-8")
            account = {
                "id": 7,
                "profile_dir": str(profile),
                "port": 9227,
                "helper_profile_dir": "",
                "helper_port": 0,
                "helper_pid": 0,
            }

            clone = Path(app.prepare_runtime_profile_clone(account))
            self.assertTrue((clone / "Default" / "Preferences").is_file())
            self.assertFalse((clone / "Default" / "Cache").exists())
            self.assertFalse((clone / "SingletonLock").exists())
            self.assertEqual(app.account_runtime_profile(account), str(clone))
            self.assertNotEqual(app.account_runtime_port(account), account["port"])

            self.assertTrue(app.cleanup_runtime_profile_clone(account))
            self.assertFalse(clone.exists())
            self.assertEqual(account["helper_profile_dir"], "")
            self.assertEqual(app.account_runtime_port(account), account["port"])


if __name__ == "__main__":
    unittest.main()
