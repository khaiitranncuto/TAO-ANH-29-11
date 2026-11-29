import ctypes
import inspect
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import app


class WindowModeTests(unittest.TestCase):
    def setUp(self):
        app.stop_event.clear()

    def test_claimed_minimize_success_does_not_override_actual_hidden_or_cloaked_window(self):
        account = {'id': 1, 'pid': 999, 'desktop_mode': 'MINIMIZED_TASKBAR'}
        for row in ({'visible': False, 'minimized': True, 'cloaked': 0},
                    {'visible': True, 'minimized': True, 'cloaked': 1},
                    {'visible': True, 'minimized': False, 'cloaked': 0}):
            with (patch.object(app, 'set_browser_window_cloaked'),
                  patch.object(app, 'set_browser_window_hidden'),
                  patch.object(app, 'assign_account_taskbar_group'),
                  patch.object(app, 'minimize_browser_window', return_value=True),
                  patch.object(app, 'browser_window_states', return_value=[row]),
                  patch.object(app.time, 'monotonic', side_effect=[0, 1]),
                  patch.object(app, 'report_flow_event')):
                self.assertFalse(app.ensure_browser_minimized_taskbar(account, timeout=.1))
            self.assertEqual(account['desktop_mode'], 'TASKBAR_UNVERIFIED')
            self.assertFalse(account['window_verified'])

    def test_repaired_taskbar_state_is_verified(self):
        account = {'id': 1, 'pid': 999}
        with (patch.object(app, 'set_browser_window_cloaked') as cloak,
              patch.object(app, 'set_browser_window_hidden') as hide,
              patch.object(app, 'assign_account_taskbar_group'),
              patch.object(app, 'minimize_browser_window'),
              patch.object(app, 'browser_window_states', return_value=[
                  {'visible': True, 'minimized': True, 'cloaked': 0}]),
              patch.object(app, 'report_flow_event')):
            self.assertTrue(app.ensure_browser_minimized_taskbar(account))
        cloak.assert_called_once_with(account, False)
        hide.assert_called_once_with(account, False)
        self.assertTrue(account['window_verified'])

    def test_hidden_failure_never_launches_on_interactive_desktop(self):
        with tempfile.TemporaryDirectory() as profile:
            account = {'id': 777, 'name': 'test', 'profile_dir': profile}
            with (patch.object(app, 'managed_browser_alive', return_value=False),
                  patch.object(app, 'desired_browser_desktop_mode', return_value='HIDDEN_DESKTOP'),
                  patch.object(app, 'browser_launch_args', return_value=['test-browser']),
                  patch.object(app, 'find_chrome', return_value='test-browser'),
                  patch.object(app, 'create_process_on_hidden_desktop', side_effect=OSError('no private desktop')),
                  patch.object(app.subprocess, 'Popen') as popen):
                with self.assertRaises(app.BrowserDisplayError):
                    app._open_browser_locked(account, stagger_launch=False)
            popen.assert_not_called()

    def test_window_failure_is_not_swallowed_by_reconnect_path(self):
        account = {'id': 777, 'name': 'test', 'desktop_mode': 'MINIMIZED_TASKBAR'}
        with (patch.object(app, 'managed_browser_alive', return_value=True),
              patch.object(app, 'desired_browser_desktop_mode', return_value='MINIMIZED_TASKBAR'),
              patch.object(app, 'targets', return_value=[{'type': 'page', 'url': app.FLOW_URL}]),
              patch.object(app, 'keep_one_flow_tab'), patch.object(app, 'refresh_account'),
              patch.object(app, 'enforce_browser_display_mode', side_effect=app.BrowserDisplayError('taskbar failed')),
              patch.object(app, 'reconnect_generation_browser') as reconnect):
            with self.assertRaises(app.BrowserDisplayError):
                app._open_browser_locked(account)
        reconnect.assert_not_called()

    def test_open_does_not_move_active_hidden_account_to_taskbar(self):
        account = {'id': 777, 'name': 'test', 'desktop_mode': 'HIDDEN_DESKTOP'}
        with (patch.object(app, 'find_account', return_value=account),
              patch.object(app, 'batch_active_accounts', {777}),
              patch.object(app, 'open_browser') as opener):
            response = app.app.test_client().post('/api/accounts/777/open', json={})
        self.assertEqual(response.status_code, 409)
        opener.assert_not_called()


WINDOW_SOURCE = r'''
import ctypes
from ctypes import wintypes as w
u=ctypes.WinDLL('user32'); k=ctypes.WinDLL('kernel32')
PROC=ctypes.WINFUNCTYPE(ctypes.c_ssize_t,w.HWND,w.UINT,w.WPARAM,w.LPARAM)
u.DefWindowProcW.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM];u.DefWindowProcW.restype=ctypes.c_ssize_t
@PROC
def proc(h,m,a,b):
    if m==2:u.PostQuitMessage(0);return 0
    return u.DefWindowProcW(h,m,a,b)
class WC(ctypes.Structure):
    _fields_=[('style',w.UINT),('proc',PROC),('cls',ctypes.c_int),('win',ctypes.c_int),('inst',w.HINSTANCE),('icon',w.HICON),('cursor',w.HANDLE),('brush',w.HANDLE),('menu',w.LPCWSTR),('name',w.LPCWSTR)]
k.GetModuleHandleW.restype=w.HMODULE
instance=k.GetModuleHandleW(None)
wc=WC();wc.proc=proc;wc.inst=instance;wc.name='Chrome_WidgetWin_1'
u.RegisterClassW(ctypes.byref(wc))
u.CreateWindowExW.argtypes=[w.DWORD,w.LPCWSTR,w.LPCWSTR,w.DWORD,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.HWND,w.HMENU,w.HINSTANCE,ctypes.c_void_p]
u.CreateWindowExW.restype=w.HWND
hwnd=u.CreateWindowExW(0,wc.name,'Flow window-mode verification',0x00CF0000,80,80,640,480,None,None,instance,None)
if not hwnd:raise ctypes.WinError()
msg=w.MSG()
while u.GetMessageW(ctypes.byref(msg),None,0,0)>0:
    u.TranslateMessage(ctypes.byref(msg));u.DispatchMessageW(ctypes.byref(msg))
'''


@unittest.skipUnless(os.name == 'nt', 'Requires real Windows windows')
class NativeFiveWindowTests(unittest.TestCase):
    def test_five_independent_hidden_windows_are_recovered_to_taskbar(self):
        processes = []
        try:
            for index in range(5):
                process = subprocess.Popen([sys.executable, '-c', WINDOW_SOURCE],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                processes.append(process)
                account = {'id': 90000+index, 'pid': process.pid}
                deadline = time.monotonic()+8
                while not app.browser_window_states(account):
                    if process.poll() is not None or time.monotonic() >= deadline:
                        self.fail('Native test window did not start')
                    time.sleep(.05)
                # Reproduce both SW_HIDE and the leftover DWM cloak.
                app.set_browser_window_cloaked(account, True)
                self.assertTrue(app.ensure_browser_minimized_taskbar(account))
                rows = app.browser_window_states(account)
                self.assertTrue(app.taskbar_state_verified(rows), rows)
            self.assertEqual(len(processes), 5)
            self.assertTrue(all(process.poll() is None for process in processes))
        finally:
            # Only processes created by this test are terminated.
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=5)
