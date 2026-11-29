"""Persistent speech queue and automatic project workflow."""

from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import uuid

from voice_synthesis import synthesize


MAX_VOICE_WORKERS = 16


def read_voice_text(path):
    data = Path(path).read_bytes()
    encoding = "utf-16" if data.startswith((BOM_UTF16_LE, BOM_UTF16_BE)) else "utf-8-sig"
    return data.decode(encoding).strip()


class AudioWorkflow:
    def __init__(self, directory, default_output, prepare_project, render_project):
        self.directory = directory
        self.default_output = default_output
        self.prepare_project = prepare_project
        self.render_project = render_project
        self.condition = threading.Condition()
        self.running = set()
        self.automatic = False
        self.manual = False
        self.worker = None
        self.preview_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-preview")
        self.pool = ThreadPoolExecutor(max_workers=MAX_VOICE_WORKERS + 2)
        self.next_edge_start = 0
        self.pending_edge = None
        self.state = {"threads": 2, "audio_output": "", "voice": "edge:vi-VN-NamMinhNeural",
                      "favorites": [], "jobs": []}
        if self.state_path.is_file():
            self.state.update(json.loads(self.state_path.read_text(encoding="utf-8")))
            for job in self.state["jobs"]:
                job["busy"] = False

    @property
    def state_path(self):
        return self.directory / "queue.json"

    def save(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.state_path)

    def snapshot(self):
        with self.condition:
            data = deepcopy(self.state)
            data["automatic_running"] = self.automatic
            data["manual_running"] = self.manual
            for job in data["jobs"]:
                if not job["automatic"] and job["stage"] == "done":
                    job["transfer_ready"] = all(
                        job.get(key) and Path(job[key]).is_file()
                        for key in ("txt_path", "media_path", "srt_path")
                    )
            return data

    def transfer_project_root(self, job_id, inputs):
        with self.condition:
            for job in self.state["jobs"]:
                if (job["id"] == job_id and not job["automatic"] and job["stage"] == "done"
                        and job.get("project_root") and all(
                            job.get(key) and Path(job[key]).resolve() == Path(inputs[key]).resolve()
                            for key in ("txt_path", "media_path", "srt_path")
                        )):
                    return Path(job["project_root"]).resolve()
        return None

    def settings(self, payload):
        with self.condition:
            values = {}
            if "threads" in payload:
                count = int(payload["threads"])
                if not 1 <= count <= MAX_VOICE_WORKERS:
                    raise ValueError(f"Số luồng phải từ 1 đến {MAX_VOICE_WORKERS}")
                values["threads"] = count
            if "audio_output" in payload:
                output = str(payload["audio_output"] or "").strip()
                if output and not Path(output).is_dir():
                    raise ValueError("Thư mục xuất không tồn tại")
                values["audio_output"] = str(Path(output).resolve()) if output else ""
            for name in ("voice", "favorites"):
                if name in payload:
                    values[name] = payload[name]
            self.state.update(values)
            self.save()
            self.condition.notify_all()

    def add(self, paths, automatic):
        with self.condition:
            if automatic and (self.automatic or any(job["busy"] for job in self.state["jobs"] if job["automatic"])):
                raise ValueError("Hãy chờ lượt Tạo nhanh kết thúc trước khi thêm TXT")
            for path in paths:
                self.state["jobs"].append({
                    "id": uuid.uuid4().hex, "txt_path": str(path), "name": path.name,
                    "automatic": automatic, "stage": "waiting", "progress": 0,
                    "busy": False, "error": "",
                })
            self.save()

    def remove(self, job_id):
        with self.condition:
            if self.automatic or any(job["busy"] for job in self.state["jobs"] if job["automatic"]):
                raise ValueError("Hãy chờ hàng đợi dừng trước khi xóa mục")
            self.state["jobs"] = [job for job in self.state["jobs"]
                                  if job["id"] != job_id or not job["automatic"]]
            self.save()

    def move(self, job_id, direction):
        with self.condition:
            if self.automatic or any(job["busy"] for job in self.state["jobs"] if job["automatic"]):
                raise ValueError("Hãy chờ hàng đợi dừng trước khi đổi thứ tự")
            jobs = self.state["jobs"]
            waiting = [index for index, job in enumerate(jobs)
                       if job["automatic"] and job["stage"] == "waiting" and not job.get("options")]
            position = next((index for index, value in enumerate(waiting) if jobs[value]["id"] == job_id), None)
            if position is not None and 0 <= position + direction < len(waiting):
                first, second = waiting[position], waiting[position + direction]
                jobs[first], jobs[second] = jobs[second], jobs[first]
                self.save()

    def configure_job(self, job_id, selection):
        with self.condition:
            job = next((row for row in self.state["jobs"]
                        if row["automatic"] and row["id"] == job_id), None)
            if job is None:
                raise LookupError("Không tìm thấy file TXT trong hàng đợi")
            if self.automatic or job["busy"] or job["stage"] != "waiting" or job.get("options"):
                raise ValueError("Chỉ có thể đổi giọng và style trước khi file TXT bắt đầu chạy")
            job.update(selection)
            self.save()

    def start(self, automatic, options, *, styles=None, project_parent=None):
        with self.condition:
            jobs = [job for job in self.state["jobs"] if job["automatic"] == automatic
                    and job["stage"] != "done"]
            if not jobs:
                raise ValueError("Hàng chờ TXT đang trống")
            pending = []
            for job in jobs:
                if job.get("options"):
                    continue
                job_options = deepcopy(options)
                if automatic and (style_id := job.get("style_id")) is not None:
                    if style_id and style_id not in (styles or {}):
                        raise ValueError(f"Style của {job['name']} đã bị xóa. Hãy chọn lại style.")
                    job_options["style"] = deepcopy(styles[style_id]) if style_id else None
                job_options.update(voice=job.get("voice_id") or self.state["voice"],
                                   output=str(project_parent or self.default_output))
                if not automatic and self.state["audio_output"]:
                    job_options["audio_output"] = self.state["audio_output"]
                pending.append((job, job_options))
            for job, job_options in pending:
                job["options"] = job_options
            for job in jobs:
                if not job["busy"]:
                    job["error"] = ""
            if automatic:
                self.automatic = True
            else:
                self.manual = True
            self.save()
            self.wake()

    def preview(self, text, voice, *, cache_sample=False):
        extension = ".mp3" if voice.startswith("edge:") else ".wav"
        cache_path = None
        if cache_sample:
            key = hashlib.sha256(f"v2\0{voice}\0{text}".encode("utf-8")).hexdigest()
            cache_path = self.directory / "preview-cache" / (key + extension)
            if cache_path.is_file() and cache_path.stat().st_size:
                ready = Future()
                ready.set_result((cache_path.read_bytes(), extension))
                return ready
        return self.preview_pool.submit(self.render_preview, text, voice, extension, cache_path)

    def cached_preview_path(self, text, voice):
        extension = ".mp3" if voice.startswith("edge:") else ".wav"
        key = hashlib.sha256(f"v2\0{voice}\0{text}".encode("utf-8")).hexdigest()
        path = self.directory / "preview-cache" / (key + extension)
        return path if path.is_file() and path.stat().st_size else None

    def render_preview(self, text, voice, extension, cache_path):
        if cache_path is not None and cache_path.is_file() and cache_path.stat().st_size:
            return cache_path.read_bytes(), extension
        if cache_path is not None:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="voice-preview-", dir=cache_path.parent if cache_path else None) as directory:
            result = synthesize(text, voice, Path(directory), lambda _: None)
            audio = Path(result["media_path"])
            content = audio.read_bytes()
            if cache_path is not None:
                audio.replace(cache_path)
            return content, extension

    def wake(self):
        if self.worker is None:
            self.worker = threading.Thread(target=self.dispatch, name="audio-workflow", daemon=True)
            self.worker.start()
        self.condition.notify_all()

    def dispatch(self):
        with self.condition:
            while True:
                jobs = self.state["jobs"]
                first = next((job for job in jobs if job["automatic"] and job["stage"] != "done"), None)
                manual = [job for job in jobs if not job["automatic"] and job["stage"] != "done"]
                if self.automatic and (first is None or first["error"]):
                    self.automatic = False
                    self.condition.notify_all()
                if not manual or all(job["error"] for job in manual):
                    self.manual = False
                ready = self.automatic and not any(job["automatic"] and job["busy"] for job in jobs)
                candidates = ([first] if ready else []) + (manual if self.manual else [])
                now = time.monotonic()
                for job in candidates:
                    if sum(kind == "voice" for _, kind in self.running) >= self.state["threads"]:
                        break
                    if (job["busy"] or job["error"] or not job.get("options")
                            or job["stage"] not in {"waiting", "voice"}):
                        continue
                    voice = job["options"]["voice"]
                    if voice.startswith("edge:"):
                        if self.pending_edge is not None or now < self.next_edge_start:
                            continue
                        self.pending_edge = job["id"]
                    self.launch(job, "voice")
                if ready and first["stage"] in {"split", "prompt"}:
                    self.launch(first, "prepare")
                if ready and first["stage"] in {"image", "video"}:
                    self.launch(first, "render")
                delay = max(0.001, self.next_edge_start - time.monotonic()) if now < self.next_edge_start else None
                self.condition.wait(timeout=delay)

    def launch(self, job, kind):
        self.running.add((job["id"], kind))
        job["busy"] = True
        if kind == "voice":
            job["stage"] = "voice"
        self.save()
        self.pool.submit(self.work, job, kind)

    def update(self, job, **fields):
        with self.condition:
            job.update(fields)
            self.save()
            self.condition.notify_all()

    def begin_synthesis(self, job):
        with self.condition:
            if self.pending_edge == job["id"]:
                self.pending_edge = None
                self.next_edge_start = time.monotonic() + 4
                self.condition.notify_all()

    def work(self, job, kind):
        try:
            if kind == "voice":
                text = read_voice_text(job["txt_path"])
                if not text:
                    raise ValueError("File TXT không có nội dung")
                options = job["options"]
                project_name = f"{Path(job['txt_path']).stem[:100]}_{job['id'][:8]}"
                root = Path(options["output"]) / project_name
                self.update(job, project_root=str(root), progress=0)

                def progress(value):
                    if value > job["progress"]:
                        self.update(job, progress=value)

                self.begin_synthesis(job)
                destination = options.get("audio_output")
                if destination:
                    results = synthesize(text, options["voice"], root / "00_VOICE", progress,
                                         audio_destination=Path(destination) / project_name)
                else:
                    results = synthesize(text, options["voice"], root / "00_VOICE", progress)
                self.update(job, **results, progress=100, stage="split" if job["automatic"] else "done")
            elif kind == "prepare":
                self.prepare_project(job, self.update)
            else:
                self.render_project(job, self.update)
        except Exception as exc:
            self.update(job, error=str(exc) or type(exc).__name__)
        finally:
            with self.condition:
                if self.pending_edge == job["id"]:
                    self.pending_edge = None
                self.running.discard((job["id"], kind))
                job["busy"] = False
                self.save()
                self.condition.notify_all()
