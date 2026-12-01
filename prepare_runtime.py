"""First-run preparation executed by the packaged Python backend."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from urllib.request import urlopen, urlretrieve


def prepare(report):
    from app import available_browsers
    from voice_synthesis import KOKORO, LANGUAGES, kokoro_asset, offline_audio, voice_catalog, synthesize
    from logo_cleanup import load_model

    report("Kiểm tra FFmpeg và trình duyệt")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("Thiếu FFmpeg trong bộ cài")
    if not available_browsers():
        with tempfile.TemporaryDirectory() as folder:
            installer = Path(folder) / "ChromeSetup.exe"
            urlretrieve("https://dl.google.com/chrome/install/latest/chrome_installer.exe", installer)
            subprocess.run([str(installer), "/silent", "/install"], check=True, timeout=600)
        if not available_browsers():
            raise RuntimeError("Chưa cài được trình duyệt. Hãy cài Chrome rồi bấm Thử lại.")

    report("Chuẩn bị model giọng Kokoro và các giọng đọc")
    kokoro_asset("config.json")
    kokoro_asset("kokoro-v1_0.pth")
    for voice in KOKORO:
        report(f"Tải giọng Kokoro · {voice}")
        kokoro_asset(f"voices/{voice}.pt")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        for language in LANGUAGES:
            if language == "vi":
                continue
            voice = next(value for value in KOKORO if value.startswith(language))
            report(f"Kiểm tra giọng · {LANGUAGES[language][0]}")
            offline_audio(LANGUAGES[language][1].format(name="test"), "kokoro", voice,
                          root / "test.wav", lambda _: None)
        report("Chuẩn bị và kiểm tra giọng VieNeu")
        voice = next(row["id"] for row in voice_catalog() if row["id"].startswith("vieneu:"))
        synthesize("Xin chào, đây là bản kiểm tra giọng đọc.", voice, root / "vieneu", lambda _: None)
        report("Kiểm tra kết nối Edge TTS")
        synthesize("Xin chào.", "edge:vi-VN-NamMinhNeural", root / "edge", lambda _: None)

    report("Chuẩn bị model xóa logo")
    load_model()
    report("Chuẩn bị Ollama")
    ollama = shutil.which("ollama")
    default = Path(os.environ["LOCALAPPDATA"]) / "Programs/Ollama/ollama.exe"
    if ollama is None and default.is_file():
        ollama = str(default)
    if ollama is None:
        with tempfile.TemporaryDirectory() as folder:
            installer = Path(folder) / "OllamaSetup.exe"
            urlretrieve("https://ollama.com/download/OllamaSetup.exe", installer)
            subprocess.run([str(installer), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
                           check=True, timeout=900)
        if not default.is_file():
            raise RuntimeError("Chưa cài được Ollama. Hãy kiểm tra quyền cài đặt và bấm Thử lại.")
        ollama = str(default)
    try:
        urlopen("http://127.0.0.1:11434/api/tags", timeout=3).close()
    except OSError:
        subprocess.Popen([ollama, "serve"], creationflags=subprocess.CREATE_NO_WINDOW,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env={**os.environ, "OLLAMA_NUM_PARALLEL": "4"})
        for _ in range(30):
            try:
                urlopen("http://127.0.0.1:11434/api/tags", timeout=2).close()
                break
            except OSError:
                time.sleep(1)
    model = os.environ.get("LOCAL_STYLE_MODEL", "").strip() or "qwen3:4b"
    report(f"Tải và kiểm tra AI local · {model}")
    subprocess.run([ollama, "pull", model], check=True, timeout=7200)
    from local_style import request_scene
    request_scene({"CURRENT": "Mưa rơi ngoài sân.", "character_profiles": [], "visual_guide": "Watercolor"})
    report("Sẵn sàng sử dụng")


def main():
    directory = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FlowLinkTest_v09"
    directory.mkdir(parents=True, exist_ok=True)
    status = directory / "preparation.json"
    def report(message, done=False, error=False):
        temporary = status.with_suffix(".tmp")
        temporary.write_text(json.dumps({"message": message, "done": done, "error": error,
                                         "version": 1}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(status)
    try:
        prepare(report)
        report("Sẵn sàng sử dụng", done=True)
    except Exception as error:
        report(str(error), error=True)
        raise


if __name__ == "__main__":
    main()
