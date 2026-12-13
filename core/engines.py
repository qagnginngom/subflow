"""
Speech-to-Text, Translation, Priority Coalescing Buffer, and Smart VAD Engines for SubFlow (v2).
Upgrades:
  - SmartSegmentBuffer: Finals NEVER get evicted by partials; partials coalesce in O(1)
  - Voice-band pre-emphasis + adaptive noise floor VAD (reliable pause detection over background music)
  - Smart Valley-Cut energy-minimum splitting (never slices through the middle of a spoken word)
  - Fast partial decoding (vad_filter=False, without_timestamps=True, duplicate-partial skip)
  - Logprob / compression-ratio anti-hallucination guard on Whisper outputs
  - Pooled keep-alive HTTP translation with 30s circuit-breaker failover across 3 free endpoints
"""

from __future__ import annotations

import collections
import io
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Deque, Optional, Tuple

import numpy as np
import requests
from requests.adapters import HTTPAdapter

from config import AppConfig


@dataclass
class SubtitleResult:
    original: str
    translated: str
    detected_lang: str = ""
    latency_s: float = 0.0
    speaker_role: str = ""      # "male_deep" | "male" | "female" | ""
    speaker_pitch_hz: float = 0.0


def estimate_speaker_role(pcm_bytes: bytes, sample_rate: int = 16000) -> Tuple[float, str]:
    """
    Fast vectorized FFT autocorrelation F0 pitch estimator (~2ms).
    Classifies voiced human speech into 'male_deep' (<122Hz), 'male' (122-168Hz),
    'female' (>168Hz), or '' if unvoiced/noisy.
    """
    if len(pcm_bytes) < 2048:
        return 0.0, ""
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) * (1.0 / 32768.0)
    frame_len = 512  # 32ms at 16kHz
    hop = 256        # 16ms
    if samples.size < frame_len * 2:
        return 0.0, ""

    n_frames = 1 + (samples.size - frame_len) // hop
    strides = (samples.strides[0] * hop, samples.strides[0])
    frames = np.lib.stride_tricks.as_strided(samples, shape=(n_frames, frame_len), strides=strides).copy()

    rms = np.sqrt(np.mean(frames * frames, axis=1))
    max_rms = float(np.max(rms))
    if max_rms < 0.008:
        return 0.0, ""

    # Reject unvoiced sibilants/fricatives & high-freq noise via Zero-Crossing Rate
    zcr = np.mean(np.abs(np.diff(np.signbit(frames), axis=1)), axis=1)
    voiced_mask = (rms >= max(0.007, max_rms * 0.30)) & (zcr < 0.24)
    voiced = frames[voiced_mask]
    if voiced.shape[0] < 3:
        return 0.0, ""

    voiced = voiced - np.mean(voiced, axis=1, keepdims=True)
    voiced *= np.hanning(frame_len)[None, :]

    spec = np.fft.rfft(voiced, n=1024, axis=1)
    acf = np.fft.irfft(spec * np.conj(spec), n=1024, axis=1)[:, :frame_len]
    nacf = acf / (acf[:, 0:1] + 1e-8)

    min_lag = max(1, int(sample_rate / 320.0))  # 320 Hz
    max_lag = min(frame_len - 1, int(sample_rate / 80.0))  # 80 Hz
    search = nacf[:, min_lag:max_lag]
    best_rel = np.argmax(search, axis=1)
    peaks = search[np.arange(search.shape[0]), best_rel]
    good_lags = (best_rel + min_lag)[peaks >= 0.42]
    if good_lags.size < 3:
        return 0.0, ""

    med_f0 = float(np.median(sample_rate / good_lags.astype(np.float32)))
    if med_f0 < 122.0:
        return med_f0, "male_deep"
    if med_f0 <= 168.0:
        return med_f0, "male"
    return med_f0, "female"


# Common Whisper / LLM silence hallucinations across EN, KO, JA, ZH, TH, VI
_HALLUCINATION_PATTERNS = [
    r"^\s*thank you(\s+for watching)?\.?!?\s*$",
    r"^\s*thanks for watching\.?!?\s*$",
    r"^\s*please subscribe\.?!?\s*$",
    r"^\s*subtitles by .*$",
    r"^\s*amara\.org.*$",
    # Korean drama / YouTube silence hallucinations
    r"^\s*mbc\s*뉴스.*$",
    r"^\s*kbs\s*뉴스.*$",
    r"^\s*sbs\s*뉴스.*$",
    r"^\s*시청해\s*주셔서\s*감사합니다.*$",
    r"^\s*구독과\s*좋아요.*$",
    r"^\s*자막\s*(제공|제작).*$",
    r"^\s*한글\s*자막.*$",
    r"^\s*영상\s*편집.*$",
    r"^\s*감사합니다\.?\s*$",
    # Japanese silence hallucinations
    r"^\s*ご視聴ありがとう.*$",
    r"^\s*チャンネル登録.*$",
    r"^\s*高評価.*$",
    r"^\s*字幕.*$",
    # Chinese silence hallucinations
    r"^\s*请不吝点赞.*$",
    r"^\s*感谢观看.*$",
    r"^\s*谢谢观看.*$",
    r"^\s*订阅.*频道.*$",
    r"^\s*中文字幕.*$",
    # Thai / Vietnamese silence hallucinations
    r"^\s*ขอบคุณที่รับชม.*$",
    r"^\s*ฝากกดติดตาม.*$",
    r"^\s*hãy đăng ký kênh.*$",
    r"^\s*cảm ơn các bạn đã theo dõi.*$",
    r"^\s*\.+\s*$",
    r"^\s*you\.?\s*$",
    r"^\s*bye\.?\s*$",
    r"^\s*\d{1,2}:\d{2}(\s*-\s*\d{1,2}:\d{2})?\s*$",
]
_HALLUCINATION_RE = [re.compile(p, re.IGNORECASE) for p in _HALLUCINATION_PATTERNS]


def _has_excessive_repetition(text: str) -> bool:
    """Detect Whisper repetition loops across both space-separated (EN/KO/FR) and CJK/TH scripts."""
    words = text.lower().split()
    if len(words) >= 8:
        unique_ratio = len(set(words)) / len(words)
        if unique_ratio < 0.28:
            return True
    # Character-level repetition guard for Chinese/Japanese/Thai/Korean ("あああああ", "하하하하하")
    compact = re.sub(r"\s+", "", text)
    if len(compact) >= 12:
        # Check if a short 1..8 char motif repeats 4+ times consecutively
        if re.search(r"(.{1,8})\1{3,}", compact):
            return True
    return False


def _is_hallucination(text: str) -> bool:
    t = text.strip()
    if len(t) < 2:
        return True
    for rx in _HALLUCINATION_RE:
        if rx.match(t):
            return True
    if _has_excessive_repetition(t):
        return True
    return False


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Ultra-Fast Resilient Translation with Connection Pool & Circuit Breaker
# ---------------------------------------------------------------------------

_HTTP_SESSION = requests.Session()
_ADAPTER = HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=0)
_HTTP_SESSION.mount("https://", _ADAPTER)
_HTTP_SESSION.mount("http://", _ADAPTER)
_HTTP_SESSION.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
)
_TRANSLATE_CACHE: collections.OrderedDict[tuple[str, str, str], str] = collections.OrderedDict()
_TRANSLATE_LOCK = threading.Lock()
_ENDPOINT_COOLDOWN: dict[str, float] = {"gtx": 0.0, "clients5": 0.0, "mymemory": 0.0}


def translate_google_free(text: str, target_lang: str = "vi", source_lang: str = "auto") -> str:
    """Fast, resilient free translator (~55-80ms on keep-alive) with LRU cache & circuit-breaker failover."""
    clean = " ".join(text.split())
    if not clean:
        return ""
    sl = "auto" if not source_lang or source_lang == "auto" else source_lang
    if sl == target_lang:
        return clean

    cache_key = (clean, sl, target_lang)
    with _TRANSLATE_LOCK:
        cached = _TRANSLATE_CACHE.get(cache_key)
        if cached is not None:
            _TRANSLATE_CACHE.move_to_end(cache_key)
            return cached

    now = time.monotonic()
    result = ""

    # 1) Primary: clients5.google.com (~170-270ms warm keep-alive, natural phrasing)
    if now >= _ENDPOINT_COOLDOWN["clients5"]:
        try:
            url = (
                "https://clients5.google.com/translate_a/t"
                f"?client=dict-chrome-ex&sl={urllib.parse.quote(sl)}"
                f"&tl={urllib.parse.quote(target_lang)}"
                f"&q={urllib.parse.quote(clean)}"
            )
            resp = _HTTP_SESSION.get(url, timeout=2.0)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list) and data:
                    first = data[0]
                    result = (first[0] if isinstance(first, list) else str(first)).strip()
            elif resp.status_code in (429, 503):
                _ENDPOINT_COOLDOWN["clients5"] = now + 30.0
        except Exception:
            _ENDPOINT_COOLDOWN["clients5"] = now + 10.0

    # 2) Fallback 1: translate.googleapis.com (gtx)
    if not result and now >= _ENDPOINT_COOLDOWN["gtx"]:
        try:
            url = (
                "https://translate.googleapis.com/translate_a/single"
                f"?client=gtx&sl={urllib.parse.quote(sl)}"
                f"&tl={urllib.parse.quote(target_lang)}&dt=t"
                f"&q={urllib.parse.quote(clean)}"
            )
            resp = _HTTP_SESSION.get(url, timeout=2.2)
            if resp.status_code == 200:
                data = resp.json()
                parts = [seg[0] for seg in data[0] if seg and seg[0]]
                result = "".join(parts).strip()
            elif resp.status_code in (429, 503):
                _ENDPOINT_COOLDOWN["gtx"] = now + 30.0
        except Exception:
            _ENDPOINT_COOLDOWN["gtx"] = now + 10.0

    # 3) Fallback 2: MyMemory free translation API
    if not result and now >= _ENDPOINT_COOLDOWN["mymemory"]:
        try:
            pair_sl = "en" if sl == "auto" else sl
            url = (
                "https://api.mymemory.translated.net/get"
                f"?q={urllib.parse.quote(clean)}&langpair={urllib.parse.quote(pair_sl)}|{urllib.parse.quote(target_lang)}"
            )
            resp = _HTTP_SESSION.get(url, timeout=3.0)
            if resp.status_code == 200:
                t = resp.json().get("responseData", {}).get("translatedText", "").strip()
                if t and "MYMEMORY WARNING" not in t.upper():
                    result = t
        except Exception:
            _ENDPOINT_COOLDOWN["mymemory"] = now + 15.0

    if result:
        with _TRANSLATE_LOCK:
            _TRANSLATE_CACHE[cache_key] = result
            if len(_TRANSLATE_CACHE) > 512:
                _TRANSLATE_CACHE.popitem(last=False)
        return result

    return clean


# ---------------------------------------------------------------------------
# Priority Coalescing Buffer (Finals NEVER dropped by Partials!)
# ---------------------------------------------------------------------------


class SmartSegmentBuffer:
    """
    Thread-safe buffer between VAD producer and STT/Translation consumers.
    - Finalized sentences (`is_final=True`) go into a dedicated FIFO deque (maxlen=5)
      and ALWAYS take priority over partials so no sentence is lost from transcript/TTS.
    - In-progress partials (`is_final=False`) overwrite a single coalescing slot so
      workers always render the newest live snapshot without backlog lag.
    """

    def __init__(self, max_finals: int = 5) -> None:
        self._cond = threading.Condition()
        self._finals: Deque[Tuple[int, bytes, bool]] = collections.deque(maxlen=max_finals)
        self._latest_partial: Optional[Tuple[int, bytes, bool]] = None

    def clear(self) -> None:
        with self._cond:
            self._finals.clear()
            self._latest_partial = None

    def put(self, seq_id: int, pcm_bytes: bytes, is_final: bool) -> None:
        with self._cond:
            if is_final:
                self._finals.append((seq_id, pcm_bytes, True))
                # Clear stale partial from the utterance that just finalized
                self._latest_partial = None
            else:
                self._latest_partial = (seq_id, pcm_bytes, False)
            self._cond.notify()

    def get(self, timeout: float = 0.15) -> Optional[Tuple[int, bytes, bool]]:
        with self._cond:
            if not self._finals and self._latest_partial is None:
                self._cond.wait(timeout=timeout)
            if self._finals:
                return self._finals.popleft()
            if self._latest_partial is not None:
                item = self._latest_partial
                self._latest_partial = None
                return item
            return None


# ---------------------------------------------------------------------------
# Voice Activity Segmenter with Voice-Band Filter, Adaptive Floor & Valley-Cut
# ---------------------------------------------------------------------------


class AudioSegmenter:
    """
    Collects 16kHz 16-bit mono PCM chunks and emits speech segments.
    Uses first-order pre-emphasis (voice-band boost, bass/music rumble rejection),
    optional adaptive background noise floor, and smart energy-valley splitting
    when cutting long continuous speech so words are NEVER sliced in half.
    """

    def __init__(
        self,
        sample_rate: int = 16000,
        silence_threshold: float = 0.010,
        silence_duration: float = 0.28,
        min_speech_duration: float = 0.35,
        max_speech_duration: float = 4.8,
        pre_roll_duration: float = 0.28,
        adaptive: bool = True,
    ) -> None:
        self.sample_rate = sample_rate
        self.bytes_per_sec = sample_rate * 2
        self.silence_threshold = silence_threshold
        self.silence_duration = silence_duration
        self.min_speech_bytes = int(min_speech_duration * self.bytes_per_sec)
        self.max_speech_bytes = int(max_speech_duration * self.bytes_per_sec)
        self.pre_roll_max_bytes = int(pre_roll_duration * self.bytes_per_sec)
        self.adaptive = adaptive

        self._pre_roll: collections.deque[bytes] = collections.deque()
        self._pre_roll_bytes = 0
        self._speech_buf = bytearray()
        self._in_speech = False
        self._silence_bytes = 0
        self._bytes_since_partial = 0
        self._noise_floor = silence_threshold * 0.45

    def update_params(
        self,
        silence_threshold: float,
        silence_duration: float,
        max_speech_duration: float,
        adaptive: bool = True,
    ) -> None:
        self.silence_threshold = silence_threshold
        self.silence_duration = silence_duration
        self.max_speech_bytes = int(max_speech_duration * self.bytes_per_sec)
        self.adaptive = adaptive

    def reset(self) -> None:
        self._pre_roll.clear()
        self._pre_roll_bytes = 0
        self._speech_buf.clear()
        self._in_speech = False
        self._silence_bytes = 0
        self._bytes_since_partial = 0

    def _voice_band_rms(self, pcm_chunk: bytes) -> float:
        samples = np.frombuffer(pcm_chunk, dtype=np.int16).astype(np.float32) * (1.0 / 32768.0)
        if samples.size < 2:
            return 0.0
        # High-pass pre-emphasis y[n] = x[n] - 0.95*x[n-1]: suppresses bass/music rumble (<250Hz)
        emphasized = samples[1:] - 0.95 * samples[:-1]
        return float(np.sqrt(np.mean(emphasized * emphasized)))

    def _is_voice(self, rms: float) -> bool:
        if not self.adaptive:
            return rms >= self.silence_threshold
        eff_thresh = max(self.silence_threshold, min(0.038, self._noise_floor * 2.35))
        if rms < eff_thresh:
            # Slowly adapt noise floor downward/upward during non-speech
            self._noise_floor = 0.94 * self._noise_floor + 0.06 * rms
            return False
        return True

    def _split_at_energy_valley(self, buf: bytes) -> Tuple[bytes, bytes]:
        """
        Find the quietest 25ms micro-pause inside the last 1.2s of `buf`
        so force-cutting continuous fast speech NEVER slices mid-syllable.
        Returns (head_segment, tail_carryover).
        """
        frame_bytes = int(0.025 * self.bytes_per_sec)  # 25ms = 800 bytes
        frame_bytes -= frame_bytes % 2
        search_window = min(len(buf) // 2, int(1.25 * self.bytes_per_sec))
        search_window -= search_window % 2

        if search_window < frame_bytes * 3:
            return buf, b""

        start_byte = len(buf) - search_window
        tail_samples = np.frombuffer(buf[start_byte:], dtype=np.int16).astype(np.float32)
        frame_samples = frame_bytes // 2
        n_frames = tail_samples.size // frame_samples
        if n_frames < 2:
            return buf, b""

        trimmed = tail_samples[: n_frames * frame_samples].reshape(n_frames, frame_samples)
        frame_energies = np.mean(trimmed * trimmed, axis=1)
        quietest_idx = int(np.argmin(frame_energies))

        # Split right at the middle of the quietest 25ms frame
        split_byte = start_byte + quietest_idx * frame_bytes + (frame_bytes // 2)
        split_byte -= split_byte % 2
        head = buf[:split_byte]
        carry = buf[split_byte:]
        return head, carry

    def flush(self) -> Optional[bytes]:
        """Flush any buffered speech on stop."""
        if self._in_speech and len(self._speech_buf) >= self.min_speech_bytes:
            seg = bytes(self._speech_buf)
            self.reset()
            return seg
        self.reset()
        return None

    def feed_streaming(self, pcm_chunk: bytes, partial_interval: float = 0.55) -> Optional[Tuple[bytes, bool]]:
        """
        Streaming VAD: emits (pcm_bytes, is_final).
        - Emits live partial snapshots every `partial_interval` seconds while speaking.
        - Emits final segment on silence pause or smart valley-cut at max duration.
        """
        if not pcm_chunk:
            return None

        rms = self._voice_band_rms(pcm_chunk)
        is_voice = self._is_voice(rms)

        if not self._in_speech:
            self._pre_roll.append(pcm_chunk)
            self._pre_roll_bytes += len(pcm_chunk)
            while self._pre_roll_bytes > self.pre_roll_max_bytes and len(self._pre_roll) > 1:
                removed = self._pre_roll.popleft()
                self._pre_roll_bytes -= len(removed)

            if is_voice:
                self._in_speech = True
                self._silence_bytes = 0
                self._bytes_since_partial = 0
                self._speech_buf.clear()
                for c in self._pre_roll:
                    self._speech_buf.extend(c)
                self._pre_roll.clear()
                self._pre_roll_bytes = 0
            return None

        self._speech_buf.extend(pcm_chunk)
        self._bytes_since_partial += len(pcm_chunk)
        if is_voice:
            self._silence_bytes = 0
        else:
            self._silence_bytes += len(pcm_chunk)

        silence_secs = self._silence_bytes / self.bytes_per_sec
        force_cut = len(self._speech_buf) >= self.max_speech_bytes
        if silence_secs >= self.silence_duration or force_cut:
            raw_buf = bytes(self._speech_buf)
            self._speech_buf.clear()
            self._silence_bytes = 0
            self._bytes_since_partial = 0

            if force_cut:
                segment, carryover = self._split_at_energy_valley(raw_buf)
                if carryover:
                    self._speech_buf.extend(carryover)
                    self._in_speech = True
                else:
                    self._in_speech = False
            else:
                segment = raw_buf
                self._in_speech = False

            if len(segment) >= self.min_speech_bytes:
                return (segment, True)
            return None

        partial_bytes = int(partial_interval * self.bytes_per_sec)
        # Allow first live word to appear as soon as 0.35s of speech is buffered (YouTube Live feel!)
        min_partial_bytes = int(min(0.35, max(0.28, partial_interval)) * self.bytes_per_sec)
        if self._bytes_since_partial >= partial_bytes and len(self._speech_buf) >= min_partial_bytes:
            self._bytes_since_partial = 0
            return (bytes(self._speech_buf), False)

        return None

    def feed(self, pcm_chunk: bytes) -> Optional[bytes]:
        """Final-only segmentation (used for cloud APIs so quota isn't spent on partials)."""
        res = self.feed_streaming(pcm_chunk, partial_interval=999.0)
        if res and res[1]:
            return res[0]
        return None


# ---------------------------------------------------------------------------
# Engine Implementations
# ---------------------------------------------------------------------------


class BaseSubtitleEngine:
    def process(self, pcm_bytes: bytes, cfg: AppConfig) -> Optional[SubtitleResult]:
        raise NotImplementedError


def _register_cuda_dlls() -> None:
    """Add pip-installed nvidia cuBLAS/cuDNN DLL folders to Windows DLL search path."""
    if os.name != "nt":
        return
    try:
        import site

        roots = list(site.getsitepackages()) + [site.getusersitepackages()]
        extra_paths = []
        for root in roots:
            nv = Path(root) / "nvidia"
            if not nv.exists():
                continue
            for sub in ("cublas", "cudnn", "cuda_runtime", "cuda_nvrtc"):
                bin_dir = nv / sub / "bin"
                if bin_dir.is_dir():
                    s = str(bin_dir)
                    extra_paths.append(s)
                    try:
                        os.add_dll_directory(s)
                    except Exception:
                        pass
        if extra_paths:
            cur = os.environ.get("PATH", "")
            if extra_paths[0] not in cur:
                os.environ["PATH"] = ";".join(extra_paths) + ";" + cur
    except Exception:
        pass


class LocalWhisperEngine(BaseSubtitleEngine):
    """Offline faster-whisper engine (GPU CUDA accelerated + ultra-fast keep-alive translation)."""

    def __init__(self, status_cb: Optional[Callable[[str], None]] = None) -> None:
        self._lock = threading.Lock()
        self._model = None
        self._loaded_key: tuple[str, str] = ("", "")
        self._status_cb = status_cb
        self.active_device = "cpu"
        self._prev_prompt = ""
        self._prompt_lang = ""
        self._auto_locked_lang = ""
        self._last_partial_key: tuple[str, str] = ("", "")
        self._last_partial_res: Optional[SubtitleResult] = None

    def reset_context(self) -> None:
        """Clear rolling prompt & auto-language lock when switching source language or target app."""
        self._prev_prompt = ""
        self._prompt_lang = ""
        self._auto_locked_lang = ""
        self._last_partial_key = ("", "")
        self._last_partial_res = None

    def _emit_status(self, msg: str) -> None:
        if self._status_cb:
            try:
                self._status_cb(msg)
            except Exception:
                pass

    def _resolve_model_name(self, model_size: str, source_lang: str, is_cpu: bool) -> str:
        """
        On CPU-only (weak/mid) PCs, use specialized English-only `.en` models when source_lang == 'en'
        — they are ~35% faster and more accurate than multilingual tiny/base/small on CPU.
        """
        if is_cpu and source_lang == "en" and model_size in ("tiny", "base", "small"):
            return f"{model_size}.en"
        return model_size

    def _ensure_model(self, model_size: str, pref_device: str, source_lang: str = "auto"):
        with self._lock:
            want_cpu = (pref_device == "cpu")
            eff_name = self._resolve_model_name(model_size, source_lang, is_cpu=want_cpu)
            key = (eff_name, pref_device)
            if self._model is not None and self._loaded_key == key:
                return self._model

            _register_cuda_dlls()

            import types as _types

            if "av" not in sys.modules:
                sys.modules["av"] = _types.ModuleType("av")

            from faster_whisper import WhisperModel

            self._emit_status(f"Đang tải model Whisper ({model_size})...")

            if pref_device in ("auto", "cuda"):
                try:
                    m = WhisperModel(model_size, device="cuda", compute_type="int8_float16")
                    dummy = np.zeros(3200, dtype=np.float32)
                    list(m.transcribe(dummy, beam_size=1, without_timestamps=True)[0])
                    self._model = m
                    self._loaded_key = (model_size, pref_device)
                    self.active_device = "cuda"
                    self._emit_status(f"Sẵn sàng — Whisper {model_size} (GPU CUDA siêu tốc)")
                    return self._model
                except Exception:
                    if pref_device == "cuda":
                        raise

            # CPU fallback (weak/mid-range PC): use specialized `.en` if English, and cap threads so video stays smooth
            cpu_model = self._resolve_model_name(model_size, source_lang, is_cpu=True)
            cpu_key = (cpu_model, pref_device)
            if self._model is not None and self._loaded_key == cpu_key:
                return self._model
            cpu_threads = max(2, min(4, (os.cpu_count() or 4) // 2))
            m = WhisperModel(cpu_model, device="cpu", compute_type="int8", cpu_threads=cpu_threads)
            self._model = m
            self._loaded_key = cpu_key
            self.active_device = "cpu"
            self._emit_status(f"Sẵn sàng — Whisper {cpu_model} (CPU Lite — tiết kiệm tài nguyên)")
            return self._model

    @staticmethod
    def _collect_valid_segments(segments) -> str:
        parts = []
        for s in segments:
            # Reject only very high-confidence non-speech / looping gibberish;
            # keep threshold gentle (-1.15) so soft Japanese/Korean anime & drama voices aren't dropped!
            no_speech = getattr(s, "no_speech_prob", 0.0) or 0.0
            logprob = getattr(s, "avg_logprob", 0.0) or 0.0
            comp = getattr(s, "compression_ratio", 1.0) or 1.0
            if no_speech > 0.82 and logprob < -1.15:
                continue
            if comp > 2.6:
                continue
            txt = s.text.strip()
            if txt:
                parts.append(txt)
        return " ".join(parts).strip()

    def transcribe_only(self, pcm_bytes: bytes, cfg: AppConfig, is_final: bool = True) -> Optional[SubtitleResult]:
        """
        Stage 1 (Instant STT — zero network wait!):
        Runs Whisper on GPU/CPU and returns original spoken text immediately so the overlay
        can display live words like YouTube Live while Stage 2 translates in parallel.
        """
        t0 = time.perf_counter()
        model = self._ensure_model(cfg.whisper_model, cfg.whisper_device, cfg.source_lang)
        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) * (1.0 / 32768.0)

        if cfg.source_lang != "auto":
            lang_arg = cfg.source_lang
            if self._prompt_lang and self._prompt_lang != lang_arg:
                self._prev_prompt = ""
                self._prompt_lang = lang_arg
        else:
            lang_arg = self._auto_locked_lang if (not is_final and self._auto_locked_lang) else None

        is_offline_only = cfg.engine == "offline"
        is_cjk_or_asian = (lang_arg or self._auto_locked_lang) in ("ko", "ja", "zh", "th")
        # On CPU-lite mode keep beam=1 for speed; on GPU CUDA use beam=3 for KO/JA/ZH/TH finals
        if self.active_device == "cpu" or cfg.perf_mode == "lite":
            beam = 1
        else:
            beam = (3 if is_cjk_or_asian else 2) if is_final else 1

        _LANG_SEED_PROMPTS = {
            "ja": "こんにちは。日本語の字幕です。",
            "ko": "안녕하세요. 한국어 자막입니다.",
            "zh": "你好，这是中文字幕。",
        }
        if self._prev_prompt and (not lang_arg or self._prompt_lang == lang_arg):
            prompt = self._prev_prompt
        else:
            prompt = _LANG_SEED_PROMPTS.get(lang_arg or "", None)

        # IMPORTANT: Do NOT use no_repeat_ngram_size or repetition_penalty on CJK/Japanese/Korean!
        # Hiragana/Kanji/Hangul share 2-byte UTF-8 prefixes (0xE3 0x81), so ngram bans corrupt Japanese characters.
        transcribe_kwargs = {
            "language": lang_arg,
            "beam_size": beam,
            "initial_prompt": prompt,
            "condition_on_previous_text": False,
            "without_timestamps": True,
            "temperature": (0.0, 0.2) if is_final else 0.0,
        }
        if not is_cjk_or_asian:
            transcribe_kwargs["repetition_penalty"] = 1.05
        if is_final:
            transcribe_kwargs["vad_filter"] = True
            transcribe_kwargs["vad_parameters"] = {
                "threshold": 0.32,
                "min_silence_duration_ms": 260 if is_cjk_or_asian else 220,
                "speech_pad_ms": 260 if is_cjk_or_asian else 200,
            }
        else:
            transcribe_kwargs["vad_filter"] = False

        if cfg.output_mode == "en" and is_offline_only:
            segments, info = model.transcribe(audio, task="translate", **transcribe_kwargs)
            text = self._collect_valid_segments(segments)
            if _is_hallucination(text):
                return None
            f0_hz, spk_role = estimate_speaker_role(pcm_bytes) if is_final else (0.0, "")
            if is_final:
                self._prev_prompt = (f"{self._prev_prompt} {text}").strip()[-160:]
            return SubtitleResult(
                original="",
                translated=text,
                detected_lang=info.language or "",
                latency_s=time.perf_counter() - t0,
                speaker_role=spk_role,
                speaker_pitch_hz=f0_hz,
            )

        segments, info = model.transcribe(audio, task="transcribe", **transcribe_kwargs)
        original = self._collect_valid_segments(segments)
        if _is_hallucination(original):
            return None

        detected = info.language or (lang_arg or "")
        lang_prob = getattr(info, "language_probability", 1.0) or 1.0
        if cfg.source_lang == "auto" and is_final and detected and lang_prob >= 0.70:
            if self._prompt_lang and self._prompt_lang != detected:
                self._prev_prompt = ""
            self._auto_locked_lang = detected
            self._prompt_lang = detected
        elif lang_arg:
            self._prompt_lang = lang_arg

        f0_hz, spk_role = estimate_speaker_role(pcm_bytes) if is_final else (0.0, "")
        if is_final:
            self._prev_prompt = (f"{self._prev_prompt} {original}").strip()[-160:]

        # Offline native Whisper->English if needed
        translated = original
        if is_offline_only:
            if cfg.output_mode in ("en", "bilingual_en") and detected != "en":
                segs_en, _ = model.transcribe(audio, task="translate", **transcribe_kwargs)
                translated = self._collect_valid_segments(segs_en) or original
            elif cfg.output_mode in ("vi", "bilingual_vi") and detected != "vi":
                translated = f"[Offline] {original}"

        return SubtitleResult(
            original=original,
            translated=translated,
            detected_lang=detected,
            latency_s=time.perf_counter() - t0,
            speaker_role=spk_role,
            speaker_pitch_hz=f0_hz,
        )

    def translate_result(self, stt_res: SubtitleResult, cfg: AppConfig, is_final: bool = True) -> SubtitleResult:
        """
        Stage 2 (Async Translation):
        Translates `stt_res.original` into Vietnamese/English without blocking the GPU STT loop.
        """
        t0 = time.perf_counter()
        if cfg.engine == "offline" or cfg.output_mode == "original":
            return stt_res

        original = stt_res.original
        detected = stt_res.detected_lang or ("" if cfg.source_lang == "auto" else cfg.source_lang)

        if not is_final:
            pkey = (original, cfg.output_mode)
            if pkey == self._last_partial_key and self._last_partial_res is not None:
                return SubtitleResult(
                    original=original,
                    translated=self._last_partial_res.translated,
                    detected_lang=detected,
                    latency_s=stt_res.latency_s,
                    speaker_role=stt_res.speaker_role,
                    speaker_pitch_hz=stt_res.speaker_pitch_hz,
                )

        if cfg.output_mode in ("en", "bilingual_en"):
            translated = original if detected == "en" else translate_google_free(original, target_lang="en", source_lang=detected or "auto")
        else:
            translated = original if detected == "vi" else translate_google_free(original, target_lang="vi", source_lang=detected or "auto")

        out = SubtitleResult(
            original=original,
            translated=translated,
            detected_lang=detected,
            latency_s=stt_res.latency_s + (time.perf_counter() - t0),
            speaker_role=stt_res.speaker_role,
            speaker_pitch_hz=stt_res.speaker_pitch_hz,
        )
        if not is_final:
            self._last_partial_key = (original, cfg.output_mode)
            self._last_partial_res = out
        else:
            self._last_partial_key = ("", "")
            self._last_partial_res = None
        return out

    def process(self, pcm_bytes: bytes, cfg: AppConfig, is_final: bool = True) -> Optional[SubtitleResult]:
        """Combined single-call helper (used by benchmarks and simple callers)."""
        stt_res = self.transcribe_only(pcm_bytes, cfg, is_final=is_final)
        if stt_res is None:
            return None
        return self.translate_result(stt_res, cfg, is_final=is_final)


class GeminiSubtitleEngine(BaseSubtitleEngine):
    """Online Gemini multimodal engine: transcribes & translates audio in a single accurate call."""

    def __init__(self) -> None:
        self._client = None
        self._client_key = ""
        self._working_model: Optional[str] = None
        self._prev_context: str = ""
        self._ctx_lock = threading.Lock()

    def _get_client(self, api_key: str):
        if not api_key:
            raise ValueError("Chưa nhập Gemini API Key! Nhấn nút 'Cài đặt API Key' để thêm.")
        if self._client is None or self._client_key != api_key:
            from google import genai

            self._client = genai.Client(api_key=api_key)
            self._client_key = api_key
            self._working_model = None
        return self._client

    def _call_model(self, client, model_name: str, wav_data: bytes, prompt: str):
        from google.genai import types

        plain_cfg = types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
            max_output_tokens=200,
        )
        # Non-lite Flash models may enable internal thinking by default (~10-25s latency);
        # disable thinking first if supported, falling back to plain_cfg if rejected.
        configs = [plain_cfg]
        if "lite" not in model_name.lower():
            fast_cfg = types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
                max_output_tokens=200,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            )
            configs = [fast_cfg, plain_cfg]

        last_exc = None
        for gcfg in configs:
            try:
                return client.models.generate_content(
                    model=model_name,
                    contents=[
                        types.Part.from_bytes(data=wav_data, mime_type="audio/wav"),
                        prompt,
                    ],
                    config=gcfg,
                )
            except Exception as exc:
                last_exc = exc
                msg = str(exc)
                if gcfg is not plain_cfg and ("400" in msg or "INVALID_ARGUMENT" in msg or "thinking" in msg.lower()):
                    continue
                raise
        raise last_exc  # type: ignore[misc]

    def process(self, pcm_bytes: bytes, cfg: AppConfig) -> Optional[SubtitleResult]:
        t0 = time.perf_counter()
        client = self._get_client(cfg.get_gemini_key())
        wav_data = pcm16_to_wav_bytes(pcm_bytes)

        target_desc = {
            "vi": "natural, fluent Vietnamese",
            "bilingual_vi": "natural, fluent Vietnamese",
            "en": "natural, fluent English",
            "bilingual_en": "natural, fluent English",
            "original": "the exact same original spoken language",
        }.get(cfg.output_mode, "natural, fluent Vietnamese")

        lang_hint = "" if cfg.source_lang == "auto" else f" The speaker is speaking {cfg.source_lang}."
        with self._ctx_lock:
            ctx = self._prev_context
        ctx_hint = f' Previous subtitle for context (do NOT repeat it): "{ctx}".' if ctx else ""

        prompt = (
            "You are a real-time video subtitle translator. Listen to this short audio clip."
            f"{lang_hint}{ctx_hint} "
            "If there is no clear human speech (only silence, noise, or music), "
            'return {"original":"","translated":"","lang":""}. '
            "Otherwise transcribe the exact spoken words in 'original' and translate smoothly into "
            f"{target_desc} in 'translated'. "
            'Return ONLY compact JSON: {"original":..., "translated":..., "lang":...}.'
        )

        candidates = []
        if self._working_model:
            candidates.append(self._working_model)
        for m in (cfg.gemini_model, "gemini-3.5-flash-lite", "gemini-3.5-flash"):
            if m and m not in candidates:
                candidates.append(m)

        resp = None
        last_err = None
        for model_name in candidates:
            try:
                resp = self._call_model(client, model_name, wav_data, prompt)
                self._working_model = model_name
                break
            except Exception as exc:
                last_err = exc
                msg = str(exc)
                if "404" in msg or "NOT_FOUND" in msg:
                    continue
                raise

        if resp is None:
            try:
                from updater import discover_best_gemini_model

                discovered = discover_best_gemini_model(cfg.get_gemini_key())
                if discovered and discovered not in candidates:
                    resp = self._call_model(client, discovered, wav_data, prompt)
                    self._working_model = discovered
                    cfg.gemini_model = discovered
            except Exception:
                pass

        if resp is None:
            raise last_err or RuntimeError("Không tìm thấy model Gemini khả dụng.")

        raw = (resp.text or "").strip()
        if not raw:
            return None
        data = json.loads(raw)
        original = str(data.get("original", "")).strip()
        translated = str(data.get("translated", "")).strip()
        lang = str(data.get("lang", "")).strip()

        if not original and not translated:
            return None
        if _is_hallucination(original or translated):
            return None

        with self._ctx_lock:
            self._prev_context = (original or translated)[-140:]

        f0_hz, spk_role = estimate_speaker_role(pcm_bytes)
        return SubtitleResult(
            original=original,
            translated=translated or original,
            detected_lang=lang,
            latency_s=time.perf_counter() - t0,
            speaker_role=spk_role,
            speaker_pitch_hz=f0_hz,
        )


class GroqSubtitleEngine(BaseSubtitleEngine):
    """Online Groq Whisper-Large-v3-Turbo (ultra-fast) + Llama/Google translation."""

    def __init__(self) -> None:
        self._client = None
        self._client_key = ""

    def _get_client(self, api_key: str):
        if not api_key:
            raise ValueError("Chưa nhập Groq API Key! Nhấn nút 'Cài đặt API Key' để thêm.")
        if self._client is None or self._client_key != api_key:
            from groq import Groq

            self._client = Groq(api_key=api_key)
            self._client_key = api_key
        return self._client

    def process(self, pcm_bytes: bytes, cfg: AppConfig) -> Optional[SubtitleResult]:
        t0 = time.perf_counter()
        client = self._get_client(cfg.get_groq_key())
        wav_data = pcm16_to_wav_bytes(pcm_bytes)

        kwargs = {
            "file": ("audio.wav", wav_data),
            "model": "whisper-large-v3-turbo",
            "response_format": "verbose_json",
            "temperature": 0.0,
        }
        if cfg.source_lang != "auto":
            kwargs["language"] = cfg.source_lang

        tr = client.audio.transcriptions.create(**kwargs)
        original = (getattr(tr, "text", "") or "").strip()
        detected = getattr(tr, "language", "") or ""
        if _is_hallucination(original):
            return None

        if cfg.output_mode == "original":
            translated = original
        elif cfg.output_mode in ("en", "bilingual_en"):
            translated = self._translate_llm(client, original, "English")
        else:
            translated = self._translate_llm(client, original, "Vietnamese")

        f0_hz, spk_role = estimate_speaker_role(pcm_bytes)
        return SubtitleResult(
            original=original,
            translated=translated,
            detected_lang=detected,
            latency_s=time.perf_counter() - t0,
            speaker_role=spk_role,
            speaker_pitch_hz=f0_hz,
        )

    def _translate_llm(self, client, text: str, target_language: str) -> str:
        try:
            chat = client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {
                        "role": "system",
                        "content": (
                            f"Translate the following video subtitle into natural, concise {target_language}. "
                            "Output ONLY the translation."
                        ),
                    },
                    {"role": "user", "content": text},
                ],
                temperature=0.1,
                max_tokens=200,
            )
            out = (chat.choices[0].message.content or "").strip()
            if out:
                return out
        except Exception:
            pass
        code = "en" if target_language == "English" else "vi"
        return translate_google_free(text, target_lang=code)


class OpenAISubtitleEngine(BaseSubtitleEngine):
    """Online OpenAI Whisper + GPT-4o-mini translation."""

    def __init__(self) -> None:
        self._client = None
        self._client_key = ""

    def _get_client(self, api_key: str):
        if not api_key:
            raise ValueError("Chưa nhập OpenAI API Key! Nhấn nút 'Cài đặt API Key' để thêm.")
        if self._client is None or self._client_key != api_key:
            from openai import OpenAI

            self._client = OpenAI(api_key=api_key)
            self._client_key = api_key
        return self._client

    def process(self, pcm_bytes: bytes, cfg: AppConfig) -> Optional[SubtitleResult]:
        t0 = time.perf_counter()
        client = self._get_client(cfg.get_openai_key())
        wav_data = pcm16_to_wav_bytes(pcm_bytes)

        buf = io.BytesIO(wav_data)
        buf.name = "audio.wav"
        kwargs = {"file": buf, "model": "whisper-1", "temperature": 0.0}
        if cfg.source_lang != "auto":
            kwargs["language"] = cfg.source_lang

        tr = client.audio.transcriptions.create(**kwargs)
        original = (getattr(tr, "text", "") or "").strip()
        if _is_hallucination(original):
            return None

        if cfg.output_mode == "original":
            translated = original
        else:
            target_lang = "English" if cfg.output_mode in ("en", "bilingual_en") else "Vietnamese"
            try:
                chat = client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                f"Translate this video subtitle into natural, concise {target_lang}. "
                                "Output ONLY the translation."
                            ),
                        },
                        {"role": "user", "content": original},
                    ],
                    temperature=0.1,
                    max_tokens=200,
                )
                translated = (chat.choices[0].message.content or "").strip() or original
            except Exception:
                code = "en" if target_lang == "English" else "vi"
                translated = translate_google_free(original, target_lang=code)

        f0_hz, spk_role = estimate_speaker_role(pcm_bytes)
        return SubtitleResult(
            original=original,
            translated=translated,
            latency_s=time.perf_counter() - t0,
            speaker_role=spk_role,
            speaker_pitch_hz=f0_hz,
        )
