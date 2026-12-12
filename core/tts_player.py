"""
Live Natural-Sentence & Multi-Character Movie Voiceover (TTS) Engine for SubFlow (v4).
Upgrades:
  - Multi-Character Movie Mode (`auto-movie-vi`, `auto-fast-vi`, `auto-movie-en`):
    automatically switches voices between Female, Male, and Deep Male characters based on live F0 vocal pitch!
  - Dialogue Turn-Taking Flush: if Character A (Male) speaks and Character B (Female) replies immediately,
    flushes Character A's sentence right away in Male voice before starting Character B's sentence in Female voice!
  - Sentence Coalescing + Whole-Sentence Re-Translation for natural Vietnamese grammar
  - Pitch-Preserving Speed & Natural Male/Female Vocal Shaping via ffmpeg (`aresample`/`asetrate`/`atempo`, ~55ms)
  - Pipelined Dual-Thread Synthesis & Playback (0ms gap) + 2.4s Edge-to-Google Circuit-Breaker Failover
"""

from __future__ import annotations

import asyncio
import ctypes
import difflib
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from typing import Callable, List, Optional

import requests
from requests.adapters import HTTPAdapter

winmm = ctypes.windll.winmm
winmm.mciSendStringW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
winmm.mciSendStringW.restype = ctypes.c_uint

_TTS_SESSION = requests.Session()
_TTS_ADAPTER = HTTPAdapter(pool_connections=2, pool_maxsize=4, max_retries=0)
_TTS_SESSION.mount("https://", _TTS_ADAPTER)
_TTS_SESSION.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
)


TTS_VOICE_OPTIONS = [
    ("auto-movie-vi", "🎭 Đa giọng Xem Phim — Tiếng Việt (Tự đổi Nam / Nữ)"),
    ("auto-fast-vi", "⚡ Đa giọng Siêu Tốc — Tiếng Việt (Google Nam / Nữ ~0.3s)"),
    ("gtts-vi", "⚡ Google Dịch — Tiếng Việt (1 giọng ổn định)"),
    ("vi-VN-HoaiMyNeural", "🎙 Giọng AI Nữ — Hoài My (Thuyết minh tự nhiên)"),
    ("vi-VN-NamMinhNeural", "🎙 Giọng AI Nam — Nam Minh (Trầm ấm)"),
    ("auto-movie-en", "🎭 Đa giọng Xem Phim — Tiếng Anh (Tự đổi Nam / Nữ)"),
    ("gtts-en", "⚡ Google Dịch — Tiếng Anh (Siêu nhanh)"),
    ("en-US-AriaNeural", "🎙 Giọng AI Tiếng Anh — Aria"),
]

TTS_RATE_OPTIONS = [
    ("+0%", "1.0x (Tự nhiên)"),
    ("+15%", "1.15x (Thuyết minh mượt — Khuyên dùng)"),
    ("+25%", "1.25x (Nhanh)"),
    ("+40%", "1.40x (Rất nhanh)"),
]


def _mci(cmd: str) -> str:
    buf = ctypes.create_unicode_buffer(256)
    winmm.mciSendStringW(cmd, buf, 255, None)
    return buf.value


def _rate_to_tempo(rate: str) -> float:
    """Convert '+15%' to float tempo multiplier (1.15) for pitch-preserving ffmpeg atempo."""
    m = re.match(r"^([+-]?\d+)%$", rate.strip())
    if not m:
        return 1.0
    pct = int(m.group(1))
    return max(0.75, min(1.6, 1.0 + pct / 100.0))


def _broad_gender(role: str) -> str:
    if role in ("male", "male_deep"):
        return "M"
    if role == "female":
        return "F"
    return ""


_NO_SPACE_LANGS = {"ja", "zh", "th"}
_KO_SENTENCE_END_RE = re.compile(
    r"(습니다|ㅂ니다|세요|예요|에요|거예요|거에요|군요|네요|잖아|거든요|할게요|할래요|거야|어요|아요|해요|다|요|까|죠)$"
)
_JA_SENTENCE_END_RE = re.compile(r"(ます|です|ました|でした|ない|ません|でしょう|だよ|だね|よね|かな|か)$")
_TH_SENTENCE_END_RE = re.compile(r"(ครับ|ค่ะ|คะ|นะครับ|นะคะ|จ้า|จ๊ะ|เลย|แล้ว)$")


def _ends_sentence(text: str, lang: str = "") -> bool:
    t = text.strip()
    if not t:
        return False
    if t[-1] in ".!?。？！":
        return True
    if lang == "ko" or (not lang and re.search(r"[\uac00-\ud7a3]", t[-1])):
        return bool(_KO_SENTENCE_END_RE.search(t))
    if lang == "ja" or (not lang and re.search(r"[\u3040-\u30ff]", t[-1])):
        return bool(_JA_SENTENCE_END_RE.search(t))
    if lang == "th" or (not lang and re.search(r"[\u0e00-\u0e7f]", t[-1])):
        return bool(_TH_SENTENCE_END_RE.search(t))
    return False


def _merge_with_dedup(existing: str, incoming: str, lang: str = "") -> str:
    """Join two adjacent speech fragments cleanly for both space-separated and CJK/Thai scripts."""
    a = existing.strip()
    b = incoming.strip()
    if not a:
        return b
    if not b:
        return a

    # Character-level overlap dedup & no-space join for Japanese, Chinese, Thai
    if lang in _NO_SPACE_LANGS:
        max_ov = min(4, len(a), len(b))
        for k in range(max_ov, 0, -1):
            if a[-k:] == b[:k]:
                return a + b[k:]
        return a + b

    a_words = a.split()
    b_words = b.split()
    max_ov = min(3, len(a_words), len(b_words))
    overlap = 0
    for k in range(max_ov, 0, -1):
        tail = [re.sub(r"[^\w]", "", w.lower()) for w in a_words[-k:]]
        head = [re.sub(r"[^\w]", "", w.lower()) for w in b_words[:k]]
        if tail == head and any(tail):
            overlap = k
            break

    if overlap > 0:
        b_rest = " ".join(b_words[overlap:]).strip()
        return f"{a} {b_rest}".strip() if b_rest else a

    # If Korean previous clause ended with a verb ending without '.', insert '. ' so translator keeps sentence boundary
    if lang == "ko" and a[-1] not in ".!?," and _KO_SENTENCE_END_RE.search(a):
        return f"{a}. {b}"

    return f"{a} {b}"


def _clean_for_speech(text: str) -> str:
    """Normalize text for smooth, natural narration."""
    t = text.strip()
    t = re.sub(r"\[[^\]]*\]", " ", t)
    t = re.sub(r"\([^)]*\)", " ", t)
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"\.{2,}", ".", t)
    t = re.sub(r"\s*[-–—]+\s*", ", ", t)
    t = re.sub(r"\b(\w+)(\s+\1\b)+", r"\1", t, flags=re.IGNORECASE)
    t = " ".join(t.split()).strip(" ,;:-")
    return t


def _split_tts_chunks(text: str, max_len: int = 185) -> List[str]:
    """Split long text cleanly on clause/word boundaries so Google TTS never truncates at 200 chars."""
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return [clean] if clean else []

    chunks: List[str] = []
    remaining = clean
    while len(remaining) > max_len:
        window = remaining[:max_len]
        split_at = -1
        for sep in (". ", "! ", "? ", "; ", ", ", " - "):
            idx = window.rfind(sep)
            if idx >= max_len // 3:
                split_at = idx + len(sep) - 1
                break
        if split_at < 0:
            split_at = window.rfind(" ")
        if split_at <= 0:
            split_at = max_len
        part = remaining[:split_at].strip()
        if part:
            chunks.append(part)
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


class LiveVoiceoverPlayer:
    """
    Sentence-Coalescing, Multi-Character Pipelined TTS Narrator:
      1. Separates dialogue turns when Male <-> Female character changes
      2. Coalesces fragments of the same speaker into complete grammatical sentences
      3. Re-translates merged multi-fragment sentences as one coherent unit
      4. Renders distinct Male / Deep Male / Female voices via Neural TTS or fast ffmpeg pitch/formant shaping
    """

    def __init__(self, translator_fn: Optional[Callable[[str, str, str], str]] = None) -> None:
        self._translator_fn = translator_fn
        # Queue item: (text, voice_spec, rate, speaker_role)
        self._text_queue: queue.Queue[tuple[str, str, str, str]] = queue.Queue(maxsize=3)
        self._audio_queue: queue.Queue[str] = queue.Queue(maxsize=2)
        self._stop_event = threading.Event()
        self._skip_current = threading.Event()
        self._synth_thread: Optional[threading.Thread] = None
        self._play_thread: Optional[threading.Thread] = None
        self._flush_timer: Optional[threading.Timer] = None
        self._agg_lock = threading.Lock()

        # Sentence aggregation state
        self._buf_orig: str = ""
        self._buf_trans: str = ""
        self._buf_count: int = 0
        self._buf_src_lang: str = "auto"
        self._buf_tgt_lang: str = "vi"
        self._buf_voice: str = "auto-movie-vi"
        self._buf_rate: str = "+15%"
        self._buf_role: str = ""
        self._last_confirmed_role: str = "female"

        self._enabled = False
        self._volume = 90  # 0..100
        self._last_spoken = ""
        self._temp_dir = tempfile.gettempdir()
        self._edge_cooldown_until = 0.0
        self._ffmpeg_exe: Optional[str] = None

    def _get_ffmpeg(self) -> Optional[str]:
        if self._ffmpeg_exe is None:
            try:
                import imageio_ffmpeg

                self._ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                self._ffmpeg_exe = ""
        return self._ffmpeg_exe or None

    def start(self) -> None:
        if self._synth_thread and self._synth_thread.is_alive():
            return
        self._stop_event.clear()
        self._synth_thread = threading.Thread(target=self._synth_worker, daemon=True)
        self._play_thread = threading.Thread(target=self._play_worker, daemon=True)
        self._synth_thread.start()
        self._play_thread.start()

    def stop(self) -> None:
        self._enabled = False
        self._skip_current.set()
        self.clear_queue()
        self._stop_event.set()
        if self._synth_thread and self._synth_thread.is_alive():
            self._synth_thread.join(timeout=1.2)
        if self._play_thread and self._play_thread.is_alive():
            self._play_thread.join(timeout=1.2)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if not enabled:
            self._skip_current.set()
            self.clear_queue()

    def set_volume(self, volume_pct: int) -> None:
        self._volume = max(0, min(100, int(volume_pct)))

    def clear_queue(self) -> None:
        with self._agg_lock:
            if self._flush_timer:
                self._flush_timer.cancel()
                self._flush_timer = None
            self._buf_orig = ""
            self._buf_trans = ""
            self._buf_count = 0
            self._buf_role = ""

        while not self._text_queue.empty():
            try:
                self._text_queue.get_nowait()
            except queue.Empty:
                break
        while not self._audio_queue.empty():
            try:
                mp3_path = self._audio_queue.get_nowait()
                if os.path.exists(mp3_path):
                    os.remove(mp3_path)
            except Exception:
                break

    def feed_fragment(
        self,
        original: str,
        translated: str,
        source_lang: str = "auto",
        target_lang: str = "vi",
        voice: str = "auto-movie-vi",
        rate: str = "+15%",
        speaker_role: str = "",
    ) -> None:
        """
        Feed a finalized subtitle fragment with detected speaker_role ('male_deep' | 'male' | 'female' | '').
        - Automatically flushes previous speaker's line immediately if Male <-> Female dialogue turn changes!
        - Otherwise accumulates fragments until a complete sentence is formed.
        """
        if not self._enabled:
            return
        t_clean = _clean_for_speech(translated)
        o_clean = _clean_for_speech(original)
        if not t_clean or t_clean.startswith("⚠"):
            return

        eff_role = speaker_role or self._last_confirmed_role
        if speaker_role:
            self._last_confirmed_role = speaker_role

        turn_flush: Optional[tuple[str, str, int, str, str, str, str, str]] = None
        to_speak: Optional[tuple[str, str, int, str, str, str, str, str]] = None

        with self._agg_lock:
            if self._flush_timer:
                self._flush_timer.cancel()
                self._flush_timer = None

            # Dialogue Turn-Switch Check: if buffer holds Character A (e.g. Male) and Character B (Female) speaks,
            # flush Character A immediately so two characters' lines NEVER get merged into one voice!
            if (
                self._buf_trans
                and self._buf_role
                and speaker_role
                and _broad_gender(self._buf_role) != _broad_gender(speaker_role)
            ):
                turn_flush = (
                    self._buf_orig,
                    self._buf_trans,
                    self._buf_count,
                    self._buf_src_lang,
                    self._buf_tgt_lang,
                    self._buf_voice,
                    self._buf_rate,
                    self._buf_role,
                )
                self._buf_orig = ""
                self._buf_trans = ""
                self._buf_count = 0
                self._buf_role = ""

            self._buf_orig = _merge_with_dedup(self._buf_orig, o_clean, lang=source_lang) if o_clean else self._buf_orig
            self._buf_trans = _merge_with_dedup(self._buf_trans, t_clean, lang=target_lang)
            self._buf_count += 1
            self._buf_src_lang = source_lang
            self._buf_tgt_lang = target_lang
            self._buf_voice = voice
            self._buf_rate = rate
            if not self._buf_role or speaker_role == "male_deep":
                self._buf_role = eff_role

            # Effective length works for both space-separated (VI/EN/FR) and CJK/Thai scripts
            word_count = len(self._buf_trans.split()) if target_lang not in _NO_SPACE_LANGS else max(1, len(self._buf_trans) // 3)
            has_end = _ends_sentence(self._buf_orig, source_lang) or _ends_sentence(self._buf_trans, target_lang)
            is_complete = (has_end and word_count >= 4) or (word_count >= 18)

            if is_complete:
                to_speak = (
                    self._buf_orig,
                    self._buf_trans,
                    self._buf_count,
                    self._buf_src_lang,
                    self._buf_tgt_lang,
                    self._buf_voice,
                    self._buf_rate,
                    self._buf_role,
                )
                self._buf_orig = ""
                self._buf_trans = ""
                self._buf_count = 0
                self._buf_role = ""
            else:
                self._flush_timer = threading.Timer(1.35, self._flush_buffered_sentence)
                self._flush_timer.daemon = True
                self._flush_timer.start()

        if turn_flush:
            self._dispatch_complete_sentence(*turn_flush)
        if to_speak:
            self._dispatch_complete_sentence(*to_speak)

    def _flush_buffered_sentence(self) -> None:
        to_speak = None
        with self._agg_lock:
            self._flush_timer = None
            if self._buf_trans.strip():
                to_speak = (
                    self._buf_orig,
                    self._buf_trans,
                    self._buf_count,
                    self._buf_src_lang,
                    self._buf_tgt_lang,
                    self._buf_voice,
                    self._buf_rate,
                    self._buf_role or self._last_confirmed_role,
                )
            self._buf_orig = ""
            self._buf_trans = ""
            self._buf_count = 0
            self._buf_role = ""

        if to_speak and self._enabled:
            self._dispatch_complete_sentence(*to_speak)

    def _dispatch_complete_sentence(
        self,
        orig: str,
        trans: str,
        frag_count: int,
        src_lang: str,
        tgt_lang: str,
        voice: str,
        rate: str,
        role: str,
    ) -> None:
        final_text = trans
        if frag_count >= 2 and orig and self._translator_fn and tgt_lang != "original" and src_lang != tgt_lang:
            try:
                retrans = self._translator_fn(orig, tgt_lang, src_lang)
                if retrans and len(retrans.strip()) >= 3:
                    final_text = _clean_for_speech(retrans)
            except Exception:
                pass

        self.speak(final_text, voice=voice, rate=rate, speaker_role=role)

    def speak(self, text: str, voice: str = "auto-movie-vi", rate: str = "+15%", speaker_role: str = "") -> None:
        if not self._enabled:
            return
        clean = _clean_for_speech(text)
        if len(clean) < 2:
            return

        if self._last_spoken and difflib.SequenceMatcher(None, self._last_spoken.lower(), clean.lower()).ratio() > 0.90:
            return
        self._last_spoken = clean

        if self._text_queue.full():
            try:
                self._text_queue.get_nowait()
            except queue.Empty:
                pass
        try:
            self._text_queue.put_nowait((clean, voice, rate, speaker_role))
        except queue.Full:
            pass

    def _apply_vocal_profile(self, mp3_path: str, tempo: float, pitch_factor: float = 1.0) -> None:
        """
        Apply pitch-preserving tempo AND optional natural male/deep-male vocal pitch shift
        via ffmpeg (`aresample`/`asetrate`/`atempo`, ~55-75ms) without chipmunk or slow-down artifacts.
        """
        need_pitch = abs(pitch_factor - 1.0) >= 0.02
        need_tempo = abs(tempo - 1.0) >= 0.03
        if not need_pitch and not need_tempo:
            return
        ff = self._get_ffmpeg()
        if not ff:
            return

        if need_pitch:
            # Compensate tempo by 1/pitch_factor so lowering pitch keeps exact target speaking speed
            adj_tempo = max(0.55, min(1.98, tempo / pitch_factor))
            af_chain = f"aresample=24000,asetrate=24000*{pitch_factor:.3f},aresample=24000,atempo={adj_tempo:.3f}"
        else:
            af_chain = f"atempo={max(0.55, min(1.98, tempo)):.3f}"

        tmp_out = mp3_path + ".profile.mp3"
        try:
            subprocess.run(
                [ff, "-y", "-i", mp3_path, "-filter:a", af_chain, "-q:a", "4", tmp_out],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
                check=True,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            if os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 200:
                os.replace(tmp_out, mp3_path)
        except Exception:
            try:
                if os.path.exists(tmp_out):
                    os.remove(tmp_out)
            except Exception:
                pass

    def _synth_gtts(
        self,
        text: str,
        tl: str,
        rate: str,
        out_path: str,
        pitch_factor: float = 1.0,
    ) -> tuple[bool, int]:
        chunks = _split_tts_chunks(text, max_len=185)
        try:
            mp3_parts: List[bytes] = []
            for ch in chunks:
                url = (
                    "https://translate.google.com/translate_tts"
                    f"?ie=UTF-8&client=tw-ob&tl={urllib.parse.quote(tl)}"
                    f"&q={urllib.parse.quote(ch)}"
                )
                resp = _TTS_SESSION.get(url, timeout=2.5)
                if resp.status_code == 200 and len(resp.content) > 150:
                    mp3_parts.append(resp.content)
                else:
                    mp3_parts.clear()
                    break
            if mp3_parts:
                with open(out_path, "wb") as f:
                    for part in mp3_parts:
                        f.write(part)
                self._apply_vocal_profile(out_path, tempo=_rate_to_tempo(rate), pitch_factor=pitch_factor)
                return True, 1000
        except Exception:
            pass
        return False, 1000

    @staticmethod
    def _gtts_pitch_for_role(role: str) -> float:
        """Map detected character role to natural vocal pitch multiplier on Google TTS."""
        if role == "male_deep":
            return 0.81  # Deep mature male baritone
        if role == "male":
            return 0.85  # Natural warm male voice
        return 1.00      # Natural clear female voice

    def _synthesize_to_file(
        self,
        text: str,
        voice: str,
        rate: str,
        out_path: str,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        speaker_role: str = "",
    ) -> tuple[bool, int]:
        """
        Synthesize `text` to `out_path` using either single voice or dynamic multi-character movie voice.
        """
        role = speaker_role or "female"

        # 1) Fast Multi-Character Google TTS Mode (~0.32s guaranteed, distinct Male/Deep-Male/Female voices)
        if voice == "auto-fast-vi":
            return self._synth_gtts(text, "vi", rate, out_path, pitch_factor=self._gtts_pitch_for_role(role))

        # 2) Neural Multi-Character Movie Mode (tries NamMinh/HoaiMy or Guy/Aria first, fast-falls back to shaped gtts)
        edge_pitch = "+0Hz"
        if voice in ("auto-movie-vi", "auto-movie-en"):
            is_vi = voice.endswith("-vi")
            fallback_tl = "vi" if is_vi else "en"
            if role == "male_deep":
                neural_voice = "vi-VN-NamMinhNeural" if is_vi else "en-US-GuyNeural"
                edge_pitch = "-5Hz"
            elif role == "male":
                neural_voice = "vi-VN-NamMinhNeural" if is_vi else "en-US-GuyNeural"
            else:
                neural_voice = "vi-VN-HoaiMyNeural" if is_vi else "en-US-AriaNeural"

            if time.monotonic() >= self._edge_cooldown_until:
                try:
                    import edge_tts

                    async def _gen_movie():
                        comm = edge_tts.Communicate(text, voice=neural_voice, rate=rate, pitch=edge_pitch)
                        await asyncio.wait_for(comm.save(out_path), timeout=2.4)

                    if loop is not None:
                        loop.run_until_complete(_gen_movie())
                    else:
                        asyncio.run(_gen_movie())
                    if os.path.exists(out_path) and os.path.getsize(out_path) > 100:
                        return True, 1000
                except Exception:
                    self._edge_cooldown_until = time.monotonic() + 60.0
                    try:
                        if os.path.exists(out_path):
                            os.remove(out_path)
                    except Exception:
                        pass

            return self._synth_gtts(text, fallback_tl, rate, out_path, pitch_factor=self._gtts_pitch_for_role(role))

        # 3) Single-voice Google TTS
        if voice.startswith("gtts-"):
            tl = voice.split("-", 1)[1]
            ok, spd = self._synth_gtts(text, tl, rate, out_path, pitch_factor=1.0)
            if ok:
                return True, spd
            voice = "vi-VN-HoaiMyNeural" if tl == "vi" else "en-US-AriaNeural"

        # 4) Single-voice Edge Neural TTS (with circuit-breaker fallback)
        fallback_tl = "vi" if voice.lower().startswith("vi-") else "en"
        fallback_pitch = 0.85 if "namminh" in voice.lower() or "guy" in voice.lower() else 1.0

        if time.monotonic() >= self._edge_cooldown_until:
            try:
                import edge_tts

                async def _gen():
                    comm = edge_tts.Communicate(text, voice=voice, rate=rate)
                    await asyncio.wait_for(comm.save(out_path), timeout=2.4)

                if loop is not None:
                    loop.run_until_complete(_gen())
                else:
                    asyncio.run(_gen())
                if os.path.exists(out_path) and os.path.getsize(out_path) > 100:
                    return True, 1000
            except Exception:
                self._edge_cooldown_until = time.monotonic() + 60.0
                try:
                    if os.path.exists(out_path):
                        os.remove(out_path)
                except Exception:
                    pass

        return self._synth_gtts(text, fallback_tl, rate, out_path, pitch_factor=fallback_pitch)

    def _play_mp3(self, mp3_path: str) -> None:
        alias = f"sf_{uuid.uuid4().hex[:8]}"
        self._skip_current.clear()
        try:
            _mci(f'open "{mp3_path}" type mpegvideo alias {alias}')
            mci_vol = max(0, min(1000, self._volume * 10))
            _mci(f"setaudio {alias} volume to {mci_vol}")
            _mci(f"play {alias}")
            while not self._stop_event.is_set() and not self._skip_current.is_set():
                status = _mci(f"status {alias} mode").lower()
                if status != "playing":
                    break
                time.sleep(0.035)
        finally:
            try:
                _mci(f"stop {alias}")
                _mci(f"close {alias}")
            except Exception:
                pass

    def _synth_worker(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            while not self._stop_event.is_set():
                try:
                    text, voice, rate, role = self._text_queue.get(timeout=0.15)
                except queue.Empty:
                    continue

                if not self._enabled or self._stop_event.is_set():
                    continue

                mp3_path = os.path.join(self._temp_dir, f"subflow_tts_{uuid.uuid4().hex[:8]}.mp3")
                ok, _ = self._synthesize_to_file(text, voice, rate, mp3_path, loop=loop, speaker_role=role)
                if not ok or not self._enabled or self._stop_event.is_set():
                    try:
                        if os.path.exists(mp3_path):
                            os.remove(mp3_path)
                    except Exception:
                        pass
                    continue

                if self._audio_queue.full():
                    try:
                        old_path = self._audio_queue.get_nowait()
                        if os.path.exists(old_path):
                            os.remove(old_path)
                    except Exception:
                        pass
                try:
                    self._audio_queue.put_nowait(mp3_path)
                except queue.Full:
                    try:
                        os.remove(mp3_path)
                    except Exception:
                        pass
        finally:
            try:
                loop.close()
            except Exception:
                pass

    def _play_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                mp3_path = self._audio_queue.get(timeout=0.15)
            except queue.Empty:
                continue

            try:
                if self._enabled and not self._stop_event.is_set() and os.path.exists(mp3_path):
                    self._play_mp3(mp3_path)
            finally:
                try:
                    if os.path.exists(mp3_path):
                        os.remove(mp3_path)
                except Exception:
                    pass
