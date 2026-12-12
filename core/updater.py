"""
Background Self-Updater for SubFlow.
Automatically keeps AI libraries (faster-whisper, ctranslate2, edge-tts, google-genai, groq, openai)
and the active low-latency Gemini model up-to-date without requiring manual intervention.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

from config import AppConfig, save_config

CORE_PACKAGES = [
    "faster-whisper",
    "ctranslate2",
    "edge-tts",
    "google-genai",
    "groq",
    "openai",
]

UPDATE_INTERVAL_SECONDS = 7 * 24 * 3600  # Auto-check once every 7 days


def discover_best_gemini_model(api_key: str) -> Optional[str]:
    """
    Query Google's live model catalog and return the newest low-latency flash-lite (preferred)
    or flash model suitable for real-time audio subtitles.
    """
    if not api_key:
        return None
    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        candidates: list[tuple[int, tuple[int, int], str]] = []
        for m in client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "")
            if not name.startswith("gemini-"):
                continue
            match = re.match(r"^gemini-(\d+)(?:\.(\d+))?-flash(-lite)?$", name)
            if not match:
                continue
            major = int(match.group(1))
            minor = int(match.group(2) or 0)
            is_lite = 1 if match.group(3) else 0
            # Prioritize flash-lite first for ~1s live subtitle response; within tier pick newest version
            candidates.append((is_lite, (major, minor), name))

        if not candidates:
            return None
        candidates.sort(reverse=True)
        return candidates[0][2]
    except Exception:
        return None


def upgrade_core_packages(progress_cb: Optional[Callable[[str], None]] = None) -> tuple[bool, str]:
    """Run pip upgrade for core AI libraries silently without blocking the UI."""

    def log(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    try:
        py_exe = sys.executable
        if py_exe.lower().endswith("pythonw.exe"):
            candidate = py_exe[:-11] + "python.exe"
            if os.path.exists(candidate):
                py_exe = candidate

        log("Đang kiểm tra & nâng cấp thư viện AI (Whisper, Edge-TTS, Gemini, Groq)...")
        proc = subprocess.run(
            [py_exe, "-m", "pip", "install", "--upgrade", "--quiet", *CORE_PACKAGES],
            capture_output=True,
            text=True,
            timeout=180,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
        )
        if proc.returncode == 0:
            return True, "Đã cập nhật lõi AI lên phiên bản mới nhất!"
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, f"Không thể cập nhật: {err[-1][:100] if err else 'Lỗi không xác định'}"
    except Exception as exc:
        return False, f"Lỗi cập nhật: {exc}"


def run_auto_update_if_due(
    cfg: AppConfig,
    status_cb: Optional[Callable[[str], None]] = None,
    force: bool = False,
) -> None:
    """Spawn a background daemon thread to check/update AI core & newest low-latency Gemini model."""
    now = time.time()
    if not force:
        if not cfg.auto_update_enabled:
            return
        if now - cfg.last_update_check < UPDATE_INTERVAL_SECONDS:
            return

    def _worker() -> None:
        notes = []
        gkey = cfg.get_gemini_key()
        if gkey:
            best = discover_best_gemini_model(gkey)
            if best and best != cfg.gemini_model:
                cfg.gemini_model = best
                notes.append(f"Gemini → {best}")

        ok, msg = upgrade_core_packages(progress_cb=status_cb if force else None)
        cfg.last_update_check = time.time()
        save_config(cfg)

        if status_cb:
            if ok:
                extra = f" ({', '.join(notes)})" if notes else ""
                status_cb(f"✅ {msg}{extra}")
            elif force:
                status_cb(f"⚠ {msg}")

    threading.Thread(target=_worker, daemon=True).start()
