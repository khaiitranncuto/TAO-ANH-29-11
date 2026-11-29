import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import app
import flow_direct
from runtime_reports import BatchReport
from tests.test_flow_settings_dom import FlowSettingsDomTests


class HealthUpgradeTests(unittest.TestCase):
    def test_last_ui_tab_closes_server_but_reload_and_other_tabs_keep_it_open(self):
        client = app.app.test_client()
        with (
            patch.object(app, 'ui_tabs', set()),
            patch.object(app, 'ui_close_timer', None),
            patch.object(app, 'stop_event', threading.Event()),
            patch.object(app.threading, 'Timer') as timer,
            patch.object(app, 'close_all_managed_browsers', return_value=1) as close,
            patch.object(app, 'ui_shutdown_server') as shutdown,
            patch.object(app, 'add_log'),
        ):
            client.get('/')
            first, = app.ui_tabs
            client.get('/')
            second, = app.ui_tabs - {first}
            self.assertEqual(client.post('/api/system/ui-tab', json={'tab': first, 'open': False}).status_code, 204)
            timer.assert_not_called()
            client.post('/api/system/ui-tab', json={'tab': second, 'open': False})
            client.get('/')
            with patch.object(app.threading, 'current_thread', return_value=timer.return_value):
                app.close_after_last_ui_tab()
            close.assert_not_called()
            reloaded, = app.ui_tabs
            client.post('/api/system/ui-tab', json={'tab': reloaded, 'open': False})
            with (
                patch.object(app.threading, 'current_thread', return_value=timer.return_value),
                patch.object(app.threading, 'enumerate', return_value=[]),
            ):
                app.close_after_last_ui_tab()
            close.assert_called_once_with()
            shutdown.assert_called_once_with()
            self.assertTrue(app.stop_event.is_set())

    def test_hidden_runtime_close_terminates_the_managed_tree_before_checking_cdp(self):
        account = {'id': 900, 'pid': 1234, 'port': 9222, 'desktop_mode': 'HIDDEN_DESKTOP'}
        with (
            patch.object(app, 'managed_browser_alive', side_effect=[True, False]),
            patch.object(app, 'stop_unresponsive_managed_browser') as terminate,
            patch.object(app, 'close_managed_browser_gracefully') as graceful,
            patch.object(app, 'cdp_ports_released', return_value=True) as released,
        ):
            self.assertTrue(app.close_account_runtime(account))
        terminate.assert_called_once_with(account)
        graceful.assert_not_called()
        released.assert_called_once_with({9222})
        self.assertEqual(account['pid'], 0)

    def test_startup_can_recover_the_pinned_chrome_error_tab(self):
        account = {'id': 900, 'main_target_id': 'flow-tab'}
        error_tab = {'type': 'page', 'id': 'flow-tab', 'url': 'chrome-error://chromewebdata/'}
        blank_tab = {'type': 'page', 'id': 'other', 'url': 'about:blank'}
        with patch.object(app, 'targets', return_value=[blank_tab, error_tab]):
            self.assertIs(app.flow_target(account, allow_blank=True), error_tab)
            with self.assertRaises(RuntimeError):
                app.flow_target(account)

    def test_runtime_close_requires_cdp_port_to_be_released(self):
        account = {'id': 900, 'pid': 1234, 'port': 9222, 'helper_port': 9322}
        with (patch.object(app, 'close_managed_browser_gracefully', return_value=True),
              patch.object(app, 'cdp_ports_released', return_value=False) as released,
              patch.object(app.time, 'monotonic', side_effect=[0, 3]),
              patch.object(app, 'cleanup_runtime_profile_clone') as cleanup):
            self.assertFalse(app.close_account_runtime(account))
        released.assert_called_once_with({9322})
        cleanup.assert_not_called()
        self.assertEqual(account['pid'], 1234)

    def check(self, snapshots, prior='', acknowledge=False, engine='playwright'):
        account = {'id': 900, 'name': 'test', 'status': 'READY',
                   'needs_check': bool(prior), 'health_issue': prior}
        controller = Mock()
        controller.eval.side_effect = snapshots
        old = app.config['scheduler'].copy()
        try:
            app.config['scheduler']['runtime_engine'] = engine
            with (patch.object(app, 'flow_target', return_value={}),
                  patch.object(app, 'open_flow_controller', return_value=controller),
                  patch.object(app, 'poll_flow_account_state', return_value={'authenticated': True}),
                  patch.object(app, 'verify_flow_extension_bridge') as bridge,
                  patch.object(app, 'save_config')):
                ok, _ = app.verify_live_flow_account(account, acknowledge=acknowledge)
        finally:
            app.config['scheduler'] = old
        bridge.assert_not_called()
        return ok, account

    def test_empty_warning_snapshot_is_not_ready(self):
        ok, account = self.check([{}])
        self.assertFalse(ok)
        self.assertEqual(account['health_issue'], 'ACCOUNT_STATE_UNKNOWN')

    def test_warning_during_direct_session_check_is_not_cleared(self):
        ok, account = self.check([{'accountIssue': True,
            'accountIssueKind': 'ABNORMAL_ACTIVITY', 'accountIssueDetail': 'unusual activity'}], engine='extension')
        self.assertFalse(ok)
        self.assertEqual(account['health_issue'], 'ABNORMAL_ACTIVITY')

    def test_refresh_does_not_clear_saved_uncertain_or_abnormal_task(self):
        for issue in ('SESSION_UNCERTAIN',):
            ok, account = self.check([{'accountIssue': False}, {'accountIssue': False}], prior=issue)
            self.assertFalse(ok)
            self.assertEqual(account['health_issue'], issue)

    def test_clean_live_check_clears_stale_account_warnings(self):
        for issue in ('ABNORMAL_ACTIVITY', 'COOLDOWN', 'TECHNICAL', 'LOGIN_REQUIRED', 'PROXY_ERROR'):
            with self.subTest(issue=issue):
                ok, account = self.check([{'accountIssue': False}, {'accountIssue': False}], prior=issue)
                self.assertTrue(ok)
                self.assertFalse(account['needs_check'])
                self.assertEqual(account['status'], 'READY')

    def test_explicit_recovery_still_requires_clean_live_check(self):
        ok, account = self.check([{'accountIssue': False}, {'accountIssue': False}],
                                 prior='ABNORMAL_ACTIVITY', acknowledge=True)
        self.assertTrue(ok)
        self.assertFalse(account['needs_check'])

    def test_report_does_not_store_proxy_or_cookie_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            report = BatchReport(folder, {'runtime_engine': 'playwright'}, [
                {'id': 1, 'name': 'test', 'proxy': 'http://user:secret@example',
                 'proxy_password_secret': 'secret', 'cookies': 'private'}])
            report.event('saved', 1, 3, files=['test.png'])
            report.finish([{'id': 3, 'status': 'DONE'}], [{'id': 1, 'batch_completed': 1}])
            data = report.path.read_text(encoding='utf-8')
            self.assertNotIn('secret', data)
            self.assertNotIn('private', data)
            self.assertEqual(json.loads(data)['accounts'][0]['batch_completed'], 1)
            self.assertFalse(report.path.with_suffix('.tmp').exists())

    def test_profile_lock_requires_exact_path_and_browser_process(self):
        source = str(Path(tempfile.gettempdir()) / 'flow-lock-source')
        for name, path, expected in [('chrome.exe', source, 6789),
                                     ('chrome.exe', source+'-other', None),
                                     ('python.exe', source, None)]:
            payload = json.dumps({'Name': name, 'ProcessId': 6789,
                                  'CommandLine': f'browser --user-data-dir="{path}"'})
            with (patch.object(app.os, 'name', 'nt'),
                  patch.object(app.subprocess, 'run', return_value=SimpleNamespace(stdout=payload)),
                  patch.object(app, 'windows_pid_alive', return_value=True)):
                self.assertEqual(app.locked_profile_owner({'profile_dir': source}), expected)


class DirectFlowBrowserTests(unittest.TestCase):
    setUpClass = classmethod(FlowSettingsDomTests.setUpClass.__func__)
    tearDownClass = classmethod(FlowSettingsDomTests.tearDownClass.__func__)
    setUp = FlowSettingsDomTests.setUp
    tearDown = FlowSettingsDomTests.tearDown

    def test_ui_script_parses_with_new_controls(self):
        source = (Path(__file__).resolve().parents[1] / 'static' / 'app.js').read_text(encoding='utf-8')
        self.assertTrue(self.page.evaluate('(source)=>{new Function(source);return true}', source))

    def fixture(self, output=True):
        self.page.set_content('''<style>
          #composer{position:absolute;top:550px;width:700px;height:180px}
          [contenteditable]{height:90px;width:650px;border:1px solid}
          button{width:150px;height:35px}
          flow-prompt-box-settings{position:fixed;top:100px;left:100px;width:400px;height:200px;background:white}
          img{width:512px;height:300px}
          </style><div id="results"></div><div id="composer">
          <div contenteditable="true" role="textbox"></div>
          <button class="settings-trigger-button">Nano Banana 2 Lite 16:9 x1</button>
          <button class="generate-icon-button">Generate</button></div>''')
        self.page.evaluate('''output=>{
          window.clicks=0; window.opens=0;
          document.querySelector('.settings-trigger-button').onclick=()=>{
            opens++;const panel=document.createElement('flow-prompt-box-settings');
            panel.innerHTML='<button role="radio" aria-checked="true">image</button><button role="radio" aria-checked="true">crop_16_9 16:9</button><button role="radio" aria-checked="true">x1</button>';
            document.body.append(panel);
          };
          document.addEventListener('keydown',event=>{if(event.key==='Escape')document.querySelector('flow-prompt-box-settings')?.remove()});
          document.querySelector('.generate-icon-button').onclick=()=>{
            clicks++;document.querySelector('[contenteditable]').textContent='';
            if(output){const card=document.createElement('section');card.dataset.generationId='generation-'+clicks;
              card.innerHTML='<img src="data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="512" height="300"><rect width="512" height="300" fill="red"/></svg>')+'">';
              document.querySelector('#results').append(card);}
          };
        }''', output)

    def run_direct(self, timeout=60, wait_slot=lambda: None):
        clock = [100.0]
        real_wait = self.page.wait_for_timeout

        def wait(ms):
            clock[0] += ms/1000
            real_wait(min(ms, 30) if ms == 1200 else ms)

        with (patch.object(flow_direct, 'time', SimpleNamespace(monotonic=lambda: clock[0])),
              patch.object(self.page, 'wait_for_timeout', side_effect=wait)):
            return flow_direct.run_task(SimpleNamespace(page=self.page), 'A red cat',
                {'model': 'auto', 'aspectRatio': 'auto', 'outputCount': 1}, 1,
                Path(__file__).resolve().parents[1], lambda: None, app.FlowTaskError,
                threading.Lock(), wait_slot, lambda: None, lambda *a, **k: None,
                timeout=timeout)

    def test_direct_flow_clicks_once_binds_and_collects_card(self):
        self.fixture()

        def check_editor_at_start_of_turn():
            self.assertEqual(self.page.locator('[contenteditable]').inner_text(), '')
            self.assertEqual(self.page.evaluate('clicks'), 0)

        candidates = self.run_direct(wait_slot=check_editor_at_start_of_turn)
        self.assertEqual(self.page.evaluate('clicks'), 1)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]['cardId'], 'provider:generation-1')
        self.assertTrue(self.page.locator('[data-generation-id]').get_attribute('data-tool-task-id'))

    def test_direct_timeout_never_clicks_generate_twice(self):
        self.fixture(output=False)
        with self.assertRaises(app.FlowTaskError) as raised:
            self.run_direct(timeout=2)
        self.assertEqual(raised.exception.kind, 'AMBIGUOUS')
        self.assertFalse(raised.exception.retry_safe)
        self.assertEqual(self.page.evaluate('clicks'), 1)

    def test_card_identity_survives_replaced_dom_with_provider_id(self):
        self.fixture()
        self.page.evaluate(flow_direct.dom_source(Path(__file__).resolve().parents[1]))
        self.page.locator('.generate-icon-button').click()
        self.page.wait_for_timeout(100)
        before = flow_direct.snapshot(self.page)
        self.page.evaluate("document.querySelector('[data-generation-id]').outerHTML=document.querySelector('[data-generation-id]').outerHTML")
        after = flow_direct.snapshot(self.page)
        self.assertEqual(before['results'][0]['cardId'], after['results'][0]['cardId'])
