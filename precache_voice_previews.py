"""Tạo trước các bản nghe thử cố định cho toàn bộ danh sách giọng."""
from __future__ import annotations

import os
from pathlib import Path

from audio_workflow import AudioWorkflow
from voice_synthesis import voice_catalog


DATA_DIR = Path(os.getenv("LOCALAPPDATA", Path.home())) / "FlowLinkTest_v09" / "voice-workflow"


def main() -> int:
    workflow = AudioWorkflow(DATA_DIR, DATA_DIR, None, None)
    voices = voice_catalog()
    failures = []
    for index, voice in enumerate(voices, 1):
        cached = workflow.cached_preview_path(voice["sample"], voice["id"])
        if cached is not None:
            print(f"[{index:02}/{len(voices)}] Có sẵn: {voice['name']} ({voice['engine']})", flush=True)
            continue
        print(f"[{index:02}/{len(voices)}] Đang tạo: {voice['name']} ({voice['engine']})", flush=True)
        try:
            workflow.preview(voice["sample"], voice["id"], cache_sample=True).result()
        except Exception as exc:
            failures.append((voice["id"], str(exc)))
            print(f"  Lỗi: {exc}", flush=True)
    print(f"Hoàn tất: {len(voices) - len(failures)}/{len(voices)} giọng.", flush=True)
    for voice_id, detail in failures:
        print(f"- {voice_id}: {detail}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
