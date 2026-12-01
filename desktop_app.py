"""Desktop window and lifecycle for the packaged TOOL V1 RING server."""

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import socket
import sys
import threading
import time
from urllib.request import Request, build_opener, ProxyHandler

TITLE = "TOOL V1 RING"
PORT = int(os.environ.get("TOOL_DESKTOP_PORT", "5050"))
BASE = f"http://127.0.0.1:{PORT}"
opener = build_opener(ProxyHandler({}))


def request(path, payload=None, *, timeout=3):
    data = json.dumps(payload).encode() if payload is not None else None
    with opener.open(Request(BASE + path, data=data,
                             headers={"Content-Type": "application/json"}), timeout=timeout) as response:
        return json.load(response)


def contain_desktop_process_tree(kernel):
    """Keep a non-inheritable kill-on-close job open until the launcher exits."""
    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t), ("active_processes", wintypes.DWORD),
            ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
            ("scheduling_class", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
            ("memory_limits", ctypes.c_size_t * 4),
        ]

    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job)
        raise error


def start_ollama_if_needed(log_dir):
    """Reuse an existing Ollama service or start a child owned by this launcher."""
    try:
        with opener.open("http://127.0.0.1:11434/api/tags", timeout=2):
            return
    except OSError:
        pass
    executable = shutil.which("ollama") or log_dir.parent / "Programs" / "Ollama" / "ollama.exe"
    if Path(executable).is_file():
        with (log_dir / "desktop-server.log").open("ab") as output:
            subprocess.Popen([str(executable), "serve"], stdout=output, stderr=output,
                             stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
                             env={**os.environ, "OLLAMA_NUM_PARALLEL": "4"})


def main():
    global BASE, PORT
    import webview
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Khai.ToolV1Ring.Desktop")

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    mutex = kernel.CreateMutexW(None, False, "Local\\ToolV1RingDesktop")
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:
        user = ctypes.windll.user32
        user.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user.FindWindowW.restype = wintypes.HWND
        user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user.SetForegroundWindow.argtypes = [wintypes.HWND]
        handle = user.FindWindowW(None, TITLE)
        if handle:
            user.ShowWindow(handle, 9)
            user.SetForegroundWindow(handle)
        kernel.CloseHandle(mutex)
        return 0

    process = None
    try:
        contain_desktop_process_tree(kernel)
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", PORT))
            except OSError:
                probe.bind(("127.0.0.1", 0))
                PORT = probe.getsockname()[1]
                BASE = f"http://127.0.0.1:{PORT}"
        directory = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
        backend = directory / "TOOL-V1-RING-Server.exe"
        command = [str(backend)] if getattr(sys, "frozen", False) else [sys.executable, str(directory / "tool_exe.py")]
        command.extend(["--port", str(PORT)])
        environment = os.environ.copy()
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        log_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FlowLinkTest_v09"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "desktop-server.log").open("ab") as output:
            process = subprocess.Popen(command, cwd=directory, env=environment,
                                       stdout=output, stderr=output, stdin=subprocess.DEVNULL,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
        deadline = time.monotonic() + 90
        while True:
            if process.poll() is not None:
                raise RuntimeError("Server chưa mở được. Hãy đóng phiên tool đang chạy rồi thử lại. Chi tiết nằm trong desktop-server.log.")
            try:
                identity = request("/api/system/identity")
                if identity.get("pid") == process.pid:
                    break
            except (OSError, ValueError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("Chưa kết nối được server sau 90 giây.")
            time.sleep(.2)

        preparation_file = log_dir / "preparation.json"
        try:
            prepared = json.loads(preparation_file.read_text(encoding="utf-8")).get("done") is True
        except (OSError, ValueError):
            prepared = False
        preparation = None
        class Preparation:
            def status(self):
                try:
                    return json.loads(preparation_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return {"message": "Đang chuẩn bị…"}

            def retry(self):
                nonlocal preparation
                if preparation is not None and preparation.poll() is None:
                    return
                preparation_file.unlink(missing_ok=True)
                with (log_dir / "preparation.log").open("ab") as output:
                    preparation = subprocess.Popen(
                        command + ["--prepare-all"], cwd=directory, env=environment,
                        stdout=output, stderr=output, creationflags=subprocess.CREATE_NO_WINDOW)

            def open_tool(self):
                if self.status().get("done"):
                    window.load_url(BASE)

        if prepared:
            start_ollama_if_needed(log_dir)
            initial_page = {"url": BASE}
        else:
            preparation_html = """<!doctype html><html lang="vi"><meta charset="utf-8">
            <style>body{margin:0;background:#0c1220;color:#eef2ff;font:16px Segoe UI;
            display:grid;place-items:center;min-height:100vh}main{max-width:600px;padding:32px}
            p{color:#b8c4df;line-height:1.6}button{background:#6545ce;color:white;border:0;
            border-radius:8px;padding:12px 20px;cursor:pointer}#message{overflow-wrap:anywhere}
            </style><main><h1>Chuẩn bị TOOL V1 RING</h1>
            <p>Ứng dụng sẽ tải và kiểm tra model giọng đọc, xóa logo và AI local.
            Cần kết nối mạng và dung lượng trống. Quá trình có thể mất nhiều thời gian.</p>
            <p id="message">Đang kiểm tra…</p><button id="retry" hidden>Thử lại</button></main>
            <script>addEventListener('pywebviewready',async()=>{
            const api=pywebview.api;
            const retry=document.querySelector('#retry');
            retry.onclick=()=>{retry.hidden=true;api.retry()};
            await api.retry();
            async function poll(){try{const s=await api.status();
            document.querySelector('#message').textContent=s.message;
            retry.hidden=!s.error;if(s.done){await api.open_tool();return}
            }catch(e){}setTimeout(poll,1500)}poll()});</script></html>"""
            initial_page = {"html": preparation_html, "js_api": Preparation()}

        window = webview.create_window(TITLE, width=1440, height=920, min_size=(760, 560),
                                       background_color="#080d17", **initial_page)

        def closing():
            try:
                state = request("/api/state")
                audio = request("/api/audio/state")
                voice = request("/api/voice/state")
                busy = (state.get("scheduler", {}).get("running") or audio.get("running")
                        or state.get("project", {}).get("video_running")
                        or state.get("prompt_progress", {}).get("active")
                        or voice.get("automatic_running") or voice.get("manual_running"))
                if busy and not window.create_confirmation_dialog(
                        "Đóng TOOL V1 RING", "Tool đang xử lý. Bạn có muốn dừng và đóng ứng dụng?"):
                    return False
            except (OSError, ValueError):
                pass
            return True

        window.events.closing += closing
        webview.start(gui="edgechromium", private_mode=False,
                      icon=str(directory / "app.ico"),
                      storage_path=str(log_dir / "desktop-webview"))
        if preparation is not None and preparation.poll() is None:
            preparation.terminate()
        return 0
    finally:
        if process is not None and process.poll() is None:
            try:
                request("/api/system/shutdown", {}, timeout=15)
            except (OSError, ValueError):
                pass
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
        kernel.CloseHandle(mutex)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        ctypes.windll.user32.MessageBoxW(None, str(error), TITLE, 0x10)
        raise
