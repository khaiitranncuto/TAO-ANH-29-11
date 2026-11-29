import subprocess
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app


class FakeController:
    def __init__(self):
        self.timeouts = []
        self.inserted_text = ""

    def set_timeout(self, seconds):
        self.timeouts.append(seconds)

    def eval(self, _expression):
        return {"ok": True}

    def insert_text(self, value):
        self.inserted_text = value


class FlowNativeBridgeTests(unittest.TestCase):
    def setUp(self):
        app.flow_task_reports.clear()
        app.stop_event.clear()
        app.runtime_processes.clear()
        app.batch_available_accounts.clear()

    def tearDown(self):
        app.flow_task_reports.clear()
        app.stop_event.clear()
        app.runtime_processes.clear()
        app.batch_available_accounts.clear()

    def test_generation_uses_direct_playwright_even_with_legacy_engine_setting(self):
        account = {"id": 7}
        controller = Mock(page=SimpleNamespace(url=app.FLOW_URL))
        with (
            patch.dict(app.config["scheduler"], {"runtime_engine": "extension"}),
            patch.object(app, "enforce_browser_display_mode"),
            patch.object(app.flow_direct, "run_task", return_value=[{"key": "image"}]) as run,
            patch.object(app, "start_flow_extension_pipeline") as bridge,
            patch.object(app, "persist_result_images", return_value=["result.png"]) as persist,
        ):
            result = app._generate_one_locked(account, "prompt", 1, prepared=controller)

        self.assertEqual(result, ["result.png"])
        self.assertEqual(account["control_engine"], "PLAYWRIGHT_DIRECT")
        run.assert_called_once()
        bridge.assert_not_called()
        self.assertIs(persist.call_args.kwargs["controller"], controller)
        controller.close.assert_not_called()

    def test_uncertain_result_from_direct_playwright_is_held_for_review(self):
        controller = Mock(page=SimpleNamespace(url=app.FLOW_URL))
        error = app.FlowTaskError("Unknown result", "AMBIGUOUS", True, retry_safe=False)
        with (
            patch.object(app, "enforce_browser_display_mode"),
            patch.object(app.flow_direct, "run_task", side_effect=error),
            patch.object(app, "capture_flow_diagnostic"),
            self.assertRaises(app.FlowTaskError) as raised,
        ):
            app._generate_one_locked({"id": 7}, "prompt", 1, prepared=controller)

        self.assertEqual(raised.exception.kind, "SUBMISSION_UNKNOWN")
        self.assertFalse(raised.exception.retry_safe)
        controller.close.assert_not_called()

    def test_extension_avoids_heavy_prompt_polling_and_uses_long_lived_port(self):
        background = (Path(app.FLOW_EXTENSION_DIR) / "background.js").read_text(encoding="utf-8")
        content = (Path(app.FLOW_EXTENSION_DIR) / "flow-content.js").read_text(encoding="utf-8")
        manifest = (Path(app.FLOW_EXTENSION_DIR) / "manifest.json").read_text(encoding="utf-8")

        self.assertIn("await wait(120)", background)
        self.assertIn("expectedPrompt === null ? null", background)
        self.assertIn("probeGenerate(tabId, false)", background)
        self.assertNotIn("label(node)", background)
        self.assertIn('chrome.runtime.connect({name: "FLOW_NATIVE_SESSION"})', content)
        self.assertIn('chrome.runtime.onConnect.addListener', background)
        self.assertIn('FLOW_NATIVE_PING', background)
        self.assertIn('message.action === "nativePing"', content)
        self.assertIn('background-loader-v151.js', manifest)
        self.assertIn('FLOW_PIPELINE_START', background)
        self.assertIn('runFlowPipeline', background)
        self.assertIn('pipelineOwner: "extension"', background)
        self.assertIn('message.action === "pipelineStatus"', content)
        self.assertNotIn('FLOW_NATIVE_SUBMIT', background)
        self.assertNotIn('message.action === "submit"', content)

    def test_generate_click_is_scoped_and_requires_real_submission_confirmation(self):
        background = (Path(app.FLOW_EXTENSION_DIR) / "background.js").read_text(encoding="utf-8")
        self.assertIn("composer.querySelectorAll('button,[role=\"button\"]')", background)
        self.assertNotIn("[...document.querySelectorAll('button.generate-icon-button')]", background)
        self.assertIn("activateFlowTabForNative", background)
        self.assertNotIn('left: -32000', background)
        self.assertIn('FLOW_GENERATE_NOT_SUBMITTED', background)
        self.assertIn('promptState.promptReady || current.busy || newResult || newError', background)

    def test_refresh_requires_content_and_background_pipeline_owner(self):
        controller = FakeController()
        with patch.object(app, "flow_extension_rpc", side_effect=[
            {"ok": True, "version": app.FLOW_EXTENSION_VERSION},
            {"ok": True, "version": app.FLOW_EXTENSION_VERSION, "pipelineOwner": "extension"},
        ]):
            result = app.verify_flow_extension_bridge(controller)

        self.assertTrue(result["ok"])
        self.assertEqual(result["pipelineOwner"], "extension")

    def test_old_extension_worker_is_not_reported_ready(self):
        with patch.object(app, "flow_extension_rpc", side_effect=[
            {"ok": True, "version": "1.3.1"},
            {"ok": True, "version": "1.3.1", "pipelineOwner": "extension"},
        ]):
            result = app.verify_flow_extension_bridge(FakeController())
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "EXTENSION_OUTDATED")

    def test_registered_extension_version_is_read_from_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary)
            default = profile / "Default"
            default.mkdir()
            preferences = {
                "extensions": {"settings": {"extension-id": {
                    "path": str(app.FLOW_EXTENSION_DIR),
                    "service_worker_registration_info": {"version": "1.0.0"},
                }}}
            }
            (default / "Secure Preferences").write_text(
                json.dumps(preferences), encoding="utf-8"
            )

            version = app.installed_flow_extension_version({"profile_dir": str(profile)})

        self.assertEqual(version, "1.0.0")

    def test_pipeline_start_passes_stable_task_and_expected_count(self):
        controller = FakeController()
        with (
            patch.object(app, "verify_flow_extension_bridge", return_value={"ok": True}),
            patch.object(app, "flow_extension_rpc", return_value={
                "ok": True, "accepted": True, "taskId": "task-7", "state": "queued"
            }) as rpc,
        ):
            result = app.start_flow_extension_pipeline(controller, "prompt", "task-7", 3)

        self.assertTrue(result["accepted"])
        payload = rpc.call_args.args[2]
        self.assertEqual(payload["taskId"], "task-7")
        self.assertEqual(payload["expectedCount"], 3)
        self.assertEqual(payload["settings"]["outputCount"], 3)
        self.assertEqual(payload["settings"]["model"], app.config["scheduler"].get("flow_model", "auto"))
        self.assertIn(payload["runMode"], {"hidden_desktop", "minimized_taskbar"})

    def test_pipeline_start_retries_lost_reply_with_same_task_id(self):
        controller = FakeController()
        calls = []

        def rpc(_controller, action, payload=None, timeout=20):
            calls.append((action, dict(payload or {}), timeout))
            if len(calls) == 1:
                return {"ok": False, "code": "FLOW_BRIDGE_TIMEOUT", "detail": "lost"}
            return {"ok": True, "accepted": True, "taskId": "stable-9", "state": "submitting"}

        with (
            patch.object(app, "verify_flow_extension_bridge", return_value={"ok": True}),
            patch.object(app, "flow_extension_rpc", side_effect=rpc),
        ):
            result = app.start_flow_extension_pipeline(controller, "prompt", "stable-9", 1)

        self.assertTrue(result["accepted"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], calls[1][1])

    def test_dead_saved_pid_is_cleared_without_cim(self):
        account = {"id": 7, "pid": 12345, "main_target_id": "old", "desktop_mode": "VISIBLE"}
        with (
            patch.object(app.os, "name", "nt"),
            patch.object(app, "windows_pid_alive", return_value=False),
            patch.object(app.subprocess, "run") as run,
        ):
            self.assertFalse(app.managed_browser_alive(account))

        run.assert_not_called()
        self.assertEqual(account["pid"], 0)
        self.assertEqual(account["desktop_mode"], "CLOSED")

    def test_cim_timeout_no_longer_escapes_to_scheduler(self):
        account = {"id": 8, "pid": 24680, "profile_dir": "profile"}
        timeout = subprocess.TimeoutExpired("powershell", 6)
        with (
            patch.object(app.os, "name", "nt"),
            patch.object(app, "windows_pid_alive", return_value=True),
            patch.object(app, "account_runtime_profile", return_value="C:\\profile"),
            patch.object(app.subprocess, "run", side_effect=[timeout, timeout]),
        ):
            self.assertTrue(app.managed_browser_alive(account))

    def test_second_technical_failure_removes_account_from_current_batch(self):
        account = {"id": 9, "name": "nine", "status": "READY", "batch_technical_failures": 0}
        failure = app.FlowTaskError("native timeout", "TECHNICAL", False)
        app.batch_available_accounts.add(9)

        with patch.object(app, "save_config"):
            app.mark_account_problem(account, failure, count_failure=False)
            self.assertIn(9, app.batch_available_accounts)
            self.assertEqual(account["runtime_state"], "RESERVE")
            app.mark_account_problem(account, failure, count_failure=False)

        self.assertNotIn(9, app.batch_available_accounts)
        self.assertEqual(account["runtime_state"], "STANDBY")
        self.assertIn("2/2", account["detail"])

    def test_callback_result_does_not_reconnect_playwright(self):
        app.flow_task_reports['finished'] = {
            'token': 'token', 'result': {'state': 'done', 'submitted': True, 'results': [{'key': 'image'}]},
            'received_at': time.monotonic(), 'event': threading.Event(),
        }
        with patch.object(app, 'open_flow_controller') as connect:
            result = app.wait_flow_extension_pipeline({'id': 1}, 'finished')
        connect.assert_not_called()
        self.assertEqual(result, [{'key': 'image'}])

    def test_dispatch_signal_arrives_after_click_and_before_image(self):
        report = {
            'result': {'state': 'submitting', 'submitted': True},
            'received_at': time.monotonic(), 'event': threading.Event(),
        }
        app.flow_task_reports['active'] = report
        dispatch_states = []

        def record_dispatch():
            dispatch_states.append(dict(report['result']))

        def advance_state(_timeout):
            if not report['result'].get('dispatched'):
                report['result'] = {'state': 'submitting', 'submitted': True, 'dispatched': True}
            else:
                self.assertEqual(len(dispatch_states), 1)
                report['result'] = {'state': 'done', 'submitted': True, 'results': [{'key': 'image'}]}

        with patch.object(report['event'], 'wait', side_effect=advance_state):
            result = app.wait_flow_extension_pipeline({'id': 1}, 'active', on_dispatched=record_dispatch)
        self.assertEqual(dispatch_states, [{'state': 'submitting', 'submitted': True, 'dispatched': True}])
        self.assertEqual(result, [{'key': 'image'}])

    def test_callback_requires_task_token_and_rejects_stale_state(self):
        app.flow_task_reports['registered'] = {
            'token': 'secret', 'result': None, 'received_at': 0, 'event': threading.Event(),
        }
        client = app.app.test_client()
        data = {'taskId': 'registered', 'token': 'wrong', 'result': {
            'taskId': 'registered', 'state': 'done', 'updatedAt': 5}}
        self.assertEqual(client.post('/api/flow/task-state', json=data).status_code, 403)
        data['token'] = 'secret'
        self.assertEqual(client.post('/api/flow/task-state', json=data).status_code, 200)
        data['result'] = {'taskId': 'registered', 'state': 'generating', 'updatedAt': 2}
        client.post('/api/flow/task-state', json=data)
        self.assertEqual(app.flow_task_reports['registered']['result']['state'], 'done')

    def test_missing_task_is_uncertain_instead_of_missing_extension(self):
        controller = FakeController()
        controller.close = lambda: None
        with (
            patch.object(app, 'open_flow_controller', return_value=controller),
            patch.object(app, 'flow_extension_rpc', return_value={'ok': False, 'code': 'FLOW_PIPELINE_NOT_FOUND'}),
            patch.object(app.stop_event, 'wait', return_value=False),
        ):
            with self.assertRaises(app.FlowTaskError) as caught:
                app.wait_flow_extension_pipeline({'id': 1}, 'lost')
        self.assertEqual(caught.exception.kind, 'AMBIGUOUS')
        self.assertFalse(caught.exception.retry_safe)


if __name__ == "__main__":
    unittest.main()
