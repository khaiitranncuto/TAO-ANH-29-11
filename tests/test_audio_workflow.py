from pathlib import Path
from threading import Event
import time

import pytest

from audio_workflow import AudioWorkflow


def wait_for(workflow, predicate):
    with workflow.condition:
        assert workflow.condition.wait_for(predicate, timeout=6)


def sources(tmp_path, count):
    paths = [tmp_path / f"input-{index}.txt" for index in range(count)]
    for path in paths:
        path.write_text(path.stem, encoding="utf-8")
    return paths


@pytest.mark.parametrize("custom_audio", [False, True])
def test_manual_voice_audio_destination_is_separate_from_project(tmp_path, monkeypatch, custom_audio):
    project_parent = tmp_path / "projects"
    audio_folder = tmp_path / "standalone"
    audio_folder.mkdir()
    def offline_audio(text, engine, voice, path, progress):
        path.write_bytes(b"audio")
        return [(0, 1, text)]

    monkeypatch.setattr("voice_synthesis.offline_audio", offline_audio)
    workflow = AudioWorkflow(tmp_path / "state", tmp_path / "defaults", None, None)
    workflow.settings({"voice": "kokoro:af_heart", "audio_output": str(audio_folder) if custom_audio else ""})
    workflow.add(sources(tmp_path, 1), False)
    workflow.start(False, {}, project_parent=project_parent)
    wait_for(workflow, lambda: workflow.state["jobs"][0]["stage"] == "done")
    job = workflow.snapshot()["jobs"][0]
    root = Path(job["project_root"])
    assert root.parent == project_parent
    assert Path(job["srt_path"]).parent == root / "00_VOICE"
    media = Path(job["media_path"])
    assert media.read_bytes() == b"audio"
    assert media.parent == (audio_folder if custom_audio else root / "00_VOICE")
    assert job["transfer_ready"]
    assert workflow.transfer_project_root(job["id"], job) == root


def test_automatic_jobs_keep_individual_voice_and_style_after_reopening(tmp_path, monkeypatch):
    used_voices = {}
    used_styles = {}
    directory = tmp_path / "state"
    default_style = {"id": 1, "name": "Watercolor"}
    local_style = {"id": 2, "name": "Riverside", "local": {"guide": "Soft light"}}

    def synthesize(text, voice, output, progress):
        used_voices[text] = voice
        return {}

    def prepare(job, update):
        used_styles[job["name"]] = job["options"]["style"]
        update(job, stage="image")

    def render(job, update):
        update(job, stage="done")

    monkeypatch.setattr("audio_workflow.synthesize", synthesize)
    initial = AudioWorkflow(directory, tmp_path, prepare, render)
    initial.settings({"voice": "kokoro:af_heart"})
    initial.add(sources(tmp_path, 3), True)
    first, second, _ = initial.snapshot()["jobs"]
    initial.configure_job(first["id"], {"voice_id": "kokoro:af_bella", "style_id": 2})
    initial.configure_job(second["id"], {"style_id": 0})

    workflow = AudioWorkflow(directory, tmp_path, prepare, render)
    workflow.start(True, {"style": default_style}, styles={1: default_style, 2: local_style})
    wait_for(workflow, lambda: all(job["stage"] == "done" for job in workflow.state["jobs"]))

    assert used_voices == {"input-0": "kokoro:af_bella", "input-1": "kokoro:af_heart",
                           "input-2": "kokoro:af_heart"}
    assert used_styles == {"input-0.txt": local_style, "input-1.txt": None, "input-2.txt": default_style}


def test_automatic_queue_waits_for_previous_video_before_starting_next_voice(tmp_path, monkeypatch):
    release_first_video = Event()
    first_video_started = Event()
    second_voice_started = Event()
    stages = []

    def synthesize(text, voice, output, progress):
        stages.append((text, "voice"))
        if text == "input-1":
            second_voice_started.set()
        return {}

    def prepare(job, update):
        stages.append((Path(job["name"]).stem, "prepare"))
        update(job, stage="image")

    def render(job, update):
        if job["name"] == "input-0.txt":
            first_video_started.set()
            assert release_first_video.wait(6)
        stages.append((Path(job["name"]).stem, "video_done"))
        update(job, stage="done")

    monkeypatch.setattr("audio_workflow.synthesize", synthesize)
    workflow = AudioWorkflow(tmp_path / "state", tmp_path, prepare, render)
    workflow.settings({"threads": 2, "voice": "kokoro:af_heart"})
    first, second = sources(tmp_path, 2)
    workflow.add([first], True)
    workflow.start(True, {})
    try:
        assert first_video_started.wait(6)
        workflow.add([second], True)
        added = workflow.snapshot()["jobs"][1]
        style = {"id": 4, "name": "New style"}
        workflow.configure_job(added["id"], {"voice_id": "kokoro:af_bella", "style_id": 4}, style=style)
        assert not second_voice_started.wait(0.2)
        assert workflow.snapshot()["jobs"][1]["stage"] == "waiting"
        release_first_video.set()
        wait_for(workflow, lambda: all(job["stage"] == "done" for job in workflow.state["jobs"]))
        assert stages == [(name, stage) for name in ("input-0", "input-1")
                          for stage in ("voice", "prepare", "video_done")]
        assert workflow.snapshot()["jobs"][1]["options"]["voice"] == "kokoro:af_bella"
        assert workflow.snapshot()["jobs"][1]["options"]["style"] == style
    finally:
        release_first_video.set()


def test_stop_automatic_keeps_completed_stage_and_leaves_next_file_waiting(tmp_path, monkeypatch):
    entered = Event()
    finish_voice = Event()
    synthesized = []

    def synthesize(text, voice, output, progress):
        synthesized.append(text)
        entered.set()
        assert finish_voice.wait(6)
        return {}

    monkeypatch.setattr("audio_workflow.synthesize", synthesize)
    workflow = AudioWorkflow(tmp_path / "state", tmp_path,
                             lambda job, update: update(job, stage="image"),
                             lambda job, update: update(job, stage="done"))
    workflow.settings({"voice": "kokoro:af_heart"})
    workflow.add(sources(tmp_path, 2), True)
    workflow.start(True, {})
    try:
        assert entered.wait(6)
        workflow.stop_automatic()
        assert workflow.snapshot()["automatic_stopping"]
    finally:
        finish_voice.set()
    wait_for(workflow, lambda: not any(job["busy"] for job in workflow.state["jobs"]))
    assert [job["stage"] for job in workflow.snapshot()["jobs"]] == ["split", "waiting"]
    workflow.start(True, {})
    wait_for(workflow, lambda: all(job["stage"] == "done" for job in workflow.state["jobs"]))
    assert synthesized == ["input-0", "input-1"]


def test_edge_jobs_have_four_seconds_between_starts(tmp_path, monkeypatch):
    starts = []

    def synthesize(text, voice, output, progress):
        starts.append(time.monotonic())
        return {}

    monkeypatch.setattr("audio_workflow.synthesize", synthesize)
    workflow = AudioWorkflow(tmp_path / "state", tmp_path, None, None)
    workflow.add(sources(tmp_path, 2), False)
    workflow.start(False, {})
    wait_for(workflow, lambda: len(starts) == 2 and all(job["stage"] == "done" for job in workflow.state["jobs"]))
    assert starts[1] - starts[0] >= 3.95


def test_resume_retries_saved_step_without_recreating_voice(tmp_path, monkeypatch):
    synthesized = []

    def synthesize(text, voice, output, progress):
        synthesized.append(text)
        output.mkdir(parents=True)
        audio, srt = output / "voice.wav", output / "voice.srt"
        audio.write_bytes(b"audio")
        srt.write_bytes(b"srt")
        return {"media_path": str(audio), "srt_path": str(srt)}

    def prepare(job, update):
        update(job, stage="image")

    def failed_render(job, update):
        update(job, stage="video")
        raise RuntimeError("Interrupted")

    monkeypatch.setattr("audio_workflow.synthesize", synthesize)
    directory = tmp_path / "state"
    initial = AudioWorkflow(directory, tmp_path, prepare, failed_render)
    initial.settings({"voice": "kokoro:af_heart"})
    initial.add(sources(tmp_path, 2), True)
    initial.start(True, {})
    wait_for(initial, lambda: not initial.automatic and not initial.state["jobs"][0]["busy"])
    assert initial.state["jobs"][0]["error"] == "Interrupted"
    assert initial.state["jobs"][1]["stage"] == "waiting"
    assert synthesized == ["input-0"]

    def finish_video(job, update):
        if job["name"] == "input-0.txt":
            assert job["stage"] == "video"
        assert Path(job["media_path"]).read_bytes() == b"audio"
        update(job, stage="done")

    resumed = AudioWorkflow(directory, tmp_path, prepare, finish_video)
    assert not resumed.snapshot()["automatic_running"]
    resumed.start(True, {})
    wait_for(resumed, lambda: all(job["stage"] == "done" for job in resumed.state["jobs"]))
    assert synthesized == ["input-0", "input-1"]
