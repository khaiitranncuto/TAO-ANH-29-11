from __future__ import annotations

import base64
import atexit
import ctypes
import filecmp
import hashlib
import json
import math
import os
import queue
import random
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from urllib.parse import quote, unquote, urlparse
from dataclasses import asdict, dataclass
from ctypes import wintypes
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from flask import Flask, has_request_context, jsonify, render_template, request, send_from_directory
from logo_cleanup import FLOW_LOGO_RATIOS, FLOW_LOGO_REGIONS, clean_image_bytes, valid_region
from audio_workflow import AudioWorkflow, read_voice_text
from voice_synthesis import voice_catalog
from runtime_reports import BatchReport
import flow_direct
from scene_classifier import SCENE_TYPES, classify_scene, iter_scene_type_batches
from local_style import DEFAULT_PROMPT_THREADS, MAX_PROMPT_THREADS, CAMERA_ANGLES, compose_local_prompts, normalize_local_style, prompt_character_references



APP_NAME = "TOOL V1 RING"
FLOW_URL = "https://labs.google/fx/vi/tools/flow"
FLOW_FALLBACK_URL = "https://labs.google/fx/tools/flow"
APP_RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
FLOW_EXTENSION_DIR = APP_RESOURCE_DIR / "flow_extension"
FLOW_EXTENSION_VERSION = "1.5.1"
DATA_DIR = Path(os.getenv("LOCALAPPDATA", Path.home())) / "FlowLinkTest_v09"
CONFIG_PATH = DATA_DIR / "accounts.json"
RESULT_DIR = DATA_DIR / "results"
AUDIO_RESULT_DIR = DATA_DIR / "audio_results"
LOG_PATH = DATA_DIR / "flowlink-python.log"
DIAGNOSTIC_DIR = DATA_DIR / "diagnostics"
CHARACTER_REFERENCE_DIR = DATA_DIR / "character-references"
WATCHDOG_OWNER_PATH = DATA_DIR / "watchdog-owner.json"
PROJECT_AUDIO_DIR = "01_AUDIO"
PROJECT_IMAGE_DIR = "02_IMAGE"
PROJECT_MANIFEST = "prompts.json"
PROJECT_OUTPUT_DIR = Path.home() / "Downloads" / "TOOL V1 RING"
STYLE_BRIDGE_INSTRUCTION = (
    "IMAGE CONTENT INSTRUCTION:\n"
    "Create one image that illustrates the exact meaning, event, action, subjects, objects, "
    "setting, and relationships described in the AUDIO CONTENT above. Treat the AUDIO CONTENT "
    "as the only source of truth for what must appear in the image. Do not replace, omit, or "
    "invent the main subject or action. If the narration is abstract, visualize it using the "
    "clearest concrete scene or symbolic objects that preserve its original meaning. The VISUAL "
    "STYLE section below controls only the visual appearance, composition, colors, lighting, and "
    "rendering technique; it must not change the meaning or introduce unrelated content. Do not "
    "render these instructions or the audio narration as visible text in the image."
)
BROWSER_WINDOW_LEFT = 80
BROWSER_WINDOW_TOP = 80
BROWSER_WINDOW_WIDTH = 1280
BROWSER_WINDOW_HEIGHT = 900
DEFAULT_ACTIVE_THREADS = 5
MAX_ACTIVE_THREADS = 10
MIN_FLOW_SUBMIT_GAP_SECONDS = 5.0
MAX_FLOW_SUBMIT_GAP_SECONDS = 180.0
FLOW_SUBMIT_JITTER_SECONDS = 3.0
FLOW_ACCOUNT_SUCCESS_REST_SECONDS = 3.0
BROWSER_LAUNCH_GAP_SECONDS = 5.0
HIDDEN_DESKTOP_NAME = "SuperImageFlowWorker"
BROWSER_RUN_MODES = {"hidden_desktop", "minimized_taskbar"}

app = Flask(__name__)
lock = threading.RLock()
stop_event = threading.Event()
logs: list[str] = []
show_terminal_progress = False
jobs: list[dict[str, Any]] = []
prompt_progress = {"active": False, "completed": 0, "total": 0}
runtime_processes: dict[int, Any] = {}
watchdog_pid = 0
watchdog_token = ""
account_browser_locks: dict[int, threading.RLock] = {}
browser_launch_lock = threading.Lock()
project_prepare_semaphore = threading.Semaphore(4)
project_startup = threading.local()
deferred_profile_cleanup: dict[int, queue.Queue] = {}
ui_tabs: set[str] = set()
ui_close_timer: threading.Timer | None = None
ui_cleanup_active = False
ui_shutdown_server = None
UI_CLOSE_GRACE_SECONDS = 3
PROJECT_STARTUP_SECONDS = 60.0


def startup_time_left(limit: float) -> float:
    deadline = getattr(project_startup, "deadline", None)
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Hết thời gian mở trình duyệt và chuẩn bị tab Flow")
    return min(limit, remaining)
last_browser_launch_at = 0.0
batch_active_accounts: set[int] = set()
batch_available_accounts: set[int] = set()
batch_account_pool: queue.Queue | None = None
ACCOUNT_ROTATION_COOLDOWN_SECONDS = 60
PROFILE_CLEANUP_RETRY_SECONDS = 5
PROFILE_CLEANUP_TIMEOUT_SECONDS = 120
MAX_BATCH_TECHNICAL_FAILURES = 2
batch_timing: dict[str, float] = {"started_at": 0.0, "finished_at": 0.0}
generate_dispatch_lock = threading.Lock()
last_global_dispatch_at = 0.0
result_dedup_lock = threading.RLock()
result_dedup_states: dict[str, dict[str, Any]] = {}
flow_task_reports: dict[str, dict[str, Any]] = {}
batch_report: BatchReport | None = None
hidden_desktop_lock = threading.Lock()
hidden_desktop_handle = 0
audio_lock = threading.RLock()
audio_revision_lock = threading.Lock()
audio_stop_event = threading.Event()
audio_state: dict[str, Any] = {
    "running": False,
    "status": "Chờ tách audio",
    "progress": 0,
    "total": 0,
    "results": [],
    "output_dir": "",
    "project_root": "",
    "warning": "",
}
automatic_audio_state: dict[str, Any] = {}
project_state: dict[str, Any] = {
    "loaded": False,
    "name": "",
    "root": "",
    "manifest": "",
    "video_status": "Chưa xuất video",
    "video_running": False,
    "video_progress": 0,
    "video_file": "",
    "contents": [],
}


@dataclass
class Account:
    id: int
    name: str
    profile_dir: str
    port: int
    label: str = ""
    email: str = ""
    proxy: str = ""
    proxy_username: str = ""
    proxy_password_secret: str = ""
    status: str = "READY"
    detail: str = "Chưa mở Chrome"
    browser_key: str = "chrome"
    browser_exe: str = ""
    control_engine: str = "PLAYWRIGHT"
    pid: int = 0
    bridge_port: int = 0
    helper_profile_dir: str = ""
    helper_port: int = 0
    helper_pid: int = 0
    main_target_id: str = ""
    runtime_state: str = "STANDBY"
    cooldown_until: float = 0.0
    failure_count: int = 0
    batch_failure_rounds: int = 0
    success_count: int = 0
    desktop_mode: str = "CLOSED"
    batch_completed: int = 0
    batch_failed: int = 0
    batch_startup_failed: int = 0
    batch_attempted: bool = False
    needs_check: bool = False
    health_issue: str = ""
    disabled: bool = False
    priority: bool = False
    last_diagnostic: str = ""
    window_verified: bool = False


class FlowTaskError(RuntimeError):
    """A classified Flow failure used by the account scheduler."""

    def __init__(
        self, message: str, kind: str = "PROMPT", submitted: bool = False,
        retry_safe: bool | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        self.submitted = submitted
        self.retry_safe = (
            kind not in {"ABNORMAL_ACTIVITY", "EXTENSION_REQUIRED"}
            if retry_safe is None else bool(retry_safe)
        )


class BrowserDisplayError(FlowTaskError):
    def __init__(self, message: str):
        super().__init__(message, "TECHNICAL", False, retry_safe=True)


def raise_if_batch_stopped(submitted: bool = False) -> None:
    """Cancel only batch workers; a stale event must not block manual account actions."""
    if stop_event.is_set() and threading.current_thread().name.startswith("flow-slot-"):
        raise FlowTaskError("Đã dừng theo yêu cầu người dùng", "STOPPED", submitted)


class WindowsProcessHandle:
    """Small Popen-compatible wrapper for a process created on another desktop."""

    def __init__(self, pid: int, handle: int, job_handle: int = 0):
        self.pid = int(pid)
        self._handle = int(handle)
        self._job_handle = job_handle
        self.desktop_mode = "HIDDEN_DESKTOP"

    def poll(self) -> int | None:
        if not self._handle:
            return 0
        handle = wintypes.HANDLE(self._handle)
        if ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == 0x00000102:
            return None
        code = wintypes.DWORD()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return int(code.value)

    @property
    def returncode(self) -> int | None:
        return self.poll()

    def wait(self, timeout: float | None = None) -> int:
        milliseconds = 0xFFFFFFFF if timeout is None else max(0, int(timeout * 1000))
        result = ctypes.windll.kernel32.WaitForSingleObject(wintypes.HANDLE(self._handle), milliseconds)
        if result == 0x00000102:
            raise subprocess.TimeoutExpired(str(self.pid), timeout)
        return int(self.poll() or 0)

    def terminate(self) -> None:
        if not self.terminate_tree() and self._handle:
            ctypes.windll.kernel32.TerminateProcess(wintypes.HANDLE(self._handle), 1)

    def terminate_tree(self) -> bool:
        return bool(self._job_handle and ctypes.windll.kernel32.TerminateJobObject(
            wintypes.HANDLE(self._job_handle), 1
        ))

    kill = terminate

    def close(self) -> None:
        if self._job_handle:
            self.terminate_tree()
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(self._job_handle))
            self._job_handle = 0
        if self._handle:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(self._handle))
            self._handle = 0

    def __del__(self):
        self.close()


def windows_pid_alive(pid: int) -> bool:
    """Check a Windows PID without a slow WMI/CIM round trip."""
    if os.name != "nt" or int(pid or 0) <= 0:
        return False
    kernel32 = ctypes.windll.kernel32
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    handle = open_process(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def clear_stale_browser_pid(account: dict[str, Any]) -> None:
    """Forget dead transient state while preserving the account/profile data."""
    process = runtime_processes.pop(int(account["id"]), None)
    if isinstance(process, WindowsProcessHandle):
        process.close()
    account["pid"] = 0
    account["main_target_id"] = ""
    account["desktop_mode"] = "CLOSED"


def add_log(message: str) -> None:
    line = f"{time.strftime('%H:%M:%S')}  {message}"
    with lock:
        logs.append(line)
        del logs[:-500]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    if show_terminal_progress:
        print(line, flush=True)


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {"accounts": [], "global_generate_calibration": {}, "scheduler": {}}
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        add_log(f"Không đọc được cấu hình: {exc}")
        return {"accounts": [], "global_generate_calibration": {}, "scheduler": {}}


def parse_submit_gap(value: Any) -> tuple[float, float, str]:
    """Parse a base delay with jitter or an explicit 5–180 second range."""
    raw = str(value if value is not None else "5").strip().replace(",", ".")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:-\s*(\d+(?:\.\d+)?))?", raw)
    if not match:
        raise ValueError("Giãn cách phải là một số (ví dụ 5) hoặc một khoảng (ví dụ 5-8)")
    low = float(match.group(1))
    high = float(match.group(2)) if match.group(2) is not None else low
    low, high = sorted((low, high))
    if low < MIN_FLOW_SUBMIT_GAP_SECONDS or high > MAX_FLOW_SUBMIT_GAP_SECONDS:
        raise ValueError("Giãn cách Generate phải nằm trong khoảng 5-180 giây")
    fmt = lambda number: f"{number:g}"
    if match.group(2) is None:
        return low, min(low + FLOW_SUBMIT_JITTER_SECONDS, MAX_FLOW_SUBMIT_GAP_SECONDS), fmt(low)
    normalized = f"{fmt(low)}-{fmt(high)}"
    return low, high, normalized


SUPPORTED_PROXY_SCHEMES = {"http", "https", "socks4", "socks5"}


def normalize_proxy(value: Any) -> str:
    """Normalize the proxy formats commonly supplied by proxy vendors."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if any(char.isspace() for char in raw):
        raise ValueError("Proxy không được chứa khoảng trắng")

    # Also accept the popular host:port:user:password notation.
    legacy = re.fullmatch(r"([^:/]+):(\d+):([^:]+):(.+)", raw)
    if legacy and "://" not in raw:
        host, port, username, password = legacy.groups()
        raw = f"http://{quote(username, safe='')}:{quote(password, safe='')}@{host}:{port}"
    elif "://" not in raw:
        raw = f"http://{raw}"

    parsed = urlparse(raw)
    scheme = parsed.scheme.casefold()
    if scheme not in SUPPORTED_PROXY_SCHEMES:
        raise ValueError("Proxy chỉ hỗ trợ http, https, socks4 hoặc socks5")
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        raise ValueError("Proxy chỉ được chứa host, port và thông tin đăng nhập")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Port proxy không hợp lệ") from exc
    if not parsed.hostname or not port or port < 1 or port > 65535:
        raise ValueError("Proxy phải có dạng host:port hoặc scheme://user:pass@host:port")
    return raw


def proxy_runtime_config(value: Any) -> tuple[str, str, str]:
    """Return Chromium proxy server plus optional authentication credentials."""
    normalized = normalize_proxy(value)
    if not normalized:
        return "", "", ""
    parsed = urlparse(normalized)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    server = f"{parsed.scheme.casefold()}://{host}:{parsed.port}"
    return server, unquote(parsed.username or ""), unquote(parsed.password or "")


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def protect_local_secret(value: Any) -> str:
    """Protect a credential for the current Windows user using DPAPI."""
    plain = str(value or "")
    if not plain:
        return ""
    if os.name != "nt":
        raise RuntimeError("Lưu mật khẩu proxy chỉ được hỗ trợ trên Windows")
    raw = plain.encode("utf-8")
    buffer = ctypes.create_string_buffer(raw)
    source = _DataBlob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    protected = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    if not crypt32.CryptProtectData(
        ctypes.byref(source), "Flow account proxy", None, None, None, 0x1, ctypes.byref(protected)
    ):
        raise ctypes.WinError()
    try:
        encrypted = ctypes.string_at(protected.pbData, protected.cbData)
        return "dpapi:" + base64.b64encode(encrypted).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(protected.pbData)


def unprotect_local_secret(value: Any) -> str:
    """Decrypt a DPAPI value without ever returning it through the public API."""
    encoded = str(value or "")
    if not encoded:
        return ""
    if not encoded.startswith("dpapi:") or os.name != "nt":
        raise ValueError("Mật khẩu proxy đã lưu không đúng định dạng bảo mật")
    raw = base64.b64decode(encoded[6:], validate=True)
    buffer = ctypes.create_string_buffer(raw)
    source = _DataBlob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    plain = _DataBlob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(plain)
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(plain.pbData, plain.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(plain.pbData)


def account_proxy_runtime_config(account: dict[str, Any]) -> tuple[str, str, str]:
    """Return one account's proxy endpoint and locally protected credentials."""
    server, legacy_username, legacy_password = proxy_runtime_config(account.get("proxy", ""))
    username = str(account.get("proxy_username", "") or legacy_username).strip()
    secret = str(account.get("proxy_password_secret", ""))
    password = unprotect_local_secret(secret) if secret else legacy_password
    return server, username, password


def parse_account_proxy_payload(
    payload: dict[str, Any], existing: dict[str, Any] | None = None
) -> tuple[str, str, str]:
    """Normalize account proxy fields while preserving an unchanged saved password."""
    existing = existing or {}
    raw_proxy = payload.get("proxy", existing.get("proxy", ""))
    server, embedded_username, embedded_password = proxy_runtime_config(raw_proxy)
    if not server:
        return "", "", ""
    username = str(payload.get("proxy_username", embedded_username or existing.get("proxy_username", ""))).strip()
    supplied_password = str(payload.get("proxy_password", ""))
    existing_username = str(existing.get("proxy_username", "")).strip()
    existing_secret = str(existing.get("proxy_password_secret", ""))
    if embedded_password:
        password = embedded_password
    elif supplied_password:
        password = supplied_password
    elif username and username == existing_username and existing_secret:
        return server, username, existing_secret
    else:
        password = ""
    if password and not username:
        raise ValueError("Hãy nhập username proxy khi có password")
    if username and not password:
        raise ValueError("Hãy nhập password proxy trong lần lưu đầu tiên")
    return server, username, protect_local_secret(password) if password else ""


def proxy_display(value: Any) -> str:
    """Create a safe proxy label for the table without exposing credentials."""
    try:
        normalized = normalize_proxy(value)
        if not normalized:
            return "Không dùng"
        parsed = urlparse(normalized)
        return f"{parsed.scheme.casefold()}://{parsed.hostname}:{parsed.port}"
    except ValueError:
        return "Cấu hình lỗi"


config = load_config()
config.setdefault("scheduler", {})
config.setdefault("styles", [])
config.setdefault("selected_style_id", 0)
MAX_LOGO_CLEANUP_THREADS = 5
if type(config["scheduler"].get("prompt_threads")) is not int or not (
    1 <= config["scheduler"]["prompt_threads"] <= MAX_PROMPT_THREADS
):
    config["scheduler"]["prompt_threads"] = DEFAULT_PROMPT_THREADS
if type(config["scheduler"].get("logo_cleanup_threads")) is not int or not (
    1 <= config["scheduler"]["logo_cleanup_threads"] <= MAX_LOGO_CLEANUP_THREADS
):
    config["scheduler"]["logo_cleanup_threads"] = 1
config["scheduler"].setdefault("active_threads", DEFAULT_ACTIVE_THREADS)
try:
    config["scheduler"]["active_threads"] = max(
        1, min(MAX_ACTIVE_THREADS, int(config["scheduler"]["active_threads"]))
    )
except (TypeError, ValueError):
    config["scheduler"]["active_threads"] = DEFAULT_ACTIVE_THREADS
config["scheduler"].setdefault("flow_model", "auto")
config["scheduler"].setdefault("aspect_ratio", "auto")
config["scheduler"].setdefault("images_per_prompt", 1)
try:
    config["scheduler"]["images_per_prompt"] = max(1, min(4, int(config["scheduler"]["images_per_prompt"])))
except (TypeError, ValueError):
    config["scheduler"]["images_per_prompt"] = 1
config["scheduler"]["runtime_engine"] = "playwright"
config["scheduler"].pop("extension_engine_migrated", None)
config["scheduler"].setdefault("allow_locked_profile_clone", True)
config["scheduler"].setdefault("browser_run_mode", "hidden_desktop")
if config["scheduler"]["browser_run_mode"] not in BROWSER_RUN_MODES:
    config["scheduler"]["browser_run_mode"] = "hidden_desktop"
_legacy_submit_gap = config["scheduler"].get("submit_gap", config["scheduler"].get("submit_gap_seconds", 5.0))
try:
    _, _, _normalized_submit_gap = parse_submit_gap(_legacy_submit_gap)
except ValueError:
    _normalized_submit_gap = "5"
config["scheduler"]["submit_gap"] = _normalized_submit_gap
config["scheduler"].pop("submit_gap_seconds", None)
config["scheduler"].pop("replacement_delay_seconds", None)
# READY means the account is linked and may receive work even while Chrome is closed.
# Migrate temporary runtime states written by earlier Python builds.
for _account in config.get("accounts", []):
    _browser_exe = str(_account.get("browser_exe", "")).casefold()
    if "coccoc" in _browser_exe:
        _account["browser_key"] = "coccoc"
    elif "msedge" in _browser_exe:
        _account["browser_key"] = "edge"
    elif "brave" in _browser_exe:
        _account["browser_key"] = "brave"
    else:
        _account.setdefault("browser_key", "chrome")
    _account.pop("secondary_name", None)
    _account.pop("secondary_url", None)
    _account.pop("secondary_sessions", None)
    _account.setdefault("priority", False)
    if _account.get("control_engine") == "FLOW_EXTENSION_PIPELINE":
        _account["control_engine"] = "PLAYWRIGHT_DIRECT"
        if "FLOW EXTENSION" in str(_account.get("detail", "")).upper():
            _account["detail"] = "Đã liên kết — điều khiển Flow bằng Playwright"
    _account.setdefault("control_engine", "PLAYWRIGHT")
    _saved_pid = int(_account.get("pid", 0) or 0)
    _pid_alive = False
    if os.name == "nt" and _saved_pid > 0:
        _saved_handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, _saved_pid)
        if _saved_handle:
            _pid_alive = ctypes.windll.kernel32.WaitForSingleObject(_saved_handle, 0) == 0x00000102
            ctypes.windll.kernel32.CloseHandle(_saved_handle)
    if _pid_alive:
        _account.setdefault("desktop_mode", "DWM_FALLBACK")
    else:
        _account["pid"] = 0
        _account["desktop_mode"] = "CLOSED"
    # Runtime clones never survive an application restart. The permanent
    # profile remains the source of truth for the Google login session.
    _account["helper_profile_dir"] = ""
    _account["helper_port"] = 0
    _account["helper_pid"] = 0
    _legacy_name = str(_account.get("name", "")).strip()
    _legacy_is_email = bool(re.fullmatch(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", _legacy_name, re.I))
    _account.setdefault("email", _legacy_name.lower() if _legacy_is_email else "")
    _account.setdefault("label", "" if _account.get("email") else _legacy_name)
    try:
        _proxy_server, _proxy_user, _proxy_password = proxy_runtime_config(_account.get("proxy", ""))
        _account["proxy"] = _proxy_server
        _account.setdefault("proxy_username", _proxy_user)
        if not _account.get("proxy_password_secret") and _proxy_password:
            _account["proxy_password_secret"] = protect_local_secret(_proxy_password)
        else:
            _account.setdefault("proxy_password_secret", "")
    except (ValueError, OSError):
        _account["proxy"] = ""
        _account["proxy_username"] = ""
        _account["proxy_password_secret"] = ""
    # Per-batch counters are runtime information. Never restore numbers from a
    # previous app session, otherwise a fresh launch misleadingly shows old
    # successes and failures.
    _account["batch_completed"] = 0
    _account["batch_failed"] = 0
    _account["batch_startup_failed"] = 0
    _account["batch_attempted"] = False
    _account.setdefault("needs_check", False)
    _account.setdefault("health_issue", "")
    if str(_account["health_issue"]).upper() in {"EXTENSION_REQUIRED", "EXTENSION_OUTDATED"}:
        _account.update(
            needs_check=False, health_issue="",
            detail="Dùng Playwright trực tiếp — phiên Flow sẽ được kiểm tra khi chạy",
        )
    if (
        str(_account["health_issue"]).upper() == "ABNORMAL_ACTIVITY"
        or (
            str(_account["health_issue"]).upper() in {"", "EXISTING_ACCOUNT_ERROR"}
            and "flow_abnormal_activity" in str(_account.get("detail", "")).casefold()
        )
    ):
        _account.update(
            needs_check=False, health_issue="", status="READY",
            detail="Sẵn sàng nhận prompt; đã bỏ cờ kiểm tra do cảnh báo Flow cũ",
        )
    # PROFILE_STUCK is only a cleanup failure. A browser that stayed open is
    # not evidence that Flow, login or the extension is unhealthy.
    if str(_account.get("health_issue", "")).upper() == "PROFILE_STUCK" or (not _pid_alive and (
        "profile cũ chưa đóng" in str(_account.get("detail", "")).casefold()
        or "không đóng được profile sau khi kiểm tra" in str(_account.get("detail", "")).casefold()
    )):
        _account["needs_check"] = False
        _account["health_issue"] = ""
        _account["status"] = "READY"
        _account["detail"] = (
            "Đã liên kết — sẽ dọn trình duyệt cũ khi mở phiên tạo ảnh mới"
            if _pid_alive else
            "Đã liên kết — profile cũ đã tắt, sẵn sàng nhận nhiệm vụ"
        )
    _account["runtime_state"] = "STOPPED" if _account.get("disabled") else "STANDBY"
    _detail = str(_account.get("detail", "")).lower()
    if any(token in _detail for token in (
        "cần xác minh", "chưa đăng nhập",
        "profile cũ chưa đóng",
    )):
        _account["needs_check"] = True
        if not _account.get("health_issue"):
            _account["health_issue"] = "EXISTING_ACCOUNT_ERROR"
    if _account.get("status") == "OFFLINE" or (
        _account.get("status") == "VERIFY"
        and any(token in _detail for token in ("connection refused", "winerror 10061", "chrome chưa kết nối"))
    ):
        _account["status"] = "READY"
        _account["detail"] = "Đã liên kết — sẵn sàng nhận nhiệm vụ"
    elif _account.get("status") == "HUMAN_REQUIRED":
        _account["status"] = "LOGIN" if "login_required" in _detail or "đăng nhập" in _detail else "VERIFY"


def save_config() -> None:
    with lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CONFIG_PATH.parent,
                                         suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            try:
                json.dump(config, file, ensure_ascii=False, indent=2)
                file.close()
                temporary.replace(CONFIG_PATH)
            finally:
                temporary.unlink(missing_ok=True)


def compose_flow_prompt(
    content: str, style_content: str = "", scene_type: str | None = None, *,
    previous_narration: str = "", next_narration: str = "",
) -> str:
    """Separate scene meaning from style rules so Flow does not mix their roles."""
    content = str(content or "").strip()
    style_content = str(style_content or "").strip()
    if not style_content:
        return content
    if scene_type is None:
        scene_type = classify_scene(content)
    if scene_type not in SCENE_TYPES:
        raise ValueError("Loại cảnh không hợp lệ")
    sections = [f"AUDIO CONTENT:\nScene type: {scene_type}\nCurrent narration sentence: {content}"]
    if previous_narration or next_narration:
        context = ["ADJACENT NARRATION CONTEXT:"]
        if previous_narration:
            context.append(f"Previous sentence: {previous_narration}")
        if next_narration:
            context.append(f"Next sentence: {next_narration}")
        context.append("Use this context only to clarify the current narration sentence.")
        sections.append("\n".join(context))
    sections.extend((STYLE_BRIDGE_INSTRUCTION, f"VISUAL STYLE:\n{style_content}"))
    return "\n\n".join(sections)


def public_account(item: dict[str, Any]) -> dict[str, Any]:
    keys = list(Account.__dataclass_fields__.keys())
    required_defaults = {"id": 0, "name": "", "profile_dir": "", "port": 0}
    data = {
        key: item.get(key, required_defaults.get(key, Account.__dataclass_fields__[key].default))
        for key in keys
    }
    data.pop("proxy_password_secret", None)
    data["proxy_password_saved"] = bool(item.get("proxy_password_secret"))
    data["proxy_display"] = proxy_display(item.get("proxy", ""))
    proxy_error = str(data.get("health_issue", "")).upper() == "PROXY_ERROR"
    login_required = (
        str(data.get("status", "")).upper() == "LOGIN"
        or str(data.get("health_issue", "")).upper() == "LOGIN_REQUIRED"
    )
    if proxy_error:
        data["health_state"] = "PROXY_ERROR"
        data["display_status"] = "LỖI PROXY"
        data["display_status_code"] = "PROXY_ERROR"
    elif login_required:
        data["health_state"] = "NEEDS_LOGIN"
        data["display_status"] = "CẦN ĐĂNG NHẬP"
        data["display_status_code"] = "NEEDS_LOGIN"
    elif data.get("needs_check") or str(data.get("status", "")).upper() != "READY":
        data["health_state"] = "NEEDS_CHECK"
        data["display_status"] = "CẦN KIỂM TRA"
        data["display_status_code"] = "NEEDS_CHECK"
    else:
        data["health_state"] = "READY"
        data["display_status"] = "READY"
        data["display_status_code"] = "READY"
    remaining = float(data.get("cooldown_until", 0) or 0) - time.time()
    if data.get("disabled"):
        data["display_status"] = "ĐÃ TẮT"
        data["display_status_code"] = "DISABLED"
    elif remaining > 0:
        seconds = math.ceil(remaining)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        countdown = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
        data["display_status"] = f"ĐANG NGHỈ · {countdown}"
        data["display_status_code"] = "COOLDOWN"
    elif data.get("health_issue") == "ACCOUNT_STATE_UNKNOWN":
        data["display_status"] = "CHƯA XÁC NHẬN PHIÊN"
    elif data.get("status") == "UNCHECKED":
        data["display_status"] = "CHƯA KIỂM TRA"
    elif data.get("status") == "VERIFY" or data.get("health_issue") in {"VERIFY", "HUMAN_REQUIRED"}:
        data["display_status"] = "CẦN XÁC MINH"
        data["display_status_code"] = "VERIFICATION_REQUIRED"
    if item.get("prompt_reset_blocked"):
        data["detail"] = f"Chưa dọn được kết nối Playwright/CDP. {data['detail']}".strip()
        if not data.get("disabled") and data["health_state"] == "READY":
            data["display_status"] = "CHƯA ĐÓNG BROWSER"
            data["display_status_code"] = "NEEDS_CHECK"
    return data


def require_account_check(
    account: dict[str, Any], issue: str, detail: str, *, status: str | None = None
) -> None:
    """Remove an account from this batch after a session/account problem."""
    account_id = int(account["id"])
    with lock:
        account["needs_check"] = True
        account["health_issue"] = str(issue or "ACCOUNT_ERROR")
        account["runtime_state"] = "STANDBY"
        account["cooldown_until"] = 0.0
        if status:
            account["status"] = status
        account["detail"] = detail
        batch_available_accounts.discard(account_id)


def clear_account_check(account: dict[str, Any]) -> None:
    account["needs_check"] = False
    account["health_issue"] = ""


def installed_flow_extension_version(account: dict[str, Any]) -> str:
    """Read the unpacked extension version actually registered in this profile."""
    profile = Path(str(account.get("profile_dir", "")))
    preference_files = (
        profile / "Default" / "Secure Preferences",
        profile / "Default" / "Preferences",
        profile / "Secure Preferences",
        profile / "Preferences",
    )
    expected_path = os.path.normcase(os.path.abspath(str(FLOW_EXTENSION_DIR)))
    for path in preference_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        settings = data.get("extensions", {}).get("settings", {})
        for extension in settings.values():
            registered_path = str(extension.get("path", ""))
            if not registered_path:
                continue
            if os.path.normcase(os.path.abspath(registered_path)) != expected_path:
                continue
            worker = extension.get("service_worker_registration_info", {})
            return str(worker.get("version", "") or extension.get("manifest", {}).get("version", ""))
    return ""


def recover_dead_profile_stuck(account: dict[str, Any]) -> bool:
    """Never quarantine Flow merely because a checked browser stayed open."""
    if str(account.get("health_issue", "")).upper() != "PROFILE_STUCK":
        return False
    pid = int(account.get("pid", 0) or 0)
    process_alive = pid > 0 and (os.name != "nt" or windows_pid_alive(pid))
    if process_alive:
        return False
    clear_stale_browser_pid(account)
    clear_account_check(account)
    account.update(
        status="READY",
        runtime_state="RESERVE",
        detail="Profile cũ đã tắt — account trở lại hàng dự phòng",
    )
    return True


def find_account(account_id: int) -> dict[str, Any] | None:
    return next((a for a in config.get("accounts", []) if int(a.get("id", 0)) == account_id), None)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def free_account_port() -> int:
    """Allocate a browser automation port not assigned to another account."""
    assigned = {port for item in config.get("accounts", []) for port in prompt_reset_ports(item)}
    for _ in range(100):
        candidate = free_port()
        if candidate not in assigned:
            return candidate
    raise RuntimeError("Không tìm được cổng trình duyệt riêng cho account mới")


BROWSER_DEFINITIONS = (
    ("chrome", "Chrome", (
        ("PROGRAMFILES", "Google/Chrome/Application/chrome.exe"),
        ("PROGRAMFILES(X86)", "Google/Chrome/Application/chrome.exe"),
        ("LOCALAPPDATA", "Google/Chrome/Application/chrome.exe"),
    ), ("chrome", "chrome.exe")),
    ("coccoc", "Cốc Cốc", (
        ("LOCALAPPDATA", "CocCoc/Browser/Application/browser.exe"),
        ("PROGRAMFILES", "CocCoc/Browser/Application/browser.exe"),
        ("PROGRAMFILES(X86)", "CocCoc/Browser/Application/browser.exe"),
    ), ()),
    ("edge", "Edge", (
        ("PROGRAMFILES(X86)", "Microsoft/Edge/Application/msedge.exe"),
        ("PROGRAMFILES", "Microsoft/Edge/Application/msedge.exe"),
        ("LOCALAPPDATA", "Microsoft/Edge/Application/msedge.exe"),
    ), ("msedge", "msedge.exe")),
    ("brave", "Brave", (
        ("PROGRAMFILES", "BraveSoftware/Brave-Browser/Application/brave.exe"),
        ("PROGRAMFILES(X86)", "BraveSoftware/Brave-Browser/Application/brave.exe"),
        ("LOCALAPPDATA", "BraveSoftware/Brave-Browser/Application/brave.exe"),
    ), ("brave", "brave.exe")),
)


def available_browsers() -> list[dict[str, Any]]:
    browsers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key, name, locations, commands in BROWSER_DEFINITIONS:
        path = ""
        for env_name, relative in locations:
            base = os.getenv(env_name, "")
            candidate = Path(base) / relative if base else Path()
            if base and candidate.is_file():
                path = str(candidate)
                break
        if not path:
            path = next((found for command in commands if (found := shutil.which(command))), "")
        if path and path.casefold() in seen:
            continue
        if path:
            seen.add(path.casefold())
        browsers.append({"key": key, "name": name, "path": path, "installed": bool(path)})
    return browsers


def find_chrome() -> str:
    chrome = next((item["path"] for item in available_browsers() if item["key"] == "chrome" and item["installed"]), "")
    if chrome:
        return chrome
    raise FileNotFoundError("Không tìm thấy Google Chrome trên máy")


def json_url(url: str, timeout: float = 3) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def account_runtime_port(account: dict[str, Any]) -> int:
    return int(account.get("helper_port", 0) or account.get("port", 0))


def prompt_reset_ports(account: dict[str, Any]) -> set[int]:
    return {account_runtime_port(account), int(account.get("port", 0) or 0),
            *account.get("prompt_reset_pending_ports", [])} - {0}


def cdp_ports_released(ports: set[int]) -> bool:
    """Check port availability without waiting for a TCP connection refusal."""
    try:
        for port in ports:
            with socket.socket() as probe:
                if os.name == "nt":
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(("127.0.0.1", port))
    except OSError:
        return False
    return True


def account_runtime_profile(account: dict[str, Any]) -> str:
    return str(account.get("helper_profile_dir", "") or account.get("profile_dir", ""))


def assert_isolated_account_runtime(account: dict[str, Any]) -> None:
    """Reject a configuration that could attach two accounts to one browser."""
    account_id = int(account.get("id", 0) or 0)
    port = account_runtime_port(account)
    raw_profile = account_runtime_profile(account).strip()
    if port <= 0 or not raw_profile:
        raise RuntimeError("Account chưa có cổng hoặc profile trình duyệt riêng")
    profile = os.path.normcase(os.path.abspath(raw_profile))
    for other in config.get("accounts", []):
        if int(other.get("id", 0) or 0) == account_id:
            continue
        other_port = account_runtime_port(other)
        other_profile = os.path.normcase(os.path.abspath(account_runtime_profile(other)))
        if port == other_port:
            raise RuntimeError(f"Cổng trình duyệt {port} đang bị trùng với account {other.get('name', other.get('id'))}")
        if profile == other_profile:
            raise RuntimeError(f"Profile trình duyệt đang bị dùng chung với account {other.get('name', other.get('id'))}")


def targets(account: dict[str, Any]) -> list[dict[str, Any]]:
    return json_url(f"http://127.0.0.1:{account_runtime_port(account)}/json/list", timeout=startup_time_left(3))


def is_flow_url(value: Any) -> bool:
    """Recognize both the current Labs route and the legacy Flow hostname."""
    try:
        parsed = urlparse(str(value or ""))
    except ValueError:
        return False
    host = (parsed.hostname or "").casefold()
    path = parsed.path.casefold()
    return host == "flow.google.com" or (host == "labs.google" and "/tools/flow" in path)


def is_google_login_url(value: Any) -> bool:
    """Recognize Google's login/challenge page without matching lookalike hosts."""
    try:
        return (urlparse(str(value or "")).hostname or "").casefold() == "accounts.google.com"
    except ValueError:
        return False


def is_flow_session_url(value: Any) -> bool:
    return is_flow_url(value) or is_google_login_url(value)


def account_browser_lock(account: dict[str, Any]) -> threading.RLock:
    """Prevent two scheduler slots from controlling one account page at once."""
    account_id = int(account["id"])
    with lock:
        return account_browser_locks.setdefault(account_id, threading.RLock())


def flow_target(account: dict[str, Any], *, allow_blank: bool = False) -> dict[str, Any]:
    pages = targets(account)
    matches = [p for p in pages if p.get("type") == "page" and is_flow_url(p.get("url", ""))]
    if not matches:
        matches = [p for p in pages if p.get("type") == "page" and is_google_login_url(p.get("url", ""))]
    if not matches and allow_blank:
        pinned_id = str(account.get("main_target_id", ""))
        matches = [
            p for p in pages if p.get("type") == "page"
            and (p.get("url") == "about:blank"
                 or (pinned_id and p.get("id") == pinned_id
                     and str(p.get("url", "")).startswith("chrome-error://")))
        ]
    if not matches:
        raise RuntimeError("Không tìm thấy tab Google Flow")
    pinned_id = str(account.get("main_target_id", ""))
    pinned = next((p for p in matches if str(p.get("id", "")) == pinned_id), None)
    if pinned:
        return pinned
    # Prefer an already-open project tab over the Flow home tab. Chrome may
    # retain both after retries, and selecting the home tab loses the composer.
    selected = next((p for p in matches if "/project/" in p.get("url", "")), matches[0])
    account["main_target_id"] = str(selected.get("id", ""))
    return selected


def keep_one_flow_tab(account: dict[str, Any]) -> dict[str, Any]:
    """Keep exactly one Flow page and close every other browser tab."""
    pages = targets(account)
    page_targets = [p for p in pages if p.get("type") == "page"]
    matches = [p for p in page_targets if is_flow_url(p.get("url", ""))]
    if not matches:
        # Preserve the login tab so the account can be diagnosed and signed in.
        matches = [p for p in page_targets if is_google_login_url(p.get("url", ""))]
    if not matches:
        raise RuntimeError("Không tìm thấy tab Google Flow")
    pinned_id = str(account.get("main_target_id", ""))
    keep = next((p for p in matches if str(p.get("id", "")) == pinned_id), None)
    if keep is None:
        keep = next((p for p in matches if "/project/" in p.get("url", "")), matches[0])
    keep_id = str(keep.get("id", ""))
    account["main_target_id"] = keep_id
    for duplicate in page_targets:
        duplicate_id = str(duplicate.get("id", ""))
        if not duplicate_id or duplicate_id == keep_id:
            continue
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{account_runtime_port(account)}/json/close/{duplicate_id}",
                timeout=startup_time_left(3),
            ) as response:
                response.read()
        except Exception as exc:
            add_log(f"Account {account['id']}: không đóng được tab dư {duplicate_id}: {exc}")
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        remaining = [
            p for p in targets(account)
            if p.get("type") == "page" and str(p.get("id", "")) != keep_id
        ]
        if not remaining:
            return keep
        time.sleep(0.1)
    raise RuntimeError("Không thể cô lập profile: trình duyệt vẫn còn tab dư")


def wait_for_browser_launch_slot() -> None:
    """Stagger heavy browser startups so automation endpoints become ready."""
    global last_browser_launch_at
    with browser_launch_lock:
        remaining = BROWSER_LAUNCH_GAP_SECONDS - (time.monotonic() - last_browser_launch_at)
        if remaining > 0:
            time.sleep(startup_time_left(remaining))
            startup_time_left(remaining)
        last_browser_launch_at = time.monotonic()


class PlaywrightFlowController:
    """Playwright-first adapter attached to one account's persistent browser profile."""

    def __init__(self, account: dict[str, Any], require_flow: bool = True, target_url: str = ""):
        from playwright.sync_api import sync_playwright

        self.account = account
        self.playwright = sync_playwright().start()
        self.browser = None
        self.context = None
        self.page = None
        self.proxy_auth_session = None
        try:
            endpoint = f"http://127.0.0.1:{account_runtime_port(account)}"
            last_connect_error: Exception | None = None
            connect_deadline = time.monotonic() + startup_time_left(60.0)
            attempts = 0
            while time.monotonic() < connect_deadline:
                attempts += 1
                try:
                    remaining_ms = max(1, int((connect_deadline - time.monotonic()) * 1000))
                    self.browser = self.playwright.chromium.connect_over_cdp(
                        endpoint, timeout=min(15_000, remaining_ms)
                    )
                    break
                except Exception as exc:
                    last_connect_error = exc
                    if time.monotonic() >= connect_deadline:
                        break
                    if threading.current_thread().name.startswith("flow-slot-"):
                        if stop_event.wait(0.75):
                            raise FlowTaskError("Đã dừng trong khi kết nối Playwright", "STOPPED", False) from exc
                    else:
                        time.sleep(0.75)
            if self.browser is None:
                raise RuntimeError(
                    f"CDP endpoint chưa sẵn sàng sau 60 giây/{attempts} lần: {last_connect_error}"
                )
            contexts = list(self.browser.contexts)
            if not contexts:
                raise RuntimeError("Playwright không tìm thấy persistent browser context")
            pages = [page for context in contexts for page in context.pages]
            pinned_url = str(target_url or "")
            self.page = next(
                (page for page in pages if page.url == pinned_url
                 and (is_flow_session_url(page.url) or (not require_flow and page.url == "about:blank"))),
                None,
            )
            if self.page is None:
                flow_pages = [page for page in pages if is_flow_url(page.url)]
                self.page = next((page for page in flow_pages if "/project/" in page.url), None)
                self.page = self.page or (flow_pages[0] if flow_pages else None)
            if self.page is None:
                self.page = next((page for page in pages if is_google_login_url(page.url)), None)
            if self.page is None and not require_flow:
                self.page = next((page for page in pages if page.url == pinned_url), None)
                self.page = self.page or (pages[0] if pages else contexts[0].new_page())
            if self.page is None:
                raise RuntimeError("Playwright không tìm thấy tab Google Flow")
            self.context = self.page.context
            self.enable_proxy_auth()
            self.page.set_default_timeout(30_000)
            account["control_engine"] = "PLAYWRIGHT"
        except Exception:
            self.close()
            raise

    def set_timeout(self, seconds: float) -> None:
        self.page.set_default_timeout(max(1, seconds) * 1000)

    def enable_proxy_auth(self) -> None:
        """Answer Chromium proxy challenges from this account's saved credentials."""
        _server, username, password = account_proxy_runtime_config(self.account)
        if not username:
            return
        session = self.context.new_cdp_session(self.page)

        def continue_request(event: dict[str, Any]) -> None:
            try:
                session.send("Fetch.continueRequest", {"requestId": event["requestId"]})
            except Exception:
                pass

        def continue_auth(event: dict[str, Any]) -> None:
            challenge = event.get("authChallenge") or {}
            response: dict[str, Any] = {"response": "Default"}
            if str(challenge.get("source", "")).casefold() == "proxy":
                response = {"response": "ProvideCredentials", "username": username, "password": password}
            try:
                session.send(
                    "Fetch.continueWithAuth",
                    {"requestId": event["requestId"], "authChallengeResponse": response},
                )
            except Exception:
                pass

        session.on("Fetch.requestPaused", continue_request)
        session.on("Fetch.authRequired", continue_auth)
        session.send("Fetch.enable", {"handleAuthRequests": True})
        self.proxy_auth_session = session

    def dispatch_mouse_event(self, event_type: str, x: float, y: float, button: str = "left") -> None:
        if event_type == "move":
            self.page.mouse.move(x, y)
        elif event_type == "down":
            self.page.mouse.down(button=button)
        elif event_type == "up":
            self.page.mouse.up(button=button)

    def dispatch_key_event(self, event_type: str, key: str) -> None:
        if event_type == "down":
            self.page.keyboard.down(key)
        elif event_type == "up":
            self.page.keyboard.up(key)

    def insert_text(self, text: str) -> None:
        self.page.keyboard.insert_text(text)

    def navigate(
        self, url: str, *, strict: bool = False,
        wait_until: str = "domcontentloaded", timeout: float = 30,
    ) -> None:
        try:
            response = self.page.goto(
                url, wait_until=wait_until, timeout=max(1, int(startup_time_left(timeout) * 1000))
            )
        except Exception:
            # Flow's long-lived SPA occasionally never emits domcontentloaded
            # even though navigation and client hydration have succeeded.
            if not is_flow_session_url(self.page.url) or (strict and not is_google_login_url(self.page.url)):
                raise
        else:
            if strict and not is_google_login_url(self.page.url):
                if response is not None and response.status >= 400:
                    raise RuntimeError(f"Flow trả về HTTP {response.status}")
                if not is_flow_url(self.page.url):
                    raise RuntimeError("Sau khi điều hướng, tab chưa vào được Google Flow")

    def reload(self) -> None:
        try:
            self.page.reload(wait_until="domcontentloaded", timeout=max(1, int(startup_time_left(30) * 1000)))
        except Exception:
            if not is_flow_session_url(self.page.url):
                raise

    def screenshot_base64(self) -> str:
        return base64.b64encode(self.page.screenshot(type="png", timeout=5000, animations="disabled")).decode("ascii")

    def cookies(self) -> list[dict[str, Any]]:
        return list(self.context.cookies())

    def accessibility_nodes(self) -> list[dict[str, Any]]:
        rows = self.page.evaluate("""() => [...document.querySelectorAll('button,a,img')].map(e => ({
          role: {value: (e.getAttribute('role') || e.tagName || '').toLowerCase()},
          name: {value: e.getAttribute('aria-label') || e.innerText || e.alt || ''},
          description: {value: e.getAttribute('title') || ''}, value: {value: e.getAttribute('value') || ''}
        }))""")
        return list(rows or [])

    def eval(self, expression: str) -> Any:
        if getattr(project_startup, "deadline", None) is None:
            return self.page.evaluate(expression)
        # page.evaluate has no timeout. During preparation use a timed
        # Playwright wait and wrap the result so false/None can return at once.
        timeout = max(1, int(startup_time_left(5) * 1000))
        handle = self.page.wait_for_function(
            f"async () => [await ({expression})]", timeout=timeout
        )
        try:
            return handle.json_value()[0]
        finally:
            handle.dispose()

    def wait_for_flow_workspace(self) -> dict[str, Any]:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        try:
            handle = self.page.wait_for_function(
                f"""() => {{
                    const state = {FLOW_ACCOUNT_STATE_JS};
                    const explicitLogin = state.loginRequired &&
                        (location.hostname === 'accounts.google.com' ||
                         (state.documentReady && performance.now() >= 10000));
                    if (state.proxyIssue || state.verificationRequired || explicitLogin) return state;
                    return state.workspaceReady && !state.loginRequired ? state : null;
                }}""",
                polling=250, timeout=max(1, int(startup_time_left(25) * 1000)),
            )
        except PlaywrightTimeoutError as exc:
            raise FlowTaskError("Flow chưa sẵn sàng — chưa thấy ô prompt hoặc nút Dự án mới", "TECHNICAL") from exc
        try:
            return handle.json_value()
        finally:
            handle.dispose()

    def close(self) -> None:
        # Stopping the Playwright driver disconnects from the browser endpoint but
        # intentionally leaves the externally-launched persistent browser alive.
        if getattr(self, "proxy_auth_session", None) is not None:
            try:
                self.proxy_auth_session.send("Fetch.disable")
                self.proxy_auth_session.detach()
            except Exception:
                pass
            self.proxy_auth_session = None
        if getattr(self, "playwright", None) is not None:
            try:
                self.playwright.stop()
            except Exception:
                pass
            self.playwright = None


def open_flow_controller(account: dict[str, Any], target: dict[str, Any] | None = None) -> Any:
    """Open the only supported Flow engine; never fall back to the legacy client."""
    if account_runtime_port(account) <= 0:
        raise RuntimeError("Account chưa có cổng trình duyệt cho Playwright")
    try:
        target_url = str((target or {}).get("url", ""))
        startup_page = target_url == "about:blank" or target_url.startswith("chrome-error://")
        return PlaywrightFlowController(account, require_flow=not startup_page, target_url=target_url)
    except FlowTaskError:
        raise
    except Exception as exc:
        account["control_engine"] = "PLAYWRIGHT_ERROR"
        raise RuntimeError(f"Playwright không kết nối được account: {exc}") from exc


PROXY_ERROR_PATTERNS = (
    "err_proxy_", "err_tunnel_",
    "proxy authentication required", "proxy auth required", "http 407",
    "407 proxy", "requires a username and password", "proxy connection failed",
    "proxy server is refusing connections", "không thể kết nối với máy chủ proxy",
)


def proxy_error_detail(value: Any) -> str:
    """Return a safe proxy failure description without exposing credentials."""
    text = str(value or "")
    folded = text.casefold()
    return text[:300] if any(pattern in folded for pattern in PROXY_ERROR_PATTERNS) else ""


DIAGNOSTIC_STATE_JS = r"""(() => {
 const visible=e=>{const r=e.getBoundingClientRect();const s=getComputedStyle(e);return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none'};
 const nodes=[...document.querySelectorAll('[role="alert"],[role="dialog"],[aria-live="assertive"],[aria-live="polite"]')]
   .filter(visible).slice(0,20);
 return {
   url:location.href,
   title:document.title,
   readyState:document.readyState,
   alerts:nodes.map(e=>((e.innerText||e.textContent||e.getAttribute('aria-label')||'').trim().slice(0,1000))).filter(Boolean),
   hasComposer:!!document.querySelector('div.ProseMirror[contenteditable="true"],[contenteditable="true"][role="textbox"],textarea'),
   hasCaptcha:[...document.querySelectorAll('iframe[src*="captcha" i],iframe[title*="captcha" i]')].some(visible)
 };
})()"""


def capture_flow_diagnostic(
    account: dict[str, Any], stage: str, error: Exception, job_id: int = 0, controller: Any | None = None
) -> str:
    """Save a local screenshot and small JSON report without storing prompt text."""
    own_controller = False
    try:
        if controller is None:
            target = flow_target(account)
            controller = open_flow_controller(account, target)
            own_controller = True
        state = controller.eval(DIAGNOSTIC_STATE_JS) or {}
        screenshot_error = ""
        try:
            image_data = controller.screenshot_base64()
        except Exception as exc:
            image_data = ""
            screenshot_error = str(exc)
        DIAGNOSTIC_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe_stage = re.sub(r"[^a-zA-Z0-9_-]+", "_", stage).strip("_") or "error"
        stem = f"{stamp}_account_{int(account['id']):03d}_job_{int(job_id):04d}_{safe_stage}"
        image_path = DIAGNOSTIC_DIR / f"{stem}.png"
        report_path = DIAGNOSTIC_DIR / f"{stem}.json"
        if image_data:
            image_path.write_bytes(base64.b64decode(image_data))
        report = {
            "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "account_id": int(account["id"]),
            "account": account.get("name", ""),
            "browser": account.get("browser_key", ""),
            "job_id": int(job_id),
            "stage": stage,
            "error": str(error),
            "page": state,
            "screenshot": str(image_path) if image_data else "",
            "screenshot_error": screenshot_error,
        }
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        account["last_diagnostic"] = str(report_path)
        add_log(f"{account['name']}: đã lưu chẩn đoán lỗi tại {report_path}")
        return str(report_path)
    except Exception as capture_error:
        add_log(f"{account.get('name', 'Account')}: không chụp được chẩn đoán lỗi — {capture_error}")
        return ""
    finally:
        if own_controller and controller is not None:
            controller.close()


def stop_unresponsive_managed_browser(account: dict[str, Any]) -> None:
    """Stop only the Chrome root process that owns this tool profile."""
    account_id = int(account["id"])
    process = runtime_processes.get(account_id)
    if process is not None and process.poll() is None:
        if os.name == "nt":
            if isinstance(process, WindowsProcessHandle) and process.terminate_tree():
                try:
                    process.wait(timeout=5)
                    return
                except subprocess.TimeoutExpired:
                    pass
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=5, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            if process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    add_log(f"{account['name']}: watchdog sẽ tiếp tục dọn profile")
        else:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        time.sleep(1)
        return

    # The server may have restarted while its Chrome remained alive. Validate
    # the saved PID's command line before stopping it so an unrelated process
    # can never be terminated because Windows reused a PID.
    pid = int(account.get("pid", 0) or 0)
    if os.name != "nt" or pid <= 0:
        return
    if not windows_pid_alive(pid):
        clear_stale_browser_pid(account)
        return
    query = (
        f"$p=Get-CimInstance Win32_Process -Filter \"ProcessId = {pid}\"; "
        "if($p){$p.CommandLine}"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", query],
            capture_output=True, text=True, timeout=6, check=False,
        )
    except subprocess.TimeoutExpired:
        # Never propagate a CIM stall into the scheduler. Without a verified
        # command line it is not safe to kill this PID, so quarantine it and
        # let the watchdog retry instead.
        add_log(f"{account['name']}: CIM quá hạn khi xác minh PID {pid}; không ép tắt nhầm tiến trình")
        return
    command_line = result.stdout.strip()
    profile = account_runtime_profile(account).casefold()
    if not profile or profile not in command_line.casefold():
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except subprocess.TimeoutExpired:
        add_log(f"{account['name']}: taskkill PID lưu quá hạn; watchdog sẽ tiếp tục dọn")
    time.sleep(1)


def managed_browser_alive(account: dict[str, Any]) -> bool:
    """Check only the exact process associated with this account profile."""
    process = runtime_processes.get(int(account["id"]))
    if process is not None:
        if process.poll() is None:
            return True
        clear_stale_browser_pid(account)
        return False
    pid = int(account.get("pid", 0) or 0)
    if pid <= 0 or os.name != "nt":
        return False
    if not windows_pid_alive(pid):
        clear_stale_browser_pid(account)
        return False
    query = (
        f'$p=Get-CimInstance Win32_Process -Filter "ProcessId = {pid}"; '
        "if($p){$p.CommandLine}"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", query],
            capture_output=True, text=True, timeout=6, check=False,
        )
    except subprocess.TimeoutExpired:
        result = None
    profile_dir = account_runtime_profile(account).casefold()
    if result is not None and profile_dir and profile_dir in result.stdout.strip().casefold():
        return True
    # Chromium can hand the launch to another root process. Resolve it by the
    # exact profile path without exposing/interpolating that path in the query.
    environment = os.environ.copy()
    environment["FLOW_PROFILE_LOOKUP"] = account_runtime_profile(account)
    lookup = (
        "$needle=$env:FLOW_PROFILE_LOOKUP; "
        "Get-CimInstance Win32_Process | Where-Object {"
        "$_.CommandLine -and $_.CommandLine.IndexOf($needle,[StringComparison]::OrdinalIgnoreCase) -ge 0 "
        "-and $_.CommandLine -notmatch '--type=' -and $_.CommandLine -match '--remote-debugging-port='"
        "} | Select-Object -First 1 -ExpandProperty ProcessId"
    )
    try:
        found = subprocess.run(
            ["powershell", "-NoProfile", "-Command", lookup], env=environment,
            capture_output=True, text=True, timeout=8, check=False,
        ).stdout.strip()
    except subprocess.TimeoutExpired:
        # The saved process still exists, but CIM is temporarily unavailable.
        # Treat it as alive rather than launching a second browser on the same
        # profile; importantly, the timeout no longer escapes to the caller.
        return windows_pid_alive(pid)
    if found.isdigit():
        account["pid"] = int(found)
        return True
    # The PID exists but is no longer owned by this profile (typically Windows
    # reused a stale PID after a server restart).
    clear_stale_browser_pid(account)
    return False


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", wintypes.DWORD)]


class _PROPVARIANT_VALUE(ctypes.Union):
    _fields_ = [("pwszVal", ctypes.c_wchar_p), ("pointer", ctypes.c_void_p)]


class _PROPVARIANT(ctypes.Structure):
    _anonymous_ = ("value",)
    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("reserved1", ctypes.c_ushort),
        ("reserved2", ctypes.c_ushort),
        ("reserved3", ctypes.c_ushort),
        ("value", _PROPVARIANT_VALUE),
    ]


def _guid(value: str) -> _GUID:
    parsed = uuid.UUID(value)
    return _GUID(parsed.time_low, parsed.time_mid, parsed.time_hi_version,
                 (ctypes.c_ubyte * 8)(*parsed.bytes[8:]))


def taskbar_app_id(account: dict[str, Any]) -> str:
    return f"TOOLV1RING.Flow.Account.{int(account['id']):03d}"


def set_window_taskbar_app_id(hwnd: int, app_id: str) -> bool:
    """Give one top-level Windows window its own taskbar grouping identity."""
    if os.name != "nt" or not hwnd:
        return False
    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    initialize_result = ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    initialized = initialize_result in (0, 1)  # S_OK or S_FALSE both require CoUninitialize
    store = ctypes.c_void_p()
    iid_property_store = _guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")
    app_id_key = _PROPERTYKEY(_guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), 5)
    try:
        shell32.SHGetPropertyStoreForWindow.argtypes = [
            wintypes.HWND, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
        ]
        shell32.SHGetPropertyStoreForWindow.restype = ctypes.c_long
        result = shell32.SHGetPropertyStoreForWindow(
            wintypes.HWND(hwnd), ctypes.byref(iid_property_store), ctypes.byref(store)
        )
        if result < 0 or not store.value:
            return False
        value_buffer = ctypes.create_unicode_buffer(app_id)
        value = _PROPVARIANT()
        value.vt = 31  # VT_LPWSTR
        value.pwszVal = ctypes.cast(value_buffer, ctypes.c_wchar_p)
        vtable = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        set_value = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)
        )(vtable[6])
        commit = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[7])
        return set_value(store, ctypes.byref(app_id_key), ctypes.byref(value)) >= 0 and commit(store) >= 0
    except Exception:
        return False
    finally:
        if store.value:
            try:
                vtable = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
                release(store)
            except Exception:
                pass
        if initialized:
            ole32.CoUninitialize()


def assign_account_taskbar_group(account: dict[str, Any]) -> int:
    """Assign a unique Windows taskbar group to every window owned by an account."""
    if os.name != "nt":
        return 0
    target_pid = int(account.get("pid", 0) or 0)
    if target_pid <= 0:
        return 0
    user32 = ctypes.windll.user32
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    changed = 0
    app_id = taskbar_app_id(account)

    @enum_proc
    def visit(hwnd, _lparam):
        nonlocal changed
        window_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if int(window_pid.value) == target_pid and set_window_taskbar_app_id(int(hwnd), app_id):
            changed += 1
        return True

    user32.EnumWindows(visit, 0)
    return changed


def minimize_browser_window(account: dict[str, Any]) -> bool:
    """Minimize this account's browser without hiding its taskbar button."""
    if os.name != "nt":
        return False
    target_pid = int(account.get("pid", 0) or 0)
    if target_pid <= 0:
        return False
    minimized = False
    user32 = ctypes.windll.user32
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    class WindowPlacement(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.UINT),
            ("flags", wintypes.UINT),
            ("showCmd", wintypes.UINT),
            ("ptMinPosition", wintypes.POINT),
            ("ptMaxPosition", wintypes.POINT),
            ("rcNormalPosition", wintypes.RECT),
        ]

    @enum_proc
    def visit(hwnd, _lparam):
        nonlocal minimized
        if not user32.IsWindowVisible(hwnd):
            return True
        window_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if int(window_pid.value) == target_pid:
            set_window_taskbar_app_id(int(hwnd), taskbar_app_id(account))
            # SW_MINIMIZE keeps the browser on the taskbar and lets Windows
            # activate the next top-level window instead of leaving an iconic
            # browser as the foreground window.
            if not user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 6)
            # Chromium starts off-screen to avoid a visible flash. Correct the
            # normal restore rectangle while keeping the window minimized.
            placement = WindowPlacement()
            placement.length = ctypes.sizeof(WindowPlacement)
            if user32.GetWindowPlacement(hwnd, ctypes.byref(placement)):
                placement.rcNormalPosition = wintypes.RECT(
                    BROWSER_WINDOW_LEFT,
                    BROWSER_WINDOW_TOP,
                    BROWSER_WINDOW_LEFT + BROWSER_WINDOW_WIDTH,
                    BROWSER_WINDOW_TOP + BROWSER_WINDOW_HEIGHT,
                )
                user32.SetWindowPlacement(hwnd, ctypes.byref(placement))
            minimized = bool(user32.IsIconic(hwnd))
        return True

    user32.EnumWindows(visit, 0)
    return minimized


def browser_window_states(account: dict[str, Any]) -> list[dict[str, Any]]:
    """Read native windows on the interactive desktop, never infer from config."""
    if os.name != "nt" or not account.get("pid"):
        return []
    user32, dwmapi = ctypes.windll.user32, ctypes.windll.dwmapi
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    rows: list[dict[str, Any]] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @enum_proc
    def visit(hwnd, _param):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == int(account["pid"]):
            name = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, name, len(name))
            if name.value == "Chrome_WidgetWin_1":
                cloak = wintypes.DWORD()
                result = dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloak), ctypes.sizeof(cloak))
                rows.append({"hwnd": int(hwnd), "visible": bool(user32.IsWindowVisible(hwnd)),
                             "minimized": bool(user32.IsIconic(hwnd)),
                             "cloaked": int(cloak.value) if result == 0 else None})
        return True

    user32.EnumWindows(visit, 0)
    return rows


def taskbar_state_verified(rows: list[dict[str, Any]]) -> bool:
    return any(row.get("visible") and row.get("minimized") and row.get("cloaked") == 0 for row in rows)


def ensure_browser_minimized_taskbar(account: dict[str, Any], timeout: float = 5.0) -> bool:
    """Repair and verify SW_MINIMIZE + visibility + DWM uncloaked on a real HWND."""
    if os.name != "nt":
        return True
    deadline = time.monotonic() + max(0.1, timeout)
    account["window_verified"] = False
    while True:
        set_browser_window_cloaked(account, False)
        set_browser_window_hidden(account, False)
        assign_account_taskbar_group(account)
        minimize_browser_window(account)
        rows = browser_window_states(account)
        if taskbar_state_verified(rows):
            account["desktop_mode"] = "MINIMIZED_TASKBAR"
            account["window_verified"] = True
            report_flow_event("taskbar_verified", int(account["id"]), windows=rows)
            return True
        if time.monotonic() >= deadline:
            account["desktop_mode"] = "TASKBAR_UNVERIFIED"
            report_flow_event("taskbar_failed", int(account["id"]), windows=rows)
            return False
        time.sleep(0.1)


def enforce_browser_display_mode(account: dict[str, Any], desired: str) -> None:
    if desired == "MINIMIZED_TASKBAR":
        if not taskbar_state_verified(browser_window_states(account)):
            if not ensure_browser_minimized_taskbar(account):
                raise BrowserDisplayError("Không xác nhận được cửa sổ trên Taskbar; giữ profile để kiểm tra")
        account["desktop_mode"] = "MINIMIZED_TASKBAR"
        account["window_verified"] = True
    elif desired == "HIDDEN_DESKTOP":
        if account.get("desktop_mode") != "HIDDEN_DESKTOP":
            raise BrowserDisplayError("Chưa xác nhận trình duyệt chạy trên desktop ẩn riêng")


def show_browser_window(account: dict[str, Any]) -> bool:
    """Restore the exact account window only after the user clicks Open."""
    if os.name != "nt":
        return False
    target_pid = int(account.get("pid", 0) or 0)
    if target_pid <= 0:
        return False
    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    candidates: list[tuple[int, int, int]] = []

    @enum_proc
    def visit(hwnd, _lparam):
        window_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if int(window_pid.value) != target_pid:
            return True
        class_name = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, class_name, len(class_name))
        if class_name.value != "Chrome_WidgetWin_1":
            return True
        title = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title, len(title))
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
        flow_priority = 1 if "flow" in title.value.casefold() else 0
        candidates.append((flow_priority, area, int(hwnd)))
        return True

    user32.EnumWindows(visit, 0)
    if not candidates:
        return False
    hwnd = max(candidates)[2]
    uncloaked = wintypes.BOOL(0)
    dwmapi.DwmSetWindowAttribute(hwnd, 13, ctypes.byref(uncloaked), ctypes.sizeof(uncloaked))
    set_window_taskbar_app_id(hwnd, taskbar_app_id(account))
    user32.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    return bool(user32.IsWindowVisible(hwnd))


def set_browser_window_cloaked(account: dict[str, Any], cloaked: bool) -> bool:
    """Hide/show a browser at the Windows compositor without closing it."""
    if os.name != "nt":
        return False
    target_pid = int(account.get("pid", 0) or 0)
    if target_pid <= 0:
        return False
    changed = False
    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi
    dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    value = wintypes.BOOL(1 if cloaked else 0)

    @enum_proc
    def visit(hwnd, _lparam):
        nonlocal changed
        window_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if int(window_pid.value) == target_pid:
            # DWMWA_CLOAK = 13. The browser keeps rendering for Playwright but DWM
            # cannot paint it on any monitor while we perform the click.
            if dwmapi.DwmSetWindowAttribute(hwnd, 13, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                changed = True
        return True

    user32.EnumWindows(visit, 0)
    return changed


def set_browser_window_hidden(account: dict[str, Any], hidden: bool) -> bool:
    """Fallback concealment for systems that reject DWM cloak."""
    if os.name != "nt":
        return False
    target_pid = int(account.get("pid", 0) or 0)
    if target_pid <= 0:
        return False
    changed = False
    user32 = ctypes.windll.user32
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    @enum_proc
    def visit(hwnd, _lparam):
        nonlocal changed
        window_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if int(window_pid.value) != target_pid:
            return True
        class_name = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, class_name, len(class_name))
        if class_name.value != "Chrome_WidgetWin_1":
            return True
        # SW_HIDE prevents Chromium's restore animation from flashing on the
        # desktop. SW_MINIMIZE restores its taskbar button without activation.
        user32.ShowWindow(hwnd, 0 if hidden else 6)
        changed = True
        return True

    user32.EnumWindows(visit, 0)
    return changed


def post_close_hidden_desktop_windows(account: dict[str, Any]) -> int:
    """Post WM_CLOSE to this browser's windows on the private worker desktop."""
    if os.name != "nt" or not hidden_desktop_handle:
        return 0
    target_pid = int(account.get("pid", 0) or 0)
    if target_pid <= 0:
        return 0
    user32 = ctypes.windll.user32
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    closed = 0

    @enum_proc
    def visit(hwnd, _lparam):
        nonlocal closed
        window_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if int(window_pid.value) == target_pid:
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            closed += 1
        return True

    user32.EnumDesktopWindows(hidden_desktop_handle, visit, 0)
    return closed


def post_close_browser_windows(account: dict[str, Any]) -> int:
    """Post WM_CLOSE to this account's normal-desktop windows without PowerShell."""
    if os.name != "nt":
        return 0
    target_pid = int(account.get("pid", 0) or 0)
    if target_pid <= 0:
        return 0
    user32 = ctypes.windll.user32
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    closed = 0

    @enum_proc
    def visit(hwnd, _lparam):
        nonlocal closed
        window_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if int(window_pid.value) == target_pid:
            user32.PostMessageW(hwnd, 0x0010, 0, 0)
            closed += 1
        return True

    user32.EnumWindows(visit, 0)
    return closed


def close_managed_browser_gracefully(account: dict[str, Any]) -> bool:
    """Ask only this profile's root process to close, never force-kill it."""
    if not managed_browser_alive(account):
        return True
    if account.get("desktop_mode") == "HIDDEN_DESKTOP":
        # Close windows on the account's desktop before falling back to the
        # exact managed process.
        post_close_hidden_desktop_windows(account)
        deadline = time.time() + 3
        while time.time() < deadline and managed_browser_alive(account):
            time.sleep(0.2)
        if not managed_browser_alive(account):
            return True
        # Do not reconnect Playwright here: an unresponsive CDP endpoint can
        # otherwise hold the scheduler slot for another 16+ seconds.
        stop_unresponsive_managed_browser(account)
        process = runtime_processes.get(int(account["id"]))
        if process is not None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        return not managed_browser_alive(account)
    pid = int(account.get("pid", 0) or 0)
    process = runtime_processes.get(int(account["id"]))
    if process is not None and process.poll() is not None:
        process = None
    if process is not None and process.poll() is None:
        pid = process.pid
    if pid <= 0:
        return False
    if os.name == "nt":
        post_close_browser_windows(account)
    elif process is not None:
        process.terminate()
    deadline = time.time() + 4
    while time.time() < deadline:
        if process is not None:
            if process.poll() is not None:
                return True
        elif os.name == "nt":
            check = subprocess.run(
                ["powershell", "-NoProfile", "-Command", f"if(Get-Process -Id {pid} -ErrorAction SilentlyContinue){{exit 1}}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False,
            )
            if check.returncode == 0:
                return True
        time.sleep(0.5)
    return False


def close_all_managed_browsers() -> int:
    """Close only browser profiles owned by this tool and clear runtime PIDs."""
    stop_event.set()
    accounts = list(config.get("accounts", []))

    def close_one(account: dict[str, Any]) -> bool:
        try:
            with account_browser_lock(account):
                if not (account.get("pid") or account.get("helper_profile_dir")
                        or int(account["id"]) in runtime_processes):
                    return False
                return close_account_runtime(account)
        except Exception as exc:
            add_log(f"{account['name']}: chưa dọn được trình duyệt khi đóng tool — {exc}")
            return False

    closed_count = 0
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(accounts)))) as executor:
        for closed in executor.map(close_one, accounts):
            closed_count += bool(closed)
    save_config()
    return closed_count


def close_account_runtime(account: dict[str, Any]) -> bool:
    """Close one account browser and forget only its transient process state."""
    ports = {account_runtime_port(account)} - {0}
    hidden_desktop = account.get("desktop_mode") == "HIDDEN_DESKTOP"
    closed = not managed_browser_alive(account) if hidden_desktop else close_managed_browser_gracefully(account)
    if not closed:
        stop_unresponsive_managed_browser(account)
        deadline = time.monotonic() + 4
        while not closed and time.monotonic() < deadline:
            closed = not managed_browser_alive(account)
            if not closed:
                time.sleep(0.2)
    if closed:
        deadline = time.monotonic() + 2
        while not cdp_ports_released(ports):
            if time.monotonic() >= deadline:
                closed = False
                break
            time.sleep(0.2)
    if not closed:
        with lock:
            if not account.get("needs_check"):
                account["detail"] = "Đang chờ giải phóng tiến trình trình duyệt hoặc cổng CDP"
        return False
    process = runtime_processes.pop(int(account["id"]), None)
    if isinstance(process, WindowsProcessHandle):
        process.close()
    with lock:
        account["pid"] = 0
        account["main_target_id"] = ""
        account["desktop_mode"] = "CLOSED"
        cleanup_runtime_profile_clone(account)
        if account.get("health_issue") == "PROFILE_STUCK":
            clear_account_check(account)
            account.update(status="READY", detail="Đã đóng phiên trình duyệt cũ")
    return True


def start_browser_watchdog() -> None:
    """Keep browser cleanup alive even if the tool is force-terminated."""
    global watchdog_pid, watchdog_token
    if os.name != "nt":
        return
    if watchdog_pid:
        process_handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, watchdog_pid)
        if process_handle:
            ctypes.windll.kernel32.CloseHandle(process_handle)
            return
        watchdog_pid = 0
    script = Path(__file__).with_name("browser_watchdog.py")
    frozen = getattr(sys, "frozen", False)
    if not frozen and not script.is_file():
        add_log("Không tìm thấy browser_watchdog.py; chỉ có thể dọn Flow khi thoát bình thường")
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    watchdog_token = f"{os.getpid()}-{time.time_ns()}-{secrets.token_hex(8)}"
    WATCHDOG_OWNER_PATH.write_text(
        json.dumps({"pid": os.getpid(), "token": watchdog_token}),
        encoding="utf-8",
    )
    watchdog_entry = "--browser-watchdog" if frozen else str(script)
    command = [
        sys.executable,
        watchdog_entry,
        str(os.getpid()),
        str(CONFIG_PATH),
        str(WATCHDOG_OWNER_PATH),
        watchdog_token,
    ]
    # Launch through a short-lived PowerShell process. Once that launcher
    # exits, the watchdog is no longer a direct child of this server, so an
    # IDE that terminates the entire server process tree cannot kill the
    # watchdog before it performs cleanup.
    environment = os.environ.copy()
    environment.update(
        FLOW_WATCHDOG_PYTHON=sys.executable,
        FLOW_WATCHDOG_SCRIPT=watchdog_entry,
        FLOW_WATCHDOG_PARENT=str(os.getpid()),
        FLOW_WATCHDOG_CONFIG=str(CONFIG_PATH),
        FLOW_WATCHDOG_OWNER=str(WATCHDOG_OWNER_PATH),
        FLOW_WATCHDOG_TOKEN=watchdog_token,
    )
    launcher = (
        "$exe=$env:FLOW_WATCHDOG_PYTHON; $script=$env:FLOW_WATCHDOG_SCRIPT; "
        "$parent=$env:FLOW_WATCHDOG_PARENT; $config=$env:FLOW_WATCHDOG_CONFIG; "
        "$owner=$env:FLOW_WATCHDOG_OWNER; $token=$env:FLOW_WATCHDOG_TOKEN; "
        "$args=@(('\"'+$script+'\"'),$parent,('\"'+$config+'\"'),('\"'+$owner+'\"'),$token); "
        "$p=Start-Process -FilePath $exe -ArgumentList $args -WindowStyle Hidden -PassThru; $p.Id"
    )
    try:
        launched = subprocess.run(
            ["powershell", "-NoProfile", "-Command", launcher],
            cwd=str(Path(__file__).resolve().parent), env=environment,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
        output = launched.stdout.strip().splitlines()
        if launched.returncode or not output or not output[-1].strip().isdigit():
            raise RuntimeError(launched.stderr.strip() or "PowerShell không tráº£ vá» PID watchdog")
        watchdog_pid = int(output[-1].strip())
    except Exception:
        base_flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        fallback = subprocess.Popen(
            command,
            cwd=str(Path(__file__).resolve().parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=base_flags,
            close_fds=True,
        )
        watchdog_pid = fallback.pid


RUNTIME_PROFILE_SKIP_NAMES = {
    "cache", "code cache", "gpucache", "shadercache", "grshadercache",
    "crashpad", "browsermetrics", "singletonlock", "singletoncookie", "singletonsocket",
}


def prepare_runtime_profile_clone(account: dict[str, Any]) -> str:
    """Clone a locked permanent profile for one isolated Playwright run."""
    source = Path(str(account["profile_dir"])).resolve()
    runtime_root = source.parent / "runtime_profiles"
    runtime_root.mkdir(parents=True, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix=f"account_{int(account['id']):03d}_", dir=runtime_root))

    def ignore_transient(_directory: str, names: list[str]) -> set[str]:
        return {name for name in names if name.casefold() in RUNTIME_PROFILE_SKIP_NAMES}

    if source.is_dir():
        shutil.copytree(source, destination, dirs_exist_ok=True, ignore=ignore_transient)
    account.update(
        helper_profile_dir=str(destination),
        helper_port=free_account_port(),
        helper_pid=0,
        main_target_id="",
    )
    return str(destination)


def locked_profile_owner(account: dict[str, Any]) -> int | None:
    """Prove another browser root owns this exact original profile, not a crash."""
    if os.name != "nt":
        return None
    source = str(Path(str(account["profile_dir"])).resolve()).casefold()
    environment = os.environ.copy()
    environment["FLOW_LOCK_PROFILE"] = source
    query = (
        "$needle=$env:FLOW_LOCK_PROFILE; Get-CimInstance Win32_Process | "
        "Where-Object {$_.CommandLine -and $_.CommandLine -notmatch '--type=' -and "
        "$_.CommandLine.IndexOf($needle,[StringComparison]::OrdinalIgnoreCase) -ge 0} | "
        "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-Command", query], env=environment,
                                capture_output=True, text=True, timeout=6, check=False)
        records = json.loads(result.stdout or "[]")
        if isinstance(records, dict):
            records = [records]
        for record in records:
            if str(record.get("Name", "")).casefold() not in {"chrome.exe", "msedge.exe", "brave.exe", "browser.exe"}:
                continue
            match = re.search(r'(?:^|\s)--user-data-dir=(?:"([^"]+)"|(\S+))', record.get("CommandLine", ""))
            if match and str(Path(match.group(1) or match.group(2)).resolve()).casefold() == source:
                pid = int(record.get("ProcessId", 0))
                if pid > 0 and windows_pid_alive(pid):
                    return pid
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def cleanup_runtime_profile_clone(account: dict[str, Any]) -> bool:
    """Delete only a verified transient clone underneath this account root."""
    raw = str(account.get("helper_profile_dir", ""))
    removed = False
    if raw:
        candidate = Path(raw).resolve()
        expected_root = Path(str(account["profile_dir"])).resolve().parent / "runtime_profiles"
        if candidate.parent == expected_root.resolve() and candidate.name.startswith(f"account_{int(account['id']):03d}_"):
            if candidate.exists():
                shutil.rmtree(candidate)
            removed = True
    account.update(helper_profile_dir="", helper_port=0, helper_pid=0)
    return removed


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


def get_hidden_desktop_handle() -> int:
    """Create/open the isolated desktop used by background Flow workers."""
    global hidden_desktop_handle
    if os.name != "nt":
        return 0
    with hidden_desktop_lock:
        if hidden_desktop_handle:
            return hidden_desktop_handle
        user32 = ctypes.windll.user32
        user32.CreateDesktopW.restype = wintypes.HANDLE
        user32.OpenDesktopW.restype = wintypes.HANDLE
        access = 0x01FF  # all DESKTOP_* rights needed to create Chromium windows
        handle = user32.CreateDesktopW(HIDDEN_DESKTOP_NAME, None, None, 0, access, None)
        if not handle:
            handle = user32.OpenDesktopW(HIDDEN_DESKTOP_NAME, 0, False, access)
        if not handle:
            raise ctypes.WinError()
        hidden_desktop_handle = int(handle)
        return hidden_desktop_handle


def close_hidden_desktop() -> None:
    global hidden_desktop_handle
    with hidden_desktop_lock:
        if hidden_desktop_handle and os.name == "nt":
            ctypes.windll.user32.CloseDesktop(hidden_desktop_handle)
        hidden_desktop_handle = 0


atexit.register(close_hidden_desktop)


def create_process_on_hidden_desktop(args: list[str]) -> WindowsProcessHandle:
    """Start Chromium on WinSta0's private desktop without a visible-window flash."""
    if os.name != "nt":
        raise OSError("Hidden desktop is only available on Windows")
    get_hidden_desktop_handle()
    startup = _STARTUPINFOW()
    startup.cb = ctypes.sizeof(startup)
    startup.lpDesktop = f"WinSta0\\{HIDDEN_DESKTOP_NAME}"
    startup.dwFlags = 0x00000001  # STARTF_USESHOWWINDOW
    startup.wShowWindow = 0  # SW_HIDE
    information = _PROCESS_INFORMATION()
    command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateProcessW.restype = wintypes.BOOL
    created = kernel32.CreateProcessW(
        str(args[0]), command_line, None, None, False,
        0x00000200 | 0x00000400 | 0x00000004,  # Process group, Unicode environment, suspended
        None, str(Path(args[0]).resolve().parent), ctypes.byref(startup), ctypes.byref(information),
    )
    if not created:
        raise ctypes.WinError()
    # Assign before Chromium can spawn child processes. Taskkill remains a
    # fallback when the hosting Windows job does not allow a nested job.
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    job_handle = kernel32.CreateJobObjectW(None, None)
    if job_handle and not kernel32.AssignProcessToJobObject(
        wintypes.HANDLE(job_handle), wintypes.HANDLE(information.hProcess)
    ):
        kernel32.CloseHandle(wintypes.HANDLE(job_handle))
        job_handle = None
    process = WindowsProcessHandle(int(information.dwProcessId), int(information.hProcess), int(job_handle or 0))
    kernel32.ResumeThread.restype = wintypes.DWORD
    resumed = kernel32.ResumeThread(wintypes.HANDLE(information.hThread))
    error = ctypes.WinError() if resumed == 0xFFFFFFFF else None
    kernel32.CloseHandle(wintypes.HANDLE(information.hThread))
    if error is not None:
        process.terminate()
        process.close()
        raise error
    return process


def remove_legacy_proxy_auth_extension(account: dict[str, Any]) -> None:
    """Remove the retired plaintext credential helper created by older builds."""
    account_root = Path(account_runtime_profile(account)).resolve().parent
    extension_dir = (account_root / "proxy_auth_extension").resolve()
    if extension_dir.parent == account_root and extension_dir.name == "proxy_auth_extension" and extension_dir.is_dir():
        shutil.rmtree(extension_dir)


def browser_launch_args(account: dict[str, Any], browser: str, *, start_blank: bool = False) -> list[str]:
    """Build deterministic launch arguments for one isolated Flow account."""
    args = [
        browser,
        f"--remote-debugging-port={account_runtime_port(account)}",
        f"--user-data-dir={account_runtime_profile(account)}",
        "--remote-allow-origins=http://localhost",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--new-window",
        "--start-minimized",
        f"--window-position={BROWSER_WINDOW_LEFT},{BROWSER_WINDOW_TOP}",
        f"--window-size={BROWSER_WINDOW_WIDTH},{BROWSER_WINDOW_HEIGHT}",
        "--hide-crash-restore-bubble",
        "--disable-session-crashed-bubble",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=CalculateNativeWinOcclusion",
    ]
    proxy_server, _proxy_username, _proxy_password = account_proxy_runtime_config(account)
    if proxy_server:
        args.append(f"--proxy-server={proxy_server}")
    remove_legacy_proxy_auth_extension(account)
    # For a deferred launch, attach Playwright (including proxy authentication)
    # before the first navigation to Flow.
    args.append("about:blank" if start_blank or _proxy_username else FLOW_URL)
    return args


def open_browser(
    account: dict[str, Any], visible: bool = False, minimized: bool = False,
    *, stagger_launch: bool = True, check_session: bool = True, defer_flow_navigation: bool = False,
    hidden: bool = False,
) -> None:
    assert_isolated_account_runtime(account)
    with account_browser_lock(account):
        if ui_cleanup_active:
            raise FlowTaskError("Tool đang đóng các phiên trình duyệt", "STOPPED")
        if prompt_progress["active"]:
            raise RuntimeError("Đang tạo prompt, hãy chờ lượt hiện tại hoàn tất trước khi mở browser")
        _open_browser_locked(
            account, visible=visible, minimized=minimized, stagger_launch=stagger_launch,
            check_session=check_session, defer_flow_navigation=defer_flow_navigation, hidden=hidden,
        )


def desired_browser_desktop_mode(visible: bool = False, minimized: bool = False) -> str:
    if visible:
        return "VISIBLE"
    if minimized:
        return "MINIMIZED_TASKBAR"
    run_mode = getattr(flow_worker_slot, "browser_run_mode", None)
    if run_mode is None:
        run_mode = config["scheduler"].get("browser_run_mode", "hidden_desktop")
    return "MINIMIZED_TASKBAR" if run_mode == "minimized_taskbar" else "HIDDEN_DESKTOP"


def _open_browser_locked(
    account: dict[str, Any], visible: bool = False, minimized: bool = False,
    *, stagger_launch: bool = True, check_session: bool = True, defer_flow_navigation: bool = False,
    hidden: bool = False,
) -> None:
    raise_if_batch_stopped()
    desired_mode = "HIDDEN_DESKTOP" if hidden else desired_browser_desktop_mode(visible, minimized)
    hidden_desktop = desired_mode == "HIDDEN_DESKTOP"
    defer_flow_navigation = defer_flow_navigation and hidden_desktop and not check_session
    current_mode = str(account.get("desktop_mode", "CLOSED"))
    if managed_browser_alive(account) and ((current_mode == "HIDDEN_DESKTOP") != (desired_mode == "HIDDEN_DESKTOP")):
        # Windows cannot move an existing top-level window to another desktop.
        if not close_account_runtime(account):
            raise RuntimeError("Không đóng được browser ở desktop cũ để chuyển chế độ hiển thị")
    if defer_flow_navigation and managed_browser_alive(account):
        enforce_browser_display_mode(account, desired_mode)
        return
    # Reuse a healthy Playwright-managed browser. If it has no Flow tab, navigate one of its
    # existing page targets instead of launching a duplicate profile.
    try:
        if not managed_browser_alive(account):
            raise RuntimeError("Profile riêng của account chưa chạy")
        current_targets = targets(account)
        if not current_targets:
            raise RuntimeError("Trình duyệt chưa có trang nào")
        if not any(is_flow_session_url(item.get("url", "")) for item in current_targets if item.get("type") == "page"):
            page = next((item for item in current_targets if item.get("type") == "page"), None)
            if page:
                account["main_target_id"] = str(page.get("id", ""))
                controller = PlaywrightFlowController(account, require_flow=False)
                try:
                    controller.navigate(FLOW_URL)
                finally:
                    controller.close()
                navigation_deadline = time.time() + startup_time_left(30)
                while time.time() < navigation_deadline:
                    raise_if_batch_stopped()
                    try:
                        flow_target(account)
                        break
                    except Exception:
                        time.sleep(0.5)
                else:
                    raise RuntimeError("Tab Flow chưa tải xong")
        keep_one_flow_tab(account)
        if check_session:
            refresh_account(account)
        enforce_browser_display_mode(account, desired_mode)
        if desired_mode == "VISIBLE":
            assign_account_taskbar_group(account)
        return
    except Exception as reuse_error:
        if isinstance(reuse_error, BrowserDisplayError):
            raise
        # A temporary CDP/page failure is not evidence that the browser died.
        # Reconnect to this profile; never kill/relaunch a live session here.
        if managed_browser_alive(account):
            reconnect_generation_browser(account)
            enforce_browser_display_mode(account, desired_mode)
            return
        if isinstance(reuse_error, FlowTaskError):
            raise

    # Only a confirmed stopped browser may be launched again, using its
    # original profile. An existing runtime clone is never a launch target.
    if account.get("helper_profile_dir"):
        raise RuntimeError("Profile tạm còn tồn tại; hãy đóng phiên cũ và mở lại profile gốc")
    browser = account.get("browser_exe") or find_chrome()
    account["browser_exe"] = browser
    Path(account_runtime_profile(account)).mkdir(parents=True, exist_ok=True)
    args = browser_launch_args(account, browser, start_blank=defer_flow_navigation)
    startupinfo = None
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        # Taskbar mode never starts with SW_HIDE or DWM cloak.
        startupinfo.wShowWindow = 7 if desired_mode == "MINIMIZED_TASKBAR" else 1
    # Normal generation startup remains staggered. Refresh All uses its own
    # bounded three-profile pool, so the five-second generation delay would
    # defeat the purpose of that fast health check.
    if stagger_launch:
        wait_for_browser_launch_slot()
    if hidden_desktop:
        try:
            process = create_process_on_hidden_desktop(args)
        except Exception as exc:
            account.update(desktop_mode="CLOSED", window_verified=False)
            raise BrowserDisplayError(f"Không mở được desktop ẩn; không chuyển sang Taskbar: {exc}") from exc
    if not hidden_desktop:
        process = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, startupinfo=startupinfo
        )
    runtime_processes[int(account["id"])] = process
    account["pid"] = process.pid
    account["desktop_mode"] = (
        "HIDDEN_DESKTOP" if hidden_desktop else
        ("TASKBAR_STARTING" if desired_mode == "MINIMIZED_TASKBAR" else "VISIBLE")
    )
    if account.get("helper_profile_dir"):
        account["helper_pid"] = process.pid
    browser_name = next((item["name"] for item in available_browsers() if item["key"] == account.get("browser_key")), "trình duyệt")
    profile_mode = "runtime clone" if account.get("helper_profile_dir") else "persistent profile"
    add_log(f"{account['name']}: đã mở {browser_name} ({profile_mode}, Playwright)")
    if getattr(project_startup, "deadline", None) is not None:
        project_startup.deadline = time.monotonic() + PROJECT_STARTUP_SECONDS
    deadline = time.time() + startup_time_left(60)
    last_error = "Playwright chưa kết nối"
    navigation_started = False
    while time.time() < deadline:
        raise_if_batch_stopped()
        if process.poll() is not None:
            last_error = f"Trình duyệt đã thoát với mã {process.returncode}"
            exited_process = runtime_processes.pop(int(account["id"]), None)
            if isinstance(exited_process, WindowsProcessHandle):
                exited_process.close()
            account.update(pid=0, desktop_mode="CLOSED")
            owner = locked_profile_owner(account) if not account.get("helper_profile_dir") else None
            if (owner and config.get("scheduler", {}).get("allow_locked_profile_clone", True)
                    and not account.get("needs_check") and account.get("status") not in {"LOGIN", "VERIFY"}):
                clone = prepare_runtime_profile_clone(account)
                add_log(f"{account['name']}: xác nhận PID {owner} giữ profile gốc; mở profile tạm {clone}")
                report_flow_event("profile_clone", int(account["id"]), owner_pid=owner)
                return _open_browser_locked(
                    account, visible=visible, minimized=minimized,
                    stagger_launch=stagger_launch, check_session=check_session,
                    defer_flow_navigation=defer_flow_navigation,
                )
            last_error += "; chưa xác định nguyên nhân thoát; không tạo bản sao profile"
            break
        try:
            current_targets = targets(account)
            if defer_flow_navigation:
                if not any(
                    item.get("type") == "page" and
                    (item.get("url") == "about:blank" or is_flow_session_url(item.get("url", "")))
                    for item in current_targets
                ):
                    raise RuntimeError("Chrome chưa có tab để Playwright kết nối")
                enforce_browser_display_mode(account, desired_mode)
                save_config()
                return
            flow_pages = [item for item in current_targets if item.get("type") == "page" and is_flow_session_url(item.get("url", ""))]
            if not flow_pages:
                page = next((item for item in current_targets if item.get("type") == "page"), None)
                if page and not navigation_started:
                    account["main_target_id"] = str(page.get("id", ""))
                    controller = PlaywrightFlowController(account, require_flow=False)
                    try:
                        controller.navigate(FLOW_URL)
                    finally:
                        controller.close()
                    navigation_started = True
                raise RuntimeError("Đang mở Flow trên đúng profile")
            keep_one_flow_tab(account)
            if check_session:
                refresh_account(account)
            enforce_browser_display_mode(account, desired_mode)
            if desired_mode == "VISIBLE":
                assign_account_taskbar_group(account)
            save_config()
            return
        except Exception as exc:
            if isinstance(exc, BrowserDisplayError):
                raise
            last_error = str(exc)
        time.sleep(0.5)
    detail = "Chrome chưa sẵn sàng" if defer_flow_navigation else "Không kết nối được trình duyệt/Playwright"
    account.update(status="OFFLINE", detail=f"{detail}: {last_error}")
    save_config()
    raise RuntimeError(account["detail"])


def poll_flow_account_state(controller: Any, timeout: float = 20.0, interval: float = 0.5) -> dict[str, Any]:
    """Wait until Flow's SPA exposes an authoritative account state."""
    deadline = time.monotonic() + startup_time_left(timeout)
    last_state: dict[str, Any] = {}
    login_since: float | None = None
    login_samples = 0
    reopened_flow = False
    while True:
        last_state = controller.eval(FLOW_ACCOUNT_STATE_JS) or {}
        # A hydrated project/account UI or a visible challenge is decisive.
        # LOGIN is deliberately delayed because the sign-in UI can briefly
        # appear while Flow restores an existing Google session.
        if last_state.get("proxyIssue") or last_state.get("verificationRequired") or last_state.get("authenticated"):
            return last_state
        now = time.monotonic()
        if last_state.get("flowAbout") and last_state.get("documentReady") and not reopened_flow:
            reopened_flow = True
            controller.navigate(FLOW_URL)
            deadline = min(deadline, time.monotonic() + startup_time_left(timeout))
            login_since = None
            login_samples = 0
            continue
        if last_state.get("loginRequired") and last_state.get("documentReady"):
            if login_since is None:
                login_since = now
            login_samples += 1
            if login_samples >= 3 and now - login_since >= 10:
                return last_state
        else:
            login_since = None
            login_samples = 0
        if now >= deadline:
            if last_state.get("loginRequired"):
                return {**last_state, "loginRequired": False}
            return last_state
        time.sleep(interval)


def refresh_account(account: dict[str, Any]) -> None:
    profile_email = read_profile_email(account)
    if profile_email:
        set_account_email(account, profile_email)
    try:
        target = flow_target(account)
        target_url = str(target.get("url", ""))
        controller = open_flow_controller(account, target)
        try:
            page_state = poll_flow_account_state(controller)
        finally:
            controller.close()
        live_url = str(page_state.get("url") or target_url)
        live_url_folded = live_url.casefold()
        detected_email = str(page_state.get("email", "")).strip().lower()
        if detected_email:
            set_account_email(account, detected_email)
        if page_state.get("proxyIssue") and account.get("proxy"):
            require_account_check(
                account, "PROXY_ERROR",
                f"LỖI PROXY — {page_state.get('proxyDetail') or 'không kết nối hoặc xác thực được proxy'}",
                status="PROXY",
            )
        elif any(token in live_url_folded for token in ("challenge", "captcha")) or page_state.get("verificationRequired"):
            require_account_check(
                account, "HUMAN_REQUIRED",
                "CẦN KIỂM TRA — Flow yêu cầu xác minh tài khoản", status="VERIFY",
            )
        elif page_state.get("authenticated"):
            cooldown_remaining = max(0, int(float(account.get("cooldown_until", 0)) - time.time()))
            engine_label = str(account.get("control_engine", "PLAYWRIGHT"))
            detail = (
                f"{engine_label} đã kết nối — account còn nghỉ {cooldown_remaining} giây"
                if cooldown_remaining else
                f"{engine_label} đã kết nối — Google Flow sẵn sàng"
            )
            account["status"] = "READY"
            # A lightweight connection refresh proves that the Google session
            # exists, but it does not disprove a saved Flow warning. Preserve
            # the yellow reason until the strict live health check succeeds.
            if not account.get("needs_check"):
                account["detail"] = detail
            if not cooldown_remaining:
                account["cooldown_until"] = 0.0
        elif page_state.get("loginRequired"):
            if not detected_email and not profile_email:
                account["name"] = unknown_account_name(account)
            require_account_check(
                account, "LOGIN_REQUIRED", "CẦN ĐĂNG NHẬP — Google Flow yêu cầu đăng nhập", status="LOGIN"
            )
        else:
            require_account_check(
                account, "ACCOUNT_STATE_UNKNOWN",
                "CẦN KIỂM TRA — Flow đã mở nhưng chưa đọc được trạng thái phiên",
                status="OFFLINE",
            )
    except Exception as exc:
        proxy_detail = proxy_error_detail(exc) if account.get("proxy") else ""
        if proxy_detail:
            require_account_check(
                account, "PROXY_ERROR", f"LỖI PROXY — {proxy_detail}", status="PROXY"
            )
        elif account.get("status") == "READY" and not account.get("needs_check"):
            account["detail"] = "Đã liên kết — trình duyệt đang tắt, sẵn sàng khi có nhiệm vụ"
        elif not account.get("needs_check"):
            require_account_check(
                account, "TECHNICAL", f"CẦN KIỂM TRA — không kiểm tra được phiên Flow: {exc}", status="OFFLINE"
            )


ACCOUNT_EMAIL_JS = r"""(() => {
 const email=/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/i;
 const selectors=['[data-email]','[aria-label*="@"]','[title*="@"]','a[href*="SignOutOptions"]'];
 for(const selector of selectors){
   for(const node of document.querySelectorAll(selector)){
     const values=[node.getAttribute('data-email'),node.getAttribute('aria-label'),node.getAttribute('title'),node.textContent];
     for(const value of values){const match=(value||'').match(email);if(match)return match[0].toLowerCase();}
   }
 }
 const html=document.documentElement.innerHTML;
 const keyed=html.match(/["'](?:email|emailAddress)["']\s*:\s*["']([^"']+@[^"']+)["']/i);
 return keyed ? keyed[1].toLowerCase() : '';
})()"""

FLOW_ACCOUNT_STATE_JS = r"""(() => {
 const visible=e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden'&&Number(s.opacity||1)>0&&!e.closest('[aria-hidden="true"]')};
 const controls=[...document.querySelectorAll('button,a,[role="button"]')].filter(visible)
   .map(e=>((e.innerText||e.textContent||e.getAttribute('aria-label')||'').trim().toLowerCase()));
 const loginControl=controls.some(t=>t==='sign in'||t.includes('sign in with google')||t==='đăng nhập'||t.includes('đăng nhập bằng google'));
 // Never scan document.body here: Flow keeps hidden/stale text in the DOM and
 // that used to mark every healthy account as HUMAN_REQUIRED after a prompt.
  const issuePatterns=['verify you are human','xác minh bạn là người',"confirm you're not a robot",
    'complete the captcha','hoàn thành captcha'];
 const captchaFrame=[...document.querySelectorAll('iframe[src*="captcha" i],iframe[title*="captcha" i]')].find(visible);
 const issueNodes=[...document.querySelectorAll('[role="alert"],[role="dialog"]')]
   .filter(visible);
 const issueText=issueNodes.map(e=>((e.innerText||e.textContent||e.getAttribute('aria-label')||e.getAttribute('title')||'').toLowerCase())).join('\n');
 const challengeUrl=/\/challenge(?:\/|\?|$)|captcha/i.test(location.href);
 const loginUrl=location.hostname==='accounts.google.com'&&!challengeUrl;
 const flowAbout=location.hostname==='flow.google.com'&&/^\/about\/?$/i.test(location.pathname);
  const loginRequired=loginUrl||(!flowAbout&&loginControl);
 // A normal Google footer says the site is "protected by reCAPTCHA". It is
 // informational and must not quarantine an otherwise authenticated account.
 const verificationRequired=challengeUrl||Boolean(captchaFrame)||issuePatterns.some(p=>issueText.includes(p));
 const email=/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/i;
 const selectors=['[data-email]','[aria-label*="@"]','[title*="@"]','a[href*="SignOutOptions"]'];
 let found='';
 for(const selector of selectors){for(const node of document.querySelectorAll(selector)){
   const values=[node.getAttribute('data-email'),node.getAttribute('aria-label'),node.getAttribute('title'),node.textContent];
   for(const value of values){const match=(value||'').match(email);if(match){found=match[0].toLowerCase();break}}
   if(found)break;
 }if(found)break}
 const hasComposer=[...document.querySelectorAll('div.ProseMirror[contenteditable="true"],[contenteditable="true"][role="textbox"],textarea')].some(visible);
 const hasNewProject=controls.some(t=>t.includes('new project')||t.includes('dự án mới'));
 const usableNewProject=[...document.querySelectorAll('button,a,[role="button"]')].some(e=>{
   if(!visible(e)||e.disabled||e.getAttribute('aria-disabled')==='true')return false;
   const text=((e.getAttribute('aria-label')||'')+' '+(e.innerText||e.textContent||'')).trim().toLowerCase();
   return e.matches('button.new-project-button')||text.includes('new project')||
     text.includes('dự án mới')||(text.startsWith('add')&&e.getBoundingClientRect().height>80);
 });
 const flowPage=location.hostname==='flow.google.com'||(location.hostname==='labs.google'&&location.pathname.includes('/tools/flow'));
 const signedInAccount=[...document.querySelectorAll('[data-email],[aria-label*="@"],[title*="@"],a[href*="SignOutOptions"],button[aria-label],a[aria-label],[role="button"][aria-label]')]
   .filter(visible).some(node=>{
     const label=[node.getAttribute('aria-label'),node.getAttribute('title'),node.getAttribute('data-email')].filter(Boolean).join(' ');
     return /@|google account|tài khoản google/i.test(label)||Boolean(node.matches('a[href*="SignOutOptions"]'));
   });
   const authenticated=flowPage&&!flowAbout&&!loginRequired&&!verificationRequired&&(hasComposer||hasNewProject||signedInAccount);
  const errorPage=/^(chrome-error|edge-error):/i.test(location.href);
  const errorText=errorPage?(((document.title||'')+' '+(document.body?.innerText||'')).slice(0,5000).toLowerCase()):'';
  const proxyPatterns=['err_proxy_connection_failed','err_tunnel_connection_failed','proxy authentication required',
    '407 proxy','requires a username and password','proxy connection failed','proxy server is refusing connections',
    'không thể kết nối với máy chủ proxy'];
  const proxyDetail=proxyPatterns.find(pattern=>errorText.includes(pattern))||'';
  const proxyIssue=Boolean(proxyDetail);
   return {loginRequired,verificationRequired,authenticated,email:found,url:location.href,proxyIssue,proxyDetail,
     documentReady:document.readyState==='complete',textLength:issueText.length,hasComposer,hasNewProject,flowAbout,
     workspaceReady:flowPage&&!flowAbout&&(hasComposer||usableNewProject)};
})()"""


EMAIL_PATTERN = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)


def profile_primary_email(payload: dict[str, Any]) -> str:
    """Read only Chromium's authoritative signed-in account_info field."""
    containers = [
        payload.get("account_info"),
        payload.get("profile", {}).get("account_info") if isinstance(payload.get("profile"), dict) else None,
        payload.get("signin", {}).get("account_info") if isinstance(payload.get("signin"), dict) else None,
    ]
    for container in containers:
        if not isinstance(container, list):
            continue
        for item in container:
            if not isinstance(item, dict):
                continue
            match = EMAIL_PATTERN.search(str(item.get("email", "")))
            if match:
                return match.group(0).lower()
    return ""


def read_profile_email(account: dict[str, Any]) -> str:
    """Read the Google identity persisted by Chrome for this isolated profile."""
    profile_root = Path(account.get("profile_dir", ""))
    candidates = [profile_root / "Default" / "Preferences", profile_root / "Preferences"]
    candidates.extend(sorted(profile_root.glob("Profile */Preferences")))
    candidates.append(profile_root / "Local State")
    for path in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        email = profile_primary_email(payload)
        if email:
            return email
    return ""


def unknown_account_name(account: dict[str, Any]) -> str:
    return f"Account {int(account['id'])} — chưa xác định Gmail"


def account_visible_name(account: dict[str, Any]) -> str:
    return (
        str(account.get("label", "")).strip()
        or str(account.get("email", "")).strip().lower()
        or unknown_account_name(account)
    )


def set_account_email(account: dict[str, Any], email: str) -> None:
    email = email.strip().lower()
    if email and (email != account.get("email") or account.get("name") != account_visible_name(account)):
        account["email"] = email
        account["name"] = account_visible_name(account)
        save_config()
        add_log(f"Đã nhận diện tài khoản Google: {email}")


def sync_profile_account_names() -> int:
    """Refresh visible names from disk when the backend starts."""
    changed = 0
    for account in config.get("accounts", []):
        email = read_profile_email(account)
        if email:
            visible_name = str(account.get("label", "")).strip() or email
            if email != account.get("email") or visible_name != account.get("name"):
                account["email"] = email
                account["name"] = visible_name
                changed += 1
        elif account.get("status") == "LOGIN" and not str(account.get("label", "")).strip():
            account["email"] = ""
            account["name"] = unknown_account_name(account)
            changed += 1
    if changed:
        save_config()
        add_log(f"Đã cập nhật tên Gmail cho {changed} account từ hồ sơ Chrome")
    return changed


sync_profile_account_names()


def update_account_email(account: dict[str, Any], target: dict[str, Any]) -> None:
    """Use the signed-in Google email as the account's visible name."""
    controller = open_flow_controller(account, target)
    email = ""
    try:
        email = str(controller.eval(ACCOUNT_EMAIL_JS) or "").strip().lower()
        if not email:
            for node in controller.accessibility_nodes():
                role = str(node.get("role", {}).get("value", "")).lower()
                if role not in {"button", "link", "image"}:
                    continue
                values = [
                    node.get("name", {}).get("value", ""),
                    node.get("description", {}).get("value", ""),
                    node.get("value", {}).get("value", ""),
                ]
                match = EMAIL_PATTERN.search(" ".join(map(str, values)))
                if match:
                    email = match.group(0).lower()
                    break
    except Exception:
        pass
    finally:
        controller.close()
    if email:
        set_account_email(account, email)


EDITOR_SELECTOR = 'div.ProseMirror[contenteditable="true"], [contenteditable="true"][role="textbox"], [contenteditable="plaintext-only"], [role="textbox"]:not(input):not(textarea), textarea'

FLOW_MODELS = {
    "auto": "",
    "nano-banana-2-lite": "Nano Banana 2 Lite",
    "nano-banana-2": "Nano Banana 2",
    "nano-banana-pro": "Nano Banana Pro",
}
FLOW_ASPECT_RATIOS = {"auto", "16:9", "4:3", "1:1", "3:4", "9:16"}


FLOW_SETTING_POINT_JS = r"""((kind, wanted) => {
 const visible=e=>{if(!e)return false;const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>10&&r.height>10&&s.display!=='none'&&s.visibility!=='hidden'&&Number(s.opacity||1)>0};
 const text=e=>((e.getAttribute?.('aria-label')||'')+' '+(e.getAttribute?.('data-value')||'')+' '+(e.id||'')+' '+(e.innerText||e.textContent||'')).replace(/\s+/g,' ').trim();
 const all=[...document.querySelectorAll('button,[role="button"],[role="combobox"],[role="menuitem"],[role="menuitemradio"],[role="radio"],[role="option"],[role="tab"]')].filter(visible);
 let candidates=[];
  if(kind==='control') candidates=all.filter(e=>/Nano Banana|Imagen|Veo|Gemini|crop_|16:9|9:16|1:1|4:3|3:4|1x|x2|x3|x4|×1|×2|×3|×4/i.test(text(e)));
 if(kind==='image') candidates=all.filter(e=>/^(Hình ảnh|Image)$/i.test(text(e))||(/Hình ảnh|Image/i.test(text(e))&&!/Video|Veo/i.test(text(e))));
 if(kind==='model-dropdown') candidates=all.filter(e=>/Nano Banana|Imagen/i.test(text(e))&&!/crop_|16:9|9:16|1x|x2|x3|x4/i.test(text(e)));
 if(kind==='model') {
   const escaped=String(wanted).replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
   const exact=new RegExp('^\\s*'+escaped+'\\s*$','i');
   candidates=all.filter(e=>exact.test(text(e))||text(e).toLowerCase().includes(String(wanted).toLowerCase()));
 }
  if(kind==='aspect') {
   const token=String(wanted).replace(':','_');
    candidates=all.filter(e=>text(e).includes(wanted)||text(e).toLowerCase().includes('aspect_ratio_'+token)||text(e).toLowerCase().includes('crop_'+token));
  }
  if(kind==='outputs') {
    const token=String(wanted);
    candidates=all.filter(e=>{
      const value=text(e).toLowerCase().replace(/\s+/g,'');
      return value===token||value==='x'+token||value===token+'x'||value==='×'+token||value===token+'×'||value.includes('outputs_'+token)||
        value.includes('output_'+token)||value.includes(token+'images')||value.includes(token+'ảnh');
    });
  }
 if(!candidates.length)return {ok:false,detail:'Không tìm thấy điều khiển '+kind+' '+wanted};
 candidates.sort((a,b)=>{const ar=a.getBoundingClientRect(),br=b.getBoundingClientRect();return (ar.width*ar.height)-(br.width*br.height)||br.bottom-ar.bottom});
 const e=candidates[0],r=e.getBoundingClientRect();
 return {ok:true,x:r.left+r.width/2,y:r.top+r.height/2,text:text(e).slice(0,160)};
})(%s,%s)"""


FLOW_ACTIVE_PREFERENCE_JS = r"""((kind, wanted) => {
 const visible=e=>{if(!e)return false;const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>8&&r.height>8&&s.display!=='none'&&s.visibility!=='hidden'&&Number(s.opacity||1)>0};
 const text=e=>((e?.getAttribute?.('aria-label')||'')+' '+(e?.getAttribute?.('data-value')||'')+' '+(e?.id||'')+' '+(e?.innerText||e?.textContent||'')).replace(/\s+/g,' ').trim();
 const editors=[...document.querySelectorAll('div.ProseMirror[contenteditable="true"], [contenteditable="true"][role="textbox"], [contenteditable="plaintext-only"], [role="textbox"]:not(input):not(textarea), textarea')].filter(visible);
 const editor=editors[editors.length-1]||null;
 let root=editor;
 for(let node=editor?.parentElement,depth=0;node&&depth<8;node=node.parentElement,depth++){
   const r=node.getBoundingClientRect();
   const controls=[...node.querySelectorAll('button,[role="button"],[role="combobox"]')].filter(visible);
   if(r.width>300&&r.height<520&&controls.some(e=>/Nano Banana|Imagen|Veo|Gemini|1x|x1|x2|x3|x4|16:9|9:16|1:1|4:3|3:4/i.test(text(e)))){root=node;break;}
 }
 const scope=root||document;
 const controls=[...scope.querySelectorAll('button,[role="button"],[role="combobox"]')].filter(visible);
 const current=controls.map(text).join(' ');
 const compact=current.toLowerCase().replace(/\s+/g,'');
 const value=String(wanted||'').trim();
 let active=false;
 if(kind==='outputs') active=compact.includes('x'+value)||compact.includes(value+'x')||compact.includes('×'+value)||compact.includes(value+'×');
 if(kind==='model') active=current.toLowerCase().includes(value.toLowerCase());
 if(kind==='aspect') active=compact.includes(value.toLowerCase())||compact.includes(('crop_'+value.replace(':','_')).toLowerCase());
 return {active,current:current.slice(0,240)};
})(%s,%s)"""


def flow_preference_active(controller: Any, kind: str, value: str) -> bool:
    state = controller.eval(FLOW_ACTIVE_PREFERENCE_JS % (json.dumps(kind), json.dumps(value))) or {}
    return bool(state.get("active"))


def click_flow_setting(controller: Any, kind: str, value: str = "") -> bool:
    point = controller.eval(FLOW_SETTING_POINT_JS % (json.dumps(kind), json.dumps(value))) or {}
    if not point.get("ok"):
        return False
    x, y = float(point["x"]), float(point["y"])
    for event_type in ("move", "down", "up"):
        controller.dispatch_mouse_event(event_type, x, y)
    time.sleep(0.45)
    return True


def configure_flow_preferences(controller: Any) -> None:
    """Apply model, aspect ratio and the requested 1-4 Flow outputs."""
    scheduler = config.get("scheduler", {})
    model_key = str(scheduler.get("flow_model", "auto"))
    aspect_ratio = str(scheduler.get("aspect_ratio", "auto"))
    images_per_prompt = max(1, min(4, int(scheduler.get("images_per_prompt", 1) or 1)))
    model_label = FLOW_MODELS.get(model_key, "")

    model_ready = not model_label or flow_preference_active(controller, "model", model_label)
    aspect_ready = aspect_ratio == "auto" or flow_preference_active(controller, "aspect", aspect_ratio)
    # Flow defaults to one output. Some current Flow layouts do not render an
    # explicit ``1x`` chip, so requiring that chip turns healthy accounts into
    # PREPARE_FAILED before the extension ever receives the prompt. Multi-output
    # requests remain strict because they do require an explicit UI selection.
    outputs_ready = images_per_prompt == 1 or flow_preference_active(
        controller, "outputs", str(images_per_prompt)
    )
    if model_ready and aspect_ready and outputs_ready:
        return

    if not click_flow_setting(controller, "control"):
        raise RuntimeError("Không mở được bảng cài đặt model/tỷ lệ Flow")
    click_flow_setting(controller, "image")
    if model_label and not model_ready:
        # The model list is a nested dropdown inside Flow's image settings.
        if not click_flow_setting(controller, "model-dropdown"):
            if not flow_preference_active(controller, "model", model_label):
                raise RuntimeError("Không mở được danh sách model Flow")
        if not click_flow_setting(controller, "model", model_label):
            if not flow_preference_active(controller, "model", model_label):
                raise RuntimeError(f"Không chọn được model {model_label}")
    if aspect_ratio != "auto" and not aspect_ready:
        # Selecting a model can close the settings popup, so open it again.
        click_flow_setting(controller, "control")
        if not click_flow_setting(controller, "aspect", aspect_ratio):
            if not flow_preference_active(controller, "aspect", aspect_ratio):
                raise RuntimeError(f"Không chọn được tỷ lệ {aspect_ratio}")
    # Flow exposes the output count in the same image settings menu. Selecting
    # a model/aspect may close the popup, so locate the control again.
    if images_per_prompt > 1 and not outputs_ready:
        click_flow_setting(controller, "control")
        if not click_flow_setting(controller, "outputs", str(images_per_prompt)):
            # Flow closes the menu immediately after a successful selection.
            # Treat the already-active x1/x2/x3/x4 chip as authoritative.
            if not flow_preference_active(controller, "outputs", str(images_per_prompt)):
                raise RuntimeError(f"Không chọn được {images_per_prompt} output trên Flow")
    controller.dispatch_key_event("down", "Escape")
    controller.dispatch_key_event("up", "Escape")


GENERATION_STATE_JS = r"""(() => {
 const visible=e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden'&&Number(s.opacity||1)>0&&!e.closest('[aria-hidden="true"]')};
 const media=[...document.querySelectorAll('img,video,canvas')].filter(e=>{
   if(!visible(e))return false;
   const r=e.getBoundingClientRect();
   const w=e.naturalWidth||e.videoWidth||e.width||r.width;
   const h=e.naturalHeight||e.videoHeight||e.height||r.height;
   const loaded=e.tagName!=='IMG'||e.complete;
   return loaded&&w>=512&&h>=512&&r.width>=120&&r.height>=120;
 });
  const results=media.map((e,i)=>{const r=e.getBoundingClientRect();const url=e.currentSrc||e.src||e.poster||'';
    const tagIndex=[...document.querySelectorAll(e.tagName.toLowerCase())].indexOf(e);
    return {key:url||('canvas:'+i+':'+e.width+'x'+e.height),url,tag:e.tagName,
      mediaIndex:i,tagIndex,naturalWidth:e.naturalWidth||e.videoWidth||e.width||0,
      naturalHeight:e.naturalHeight||e.videoHeight||e.height||0,
      x:r.left+scrollX,y:r.top+scrollY,width:r.width,height:r.height};});
  const resultKeys=results.map(x=>x.key);
 const percentages=[...document.querySelectorAll('span,div,p')].filter(e=>{
   const text=e.children.length===0?(e.textContent||'').trim():'';
   return /^\d{1,3}%$/.test(text)&&visible(e);
 }).map(e=>parseInt((e.textContent||'').trim(),10))
   .filter(n=>n>=0&&n<100);
 const errorPatterns=['something went wrong','couldn\u2019t generate',"couldn't generate",'failed to generate',
   'generation failed','error generating','try again','th\u1eed l\u1ea1i','kh\u00f4ng th\u1ec3 t\u1ea1o','\u0111\u00e3 x\u1ea3y ra l\u1ed7i'];
  const errorNodes=[...document.querySelectorAll('[role="alert"],[aria-live="assertive"],[class*="error"],button')]
    .filter(e=>visible(e)&&errorPatterns.some(p=>((e.innerText||e.textContent||e.getAttribute('aria-label')||'').toLowerCase()).includes(p)));
  const errors=errorNodes.map(e=>((e.innerText||e.textContent||e.getAttribute('aria-label')||'').trim().slice(0,200)));
  // Scan direct text nodes rather than reading innerText from every div. The
  // old all-div scan repeatedly forced layout on Flow's large project DOM and
  // could block browser automation for more than ten seconds before Generate was clicked.
  const hardIssuePatterns=['verify you are human','xác minh bạn là người',"confirm you're not a robot",
    'complete the captcha','hoàn thành captcha'];
  const retryIssuePatterns=['unusual activity','suspicious activity','hoạt động bất thường',
    'browser extensions that modify the page','tiện ích trình duyệt sửa đổi trang'];
  // Match complete failure phrases, not informational balance text such as
  // "50 daily Google Flow credits". This mirrors Flow's actual quota errors.
  const limitIssuePatterns=['imagine quota exhausted','quota exhausted','out of credits','not enough credits',
    'usage limit','limit reached','reached your limit','weekly limit','daily limit reached','monthly limit reached',
    'rate limit exceeded','too many requests','resource exhausted','hết quota','hết lượt',
    'đã đạt giới hạn','giới hạn hàng tuần','tăng giới hạn'];
  const loginIssuePatterns=['sign in to continue','đăng nhập để tiếp tục'];
  const issuePatterns=[...hardIssuePatterns,...retryIssuePatterns,...limitIssuePatterns,...loginIssuePatterns];
  const rawIssues=[];
  const issueKind=text=>loginIssuePatterns.some(p=>text.includes(p))?'LOGIN_REQUIRED':
    (hardIssuePatterns.some(p=>text.includes(p))?'HUMAN_REQUIRED':
      (retryIssuePatterns.some(p=>text.includes(p))?'ABNORMAL_ACTIVITY':
        (limitIssuePatterns.some(p=>text.includes(p))?'COOLDOWN':'')));
  const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
  let textNode,scanned=0;
  while((textNode=walker.nextNode())&&scanned++<20000){
    const text=(textNode.nodeValue||'').trim().toLowerCase();
    const parent=textNode.parentElement;
    if(text&&text.length<=700&&parent&&!parent.closest('[contenteditable="true"]')&&
       issuePatterns.some(p=>text.includes(p))&&visible(parent)){
      rawIssues.push({text:text.slice(0,500),kind:issueKind(text)});
    }
  }
  const occurrence=new Map();
  const accountIssues=rawIssues.map(item=>{
    const base=item.kind+':'+item.text.replace(/\s+/g,' ').trim();
    const ordinal=occurrence.get(base)||0;occurrence.set(base,ordinal+1);
    return {...item,key:base+'#'+ordinal};
  });
  const captchaFrame=[...document.querySelectorAll('iframe[src*="captcha" i],iframe[title*="captcha" i]')].find(visible);
  const loginUrl=/accounts\.google\.com/i.test(location.href);
  const challengeUrl=/\/challenge(?:\/|\?|$)|captcha/i.test(location.href);
  const accountIssueImmediate=Boolean(loginUrl||challengeUrl||captchaFrame);
  const immediateKind=loginUrl?'LOGIN_REQUIRED':((challengeUrl||captchaFrame)?'HUMAN_REQUIRED':'');
  const immediateText=loginUrl?'Flow yêu cầu đăng nhập lại':
    ((challengeUrl||captchaFrame)?((captchaFrame?.getAttribute('title')||captchaFrame?.getAttribute('src')||'captcha').trim().toLowerCase()):'');
  const firstIssue=accountIssues[0]||null;
  const accountIssue=accountIssueImmediate||Boolean(firstIssue);
  const accountIssueKind=immediateKind||(firstIssue?.kind||'');
  const accountIssueDetail=immediateText||(firstIssue?.text||'');
  return {resultCount:media.length,resultKeys,results,progressPercent:percentages.length?Math.max(...percentages):null,
    busy:percentages.length>0,errors,errorKeys:errors.map((x,i)=>x.toLowerCase()+':'+i),
    error:errors.length>0,errorDetail:errors[0]||'',accountIssue,accountIssueImmediate,accountIssueKind,
    accountIssueKeys:accountIssues.map(item=>item.key),accountIssues,
    accountIssueDetail:accountIssue?(accountIssueDetail.slice(0,200)||'Flow yêu cầu kiểm tra tài khoản'):''};
})()"""


def verify_linked_flow_account(account: dict[str, Any]) -> tuple[bool, str]:
    """Manual Open/Refresh only needs a visibly signed-in Flow session."""
    target = flow_target(account)
    controller = open_flow_controller(account, target)
    try:
        state = poll_flow_account_state(controller)
    finally:
        controller.close()
    if state.get("email"):
        set_account_email(account, str(state["email"]).strip().lower())
    if state.get("authenticated") and not any(
        state.get(key) for key in ("loginRequired", "verificationRequired", "proxyIssue")
    ):
        with lock:
            if batch_account_pool is not None and (
                int(account.get("batch_technical_failures", 0)) >= MAX_BATCH_TECHNICAL_FAILURES
            ):
                return True, "Phiên Flow đã đăng nhập; account đang nghỉ đến hết batch do lỗi kỹ thuật"
            clear_account_check(account)
            if int(account["id"]) not in batch_available_accounts:
                account.update(runtime_state="STANDBY", cooldown_until=0.0)
            account.update(status="READY", detail="Đã đăng nhập Google Flow — READY")
        return True, account["detail"]
    # Reuse the same snapshot so a failed check retains its actual diagnosis.
    if state.get("proxyIssue") and account.get("proxy"):
        issue, status, detail = "PROXY_ERROR", "PROXY", "LỖI PROXY — " + str(state.get("proxyDetail") or "Không kết nối được proxy")
    elif state.get("verificationRequired"):
        issue, status, detail = "HUMAN_REQUIRED", "VERIFY", "CẦN KIỂM TRA — Flow yêu cầu xác minh tài khoản"
    elif state.get("loginRequired"):
        issue, status, detail = "LOGIN_REQUIRED", "LOGIN", "CẦN ĐĂNG NHẬP — chưa đăng nhập Google Flow"
    else:
        issue, status, detail = "ACCOUNT_STATE_UNKNOWN", "OFFLINE", "CẦN KIỂM TRA — chưa nhận diện được giao diện Flow đã đăng nhập"
    require_account_check(account, issue, detail, status=status)
    return False, detail


def verify_live_flow_account(account: dict[str, Any], *, acknowledge: bool = False) -> tuple[bool, str]:
    """Strictly verify the live Flow page before clearing CẦN KIỂM TRA."""
    target = flow_target(account)
    controller = open_flow_controller(account, target)
    try:
        page_state = poll_flow_account_state(controller)
        detected_email = str(page_state.get("email", "")).strip().lower()
        if detected_email:
            set_account_email(account, detected_email)
        if page_state.get("proxyIssue") and account.get("proxy"):
            require_account_check(
                account, "PROXY_ERROR",
                f"LỖI PROXY — {page_state.get('proxyDetail') or 'không kết nối hoặc xác thực được proxy'}",
                status="PROXY",
            )
            return False, account["detail"]
        if page_state.get("verificationRequired"):
            require_account_check(
                account, "VERIFY", "CẦN KIỂM TRA — Flow yêu cầu xác minh tài khoản", status="VERIFY"
            )
            return False, account["detail"]
        if page_state.get("loginRequired"):
            require_account_check(
                account, "LOGIN_REQUIRED", "CẦN ĐĂNG NHẬP — chưa xác nhận được phiên Google Flow", status="LOGIN"
            )
            return False, account["detail"]
        if not page_state.get("authenticated"):
            require_account_check(
                account, "ACCOUNT_STATE_UNKNOWN",
                "CẦN KIỂM TRA — chưa xác định được trạng thái Flow; không tự coi là mất đăng nhập",
                status="OFFLINE",
            )
            return False, account["detail"]

        generation_state = controller.eval(GENERATION_STATE_JS)
        if not isinstance(generation_state, dict) or not isinstance(generation_state.get("accountIssue"), bool):
            require_account_check(account, "ACCOUNT_STATE_UNKNOWN", "CẦN KIỂM TRA — Flow không trả dữ liệu cảnh báo hợp lệ", status="OFFLINE")
            return False, account["detail"]
        issue = str(generation_state.get("accountIssueKind") or "ACCOUNT_WARNING")
        if generation_state.get("accountIssue") and issue != "ABNORMAL_ACTIVITY":
            detail = str(generation_state.get("accountIssueDetail") or "Flow yêu cầu kiểm tra account")
            require_account_check(
                account, issue, f"CẦN KIỂM TRA — {detail}",
                status="LOGIN" if issue == "LOGIN_REQUIRED" else "VERIFY" if issue == "HUMAN_REQUIRED" else "READY",
            )
            return False, account["detail"]

        if not acknowledge and account.get("health_issue") == "SESSION_UNCERTAIN":
            account["detail"] = "CẦN KIỂM TRA — kết nối đã đạt; cần xác nhận thủ công kết quả/cảnh báo trước khi dùng lại"
            return False, account["detail"]
        clear_account_check(account)
        account["control_engine"] = "PLAYWRIGHT_DIRECT"
        account.update(
            status="READY",
            cooldown_until=0.0,
            runtime_state="STANDBY",
            detail=(
                "Đã kiểm tra kết nối và đăng nhập Flow; chưa xác nhận khả năng Generate"
            ),
        )
        return True, account["detail"]
    finally:
        controller.close()

def flow_extension_rpc(
    controller: Any, action: str, payload: dict[str, Any] | None = None, timeout: float = 20.0
) -> dict[str, Any]:
    """Call flow-content.js through an isolated-world window message bridge."""
    request_id = uuid.uuid4().hex
    message = json.dumps(
        {
            "source": "tool-v1-ring-page",
            "id": request_id,
            "action": action,
            "payload": payload or {},
        },
        ensure_ascii=False,
    )
    timeout_ms = max(1000, int(timeout * 1000))
    expression = f"""(() => new Promise(resolve => {{
      const request = {message};
      let timer = 0;
      const finish = result => {{
        clearTimeout(timer);
        window.removeEventListener('message', receive);
        resolve(result || {{ok:false,code:'FLOW_BRIDGE_EMPTY',detail:'Flow bridge không trả dữ liệu'}});
      }};
      const receive = event => {{
        const data = event.data;
        if (event.source === window && data?.source === 'tool-v1-ring-extension' && data.id === request.id) {{
          finish(data.result);
        }}
      }};
      window.addEventListener('message', receive);
      timer = setTimeout(() => finish({{ok:false,code:'FLOW_BRIDGE_TIMEOUT',detail:'flow-content.js không phản hồi'}}), {timeout_ms});
      window.postMessage(request, '*');
    }}))()"""
    result = controller.eval(expression)
    return result if isinstance(result, dict) else {
        "ok": False,
        "code": "FLOW_BRIDGE_INVALID_RESPONSE",
        "detail": "Flow bridge trả dữ liệu không hợp lệ",
    }


def verify_flow_extension_bridge(controller: Any, reload_once: bool = False) -> dict[str, Any]:
    """Require both the Flow content script and its MV3 background worker."""
    attempts = 2 if reload_once else 1
    last: dict[str, Any] = {}
    for attempt in range(attempts):
        content = flow_extension_rpc(controller, "ping", timeout=3.0)
        if content.get("ok"):
            native = flow_extension_rpc(controller, "nativePing", timeout=5.0)
            if (
                native.get("ok")
                and native.get("pipelineOwner") == "extension"
                and str(content.get("version", "")) == FLOW_EXTENSION_VERSION
                and str(native.get("version", "")) == FLOW_EXTENSION_VERSION
            ):
                return {
                    "ok": True,
                    "contentVersion": str(content.get("version", "")),
                    "backgroundVersion": str(native.get("version", "")),
                    "pipelineOwner": "extension",
                }
            last = native if not native.get("ok") else {
                "code": "EXTENSION_OUTDATED",
                "detail": (
                    f"Flow extension đang chạy content {content.get('version', '?')} / "
                    f"worker {native.get('version', '?')}; cần {FLOW_EXTENSION_VERSION}"
                ),
            }
        else:
            last = content
        if attempt + 1 < attempts:
            reload_flow_page(controller, timeout=20)
    return {
        "ok": False,
        "code": str(last.get("code") or "EXTENSION_REQUIRED"),
        "detail": str(last.get("detail") or "Flow extension/background worker không phản hồi"),
    }


def start_flow_extension_pipeline(
    controller: Any, prompt: str, task_id: str, expected_count: int = 1,
) -> dict[str, Any]:
    """Queue one complete Flow task; extension owns input, Generate and result tracking."""
    bridge = verify_flow_extension_bridge(controller, reload_once=True)
    if not bridge.get("ok"):
        raise FlowTaskError(
            f"{bridge.get('detail')} — Load unpacked thư mục {FLOW_EXTENSION_DIR}",
            "EXTENSION_REQUIRED", False, retry_safe=False,
        )
    with lock:
        report = flow_task_reports.setdefault(task_id, {
            "token": secrets.token_urlsafe(32), "result": None, "received_at": time.monotonic(),
            "event": threading.Event(),
        })
    payload = {
        "taskId": str(task_id),
        "prompt": str(prompt),
        "expectedCount": max(1, min(4, int(expected_count or 1))),
        "timeoutMs": 300_000,
        "callbackToken": report["token"],
        "runMode": str(config.get("scheduler", {}).get("browser_run_mode", "hidden_desktop")),
        "settings": {
            "model": str(config.get("scheduler", {}).get("flow_model", "auto")),
            "aspectRatio": str(config.get("scheduler", {}).get("aspect_ratio", "auto")),
            "outputCount": max(1, min(4, int(expected_count or 1))),
        },
    }
    result = flow_extension_rpc(controller, "pipelineStart", payload, timeout=15.0)
    # A lost reply is ambiguous: retry only with the same taskId. The
    # extension ledger returns the existing task and never clicks twice.
    if str(result.get("code", "")) == "FLOW_BRIDGE_TIMEOUT":
        result = flow_extension_rpc(controller, "pipelineStart", payload, timeout=8.0)
    if result.get("accepted") and result.get("taskId") == task_id:
        return result
    code = str(result.get("code") or "FLOW_PIPELINE_START_FAILED")
    detail = str(result.get("detail") or "Extension không nhận nhiệm vụ Flow")
    kind = "ABNORMAL_ACTIVITY" if code == "FLOW_ABNORMAL_ACTIVITY" else (
        "AMBIGUOUS" if code in {"FLOW_TAB_BUSY", "FLOW_WORKER_STATE_ERROR", "FLOW_BRIDGE_TIMEOUT",
                                "FLOW_BRIDGE_ERROR", "FLOW_NATIVE_PORT_CLOSED", "FLOW_NATIVE_TIMEOUT"} else "TECHNICAL"
    )
    with lock:
        flow_task_reports.pop(task_id, None)
    raise FlowTaskError(f"{code}: {detail}", kind, kind == "AMBIGUOUS",
                        retry_safe=False if kind == "AMBIGUOUS" else result.get("retrySafe") is not False)


def wait_flow_extension_pipeline(
    account: dict[str, Any], task_id: str, timeout: float = 660.0, *, on_dispatched=None,
) -> list[dict[str, Any]]:
    """Poll the extension ledger with short CDP connections; never control the page."""
    deadline = time.monotonic() + timeout
    last_state = "queued"
    connection_failures = 0
    missing_tasks = 0
    known_submitted = False
    while time.monotonic() < deadline:
        if stop_event.is_set():
            try:
                controller = open_flow_controller(account)
                try:
                    flow_extension_rpc(controller, "pipelineCancel", {"taskId": task_id}, timeout=4.0)
                finally:
                    controller.close()
            except Exception:
                pass
            raise FlowTaskError("Đã dừng theo yêu cầu người dùng", "STOPPED", last_state != "queued")
        with lock:
            report = flow_task_reports.get(task_id)
            result = dict(report["result"]) if report and report.get("result") else None
            fresh_report = report and time.monotonic() - report["received_at"] < 45
        if report and result is None and time.monotonic() - report["received_at"] < 15:
            report["event"].wait(1.2)
            report["event"].clear()
            continue
        if result is None or not fresh_report:
            try:
                controller = open_flow_controller(account)
                try:
                    result = flow_extension_rpc(
                        controller, "pipelineStatus", {"taskId": task_id}, timeout=6.0
                    )
                finally:
                    controller.close()
                connection_failures = 0
            except Exception as exc:
                connection_failures += 1
                if connection_failures >= 10:
                    raise FlowTaskError(
                        f"Mất kết nối khi theo dõi extension Flow: {exc}", "AMBIGUOUS", True, retry_safe=False
                    ) from exc
                stop_event.wait(1.2)
                continue
        known_submitted = known_submitted or bool(result.get("submitted"))
        state = str(result.get("state") or "")
        if state:
            last_state = state
        if on_dispatched is not None and (
            result.get("dispatched") or (known_submitted and state in {
                "generating", "recovering", "done", "error", "cancelled",
            })
        ):
            on_dispatched()
            on_dispatched = None
        if state == "done":
            candidates = result.get("results") or []
            if candidates:
                return candidates
            raise FlowTaskError("Extension báo hoàn tất nhưng không có ảnh; cần kiểm tra Flow", "AMBIGUOUS", True, retry_safe=False)
        if result.get("code") == "FLOW_PIPELINE_NOT_FOUND":
            missing_tasks += 1
            if missing_tasks < 3:
                stop_event.wait(1.2)
                continue
            raise FlowTaskError("Mất trạng thái nhiệm vụ Flow; cần kiểm tra kết quả trước khi gửi lại", "AMBIGUOUS", True, retry_safe=False)
        missing_tasks = 0
        if state in {"error", "cancelled"} or (result.get("ok") is False and not result.get("accepted")):
            code = str(result.get("code") or "FLOW_PIPELINE_FAILED")
            detail = str(result.get("detail") or "Flow pipeline thất bại")
            if code == "FLOW_ABNORMAL_ACTIVITY":
                kind = "ABNORMAL_ACTIVITY"
            elif code == "FLOW_ACCOUNT_LIMIT":
                kind = "COOLDOWN"
            elif code == "FLOW_VERIFICATION_REQUIRED":
                kind = "HUMAN_REQUIRED"
            elif code == "FLOW_LOGIN_REQUIRED":
                kind = "LOGIN_REQUIRED"
            elif code == "FLOW_PIPELINE_CANCELLED":
                kind = "STOPPED"
            elif code in {"FLOW_NATIVE_PORT_CLOSED", "FLOW_WORKER_STATE_ERROR", "FLOW_BRIDGE_ERROR", "FLOW_BRIDGE_TIMEOUT"}:
                kind = "AMBIGUOUS"
            elif code == "FLOW_GENERATION_FAILED":
                kind = "PROMPT"
            else:
                kind = "AMBIGUOUS" if result.get("submitted") else "TECHNICAL"
            raise FlowTaskError(
                f"{code}: {detail}", kind, bool(result.get("submitted")),
                retry_safe=False if kind == "AMBIGUOUS" else result.get("retrySafe") is not False,
            )
        if report and fresh_report:
            report["event"].wait(1.2)
            report["event"].clear()
        else:
            stop_event.wait(1.2)
    raise FlowTaskError("Extension Flow theo dõi kết quả quá thời gian", "AMBIGUOUS", True, retry_safe=False)


NEW_PROJECT_CLICK_JS = r"""(() => {
 const nodes=[...document.querySelectorAll('button,a,[role="button"]')];
 const button=document.querySelector('button.new-project-button') || nodes.find(e=>{
   const r=e.getBoundingClientRect();
   const text=((e.getAttribute('aria-label')||'')+' '+(e.innerText||e.textContent||'')).trim().toLowerCase();
   return r.width>0&&r.height>0&&(text.includes('new project')||text.includes('d\u1ef1 \u00e1n m\u1edbi')||(text.startsWith('add')&&r.height>80));
 });
 if(!button)return {ok:false,detail:'Kh\u00f4ng t\u00ecm th\u1ea5y n\u00fat D\u1ef1 \u00e1n m\u1edbi'};
 const r=button.getBoundingClientRect();
 if(button.disabled||r.width<=0||r.height<=0)return {ok:false,detail:'N\u00fat D\u1ef1 \u00e1n m\u1edbi ch\u01b0a s\u1eb5n s\u00e0ng'};
 button.focus({preventScroll:true});
 button.click();
 return {ok:true};
})()"""


def ensure_project_composer(controller: Any) -> None:
    """Reuse a ready project, or open a project directly from the Flow home."""
    ready_js = f"!![...document.querySelectorAll({json.dumps(EDITOR_SELECTOR)})].find(e=>{{const r=e.getBoundingClientRect();return r.width>100&&r.height>=18}})"
    composer_state_js = f"({{url:location.href,ready:{ready_js}}})"
    preparation_deadline = time.monotonic() + startup_time_left(50)
    project_deadline = min(preparation_deadline, time.monotonic() + 15)
    while True:
        state = controller.eval(composer_state_js) or {}
        url = str(state.get("url", ""))
        if not is_flow_url(url) or "/project/" not in urlparse(url).path:
            break
        if state.get("ready"):
            return
        if time.monotonic() >= project_deadline:
            break
        if stop_event.wait(0.5):
            raise FlowTaskError("Đã dừng khi chờ ô Prompt", "STOPPED", False)

    path = urlparse(url).path.rstrip("/")
    if not is_flow_url(url) or not (path in {"", "/home"} or path.endswith("/tools/flow")):
        controller.navigate(FLOW_URL)
    home_deadline = min(preparation_deadline, time.monotonic() + 15)
    clicked = None
    entered_project = False
    while time.monotonic() < home_deadline:
        clicked = controller.eval(NEW_PROJECT_CLICK_JS)
        if clicked and clicked.get("ok"):
            break
        # A navigation can replace the page before Playwright returns the
        # click result. Check for the new project before looking for the button again.
        state = controller.eval(composer_state_js) or {}
        current_url = str(state.get("url", ""))
        entered_project = current_url != url and is_flow_url(current_url) and "/project/" in urlparse(current_url).path
        if entered_project:
            break
        if stop_event.wait(0.5):
            raise FlowTaskError("Đã dừng khi mở Dự án mới", "STOPPED", False)
    if not entered_project and not (clicked and clicked.get("ok")):
        raise RuntimeError((clicked or {}).get("detail", "Không mở được Dự án mới"))

    while time.monotonic() < preparation_deadline:
        state = controller.eval(composer_state_js) or {}
        url = str(state.get("url", ""))
        if state.get("ready") and is_flow_url(url) and "/project/" in urlparse(url).path:
            return
        if stop_event.wait(0.5):
            raise FlowTaskError("Đã dừng khi chờ ô Prompt", "STOPPED", False)
    raise RuntimeError("Dự án mới đã mở nhưng ô Prompt chưa sẵn sàng")


def generation_state(account: dict[str, Any]) -> dict[str, Any]:
    """Read Flow state through a short-lived Playwright connection.

    Short-lived readers avoid holding a stale page object while generation runs.
    """
    target = flow_target(account)
    probe = open_flow_controller(account, target)
    try:
        return probe.eval(GENERATION_STATE_JS) or {}
    finally:
        probe.close()


def fresh_account_issue(
    state: dict[str, Any], baseline: dict[str, Any] | None = None
) -> tuple[str, str] | None:
    """Return only a blocking overlay or a failure-card added after Generate."""
    baseline = baseline or {}
    if state.get("accountIssueImmediate"):
        return (
            str(state.get("accountIssueKind") or "HUMAN_REQUIRED"),
            str(state.get("accountIssueDetail") or "Flow yêu cầu kiểm tra tài khoản"),
        )
    baseline_keys = {str(value) for value in baseline.get("accountIssueKeys", [])}
    for issue in state.get("accountIssues", []):
        key = str(issue.get("key", ""))
        if key and key not in baseline_keys:
            return (
                str(issue.get("kind") or state.get("accountIssueKind") or "COOLDOWN"),
                str(issue.get("text") or state.get("accountIssueDetail") or "Flow từ chối account"),
            )
    # Compatibility for a controller that supplies the former state shape.
    if state.get("accountIssue") and not state.get("accountIssueKeys") and not baseline.get("accountIssue"):
        return (
            str(state.get("accountIssueKind") or "HUMAN_REQUIRED"),
            str(state.get("accountIssueDetail") or "Flow yêu cầu kiểm tra tài khoản"),
        )
    return None


def valid_image_bytes(data: bytes) -> bool:
    return len(data) >= 10_000 and (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"\xff\xd8\xff")
        or data.startswith((b"RIFF", b"GIF87a", b"GIF89a"))
    )


def png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def valid_result_image_bytes(data: bytes) -> bool:
    """Reject low-resolution viewport crops while accepting real Flow output."""
    if not valid_image_bytes(data):
        return False
    dimensions = png_dimensions(data)
    return dimensions is None or (dimensions[0] >= 512 and dimensions[1] >= 512)


RESULT_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def result_output_directory() -> Path:
    """Return the directory whose existing images belong to this generation run."""
    if project_state.get("loaded") and project_state.get("root"):
        return Path(project_state["root"]) / PROJECT_IMAGE_DIR
    return RESULT_DIR


def image_sha256(path: Path) -> str:
    """Hash one saved image without loading the whole file into memory."""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def scan_result_image_hashes(directory: Path) -> tuple[set[str], dict[str, list[str]]]:
    """Build the persistent duplicate index from images already in the output folder."""
    hashes: set[str] = set()
    files_by_hash: dict[str, list[str]] = {}
    if not directory.is_dir():
        return hashes, files_by_hash
    for path in directory.iterdir():
        if not path.is_file() or path.suffix.casefold() not in RESULT_IMAGE_EXTENSIONS:
            continue
        digest = image_sha256(path)
        if not digest:
            continue
        hashes.add(digest)
        files_by_hash.setdefault(digest, []).append(str(path))
    return hashes, files_by_hash


def reset_result_dedup_states() -> None:
    """Start a fresh candidate-key cache; saved-image hashes remain persistent on disk."""
    with result_dedup_lock:
        result_dedup_states.clear()


def result_dedup_state(directory: Path) -> dict[str, Any]:
    key = str(directory.resolve()).casefold()
    with result_dedup_lock:
        state = result_dedup_states.get(key)
        if state is None:
            hashes, files_by_hash = scan_result_image_hashes(directory)
            state = {
                "hashes": hashes,
                "files_by_hash": files_by_hash,
                "candidate_keys": set(),
                "duplicate_rejects": 0,
            }
            result_dedup_states[key] = state
        return state


def result_candidate_key(candidate: dict[str, Any]) -> str:
    """Create a stable identity for one Flow result element before downloading it."""
    return "|".join(str(candidate.get(name, "")) for name in (
        "key", "url", "tag", "naturalWidth", "naturalHeight", "x", "y"
    ))


def image_data_from_page(probe: Any, candidate: dict[str, Any], *, exact_url: bool = False) -> bytes:
    """Read exact media bytes from Flow without rasterizing surrounding UI."""
    locator = json.dumps({
        "url": str(candidate.get("url", "")),
        "tag": str(candidate.get("tag", "IMG")).upper(),
        "tagIndex": -1 if exact_url else int(candidate.get("tagIndex", -1)),
        "exactUrl": exact_url,
    }, ensure_ascii=True)
    script = r"""(async () => {
      const wanted=%s;
      const nodes=[...document.querySelectorAll((wanted.tag||'IMG').toLowerCase())];
      let el=null;
      if(wanted.url){
        el=nodes.find(e=>(e.currentSrc||e.src||e.poster||'')===wanted.url)||null;
      }
      if(!el && wanted.tagIndex>=0)el=nodes[wanted.tagIndex]||null;
      if(!el)return {ok:false,detail:'Khong con tim thay phan tu anh ket qua'};
      try {
        if(el.tagName==='CANVAS')return {ok:true,data:el.toDataURL('image/png')};
        if(el.tagName==='VIDEO'){
          const canvas=document.createElement('canvas');
          canvas.width=el.videoWidth; canvas.height=el.videoHeight;
          canvas.getContext('2d').drawImage(el,0,0);
          return {ok:true,data:canvas.toDataURL('image/png')};
        }
        const source=el.currentSrc||el.src||'';
        if(!source)return {ok:false,detail:'Anh ket qua khong co URL'};
        const options={credentials:'include',cache:'force-cache'};
        if(wanted.exactUrl)options.signal=AbortSignal.timeout(4000);
        const response=await fetch(source,options);
        if(!response.ok)throw new Error('HTTP '+response.status);
        const blob=await response.blob();
        const data=await new Promise((resolve,reject)=>{
          const reader=new FileReader(); reader.onload=()=>resolve(reader.result);
          reader.onerror=()=>reject(reader.error||new Error('FileReader failed'));
          reader.readAsDataURL(blob);
        });
        return {ok:true,data};
      } catch(error) {
        try {
          if(el.tagName==='IMG'){
            const canvas=document.createElement('canvas');
            canvas.width=el.naturalWidth; canvas.height=el.naturalHeight;
            canvas.getContext('2d').drawImage(el,0,0);
            return {ok:true,data:canvas.toDataURL('image/png')};
          }
        } catch(_) {}
        return {ok:false,detail:String(error&&error.message||error)};
      }
    })()""" % locator
    result = probe.eval(script) or {}
    if not result.get("ok"):
        raise RuntimeError(result.get("detail") or "Khong doc duoc du lieu anh trong Flow")
    value = str(result.get("data", ""))
    if not value.startswith("data:image/") or "," not in value:
        raise RuntimeError("Flow khong tra ve data URL cua anh")
    data = base64.b64decode(value.split(",", 1)[1])
    if not valid_image_bytes(data):
        raise RuntimeError("Du lieu doc tu Flow khong phai anh hop le")
    return data


def trusted_flow_image_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith("." + domain) for domain in (
        "google.com", "googleusercontent.com", "gstatic.com", "flow-content.google",
    ))


def download_result_image(account: dict[str, Any], candidate: dict[str, Any], *, controller: Any = None) -> bytes:
    """Download original result bytes; a page screenshot is never a result."""
    extension_path = str(candidate.get("downloadPath", "")).strip()
    if extension_path:
        try:
            data = Path(extension_path).read_bytes()
        except OSError as exc:
            raise FlowTaskError(
                f"Extension đã tải ảnh nhưng không đọc được file: {exc}", "TECHNICAL", True
            ) from exc
        if not valid_result_image_bytes(data):
            raise FlowTaskError("File extension tải về không phải ảnh Flow hợp lệ", "PROMPT", True)
        return data
    last_error: Exception | None = None
    for _ in range(5):
        raise_if_batch_stopped(submitted=True)
        probe = controller
        try:
            if probe is None:
                target = flow_target(account)
                probe = open_flow_controller(account, target)
            url = str(candidate.get("url", ""))
            if url.startswith("data:image/") and "," in url:
                data = base64.b64decode(url.split(",", 1)[1])
                if valid_image_bytes(data):
                    return data
            if url.startswith(("http://", "https://")) and trusted_flow_image_url(url):
                # The renderer already has the authenticated image. Prefer its
                # cache before opening a separate Python network connection.
                try:
                    return image_data_from_page(probe, candidate)
                except Exception as page_error:
                    last_error = page_error
                try:
                    cookies = probe.cookies()
                    cookie_header = "; ".join(
                        f"{item.get('name')}={item.get('value')}" for item in cookies
                        if item.get("name") and item.get("value") is not None
                    )
                    req = urllib.request.Request(url, headers={"Cookie": cookie_header, "User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=30) as response:
                        data = response.read(30 * 1024 * 1024)
                    if valid_image_bytes(data):
                        return data
                except Exception as download_error:
                    last_error = download_error
            # Blob URLs are only readable inside the authenticated page. This
            # preserves original pixels and cannot include Flow's fixed UI.
            return image_data_from_page(probe, candidate)
            raise RuntimeError("Dữ liệu nhận được không phải file ảnh hợp lệ")
        except Exception as exc:
            if isinstance(exc, FlowTaskError) and exc.kind == "STOPPED":
                raise
            last_error = exc
            if stop_event.wait(2):
                raise FlowTaskError("Đã dừng theo yêu cầu người dùng", "STOPPED", True) from exc
        finally:
            if probe is not None and controller is None:
                probe.close()
    raise FlowTaskError(f"Không nhận được ảnh kết quả thật từ Flow: {last_error}", "TECHNICAL", True)


def safe_project_name(value: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", value).strip(" .")
    return name[:80] or time.strftime("Du_an_%Y%m%d_%H%M%S")


manifest_io_lock = threading.RLock()


def write_project_manifest(data: dict[str, Any], path: Path) -> None:
    with manifest_io_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            for attempt in range(15):
                try:
                    temporary.replace(path)
                    return
                except PermissionError as exc:
                    if attempt == 14:
                        raise PermissionError(
                            f"Không cập nhật được {path} sau nhiều lần thử. "
                            "Windows vẫn đang khóa file hoặc từ chối quyền ghi."
                        ) from exc
                    time.sleep(0.2)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


def read_project_manifest(path: Path) -> dict[str, Any]:
    with manifest_io_lock:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
        raise ValueError("File prompts.json không đúng định dạng dự án")
    return data


def cleanup_legacy_project_layout(root: Path, canonical_manifest: Path) -> None:
    """Remove only legacy files that have a verified canonical replacement."""
    legacy_image_dir = root / "03_IMAGE"
    canonical_image_dir = root / PROJECT_IMAGE_DIR
    if legacy_image_dir.is_dir():
        legacy_files = [path for path in legacy_image_dir.rglob("*") if path.is_file()]
        all_copied = all(
            (canonical_image_dir / path.relative_to(legacy_image_dir)).is_file()
            and filecmp.cmp(path, canonical_image_dir / path.relative_to(legacy_image_dir), shallow=False)
            for path in legacy_files
        )
        if all_copied:
            shutil.rmtree(legacy_image_dir)
    legacy_prompt_dir = root / "02_PROMPT"
    legacy_manifest = legacy_prompt_dir / PROJECT_MANIFEST
    if canonical_manifest.is_file() and legacy_manifest.is_file():
        legacy_manifest.unlink()
    if legacy_prompt_dir.is_dir() and not any(legacy_prompt_dir.iterdir()):
        legacy_prompt_dir.rmdir()


def activate_project(manifest_path: Path, data: dict[str, Any] | None = None) -> dict[str, Any]:
    manifest_path = manifest_path.resolve()
    if manifest_path.name.lower() != PROJECT_MANIFEST:
        raise ValueError("Hãy chọn đúng file prompts.json")
    # Old projects stored the manifest in 02_PROMPT. New projects keep it at
    # the project root so Explorer shows exactly two folders and one JSON file.
    legacy_layout = manifest_path.parent.name.upper() == "02_PROMPT"
    data = data or read_project_manifest(manifest_path)
    audio_draft = manifest_path.parent.parent == (DATA_DIR / "audio-projects").resolve()
    root = Path(data["project_root"]).resolve() if audio_draft else (
        manifest_path.parent.parent if legacy_layout else manifest_path.parent
    )
    root.mkdir(parents=True, exist_ok=True)
    (root / PROJECT_AUDIO_DIR).mkdir(exist_ok=True)
    if not audio_draft:
        (root / PROJECT_IMAGE_DIR).mkdir(exist_ok=True)
    canonical_manifest = manifest_path if audio_draft else root / PROJECT_MANIFEST
    for item in data.get("segments", []):
        item_id = int(item.get("id", 0) or 0)
        item.setdefault("audio", f"{PROJECT_AUDIO_DIR}/{item_id}.mp3")
        old_image_rel = str(item.get("image") or f"{PROJECT_IMAGE_DIR}/{item_id}.png")
        new_image_rel = f"{PROJECT_IMAGE_DIR}/{item_id}.png"
        old_image = root / old_image_rel
        new_image = root / new_image_rel
        if old_image != new_image and old_image.is_file() and not new_image.exists():
            new_image.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(old_image, new_image)
        item["image"] = new_image_rel
    # Write the canonical manifest, then remove legacy duplicates only after
    # their replacements have been verified.
    write_project_manifest(data, canonical_manifest)
    if not audio_draft:
        cleanup_legacy_project_layout(root, canonical_manifest)
    project_state.update(
        loaded=True,
        name=str(data.get("project_name") or root.name),
        root=str(root),
        manifest=str(canonical_manifest),
        video_file=str(root / "video_final.mp4"),
        contents=[str(item.get("content", "")) for item in data.get("segments", [])],
        video_status=("Audio đã đổi, cần xuất lại video" if data.get("video", {}).get("status") == "STALE"
                      else "Đã có video" if (root / "video_final.mp4").is_file() else "Chưa xuất video"),
        video_running=False,
        video_progress=0,
    )
    config["last_project_manifest"] = str(canonical_manifest)
    save_config()
    return data


def sync_jobs_to_project() -> None:
    manifest_value = str(project_state.get("manifest", ""))
    if not manifest_value:
        return
    manifest_path = Path(manifest_value)
    if not manifest_path.is_file():
        return
    data = read_project_manifest(manifest_path)
    by_id = {int(item.get("id", 0)): item for item in data.get("segments", [])}
    root = Path(project_state["root"])
    for job in jobs:
        item = by_id.get(int(job["id"]))
        if not item:
            continue
        item["prompt"] = job.get("prompt", "")
        item["character_references"] = job.get("character_references", [])
        item["camera"] = job.get("camera", "auto")
        item["status"] = job.get("status", "WAITING")
        if job.get("redo_pending") and item["status"] != "DONE":
            item["redo_pending"] = True
        else:
            item.pop("redo_pending", None)
        pending_logo = job.get("logo_sources")
        if pending_logo:
            item["logo_sources"] = [Path(value).relative_to(root).as_posix() for value in pending_logo]
        else:
            item.pop("logo_sources", None)
        result_values = [str(value) for value in job.get("results", []) if str(value)]
        if not result_values and job.get("result"):
            result_values = [str(job["result"])]
        if result_values:
            relative_values = []
            for value in result_values:
                try:
                    relative_values.append(Path(value).resolve().relative_to(root.resolve()).as_posix())
                except ValueError:
                    relative_values.append(value)
            item["image"] = relative_values[0]
            item["image_files"] = relative_values
    write_project_manifest(data, manifest_path)


logo_worker: ThreadPoolExecutor | None = None
logo_workers_active = 0
logo_worker_condition = threading.Condition(lock)
logo_finalizer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lama-finish")
logo_output = threading.local()


def replace_image_bytes(destination: Path, data: bytes) -> None:
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def persist_image_bytes(image_data: bytes, job_id: int, output_index: int = 1, output_count: int = 1) -> str:
    if not valid_result_image_bytes(image_data):
        raise FlowTaskError("Flow trả về dữ liệu ảnh không hợp lệ", "TECHNICAL", True)
    if project_state.get("loaded") and project_state.get("root"):
        image_dir = getattr(logo_output, "directory", None) or result_output_directory()
        image_dir.mkdir(parents=True, exist_ok=True)
        name = f"{job_id}.png" if output_count == 1 else f"{job_id}_{output_index:02d}.png"
        if getattr(logo_output, "replacing", False):
            name = f"{Path(name).stem}_redo_{uuid.uuid4().hex}.png"
        path = image_dir / name
        if image_data.startswith(b"\x89PNG\r\n\x1a\n"):
            replace_image_bytes(path, image_data)
        else:
            ffmpeg = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
            if not ffmpeg:
                raise FileNotFoundError("Không tìm thấy FFmpeg để chuyển ảnh kết quả sang PNG")
            with tempfile.TemporaryDirectory(prefix="flow_image_", dir=image_dir) as temp_dir:
                source = Path(temp_dir) / "source_image"
                converted_path = Path(temp_dir) / "result.png"
                source.write_bytes(image_data)
                converted = subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source), str(converted_path)],
                    capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if converted.returncode != 0:
                    raise RuntimeError((converted.stderr or "Không chuyển được ảnh sang PNG").strip())
                converted_path.replace(path)
        return str(path)
    image_dir = getattr(logo_output, "directory", None) or RESULT_DIR
    image_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".jpg" if image_data.startswith(b"\xff\xd8\xff") else ".png"
    index_token = "" if output_count == 1 else f"_{output_index:02d}"
    path = image_dir / f"prompt_{job_id}{index_token}_{int(time.time())}{suffix}"
    replace_image_bytes(path, image_data)
    return str(path)


def finish_logo_cleanup(job, sources, output_dir, cleanup):
    cleaned = 0
    skipped = 0
    try:
        results = []
        for source, future in zip(map(Path, sources), cleanup):
            image_data = future.result() if future is not None else None
            if image_data is None and future is not None:
                skipped += 1
            elif image_data is not None:
                cleaned += 1
            destination = output_dir / source.name
            replace_image_bytes(destination, source.read_bytes() if image_data is None else image_data)
            results.append(str(destination))
    except Exception as exc:
        with lock:
            job.update(status="PROCESSING", detail=f"Ảnh đã lưu · Xóa logo lỗi: {exc}")
            sync_jobs_to_project()
        add_log(f"Prompt {job['id']}: LaMa xử lý lỗi: {exc}")
        return
    with lock:
        detail = f"LaMa đã xử lý {cleaned} ảnh"
        if skipped:
            detail += f" · Giữ nguyên {skipped} ảnh chưa có vùng xóa phù hợp"
        job.update(status="DONE", redo_pending=False, detail=detail,
                   result=results[0], results=results)
        job.pop("logo_sources", None)
        sync_jobs_to_project()
    for source in map(Path, sources):
        if source == output_dir / source.name:
            continue
        try:
            source.unlink(missing_ok=True)
        except OSError as exc:
            add_log(f"Không dọn được ảnh tạm {source.name}: {exc}")


def persist_result_image(
    account: dict[str, Any], candidate: dict[str, Any], job_id: int,
    output_index: int = 1, output_count: int = 1,
) -> str:
    return persist_result_images(account, [candidate], job_id, output_count, output_index)[0]


def run_logo_cleanup(image_data, regions, jpeg):
    global logo_workers_active
    with logo_worker_condition:
        logo_worker_condition.wait_for(
            lambda: logo_workers_active < config["scheduler"].get("logo_cleanup_threads", 1)
        )
        logo_workers_active += 1
    try:
        return clean_image_bytes(image_data, regions, jpeg)
    finally:
        with logo_worker_condition:
            logo_workers_active -= 1
            logo_worker_condition.notify_all()


def queue_logo_cleanup(image_data, output_dir):
    with lock:
        scheduler = config["scheduler"]
        worker = logo_worker
        if worker is None or not scheduler.get("logo_cleanup"):
            return None
        regions = dict(scheduler.get("logo_regions", {}))
    jpeg = output_dir == RESULT_DIR and image_data.startswith(b"\xff\xd8\xff")
    return worker.submit(run_logo_cleanup, image_data, regions, jpeg)


def resume_logo_jobs(pending, generate_remaining):
    output_dir = result_output_directory()
    scheduler = config["scheduler"]
    regions = dict(scheduler.get("logo_regions", {}))
    try:
        with ThreadPoolExecutor(max_workers=MAX_LOGO_CLEANUP_THREADS, thread_name_prefix="lama") as executor:
            for job in pending:
                if stop_event.is_set():
                    break
                sources = job["logo_sources"]
                try:
                    cleanup = [executor.submit(run_logo_cleanup, Path(source).read_bytes(), regions,
                                               Path(source).suffix.lower() in {".jpg", ".jpeg"})
                               if Path(source).parent != output_dir else None for source in sources]
                except OSError as exc:
                    with lock:
                        job["detail"] = f"Không đọc được ảnh đang chờ xóa logo: {exc}"
                    continue
                finish_logo_cleanup(job, sources, output_dir, cleanup)
        if generate_remaining and not stop_event.is_set():
            run_batch()
    finally:
        with lock:
            batch_timing["finished_at"] = time.time()


def persist_result_images(
    account: dict[str, Any], candidates: list[dict[str, Any]], job_id: int,
    output_count: int, first_output_index: int = 1, *, controller: Any = None, prefetched=None,
) -> list[str]:
    """Validate and save a complete Flow output set as one atomic job result."""
    output_dir = result_output_directory()
    records: list[tuple[str, str, bytes]] = []
    cleanup = []
    for candidate in candidates:
        candidate_key = result_candidate_key(candidate)
        early = prefetched.get(candidate.get("key")) if prefetched else None
        if early is not None:
            image_data, future = early
        elif controller is None:
            image_data = download_result_image(account, candidate)
        else:
            image_data = download_result_image(account, candidate, controller=controller)
        if not valid_result_image_bytes(image_data):
            raise FlowTaskError("Flow trả về dữ liệu ảnh không hợp lệ", "TECHNICAL", True)
        records.append((candidate_key, hashlib.sha256(image_data).hexdigest(), image_data))
        if getattr(logo_output, "in_batch", False):
            cleanup.append(future if early is not None else queue_logo_cleanup(image_data, output_dir))
    with result_dedup_lock:
        state = result_dedup_state(output_dir)
        local_keys: set[str] = set()
        local_hashes: set[str] = set()
        for candidate_key, digest, _image_data in records:
            duplicate_files = list(state["files_by_hash"].get(digest, []))
            if (
                candidate_key in state["candidate_keys"] or digest in state["hashes"]
                or candidate_key in local_keys or digest in local_hashes
            ):
                state["duplicate_rejects"] = int(state.get("duplicate_rejects", 0)) + 1
                detail = "; ".join(duplicate_files[:3]) or "candidate đã dùng trong batch"
                raise FlowTaskError(
                    f"duplicate_flow_image: Flow trả lại ảnh đã có ({detail})",
                    "PROMPT",
                    True,
                )
            local_keys.add(candidate_key)
            local_hashes.add(digest)
        paths: list[str] = []
        staging = any(cleanup)
        if staging:
            logo_output.directory = output_dir / ".lama-pending"
        try:
            for offset, (_candidate_key, _digest, image_data) in enumerate(records):
                index = first_output_index + offset
                paths.append(persist_image_bytes(image_data, job_id, index, output_count))
        except Exception:
            for value in paths:
                try:
                    Path(value).unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        finally:
            if staging:
                logo_output.directory = None
        for path, (candidate_key, digest, _image_data) in zip(paths, records):
            state["hashes"].add(digest)
            state["candidate_keys"].add(candidate_key)
            destination = str(output_dir / Path(path).name) if staging else path
            state["files_by_hash"].setdefault(digest, []).append(destination)
        if staging:
            logo_output.cleanup = cleanup
        return paths


def wait_for_generation_candidates(
    account: dict[str, Any], baseline: dict[str, Any], expected_count: int = 1,
    timeout: float = 300, controller: Any | None = None,
) -> list[dict[str, Any]]:
    """Wait until Flow exposes the requested number of stable, real outputs."""
    expected_count = max(1, min(4, int(expected_count or 1)))
    baseline_count = int(baseline.get("resultCount", 0))
    baseline_keys = set(baseline.get("resultKeys", []))
    baseline_errors = set(baseline.get("errorKeys", []))
    stable_signature: tuple[str, ...] = ()
    stable_since = 0.0
    error_signature: tuple[str, ...] = ()
    error_since = 0.0
    connection_failures = 0
    started_at = time.time()
    last_activity_at = started_at
    try:
        stall_seconds = float(config.get("scheduler", {}).get("generation_stall_seconds", 120))
    except (TypeError, ValueError):
        stall_seconds = 120.0
    stall_seconds = max(60.0, min(300.0, stall_seconds))
    deadline = time.time() + timeout
    while time.time() < deadline:
        if stop_event.is_set():
            raise FlowTaskError("Người dùng đã dừng hàng đợi", "STOPPED", True)
        try:
            state = controller.eval(GENERATION_STATE_JS) if controller is not None else generation_state(account)
            connection_failures = 0
        except Exception as exc:
            connection_failures += 1
            if connection_failures >= 10:
                raise FlowTaskError(f"Mất kết nối với Flow khi chờ ảnh: {exc}", "TECHNICAL", True) from exc
            if stop_event.wait(2):
                raise FlowTaskError("Đã dừng theo yêu cầu người dùng", "STOPPED", True) from exc
            continue
        issue = fresh_account_issue(state, baseline)
        if issue:
            issue_kind, issue_detail = issue
            raise FlowTaskError(issue_detail, issue_kind, True)
        new_errors = tuple(sorted(set(state.get("errorKeys", [])) - baseline_errors))
        if new_errors:
            if new_errors != error_signature:
                error_signature, error_since = new_errors, time.time()
            elif time.time() - error_since >= 3:
                detail = next(iter(state.get("errors", [])), new_errors[0])
                raise FlowTaskError(f"Flow báo lỗi tạo ảnh: {detail}", "PROMPT", True)
        else:
            error_signature, error_since = (), 0.0
        current_keys = set(state.get("resultKeys", []))
        has_new_result = bool(current_keys - baseline_keys) or int(state.get("resultCount", 0)) > baseline_count
        if state.get("busy") or state.get("progressPercent") is not None or has_new_result:
            last_activity_at = time.time()
        signature = tuple(sorted(current_keys - baseline_keys))
        if has_new_result and not signature:
            signature = (f"count:{int(state.get('resultCount', 0))}",)
        if has_new_result and not state.get("busy") and time.time() - started_at >= 15:
            if signature != stable_signature:
                stable_signature = signature
                stable_since = time.time()
            elif time.time() - stable_since >= 8:
                signature_keys = set(signature)
                candidates = [
                    item for item in state.get("results", [])
                    if item.get("key") in signature_keys and item.get("key") not in baseline_keys
                ]
                if len(candidates) >= expected_count:
                    return candidates[:expected_count]
                if time.time() - stable_since >= 20:
                    raise FlowTaskError(
                        f"Flow chỉ trả về {len(candidates)}/{expected_count} ảnh thật",
                        "PROMPT",
                        True,
                    )
        else:
            stable_signature = ()
            stable_since = 0.0
        if not has_new_result and not state.get("busy") and time.time() - last_activity_at >= stall_seconds:
            raise FlowTaskError(
                f"Flow không có tiến triển sau {stall_seconds:g} giây; trả prompt cho account khác",
                "AMBIGUOUS",
                True,
            )
        if stop_event.wait(1):
            raise FlowTaskError("Đã dừng theo yêu cầu người dùng", "STOPPED", True)
    raise FlowTaskError("Flow chưa tạo ảnh xong sau 5 phút", "AMBIGUOUS", True)


def wait_for_generation(
    account: dict[str, Any], baseline: dict[str, Any], timeout: float = 300, controller: Any | None = None
) -> dict[str, Any]:
    """Backward-compatible single-output wrapper used by diagnostics/tests."""
    return wait_for_generation_candidates(account, baseline, 1, timeout, controller)[0]


def classify_flow_error(exc: Exception, submitted: bool = False) -> FlowTaskError:
    if isinstance(exc, FlowTaskError):
        return exc
    message = str(exc)
    plain = message.casefold()
    if proxy_error_detail(message):
        kind = "PROXY_ERROR"
    elif any(token in plain for token in ("captcha", "xác minh bạn là người", "verify you are human")):
        kind = "HUMAN_REQUIRED"
    elif any(token in plain for token in ("đăng nhập", "sign in", "login required", "accounts.google.com")):
        kind = "LOGIN_REQUIRED"
    elif any(token in plain for token in (
        "quota exhausted", "out of credits", "not enough credits", "usage limit",
        "limit reached", "reached your limit", "weekly limit", "daily limit reached",
        "monthly limit reached", "rate limit exceeded", "too many requests",
        "resource exhausted", "hết quota", "hết lượt", "đã đạt giới hạn",
        "giới hạn hàng tuần", "banned", "banded", "cookiemismatch", "cookie mismatch",
    )):
        kind = "COOLDOWN"
    elif any(token in plain for token in (
        "unusual activity", "suspicious activity", "hoạt động bất thường",
        "browser extensions that modify the page",
        "tiện ích trình duyệt sửa đổi trang", "flow_abnormal_activity",
    )):
        kind = "ABNORMAL_ACTIVITY"
    elif any(token in plain for token in ("media", "asset", "transient")):
        kind = "AMBIGUOUS" if submitted else "TECHNICAL"
    elif any(token in plain for token in ("winerror", "connection", "playwright", "chrome", "browser", "target closed")):
        kind = "TECHNICAL"
    else:
        kind = "AMBIGUOUS" if submitted else "PROMPT"
    return FlowTaskError(message, kind, submitted)


def wait_for_global_dispatch_slot() -> None:
    """Wait for the shared Generate cadence; caller holds generate_dispatch_lock."""
    if not last_global_dispatch_at:
        return
    low, high, _ = parse_submit_gap(config.get("scheduler", {}).get("submit_gap", "5"))
    gap = random.uniform(low, high) if high > low else low
    remaining = gap - (time.monotonic() - last_global_dispatch_at)
    if remaining > 0 and stop_event.wait(remaining):
        raise FlowTaskError("Người dùng đã dừng hàng đợi", "STOPPED", False)


def mark_global_dispatched() -> None:
    global last_global_dispatch_at
    last_global_dispatch_at = time.monotonic()


def generate_one(account: dict[str, Any], prompt: str, job_id: int, *, prepared: Any = None) -> list[str]:
    with account_browser_lock(account):
        return _generate_one_locked(account, prompt, job_id, prepared=prepared)


def reconnect_generation_browser(account: dict[str, Any], *, allow_blank: bool = False) -> dict[str, Any]:
    """Reconnect to a live account without changing tabs, profile or window mode."""
    last_error: Exception | None = None
    for attempt in range(3):
        raise_if_batch_stopped()
        try:
            if allow_blank:
                return flow_target(account, allow_blank=True)
            return flow_target(account)
        except Exception as exc:
            last_error = exc
            if attempt < 2 and stop_event.wait(1.0):
                raise_if_batch_stopped()
    raise RuntimeError(
        f"Không kết nối lại được tab Flow sau 3 lần; giữ nguyên profile để kiểm tra: {last_error}"
    ) from last_error


def report_flow_event(stage: str, account_id: int = 0, job_id: int = 0, **details: Any) -> None:
    if batch_report is not None:
        try:
            batch_report.event(stage, account_id, job_id, **details)
        except OSError as exc:
            add_log(f"Không ghi được báo cáo batch: {exc}")


def _generate_one_locked(account: dict[str, Any], prompt: str, job_id: int, *, prepared: Any = None) -> list[str]:
    prefetched = {}
    submitted = False
    stage_labels = {
        "configuring": "Cấu hình Flow",
        "entering_prompt": "Nhập và kiểm tra prompt",
        "prompt_entered": "Chuẩn bị nút Generate",
        "waiting_generate_button": "Chờ nút Generate có thể bấm",
    }
    current_step = "Kết nối trình duyệt và chuẩn bị ô prompt"
    step_started = time.monotonic()

    def track_step(stage: str, **details: Any) -> None:
        nonlocal current_step, step_started
        if stage in stage_labels:
            current_step = stage_labels[stage]
            step_started = time.monotonic()
        report_flow_event(stage, int(account["id"]), job_id, **details)

    output_count = max(1, min(4, int(config.get("scheduler", {}).get("images_per_prompt", 1) or 1)))
    controller = prepared
    target = {"url": ""}
    try:
        if controller is None:
            if managed_browser_alive(account):
                reconnect_generation_browser(account)
                desired_mode = desired_browser_desktop_mode()
                if (account.get("desktop_mode") == "HIDDEN_DESKTOP") != (desired_mode == "HIDDEN_DESKTOP"):
                    open_browser(account)
                else:
                    enforce_browser_display_mode(account, desired_mode)
            else:
                open_browser(account)
            raise_if_batch_stopped()
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    target = flow_target(account)
                    break
                except Exception:
                    if stop_event.wait(1):
                        raise FlowTaskError("Đã dừng theo yêu cầu người dùng", "STOPPED", False)
            else:
                raise RuntimeError("Google Flow chưa sẵn sàng")
            controller = open_flow_controller(account, target)
            ensure_project_composer(controller)
        else:
            enforce_browser_display_mode(account, desired_browser_desktop_mode())
            target = {"url": controller.page.url}
        controller.set_timeout(45)
        report_flow_event("connected", int(account["id"]), job_id,
                          engine="playwright",
                          page_url=str(target.get("url", "")), profile_mode="clone" if account.get("helper_profile_dir") else "original")
        account["control_engine"] = "PLAYWRIGHT_DIRECT"
        output_dir = result_output_directory()

        def prefetch_image(candidate):
            if not config["scheduler"].get("logo_cleanup"):
                return False
            try:
                data = image_data_from_page(controller, candidate, exact_url=True)
                if valid_result_image_bytes(data):
                    prefetched[candidate["key"]] = (data, queue_logo_cleanup(data, output_dir))
            except Exception:
                # The final download still has the normal retries and fallbacks.
                pass
            return True

        early_download = {"on_image_ready": prefetch_image} if getattr(logo_output, "in_batch", False) else {}
        with lock:
            queue_job = next((job for job in jobs if int(job["id"]) == job_id), {})
            references = list(queue_job.get("character_references", []))
            camera = CAMERA_ANGLES.get(queue_job.get("camera", "auto"), "")
        reference_paths = []
        for reference in references:
            image = reference.get("image", "")
            if not re.fullmatch(r"[0-9a-f]{64}\.png", image):
                raise RuntimeError("Ảnh tham chiếu không hợp lệ")
            reference_paths.append(str(CHARACTER_REFERENCE_DIR / image))
        if references:
            assignments = [f"Reference image {index}: {reference['character']}"
                           for index, reference in enumerate(references, 1)]
            prompt += "\n\nATTACHED CHARACTER REFERENCES:\n" + "\n".join(assignments)
        if camera:
            prompt = re.sub(r"^CAMERA:[^\n]*\n*", "", prompt)
            prompt = f"CAMERA: {camera}\nFollow this camera framing for the scene.\n\n{prompt}"
        reference_options = {"reference_images": reference_paths} if reference_paths else {}
        candidates = flow_direct.run_task(
            controller, prompt, {
                "model": config["scheduler"].get("flow_model", "auto"),
                "aspectRatio": config["scheduler"].get("aspect_ratio", "auto"),
                "outputCount": output_count,
            }, output_count, APP_RESOURCE_DIR, raise_if_batch_stopped, FlowTaskError,
            generate_dispatch_lock, wait_for_global_dispatch_slot, mark_global_dispatched,
            track_step, **early_download, **reference_options,
        )
        submitted = True
        report_flow_event("saving", int(account["id"]), job_id)
        try:
            early_results = {"prefetched": prefetched} if prefetched else {}
            paths = persist_result_images(account, candidates, job_id, output_count, controller=controller, **early_results)
        except Exception as exc:
            raise FlowTaskError(f"Đã có kết quả nhưng chưa lưu đủ ảnh: {exc}", "AMBIGUOUS", True, retry_safe=False) from exc
        report_flow_event("saved", int(account["id"]), job_id, files=paths)
        return paths
    except Exception as exc:
        failure = classify_flow_error(exc, submitted)
        if not (submitted or failure.submitted) and failure.kind != "STOPPED":
            elapsed = time.monotonic() - step_started
            reason = str(failure).partition("\n")[0].strip() or type(exc).__name__
            add_log(
                f"[Trước Generate] {account['name']} (#{account['id']}) · Prompt {job_id} · "
                f"{current_step} ({elapsed:.1f}s) · {failure.kind} · {reason}"
            )
        if failure.kind == "AMBIGUOUS" and failure.submitted and not failure.retry_safe:
            # Preserve the distinction between a known rejection and a missing result.
            failure = FlowTaskError(str(failure), "SUBMISSION_UNKNOWN", True, retry_safe=False)
        report_flow_event("failed", int(account["id"]), job_id, kind=failure.kind,
                          submitted=bool(failure.submitted), retry_safe=failure.retry_safe, error=str(failure))
        submitted = submitted or bool(failure.submitted)
        if submitted and failure.kind != "STOPPED":
            # Count at the point the generation fails, before diagnostic
            # capture/recovery work, so the 1.5-second UI poll updates at once.
            record_batch_failure(account)
            failure.batch_failure_recorded = True
        if failure.kind != "STOPPED":
            capture_flow_diagnostic(
                account,
                "after_generate" if submitted else "prompt_or_generate_click",
                failure,
                job_id,
                controller,
            )
        raise failure from exc
    finally:
        retained_cleanup = getattr(logo_output, "cleanup", None) or ()
        for _, future in prefetched.values():
            if future is not None and future not in retained_cleanup:
                future.cancel()
        if controller is not None and prepared is None:
            controller.close()


def mark_account_problem(account: dict[str, Any], failure: FlowTaskError, count_failure: bool = True) -> None:
    """Record a failure and quarantine accounts that require user action."""
    account_id = int(account["id"])
    account["runtime_state"] = "RESERVE"
    if count_failure:
        account["failure_count"] = int(account.get("failure_count", 0)) + 1
    account["status"] = "READY"
    account["cooldown_until"] = 0.0
    account["detail"] = f"Đang chờ vòng kế tiếp — {failure}"
    if failure.kind == "HUMAN_REQUIRED":
        require_account_check(
            account, "VERIFY", f"CẦN KIỂM TRA — hãy mở profile và xử lý captcha: {failure}", status="VERIFY"
        )
    elif failure.kind == "LOGIN_REQUIRED":
        require_account_check(
            account, "LOGIN_REQUIRED", f"CẦN ĐĂNG NHẬP — phiên Flow đã hết: {failure}", status="LOGIN"
        )
    elif failure.kind == "PROXY_ERROR":
        require_account_check(
            account, "PROXY_ERROR", f"LỖI PROXY — {failure}", status="PROXY"
        )
    elif failure.kind == "ABNORMAL_ACTIVITY":
        account["status"] = "READY"
        account["detail"] = f"Flow báo hoạt động bất thường; prompt được giữ để thử lại: {failure}"
    elif failure.kind == "EXTENSION_REQUIRED":
        require_account_check(
            account, "EXTENSION_REQUIRED", f"CẦN KIỂM TRA — THIẾU FLOW BRIDGE: {failure}", status="READY"
        )
    elif failure.kind in {"TECHNICAL", "AMBIGUOUS"}:
        with lock:
            streak = int(account.get("batch_technical_failures", 0)) + 1
            account["batch_technical_failures"] = streak
            if streak >= MAX_BATCH_TECHNICAL_FAILURES:
                require_account_check(
                    account, "TECHNICAL",
                    f"CẦN KIỂM TRA — lỗi kỹ thuật {streak}/{MAX_BATCH_TECHNICAL_FAILURES}; tạm rút khỏi batch: {failure}",
                    status="OFFLINE",
                )
            else:
                clear_account_check(account)
                account["runtime_state"] = "RESERVE"
                account["detail"] = f"Lỗi tạm — chuyển account và giữ prompt để thử lại: {failure}"
    elif failure.kind == "COOLDOWN":
        try:
            cooldown_seconds = float(config.get("scheduler", {}).get("account_limit_cooldown_seconds", 3600))
        except (TypeError, ValueError):
            cooldown_seconds = 3600.0
        cooldown_seconds = max(300.0, min(86400.0, cooldown_seconds))
        account["cooldown_until"] = time.time() + cooldown_seconds
        account["runtime_state"] = "COOLDOWN"
        account["detail"] = (
            f"Flow báo giới hạn account — nghỉ {cooldown_seconds:g} giây trước khi thử batch khác: {failure}"
        )
        with lock:
            batch_available_accounts.discard(account_id)
    save_config()


def register_batch_generation_failure(account: dict[str, Any], failure: FlowTaskError) -> bool:
    """Rotate an account after two consecutive retryable generation failures."""
    if failure.kind not in {"PROMPT", "COOLDOWN", "ABNORMAL_ACTIVITY", "SUBMISSION_UNKNOWN"}:
        return False
    with lock:
        rounds = int(account.get("batch_failure_rounds", 0)) + 1
        account["batch_failure_rounds"] = rounds
        if rounds < 2:
            account["detail"] = f"Lỗi tạo ảnh liên tiếp {rounds}/2 — thử lại trên cùng account: {failure}"
            return False
        account["batch_failure_rounds"] = 0
        # Return the profile to the reserve queue after repeated failures.
        account["runtime_state"] = "RESERVE"
        account["detail"] = f"Đã xuống cuối hàng dự phòng sau 2 lỗi tạo ảnh liên tiếp — {failure}"
    save_config()
    add_log(f"{account['name']}: đã lỗi tạo ảnh 2 lần liên tiếp; chuyển xuống cuối hàng dự phòng")
    return True


def record_batch_success(account: dict[str, Any], count: int = 1) -> None:
    """Record the real number of images persisted by this account."""
    count = max(1, int(count or 1))
    with lock:
        account["batch_completed"] = int(account.get("batch_completed", 0)) + count
        account["success_count"] = int(account.get("success_count", 0)) + count
        # Match the competitor: only consecutive prompt failures trigger
        # replacement, so every successful generation clears the streak.
        account["batch_failure_rounds"] = 0
        account["batch_technical_failures"] = 0


def record_batch_failure(account: dict[str, Any]) -> None:
    """Record one real generation attempt that failed, independently of retry rounds."""
    with lock:
        account["batch_failed"] = int(account.get("batch_failed", 0)) + 1


def record_batch_startup_failure(account: dict[str, Any]) -> None:
    """Count a worker/account failure that happened before a real Generate click."""
    with lock:
        account["batch_startup_failed"] = int(account.get("batch_startup_failed", 0)) + 1


def eligible_accounts() -> list[dict[str, Any]]:
    now = time.time()
    result = []
    for account in config.get("accounts", []):
        if int(account["id"]) in deferred_profile_cleanup:
            continue
        if account.get("prompt_reset_blocked"):
            if not cdp_ports_released(prompt_reset_ports(account)) or managed_browser_alive(account):
                continue
            account.pop("prompt_reset_blocked", None)
            account.pop("prompt_reset_pending_ports", None)
            if account.get("status") == "READY" and not account.get("needs_check"):
                account["detail"] = "Đã giải phóng kết nối cũ — sẵn sàng kết nối lại"
            save_config()
        recover_dead_profile_stuck(account)
        if account.get("disabled") or account.get("needs_check"):
            continue
        cooldown_until = float(account.get("cooldown_until", 0) or 0)
        # Older builds persisted a one-hour cooldown for Flow generation
        # limits/unusual-activity cards. The ring scheduler now handles these
        # with two attempts followed by reserve-tail rotation, so release that
        # legacy timer when the account itself is otherwise READY.
        if cooldown_until > now and account.get("status") == "READY" and batch_account_pool is None:
            account.update(
                cooldown_until=0.0,
                runtime_state="RESERVE",
                detail="Đã trở lại hàng dự phòng theo cơ chế luân chuyển 2 lần lỗi",
            )
            cooldown_until = 0.0
        if cooldown_until > now:
            account["runtime_state"] = "COOLDOWN"
            continue
        if account.get("status") == "COOLDOWN" and float(account.get("cooldown_until", 0)) <= now:
            account.update(status="READY", detail="Đã hết cooldown — sẵn sàng nhận nhiệm vụ", cooldown_until=0.0)
        elif cooldown_until:
            account.update(detail="Đã hết cooldown — sẵn sàng nhận nhiệm vụ", cooldown_until=0.0)
        if account.get("status") == "READY":
            result.append(account)
    priority_accounts = [item for item in result if item.get("priority")]
    regular_accounts = [item for item in result if not item.get("priority")]
    # Avoid always exhausting the lowest account IDs first while still honoring
    # the explicit priority group, matching the reserve-ring behavior.
    random.shuffle(priority_accounts)
    random.shuffle(regular_accounts)
    return priority_accounts + regular_accounts


def reload_flow_page(controller: Any, timeout: float = 45) -> None:
    controller.reload()
    deadline = time.time() + timeout
    while time.time() < deadline:
        ready = controller.eval("document.readyState === 'complete' || document.readyState === 'interactive'")
        if ready:
            return
        if stop_event.wait(0.5):
            raise FlowTaskError("Người dùng đã dừng hàng đợi", "STOPPED", False)
    raise RuntimeError("Flow không tải lại xong sau 45 giây")


@contextmanager
def project_startup_stage(account: dict[str, Any], stage: str, timeout: float):
    started = time.monotonic()
    previous_deadline = getattr(project_startup, "deadline", None)
    project_startup.deadline = started + timeout
    try:
        yield
        startup_time_left(1)
    except Exception as exc:
        elapsed = round(time.monotonic() - started, 1)
        report_flow_event("startup_stage", int(account["id"]), step=stage, elapsed_seconds=elapsed, ok=False)
        if not isinstance(exc, FlowTaskError) or exc.kind != "STOPPED":
            reason = str(exc).partition("\n")[0].strip() or type(exc).__name__
            add_log(f"[Trước Generate] {account['name']} (#{account['id']}) · {stage} ({elapsed:g}s) · {reason}")
        if isinstance(exc, FlowTaskError):
            raise
        raise FlowTaskError(f"{stage} ({elapsed:g}s): {exc}", "TECHNICAL") from exc
    else:
        elapsed = round(time.monotonic() - started, 1)
        report_flow_event("startup_stage", int(account["id"]), step=stage, elapsed_seconds=elapsed, ok=True)
    finally:
        project_startup.deadline = previous_deadline


def open_clean_project(account: dict[str, Any]) -> Any:
    """Open a fresh process and retry its connection once on a technical error."""
    try:
        return _prepare_flow_project(account)
    except FlowTaskError as failure:
        if failure.kind != "TECHNICAL":
            raise
        raise_if_batch_stopped()
        add_log(f"{account['name']}: lỗi chuẩn bị Flow; kết nối lại Playwright và tải lại tab một lần")
        report_flow_event("startup_reconnect", int(account["id"]), error=str(failure))
        return _prepare_flow_project(account, refresh_tab=True)


def _prepare_flow_project(account: dict[str, Any], *, refresh_tab: bool = False) -> Any:
    with account_browser_lock(account), project_prepare_semaphore:
        controller = None
        try:
            if not refresh_tab:
                with project_startup_stage(account, "Chuẩn bị phiên trình duyệt mới", PROJECT_STARTUP_SECONDS):
                    raise_if_batch_stopped()
                    if (account.get("pid") or account.get("helper_profile_dir")
                            or int(account["id"]) in runtime_processes):
                        if not close_account_runtime(account):
                            raise FlowTaskError("Phiên trình duyệt trước chưa dọn xong", "PROFILE_CLEANUP")
                    with lock:
                        account["port"] = free_account_port()
            start_blank = desired_browser_desktop_mode() == "HIDDEN_DESKTOP"
            browser_stage = "Mở Chrome và chờ tab khởi động" if start_blank else "Mở trình duyệt và tìm tab Flow"
            with project_startup_stage(account, browser_stage, PROJECT_STARTUP_SECONDS):
                open_browser(account, check_session=False, defer_flow_navigation=start_blank)
            with project_startup_stage(account, "Kết nối Playwright với Chrome", 45):
                target = reconnect_generation_browser(account, allow_blank=start_blank)
                account["main_target_id"] = str(target.get("id", ""))
                controller = open_flow_controller(account, target)
            if start_blank and not is_flow_session_url(controller.page.url):
                with project_startup_stage(account, "Vào trang chủ Flow", 30):
                    try:
                        controller.navigate(FLOW_URL, strict=True, wait_until="commit", timeout=20)
                    except Exception as exc:
                        raise_if_batch_stopped()
                        report_flow_event("navigation_fallback", int(account["id"]),
                                          url=FLOW_URL, fallback_url=FLOW_FALLBACK_URL, error=str(exc))
                        reason = str(exc).partition("\n")[0].strip() or type(exc).__name__
                        add_log(
                            f"[Trước Generate] {account['name']} (#{account['id']}) · "
                            f"Mở trang Flow chính · {reason} · Đang thử địa chỉ dự phòng"
                        )
                        controller.navigate(FLOW_FALLBACK_URL, strict=True, wait_until="commit")
            elif refresh_tab and is_flow_url(controller.page.url):
                with project_startup_stage(account, "Tải lại tab Flow sau khi kết nối lại", 30):
                    controller.navigate(controller.page.url, strict=True, wait_until="commit")
            with project_startup_stage(account, "Chờ giao diện Flow sẵn sàng", 25):
                page_state = controller.wait_for_flow_workspace()
            if page_state.get("email"):
                set_account_email(account, str(page_state["email"]).strip().lower())
            if page_state.get("proxyIssue") and account.get("proxy"):
                raise FlowTaskError(str(page_state.get("proxyDetail") or "Không kết nối được proxy"), "PROXY_ERROR")
            if page_state.get("verificationRequired"):
                raise FlowTaskError("Flow yêu cầu xác minh tài khoản", "HUMAN_REQUIRED")
            if page_state.get("loginRequired"):
                raise FlowTaskError("Flow yêu cầu đăng nhập", "LOGIN_REQUIRED")
            with project_startup_stage(account, "Chuẩn bị dự án Flow và ô prompt", 50):
                if start_blank:
                    keep_one_flow_tab(account)
                ensure_project_composer(controller)
            account["status"] = "READY"
            prepared, controller = controller, None
            return prepared
        finally:
            if controller is not None:
                controller.close()


def active_account_count(total_accounts: int, requested_threads: int) -> int:
    """Honor the configured thread count, capped by usable accounts."""
    return min(max(0, total_accounts), max(1, min(MAX_ACTIVE_THREADS, requested_threads)))


selected_batch_jobs: frozenset[int] | None = None
flow_worker_slot = threading.local()


def image_batch_jobs():
    if selected_batch_jobs is None:
        return jobs
    return [job for job in jobs if job["id"] in selected_batch_jobs]


def run_selected_image_batch(job_ids: frozenset[int]) -> None:
    global selected_batch_jobs
    selected_batch_jobs = job_ids
    try:
        run_batch()
    finally:
        selected_batch_jobs = None


def reject_waiting_jobs_for_account(account_id: int, failure: FlowTaskError) -> None:
    """Prevent a preparation failure from spinning around the ring forever."""
    with lock:
        for job in image_batch_jobs():
            if job["status"] not in {"WAITING", "RETRY"}:
                continue
            failed_accounts = {int(x) for x in job.get("failed_account_ids", [])}
            failed_accounts.add(account_id)
            job["failed_account_ids"] = sorted(failed_accounts)
            if batch_available_accounts - failed_accounts:
                job.update(
                    status="RETRY",
                    account_id=0,
                    retry_ready_at=time.time(),
                    detail=f"{failure}; đang chờ account khác",
                )
            else:
                job.update(status="RETRY", account_id=0, retry_ready_at=time.time(),
                           detail=f"Chờ account có thể chuẩn bị Flow: {failure}")


def requeue_image_job(job: dict[str, Any], detail: str) -> None:
    """Append a failed image job to the queue while holding lock."""
    job.update(status="RETRY", account_id=0, retry_ready_at=time.time(), detail=detail)
    jobs.remove(job)
    jobs.append(job)


def release_running_jobs_for_account(account_id: int, detail: str) -> None:
    """Return work owned by a crashed/stuck worker to the shared queue."""
    with lock:
        for job in list(image_batch_jobs()):
            if job.get("status") == "RUNNING" and int(job.get("account_id", 0) or 0) == account_id:
                job["retry_count"] = int(job.get("retry_count", 0)) + 1
                requeue_image_job(job, detail)
        sync_jobs_to_project()


def run_account_worker(account: dict[str, Any]) -> bool:
    with ExitStack() as prepared_session:
        return run_prepared_account_worker(account, prepared_session)


def run_prepared_account_worker(account: dict[str, Any], prepared_session: ExitStack) -> bool:
    """Finish the initial pass before retrying jobs in queue order."""
    account_id = int(account["id"])
    if account.get("disabled"):
        account["runtime_state"] = "STOPPED"
        return False
    account["runtime_state"] = "ACTIVE"
    try:
        prepared = open_clean_project(account)
        if prepared is not None:
            prepared_session.callback(prepared.close)
        account["prep_failure_count"] = 0
        add_log(f"{account['name']}: dự án Flow đã sẵn sàng")
    except Exception as exc:
        failure = classify_flow_error(exc)
        if failure.kind == "STOPPED":
            account["runtime_state"] = "STANDBY"
            return True
        record_batch_startup_failure(account)
        add_log(f"{account['name']}: không chuẩn bị được dự án Flow — {failure}")
        report_flow_event("prepare_failed", account_id, kind=failure.kind, error=str(failure))
        if failure.kind == "PROMPT":
            failure = FlowTaskError(str(failure), "TECHNICAL", False)
        if failure.kind == "ACCOUNT_STATE_UNKNOWN":
            # The session check already recorded the diagnosis and removed this account.
            save_config()
        elif failure.kind == "PROFILE_CLEANUP":
            with lock:
                batch_available_accounts.discard(account_id)
                if not account.get("needs_check"):
                    account["detail"] = str(failure)
            save_config()
        else:
            mark_account_problem(account, failure, count_failure=False)
        account["replacement_wait_seconds"] = 5.0
        return False

    while not stop_event.is_set():
        if account.get("disabled"):
            account["runtime_state"] = "STOPPED"
            add_log(f"{account['name']}: đã Stop; chuyển slot cho account dự phòng")
            return False
        with lock:
            if getattr(flow_worker_slot, "number", 0) > config["scheduler"]["active_threads"]:
                flow_worker_slot.retiring = True
                return True
            now = time.time()
            first_pass_pending = any(
                j["status"] in {"WAITING", "RUNNING"} and not j.get("retry_count") for j in image_batch_jobs()
            )
            account_jobs = [
                j for j in image_batch_jobs()
                if j["status"] in {"WAITING", "RETRY"}
                and (
                    account_id not in j.get("failed_account_ids", [])
                    or not batch_available_accounts.difference(j.get("failed_account_ids", []))
                )
            ]
            pending = next(
                (j for j in account_jobs
                 if (j["status"] != "RETRY" or not first_pass_pending)
                 and float(j.get("retry_ready_at", 0.0)) <= now),
                None,
            )
            unfinished = any(j["status"] in {"WAITING", "RETRY", "RUNNING"} for j in image_batch_jobs())
            if pending is not None:
                attempt = int(pending.get("retry_count", 0)) + 1
                pending.update(
                    status="RUNNING",
                    account_id=account_id,
                    detail=f"Đang chạy trên {account['name']} — lần {attempt}",
                )
        if pending is None:
            if not unfinished:
                account["runtime_state"] = "STANDBY"
                break
            if first_pass_pending:
                stop_event.wait(0.5)
                continue
            if account_jobs:
                next_ready_at = min(float(j.get("retry_ready_at", 0.0)) for j in account_jobs)
                if next_ready_at > time.time():
                    stop_event.wait(min(0.5, next_ready_at - time.time()))
                    continue
            waiting_for_other = any(j["status"] in {"WAITING", "RETRY"} for j in image_batch_jobs())
            if waiting_for_other:
                account["runtime_state"] = "STANDBY"
                add_log(f"{account['name']}: không còn prompt phù hợp; chuyển slot cho account dự phòng")
                return False
            # Stay alive while another account is working: its prompt may fail
            # and must then be picked up immediately by this account.
            if stop_event.wait(0.5):
                account["runtime_state"] = "STANDBY"
                return True
            continue

        try:
            output_dir = result_output_directory()
            logo_output.in_batch = True
            logo_output.cleanup = None
            logo_output.replacing = bool(pending.get("result") or pending.get("results"))
            try:
                if prepared is None:
                    results = generate_one(account, pending["prompt"], pending["id"])
                else:
                    results = generate_one(account, pending["prompt"], pending["id"], prepared=prepared)
                cleanup = logo_output.cleanup
            finally:
                logo_output.in_batch = False
                logo_output.cleanup = None
                logo_output.replacing = False
            with lock:
                if cleanup and results:
                    pending.update(status="PROCESSING", detail="LaMa đang xóa logo", logo_sources=results)
                else:
                    pending.update(status="DONE", redo_pending=False, detail=f"Hoàn tất {len(results)} ảnh",
                                   result=results[0] if results else "", results=results)
                record_batch_success(account, len(results))
                sync_jobs_to_project()
                if cleanup and results:
                    logo_finalizer.submit(finish_logo_cleanup, pending, results, output_dir, cleanup)
            add_log(f"Prompt {pending['id']}: đã tải {len(results)} ảnh từ {account['name']}")
            with lock:
                more_prompts = any(j["status"] in {"WAITING", "RETRY", "RUNNING"} for j in image_batch_jobs())
                if more_prompts:
                    # A healthy profile owns its worker for the lifetime of the
                    # batch. Keep the browser/session warm while it rests;
                    # reserve profiles are replacements,
                    # not round-robin participants after every success.
                    account["runtime_state"] = "ACTIVE"
                    account["detail"] = "Tạo thành công — nghỉ 3 giây trước khi nhận prompt tiếp"
            if more_prompts:
                stop_event.wait(FLOW_ACCOUNT_SUCCESS_REST_SECONDS)
                continue
        except Exception as exc:
            failure = classify_flow_error(exc, getattr(exc, "submitted", False))
            if failure.kind == "STOPPED":
                with lock:
                    pending.update(status="RETRY" if pending.get("retry_count") else "WAITING",
                                   account_id=0, detail="Đã dừng; prompt được giữ lại")
                    account["runtime_state"] = "STANDBY"
                    sync_jobs_to_project()
                return True
            if failure.submitted and not getattr(failure, "batch_failure_recorded", False):
                record_batch_failure(account)
            elif not failure.submitted:
                record_batch_startup_failure(account)
            counts_toward_rotation = failure.kind in {"ABNORMAL_ACTIVITY", "SUBMISSION_UNKNOWN"} or (
                failure.submitted and failure.kind == "PROMPT"
            )
            resting = counts_toward_rotation and register_batch_generation_failure(account, failure)
            if counts_toward_rotation and not resting:
                with lock:
                    failed_accounts = {int(x) for x in pending.get("failed_account_ids", [])}
                    failed_accounts.discard(account_id)
                    pending.update(
                        retry_count=attempt,
                        failed_account_ids=sorted(failed_accounts),
                    )
                    requeue_image_job(pending, f"Lỗi tạo ảnh trên {account['name']}; chờ thử lại cuối hàng: {failure}")
                    account["runtime_state"] = "ACTIVE"
                    account["detail"] = f"Lỗi tạo ảnh liên tiếp 1/2: {failure}"
                    sync_jobs_to_project()
                add_log(f"Prompt {pending['id']}: xuống cuối hàng đợi sau lỗi trên {account['name']}")
                stop_event.wait(FLOW_ACCOUNT_SUCCESS_REST_SECONDS)
                continue
            with lock:
                account["replacement_wait_seconds"] = 3.0 if resting else 5.0
            if resting:
                with lock:
                    account["failure_count"] = int(account.get("failure_count", 0)) + 1
                    account["status"] = "READY"
                    account["cooldown_until"] = 0.0
                    account["runtime_state"] = "RESERVE"
                    account["detail"] = f"Đã xuống cuối hàng dự phòng sau 2 lỗi tạo ảnh liên tiếp — {failure}"
                save_config()
            else:
                mark_account_problem(account, failure, count_failure=failure.submitted)
            with lock:
                failed_accounts = {int(x) for x in pending.get("failed_account_ids", [])}
                failed_accounts.add(account_id)
                pending["retry_count"] = attempt
                available_accounts = set(batch_available_accounts)
                untried_accounts = available_accounts - failed_accounts
                if available_accounts and not untried_accounts:
                    pending["retry_round"] = int(pending.get("retry_round", 0)) + 1
                    failed_accounts.difference_update(available_accounts)
                pending["failed_account_ids"] = sorted(failed_accounts)
                requeue_image_job(
                    pending,
                    f"Đã xuống cuối hàng đợi sau lỗi trên {account['name']}: {failure}" if available_accounts else
                    f"Không còn account khả dụng; giữ prompt để chạy lại ở batch sau: {failure}",
                )
                sync_jobs_to_project()
            if available_accounts:
                add_log(f"Prompt {pending['id']}: lỗi trên {account['name']}, đã chuyển cho account khác")
            else:
                add_log(f"Prompt {pending['id']}: giữ lại cho batch sau vì không còn account khả dụng — {failure}")
            add_log(f"{account['name']}: xuống cuối hàng dự phòng ({failure.kind}); scheduler sẽ gọi account kế tiếp")
            return False
    account["runtime_state"] = "STANDBY"
    return True


def take_ready_batch_account(account_pool: queue.Queue) -> dict[str, Any] | None:
    """Claim a ready profile, leaving accounts still resting in the queue."""
    with lock:
        now = time.time()
        for _ in range(account_pool.qsize()):
            account = account_pool.get_nowait()
            account_id = int(account["id"])
            if account.get("disabled") or account_id not in batch_available_accounts or account_id in batch_active_accounts:
                continue
            if float(account.get("cooldown_until", 0) or 0) > now:
                account_pool.put(account)
                continue
            account["cooldown_until"] = 0.0
            batch_active_accounts.add(account_id)
            account.update(batch_attempted=True, runtime_state="ACTIVE")
            return account
    return None


def return_verified_account_to_batch(account: dict[str, Any], *, after_cleanup: bool = False) -> None:
    """Queue a verified profile once the previous worker has released it."""
    account_id = int(account["id"])
    with lock:
        if (
            batch_account_pool is None or stop_event.is_set()
            or account_id in batch_available_accounts or account_id in batch_active_accounts
            or account.get("runtime_state") == "CLEANUP"
            or account.get("disabled") or account.get("needs_check") or account.get("status") != "READY"
            or account.get("prompt_reset_blocked")
            or int(account.get("batch_technical_failures", 0)) >= MAX_BATCH_TECHNICAL_FAILURES
            or not any(job["status"] in {"WAITING", "RETRY"} for job in image_batch_jobs())
        ):
            return
        batch_available_accounts.add(account_id)
        reason = "Đã đóng phiên trình duyệt cũ" if after_cleanup else "Đã kiểm tra Flow"
        account.update(runtime_state="RESERVE", detail=f"{reason} — trở lại hàng dự phòng")
        batch_account_pool.put(account)
        add_log(f"{account['name']}: {reason} — trở lại hàng dự phòng của lượt đang chạy")


def finish_deferred_profile_cleanup(account: dict[str, Any], account_pool: queue.Queue) -> None:
    """Keep checking a tracked profile while its batch can still use it."""
    account_id = int(account["id"])
    deadline = time.monotonic() + PROFILE_CLEANUP_TIMEOUT_SECONDS
    closed = False
    try:
        while True:
            with lock:
                if (batch_account_pool is not account_pool or deferred_profile_cleanup.get(account_id) is not account_pool
                        or stop_event.is_set() or account.get("disabled")):
                    break
            try:
                with account_browser_lock(account):
                    closed = close_account_runtime(account)
            except Exception as exc:
                add_log(f"{account['name']}: chưa khôi phục được profile sau khi dọn nền — {exc}")
            if closed:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with lock:
                    if not batch_available_accounts:
                        add_log(f"{account['name']}: hết thời gian chờ giải phóng phiên trình duyệt cũ")
                        break
                remaining = PROFILE_CLEANUP_RETRY_SECONDS
            if stop_event.wait(min(PROFILE_CLEANUP_RETRY_SECONDS, remaining)):
                break
    finally:
        with lock:
            if deferred_profile_cleanup.get(account_id) is account_pool:
                deferred_profile_cleanup.pop(account_id, None)
                if account.get("runtime_state") == "CLEANUP":
                    account["runtime_state"] = "STOPPED" if account.get("disabled") else "STANDBY"
                if closed and batch_account_pool is account_pool:
                    return_verified_account_to_batch(account, after_cleanup=True)
            save_config()


def run_worker_slot(slot_no: int, account_pool: queue.Queue) -> None:
    """Pin a healthy account to the slot; replace it only after failure."""
    is_replacement = False
    waiting_logged = False
    while not stop_event.is_set():
        with lock:
            if slot_no > config["scheduler"]["active_threads"]:
                return
            account = take_ready_batch_account(account_pool)
            browser_run_mode = config["scheduler"].get("browser_run_mode", "hidden_desktop")
        if account is None:
            with lock:
                cleanup_pending = any(pool is account_pool for pool in deferred_profile_cleanup.values())
                can_wait = (bool(batch_available_accounts) or cleanup_pending) and any(
                    job["status"] in {"WAITING", "RETRY", "RUNNING"} for job in image_batch_jobs()
                )
            if not can_wait:
                return
            if not waiting_logged:
                add_log(f"Luồng {slot_no}: đang chờ account khả dụng")
                waiting_logged = True
            if stop_event.wait(0.5):
                return
            continue
        waiting_logged = False
        account_id = int(account["id"])
        if is_replacement:
            add_log(f"Luồng {slot_no}: thay ngay bằng {account['name']}")
        else:
            add_log(f"Luồng {slot_no}: kích hoạt {account['name']}")
        report_flow_event("account_activated", account_id, slot=slot_no, replacement=is_replacement)
        flow_worker_slot.number = slot_no
        flow_worker_slot.retiring = False
        flow_worker_slot.browser_run_mode = browser_run_mode
        try:
            completed = run_account_worker(account)
        except Exception as exc:
            completed = False
            record_batch_startup_failure(account)
            release_running_jobs_for_account(
                account_id,
                f"Luồng account bị gián đoạn; prompt đã trả về hàng đợi: {exc}",
            )
            require_account_check(
                account, "WORKER_CRASH", f"CẦN KIỂM TRA — worker lỗi ngoài dự kiến: {exc}", status="READY"
            )
            add_log(f"Luồng {slot_no}: worker {account['name']} lỗi ngoài dự kiến — {exc}")
        finally:
            retiring = flow_worker_slot.retiring
            del flow_worker_slot.number
            del flow_worker_slot.retiring
            del flow_worker_slot.browser_run_mode
        # Give the old profile a bounded attempt to close. Failed profiles
        # stay out of the queue while cleanup continues in the background.
        with lock:
            account["runtime_state"] = "CLEANUP"
        try:
            with account_browser_lock(account):
                browser_closed = close_account_runtime(account)
        except Exception as exc:
            browser_closed = False
            add_log(f"Luồng {slot_no}: lỗi khi đóng profile {account['name']} — {exc}")
        add_log(
            f"Luồng {slot_no}: đã đóng profile {account['name']}"
            if browser_closed else
            f"Luồng {slot_no}: không xác nhận được profile {account['name']} đã đóng"
        )
        with lock:
            batch_active_accounts.discard(account_id)
            if not browser_closed:
                # Never recycle a profile whose old browser still owns its
                # profile/port; doing so is the main cause of CDP hangs.
                batch_available_accounts.discard(account_id)
                if batch_account_pool is account_pool:
                    deferred_profile_cleanup[account_id] = account_pool
            still_available = account_id in batch_available_accounts
            if account.get("disabled"):
                account["runtime_state"] = "STOPPED"
            elif deferred_profile_cleanup.get(account_id) is account_pool:
                account["runtime_state"] = "CLEANUP"
                if not completed:
                    account["cooldown_until"] = max(float(account.get("cooldown_until", 0) or 0),
                                                    time.time() + ACCOUNT_ROTATION_COOLDOWN_SECONDS)
            elif not still_available:
                account["runtime_state"] = "STANDBY"
            else:
                account["runtime_state"] = "STANDBY"
                if retiring:
                    account.update(runtime_state="RESERVE", detail="Đang chờ ở vòng account dự phòng")
                    account_pool.put(account)
                elif not completed:
                    account.update(
                        cooldown_until=max(
                            float(account.get("cooldown_until", 0) or 0),
                            time.time() + ACCOUNT_ROTATION_COOLDOWN_SECONDS,
                        ),
                        runtime_state="COOLDOWN",
                        detail=f"Đang nghỉ trước khi nhận prompt tiếp — {account.get('detail', '')}",
                    )
        if not browser_closed and batch_account_pool is account_pool:
            threading.Thread(
                target=finish_deferred_profile_cleanup, args=(account, account_pool),
                name=f"flow-profile-cleanup-{account_id}", daemon=True,
            ).start()
        if completed:
            return
        if stop_event.wait(float(account.pop("replacement_wait_seconds", 0.0))):
            return
        with lock:
            still_available = account_id in batch_available_accounts and not account.get("disabled")
            if still_available:
                account_pool.put(account)
        if still_available:
            add_log(f"Luồng {slot_no}: {account['name']} vào hàng dự phòng và nghỉ trước khi được gọi lại")
        elif not browser_closed and not account.get("needs_check"):
            add_log(f"Luồng {slot_no}: đang dọn trình duyệt của {account['name']}; gọi account dự phòng")
        elif not account.get("disabled"):
            add_log(f"Luồng {slot_no}: {account['name']} cần người dùng xử lý; gọi account dự phòng")
        else:
            add_log(f"Luồng {slot_no}: {account['name']} đã Stop; gọi account dự phòng")
        is_replacement = True


def run_batch() -> None:
    global last_global_dispatch_at, batch_report, batch_account_pool, logo_worker
    # The start endpoint clears this before launching the thread. Clearing it
    # here creates a race where an immediate Stop click is silently erased.
    last_global_dispatch_at = 0.0
    reset_result_dedup_states()
    add_log("Bắt đầu tạo ảnh — mỗi worker mở một phiên Playwright mới")
    with lock:
        batch_timing["started_at"] = time.time()
        batch_timing["finished_at"] = 0.0
        usable = eligible_accounts()
        batch_report = BatchReport(DATA_DIR / "reports", {
            key: config.get("scheduler", {}).get(key) for key in (
                "runtime_engine", "active_threads", "flow_model", "aspect_ratio",
                "images_per_prompt", "submit_gap", "browser_run_mode", "allow_locked_profile_clone",
                "logo_cleanup_threads")
        }, usable)
        config["last_report_path"] = str(batch_report.path)
        requested_threads = max(
            1,
            min(MAX_ACTIVE_THREADS, int(config.get("scheduler", {}).get("active_threads", DEFAULT_ACTIVE_THREADS))),
        )
        active_count = active_account_count(len(usable), requested_threads)
        batch_active_accounts.clear()
        batch_available_accounts.clear()
        batch_available_accounts.update(int(a["id"]) for a in usable)
        for account in config.get("accounts", []):
            account["batch_completed"] = 0
            account["batch_failed"] = 0
            account["batch_startup_failed"] = 0
            account["batch_attempted"] = False
        for index, account in enumerate(usable):
            account["prep_failure_count"] = 0
            account["batch_failure_rounds"] = 0
            account["batch_technical_failures"] = 0
            account["runtime_state"] = "ACTIVE" if index < active_count else "RESERVE"
            account["detail"] = (
                "Đang chuẩn bị lượt tạo ảnh mới"
                if index < active_count else
                "Đang chờ ở vòng account dự phòng"
            )
        for job in image_batch_jobs():
            if job["status"] in {"WAITING", "RETRY"}:
                job["account_id"] = 0
                job["failed_account_ids"] = []
                job["retry_round"] = 0
    account_pool: queue.Queue = queue.Queue()
    for account in usable:
        account_pool.put(account)
    with lock:
        batch_account_pool = account_pool
    add_log(
        f"Bắt đầu với {active_count}/{len(usable)} account chạy; "
        f"{max(0, len(usable) - active_count)} account dự phòng theo cấu hình luồng"
    )
    workers = {}

    def start_slot(slot_no):
        worker = threading.Thread(target=run_worker_slot, args=(slot_no, account_pool),
                                  name=f"flow-slot-{slot_no}", daemon=True)
        workers[slot_no] = worker
        worker.start()

    try:
        with ThreadPoolExecutor(max_workers=MAX_LOGO_CLEANUP_THREADS, thread_name_prefix="lama") as executor:
            with lock:
                logo_worker = executor
            for slot_no in range(1, active_count + 1):
                start_slot(slot_no)
            while alive := {slot for slot, worker in workers.items() if worker.is_alive()}:
                with lock:
                    if not stop_event.is_set() and any(
                        job["status"] in {"WAITING", "RETRY"} for job in image_batch_jobs()
                    ):
                        target = active_account_count(len(batch_available_accounts), config["scheduler"]["active_threads"])
                        # Count retiring workers until they release their profiles.
                        capacity = max(0, target - len(alive))
                        missing = [slot for slot in range(1, config["scheduler"]["active_threads"] + 1)
                                   if slot not in alive]
                        for slot_no in missing[:capacity]:
                            start_slot(slot_no)
                workers[next(iter(alive))].join(timeout=0.25)
    finally:
        with lock:
            logo_worker = None
    logo_finalizer.submit(lambda: None).result()
    try:
        (result_output_directory() / ".lama-pending").rmdir()
    except OSError:
        pass
    with lock:
        batch_account_pool = None
        batch_active_accounts.clear()
        batch_available_accounts.clear()
        batch_timing["finished_at"] = time.time()
        for account in config.get("accounts", []):
            if account.get("runtime_state") in {"ACTIVE", "RESERVE"}:
                account["runtime_state"] = "STANDBY"
        remaining = sum(j["status"] in {"WAITING", "RETRY", "RUNNING"} for j in image_batch_jobs())
        save_config()
    if stop_event.is_set():
        add_log("Hàng đợi đã được người dùng dừng")
    elif remaining:
        add_log(f"Hàng đợi dừng khi vẫn còn {remaining} prompt")
    else:
        held = sum(job.get("status") in {"FAILED", "PENDING_AFTER_ACCOUNT_LIMIT"} for job in image_batch_jobs())
        add_log(f"Không còn prompt đang chờ; {held} prompt lỗi cần kiểm tra" if held else
                "Không còn prompt đang chờ; hàng đợi hoàn tất")
    add_log("Hàng đợi đã dừng")
    if batch_report is not None:
        try:
            batch_report.finish(jobs, config.get("accounts", []))
            add_log(f"Đã lưu báo cáo: {batch_report.path}")
        except OSError as exc:
            add_log(f"Không lưu được báo cáo cuối batch: {exc}")


def parse_srt_timestamp(value: str) -> float:
    """Convert an SRT timestamp to seconds."""
    match = re.fullmatch(r"\s*(\d+):(\d{2}):(\d{2})[,.](\d{3})\s*", value)
    if not match:
        raise ValueError(f"Mốc thời gian SRT không hợp lệ: {value}")
    hours, minutes, seconds, millis = (int(part) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds + millis / 1000


def format_audio_time(seconds: float) -> str:
    millis = max(0, round(seconds * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


def parse_srt(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
    blocks = re.split(r"\n\s*\n", raw.strip())
    cues: list[dict[str, Any]] = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        timing_index = next((i for i, line in enumerate(lines) if "-->" in line), -1)
        if timing_index < 0:
            continue
        start_text, end_text = (part.strip().split()[0] for part in lines[timing_index].split("-->", 1))
        start, end = parse_srt_timestamp(start_text), parse_srt_timestamp(end_text)
        if end <= start:
            continue
        content = " ".join(re.sub(r"<[^>]+>", "", line) for line in lines[timing_index + 1:]).strip()
        cues.append({"start": start, "end": end, "content": content})
    if not cues:
        raise ValueError("File SRT không có đoạn thời gian hợp lệ")
    return cues


def apply_txt_content(cues: list[dict[str, Any]], txt_path: Path) -> str:
    try:
        text = read_voice_text(txt_path)
    except UnicodeDecodeError:
        text = txt_path.read_text(encoding="utf-8-sig", errors="replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) == len(cues):
        for cue, content in zip(cues, lines):
            cue["content"] = content
        return ""
    return (
        f"TXT có {len(lines)} dòng, SRT có {len(cues)} mốc; "
        "tool dùng nội dung trong SRT để bảo đảm đúng thời gian."
    )


def merge_audio_cues(cues: list[dict[str, Any]], max_words: int, enabled: bool) -> list[dict[str, Any]]:
    if not enabled:
        return [dict(cue) for cue in cues]
    # A single subtitle can itself exceed the limit. Split its text and divide
    # the available timestamp proportionally so every exported row respects it.
    bounded_cues: list[dict[str, Any]] = []
    for cue in cues:
        words = cue["content"].split()
        if len(words) <= max_words:
            bounded_cues.append(dict(cue))
            continue
        duration = cue["end"] - cue["start"]
        for offset in range(0, len(words), max_words):
            chunk = words[offset:offset + max_words]
            start_ratio = offset / len(words)
            end_ratio = min(1.0, (offset + len(chunk)) / len(words))
            bounded_cues.append({
                "start": cue["start"] + duration * start_ratio,
                "end": cue["start"] + duration * end_ratio,
                "content": " ".join(chunk),
            })
    groups: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for cue in bounded_cues:
        cue_words = len(cue["content"].split())
        current_words = len(current["content"].split()) if current else 0
        if current and current_words + cue_words <= max_words:
            current["end"] = cue["end"]
            current["content"] = f"{current['content']} {cue['content']}".strip()
        else:
            current = dict(cue)
            groups.append(current)
    # Subtitle generators sometimes emit a cue containing only a connective
    # such as "lẽ," or "và". It is unusable as a standalone audio/image
    # prompt, so attach every 1–3 word fragment to its preceding scene. A
    # small overflow above max_words is preferable to a meaningless segment.
    minimum_words = min(4, max_words)
    index = 0
    while index < len(groups):
        word_count = len(groups[index]["content"].split())
        if word_count >= minimum_words or len(groups) == 1:
            index += 1
            continue
        if index > 0:
            groups[index - 1]["end"] = groups[index]["end"]
            groups[index - 1]["content"] = f"{groups[index - 1]['content']} {groups[index]['content']}".strip()
            groups.pop(index)
        else:
            groups[1]["start"] = groups[0]["start"]
            groups[1]["content"] = f"{groups[0]['content']} {groups[1]['content']}".strip()
            groups.pop(0)
    return groups


def safe_audio_name(content: str, index: int, automatic: bool) -> str:
    if not automatic:
        return f"audio_{index:03d}.mp3"
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", content).strip(" .")
    stem = re.sub(r"\s+", "_", stem)[:64].rstrip(" ._")
    return f"{index:03d}_{stem or 'audio'}.mp3"


def run_audio_split(payload: dict[str, Any], *, detached_manifest: Path | None = None,
                    stop: threading.Event | None = None) -> None:
    status = automatic_audio_state if detached_manifest is not None else audio_state
    if detached_manifest is not None:
        with audio_lock:
            status.clear()
            status.update(results=[], running=True, status="Đang đọc dữ liệu", total=0, progress=0,
                          warning="", project_root=str(payload["project_root"]), output_dir=str(payload["output_dir"]))
    if stop is None:
        stop = threading.Event() if detached_manifest is not None else audio_stop_event
    txt_path = Path(payload["txt_path"])
    srt_path = Path(payload["srt_path"])
    media_path = Path(payload["media_path"])
    output_dir = Path(payload["output_dir"])
    project_root = Path(payload["project_root"])
    manifest_path = detached_manifest or DATA_DIR / "audio-projects" / uuid.uuid4().hex / PROJECT_MANIFEST
    try:
        cues = parse_srt(srt_path)
        warning = apply_txt_content(cues, txt_path) if detached_manifest is None else ""
        segments = merge_audio_cues(cues, int(payload["max_words"]), bool(payload["limit_enabled"]))
        output_dir.mkdir(parents=True, exist_ok=True)
        manifest_data = {
            "version": 1,
            "project_name": payload["project_name"],
            "project_root": str(project_root),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "source": {"txt": str(txt_path), "srt": str(srt_path), "media": str(media_path)},
            "style": None,
            "segments": [
                {
                    "id": index,
                    "start": segment["start"],
                    "end": segment["end"],
                    "time": f"{format_audio_time(segment['start'])} – {format_audio_time(segment['end'])}",
                    "content": segment["content"],
                    "audio": f"{PROJECT_AUDIO_DIR}/{index}.mp3",
                    "prompt": "",
                    "image": f"{PROJECT_IMAGE_DIR}/{index}.png",
                    "status": "AUDIO_WAITING",
                }
                for index, segment in enumerate(segments, 1)
            ],
        }
        if detached_manifest is not None and manifest_path.is_file():
            manifest_data = read_project_manifest(manifest_path)
        else:
            write_project_manifest(manifest_data, manifest_path)
        if detached_manifest is None:
            with lock:
                if prompt_progress["active"] or any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
                    raise RuntimeError("H?y ch? l??t t?o prompt ho?c t?o ?nh k?t th?c tr??c khi chuy?n d? ?n")
                activate_project(manifest_path, manifest_data)
                jobs.clear()
        with audio_lock:
            status.update(total=len(segments), progress=0, results=[], warning=warning,
                               output_dir=str(output_dir), project_root=str(project_root), status="Đang chuẩn bị tách audio")
        ffmpeg = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
        if not ffmpeg:
            raise FileNotFoundError("Không tìm thấy FFmpeg trong PATH")
        for index, segment in enumerate(segments, 1):
            if stop.is_set():
                with audio_lock:
                    status["status"] = "Đã dừng theo yêu cầu"
                break
            file_name = f"{index}.mp3"
            output_path = output_dir / file_name
            if (detached_manifest is not None and manifest_data["segments"][index - 1]["status"] == "AUDIO_DONE"
                    and output_path.is_file() and output_path.stat().st_size > 0):
                with audio_lock:
                    status["results"].append(project_audio_result(project_root, manifest_data["segments"][index - 1]))
                    status["progress"] = index
                continue
            row = {
                "id": index,
                "time": f"{format_audio_time(segment['start'])} – {format_audio_time(segment['end'])}",
                "content": segment["content"],
                "file": str(output_path),
                "status": "PROCESSING",
                "detail": "Đang xử lý",
            }
            with audio_lock:
                status["results"].append(row)
                status["status"] = f"Đang tách đoạn {index}/{len(segments)}"
            command = [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{segment['start']:.3f}", "-to", f"{segment['end']:.3f}",
                "-i", str(media_path), "-vn", "-codec:a", "libmp3lame", "-q:a", "2", str(output_path),
            ]
            completed = subprocess.run(command, capture_output=True, text=True,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with audio_lock:
                if completed.returncode == 0 and output_path.is_file() and output_path.stat().st_size > 0:
                    row.update(status="DONE", detail="Đã tạo")
                    manifest_data["segments"][index - 1]["status"] = "AUDIO_DONE"
                else:
                    message = (completed.stderr or "FFmpeg không tạo được file").strip().splitlines()[-1]
                    row.update(status="FAILED", detail=message)
                    manifest_data["segments"][index - 1]["status"] = "AUDIO_FAILED"
                status["progress"] = index
            write_project_manifest(manifest_data, manifest_path)
        with audio_lock:
            if not stop.is_set():
                failed = sum(row["status"] == "FAILED" for row in status["results"])
                status["status"] = f"Hoàn tất {len(segments) - failed}/{len(segments)} đoạn"
    except Exception as exc:
        with audio_lock:
            status["status"] = f"Lỗi: {exc}"
        add_log(f"Tách audio thất bại: {exc}")
    finally:
        with audio_lock:
            status["running"] = False


def choose_local_path(kind: str) -> str:
    """Open a native Windows picker without uploading large media through Flask."""
    if os.name != "nt":
        raise RuntimeError("Chức năng chọn đường dẫn hiện hỗ trợ Windows")
    # The backend normally runs hidden, so a picker without an owner can open
    # behind the dashboard and look as if the button did nothing. Use a tiny
    # topmost owner window to guarantee that the native dialog is visible.
    owner_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$owner=New-Object System.Windows.Forms.Form; "
        "$owner.Text='TOOL V1 RING';$owner.TopMost=$true;$owner.ShowInTaskbar=$false; "
        "$owner.StartPosition='CenterScreen';$owner.Size=New-Object Drawing.Size(1,1); "
        "$owner.Opacity=0.01;$owner.Show();$owner.Activate(); "
    )
    picker_env = os.environ.copy()
    last_manifest = Path(str(config.get("last_project_manifest", "")))
    active_root = str(project_state.get("root") or "")
    initial_dir = Path(active_root) if active_root else (last_manifest.parent if last_manifest.is_file() else Path.home() / "Downloads")
    if initial_dir.is_dir():
        picker_env["FLOW_PICKER_INITIAL_DIR"] = str(initial_dir)
    if kind == "folder":
        script = owner_script + (
            "$d=New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description='Chọn nơi lưu thư mục dự án'; "
            "if($env:FLOW_PICKER_INITIAL_DIR){$d.SelectedPath=$env:FLOW_PICKER_INITIAL_DIR}; "
            "try{if($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK){[Console]::OutputEncoding=[Text.Encoding]::UTF8;Write-Output $d.SelectedPath}}finally{$owner.Close();$owner.Dispose()}"
        )
        result = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script], capture_output=True,
                                text=True, encoding="utf-8", env=picker_env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout.strip()
    filters = {
        "txt": "Text (*.txt)|*.txt|All files (*.*)|*.*",
        "txt-list": "Text (*.txt)|*.txt",
        "srt": "Subtitle (*.srt)|*.srt|All files (*.*)|*.*",
        "media": "Audio/Video|*.mp3;*.wav;*.m4a;*.aac;*.flac;*.mp4;*.mkv;*.mov;*.avi;*.webm|All files (*.*)|*.*",
        "project": "Prompt project (prompts.json)|prompts.json|JSON (*.json)|*.json",
    }
    multiple = kind == "txt-list"
    selection = "$d.FileNames | ForEach-Object {Write-Output $_}" if multiple else "Write-Output $d.FileName"
    script = owner_script + (
        "$d=New-Object System.Windows.Forms.OpenFileDialog; "
        f"$d.Filter='{filters.get(kind, filters['media'])}'; "
        f"$d.Multiselect=${str(multiple).lower()};$d.RestoreDirectory=$true; "
        "if($env:FLOW_PICKER_INITIAL_DIR){$d.InitialDirectory=$env:FLOW_PICKER_INITIAL_DIR}; "
        "try{if($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK){"
        f"[Console]::OutputEncoding=[Text.Encoding]::UTF8;{selection}"
        "}}finally{$owner.Close();$owner.Dispose()}"
    )
    result = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script], capture_output=True,
                            text=True, encoding="utf-8", env=picker_env,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode != 0:
        raise RuntimeError((result.stderr or "Windows không mở được hộp chọn file").strip())
    return result.stdout.strip()


@app.get("/api/picker/<kind>")
def pick_file(kind: str):
    if kind not in {"txt", "srt", "media", "folder", "project"}:
        return jsonify(error="Loại file không hợp lệ"), 400
    try:
        path = choose_local_path(kind)
        if path and kind in {"txt", "srt", "media"}:
            with lock:
                config.setdefault("audio_input_paths", {})[kind] = path
                save_config()
        return jsonify(path=path)
    except Exception as exc:
        return jsonify(error=f"Không mở được hộp chọn file: {exc}"), 500


@app.get("/api/audio/state")
def get_audio_state():
    with lock, audio_lock:
        state = {**audio_state, "results": [dict(row) for row in audio_state["results"]]}
        if automatic_audio_state:
            state["automatic"] = {
                **automatic_audio_state, "results": [dict(row) for row in automatic_audio_state["results"]],
            }
        paths = dict(config.get("audio_input_paths", {}))
        manifest = str(project_state.get("manifest") or config.get("last_project_manifest", ""))
        active_root = project_state.get("root") if project_state.get("loaded") else ""
    if manifest and Path(manifest).is_file():
        data = read_project_manifest(Path(manifest))
        previous_paths = dict(data.get("source", {}))
        previous_paths.update(paths)
        paths = previous_paths
        if active_root and not state["running"] and (state["project_root"] != active_root or not state["results"]):
            root = Path(active_root)
            rows = [project_audio_result(root, item) for item in data["segments"]]
            progress = sum(row["status"] == "DONE" for row in rows)
            state.update(results=rows, total=len(rows), progress=progress, project_root=active_root,
                         output_dir=str(root / PROJECT_AUDIO_DIR), warning="",
                         status=f"Đã có audio cho {progress}/{len(rows)} đoạn")
    state["input_paths"] = paths
    state["editable"] = bool(active_root and state["project_root"] == active_root and not state["running"])
    return jsonify(state)


def project_audio_result(root, segment):
    segment_id = int(segment["id"])
    path = root / str(segment.get("audio") or f"{PROJECT_AUDIO_DIR}/{segment_id}.mp3")
    ready = path.is_file()
    return {
        "id": segment_id,
        "time": str(segment.get("time") or ""),
        "content": str(segment.get("content") or ""),
        "file": str(path),
        "voice_id": segment.get("voice_id"),
        "status": "DONE" if ready else "FAILED",
        "detail": ("Đã tạo lại" if segment.get("voice_id") else "Đã tạo") if ready else "Chưa có audio",
    }


def audio_revision_allowed(root, manifest=None):
    return (root == project_state.get("root") and project_state.get("loaded")
            and project_state.get("manifest") and (manifest is None or manifest == project_state["manifest"])
            and not (audio_state["running"] or project_state.get("video_running") or prompt_progress["active"]
                     or quick_render_owner is not None
                     or any(thread.name == "flow-batch" and thread.is_alive() for thread in threading.enumerate())))


@app.post("/api/audio/segments/<int:segment_id>/regenerate")
def regenerate_audio_segment(segment_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
        return jsonify(error="Nội dung đoạn không hợp lệ"), 400
    content = payload["content"].strip()
    if not content or len(content) > 5000:
        return jsonify(error="Nhập lời cho đoạn, tối đa 5.000 ký tự"), 400
    voice = payload.get("voice_id") or audio_workflow.snapshot()["voice"]
    if not any(row["id"] == voice for row in voice_catalog()):
        return jsonify(error="Giọng đã chọn không hợp lệ"), 400
    if not audio_revision_lock.acquire(blocking=False):
        return jsonify(error="Một đoạn audio đang được tạo lại"), 409
    try:
        root_value = payload.get("project_root")
        with lock, audio_lock:
            if not audio_revision_allowed(root_value):
                return jsonify(error="Dự án đã đổi hoặc đang chạy. Hãy chờ rồi thử lại."), 409
            manifest = project_state["manifest"]
            data = read_project_manifest(Path(manifest))
            if not any(int(row["id"]) == segment_id for row in data["segments"]):
                return jsonify(error="Không tìm thấy đoạn audio"), 404

        root = Path(root_value).resolve()
        audio_dir = (root / PROJECT_AUDIO_DIR).resolve()
        if not audio_dir.is_relative_to(root):
            return jsonify(error="Thư mục audio nằm ngoài dự án"), 400
        audio_dir.mkdir(exist_ok=True)
        future = audio_workflow.preview(content, voice)
        try:
            audio, extension = future.result(timeout=300)
        except FutureTimeout:
            future.cancel()
            return jsonify(error="Tạo lại audio quá thời gian chờ"), 504
        with tempfile.TemporaryDirectory(dir=audio_dir, prefix=".voice-edit-") as folder:
            temporary = Path(folder)
            source = temporary / f"voice{extension}"
            source.write_bytes(audio)
            staged = source
            if extension != ".mp3":
                ffmpeg = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
                if not ffmpeg:
                    raise RuntimeError("Không tìm thấy FFmpeg để chuyển audio thành MP3")
                staged = temporary / "voice.mp3"
                converted = subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
                     "-codec:a", "libmp3lame", "-q:a", "2", str(staged)],
                    capture_output=True, text=True, timeout=90,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if converted.returncode:
                    raise RuntimeError(converted.stderr.strip() or "Không chuyển được audio sang MP3")
            if not staged.is_file() or not staged.stat().st_size:
                raise RuntimeError("Giọng đã chọn không tạo được audio")

            with lock, audio_lock:
                if not audio_revision_allowed(root_value, manifest):
                    return jsonify(error="Dự án đã đổi hoặc đang chạy. Hãy thử lại."), 409
                data = read_project_manifest(Path(manifest))
                segment = next((row for row in data["segments"] if int(row["id"]) == segment_id), None)
                if segment is None:
                    return jsonify(error="Không tìm thấy đoạn audio"), 404
                destination = audio_dir / f"{segment_id}_giong_{uuid.uuid4().hex[:10]}.mp3"
                staged.replace(destination)
                segment.update(content=content, voice_id=voice, audio=destination.relative_to(root).as_posix())
                if str(segment.get("status", "")).startswith("AUDIO_"):
                    segment["status"] = "AUDIO_DONE"
                if (root / "video_final.mp4").is_file() or data.get("video", {}).get("status") == "DONE":
                    data.setdefault("video", {})["status"] = "STALE"
                try:
                    write_project_manifest(data, Path(manifest))
                except Exception:
                    destination.unlink(missing_ok=True)
                    raise
                row = project_audio_result(root, segment)
                if audio_state["project_root"] == root_value:
                    was_failed = any(item["id"] == segment_id and item["status"] == "FAILED"
                                     for item in audio_state["results"])
                    audio_state["results"] = [row if item["id"] == segment_id else item
                                              for item in audio_state["results"]]
                    if was_failed:
                        ready = sum(item["status"] == "DONE" for item in audio_state["results"])
                        audio_state["status"] = f"Đã có audio cho {ready}/{audio_state['total']} đoạn"
                contents = [str(item.get("content", "")) for item in data["segments"]]
                project_state["contents"] = contents
                if data.get("video", {}).get("status") == "STALE":
                    project_state.update(video_status="Audio đã đổi, cần xuất lại video", video_progress=0)
        return jsonify(ok=True, row=row, contents=contents)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return jsonify(error=f"Không tạo lại được audio: {exc}"), 500
    finally:
        audio_revision_lock.release()


@app.post("/api/audio/check-inputs")
def check_audio_inputs():
    payload = request.get_json(silent=True) or {}
    missing = []
    for field, label in (("txt_path", "TXT"), ("srt_path", "SRT"), ("media_path", "Audio/Video")):
        path = str(payload.get(field, "")).strip()
        if not path or not Path(path).is_file():
            missing.append(label)
    if missing:
        return jsonify(error="Thiếu hoặc không tìm thấy file " + ", ".join(missing) + ". Hãy chọn đủ 3 file ở phần Audio."), 400
    return jsonify(ok=True)


@app.post("/api/audio/start")
def start_audio_split():
    payload = request.get_json(silent=True) or {}
    required = {"txt_path": "file TXT", "srt_path": "file SRT", "media_path": "file Audio/Video"}
    for field, label in required.items():
        value = str(payload.get(field, "")).strip()
        if not value:
            return jsonify(error=f"Chưa chọn {label}"), 400
        if not Path(value).is_file():
            return jsonify(error=f"Không tìm thấy {label}: {value}"), 400
        payload[field] = value
    try:
        payload["max_words"] = max(1, min(500, int(payload.get("max_words", 18))))
    except (TypeError, ValueError):
        return jsonify(error="Giới hạn từ không hợp lệ"), 400
    payload["limit_enabled"] = bool(payload.get("limit_enabled", True))
    media_path = Path(payload["media_path"])
    requested_name = str(payload.get("project_name") or "").strip() or Path(payload["txt_path"]).stem
    project_name = safe_project_name(requested_name)
    parent_value = str(payload.get("project_parent", "")).strip()
    project_parent = Path(parent_value) if parent_value else PROJECT_OUTPUT_DIR
    if parent_value and not project_parent.is_dir():
        return jsonify(error=f"Nơi xuất dự án không tồn tại: {project_parent}"), 400
    voice_job_id = payload.get("voice_job_id")
    transferred_root = audio_workflow.transfer_project_root(voice_job_id, payload) if voice_job_id else None
    with lock, audio_lock:
        if quick_render_owner is not None:
            return jsonify(error="Tạo nhanh đang sử dụng dự án hiện tại"), 409
        if audio_state["running"]:
            return jsonify(error="Một tiến trình tách audio đang chạy"), 409
        if project_state.get("video_running") or prompt_progress["active"] or any(
            t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()
        ):
            return jsonify(error="Hãy chờ tác vụ của dự án hiện tại kết thúc"), 409
        try:
            project_parent.mkdir(parents=True, exist_ok=True)
            project_parent = project_parent.resolve()
            if (transferred_root is not None and transferred_root.parent == project_parent
                    and transferred_root.name == requested_name and transferred_root.is_dir()
                    and not (transferred_root / PROJECT_AUDIO_DIR).exists()
                    and not (transferred_root / PROJECT_MANIFEST).exists()):
                project_root = transferred_root
            else:
                project_root = project_parent / project_name
                number = 2
                while True:
                    try:
                        project_root.mkdir()
                        break
                    except FileExistsError:
                        project_root = project_parent / f"{project_name}_{number}"
                        number += 1
        except OSError as exc:
            return jsonify(error=f"Không tạo được thư mục dự án: {exc}"), 400
        project_name = project_root.name
        payload.update(project_name=project_name, project_root=str(project_root), output_dir=str(project_root / PROJECT_AUDIO_DIR))
        audio_stop_event.clear()
        audio_state.update(running=True, status="Đang đọc dữ liệu", progress=0, total=0,
                           results=[], warning="", output_dir=payload["output_dir"], project_root=str(project_root))
    threading.Thread(target=run_audio_split, args=(payload,), name="audio-split", daemon=True).start()
    add_log(f"Bắt đầu tách audio từ {media_path.name}")
    return jsonify(ok=True, output_dir=payload["output_dir"], project_root=str(project_root), project_name=project_name)


@app.post("/api/audio/stop")
def stop_audio_split():
    audio_stop_event.set()
    return jsonify(ok=True)


@app.post("/api/audio/open-folder")
def open_audio_folder():
    payload = request.get_json(silent=True) or {}
    folder = Path(str(payload.get("path", ""))).resolve()
    if not folder.is_dir():
        return jsonify(error="Thư mục kết quả chưa tồn tại"), 400
    try:
        os.startfile(str(folder))
        return jsonify(ok=True)
    except Exception as exc:
        return jsonify(error=f"Không mở được thư mục: {exc}"), 500


@app.post("/api/diagnostics/open-folder")
def open_diagnostics_folder():
    try:
        DIAGNOSTIC_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(DIAGNOSTIC_DIR))
        return jsonify(ok=True, path=str(DIAGNOSTIC_DIR))
    except Exception as exc:
        return jsonify(error=f"Không mở được thư mục chẩn đoán: {exc}"), 500


def image_file_is_valid(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 10_000:
            return False
        with path.open("rb") as handle:
            header = handle.read(24)
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            dimensions = png_dimensions(header)
            return bool(dimensions and dimensions[0] >= 512 and dimensions[1] >= 512)
        return header.startswith((b"\xff\xd8\xff", b"RIFF", b"GIF87a", b"GIF89a"))
    except OSError:
        return False


def restore_jobs_from_project(data: dict[str, Any], *, verify_complete: bool = False) -> None:
    root = Path(project_state["root"])
    output_count = max(1, min(4, int(config.get("scheduler", {}).get("images_per_prompt", 1) or 1)))
    restored = read_project_image_jobs(data, root, output_count, verify_complete=verify_complete)
    apply_restored_image_jobs(data, restored)


def read_project_image_jobs(data, root, output_count, *, verify_complete=False):
    def usable_image(path):
        if not image_file_is_valid(path):
            return False
        if not verify_complete:
            return True
        from PIL import Image

        try:
            with Image.open(path) as image:
                image.load()
            return True
        except (OSError, ValueError, SyntaxError):
            return False

    restored: list[dict[str, Any]] = []
    for item in data.get("segments", []):
        job_id = int(item.get("id", 0))
        image_rel = str(item.get("image") or f"{PROJECT_IMAGE_DIR}/{job_id}.png")
        image_rels = [str(value) for value in item.get("image_files", []) if str(value)] or [image_rel]
        if output_count > 1 and len(image_rels) < output_count:
            numbered_images = [f"{PROJECT_IMAGE_DIR}/{job_id}_{index:02d}.png"
                               for index in range(1, output_count + 1)]
            if all(usable_image(root / value) for value in numbered_images):
                image_rels = numbered_images
        image_paths = [root / value for value in image_rels]
        valid_paths = [path for path in image_paths if usable_image(path)]
        redo_pending = bool(item.get("redo_pending"))
        previous_status = item.get("status")
        image_dir = root / PROJECT_IMAGE_DIR
        staging = image_dir / ".lama-pending"
        sources = [root / value for value in item.get("logo_sources", [])]
        if not sources and previous_status in {"WAITING", "RETRY", "RUNNING", "PROCESSING", "FAILED"} and not redo_pending:
            names = ([f"{job_id}.png"] if output_count == 1 else
                     [f"{job_id}_{index:02d}.png" for index in range(1, output_count + 1)])
            staged = [staging / name for name in names]
            if any(path.is_file() for path in staged):
                sources = [path if path.is_file() else image_dir / path.name for path in staged]
        if not all(path.resolve().parent in (staging.resolve(), image_dir.resolve()) and usable_image(path)
                   for path in sources):
            sources = []
            item.pop("logo_sources", None)
        if sources:
            item["logo_sources"] = [path.relative_to(root).as_posix() for path in sources]
        done = len(valid_paths) >= output_count and not redo_pending and not sources
        prompt = str(item.get("prompt", item.get("content")) or "").strip()
        if not prompt and not done:
            continue
        item["image"] = image_rels[0]
        item["image_files"] = image_rels
        item["status"] = "PROCESSING" if sources else "DONE" if done else (
            previous_status if previous_status in {"RETRY", "FAILED", "PENDING_AFTER_ACCOUNT_LIMIT"} else "WAITING")
        detail = {
            "DONE": f"Đã có {len(valid_paths)} ảnh trong dự án",
            "PROCESSING": f"Đã lưu {len(sources)} ảnh · Chờ xóa logo",
            "RETRY": "Chờ thử lại ở cuối hàng đợi",
            "FAILED": "Tạo ảnh lỗi ở lượt trước",
            "PENDING_AFTER_ACCOUNT_LIMIT": "Chờ tạo lại sau khi hết lượt account",
        }.get(item["status"], "Chờ bắt đầu tạo ảnh")
        restored.append({
            "id": job_id,
            "prompt": prompt,
            "narration": str(item.get("content") or ""),
            "character_references": item.get("character_references", prompt_character_references(
                prompt, (data.get("style") or {}).get("local"))),
            "camera": item.get("camera", "auto"),
            "status": item["status"],
            "account_id": 0,
            "detail": detail,
            "retry_count": int(item["status"] == "RETRY"),
            "retry_round": 0,
            "failed_account_ids": [],
            "retry_ready_at": 0.0,
            "redo_pending": redo_pending,
            **({"logo_sources": [str(path) for path in sources]} if sources else {}),
            "result": str(valid_paths[0]) if (done or redo_pending) and valid_paths else "",
            "results": [str(path) for path in valid_paths] if done or redo_pending else [],
        })
    return sorted(restored, key=lambda item: (item["status"] == "RETRY", item["id"]))


def apply_restored_image_jobs(data, restored):
    write_project_manifest(data, Path(project_state["manifest"]))
    jobs[:] = restored


def restore_last_project() -> bool:
    """Restore the most recent project after the tool is reopened."""
    value = str(config.get("last_project_manifest", "")).strip()
    if not value:
        return False
    manifest_path = Path(value)
    if not manifest_path.is_file():
        add_log(f"Dự án gần nhất không còn tồn tại: {manifest_path}")
        return False
    try:
        with lock:
            data = activate_project(manifest_path)
            restore_jobs_from_project(data)
        with audio_lock:
            audio_state["project_root"] = str(project_state["root"])
            audio_state["output_dir"] = str(Path(project_state["root"]) / PROJECT_AUDIO_DIR)
        add_log(f"Đã khôi phục dự án gần nhất: {project_state['name']}")
        return True
    except Exception as exc:
        add_log(f"Không khôi phục được dự án gần nhất: {exc}")
        return False


@app.post("/api/project/load")
def load_project():
    payload = request.get_json(silent=True) or {}
    path = Path(str(payload.get("path", "")).strip())
    if not path.is_file():
        return jsonify(error="Không tìm thấy file prompts.json"), 400
    try:
        with lock, audio_lock:
            if quick_render_owner is not None:
                return jsonify(error="Tạo nhanh đang sử dụng dự án hiện tại"), 409
            if audio_state["running"] or project_state.get("video_running"):
                return jsonify(error="Hãy chờ tách audio hoặc xuất video kết thúc trước khi nạp dự án"), 409
            if prompt_progress["active"] or any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
                return jsonify(error="Hãy chờ lượt tạo prompt hoặc tạo ảnh kết thúc trước khi nạp dự án"), 409
            data = activate_project(path)
            restore_jobs_from_project(data)
            completed = sum(job["status"] == "DONE" for job in jobs)
        add_log(f"Đã nạp dự án {project_state['name']}: {completed}/{len(jobs)} ảnh đã có")
        return jsonify(ok=True, project=dict(project_state), completed=completed, total=len(jobs),
                       contents=[str(item.get("content", "")) for item in data.get("segments", [])])
    except Exception as exc:
        return jsonify(error=f"Không nạp được dự án: {exc}"), 400


def normalize_video_effects(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Hiệu ứng video không hợp lệ")
    if value.get("enabled") is False:
        return {}
    zoom = value.get("zoom", "none")
    entrance = value.get("entrance", "none")
    if zoom not in ("none", "in", "out") or entrance not in ("none", "blur", "fade"):
        raise ValueError("Hiệu ứng video không hợp lệ")
    effects = {}
    for key, mode, default, label in (
        ("zoom", zoom, 3, "Zoom"),
        ("entrance", entrance, 0.5, "Hiệu ứng vào ảnh"),
    ):
        if mode == "none":
            continue
        try:
            seconds = float(value.get(f"{key}_seconds", default))
        except (TypeError, ValueError):
            raise ValueError(f"{label} cần thời lượng bằng giây") from None
        if not math.isfinite(seconds) or not 0.1 <= seconds <= 60:
            raise ValueError(f"{label} cần thời lượng từ 0,1 đến 60 giây")
        effects.update({key: mode, f"{key}_seconds": seconds})
    return effects


def video_clip_filter(effects):
    filters = [
        "scale=1920:1080:force_original_aspect_ratio=decrease",
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=black",
        "setsar=1",
        "format=yuv420p",
    ]
    if zoom := effects.get("zoom"):
        fraction = f"min(on/(30*{effects['zoom_seconds']:g}),1)"
        amount = fraction if zoom == "in" else f"(1-{fraction})"
        filters.extend([
            "scale=3840:2160",
            f"zoompan=z='1+0.12*{amount}':x='iw/2-iw/(2*zoom)':y='ih/2-ih/(2*zoom)':d=1:s=1920x1080:fps=30",
        ])
    entrance = effects.get("entrance")
    if entrance == "fade":
        filters.append(f"fade=t=in:st=0:d={effects['entrance_seconds']:g}")
    elif entrance == "blur":
        seconds = effects["entrance_seconds"]
        filters.append(
            f"split[sharp][soft];[soft]gblur=sigma=12[blurred];"
            f"[blurred][sharp]blend=all_expr='A+(B-A)*min(T/{seconds:g},1)':shortest=1"
        )
    return ",".join(filters)


def run_video_export(effects=None) -> None:
    try:
        manifest_path = Path(project_state["manifest"])
        data = read_project_manifest(manifest_path)
        root = Path(project_state["root"])
        ffmpeg = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
        if not ffmpeg:
            raise FileNotFoundError("Không tìm thấy FFmpeg trong PATH")
        pairs: list[tuple[Path, Path]] = []
        for item in sorted(data.get("segments", []), key=lambda value: int(value.get("id", 0))):
            item_id = int(item.get("id", 0))
            audio = root / str(item.get("audio") or f"{PROJECT_AUDIO_DIR}/{item_id}.mp3")
            image_path = root / str(item.get("image") or f"{PROJECT_IMAGE_DIR}/{item_id}.png")
            if not audio.is_file():
                raise FileNotFoundError(f"Thiếu audio số {item_id}: {audio}")
            if not image_file_is_valid(image_path):
                raise FileNotFoundError(f"Thiếu ảnh hợp lệ số {item_id}: {image_path}")
            pairs.append((image_path, audio))
        if not pairs:
            raise ValueError("Dự án chưa có đoạn nào để xuất video")
        output = root / "video_final.mp4"
        clip_filter = video_clip_filter(effects or {})
        with tempfile.TemporaryDirectory(prefix="ring_video_") as temp_dir_value:
            temp_dir = Path(temp_dir_value)
            clips: list[Path] = []
            for index, (image_path, audio_path) in enumerate(pairs, 1):
                with lock:
                    project_state["video_status"] = f"Đang dựng đoạn {index}/{len(pairs)}"
                clip = temp_dir / f"clip_{index:05d}.mp4"
                command = [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-framerate", "30",
                    "-i", str(image_path), "-i", str(audio_path),
                    "-vf", clip_filter,
                    "-c:v", "libx264", "-preset", "medium", "-r", "30", "-c:a", "aac", "-b:a", "192k",
                    "-shortest", "-movflags", "+faststart", str(clip),
                ]
                result = subprocess.run(
                    command, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=900,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if result.returncode != 0:
                    raise RuntimeError((result.stderr or f"Không dựng được đoạn {index}").strip().splitlines()[-1])
                clips.append(clip)
                with lock:
                    project_state["video_progress"] = (99 * index) // len(pairs)
            concat_file = temp_dir / "concat.txt"
            concat_lines = []
            for clip in clips:
                escaped_clip = str(clip).replace("'", "'\\''")
                concat_lines.append(f"file '{escaped_clip}'")
            concat_file.write_text("\n".join(concat_lines), encoding="utf-8")
            result = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                 "-i", str(concat_file), "-c", "copy", "-movflags", "+faststart", str(output)],
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=900,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode != 0:
                raise RuntimeError((result.stderr or "Không ghép được video cuối").strip().splitlines()[-1])
        if not output.is_file() or output.stat().st_size <= 0:
            raise RuntimeError("FFmpeg không tạo được video_final.mp4 hợp lệ")
        data["video"] = {"file": "video_final.mp4", "status": "DONE"}
        write_project_manifest(data, manifest_path)
        with lock:
            project_state.update(video_status="Đã xuất video", video_file=str(output), video_progress=100)
        add_log(f"Đã xuất video dự án: {output}")
    except subprocess.TimeoutExpired:
        with lock:
            project_state["video_status"] = "Lỗi: FFmpeg phản hồi quá lâu"
        add_log("Xuất video thất bại: FFmpeg phản hồi quá lâu")
    except Exception as exc:
        with lock:
            project_state["video_status"] = f"Lỗi: {exc}"
        add_log(f"Xuất video thất bại: {exc}")
    finally:
        with lock:
            project_state["video_running"] = False


@app.post("/api/project/export-video")
def export_project_video(effects=None):
    if effects is None and has_request_context():
        payload = request.get_json(silent=True)
        try:
            effects = normalize_video_effects(payload.get("effects") if isinstance(payload, dict) else None)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    with lock, audio_lock:
        if quick_render_owner not in (None, threading.get_ident()):
            return jsonify(error="Tạo nhanh đang sử dụng dự án hiện tại"), 409
        if audio_state["running"]:
            return jsonify(error="Hãy chờ tách audio kết thúc trước khi xuất video"), 409
        if not project_state.get("loaded") or not project_state.get("manifest"):
            return jsonify(error="Chưa có dự án đang hoạt động"), 400
        if project_state.get("video_running"):
            return jsonify(error="Video đang được xuất"), 409
        if not jobs or any(job.get("status") != "DONE" for job in jobs):
            return jsonify(error="Cần tạo đủ tất cả ảnh trước khi xuất video"), 400
        project_state.update(video_running=True, video_status="Đang chuẩn bị xuất video", video_progress=0)
    try:
        threading.Thread(target=run_video_export, args=(effects,), name="video-export", daemon=True).start()
    except Exception:
        with lock:
            project_state.update(video_running=False, video_status="Lỗi: không khởi động được tiến trình xuất video")
        raise
    return jsonify(ok=True)


@app.get("/")
def index():
    tab_id = secrets.token_hex(16)
    with lock:
        ui_tabs.add(tab_id)
    return render_template("index.html", app_name=APP_NAME, ui_tab_id=tab_id), {"Cache-Control": "no-store"}


@app.post("/api/system/ui-tab")
def update_ui_tab():
    global ui_close_timer
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Yêu cầu giao diện không hợp lệ"), 400
    tab_id, opened = payload.get("tab"), payload.get("open")
    if not isinstance(tab_id, str) or not re.fullmatch(r"[0-9a-f]{32}", tab_id) or type(opened) is not bool:
        return jsonify(error="Phiên giao diện không hợp lệ"), 400
    with lock:
        if opened:
            ui_tabs.add(tab_id)
        elif tab_id in ui_tabs:
            ui_tabs.remove(tab_id)
            if not ui_tabs:
                ui_close_timer = threading.Timer(UI_CLOSE_GRACE_SECONDS, close_after_last_ui_tab)
                ui_close_timer.daemon = True
                ui_close_timer.start()
    return "", 204


def close_after_last_ui_tab() -> None:
    global ui_cleanup_active, ui_close_timer
    with lock:
        if ui_close_timer is not threading.current_thread():
            return
        ui_close_timer = None
        if ui_tabs or ui_cleanup_active:
            return
        ui_cleanup_active = True
        stop_event.set()
    try:
        closed = close_all_managed_browsers()
        add_log(f"Đã đóng {closed} phiên trình duyệt khi đóng tab tool cuối cùng")
        if ui_shutdown_server is not None:
            batch = next((thread for thread in threading.enumerate() if thread.name == "flow-batch"), None)
            if batch is not None:
                batch.join(timeout=15)
            with lock:
                if not ui_tabs:
                    ui_shutdown_server()
    finally:
        with lock:
            ui_cleanup_active = False


@app.get("/api/state")
def state():
    with lock:
        accounts = [public_account(a) for a in config.get("accounts", [])]
        for account in accounts:
            if account.get("pid") and account.get("desktop_mode") != "HIDDEN_DESKTOP":
                account["window_actual"] = browser_window_states(account)
                account["window_verified"] = taskbar_state_verified(account["window_actual"])
            # These are explicit per-attempt counters. Do not derive success
            # from the final job owner or failure from retry rounds: a retried
            # prompt can change account and those values then become incorrect.
            account["batch_completed"] = int(account.get("batch_completed", 0))
            account["batch_failed"] = int(account.get("batch_failed", 0))
            account["batch_startup_failed"] = int(account.get("batch_startup_failed", 0))
            account["batch_attempted"] = bool(account.get("batch_attempted", False))
        scheduler = dict(config.get("scheduler", {}))
        batch_running = any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate())
        stop_requested = batch_running and stop_event.is_set()
        logo_pending = sum(job.get("status") == "PROCESSING" for job in image_batch_jobs())
        started_at = float(batch_timing.get("started_at", 0.0) or 0.0)
        finished_at = float(batch_timing.get("finished_at", 0.0) or 0.0)
        elapsed_seconds = max(0.0, (time.time() if batch_running else finished_at) - started_at) if started_at else 0.0
        scheduler.update(
            runtime_version="1.5.1",
            logo_regions={**FLOW_LOGO_REGIONS, **scheduler.get("logo_regions", {})},
            logo_workers_active=logo_workers_active,
            logo_worker_limit=scheduler.get("logo_cleanup_threads", 1) if batch_running else 0,
            active_now=len(batch_active_accounts),
            standby_now=max(0, len(batch_available_accounts - batch_active_accounts)),
            running=batch_running,
            stop_requested=stop_requested,
            finishing_logo_after_stop=(
                stop_requested and logo_pending > 0 and not batch_active_accounts
                and not any(job.get("status") == "RUNNING" for job in image_batch_jobs())
            ),
            started_at=started_at,
            finished_at=finished_at,
            elapsed_seconds=elapsed_seconds,
        )
        return jsonify(accounts=accounts, browsers=available_browsers(), jobs=jobs, logs=logs[-150:], scheduler=scheduler,
                       styles=config.get("styles", []), selected_style_id=config.get("selected_style_id", 0),
                       project=dict(project_state), prompt_progress=dict(prompt_progress))


@app.get("/api/reports/latest")
def latest_batch_report():
    raw = str(config.get("last_report_path", ""))
    if not raw:
        return jsonify(error="Chưa có báo cáo batch"), 404
    path = Path(raw).resolve()
    root = (DATA_DIR / "reports").resolve()
    if root not in path.parents or path.name != "image_generation_report.json" or not path.is_file():
        return jsonify(error="Không tìm thấy báo cáo hợp lệ"), 404
    return send_from_directory(path.parent, path.name, as_attachment=True)


@app.post("/api/styles/reference-images")
def upload_character_reference():
    from PIL import Image, ImageOps, UnidentifiedImageError

    upload = request.files.get("image")
    if upload is None:
        return jsonify(error="Hãy chọn ảnh tham chiếu"), 400
    raw = upload.stream.read(20 * 1024 * 1024 + 1)
    if len(raw) > 20 * 1024 * 1024:
        return jsonify(error="Ảnh tham chiếu tối đa 20 MB"), 400
    import io
    try:
        with Image.open(io.BytesIO(raw)) as source:
            if source.width * source.height > 16_000_000:
                return jsonify(error="Ảnh tham chiếu tối đa 16 triệu điểm ảnh"), 400
            image = ImageOps.exif_transpose(source).convert("RGBA")
            output = io.BytesIO()
            image.save(output, format="PNG")
            data = output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return jsonify(error="Không đọc được ảnh tham chiếu"), 400
    filename = hashlib.sha256(data).hexdigest() + ".png"
    CHARACTER_REFERENCE_DIR.mkdir(parents=True, exist_ok=True)
    destination = CHARACTER_REFERENCE_DIR / filename
    with tempfile.NamedTemporaryFile(dir=CHARACTER_REFERENCE_DIR, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    return jsonify(image=filename, url=f"/api/styles/reference-images/{filename}")


@app.get("/api/styles/reference-images/<filename>")
def character_reference_image(filename):
    if not re.fullmatch(r"[0-9a-f]{64}\.png", filename):
        return jsonify(error="Ảnh tham chiếu không hợp lệ"), 404
    return send_from_directory(CHARACTER_REFERENCE_DIR, filename)


def validate_character_references(local):
    for character in (local or {}).get("characters", []):
        for image in character.get("reference_images", []):
            if not (CHARACTER_REFERENCE_DIR / image).is_file():
                raise ValueError(f"Không tìm thấy ảnh tham chiếu của {character['name']}. Hãy chọn lại ảnh.")


@app.post("/api/styles")
def save_style():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    content = str(payload.get("content", ""))
    if not name:
        return jsonify(error="Chưa nhập tên style"), 400
    local = None
    if payload.get("local") is not None:
        try:
            local = normalize_local_style(payload["local"])
            validate_character_references(local)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        content = local["guide"]
    if not content.strip():
        return jsonify(error="Chưa nhập nội dung style"), 400
    with lock:
        styles = config.setdefault("styles", [])
        style_id = int(payload.get("id") or 0)
        existing = next((item for item in styles if int(item.get("id", 0)) == style_id), None)
        if existing:
            existing.update(name=name, content=content)
            style = existing
        else:
            style_id = max([int(item.get("id", 0)) for item in styles] or [0]) + 1
            style = {"id": style_id, "name": name, "content": content}
            styles.append(style)
        if local is None:
            style.pop("local", None)
        else:
            style["local"] = local
        config["selected_style_id"] = style_id
        save_config()
    return jsonify(style=style, selected_style_id=style_id)


@app.post("/api/styles/select")
def select_style():
    payload = request.get_json(silent=True) or {}
    style_id = int(payload.get("id") or 0)
    with lock:
        if style_id and not any(int(item.get("id", 0)) == style_id for item in config.get("styles", [])):
            return jsonify(error="Không tìm thấy style"), 404
        config["selected_style_id"] = style_id
        save_config()
    return jsonify(ok=True, selected_style_id=style_id)


@app.delete("/api/styles/<int:style_id>")
def delete_style(style_id: int):
    with lock:
        styles = config.get("styles", [])
        if not any(int(item.get("id", 0)) == style_id for item in styles):
            return jsonify(error="Không tìm thấy style"), 404
        config["styles"] = [item for item in styles if int(item.get("id", 0)) != style_id]
        if int(config.get("selected_style_id", 0)) == style_id:
            config["selected_style_id"] = 0
        save_config()
    return jsonify(ok=True)


@app.post("/api/logo-region")
def save_logo_region():
    payload = request.get_json(silent=True) or {}
    ratio, region = payload.get("ratio"), payload.get("region")
    if not isinstance(ratio, str) or ratio not in FLOW_LOGO_RATIOS or not valid_region(region):
        return jsonify(error="Hãy khoanh một vùng hợp lệ trên ảnh 16:9 hoặc 9:16"), 400
    with lock:
        config["scheduler"].setdefault("logo_regions", {})[ratio] = region
        save_config()
    return jsonify(region=region)


@app.post("/api/logo-cleanup")
def set_logo_cleanup():
    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled")
    if type(enabled) is not bool:
        return jsonify(error="Trạng thái xóa logo không hợp lệ"), 400
    with lock:
        config["scheduler"]["logo_cleanup"] = enabled
        save_config()
    return jsonify(enabled=enabled)


@app.post("/api/settings")
def update_settings():
    payload = request.get_json(silent=True) or {}
    with lock:
        return update_scheduler_settings(payload)


def update_scheduler_settings(payload):
    if payload.get("runtime_engine", "playwright") != "playwright":
        return jsonify(error="Tool chỉ hỗ trợ Playwright trực tiếp"), 400
    clone_enabled = payload.get("allow_locked_profile_clone", config.get("scheduler", {}).get("allow_locked_profile_clone", True))
    if not isinstance(clone_enabled, bool):
        return jsonify(error="Thiết lập profile tạm phải là bật/tắt"), 400
    try:
        _, _, submit_gap = parse_submit_gap(
            payload.get("submit_gap", config.get("scheduler", {}).get("submit_gap", "5"))
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    flow_model = str(payload.get("flow_model", config.get("scheduler", {}).get("flow_model", "auto"))).strip()
    aspect_ratio = str(payload.get("aspect_ratio", config.get("scheduler", {}).get("aspect_ratio", "auto"))).strip()
    browser_run_mode = str(
        payload.get("browser_run_mode", config.get("scheduler", {}).get("browser_run_mode", "hidden_desktop"))
    ).strip()
    try:
        images_per_prompt = int(payload.get("images_per_prompt", config.get("scheduler", {}).get("images_per_prompt", 1)))
    except (TypeError, ValueError):
        return jsonify(error="Số ảnh mỗi prompt phải từ 1 đến 4"), 400
    try:
        active_threads = int(payload.get("active_threads", config.get("scheduler", {}).get("active_threads", DEFAULT_ACTIVE_THREADS)))
    except (TypeError, ValueError):
        return jsonify(error=f"Số luồng phải là số nguyên từ 1 đến {MAX_ACTIVE_THREADS}"), 400
    active_threads = max(1, min(MAX_ACTIVE_THREADS, active_threads))
    if flow_model not in FLOW_MODELS:
        return jsonify(error="Model Flow không hợp lệ"), 400
    if aspect_ratio not in FLOW_ASPECT_RATIOS:
        return jsonify(error="Tỷ lệ ảnh Flow không hợp lệ"), 400
    if browser_run_mode not in BROWSER_RUN_MODES:
        return jsonify(error="Chế độ chạy trình duyệt không hợp lệ"), 400
    if images_per_prompt < 1 or images_per_prompt > 4:
        return jsonify(error="Số ảnh mỗi prompt phải từ 1 đến 4"), 400
    with lock:
        scheduler = config.setdefault("scheduler", {})
        logo_threads = payload.get("logo_cleanup_threads", scheduler.get("logo_cleanup_threads", 1))
        if isinstance(logo_threads, str) and logo_threads in ("1", "2", "3", "4", "5"):
            logo_threads = int(logo_threads)
        if type(logo_threads) is not int or not 1 <= logo_threads <= MAX_LOGO_CLEANUP_THREADS:
            return jsonify(error=f"Số luồng xóa logo phải là số nguyên từ 1 đến {MAX_LOGO_CLEANUP_THREADS}"), 400
        prompt_threads = payload.get("prompt_threads", scheduler.get("prompt_threads", DEFAULT_PROMPT_THREADS))
        if isinstance(prompt_threads, str) and prompt_threads in ("1", "2", "3", "4"):
            prompt_threads = int(prompt_threads)
        if type(prompt_threads) is not int or not 1 <= prompt_threads <= MAX_PROMPT_THREADS:
            return jsonify(error=f"Số luồng tạo prompt phải là số nguyên từ 1 đến {MAX_PROMPT_THREADS}"), 400
        scheduler["prompt_threads"] = prompt_threads
        scheduler["logo_cleanup_threads"] = logo_threads
        scheduler["active_threads"] = active_threads
        scheduler["submit_gap"] = submit_gap
        scheduler["flow_model"] = flow_model
        scheduler["aspect_ratio"] = aspect_ratio
        scheduler["images_per_prompt"] = images_per_prompt
        scheduler["browser_run_mode"] = browser_run_mode
        scheduler["runtime_engine"] = "playwright"
        scheduler["allow_locked_profile_clone"] = clone_enabled
        save_config()
        logo_worker_condition.notify_all()
    return jsonify(scheduler=dict(scheduler))


@app.post("/api/accounts")
def add_account():
    payload = request.get_json(silent=True) or {}
    label = str(payload.get("label", "")).strip()
    email = str(payload.get("email", "")).strip().lower()
    browser_key = str(payload.get("browser_key", "chrome")).strip().casefold() or "chrome"
    if len(label) > 80:
        return jsonify(error="Nhãn account tối đa 80 ký tự"), 400
    if email and not EMAIL_PATTERN.fullmatch(email):
        return jsonify(error="Email account không hợp lệ"), 400
    try:
        proxy, proxy_username, proxy_password_secret = parse_account_proxy_payload(payload)
    except (ValueError, OSError) as exc:
        return jsonify(error=str(exc)), 400
    browser = next((item for item in available_browsers() if item["key"] == browser_key), None)
    if not browser or not browser["installed"]:
        return jsonify(error="Trình duyệt này chưa được cài hoặc tool không tìm thấy trên máy"), 400

    with lock:
        account_id = max([int(a.get("id", 0)) for a in config.get("accounts", [])] or [0]) + 1
        root = DATA_DIR / "accounts" / f"account_{account_id:03d}"
        profile_name = "browser_profile" if browser_key == "chrome" else f"browser_profile_{browser_key}"
        name = label or email or f"Account {account_id}"
        account = asdict(Account(
            account_id,
            name,
            str(root / profile_name),
            free_account_port(),
            label=label,
            email=email,
            proxy=proxy,
            proxy_username=proxy_username,
            proxy_password_secret=proxy_password_secret,
            browser_key=browser_key,
            browser_exe=browser["path"],
        ))
        account.update(status="UNCHECKED", detail="Chưa kiểm tra phiên — bấm Mở Flow để liên kết")
        config.setdefault("accounts", []).append(account)
        save_config()
    add_log(f"Đã thêm {account['name']}")
    return jsonify(account=public_account(account), browser=browser), 201


@app.post("/api/accounts/refresh")
def refresh_all_accounts():
    selective = request.path == "/api/accounts/refresh"
    if not selective and any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
        return jsonify(error="Hãy dừng và chờ batch kết thúc trước khi Refresh All"), 409
    accounts = list(config.get("accounts", []))
    if selective:
        with lock:
            accounts = [a for a in accounts
                        if not a.get("disabled")
                        and a.get("runtime_state") != "CLEANUP"
                        and (batch_account_pool is not None
                             or public_account(a)["health_state"] in {"NEEDS_CHECK", "NEEDS_LOGIN"})
                        and int(a["id"]) not in batch_active_accounts
                        and int(a["id"]) not in batch_available_accounts]
    results: list[dict[str, Any]] = []

    def check_account(account: dict[str, Any]) -> dict[str, Any]:
        ok = False
        error = ""
        attempts = 0
        try:
            was_running = bool(targets(account))
        except Exception:
            was_running = False
        try:
            for attempts in range(1, 3):
                try:
                    # A saved Gmail is not proof of a healthy Flow session.
                    # Retry one transient browser/CDP failure in this same
                    # button press instead of making the user click again.
                    # Hidden desktop mode also conceals their taskbar buttons.
                    open_browser(account, stagger_launch=False, check_session=False, hidden=True)
                    ok, error = verify_linked_flow_account(account)
                except Exception as exc:
                    profile_email = read_profile_email(account)
                    if profile_email:
                        set_account_email(account, profile_email)
                    error = str(exc)
                    proxy_detail = proxy_error_detail(exc) if account.get("proxy") else ""
                    if proxy_detail:
                        require_account_check(
                            account, "PROXY_ERROR", f"LỖI PROXY — {proxy_detail}", status="PROXY"
                        )
                    else:
                        require_account_check(
                            account, "TECHNICAL",
                            f"CẦN KIỂM TRA — không kiểm tra trực tiếp được Flow: {exc}", status="OFFLINE",
                        )
                if ok:
                    break
                # User/account conditions cannot heal through an immediate
                # retry. Only technical/session-start failures get attempt 2.
                if account.get("health_issue") in {
                    "VERIFY", "HUMAN_REQUIRED", "LOGIN_REQUIRED",
                    "ABNORMAL_ACTIVITY", "EXTENSION_REQUIRED", "EXTENSION_OUTDATED",
                    "ACCOUNT_WARNING", "COOLDOWN", "PROXY_ERROR", "ACCOUNT_STATE_UNKNOWN",
                }:
                    break
                if attempts == 1:
                    add_log(f"{account['name']}: Refresh All lỗi tạm thời; tự thử lại lần 2")
                    time.sleep(0.5)
        finally:
            # Refresh All is a status check, not a request to keep every
            # browser running. Restore accounts that were closed beforehand.
            if not was_running:
                checked_status = account.get("status", "READY")
                checked_detail = account.get("detail", "Đã kiểm tra")
                refresh_closed = close_managed_browser_gracefully(account)
                if refresh_closed:
                    runtime_processes.pop(int(account["id"]), None)
                    account.update(pid=0, status=checked_status, detail=checked_detail)
                    cleanup_runtime_profile_clone(account)
                elif ok:
                    # Closing a browser is cleanup, not an account-health
                    # requirement. Keep the verified browser tracked and let
                    # the next batch reuse it instead of contradicting READY.
                    clear_account_check(account)
                    account.update(
                        status="READY",
                        detail=f"{checked_detail}; browser đang được giữ mở",
                    )
                    add_log(f"{account['name']}: Flow sẵn sàng; giữ browser mở vì chưa đóng được")
                elif account.get("health_issue") in {
                    "PROXY_ERROR", "LOGIN_REQUIRED", "VERIFY", "HUMAN_REQUIRED",
                    "ABNORMAL_ACTIVITY", "EXTENSION_REQUIRED", "EXTENSION_OUTDATED",
                    "ACCOUNT_STATE_UNKNOWN",
                }:
                    # Cleanup trouble must not overwrite the real diagnosis.
                    # In particular a proxy failure is not a Flow login failure
                    # and must remain actionable after Refresh All returns.
                    add_log(
                        f"{account['name']}: giữ trạng thái {account.get('health_issue')} "
                        "dù browser kiểm tra chưa đóng được"
                    )
                else:
                    # Failure to close a temporary browser is a cleanup detail,
                    # not evidence that Flow/login/extension is unhealthy.
                    # Preserve the diagnosis from the live check instead of
                    # replacing it with the misleading PROFILE_STUCK state.
                    add_log(
                        f"{account['name']}: browser kiểm tra đang được giữ mở; "
                        f"giữ nguyên chẩn đoán {account.get('health_issue') or 'TECHNICAL'}"
                    )
        if ok:
            return_verified_account_to_batch(account)
        public = public_account(account)
        return {
            "id": int(account["id"]),
            "ok": ok,
            "status": account.get("status", "OFFLINE"),
            "display_status": public["display_status"],
            "health_state": public["health_state"],
            "attempts": attempts,
            "error": "" if ok else (error or account.get("detail", "Không sẵn sàng")),
        }

    refresh_workers = min(3, max(1, len(accounts))) if selective else 1
    with ThreadPoolExecutor(max_workers=refresh_workers) as executor:
        futures = [executor.submit(check_account, account) for account in accounts]
        for future in as_completed(futures):
            results.append(future.result())

    refreshed = sum(bool(item["ok"]) for item in results)
    save_config()
    add_log(f"Đã kiểm tra lại {refreshed}/{len(config.get('accounts', []))} account")
    return jsonify(accounts=[public_account(a) for a in accounts], refreshed=refreshed,
                   checked=len(results), total=len(accounts), results=results)


@app.post("/api/accounts/refresh-all")
def reset_all_account_errors():
    """Clear stored errors without changing ownership of batch accounts."""
    with lock:
        accounts = list(config.get("accounts", []))
        refreshed = 0
        for account in accounts:
            if (
                int(account["id"]) in deferred_profile_cleanup or account.get("runtime_state") == "CLEANUP"
                or (account.get("health_issue") == "PROFILE_STUCK" and not recover_dead_profile_stuck(account))
            ):
                continue
            if batch_account_pool is not None and (
                account.get("runtime_state") == "COOLDOWN"
                or int(account.get("batch_technical_failures", 0)) >= MAX_BATCH_TECHNICAL_FAILURES
            ):
                continue
            account.update(
                cooldown_until=0.0, cooldown_reason="", last_error="",
                failure_count=0, fail_count=0, batch_failure_rounds=0,
                prep_failure_count=0,
            )
            if batch_account_pool is None:
                account["batch_technical_failures"] = 0
            if account.get("disabled") or str(account.get("status", "")).lower() in {
                "banned", "banded", "disabled",
            }:
                continue
            clear_account_check(account)
            account["status"] = "READY"
            if int(account["id"]) not in batch_active_accounts:
                account["detail"] = "Đã xóa lỗi và thời gian nghỉ — sẵn sàng thử lại"
            refreshed += 1
        save_config()
    add_log(f"Refresh All: đã xóa lỗi và thời gian nghỉ cho {refreshed}/{len(accounts)} account")
    return jsonify(refreshed=refreshed, total=len(accounts),
                   accounts=[public_account(a) for a in accounts])


@app.post("/api/flow/task-state")
def receive_flow_task_state():
    data = request.get_json(silent=True) or {}
    task_id = str(data.get("taskId", ""))
    token = str(data.get("token", ""))
    result = data.get("result")
    if not isinstance(result, dict) or result.get("taskId") != task_id:
        return jsonify(ok=False), 400
    with lock:
        report = flow_task_reports.get(task_id)
        if not report or not secrets.compare_digest(report["token"].encode(), token.encode()):
            return jsonify(ok=False), 403
        previous = report.get("result") or {}
        try:
            updated_at = float(result.get("updatedAt", 0) or 0)
        except (TypeError, ValueError):
            return jsonify(ok=False), 400
        if updated_at >= float(previous.get("updatedAt", 0) or 0):
            report["result"] = result
            report["received_at"] = time.monotonic()
            report["event"].set()
    return jsonify(ok=True)


@app.get("/api/system/identity")
def system_identity():
    """Let the local launcher identify this exact server when Windows reports PID 0."""
    return jsonify(pid=os.getpid(), workspace=str(Path(__file__).resolve().parent),
                   runtime_version="1.5.1", default_engine="playwright")


@app.post("/api/system/shutdown")
def prepare_system_shutdown():
    closed = close_all_managed_browsers()
    add_log(f"Đã đóng {closed} trình duyệt trước khi dừng tool")
    return jsonify(ok=True, closed=closed)


@app.delete("/api/accounts/<int:account_id>")
def delete_account(account_id: int):
    account = find_account(account_id)
    if not account:
        return jsonify(error="Không tìm thấy account"), 404
    if any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
        return jsonify(error="Hãy dừng và chờ batch kết thúc trước khi xóa account"), 409

    account_root = Path(account["profile_dir"]).resolve().parent
    accounts_root = (DATA_DIR / "accounts").resolve()
    expected_name = f"account_{account_id:03d}"
    if account_root.parent != accounts_root or account_root.name != expected_name:
        return jsonify(error="Đường dẫn dữ liệu account không hợp lệ; đã hủy thao tác xóa"), 400

    try:
        stop_unresponsive_managed_browser(account)
        runtime_processes.pop(account_id, None)
        if account_root.exists():
            shutil.rmtree(account_root)
        with lock:
            config["accounts"] = [a for a in config.get("accounts", []) if int(a.get("id", 0)) != account_id]
            save_config()
        add_log(f"Đã xóa {account['name']} và dữ liệu trình duyệt cục bộ")
        return jsonify(ok=True)
    except Exception as exc:
        add_log(f"Không xóa được {account.get('name')}: {exc}")
        return jsonify(error=f"Không xóa được account: {exc}"), 500


@app.patch("/api/accounts/<int:account_id>")
def update_account(account_id: int):
    account = find_account(account_id)
    if not account:
        return jsonify(error="Không tìm thấy account"), 404
    if any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
        return jsonify(error="Hãy dừng và chờ batch kết thúc trước khi sửa account"), 409

    payload = request.get_json(silent=True) or {}
    label = str(payload.get("label", account.get("label", ""))).strip()
    email = str(payload.get("email", account.get("email", ""))).strip().lower()
    browser_key = str(payload.get("browser_key", account.get("browser_key", "chrome"))).strip().casefold()
    if len(label) > 80:
        return jsonify(error="Nhãn account tối đa 80 ký tự"), 400
    if email and not EMAIL_PATTERN.fullmatch(email):
        return jsonify(error="Email account không hợp lệ"), 400
    try:
        proxy, proxy_username, proxy_password_secret = parse_account_proxy_payload(payload, account)
    except (ValueError, OSError) as exc:
        return jsonify(error=str(exc)), 400
    browser = next((item for item in available_browsers() if item["key"] == browser_key), None)
    if not browser or not browser["installed"]:
        return jsonify(error="Trình duyệt này chưa được cài hoặc tool không tìm thấy trên máy"), 400

    browser_changed = (
        account.get("browser_key") != browser_key or account.get("browser_exe") != browser["path"]
    )
    proxy_changed = any((
        account.get("proxy", "") != proxy,
        account.get("proxy_username", "") != proxy_username,
        account.get("proxy_password_secret", "") != proxy_password_secret,
    ))
    account_root = DATA_DIR / "accounts" / f"account_{account_id:03d}"
    profile_name = "browser_profile" if browser_key == "chrome" else f"browser_profile_{browser_key}"
    with account_browser_lock(account):
        if (browser_changed or proxy_changed) and not close_account_runtime(account):
            return jsonify(error="Trình duyệt cũ chưa đóng hoặc cổng CDP còn bận. Hãy thử lưu lại."), 409
        with lock:
            account.update(
                label=label,
                email=email,
                proxy=proxy,
                proxy_username=proxy_username,
                proxy_password_secret=proxy_password_secret,
                name=label or email or f"Account {account_id}",
                browser_key=browser_key,
                browser_exe=browser["path"],
                profile_dir=str(account_root / profile_name),
            )
            if browser_changed:
                clear_account_check(account)
                account.update(
                    pid=0,
                    main_target_id="",
                    status="UNCHECKED",
                    runtime_state="STOPPED" if account.get("disabled") else "STANDBY",
                    detail=f"Đã chọn {browser['name']} — bấm Mở Flow để đăng nhập hoặc kiểm tra phiên cũ",
                )
            elif proxy_changed:
                account["detail"] = (
                    "Đã cập nhật proxy — áp dụng ở lần mở tiếp theo" if proxy else
                    "Đã xóa proxy — trình duyệt sẽ kết nối trực tiếp ở lần mở tiếp theo"
                )
            save_config()
    add_log(f"{account['name']}: đã cập nhật cấu hình account")
    return jsonify(account=public_account(account), browser=browser)


@app.post("/api/accounts/<int:account_id>/browser")
def select_account_browser(account_id: int):
    account = find_account(account_id)
    if not account:
        return jsonify(error="Không tìm thấy account"), 404
    if any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
        return jsonify(error="Hãy dừng và chờ batch kết thúc trước khi đổi trình duyệt"), 409
    payload = request.get_json(silent=True) or {}
    browser_key = str(payload.get("key", "")).strip().casefold()
    browser = next((item for item in available_browsers() if item["key"] == browser_key), None)
    if not browser or not browser["installed"]:
        return jsonify(error="Trình duyệt này chưa được cài hoặc tool không tìm thấy trên máy"), 400

    if account.get("browser_key") == browser_key and account.get("browser_exe") == browser["path"]:
        return jsonify(account=public_account(account), browser=browser)

    stop_unresponsive_managed_browser(account)
    runtime_processes.pop(account_id, None)
    account_root = DATA_DIR / "accounts" / f"account_{account_id:03d}"
    profile_name = "browser_profile" if browser_key == "chrome" else f"browser_profile_{browser_key}"
    with lock:
        clear_account_check(account)
        account.update(
            browser_key=browser_key,
            browser_exe=browser["path"],
            profile_dir=str(account_root / profile_name),
            pid=0,
            main_target_id="",
            status="UNCHECKED",
            runtime_state="STOPPED" if account.get("disabled") else "STANDBY",
            detail=f"Đã chọn {browser['name']} — bấm Mở Flow để đăng nhập hoặc kiểm tra phiên cũ",
        )
        save_config()
    add_log(f"{account['name']}: đã chuyển trình duyệt sang {browser['name']}")
    return jsonify(account=public_account(account), browser=browser)


@app.post("/api/accounts/<int:account_id>/<action>")
def account_action(account_id: int, action: str):
    account = find_account(account_id)
    if not account:
        return jsonify(error="Không tìm thấy account"), 404
    try:
        if action == "confirm-recovered":
            if any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
                return jsonify(error="Hãy dừng batch trước khi xác nhận account"), 409
            open_browser(account, minimized=True)
            ok, detail = verify_live_flow_account(account, acknowledge=True)
            save_config()
            if not ok:
                return jsonify(error=detail), 400
            return jsonify(account=public_account(account))
        if action == "open":
            if account_id in batch_active_accounts and account.get("desktop_mode") == "HIDDEN_DESKTOP":
                return jsonify(error="Account đang chạy trên desktop ẩn; hãy dừng batch trước khi mở trên Taskbar"), 409
            # Keep manual account access on the taskbar without raising a
            # visible browser window over the user's current work.
            open_browser(account, minimized=True)
            if not ensure_browser_minimized_taskbar(account):
                raise RuntimeError("Đã mở Flow nhưng Windows chưa tạo được nút trên Taskbar")
            with lock:
                account_busy = account_id in batch_active_accounts or any(
                    int(job.get("account_id", 0) or 0) == account_id
                    and job.get("status") in {"RUNNING", "PROCESSING"}
                    for job in jobs
                )
                outside_batch = batch_account_pool is not None and account_id not in batch_available_accounts
            if (account.get("needs_check") or account.get("status") != "READY" or outside_batch) and not account_busy:
                # Manual access only requires a visibly signed-in Flow UI.
                verified, _ = verify_linked_flow_account(account)
                if verified:
                    return_verified_account_to_batch(account)
            elif account_busy and account.get("needs_check"):
                account["detail"] = "CẦN KIỂM TRA — account đang bận; sẽ kiểm tra sau tác vụ hiện tại"
        elif action == "refresh":
            # Checking a linked account must not revoke READY merely because
            # its Chrome window is currently closed. The scheduler will open
            # that profile automatically when work arrives.
            open_browser(account)
            verified, _ = verify_linked_flow_account(account)
            if verified:
                return_verified_account_to_batch(account)
        elif action == "toggle-stop":
            with lock:
                account["disabled"] = not bool(account.get("disabled"))
                if account["disabled"]:
                    batch_available_accounts.discard(account_id)
                    if account_id in batch_active_accounts:
                        account["runtime_state"] = "STOPPING"
                        account["detail"] = "Đã yêu cầu Stop — sẽ dừng sau tác vụ hiện tại"
                    else:
                        account["runtime_state"] = "STOPPED"
                        account["detail"] = "Đã Stop — không nhận tác vụ mới"
                    add_log(f"{account['name']}: đã bật Stop")
                else:
                    account["runtime_state"] = "STANDBY"
                    account["detail"] = "Đã bỏ Stop — sẵn sàng cho batch tiếp theo"
                    add_log(f"{account['name']}: đã bỏ Stop")
        elif action == "toggle-priority":
            with lock:
                make_priority = not bool(account.get("priority"))
                account["priority"] = make_priority
                if make_priority:
                    add_log(f"{account['name']}: đã đặt chế độ ưu tiên")
                else:
                    add_log(f"{account['name']}: đã trở về chế độ bình thường")
        else:
            return jsonify(error="Thao tác không hợp lệ"), 400
        save_config()
        return jsonify(account=public_account(account))
    except Exception as exc:
        add_log(f"{account.get('name')}: {exc}")
        return jsonify(error=str(exc)), 500


def reset_prompt_account_runtimes(accounts: list[dict[str, Any]]) -> list[int]:
    """Close managed profiles and verify the old CDP listeners are gone."""
    def reset_account(account: dict[str, Any]) -> int | None:
        account_id = int(account["id"])
        detail = account.get("detail", "")
        closed = False
        ports: set[int] = set()
        try:
            with account_browser_lock(account):
                ports = prompt_reset_ports(account)
                closed = close_account_runtime(account) and cdp_ports_released(ports)
        except Exception as exc:
            closed = False
            add_log(f"Account {account_id}: lỗi khi dọn kết nối cho lượt mới — {exc}")
        with lock:
            account["prompt_reset_pending_ports"] = [] if closed else sorted(ports)
            account.update(
                prompt_reset_blocked=not closed, batch_completed=0, batch_failed=0,
                batch_startup_failed=0, batch_attempted=False, batch_failure_rounds=0,
                batch_technical_failures=0, prep_failure_count=0, cooldown_until=0.0,
                cooldown_reason="",
            )
            if closed:
                recover_dead_profile_stuck(account)
                if account.get("status") == "COOLDOWN" and not account.get("needs_check"):
                    account["status"] = "READY"
            account["runtime_state"] = "STOPPED" if account.get("disabled") else "STANDBY"
            if account.get("needs_check") or account.get("status") != "READY":
                account["detail"] = detail
            else:
                account["detail"] = "Đã đóng browser — chờ kết nối mới khi tạo ảnh" if closed else ""
        if not closed:
            add_log(f"Account {account_id}: chưa giải phóng được kết nối cũ, tạm bỏ qua ở lượt tạo ảnh mới")
            return account_id
        return None

    with ThreadPoolExecutor(max_workers=4) as executor:
        blocked = [account_id for account_id in executor.map(reset_account, accounts) if account_id is not None]
    save_config()
    return blocked


@app.post("/api/jobs/load")
def load_jobs():
    with lock, audio_lock:
        if quick_render_owner is not None:
            return jsonify(error="Tạo nhanh đang sử dụng dự án hiện tại"), 409
        if audio_state["running"] or project_state.get("video_running"):
            return jsonify(error="Hãy chờ tách audio hoặc xuất video kết thúc trước khi tạo prompt"), 409
        if prompt_progress["active"]:
            return jsonify(error="Đang tạo prompt, hãy chờ lượt hiện tại hoàn tất"), 409
        if any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
            return jsonify(error="Hãy dừng lượt tạo ảnh trước khi nạp lại prompt"), 409
        prompt_progress.update(active=True, completed=0, total=0)
    try:
        return prepare_jobs()
    finally:
        with lock:
            prompt_progress["active"] = False


def update_prompt_progress(completed):
    with lock:
        prompt_progress["completed"] = completed


def compose_project_prompts(prompts, style_content, progress):
    label_batches = iter_scene_type_batches(tuple(prompts)) if style_content else ((None,) * len(prompts),)
    final_prompts = []
    for labels in label_batches:
        offset = len(final_prompts)
        final_prompts.extend(
            compose_flow_prompt(
                prompts[index], style_content, scene_type,
                previous_narration=prompts[index - 1] if index else "",
                next_narration=prompts[index + 1] if index + 1 < len(prompts) else "",
            )
            for index, scene_type in enumerate(labels, start=offset)
        )
        progress(len(final_prompts))
    return final_prompts


def compose_prompts_for_style(prompts, style, progress):
    if style and style.get("local"):
        with lock:
            threads = config["scheduler"].get("prompt_threads", DEFAULT_PROMPT_THREADS)
        return compose_local_prompts(prompts, style["local"], progress, threads=threads)
    return compose_project_prompts(prompts, str(style.get("content", "")) if style else "", progress)


def prepare_jobs():
    payload = request.get_json(silent=True) or {}
    reset_images = payload.get("reset_images") is True
    prompts = [line.strip() for line in str(payload.get("prompts", "")).splitlines() if line.strip()]
    requested_style_id = int(payload["style_id"]) if "style_id" in payload else int(config.get("selected_style_id", 0) or 0)
    with lock:
        if any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
            return jsonify(error="Hãy dừng lượt tạo ảnh trước khi nạp lại prompt"), 409
        if not prompts and project_state.get("loaded") and project_state.get("manifest"):
            source_data = read_project_manifest(Path(project_state["manifest"]))
            prompts = [str(item.get("content", "")).strip() for item in source_data.get("segments", []) if str(item.get("content", "")).strip()]
        style = next((dict(item) for item in config.get("styles", []) if int(item.get("id", 0)) == requested_style_id), None)
        source_manifest = project_state.get("manifest")
        prompt_progress["total"] = len(prompts)
    try:
        final_prompts = compose_prompts_for_style(prompts, style, update_prompt_progress)
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 503
    with lock:
        if any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate()):
            return jsonify(error="Hãy dừng lượt tạo ảnh trước khi nạp lại prompt"), 409
        if project_state.get("manifest") != source_manifest:
            return jsonify(error="Dự án đã thay đổi khi đang phân loại cảnh; hãy nạp lại prompt"), 409
        manifest_data = None
        manifest_path = None
        if project_state.get("loaded") and project_state.get("manifest"):
            manifest_path = Path(project_state["manifest"])
            manifest_data = read_project_manifest(manifest_path)
            segments = manifest_data.get("segments", [])
            if len(final_prompts) != len(segments):
                return jsonify(error=f"Dự án có {len(segments)} đoạn nhưng ô Prompt có {len(final_prompts)} dòng"), 400
            manifest_data["style"] = style
        if reset_images and not final_prompts:
            return jsonify(error="Chưa có prompt để tạo lại"), 400
        if reset_images and manifest_data is not None:
            root = Path(project_state["root"]).resolve()
            image_dir = (root / PROJECT_IMAGE_DIR).resolve()
            if not image_dir.is_relative_to(root):
                return jsonify(error="Thư mục ảnh nằm ngoài dự án"), 400
            backup_dir = root / f"images_backup_{uuid.uuid4().hex[:8]}"
            previous_images = set()
            for index, segment in enumerate(manifest_data["segments"], 1):
                default_image = f"{PROJECT_IMAGE_DIR}/{index}.png"
                refs = [default_image, segment.get("image"), *(segment.get("image_files") or [])]
                refs.extend(segment.pop("logo_sources", []))
                for ref in filter(None, refs):
                    source = (root / ref).resolve()
                    if source.is_relative_to(image_dir) and source.is_file():
                        previous_images.add(source)
                segment.update(image=default_image, image_files=[], status="WAITING",
                               prompt=final_prompts[index - 1])
            moved = []
            try:
                for source in sorted(previous_images):
                    destination = backup_dir / source.relative_to(image_dir)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    source.rename(destination)
                    moved.append((source, destination))
                write_project_manifest(manifest_data, manifest_path)
            except OSError:
                for source, destination in reversed(moved):
                    destination.rename(source)
                raise
            if moved:
                add_log(f"Đã lưu ảnh của lượt trước tại {backup_dir}")
        jobs.clear()
        output_count = max(1, min(4, int(config.get("scheduler", {}).get("images_per_prompt", 1) or 1)))
        for i, prompt in enumerate(final_prompts, 1):
            result = ""
            results: list[str] = []
            status = "WAITING"
            detail = "Chờ bắt đầu tạo ảnh"
            if manifest_data is not None and not reset_images:
                segment = manifest_data["segments"][i - 1]
                segment["prompt"] = prompt
                image_rels = [str(value) for value in segment.get("image_files", []) if str(value)]
                if not image_rels:
                    image_rels = [str(segment.get("image") or f"{PROJECT_IMAGE_DIR}/{i}.png")]
                valid_paths = [
                    Path(project_state["root"]) / value for value in image_rels
                    if image_file_is_valid(Path(project_state["root"]) / value)
                ]
                if len(valid_paths) >= output_count:
                    results = [str(path) for path in valid_paths[:output_count]]
                    status, detail, result = "DONE", f"Đã có {len(results)} ảnh trong dự án", results[0]
                segment["status"] = status
            narration = manifest_data["segments"][i - 1].get("content") if manifest_data is not None else prompts[i - 1]
            jobs.append({"id": i, "prompt": prompt, "narration": str(narration or ""), "status": status, "account_id": 0,
                         "character_references": prompt_character_references(prompt, (style or {}).get("local")),
                         "camera": "auto",
                         "detail": detail, "retry_count": 0, "retry_round": 0, "failed_account_ids": [],
                         "retry_ready_at": 0.0, "result": result, "results": results})
            if manifest_data is not None:
                manifest_data["segments"][i - 1]["character_references"] = jobs[-1]["character_references"]
                manifest_data["segments"][i - 1]["camera"] = "auto"
        if manifest_data is not None and manifest_path is not None:
            write_project_manifest(manifest_data, manifest_path)
        if manifest_data is not None and manifest_path is not None and "project_root" in manifest_data:
            root = Path(project_state["root"])
            canonical_manifest = root / PROJECT_MANIFEST
            if manifest_path != canonical_manifest:
                (root / PROJECT_IMAGE_DIR).mkdir(exist_ok=True)
                manifest_data.pop("project_root")
                write_project_manifest(manifest_data, canonical_manifest)
                project_state["manifest"] = str(canonical_manifest)
                config["last_project_manifest"] = str(canonical_manifest)
                save_config()
    add_log(f"Đã nạp {len(final_prompts)} prompt" + (f" với style {style['name']}" if style else ""))
    return jsonify(count=len(final_prompts), style=style or None)


@app.post("/api/jobs/start")
def start_jobs():
    return start_image_batch(request.get_json(silent=True) or {})


def start_image_batch(payload):
    selected_ids = payload.get("job_ids")
    if selected_ids is not None and (
        not isinstance(selected_ids, list) or not selected_ids
        or any(type(job_id) is not int for job_id in selected_ids)
    ):
        return jsonify(error="Hãy chọn ảnh cần tạo lại"), 400
    with lock, audio_lock:
        if ui_cleanup_active:
            return jsonify(error="Tool đang dọn các phiên trình duyệt. Hãy thử lại sau."), 409
        if quick_render_owner not in (None, threading.get_ident()):
            return jsonify(error="Tạo nhanh đang sử dụng dự án hiện tại"), 409
        if audio_state["running"]:
            return jsonify(error="Hãy chờ tách audio kết thúc trước khi tạo ảnh"), 409
        if project_state.get("video_running"):
            return jsonify(error="Hãy chờ xuất video kết thúc trước khi tạo ảnh"), 409
        project_state.update(video_status="Chưa xuất video", video_progress=0)
        if prompt_progress["active"]:
            return jsonify(error="Đang tạo prompt, hãy chờ lượt hiện tại hoàn tất"), 409
        already_running = any(t.name == "flow-batch" and t.is_alive() for t in threading.enumerate())
        if selected_ids is not None:
            if already_running:
                return jsonify(error="Hãy chờ lượt tạo ảnh hiện tại kết thúc"), 409
            selected = frozenset(selected_ids)
            retry_jobs = [
                j for j in jobs if j["id"] in selected and j["status"] == "DONE"
                and (j.get("result") or j.get("results"))
            ]
            if len(retry_jobs) != len(selected):
                return jsonify(error="Chỉ có thể tạo lại các mục đã có ảnh"), 400
            pending_count = len(retry_jobs)
        else:
            selected = None
            retry_jobs = [j for j in jobs if j["status"] in {"FAILED", "PENDING_AFTER_ACCOUNT_LIMIT"}]
            pending_count = sum(j["status"] in {"WAITING", "RETRY"} for j in jobs)
            if not already_running:
                pending_count += len(retry_jobs)
        pending_logo = [job for job in jobs if job.get("logo_sources")] if selected is None and not already_running else []
        generate_remaining = bool(pending_count)
        pending_count += len(pending_logo)
        if not pending_count:
            if not jobs:
                return jsonify(error="Hàng đợi đang trống. Hãy bấm Tạo Prompt hoặc nạp dự án đã có prompt."), 400
            return jsonify(error="Hàng đợi không còn ảnh chờ tạo."), 400
        usable_count = len(batch_available_accounts) if already_running else len(eligible_accounts())
        if not usable_count and not pending_logo:
            return jsonify(error="Không có account khả dụng; hãy mở Flow và đăng nhập trước"), 400
        if not already_running:
            for job in retry_jobs:
                if selected is not None:
                    job["redo_pending"] = True
                job["retry_count"] = max(1, int(job.get("retry_count", 0)))
                requeue_image_job(job, "Chờ thử lại ở cuối hàng đợi")
            if retry_jobs:
                sync_jobs_to_project()
            for account in config.get("accounts", []):
                account["batch_completed"] = 0
                account["batch_failed"] = 0
                account["batch_startup_failed"] = 0
                account["batch_attempted"] = False
            batch_timing["started_at"] = time.time()
            batch_timing["finished_at"] = 0.0
            # Clear stale cancellation before the worker exists so Stop wins after startup.
            stop_event.clear()
            if pending_logo:
                threading.Thread(target=resume_logo_jobs, args=(pending_logo, generate_remaining and bool(usable_count)),
                                 name="flow-batch", daemon=True).start()
            elif selected is None:
                threading.Thread(target=run_batch, name="flow-batch", daemon=True).start()
            else:
                threading.Thread(target=run_selected_image_batch, args=(selected,),
                                 name="flow-batch", daemon=True).start()
    return jsonify(ok=True, pending=pending_count, accounts=usable_count)


@app.patch("/api/jobs/<int:job_id>/camera")
def update_job_camera(job_id):
    camera = (request.get_json(silent=True) or {}).get("camera", "auto")
    if camera not in CAMERA_ANGLES:
        return jsonify(error="Góc máy không hợp lệ"), 400
    with lock:
        job = next((item for item in jobs if item["id"] == job_id), None)
        if job is None:
            return jsonify(error="Không tìm thấy prompt"), 404
        if job.get("status") in {"RUNNING", "PROCESSING"}:
            return jsonify(error="Hãy đợi prompt đang chạy hoàn tất để đổi góc máy"), 409
        job["camera"] = camera
        sync_jobs_to_project()
    return jsonify(ok=True, camera=camera)


@app.post("/api/jobs/stop")
def stop_jobs():
    with lock:
        if quick_render_owner is not None:
            audio_workflow.stop_automatic()
        stop_event.set()
        running_jobs = 0
        for job in jobs:
            if job.get("status") == "RUNNING":
                running_jobs += 1
                job["detail"] = "Đang dừng; prompt sẽ được giữ lại"
        for account in config.get("accounts", []):
            if account.get("runtime_state") in {"ACTIVE", "RESERVE"}:
                account["detail"] = "Đang dừng theo yêu cầu người dùng"
    add_log("Đã nhận yêu cầu dừng hàng đợi; đang kết thúc các thao tác Flow hiện tại")
    return jsonify(ok=True, stopping=True, running_jobs=running_jobs)


@app.get("/results/<path:name>")
def result_file(name: str):
    return send_from_directory(RESULT_DIR, name)


@app.get("/api/jobs/<int:job_id>/images/<int:image_index>")
def job_result_image(job_id: int, image_index: int):
    """Serve only image paths already attached to the requested queue job."""
    with lock:
        job = next((item for item in jobs if int(item.get("id", 0)) == job_id), None)
        if not job:
            return jsonify(error="Không tìm thấy prompt"), 404
        values = [str(value) for value in job.get("results", []) if str(value)]
        if not values and job.get("result"):
            values = [str(job["result"])]
    if image_index < 0 or image_index >= len(values):
        return jsonify(error="Không tìm thấy ảnh kết quả"), 404
    image_path = Path(values[image_index])
    if not image_file_is_valid(image_path):
        return jsonify(error="File ảnh không còn tồn tại hoặc không hợp lệ"), 404
    response = send_from_directory(str(image_path.parent), image_path.name, conditional=True, max_age=0)
    response.headers["Cache-Control"] = "no-store"
    return response


quick_render_owner = None
automatic_prompt_progress: dict[str, dict[str, int]] = {}


def prepare_automatic_project(job, update):
    stop = audio_workflow.automatic_stop
    root = Path(job["project_root"])
    manifest = DATA_DIR / "audio-projects" / job["id"] / PROJECT_MANIFEST
    options = job["options"]
    if job["stage"] == "split":
        payload = {name: job[name] for name in ("txt_path", "srt_path", "media_path")}
        payload.update(project_name=root.name, project_root=str(root), output_dir=str(root / PROJECT_AUDIO_DIR),
                       max_words=options["max_words"], limit_enabled=options["limit_enabled"])
        run_audio_split(payload, detached_manifest=manifest, stop=stop)
        if stop.is_set():
            return
        data = read_project_manifest(manifest)
        if any(row["status"] != "AUDIO_DONE" for row in data["segments"]):
            raise RuntimeError("Một số đoạn tách audio thất bại. Bấm Tiếp tục để chạy lại các đoạn đó.")
        update(job, stage="prompt", manifest=str(manifest))
    if stop.is_set():
        return
    data = read_project_manifest(manifest)
    style = options["style"]
    segments = data["segments"]
    job_id = job["id"]
    with lock:
        automatic_prompt_progress[job_id] = {"done": 0, "total": len(segments)}

    def report_progress(completed):
        with lock:
            automatic_prompt_progress[job_id]["done"] = completed

    try:
        prompts = compose_prompts_for_style([row["content"] for row in segments], style, report_progress)
        for row, prompt in zip(segments, prompts):
            row.update(prompt=prompt, status="WAITING", camera="auto",
                       character_references=prompt_character_references(prompt, (style or {}).get("local")))
        data["style"] = style
        write_project_manifest(data, manifest)
        update(job, stage="image", manifest=str(manifest))
    finally:
        with lock:
            automatic_prompt_progress.pop(job_id, None)


def run_automatic_render(job, update):
    global quick_render_owner
    manifest = Path(job["manifest"])
    stop = audio_workflow.automatic_stop
    with lock, audio_lock:
        if stop.is_set():
            return
        if (audio_state["running"] or project_state.get("video_running") or prompt_progress["active"]
                or any(thread.name == "flow-batch" for thread in threading.enumerate())):
            raise RuntimeError("Đang có tác vụ thủ công. Bấm Tiếp tục sau khi tác vụ đó hoàn tất.")
        quick_render_owner = threading.get_ident()
    try:
        with lock:
            previous_root = project_state.get("root")
            data = activate_project(manifest)
            root = Path(project_state["root"])
            if project_state["root"] != previous_root:
                jobs.clear()
            output_count = max(1, min(4, int(config["scheduler"].get("images_per_prompt", 1) or 1)))
        restored = read_project_image_jobs(data, root, output_count, verify_complete=True)
        with lock:
            apply_restored_image_jobs(data, restored)
        output = Path(job["project_root"]) / "video_final.mp4"
        if data.get("video", {}).get("status") == "DONE" and output.is_file() and output.stat().st_size:
            update(job, stage="done", video=str(output))
            return
        if not jobs or any(item["status"] != "DONE" for item in jobs):
            update(job, stage="image")
            with lock:
                if stop.is_set():
                    return
                check_workflow_response(lambda: start_image_batch({}))
            batch = next((thread for thread in threading.enumerate() if thread.name == "flow-batch"), None)
            if batch is not None:
                batch.join()
            if stop.is_set():
                return
            if not jobs or any(item["status"] != "DONE" for item in jobs):
                done = sum(item["status"] == "DONE" for item in jobs)
                raise RuntimeError(f"Đã lưu {done}/{len(jobs)} prompt có ảnh. Bấm Tiếp tục để chạy phần còn thiếu.")
        with lock:
            if stop.is_set():
                return
            update(job, stage="video")
            effects = normalize_video_effects(job.get("options", {}).get("video_effects"))
            check_workflow_response(lambda: export_project_video(effects) if effects else export_project_video())
        export = next((thread for thread in threading.enumerate() if thread.name == "video-export"), None)
        if export is not None:
            export.join()
        if project_state.get("video_progress") != 100 or not output.is_file():
            raise RuntimeError(project_state.get("video_status") or "Chưa xuất được video")
        update(job, stage="done", video=str(output))
    finally:
        with lock:
            quick_render_owner = None


def check_workflow_response(handler):
    with app.app_context():
        response = app.make_response(handler())
        if response.status_code >= 400:
            raise RuntimeError(response.get_json()["error"])


audio_workflow = AudioWorkflow(DATA_DIR / "voice-workflow", PROJECT_OUTPUT_DIR,
                               prepare_automatic_project, run_automatic_render)


@app.get("/api/voice/state")
def get_voice_state():
    workflow = audio_workflow.snapshot()
    first = next((job for job in workflow["jobs"] if job["automatic"] and job["stage"] != "done"), None)
    with lock:
        styles = [{"id": row["id"], "name": row["name"], "local": bool(row.get("local"))}
                  for row in config.get("styles", [])]
        selected_style_id = config.get("selected_style_id", 0)
        if first and first.get("project_root") == project_state.get("root") and first["stage"] == "image" and jobs:
            first["image_progress"] = {"done": sum(job["status"] == "DONE" for job in jobs), "total": len(jobs)}
        if first and first["stage"] == "prompt" and first["id"] in automatic_prompt_progress:
            first["prompt_progress"] = dict(automatic_prompt_progress[first["id"]])
        if first and first.get("project_root") == project_state.get("root") and first["stage"] == "video":
            first["export_progress"] = project_state.get("video_progress", 0)
    return jsonify({**workflow, "styles": styles, "selected_style_id": selected_style_id})


@app.get("/api/voice/catalog")
def get_voice_catalog():
    return jsonify(voices=voice_catalog())


@app.post("/api/voice/settings")
def save_voice_settings():
    payload = request.get_json(silent=True) or {}
    ids = {voice["id"] for voice in voice_catalog()}
    try:
        if "voice" in payload and payload["voice"] not in ids:
            raise ValueError("Giọng đã chọn không hợp lệ")
        favorites = payload.get("favorites", [])
        if not isinstance(favorites, list) or any(key not in ids for key in favorites):
            raise ValueError("Danh sách giọng đánh dấu không hợp lệ")
        audio_workflow.settings(payload)
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@app.get("/api/voice/pick/<kind>")
def pick_voice_input(kind):
    if kind not in {"txt", "txt-list", "folder"}:
        return jsonify(error="Loại file không hợp lệ"), 400
    try:
        value = choose_local_path(kind)
        return jsonify(path=value, paths=value.splitlines() if kind == "txt-list" else [])
    except (RuntimeError, OSError) as exc:
        return jsonify(error=str(exc)), 500


@app.post("/api/voice/queue")
def add_voice_jobs():
    payload = request.get_json(silent=True) or {}
    automatic = payload.get("automatic") is True
    try:
        if not isinstance(payload.get("paths"), list) or not payload["paths"]:
            raise ValueError("Hãy chọn file TXT")
        paths = [Path(value).resolve() for value in payload["paths"]]
        if any(path.suffix.lower() != ".txt" or not path.is_file() for path in paths):
            raise ValueError("Không tìm thấy một hoặc nhiều file TXT")
        audio_workflow.add(paths, automatic)
    except (TypeError, ValueError, OSError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@app.delete("/api/voice/queue/<job_id>")
def remove_voice_job(job_id):
    try:
        audio_workflow.remove(job_id)
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(ok=True)


@app.post("/api/voice/queue/<job_id>/move")
def move_voice_job(job_id):
    direction = (request.get_json(silent=True) or {}).get("direction")
    if type(direction) is not int or direction not in {-1, 1}:
        return jsonify(error="Thứ tự không hợp lệ"), 400
    try:
        audio_workflow.move(job_id, direction)
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(ok=True)


@app.patch("/api/voice/queue/<job_id>")
def configure_voice_job(job_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not payload or payload.keys() - {"voice_id", "style_id", "project_parent", "video_effects"}:
        return jsonify(error="Cấu hình file TXT không hợp lệ"), 400
    try:
        if "project_parent" in payload:
            parent = payload["project_parent"]
            if parent is not None and not isinstance(parent, str):
                raise ValueError("Thư mục xuất không hợp lệ")
            parent = Path(parent).resolve() if parent else None
            if parent is not None and not parent.is_dir():
                raise ValueError("Nơi xuất dự án không tồn tại")
            payload["project_parent"] = str(parent) if parent else None
        if "video_effects" in payload:
            effects = payload["video_effects"]
            normalize_video_effects(effects)
            payload["video_effects"] = effects or {}
    except (ValueError, OSError) as exc:
        return jsonify(error=str(exc)), 400
    if "voice_id" in payload:
        voice_id = payload["voice_id"]
        if voice_id is not None and not any(row["id"] == voice_id for row in voice_catalog()):
            return jsonify(error="Giọng đã chọn không hợp lệ"), 400
    style = None
    if "style_id" in payload:
        style_id = payload["style_id"]
        if style_id is not None and (type(style_id) is not int or style_id < 0):
            return jsonify(error="Style đã chọn không hợp lệ"), 400
        if style_id:
            with lock:
                style = next((dict(row, id=style_id) for row in config.get("styles", [])
                              if int(row["id"]) == style_id), None)
            if style is None:
                return jsonify(error="Không tìm thấy style"), 404
    try:
        audio_workflow.configure_job(job_id, payload, style=style)
    except LookupError as exc:
        return jsonify(error=str(exc)), 404
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(ok=True)


@app.post("/api/voice/start")
def start_voice_workflow():
    payload = request.get_json(silent=True) or {}
    try:
        automatic = payload.get("automatic") is True
        video_effects = normalize_video_effects(payload.get("video_effects")) if automatic else {}
        max_words = max(1, min(500, int(payload.get("max_words", 18))))
        parent_value = str(payload.get("project_parent") or "").strip()
        project_parent = Path(parent_value).resolve() if parent_value else None
        if project_parent is not None and not project_parent.is_dir():
            raise ValueError("Nơi xuất dự án không tồn tại")
        with lock:
            style_id = int(config.get("selected_style_id", 0) or 0)
            styles = {int(row["id"]): dict(row) for row in config.get("styles", [])}
        with audio_workflow.condition:
            if payload.get("paths") is not None:
                if automatic or not isinstance(payload["paths"], list) or not payload["paths"]:
                    raise ValueError("Hãy chọn file TXT để tạo giọng")
                paths = [Path(value).resolve() for value in payload["paths"]]
                if any(path.suffix.lower() != ".txt" or not path.is_file() for path in paths):
                    raise ValueError("Không tìm thấy một hoặc nhiều file TXT")
                audio_workflow.add(paths, False)
            audio_workflow.start(automatic, {
                "max_words": max_words, "limit_enabled": payload.get("limit_enabled", True) is True,
                "style": styles.get(style_id),
                "video_effects": video_effects,
            }, styles=styles, project_parent=project_parent)
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@app.post("/api/voice/stop")
def stop_voice_workflow():
    audio_workflow.stop_automatic()
    with lock:
        if quick_render_owner is not None and audio_workflow.automatic_stop.is_set():
            stop_event.set()
    return jsonify(ok=True)


@app.post("/api/voice/preview")
def preview_voice():
    from flask import Response

    payload = request.get_json(silent=True) or {}
    voice = next((row for row in voice_catalog() if row["id"] == payload.get("voice")), None)
    if voice is None:
        return jsonify(error="Giọng nghe thử không hợp lệ"), 400
    text = str(payload.get("text", "")).strip() or voice["sample"]
    if len(text) > 1000:
        return jsonify(error="Văn bản nghe thử tối đa 1.000 ký tự"), 400
    try:
        preview = audio_workflow.preview(text, voice["id"], cache_sample=text == voice["sample"])
        audio, extension = preview.result(timeout=300)
    except FutureTimeout:
        preview.cancel()
        return jsonify(error="Bản nghe thử chưa hoàn thành trong thời gian chờ"), 504
    except Exception as exc:
        return jsonify(error=str(exc)), 500
    return Response(audio, mimetype="audio/mpeg" if extension == ".mp3" else "audio/wav")


def serve_tool(*, port: int = 5050) -> None:
    from werkzeug.serving import make_server

    global show_terminal_progress, ui_shutdown_server
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RESULT_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_RESULT_DIR.mkdir(parents=True, exist_ok=True)
    host = "127.0.0.1"
    url = f"http://{host}:{port}/"
    with make_server(host, port, app, threaded=True) as server:
        restore_last_project()
        start_browser_watchdog()
        add_log(f"Python Web UI đã khởi động tại {url}")
        print(f" * Running on {url}\n * Running on http://localhost:{port}/", flush=True)
        show_terminal_progress = True
        closed_by_ui = False

        def shutdown_after_cleanup() -> None:
            nonlocal closed_by_ui
            closed_by_ui = True
            server.shutdown()

        ui_shutdown_server = shutdown_after_cleanup
        try:
            server.serve_forever()
        finally:
            ui_shutdown_server = None
            show_terminal_progress = False
            if not closed_by_ui:
                close_all_managed_browsers()


if __name__ == "__main__":
    serve_tool()
