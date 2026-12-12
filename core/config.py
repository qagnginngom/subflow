"""Thread-safe atomic configuration persistence for SubFlow."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
_CONFIG_LOCK = threading.RLock()


@dataclass
class AppConfig:
    # Engine: "hybrid" | "offline" | "gemini" | "groq" | "openai"
    engine: str = "hybrid"
    # Subtitle output mode: "vi" | "bilingual_vi" | "en" | "bilingual_en" | "original"
    output_mode: str = "bilingual_vi"
    # Source language: "auto" or ISO-639-1 code ("en", "ja", "ko", "zh", ...)
    source_lang: str = "auto"
    # Local faster-whisper model: "tiny" | "base" | "small" | "medium" | "large-v3-turbo"
    whisper_model: str = "small"
    # Local compute device: "auto" | "cuda" | "cpu"
    whisper_device: str = "auto"
    # Audio segmentation sensitivity
    silence_threshold: float = 0.010
    silence_duration: float = 0.28
    max_segment_seconds: float = 4.8
    partial_interval: float = 0.32
    adaptive_vad: bool = True
    # Performance mode: "auto" (GPU=Turbo YouTube-Live, CPU=Smart Lite) | "turbo" | "lite"
    perf_mode: str = "auto"
    # API keys (optional; also falls back to environment variables)
    gemini_api_key: str = ""
    groq_api_key: str = ""
    openai_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    # Overlay styling & interaction
    font_size: int = 20
    bg_opacity: float = 0.84
    overlay_width: int = 860
    overlay_x: int = -1
    overlay_y: int = -1
    overlay_click_through: bool = False
    hotkeys_enabled: bool = True
    # Voiceover (TTS)
    tts_enabled: bool = False
    tts_voice: str = "auto-movie-vi"
    tts_rate: str = "+15%"
    tts_volume: int = 90
    # Automatic background AI core & GitHub hot-patch updates
    auto_update_enabled: bool = True
    last_update_check: float = 0.0
    github_repo: str = "qagnginngom/subflow"
    installed_commit: str = ""

    def get_gemini_key(self) -> str:
        return self.gemini_api_key.strip() or os.environ.get("GEMINI_API_KEY", "").strip()

    def get_groq_key(self) -> str:
        return self.groq_api_key.strip() or os.environ.get("GROQ_API_KEY", "").strip()

    def get_openai_key(self) -> str:
        return self.openai_api_key.strip() or os.environ.get("OPENAI_API_KEY", "").strip()


def load_config() -> AppConfig:
    with _CONFIG_LOCK:
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                valid_fields = {f for f in AppConfig.__dataclass_fields__}
                filtered = {k: v for k, v in data.items() if k in valid_fields}
                return AppConfig(**filtered)
            except Exception:
                pass
        return AppConfig()


def save_config(cfg: AppConfig) -> None:
    """Atomically write config.json via temp file + os.replace under lock."""
    with _CONFIG_LOCK:
        tmp_path = CONFIG_PATH.with_suffix(".json.tmp")
        try:
            payload = json.dumps(asdict(cfg), indent=2, ensure_ascii=False)
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, CONFIG_PATH)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass
