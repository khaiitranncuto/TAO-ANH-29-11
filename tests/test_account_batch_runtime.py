import json
import queue
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import app


class AccountBatchRuntimeTests(unittest.TestCase):
    def test_priority_toggles_are_independent_and_schedule_before_regular_accounts(self):
        regular = {"id": 1, "name": "one", "status": "READY"}
        first = {"id": 2, "name": "two", "status": "READY"}
        second = {"id": 3, "name": "three", "status": "READY"}
        stopped = {"id": 4, "name": "four", "status": "READY", "disabled": True, "priority": True}
        with (
            patch.dict(app.config, {"accounts": [regular, first, second, stopped]}),
            patch.object(app, "save_config") as save,
            patch.object(app, "add_log"),
        ):
            client = app.app.test_client()
            for account_id in (2, 3):
                response = client.post(f"/api/accounts/{account_id}/toggle-priority")
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json["account"]["priority"])

            self.assertTrue(first["priority"])
            self.assertTrue(second["priority"])
            scheduled = app.eligible_accounts()
            self.assertCountEqual(scheduled[:2], [first, second])
            self.assertEqual(scheduled[2:], [regular])

            response = client.post("/api/accounts/2/toggle-priority")
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.json["account"]["priority"])
            self.assertTrue(second["priority"])
            self.assertIs(app.eligible_accounts()[0], second)
            self.assertEqual(save.call_count, 3)

    def test_prompt_load_keeps_sessions_and_batch_reset_skips_live_cdp(self):
        ready = {"id": 1, "name": "one", "status": "READY", "port": 50111,
                 "batch_failed": 4, "batch_startup_failed": 1, "cooldown_until": 9999999999}
        blocked = {"id": 2, "name": "two", "status": "READY", "port": 50112, "batch_failed": 2}
        login = {"id": 3, "name": "three", "status": "LOGIN", "health_issue": "LOGIN_REQUIRED",
                 "needs_check": True, "detail": "Cần đăng nhập", "batch_failed": 3}
        accounts = [ready, blocked, login]

        occupied_ports = {blocked["port"]}

        with (
            patch.dict(app.config, {"accounts": accounts}),
            patch.dict(app.project_state, {"loaded": False, "manifest": ""}),
            patch.object(app, "jobs", []),
            patch.object(app, "close_account_runtime", return_value=True) as close,
            patch.object(app, "cdp_ports_released", side_effect=lambda ports: not ports & occupied_ports),
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
        ):
            response = app.app.test_client().post("/api/jobs/load", json={
                "prompts": "A scene", "style_id": 0, "reset_images": True,
            })
            self.assertEqual(response.status_code, 200)
            close.assert_not_called()
            self.assertEqual([item["batch_failed"] for item in accounts], [4, 2, 3])

            self.assertEqual(app.reset_prompt_account_runtimes(accounts), [2])
            self.assertCountEqual([call.args[0]["id"] for call in close.call_args_list], [1, 2, 3])
            self.assertEqual([item["batch_failed"] for item in accounts], [0, 0, 0])
            self.assertEqual(ready["batch_startup_failed"], 0)
            self.assertEqual(ready["cooldown_until"], 0)
            self.assertEqual(login["detail"], "Cần đăng nhập")
            self.assertEqual(app.eligible_accounts(), [ready])
            occupied_ports.clear()
            self.assertCountEqual(app.eligible_accounts(), [ready, blocked])
            self.assertFalse(blocked.get("prompt_reset_blocked"))

    def test_cdp_port_probe_distinguishes_listener_from_released_port(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            self.assertFalse(app.cdp_ports_released({port}))
        self.assertTrue(app.cdp_ports_released({port}))

    def test_technical_failure_requeues_even_after_old_retry_limit(self):
        account = {"id": 1, "name": "one", "status": "READY"}
        app.config["accounts"] = [account]
        app.batch_available_accounts.add(1)
        app.jobs[:] = [{"id": 1, "prompt": "test", "status": "WAITING",
                       "batch_retry_moves": 1, "batch_retry_limit": 1}]
        with (
            patch.object(app, "open_clean_project"),
            patch.object(app, "generate_one", side_effect=app.FlowTaskError("timeout", "TECHNICAL", True)),
            patch.object(app, "save_config"),
            patch.object(app, "sync_jobs_to_project"),
            patch.object(app, "add_log"),
        ):
            self.assertFalse(app.run_account_worker(account))
        self.assertEqual(app.jobs[0]["status"], "RETRY")

    def test_start_requeues_legacy_held_prompt_and_preserves_completed_image(self):
        done = {"id": 1, "status": "DONE", "results": ["existing.png"]}
        held = {"id": 2, "status": "PENDING_AFTER_ACCOUNT_LIMIT", "prompt": "retry"}
        app.jobs[:] = [done, held]
        with (
            patch.object(app, "eligible_accounts", return_value=[{"id": 1}]),
            patch.object(app.threading, "enumerate", return_value=[]),
            patch.object(app.threading, "Thread") as thread,
            patch.object(app, "sync_jobs_to_project"),
        ):
            response = app.app.test_client().post("/api/jobs/start")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(done, {"id": 1, "status": "DONE", "results": ["existing.png"]})
        self.assertEqual(held["status"], "RETRY")
        thread.return_value.start.assert_called_once()

    def test_selected_redo_preserves_previous_result_and_skips_other_prompts(self):
        selected = {"id": 1, "status": "DONE", "prompt": "redo", "results": ["old.png"]}
        waiting = {"id": 2, "status": "WAITING", "prompt": "untouched"}
        account = {"id": 1, "name": "test", "status": "READY"}
        with (
            patch.object(app, "jobs", [selected, waiting]),
            patch.object(app, "eligible_accounts", return_value=[account]),
            patch.object(app.threading, "Thread") as thread,
            patch.object(app, "sync_jobs_to_project"),
            patch.object(app, "open_clean_project", return_value=None),
            patch.object(app, "generate_one", return_value=["new.png"]) as generate,
            patch.object(app, "add_log"),
            patch.object(app, "run_batch", side_effect=lambda: app.run_account_worker(account)),
            patch.dict(app.project_state, {"video_running": False}),
        ):
            result = app.app.test_client().post("/api/jobs/start", json={"job_ids": [1]})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(selected["results"], ["old.png"])
            batch = thread.call_args.kwargs
            batch["target"](*batch["args"])
            generate.assert_called_once_with(account, "redo", 1)
            self.assertEqual(selected["results"], ["new.png"])
            self.assertEqual(waiting["status"], "WAITING")

    def setUp(self):
        self.old_accounts = app.config.get("accounts", [])
        self.old_jobs = list(app.jobs)
        self.old_timing = dict(app.batch_timing)
        app.batch_active_accounts.clear()
        app.batch_available_accounts.clear()
        app.stop_event.clear()

    def tearDown(self):
        app.config["accounts"] = self.old_accounts
        app.jobs[:] = self.old_jobs
        app.batch_timing.update(self.old_timing)
        app.batch_active_accounts.clear()
        app.batch_available_accounts.clear()
        app.stop_event.clear()

    def test_success_and_failure_counters_are_independent(self):
        account = {
            "id": 1, "success_count": 8, "failure_count": 3,
            "batch_completed": 0, "batch_failed": 0, "batch_failure_rounds": 1,
        }

        app.record_batch_success(account)
        app.record_batch_success(account)
        app.record_batch_failure(account)

        self.assertEqual(account["batch_completed"], 2)
        self.assertEqual(account["batch_failed"], 1)
        self.assertEqual(account["success_count"], 10)
        self.assertEqual(account["failure_count"], 3)
        self.assertEqual(account["batch_failure_rounds"], 0)

    def test_unconfirmed_submission_retries_after_waiting_prompts(self):
        account = {"id": 1, "name": "test", "status": "READY"}
        app.jobs[:] = [
            {"id": 1, "prompt": "first", "status": "WAITING"},
            {"id": 2, "prompt": "second", "status": "WAITING"},
        ]
        failure = app.FlowTaskError("unconfirmed click", "SUBMISSION_UNKNOWN", True, retry_safe=False)
        with (
            patch.object(app, "open_clean_project", return_value=None),
            patch.object(app, "generate_one", side_effect=[failure, ["2.png"], ["1.png"]]) as generate,
            patch.object(app, "FLOW_ACCOUNT_SUCCESS_REST_SECONDS", 0),
            patch.object(app, "sync_jobs_to_project"),
            patch.object(app, "add_log"),
        ):
            self.assertTrue(app.run_account_worker(account))
        self.assertEqual([call.args[2] for call in generate.call_args_list], [1, 2, 1])
        self.assertEqual([(job["id"], job["status"]) for job in app.jobs], [(2, "DONE"), (1, "DONE")])
        self.assertEqual(account["batch_failed"], 1)

    def test_uncertain_generate_returns_to_queue_for_another_account(self):
        account = {'id': 1, 'name': 'test', 'status': 'READY'}
        app.config['accounts'] = [account]
        app.jobs[:] = [{'id': 1, 'prompt': 'test prompt', 'status': 'WAITING', 'account_id': 0}]
        app.batch_available_accounts.update({1, 2})
        failure = app.FlowTaskError('lost result', 'AMBIGUOUS', True, retry_safe=False)
        with (
            patch.object(app, 'open_clean_project'),
            patch.object(app, 'generate_one', side_effect=failure) as generate,
            patch.object(app, 'save_config'),
            patch.object(app, 'sync_jobs_to_project'),
            patch.object(app, 'add_log'),
        ):
            self.assertFalse(app.run_account_worker(account))
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(app.jobs[0]['status'], 'RETRY')
        self.assertEqual(app.jobs[0]['account_id'], 0)
        self.assertEqual(app.jobs[0]['failed_account_ids'], [1])
        self.assertFalse(account['needs_check'])
        self.assertIn(1, app.batch_available_accounts)
        self.assertEqual(account['replacement_wait_seconds'], 5.0)

    def test_abnormal_prompt_stays_queued_when_account_returns_to_reserve(self):
        account = {'id': 1, 'name': 'test', 'status': 'READY'}
        app.config['accounts'] = [account]
        app.jobs[:] = [{'id': 1, 'prompt': 'test prompt', 'status': 'WAITING', 'account_id': 0}]
        app.batch_available_accounts.add(1)
        failure = app.FlowTaskError('unusual activity', 'ABNORMAL_ACTIVITY', True, retry_safe=False)
        with (
            patch.object(app, 'open_clean_project'),
            patch.object(app, 'generate_one', side_effect=failure) as generate,
            patch.object(app, 'save_config'),
            patch.object(app, 'sync_jobs_to_project'),
            patch.object(app, 'add_log'),
            patch.object(app.stop_event, "wait", return_value=False),
        ):
            self.assertFalse(app.run_account_worker(account))
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(app.jobs[0]['status'], 'RETRY')
        self.assertEqual(account['runtime_state'], 'RESERVE')
        self.assertFalse(account.get('needs_check', False))
        self.assertIn(1, app.batch_available_accounts)

    def test_account_moves_to_reserve_tail_after_two_consecutive_prompt_failures(self):
        account = {"id": 1, "name": "one", "status": "READY", "batch_failure_rounds": 0}
        failure = app.FlowTaskError("prompt failed", "PROMPT", True)
        app.batch_available_accounts.add(1)
        with patch.object(app, "save_config"), patch.object(app, "add_log"):
            self.assertFalse(app.register_batch_generation_failure(account, failure))
            self.assertIn(1, app.batch_available_accounts)
            self.assertTrue(app.register_batch_generation_failure(account, failure))
        self.assertIn(1, app.batch_available_accounts)
        self.assertEqual(account["batch_failure_rounds"], 0)
        self.assertEqual(account["runtime_state"], "RESERVE")

    def test_prompt_limit_also_rotates_after_two_failures_without_timed_cooldown(self):
        account = {
            "id": 2, "name": "two", "status": "READY", "runtime_state": "ACTIVE",
            "batch_failure_rounds": 0, "cooldown_until": 0.0,
        }
        failure = app.FlowTaskError("temporary prompt rate limit", "COOLDOWN", True)
        app.batch_available_accounts.add(2)

        with patch.object(app, "save_config"), patch.object(app, "add_log"):
            self.assertFalse(app.register_batch_generation_failure(account, failure))
            self.assertTrue(app.register_batch_generation_failure(account, failure))

        self.assertIn(2, app.batch_available_accounts)
        self.assertEqual(account["runtime_state"], "RESERVE")
        self.assertEqual(account["cooldown_until"], 0.0)

    def test_abnormal_activity_counts_toward_two_failure_rotation(self):
        account = {"id": 5, "name": "five", "batch_failure_rounds": 0}
        failure = app.FlowTaskError("unusual activity", "ABNORMAL_ACTIVITY", True)
        self.assertFalse(app.register_batch_generation_failure(account, failure))
        self.assertEqual(account["batch_failure_rounds"], 1)
        self.assertTrue(app.register_batch_generation_failure(account, failure))
        self.assertEqual(account["batch_failure_rounds"], 0)

    def test_legacy_ready_cooldown_returns_to_reserve_ring(self):
        account = {
            "id": 3, "name": "three", "status": "READY", "disabled": False,
            "runtime_state": "STANDBY", "cooldown_until": app.time.time() + 3600,
        }
        app.config["accounts"] = [account]

        self.assertEqual(app.eligible_accounts(), [account])
        self.assertEqual(account["cooldown_until"], 0.0)
        self.assertEqual(account["runtime_state"], "RESERVE")

    def test_first_prompt_failure_retries_same_account_and_success_resets_streak(self):
        account = {
            "id": 1, "name": "one", "status": "READY", "runtime_state": "STANDBY",
            "disabled": False, "batch_failure_rounds": 0, "batch_completed": 0,
            "batch_failed": 0, "success_count": 0, "failure_count": 0,
        }
        app.config["accounts"] = [account]
        app.batch_available_accounts.add(1)
        app.jobs[:] = [{
            "id": 1, "prompt": "test", "status": "WAITING", "account_id": 0,
            "retry_count": 0, "retry_round": 0, "failed_account_ids": [],
        }]
        prompt_failure = app.FlowTaskError("could not generate", "PROMPT", True)
        with (
            patch.object(app, "open_clean_project"),
            patch.object(app, "generate_one", side_effect=[prompt_failure, ["image.png"]]) as generate,
            patch.object(app, "sync_jobs_to_project"),
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
        ):
            completed = app.run_account_worker(account)

        self.assertTrue(completed)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(app.jobs[0]["status"], "DONE")
        self.assertEqual(account["batch_failure_rounds"], 0)
        self.assertEqual(account["batch_failed"], 1)

    def test_successful_account_stays_on_worker_and_drains_next_prompt(self):
        account = {
            "id": 1, "name": "one", "status": "READY", "runtime_state": "STANDBY",
            "disabled": False, "batch_failure_rounds": 0, "batch_completed": 0,
            "batch_failed": 0, "success_count": 0, "failure_count": 0,
        }
        app.config["accounts"] = [account]
        app.batch_available_accounts.add(1)
        app.jobs[:] = [
            {"id": 1, "prompt": "first", "status": "WAITING", "account_id": 0,
             "retry_count": 0, "retry_round": 0, "failed_account_ids": []},
            {"id": 2, "prompt": "second", "status": "WAITING", "account_id": 0,
             "retry_count": 0, "retry_round": 0, "failed_account_ids": []},
        ]

        with (
            patch.object(app, "open_clean_project") as prepare,
            patch.object(app, "generate_one", return_value=["image.png"]) as generate,
            patch.object(app, "sync_jobs_to_project"),
            patch.object(app, "add_log"),
            patch.object(app.stop_event, "wait", return_value=False) as wait,
        ):
            completed = app.run_account_worker(account)

        self.assertTrue(completed)
        controller = prepare.return_value
        self.assertEqual([call.kwargs["prepared"] for call in generate.call_args_list], [controller, controller])
        controller.close.assert_called_once_with()
        wait.assert_called_once_with(3.0)
        self.assertEqual(app.jobs[0]["status"], "DONE")
        self.assertEqual(app.jobs[1]["status"], "DONE")
        self.assertEqual(account["runtime_state"], "STANDBY")

    def test_failed_prompts_return_to_queue_tail_until_they_succeed(self):
        account = {"id": 1, "name": "one", "status": "READY"}
        app.batch_available_accounts.add(1)
        app.jobs[:] = [
            {"id": 1, "prompt": "first", "status": "WAITING"},
            {"id": 2, "prompt": "second", "status": "WAITING"},
            {"id": 3, "prompt": "third", "status": "WAITING"},
        ]
        attempts = []
        failures_left = {1: 3, 2: 1, 3: 0}

        def generate_image(account, prompt, job_id, **kwargs):
            attempts.append(job_id)
            if failures_left[job_id]:
                failures_left[job_id] -= 1
                raise app.FlowTaskError("retryable", "PROMPT", True)
            return [f"{job_id}.png"]

        with (
            patch.object(app, "open_clean_project"),
            patch.object(app, "generate_one", side_effect=generate_image),
            patch.object(app, "save_config"),
            patch.object(app, "sync_jobs_to_project"),
            patch.object(app, "add_log"),
            patch.object(app.stop_event, "wait", return_value=False),
        ):
            self.assertFalse(app.run_account_worker(account))
            self.assertEqual([job["id"] for job in app.jobs], [3, 1, 2])
            self.assertTrue(app.run_account_worker(account))
        self.assertEqual(attempts, [1, 2, 3, 1, 2, 1, 1])
        self.assertTrue(all(job["status"] == "DONE" for job in app.jobs))

    def test_retry_waits_for_first_pass_on_other_worker(self):
        account = {"id": 1, "name": "one", "status": "READY"}
        initial = {"id": 1, "status": "RUNNING", "account_id": 2}
        retry = {"id": 2, "status": "RETRY", "retry_count": 1, "prompt": "retry"}
        app.jobs[:] = [initial, retry]

        def finish_initial(seconds):
            self.assertEqual(retry["status"], "RETRY")
            initial["status"] = "DONE"
            return False

        with (
            patch.object(app, "open_clean_project"),
            patch.object(app, "generate_one", return_value=["image.png"]) as generate,
            patch.object(app, "sync_jobs_to_project"),
            patch.object(app, "add_log"),
            patch.object(app.stop_event, "wait", side_effect=finish_initial) as wait,
        ):
            self.assertTrue(app.run_account_worker(account))
        wait.assert_called_once_with(0.5)
        self.assertEqual(generate.call_args.args[2], 2)

    def test_replacement_waits_after_close_and_before_opening_reserve(self):
        first = {"id": 1, "name": "first", "replacement_wait_seconds": 3.0}
        reserve = {"id": 2, "name": "reserve"}
        pool = queue.Queue()
        pool.put(first)
        pool.put(reserve)
        app.batch_available_accounts.update({1, 2})
        events = []

        def run(account):
            events.append(("run", account["id"]))
            return account["id"] == 2

        with (
            patch.object(app, "run_account_worker", side_effect=run),
            patch.object(app, "close_account_runtime", side_effect=lambda a: events.append(("close", a["id"])) or True),
            patch.object(app.stop_event, "wait", side_effect=lambda seconds: events.append(("wait", seconds)) or False),
            patch.object(app, "add_log"),
        ):
            app.run_worker_slot(1, pool)
        self.assertEqual(events[:4], [("run", 1), ("close", 1), ("wait", 3.0), ("run", 2)])

    def test_healthy_account_finishes_slot_without_starting_reserve(self):
        first = {"id": 1, "name": "first", "runtime_state": "ACTIVE", "disabled": False, "status": "READY"}
        reserve = {"id": 2, "name": "reserve", "runtime_state": "RESERVE", "disabled": False, "status": "READY"}
        pool = queue.Queue()
        pool.put(first)
        pool.put(reserve)
        app.batch_available_accounts.update({1, 2})

        with (
            patch.object(app, "run_account_worker", return_value=True) as run,
            patch.object(app, "close_account_runtime", return_value=True) as close,
            patch.object(app, "add_log"),
        ):
            app.run_worker_slot(1, pool)

        run.assert_called_once_with(first)
        close.assert_called_once_with(first)
        self.assertEqual(first["runtime_state"], "STANDBY")
        self.assertIs(pool.get_nowait(), reserve)

    def test_failed_active_profile_closes_before_reserve_is_started(self):
        first = {"id": 1, "name": "first", "runtime_state": "ACTIVE", "disabled": False, "status": "READY"}
        reserve = {"id": 2, "name": "reserve", "runtime_state": "RESERVE", "disabled": False, "status": "READY"}
        pool = queue.Queue()
        pool.put(first)
        pool.put(reserve)
        app.batch_available_accounts.update({1, 2})
        events = []

        def run(account):
            events.append(("run", account["id"]))
            return account["id"] == 2

        def close(account):
            events.append(("close", account["id"]))
            return True

        with (
            patch.object(app, "run_account_worker", side_effect=run),
            patch.object(app, "close_account_runtime", side_effect=close),
            patch.object(app, "add_log"),
            patch.object(app.stop_event, "wait", return_value=False),
        ):
            app.run_worker_slot(1, pool)

        self.assertEqual(events[:4], [("run", 1), ("close", 1), ("run", 2), ("close", 2)])
        self.assertEqual(first["runtime_state"], "COOLDOWN")
        self.assertEqual(reserve["runtime_state"], "STANDBY")

    def test_cooling_account_is_skipped_until_its_rest_expires(self):
        cooling = {"id": 1, "cooldown_until": 160.0}
        reserve = {"id": 2}
        pool = queue.Queue()
        pool.put(cooling)
        pool.put(reserve)
        app.batch_available_accounts.update({1, 2})
        with patch.object(app.time, "time", return_value=100.0):
            self.assertIs(app.take_ready_batch_account(pool), reserve)
            self.assertIsNone(app.take_ready_batch_account(pool))
        with patch.object(app.time, "time", return_value=160.0):
            self.assertIs(app.take_ready_batch_account(pool), cooling)

    def test_verified_account_rejoins_queue_only_once(self):
        verified = {"id": 2, "name": "verified", "status": "READY"}
        pool = queue.Queue()
        app.jobs[:] = [{"id": 1, "status": "WAITING"}]
        app.batch_available_accounts.add(1)
        with patch.object(app, "batch_account_pool", pool), patch.object(app, "add_log"):
            app.return_verified_account_to_batch(verified)
            app.return_verified_account_to_batch(verified)
        self.assertEqual(app.batch_available_accounts, {1, 2})
        self.assertIs(pool.get_nowait(), verified)
        self.assertTrue(pool.empty())

    def test_deferred_cleanup_requeues_only_after_success_in_same_batch(self):
        for results, same_batch in [([True], True), ([False, True], True), ([False], True), ([True], False)]:
            with self.subTest(results=results, same_batch=same_batch):
                account = {"id": 1, "name": "test", "status": "READY", "runtime_state": "CLEANUP"}
                pool = queue.Queue()
                active_pool = pool if same_batch else queue.Queue()
                app.jobs[:] = [{"id": 1, "status": "WAITING"}]
                app.batch_available_accounts.clear()
                app.deferred_profile_cleanup[1] = pool

                with (
                    patch.object(app, "batch_account_pool", active_pool),
                    patch.object(app, "close_account_runtime", side_effect=results) as close,
                    patch.object(app, "PROFILE_CLEANUP_RETRY_SECONDS", 0),
                    patch.object(app, "PROFILE_CLEANUP_TIMEOUT_SECONDS", 0 if results == [False] else 120),
                    patch.object(app, "open_browser") as open_browser,
                    patch.object(app, "save_config"),
                    patch.object(app, "add_log"),
                ):
                    app.finish_deferred_profile_cleanup(account, pool)
                self.assertEqual(close.call_count, len(results) if same_batch else 0)
                open_browser.assert_not_called()
                if results[-1] and same_batch:
                    self.assertIs(pool.get_nowait(), account)
                    self.assertIn(1, app.batch_available_accounts)
                    self.assertEqual(account["runtime_state"], "RESERVE")
                else:
                    self.assertNotIn(1, app.batch_available_accounts)
                    self.assertEqual(account["runtime_state"], "STANDBY")
                self.assertTrue(pool.empty())
                self.assertTrue(active_pool.empty())
                self.assertNotIn(1, app.deferred_profile_cleanup)

    def test_profile_that_cannot_close_is_not_requeued_to_hang_again(self):
        broken = {"id": 1, "name": "broken", "runtime_state": "ACTIVE", "disabled": False, "status": "READY"}
        reserve = {"id": 2, "name": "reserve", "runtime_state": "RESERVE", "disabled": False, "status": "READY"}
        pool = queue.Queue()
        pool.put(broken)
        pool.put(reserve)
        app.batch_available_accounts.update({1, 2})

        with (
            patch.object(app, "run_account_worker", side_effect=[False, True]) as run,
            patch.object(app, "close_account_runtime", side_effect=[False, True]),
            patch.object(app, "add_log"),
        ):
            app.run_worker_slot(1, pool)

        self.assertEqual([call.args[0]["id"] for call in run.call_args_list], [1, 2])
        self.assertNotIn(1, app.batch_available_accounts)
        self.assertFalse(broken.get("needs_check"))
        self.assertEqual(broken["status"], "READY")

    def test_worker_crash_releases_its_running_prompt(self):
        account = {"id": 7, "name": "broken", "runtime_state": "ACTIVE", "disabled": False, "status": "READY"}
        app.jobs[:] = [{"id": 4, "status": "RUNNING", "account_id": 7, "detail": "working"}]
        pool = queue.Queue()
        pool.put(account)
        app.batch_available_accounts.add(7)

        with (
            patch.object(app, "run_account_worker", side_effect=RuntimeError("worker died")),
            patch.object(app, "close_account_runtime", return_value=False),
            patch.object(app, "add_log"),
        ):
            app.run_worker_slot(1, pool)

        self.assertEqual(app.jobs[0]["status"], "RETRY")
        self.assertEqual(app.jobs[0]["account_id"], 0)

    def test_batch_does_not_close_all_profiles_before_dispatching_workers(self):
        accounts = [
            {"id": 1, "name": "active", "pid": 1234},
            {"id": 2, "name": "reserve", "pid": 5678},
        ]
        with (
            patch.dict(app.config, {"accounts": accounts}),
            patch.dict(app.config["scheduler"], {"active_threads": 1}),
            patch.object(app, "eligible_accounts", return_value=accounts),
            patch.object(app, "close_account_runtime") as close,
            patch.object(app, "reset_prompt_account_runtimes") as reset,
            patch.object(app, "run_worker_slot") as run,
            patch.object(app, "BatchReport"),
            patch.object(app, "result_output_directory", return_value=app.RESULT_DIR / "test-unused"),
            patch.object(app, "add_log"),
            patch.object(app, "save_config"),
        ):
            app.run_batch()

        run.assert_called_once()
        close.assert_not_called()
        reset.assert_not_called()
        self.assertEqual([account["pid"] for account in accounts], [1234, 5678])

    def test_saved_thread_changes_resize_the_running_batch_at_prompt_boundaries(self):
        accounts = [{"id": i, "name": f"account {i}", "status": "READY"} for i in range(1, 6)]
        jobs = [{"id": i, "prompt": "test", "status": "WAITING"} for i in range(1, 13)]
        first_prompt_release = threading.Event()
        remaining_prompts_release = threading.Event()
        started = queue.Queue()

        def generate(account, prompt, job_id):
            started.put((app.flow_worker_slot.number, job_id))
            gate = first_prompt_release if job_id <= 5 else remaining_prompts_release
            if not gate.wait(10):
                raise AssertionError("Test did not release the prompt")
            return [f"{job_id}.png"]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(app, "DATA_DIR", Path(directory)),
            patch.object(app, "CONFIG_PATH", Path(directory) / "accounts.json"),
            patch.object(app, "jobs", jobs),
            patch.object(app, "stop_event", threading.Event()),
            patch.object(app, "FLOW_ACCOUNT_SUCCESS_REST_SECONDS", 0),
            patch.dict(app.config, {"accounts": accounts}),
            patch.dict(app.config["scheduler"], {"active_threads": 1}),
            patch.object(app, "eligible_accounts", return_value=accounts),
            patch.object(app, "open_clean_project", return_value=None),
            patch.object(app, "close_account_runtime", return_value=True),
            patch.object(app, "generate_one", side_effect=generate),
            patch.object(app, "sync_jobs_to_project"),
            patch.object(app, "BatchReport"),
            patch.object(app, "result_output_directory", return_value=Path(directory)),
            patch.object(app, "add_log"),
        ):
            client = app.app.test_client()
            batch = threading.Thread(target=app.run_batch, name="flow-batch", daemon=True)
            batch.start()
            try:
                self.assertEqual(started.get(timeout=5), (1, 1))
                self.assertEqual(client.post("/api/settings", json={"active_threads": 5}).status_code, 200)
                additional = [started.get(timeout=5) for _ in range(4)]
                self.assertCountEqual([slot for slot, _ in additional], [2, 3, 4, 5])
                self.assertEqual(client.post("/api/settings", json={"active_threads": 2}).status_code, 200)
                self.assertEqual(client.post("/api/settings", json={"logo_cleanup_threads": 3}).status_code, 200)
                saved = json.loads(app.CONFIG_PATH.read_text(encoding="utf-8"))["scheduler"]
                self.assertEqual((saved["active_threads"], saved["logo_cleanup_threads"]), (2, 3))
                first_prompt_release.set()
                self.assertCountEqual([started.get(timeout=5)[0] for _ in range(2)], [1, 2])
                deadline = time.monotonic() + 5
                while len(app.batch_active_accounts) > 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(app.batch_active_accounts), 2)
                self.assertTrue(all(job["status"] == "DONE" for job in jobs[:5]))
            finally:
                first_prompt_release.set()
                remaining_prompts_release.set()
                batch.join(timeout=10)
            self.assertFalse(batch.is_alive())
            self.assertTrue(all(job["status"] == "DONE" for job in jobs))

    def test_logo_limit_changes_while_cleanup_workers_are_waiting(self):
        started = queue.Queue()
        release = [threading.Event() for _ in range(3)]

        def clean(image, regions, jpeg):
            started.put(image)
            if not release[image].wait(5):
                raise AssertionError("Test did not release logo cleanup")
            return image

        with (
            patch.dict(app.config["scheduler"], {"logo_cleanup_threads": 1}),
            patch.object(app, "clean_image_bytes", side_effect=clean),
            patch.object(app, "save_config"),
            ThreadPoolExecutor(max_workers=3) as executor,
        ):
            client = app.app.test_client()
            futures = [executor.submit(app.run_logo_cleanup, image, {}, False) for image in range(3)]
            try:
                first = started.get(timeout=3)
                with self.assertRaises(queue.Empty):
                    started.get(timeout=0.1)
                self.assertEqual(client.post("/api/settings", json={"logo_cleanup_threads": 2}).status_code, 200)
                second = started.get(timeout=3)
                self.assertEqual(client.post("/api/settings", json={"logo_cleanup_threads": 1}).status_code, 200)
                release[first].set()
                self.assertEqual(futures[first].result(timeout=3), first)
                with self.assertRaises(queue.Empty):
                    started.get(timeout=0.1)
                release[second].set()
                self.assertNotIn(started.get(timeout=3), (first, second))
            finally:
                for event in release:
                    event.set()

    def test_start_resets_all_visible_account_counters_before_response(self):
        accounts = [
            {"id": 1, "name": "one", "batch_completed": 9, "batch_failed": 1, "batch_startup_failed": 2, "batch_attempted": True},
            {"id": 2, "name": "two", "batch_completed": 4, "batch_failed": 3, "batch_startup_failed": 1, "batch_attempted": True},
        ]
        app.config["accounts"] = accounts
        app.jobs[:] = [{"id": 1, "status": "WAITING"}]

        with (
            patch.object(app, "eligible_accounts", return_value=accounts),
            patch.object(app.threading, "enumerate", return_value=[]),
            patch.object(app.threading, "Thread") as thread,
        ):
            response = app.app.test_client().post("/api/jobs/start", json={})

        self.assertEqual(response.status_code, 200)
        self.assertEqual([(a["batch_completed"], a["batch_failed"]) for a in accounts], [(0, 0), (0, 0)])
        self.assertEqual([(a["batch_startup_failed"], a["batch_attempted"]) for a in accounts], [(0, False), (0, False)])
        thread.return_value.start.assert_called_once()

    def test_start_clears_stale_stop_before_starting_batch_thread(self):
        account = {"id": 1, "name": "one", "status": "READY"}
        app.config["accounts"] = [account]
        app.jobs[:] = [{"id": 1, "status": "WAITING"}]
        app.stop_event.set()

        with (
            patch.object(app, "eligible_accounts", return_value=[account]),
            patch.object(app.threading, "enumerate", return_value=[]),
            patch.object(app.threading, "Thread") as thread,
        ):
            response = app.app.test_client().post("/api/jobs/start", json={})

        self.assertEqual(response.status_code, 200)
        self.assertFalse(app.stop_event.is_set())
        thread.return_value.start.assert_called_once()

    def test_stop_request_is_not_cleared_and_marks_running_job(self):
        app.jobs[:] = [{"id": 1, "status": "RUNNING", "detail": "working"}]
        app.config["accounts"] = [{"id": 1, "runtime_state": "ACTIVE", "detail": "working"}]

        with patch.object(app, "add_log"):
            response = app.app.test_client().post("/api/jobs/stop", json={})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(app.stop_event.is_set())
        self.assertIn("Đang dừng", app.jobs[0]["detail"])
        self.assertIn("Đang dừng", app.config["accounts"][0]["detail"])

    def test_stop_request_pauses_quick_workflow_only_when_it_owns_image_generation(self):
        for owner in (None, 123):
            with (
                self.subTest(owner=owner),
                patch.object(app, "quick_render_owner", owner),
                patch.object(app.audio_workflow, "stop_automatic") as stop_automatic,
                patch.object(app, "add_log"),
            ):
                response = app.app.test_client().post("/api/jobs/stop", json={})

                self.assertEqual(response.status_code, 200)
                self.assertEqual(stop_automatic.call_count, int(owner is not None))

    def test_open_action_opens_the_selected_browser_on_taskbar(self):
        account = {
            "id": 7, "name": "account@example.com", "profile_dir": "profile", "port": 9007,
            "status": "READY",
        }
        with (
            patch.object(app, "find_account", return_value=account),
            patch.object(app, "open_browser") as open_browser,
            patch.object(app, "ensure_browser_minimized_taskbar", return_value=True) as ensure_taskbar,
            patch.object(app, "verify_live_flow_account", return_value=(True, "ready")),
            patch.object(app, "save_config"),
        ):
            response = app.app.test_client().post("/api/accounts/7/open", json={})

        self.assertEqual(response.status_code, 200)
        open_browser.assert_called_once_with(account, minimized=True)
        ensure_taskbar.assert_called_once_with(account)

    def test_project_preparation_rotates_after_first_failure(self):
        account = {
            "id": 7, "name": "account@example.com", "status": "READY",
            "runtime_state": "STANDBY", "failure_count": 4, "disabled": False,
        }
        app.jobs[:] = []
        with (
            patch.object(app, "open_clean_project", side_effect=RuntimeError("temporary")) as prepare,
            patch.object(app, "capture_flow_diagnostic"),
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
            patch.object(app.stop_event, "wait", return_value=False),
        ):
            completed = app.run_account_worker(account)

        self.assertFalse(completed)
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(account["failure_count"], 4)
        self.assertEqual(account["runtime_state"], "RESERVE")
        self.assertEqual(account["cooldown_until"], 0.0)
        self.assertEqual(account["batch_startup_failed"], 1)
        self.assertFalse(account["needs_check"])
        self.assertEqual(account["replacement_wait_seconds"], 5.0)

    def test_project_preparation_failure_is_not_counted_as_image_failure(self):
        account = {
            "id": 8, "name": "account@example.com", "status": "READY",
            "runtime_state": "STANDBY", "failure_count": 6, "disabled": False,
        }
        with (
            patch.object(app, "open_clean_project", side_effect=RuntimeError("setting not ready")) as prepare,
            patch.object(app, "capture_flow_diagnostic"),
            patch.object(app, "save_config"),
            patch.object(app, "add_log"),
            patch.object(app.stop_event, "wait", return_value=False),
        ):
            completed = app.run_account_worker(account)

        self.assertFalse(completed)
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(account["failure_count"], 6)
        self.assertEqual(account["batch_startup_failed"], 1)
        self.assertFalse(account["needs_check"])

    def test_accounts_needing_check_are_not_eligible_until_refreshed(self):
        account = {
            "id": 10, "name": "check", "status": "READY", "disabled": False,
            "needs_check": True, "cooldown_until": 0.0,
        }
        app.config["accounts"] = [account]

        self.assertEqual(app.eligible_accounts(), [])
        public = app.public_account(account)
        self.assertEqual(public["display_status"], "CẦN KIỂM TRA")
        self.assertEqual(public["display_status_code"], "NEEDS_CHECK")

    def test_dead_profile_stuck_returns_to_reserve_ring(self):
        account = {
            "id": 11, "name": "stale", "status": "OFFLINE", "disabled": False,
            "needs_check": True, "health_issue": "PROFILE_STUCK", "pid": 4321,
            "runtime_state": "STANDBY", "cooldown_until": 0.0,
        }
        app.config["accounts"] = [account]

        with patch.object(app, "windows_pid_alive", return_value=False):
            self.assertEqual(app.eligible_accounts(), [account])

        self.assertFalse(account["needs_check"])
        self.assertEqual(account["health_issue"], "")
        self.assertEqual(account["pid"], 0)
        self.assertEqual(account["runtime_state"], "RESERVE")

    def test_live_profile_stuck_is_blocked_until_the_process_exits(self):
        account = {
            "id": 12, "name": "live", "status": "OFFLINE", "disabled": False,
            "needs_check": True, "health_issue": "PROFILE_STUCK", "pid": 4322,
            "runtime_state": "STANDBY", "cooldown_until": 0.0,
        }
        app.config["accounts"] = [account]

        with patch.object(app, "windows_pid_alive", return_value=True):
            self.assertEqual(app.eligible_accounts(), [])

        self.assertTrue(account["needs_check"])
        self.assertEqual(account["health_issue"], "PROFILE_STUCK")
        self.assertEqual(account["pid"], 4322)
        self.assertEqual(account["runtime_state"], "STANDBY")


if __name__ == "__main__":
    unittest.main()
