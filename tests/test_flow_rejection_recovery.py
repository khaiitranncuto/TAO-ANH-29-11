import unittest
from unittest.mock import patch

import app


class FlowRejectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.old_scheduler = dict(app.config.get("scheduler", {}))
        app.config.setdefault("scheduler", {})["account_limit_cooldown_seconds"] = 3600
        app.batch_available_accounts.clear()

    def tearDown(self):
        app.config["scheduler"] = self.old_scheduler
        app.batch_available_accounts.clear()

    def test_unusual_activity_is_non_retryable_and_rotates_immediately(self):
        failure = app.classify_flow_error(RuntimeError("hoạt động bất thường"), submitted=True)
        self.assertEqual(failure.kind, "ABNORMAL_ACTIVITY")
        self.assertFalse(failure.retry_safe)

    def test_abnormal_activity_keeps_account_available(self):
        account = {
            "id": 7,
            "name": "rejected@example.com",
            "status": "READY",
            "runtime_state": "ACTIVE",
            "failure_count": 0,
        }
        app.batch_available_accounts.add(7)
        failure = app.FlowTaskError(
            "browser extensions that modify the page", "ABNORMAL_ACTIVITY", True, retry_safe=False
        )
        with patch.object(app, "save_config"):
            app.mark_account_problem(account, failure)

        self.assertEqual(account["runtime_state"], "RESERVE")
        self.assertFalse(account.get("needs_check", False))
        self.assertIn(7, app.batch_available_accounts)

    def test_missing_bridge_stops_account_instead_of_repeated_prompt_failures(self):
        account = {
            "id": 8,
            "name": "chrome-profile",
            "status": "READY",
            "runtime_state": "ACTIVE",
            "failure_count": 0,
        }
        app.batch_available_accounts.add(8)
        failure = app.FlowTaskError("flow-content.js không phản hồi", "EXTENSION_REQUIRED", False)
        with patch.object(app, "save_config"):
            app.mark_account_problem(account, failure, count_failure=False)

        self.assertEqual(account["runtime_state"], "STANDBY")
        self.assertNotIn(8, app.batch_available_accounts)
        self.assertIn("THIẾU FLOW BRIDGE", account["detail"])

    def test_quota_places_account_on_long_cooldown_and_removes_it_from_batch(self):
        account = {
            "id": 4,
            "name": "test@example.com",
            "status": "READY",
            "runtime_state": "ACTIVE",
            "failure_count": 0,
        }
        app.batch_available_accounts.add(4)
        failure = app.classify_flow_error(RuntimeError("weekly quota usage limit"), submitted=True)

        with patch.object(app.time, "time", return_value=1000), patch.object(app, "save_config"):
            app.mark_account_problem(account, failure)

        self.assertEqual(account["status"], "READY")
        self.assertEqual(account["runtime_state"], "COOLDOWN")
        self.assertEqual(account["cooldown_until"], 4600)
        self.assertNotIn(4, app.batch_available_accounts)

    def test_ready_account_with_legacy_cooldown_rejoins_new_batch(self):
        old_accounts = app.config.get("accounts", [])
        account = {"id": 9, "status": "READY", "disabled": False, "cooldown_until": 1060}
        app.config["accounts"] = [account]
        try:
            with patch.object(app.time, "time", return_value=1000):
                self.assertEqual(app.eligible_accounts(), [account])
            self.assertEqual(account["runtime_state"], "RESERVE")
            self.assertEqual(account["cooldown_until"], 0.0)
        finally:
            app.config["accounts"] = old_accounts

    def test_flow_rejection_probe_includes_non_aria_cards(self):
        self.assertIn("document.createTreeWalker", app.GENERATION_STATE_JS)
        self.assertNotIn("body div,body section,body article", app.GENERATION_STATE_JS)
        self.assertIn("tiện ích trình duyệt sửa đổi trang", app.GENERATION_STATE_JS)
        self.assertIn("accountIssueKeys", app.GENERATION_STATE_JS)
        self.assertIn("accountIssueImmediate", app.GENERATION_STATE_JS)

    def test_recaptcha_footer_is_not_treated_as_a_human_challenge(self):
        self.assertNotIn("'recaptcha','captcha'", app.GENERATION_STATE_JS)
        self.assertNotIn("'recaptcha','captcha'", app.FLOW_ACCOUNT_STATE_JS)
        self.assertIn("Boolean(captchaFrame)", app.FLOW_ACCOUNT_STATE_JS)

    def test_old_failure_card_is_ignored_but_new_matching_card_is_detected(self):
        old_key = "ABNORMAL_ACTIVITY:unusual activity#0"
        baseline = {
            "accountIssue": True,
            "accountIssueKeys": [old_key],
            "accountIssues": [{"key": old_key, "kind": "ABNORMAL_ACTIVITY", "text": "unusual activity"}],
        }
        same_state = dict(baseline)
        self.assertIsNone(app.fresh_account_issue(same_state, baseline))

        new_key = "ABNORMAL_ACTIVITY:unusual activity#1"
        new_state = {
            **baseline,
            "accountIssueKeys": [old_key, new_key],
            "accountIssues": [
                {"key": old_key, "kind": "ABNORMAL_ACTIVITY", "text": "unusual activity"},
                {"key": new_key, "kind": "ABNORMAL_ACTIVITY", "text": "unusual activity"},
            ],
        }
        self.assertEqual(
            app.fresh_account_issue(new_state, baseline),
            ("ABNORMAL_ACTIVITY", "unusual activity"),
        )

    def test_generation_without_activity_returns_prompt_before_full_timeout(self):
        app.config["scheduler"]["generation_stall_seconds"] = 60

        class AdvancingClock:
            def __init__(self):
                self.value = 0.0

            def __call__(self):
                self.value += 10.0
                return self.value

        clock = AdvancingClock()
        idle_state = {
            "resultCount": 0,
            "resultKeys": [],
            "errorKeys": [],
            "busy": False,
            "progressPercent": None,
            "accountIssue": False,
        }
        with (
            patch.object(app, "generation_state", return_value=idle_state),
            patch.object(app.time, "time", side_effect=clock),
            patch.object(app.time, "sleep"),
        ):
            with self.assertRaises(app.FlowTaskError) as raised:
                app.wait_for_generation({"id": 1}, idle_state, timeout=300)

        self.assertIn("không có tiến triển", str(raised.exception))
        self.assertLess(clock.value, 300)

    def test_playwright_timeout_can_be_shortened_for_shared_dispatch(self):
        controller = app.PlaywrightFlowController.__new__(app.PlaywrightFlowController)
        page = unittest.mock.Mock()
        controller.page = page

        controller.set_timeout(10)

        page.set_default_timeout.assert_called_once_with(10_000)


if __name__ == "__main__":
    unittest.main()
