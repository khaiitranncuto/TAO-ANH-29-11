"""Speech generation and time-aligned subtitle export."""

import asyncio
import json
import re
import threading
import wave
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, files


LANGUAGES = {
    "vi": ("Tiếng Việt", "Xin chào, đây là bản nghe thử của giọng {name}. Một giọng đọc hay không chỉ cần rõ ràng, mà còn phải có nhịp điệu tự nhiên, truyền cảm và dễ nghe trong thời gian dài. Bạn hãy nghe kỹ cách giọng này phát âm, ngắt nghỉ và thể hiện cảm xúc, để chọn ra chất giọng phù hợp nhất cho câu chuyện của bạn."),
    "a": ("Tiếng Anh (Mỹ)", "Hello, this is a longer sample of the {name} voice. A great narrator should sound clear, natural, warm, and comfortable over an entire story. Listen closely to the pronunciation, rhythm, pauses, and emotional character, then decide whether this voice is the right match for your next creative project."),
    "b": ("Tiếng Anh (Anh)", "Hello, this is a longer sample of the {name} voice. A fine narrator should sound clear, natural, warm, and pleasant throughout an entire story. Listen carefully to the pronunciation, rhythm, pauses, and character, then decide whether this voice suits your next creative project."),
    "e": ("Tiếng Tây Ban Nha", "Hola, esta es una muestra más larga de esta voz. Una buena narración debe sonar clara, natural y agradable durante toda una historia. Escucha con atención la pronunciación, el ritmo, las pausas y la emoción para elegir la voz perfecta para tu próximo proyecto."),
    "f": ("Tiếng Pháp", "Bonjour, voici un échantillon plus long de cette voix. Une bonne narration doit rester claire, naturelle et agréable tout au long d'une histoire. Écoutez attentivement la prononciation, le rythme, les pauses et l'émotion afin de choisir la voix idéale pour votre prochain projet."),
    "h": ("Tiếng Hindi", "नमस्ते, यह इस आवाज़ का एक लंबा नमूना है। एक अच्छी कहानी की आवाज़ साफ़, स्वाभाविक और सुनने में सुखद होनी चाहिए। अगले प्रोजेक्ट के लिए सही आवाज़ चुनने से पहले उच्चारण, लय और भावना को ध्यान से सुनें।"),
    "i": ("Tiếng Ý", "Ciao, questo è un esempio più lungo di questa voce. Una buona narrazione deve essere chiara, naturale e piacevole per tutta la storia. Ascolta con attenzione la pronuncia, il ritmo, le pause e l'emozione, poi scegli la voce più adatta al tuo prossimo progetto creativo."),
    "j": ("Tiếng Nhật", "こんにちは。これはこの音声の少し長いサンプルです。良いナレーションは、物語の最後まで明瞭で自然に聞こえることが大切です。発音、リズム、間の取り方、そして感情をよく聞いて、次の作品に最適な声を選んでください。"),
    "p": ("Tiếng Bồ Đào Nha", "Olá, esta é uma amostra mais longa desta voz. Uma boa narração deve soar clara, natural e agradável durante toda a história. Ouça com atenção a pronúncia, o ritmo, as pausas e a emoção para escolher a voz ideal para o seu próximo projeto."),
    "z": ("Tiếng Trung", "你好，这是这个声音的较长试听版本。优秀的旁白不仅要清晰自然，还应该在整个故事中保持舒适的节奏和真实的情感。请仔细聆听它的发音、停顿、语速和感情，然后为你的下一个创意项目选择最合适的声音。"),
}
KOKORO = """
af_alloy af_aoede af_bella af_heart af_jessica af_kore af_nicole af_nova af_river af_sarah af_sky
am_adam am_echo am_eric am_fenrir am_liam am_michael am_onyx am_puck am_santa
bf_alice bf_emma bf_isabella bf_lily bm_daniel bm_fable bm_george bm_lewis
ef_dora em_alex em_santa ff_siwis hf_alpha hf_beta hm_omega hm_psi
if_sara im_nicola jf_alpha jf_gongitsune jf_nezumi jf_tebukuro jm_kumo
pf_dora pm_alex pm_santa zf_xiaobei zf_xiaoni zf_xiaoxiao zf_xiaoyi
zm_yunjian zm_yunxi zm_yunxia zm_yunyang
""".split()
VIENEU = (
    "Adam bựa|Trúc Ly|Thiện Minh|Mai Anh|Hải Đăng|Thùy Dung|Thiền Tâm Đức|Ngọc Huyền|"
    "Quang Sơn|Ngọc Trân|Minh Đức|Phạm Tuyên|Thái Sơn|Xuân Vĩnh|Thanh Bình|Ngọc Linh|"
    "Đoan Trang|Thục Đoan|Minh Triết|Mỹ Duyên|Quỳnh Anh|Đức Trí|Kim Thanh|Adam|Quốc Tuấn"
).split("|")
EDGE = {"vi-VN-NamMinhNeural": "Nam Minh", "vi-VN-HoaiMyNeural": "Hoài My"}
ENGINES = {"edge": "Edge TTS", "kokoro": "Kokoro v1.0", "vieneu": "VieNeu v3 Turbo"}
KOKORO_REPO = "hexgrad/Kokoro-82M"
local_voice_lock = threading.RLock()


@lru_cache(maxsize=2)
def local_voice_model(engine):
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("Tạo giọng local cần GPU NVIDIA và PyTorch CUDA. Python hiện chưa nhận CUDA.")
    if engine == "kokoro":
        from kokoro import KModel

        model = KModel(repo_id=KOKORO_REPO, config=kokoro_asset("config.json"),
                       model=kokoro_asset("kokoro-v1_0.pth")).to("cuda").eval()
        return model, {}
    from vieneu import Vieneu

    return Vieneu(mode="v3turbo", device="cuda", backend="pytorch")


def voice_catalog():
    presets = VIENEU
    try:
        for item in files("vieneu") or ():
            if item.name == "voices_v3_turbo.json":
                data = json.loads(item.locate().read_text(encoding="utf-8"))
                voices = data.get("presets", data.get("voices", {}))
                if isinstance(voices, dict) and voices:
                    presets = list(voices)
                break
    except (PackageNotFoundError, OSError, ValueError):
        pass
    rows = [(f"edge:{key}", name, "vi") for key, name in EDGE.items()]
    rows += [(f"vieneu:{name}", name, "vi") for name in presets]
    rows += [(f"kokoro:{key}", key.split("_")[1].title(), key[0]) for key in KOKORO]
    return [
        {"id": key, "name": name, "language": LANGUAGES[lang][0],
         "engine": ENGINES[key.partition(":")[0]], "sample": LANGUAGES[lang][1].format(name=name)}
        for key, name, lang in rows
    ]


def srt_time(seconds):
    total = round(seconds * 1000)
    minutes, remainder = divmod(total, 60_000)
    hours, minutes = divmod(minutes, 60)
    seconds, ms = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{ms:03}"


async def edge_audio(text, voice, destination, progress):
    import edge_tts

    cues = []
    consumed = 0
    with destination.open("wb") as output:
        async for packet in edge_tts.Communicate(text, voice, boundary="SentenceBoundary").stream():
            if packet["type"] == "audio":
                output.write(packet["data"])
            elif packet["type"] == "SentenceBoundary":
                begin = packet["offset"] / 10_000_000
                end = begin + packet["duration"] / 10_000_000
                cues.append((begin, end, packet["text"]))
                consumed += len(packet["text"])
                progress(min(95, 95 * consumed // len(text)))
    return cues


def kokoro_asset(filename):
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    try:
        return hf_hub_download(KOKORO_REPO, filename, local_files_only=True)
    except LocalEntryNotFoundError:
        return hf_hub_download(KOKORO_REPO, filename)


def offline_audio(text, engine, voice, destination, progress):
    import numpy as np

    if engine == "kokoro":
        from kokoro import KPipeline

        with local_voice_lock:
            model, pipelines = local_voice_model(engine)
            language = voice[0]
            if language not in pipelines:
                pipelines[language] = KPipeline(
                    lang_code=language, repo_id=KOKORO_REPO, model=model)
            pipeline = pipelines[language]
        voice_path = kokoro_asset(f"voices/{voice}.pt")
        rate = 24000

        def speak(line):
            with local_voice_lock:
                return [(result.graphemes, result.audio.detach().cpu().numpy()) for result in pipeline(line, voice=voice_path)]
    else:
        with local_voice_lock:
            model = local_voice_model(engine)
        rate = 48000

        def speak(line):
            with local_voice_lock:
                return [(line, model.infer(line, voice=voice))]

    lines = [
        chunk for sentence in re.split(r"(?<=[.!?。！？])\s*|\n+", text) if sentence.strip()
        for chunk in re.findall(r".{1,180}(?:\s|$)|.{1,180}", sentence.strip())
        if chunk.strip()
    ]
    frames = 0
    cues = []
    with wave.open(str(destination), "wb") as output:
        output.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        for index, line in enumerate(lines, 1):
            for spoken, samples in speak(line.strip()):
                samples = np.asarray(samples, dtype=np.float32).reshape(-1)
                if not len(samples):
                    raise RuntimeError("Bộ tạo giọng trả về đoạn audio trống")
                start = frames / rate
                frames += len(samples)
                output.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
                cues.append((start, frames / rate, spoken.strip()))
            progress(95 * index // len(lines))
    return cues


def voice_output_paths(voice_id, output, audio_destination=None):
    ext = "mp3" if voice_id.startswith("edge:") else "wav"
    audio = (output / f"voice.{ext}" if audio_destination is None
             else audio_destination.parent / f"{audio_destination.name}.{ext}")
    return audio, output / "voice.srt"


def synthesize(text, voice_id, output, progress, *, audio_destination=None):
    engine, _, voice = voice_id.partition(":")
    output.mkdir(parents=True, exist_ok=True)
    if audio_destination is not None and not audio_destination.parent.is_dir():
        raise RuntimeError("Thư mục xuất audio không còn tồn tại")
    audio, subtitle = voice_output_paths(voice_id, output, audio_destination)
    ext = audio.suffix.lstrip(".")
    audio_tmp = audio.with_name(f"{audio.stem}.tmp.{ext}")
    srt_tmp = output / "voice.tmp.srt"
    try:
        try:
            if engine == "edge":
                cues = asyncio.run(edge_audio(text, voice, audio_tmp, progress))
            else:
                cues = offline_audio(text, engine, voice, audio_tmp, progress)
        except ImportError as exc:
            raise RuntimeError(f"Thiếu thành phần của {ENGINES[engine]}: {exc}") from exc
        except SystemExit as exc:
            raise RuntimeError(f"{ENGINES[engine]} không khởi tạo được tài nguyên giọng ({exc})") from exc
        cues = [(start, end, line) for start, end, line in cues if end > start and line.strip()]
        if not cues or audio_tmp.stat().st_size <= 0:
            raise RuntimeError("Bộ tạo giọng không trả về đủ audio và mốc phụ đề")
        srt_tmp.write_text("\n\n".join(
            f"{index}\n{srt_time(start)} --> {srt_time(end)}\n{line}"
            for index, (start, end, line) in enumerate(cues, 1)
        ) + "\n", encoding="utf-8")
        audio_tmp.replace(audio)
        srt_tmp.replace(subtitle)
        return {"media_path": str(audio), "srt_path": str(subtitle)}
    finally:
        audio_tmp.unlink(missing_ok=True)
        srt_tmp.unlink(missing_ok=True)
