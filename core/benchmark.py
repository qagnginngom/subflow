"""
Built-in Self-Benchmark & Accuracy Evaluator for SubFlow (v2).
Synthesizes real English speech, runs both streaming partial & final passes through Whisper,
measures Word Accuracy (%), Partial STT latency, Final STT latency, Warm/Cold Translation latency,
and TTS latency, then recommends the optimal configuration automatically.
"""

from __future__ import annotations

import difflib
import os
import re
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np

from config import AppConfig
from engines import LocalWhisperEngine, _TRANSLATE_CACHE, _TRANSLATE_LOCK, translate_google_free
from tts_player import LiveVoiceoverPlayer

TEST_SENTENCE_EN = (
    "Hello everyone, today we are going to test the live subtitle accuracy and translation speed."
)


@dataclass
class BenchmarkReport:
    device: str
    model_name: str
    partial_stt_s: float
    stt_latency_s: float
    trans_latency_s: float
    tts_latency_s: float
    accuracy_pct: float
    recognized_text: str
    translated_text: str
    recommendation: str
    suggested_model: str


def _normalize_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def compute_word_accuracy(reference: str, hypothesis: str) -> float:
    ref = _normalize_words(reference)
    hyp = _normalize_words(hypothesis)
    if not ref:
        return 0.0
    ratio = difflib.SequenceMatcher(None, ref, hyp).ratio()
    return round(ratio * 100.0, 1)


def _generate_test_pcm16() -> Optional[bytes]:
    """Generate a real 16kHz mono PCM16 clip of TEST_SENTENCE_EN using Google/Edge TTS + ffmpeg."""
    player = LiveVoiceoverPlayer()
    tmp_mp3 = os.path.join(tempfile.gettempdir(), "subflow_bench_ref.mp3")
    tmp_wav = os.path.join(tempfile.gettempdir(), "subflow_bench_ref.wav")
    try:
        ok, _ = player._synthesize_to_file(TEST_SENTENCE_EN, "gtts-en", "+0%", tmp_mp3)
        if not ok:
            return None

        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        subprocess.run(
            [ffmpeg_exe, "-y", "-i", tmp_mp3, "-ar", "16000", "-ac", "1", "-f", "wav", tmp_wav],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        with wave.open(tmp_wav, "rb") as wf:
            return wf.readframes(wf.getnframes())
    except Exception:
        return None
    finally:
        for p in (tmp_mp3, tmp_wav):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass


def run_self_benchmark(
    cfg: AppConfig,
    local_engine: LocalWhisperEngine,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> BenchmarkReport:
    def log(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    log("1/4 Đang tạo mẫu giọng nói tiếng Anh chuẩn để kiểm chứng...")
    pcm = _generate_test_pcm16()
    if not pcm:
        raise RuntimeError("Không thể tạo file âm thanh mẫu (cần kết nối mạng).")

    log(f"2/4 Đang đo tốc độ Streaming & độ chuẩn Whisper ({cfg.whisper_model})...")
    model = local_engine._ensure_model(cfg.whisper_model, cfg.whisper_device)
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) * (1.0 / 32768.0)

    # Warmup GPU kernel
    list(model.transcribe(audio[:16000], language="en", beam_size=1, without_timestamps=True, vad_filter=False)[0])

    # Measure live partial speed (first 2.0s slice, vad_filter=False, beam=1)
    t_p0 = time.perf_counter()
    list(model.transcribe(audio[:32000], language="en", beam_size=1, without_timestamps=True, vad_filter=False)[0])
    partial_s = time.perf_counter() - t_p0

    # Measure full final sentence accuracy & latency
    t0 = time.perf_counter()
    segs, _ = model.transcribe(
        audio,
        language="en",
        task="transcribe",
        beam_size=2,
        without_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 220, "speech_pad_ms": 200},
    )
    recognized = " ".join(s.text.strip() for s in segs).strip()
    stt_s = time.perf_counter() - t0
    acc = compute_word_accuracy(TEST_SENTENCE_EN, recognized)

    log("3/4 Đang đo tốc độ dịch Anh → Việt (kết nối giữ sẵn thực tế)...")
    # Warm up TLS connection pool first, then measure true steady-state uncached network latency
    translate_google_free("Warmup connection.", target_lang="vi", source_lang="en")
    target_sentence = recognized or TEST_SENTENCE_EN
    with _TRANSLATE_LOCK:
        _TRANSLATE_CACHE.pop((" ".join(target_sentence.split()), "en", "vi"), None)
    t1 = time.perf_counter()
    translated = translate_google_free(target_sentence, target_lang="vi", source_lang="en")
    trans_s = time.perf_counter() - t1

    log("4/4 Đang đo tốc độ giọng thuyết minh (TTS)...")
    player = LiveVoiceoverPlayer()
    tmp_tts = os.path.join(tempfile.gettempdir(), "subflow_bench_tts.mp3")
    t2 = time.perf_counter()
    player._synthesize_to_file(translated or "Xin chào", cfg.tts_voice, cfg.tts_rate, tmp_tts)
    tts_s = time.perf_counter() - t2
    try:
        if os.path.exists(tmp_tts):
            os.remove(tmp_tts)
    except Exception:
        pass

    dev = "GPU CUDA" if local_engine.active_device == "cuda" else "CPU"
    suggested = cfg.whisper_model
    live_delay = partial_s + trans_s
    if local_engine.active_device == "cuda":
        if acc < 92.0 and cfg.whisper_model in ("tiny", "base"):
            suggested = "small"
            rec = (
                f"Độ chuẩn hiện tại {acc}% có thể nâng cao hơn. GPU CUDA của bạn rất nhanh — "
                "khuyên chuyển lên 'small' để đạt 96-100% mà độ trễ vẫn dưới 0.5s."
            )
        elif stt_s > 1.1 and cfg.whisper_model in ("medium", "large-v3-turbo"):
            suggested = "small"
            rec = f"Model {cfg.whisper_model} hơi nặng ({stt_s:.2f}s). Hạ xuống 'small' sẽ cho phản hồi tức thì hơn."
        else:
            rec = f"ĐẠT CHUẨN THỰC CHIẾN ({dev}, độ chuẩn {acc}%, phản hồi chữ live chỉ ~{live_delay:.2f}s)!"
    else:
        if stt_s > 1.6:
            suggested = "base"
            rec = f"Đang chạy CPU ({stt_s:.2f}s). Khuyên dùng model 'base' hoặc chế độ Online."
        else:
            rec = f"CPU chạy ổn định ({stt_s:.2f}s, độ chuẩn {acc}%)."

    return BenchmarkReport(
        device=dev,
        model_name=cfg.whisper_model,
        partial_stt_s=partial_s,
        stt_latency_s=stt_s,
        trans_latency_s=trans_s,
        tts_latency_s=tts_s,
        accuracy_pct=acc,
        recognized_text=recognized,
        translated_text=translated,
        recommendation=rec,
        suggested_model=suggested,
    )
