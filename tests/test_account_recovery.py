import unittest
import tempfile
from unittest.mock import Mock, patch

import app


class FakeRecoveryController:
    def __init__(self):
        self.calls = []

    def reload(self):
        self.calls.append("reload")

    def wait_for_flow_workspace(self):
        return {"workspaceReady": True}

    def eval(self, expression):
        if expression == app.FLOW_ACCOUNT_STATE_JS:
            return {"authenticated": True}
        return True

    def close(self):
        pass


class AccountRecoveryTests(unittest.TestCase):
    def setUp(self):
        app.stop_event.clear()

    def test_slow_browser_start_does_not_shorten_the_next_startup_stage(self):
        account = {"id": 8, "name": "test", "status": "READY"}
        controller = FakeRecoveryController()
        now = 100.0

        def advance(seconds):
            def operation(*args, **kwargs):
                nonlocal now
                now += seconds
                app.startup_time_left(1)
                return controller
            return operation

        with (
            patch.object(app, "desired_browser_desktop_mode", return_value="MINIMIZED_TASKBAR"),
            patch.object(app.time, "monotonic", side_effect=lambda: now),
            patch.object(app, "open_browser", side_effect=advance(55)),
            patch.object(app, "flow_target", return_value={"id": "target"}),
            patch.object(app, "open_flow_controller", side_effect=advance(20)),
            patch.object(app, "ensure_project_composer", side_effect=advance(10)),
            patch.object(app, "report_flow_event"),
        ):
            self.assertIs(app.open_clean_project(account), controller)
        self.assertEqual(now, 185)
        self.assertEqual(app.startup_time_left(60), 60)

    def test_next_prompt_reuses_live_profile_without_opening_browser(self):
        account = {"id": 8, "name": "healthy@example.com", "desktop_mode": "MINIMIZED_TASKBAR"}
        with (
            patch.object(app, "desired_browser_desktop_mode", return_value="MINIMIZED_TASKBAR"),
            patch.object(app, "enforce_browser_display_mode"),
            patch.object(app, "managed_browser_alive", return_value=True),
            patch.object(app, "flow_target", return_value={"id": "existing-tab"}),
            patch.object(app, "open_browser") as launch,
            patch.object(app, "open_flow_controller", side_effect=RuntimeError("test stops before Generate")),
        ):
            with self.assertRaisesRegex(RuntimeError, "test stops before Generate"):
                app.generate_one(account, "prompt", 1)
        launch.assert_not_called()

    def test_temporary_disconnect_reconnects_same_profile(self):
        account = {"id": 8, "name": "healthy@example.com", "profile_dir": "original"}
        with (
            patch.object(app, "flow_target", side_effect=[RuntimeError("CDP busy"), {"id": "same-tab"}]) as target,
            patch.object(app.stop_event, "wait", return_value=False),
        ):
            app.reconnect_generation_browser(account)
        self.assertEqual(target.call_count, 2)
        self.assertEqual(account["profile_dir"], "original")
        self.assertNotIn("helper_profile_dir", account)

    def test_live_disconnected_browser_is_not_killed_relaunched_or_cloned(self):
        account = {"id": 8, "name": "healthy@example.com", "desktop_mode": "MINIMIZED_TASKBAR"}
        with (
            patch.object(app, "desired_browser_desktop_mode", return_value="MINIMIZED_TASKBAR"),
            patch.object(app, "managed_browser_alive", return_value=True),
            patch.object(app, "targets", side_effect=RuntimeError("CDP busy")),
            patch.object(app, "flow_target", side_effect=RuntimeError("CDP busy")) as target,
            patch.object(app.stop_event, "wait", return_value=False),
            patch.object(app, "stop_unresponsive_managed_browser") as kill,
            patch.object(app.subprocess, "Popen") as launch,
            patch.object(app, "prepare_runtime_profile_clone") as clone,
        ):
            with self.assertRaisesRegex(RuntimeError, "sau 3 lần"):
                app._open_browser_locked(account)
        self.assertEqual(target.call_count, 3)
        kill.assert_not_called()
        launch.assert_not_called()
        clone.assert_not_called()

    def test_exited_launch_does_not_assume_profile_lock_or_clone(self):
        with tempfile.TemporaryDirectory() as profile:
            account = {"id": 8, "name": "healthy@example.com", "profile_dir": profile}
            process = Mock(pid=12345)
            process.poll.return_value = 9
            with (
                patch.object(app, "runtime_processes", {}),
                patch.object(app, "desired_browser_desktop_mode", return_value="MINIMIZED_TASKBAR"),
                patch.object(app, "managed_browser_alive", return_value=False),
                patch.object(app, "find_chrome", return_value="test-browser"),
                patch.object(app, "browser_launch_args", return_value=["test-browser"]) as args,
                patch.object(app.subprocess, "Popen", return_value=process) as launch,
                patch.object(app, "available_browsers", return_value=[]),
                patch.object(app, "minimize_browser_window"),
                patch.object(app, "add_log"),
                patch.object(app, "save_config"),
                patch.object(app, "prepare_runtime_profile_clone") as clone,
                patch.object(app, "locked_profile_owner", return_value=None),
            ):
                with self.assertRaisesRegex(RuntimeError, "chưa xác định nguyên nhân thoát"):
                    app._open_browser_locked(account, stagger_launch=False)
            launch.assert_called_once()
            args.assert_called_once()
            clone.assert_not_called()
            self.assertEqual(account["profile_dir"], profile)
            self.assertNotIn("helper_profile_dir", account)

    def test_account_reuses_ready_project_after_transient_tab_lookup_failure(self):
        account = {"id": 7, "name": "test@example.com", "status": "READY"}
        controller = Mock(spec=app.PlaywrightFlowController)
        controller.wait_for_flow_workspace.return_value = {"workspaceReady": True}
        controller.eval.return_value = {"url": "https://flow.google.com/project/existing", "ready": True}
        with (
            patch.object(app, "desired_browser_desktop_mode", return_value="MINIMIZED_TASKBAR"),
            patch.object(app, "open_browser"),
            patch.object(app, "flow_target", side_effect=[RuntimeError("tab loading"), {"id": "target"}]),
            patch.object(app.stop_event, "wait", return_value=False),
            patch.object(app, "open_flow_controller", return_value=controller),
        ):
            self.assertIs(app.open_clean_project(account), controller)
        controller.reload.assert_not_called()
        controller.navigate.assert_not_called()
        controller.wait_for_flow_workspace.assert_called_once_with()
        controller.eval.assert_called_once()

    def test_account_opens_project_from_home_without_navigating_again(self):
        controller = Mock(spec=app.PlaywrightFlowController)
        controller.eval.side_effect = [
            {"url": app.FLOW_URL, "ready": False},
            {"ok": True},
            {"url": "https://flow.google.com/project/new", "ready": True},
        ]
        app.ensure_project_composer(controller)
        controller.navigate.assert_not_called()
        controller.reload.assert_not_called()
        self.assertEqual(controller.eval.call_args_list[1].args, (app.NEW_PROJECT_CLICK_JS,))

    def test_project_navigation_can_complete_before_the_click_result(self):
        controller = Mock(spec=app.PlaywrightFlowController)
        project = {"url": "https://flow.google.com/project/new", "ready": True}
        controller.eval.side_effect = [
            {"url": app.FLOW_FALLBACK_URL, "ready": False},
            {"ok": False, "detail": "Button is already gone"},
            project,
            project,
        ]
        app.ensure_project_composer(controller)
        controller.navigate.assert_not_called()

    def test_hidden_browser_starts_blank_without_navigating_in_launcher(self):
        with tempfile.TemporaryDirectory() as profile:
            account = {"id": 8, "name": "test", "profile_dir": profile, "port": 9222}
            process = Mock(pid=12345)
            process.poll.return_value = None
            with (
                patch.object(app, "runtime_processes", {}),
                patch.object(app, "desired_browser_desktop_mode", return_value="HIDDEN_DESKTOP"),
                patch.object(app, "managed_browser_alive", return_value=False),
                patch.object(app, "find_chrome", return_value="test-browser"),
                patch.object(app, "create_process_on_hidden_desktop", return_value=process) as launch,
                patch.object(app, "available_browsers", return_value=[]),
                patch.object(app, "targets", return_value=[{"type": "page", "url": "about:blank"}]),
                patch.object(app, "PlaywrightFlowController") as attach,
                patch.object(app, "save_config"),
                patch.object(app, "add_log"),
            ):
                app._open_browser_locked(account, stagger_launch=False, check_session=False, defer_flow_navigation=True)
            self.assertEqual(launch.call_args.args[0][-1], "about:blank")
            attach.assert_not_called()

    def test_hidden_batch_attaches_before_navigation_and_tries_fallback_on_error(self):
        account = {"id": 8, "name": "test", "status": "READY"}
        blank = {"id": "target", "type": "page", "url": "about:blank"}
        controller = Mock()
        controller.page.url = "about:blank"
        steps = []

        def navigate(url, *, strict, wait_until, timeout=30):
            self.assertTrue(strict)
            self.assertEqual(wait_until, "commit")
            self.assertEqual(timeout, 20 if url == app.FLOW_URL else 30)
            self.assertLessEqual(app.startup_time_left(60), 30)
            steps.append(url)
            if url == app.FLOW_URL:
                raise RuntimeError("first navigation failed")
            controller.page.url = url

        controller.navigate.side_effect = navigate
        controller.wait_for_flow_workspace.return_value = {"workspaceReady": True}
        with (
            patch.object(app, "desired_browser_desktop_mode", return_value="HIDDEN_DESKTOP"),
            patch.object(app, "open_browser", side_effect=lambda *a, **kw: steps.append("launch")) as launch,
            patch.object(app, "targets", return_value=[blank]),
            patch.object(app, "open_flow_controller", side_effect=lambda *a: steps.append("attach") or controller) as attach,
            patch.object(app, "keep_one_flow_tab", side_effect=lambda *a: steps.append("pin")),
            patch.object(app, "ensure_project_composer"),
            patch.object(app, "report_flow_event"),
            patch.object(app, "add_log"),
        ):
            self.assertIs(app.open_clean_project(account), controller)
        launch.assert_called_once_with(account, check_session=False, defer_flow_navigation=True)
        attach.assert_called_once_with(account, blank)
        self.assertEqual(steps, ["launch", "attach", app.FLOW_URL, app.FLOW_FALLBACK_URL, "pin"])
        controller.close.assert_not_called()

    def test_new_worker_closes_previous_runtime_and_uses_fresh_cdp_port(self):
        account = {"id": 8, "name": "test", "status": "READY", "pid": 1234, "port": 9222}
        events = []
        controller = FakeRecoveryController()

        def close(item):
            events.append(("close", item["port"]))
            item["pid"] = 0
            return True

        with (
            patch.object(app, "desired_browser_desktop_mode", return_value="MINIMIZED_TASKBAR"),
            patch.object(app, "close_account_runtime", side_effect=close),
            patch.object(app, "free_account_port", return_value=9333),
            patch.object(app, "open_browser", side_effect=lambda item, **kw: events.append(("open", item["port"]))),
            patch.object(app, "flow_target", return_value={"id": "new-target"}),
            patch.object(app, "open_flow_controller", return_value=controller) as attach,
            patch.object(app, "ensure_project_composer"),
        ):
            self.assertIs(app.open_clean_project(account), controller)
        self.assertEqual(events, [("close", 9222), ("open", 9333)])
        attach.assert_called_once_with(account, {"id": "new-target"})

    def test_hidden_worker_can_attach_to_flow_when_new_tab_has_already_navigated(self):
        account = {"id": 8, "name": "test", "status": "READY"}
        existing = {"id": "target", "type": "page", "url": "https://flow.google.com/project/existing"}
        controller = Mock()
        controller.page.url = existing["url"]
        controller.wait_for_flow_workspace.return_value = {"workspaceReady": True}
        with (
            patch.object(app, "desired_browser_desktop_mode", return_value="HIDDEN_DESKTOP"),
            patch.object(app, "open_browser"),
            patch.object(app, "targets", return_value=[{"type": "page", "url": "about:blank"}, existing]),
            patch.object(app, "open_flow_controller", return_value=controller) as attach,
            patch.object(app, "keep_one_flow_tab"),
            patch.object(app, "ensure_project_composer"),
        ):
            self.assertIs(app.open_clean_project(account), controller)
        attach.assert_called_once_with(account, existing)
        controller.navigate.assert_not_called()

    def test_strict_flow_navigation_reports_http_errors_and_accepts_login_redirect(self):
        controller = app.PlaywrightFlowController.__new__(app.PlaywrightFlowController)
        controller.page = Mock()
        controller.page.url = app.FLOW_URL
        controller.page.goto.return_value.status = 503
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            controller.navigate(app.FLOW_URL, strict=True)
        controller.page.url = "https://accounts.google.com/signin"
        controller.navigate(app.FLOW_URL, strict=True)

    def test_explicit_blank_target_can_attach_before_flow_loads(self):
        account = {"id": 8, "port": 9222}
        with patch.object(app, "PlaywrightFlowController") as attach:
            app.open_flow_controller(account, {"url": "about:blank"})
        attach.assert_called_once_with(account, require_flow=False, target_url="about:blank")

    def test_stalled_project_recovers_via_flow_home(self):
        controller = Mock(spec=app.PlaywrightFlowController)
        controller.eval.side_effect = [
            {"url": "https://flow.google.com/project/stalled", "ready": False},
            {"ok": True},
            {"url": "https://flow.google.com/project/new", "ready": True},
        ]
        with patch.object(app.time, "monotonic", side_effect=[100, 100, 115, 115, 115, 116]):
            app.ensure_project_composer(controller)
        controller.navigate.assert_called_once_with(app.FLOW_URL)
        controller.reload.assert_not_called()

    def test_startup_dom_probe_uses_remaining_budget_and_preserves_false(self):
        controller = app.PlaywrightFlowController.__new__(app.PlaywrightFlowController)
        controller.page = Mock()
        handle = controller.page.wait_for_function.return_value
        handle.json_value.return_value = [False]
        with (
            patch.object(app.project_startup, "deadline", 102, create=True),
            patch.object(app.time, "monotonic", return_value=100),
        ):
            self.assertIs(controller.eval("false"), False)
        controller.page.wait_for_function.assert_called_once_with("async () => [await (false)]", timeout=2000)
        controller.page.evaluate.assert_not_called()
        handle.dispose.assert_called_once()

    def test_clone_only_after_verified_owner_and_never_for_account_warning(self):
        opener = app._open_browser_locked
        for blocked in (False, True):
            with tempfile.TemporaryDirectory() as profile:
                account = {"id": 8, "name": "test", "profile_dir": profile,
                           "needs_check": blocked, "status": "READY"}
                process = Mock(pid=12345)
                process.poll.return_value = 9
                with (
                    patch.object(app, "runtime_processes", {}),
                    patch.object(app, "desired_browser_desktop_mode", return_value="MINIMIZED_TASKBAR"),
                    patch.object(app, "managed_browser_alive", return_value=False),
                    patch.object(app, "find_chrome", return_value="test-browser"),
                    patch.object(app, "browser_launch_args", return_value=["test-browser"]),
                    patch.object(app.subprocess, "Popen", return_value=process),
                    patch.object(app, "available_browsers", return_value=[]),
                    patch.object(app, "locked_profile_owner", return_value=67890),
                    patch.object(app, "prepare_runtime_profile_clone", return_value="clone") as clone,
                    patch.object(app, "_open_browser_locked") as reopen,
                    patch.object(app, "minimize_browser_window"),
                    patch.object(app, "report_flow_event"),
                    patch.object(app, "add_log"),
                    patch.object(app, "save_config"),
                ):
                    if blocked:
                        with self.assertRaises(RuntimeError):
                            opener(account, stagger_launch=False)
                        clone.assert_not_called()
                        reopen.assert_not_called()
                    else:
                        opener(account, stagger_launch=False)
                        clone.assert_called_once_with(account)
                        reopen.assert_called_once()

    def test_healthy_account_opens_project_without_reload(self):
        account = {"id": 8, "name": "healthy@example.com", "status": "READY"}
        controller = FakeRecoveryController()
        with (
            patch.object(app, "desired_browser_desktop_mode", return_value="MINIMIZED_TASKBAR"),
            patch.object(app, "open_browser"),
            patch.object(app, "flow_target", return_value={"id": "target"}),
            patch.object(app, "open_flow_controller", return_value=controller),
            patch.object(app, "ensure_project_composer") as ensure,
            patch.object(app, "configure_flow_preferences") as configure,
        ):
            self.assertIs(app.open_clean_project(account), controller)
        self.assertNotIn("reload", controller.calls)
        ensure.assert_called_once_with(controller)
        configure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
