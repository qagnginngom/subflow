"""
Game-Style Hot-Patch Auto-Updater & AI Core Maintainer for SubFlow.
  1. On every startup, silently checks GitHub (`qagnginngom/subflow` main branch) in ~0.2s.
  2. If any source file changed on GitHub, downloads the ~80KB archive, compares bytes,
     and atomically patches ONLY changed files while preserving `core/config.json` 100%.
  3. If `requirements.txt` changed, installs new packages silently in background.
  4. Notifies UI so the user can restart into the new version in 1 click!
  5. Every 7 days, also upgrades core AI libraries & discovers the newest fast Gemini model.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable, List, Optional

import requests

from config import APP_DIR, AppConfig, save_config

ROOT_DIR = APP_DIR.parent

CORE_PACKAGES = [
    "faster-whisper",
    "ctranslate2",
    "edge-tts",
    "google-genai",
    "groq",
    "openai",
]

UPDATE_INTERVAL_SECONDS = 7 * 24 * 3600  # AI pip package upgrade check every 7 days

# Files/prefixes that are strictly protected and NEVER overwritten by auto-patch
_PROTECTED_REL_PATHS = {
    "core/config.json",
    "config.json",
}

_ALLOWED_ROOT_FILES = {
    "Install_SubFlow.bat",
    "run_subflow.bat",
    "README.md",
    "requirements.txt",
    "LICENSE",
    ".gitignore",
}


def _find_python_exe() -> str:
    py_exe = sys.executable
    if py_exe.lower().endswith("pythonw.exe"):
        candidate = py_exe[:-11] + "python.exe"
        if os.path.exists(candidate):
            return candidate
    return py_exe


def _safe_atomic_write(dest: Path, data: bytes) -> bool:
    """Write `data` to `dest` only if content differs. Returns True if file was updated."""
    try:
        if dest.exists() and dest.read_bytes() == data:
            return False
    except Exception:
        pass
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".patch.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        return True
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        return False


def check_and_apply_github_patch(
    cfg: AppConfig,
    status_cb: Optional[Callable[[str], None]] = None,
    on_patched_cb: Optional[Callable[[str, str, List[str]], None]] = None,
    force: bool = False,
) -> None:
    """
    Game-style background hot-patcher:
    Checks latest commit on `cfg.github_repo` (main branch), downloads & applies changed files
    atomically without touching `core/config.json`, then invokes `on_patched_cb(short_sha, commit_msg, updated_files)`.
    """
    if not force and not cfg.auto_update_enabled:
        return
    repo = (cfg.github_repo or "qagnginngom/subflow").strip()
    if not repo or "/" not in repo:
        return

    def _worker() -> None:
        headers = {"User-Agent": "SubFlow-AutoPatcher/2.0", "Accept": "application/vnd.github+json"}
        try:
            if force and status_cb:
                status_cb("🔄 Đang kiểm tra bản cập nhật mới từ GitHub...")

            api_url = f"https://api.github.com/repos/{repo}/commits/main"
            resp = requests.get(api_url, headers=headers, timeout=6)
            if resp.status_code != 200:
                if force and status_cb:
                    status_cb(f"⚠ Không thể kiểm tra GitHub (HTTP {resp.status_code}).")
                return

            info = resp.json()
            remote_sha = str(info.get("sha", "")).strip()
            commit_msg = str((info.get("commit") or {}).get("message", "")).strip().splitlines()[0]
            if not remote_sha:
                return

            if not force and cfg.installed_commit == remote_sha:
                return

            if force and cfg.installed_commit == remote_sha:
                if status_cb:
                    status_cb(f"✅ Bạn đang dùng phiên bản mới nhất ({remote_sha[:7]}).")
                return

            # Download the tiny main branch archive (~80 KB)
            if status_cb:
                status_cb(f"⬇ Đang tải bản vá mới ({remote_sha[:7]})...")
            zip_url = f"https://github.com/{repo}/archive/refs/heads/main.zip"
            zresp = requests.get(zip_url, headers=headers, timeout=15)
            if zresp.status_code != 200:
                if force and status_cb:
                    status_cb("⚠ Lỗi tải gói cập nhật từ GitHub.")
                return

            updated_files: List[str] = []
            req_changed = False

            with zipfile.ZipFile(io.BytesIO(zresp.content)) as zf:
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    # Strip top-level "subflow-main/" prefix
                    parts = member.filename.split("/", 1)
                    if len(parts) < 2 or not parts[1]:
                        continue
                    rel = parts[1].replace("\\", "/")
                    rel_lower = rel.lower()

                    if rel_lower in _PROTECTED_REL_PATHS or "__pycache__" in rel_lower or rel_lower.endswith(".pyc"):
                        continue

                    # Allow updating files in core/ or whitelisted root files
                    is_core = rel.startswith("core/") and rel.count("/") == 1
                    is_root = rel in _ALLOWED_ROOT_FILES
                    if not (is_core or is_root):
                        continue

                    data = zf.read(member)
                    target_path = ROOT_DIR / rel
                    if _safe_atomic_write(target_path, data):
                        updated_files.append(rel)
                        if rel == "requirements.txt":
                            req_changed = True

            # Install any newly added requirements silently
            if req_changed and (ROOT_DIR / "requirements.txt").exists():
                if status_cb:
                    status_cb("📦 Đang cài đặt thêm thư viện mới của bản cập nhật...")
                try:
                    subprocess.run(
                        [_find_python_exe(), "-m", "pip", "install", "--quiet", "-r", str(ROOT_DIR / "requirements.txt")],
                        capture_output=True,
                        timeout=120,
                        creationflags=0x08000000 if sys.platform == "win32" else 0,
                    )
                except Exception:
                    pass

            cfg.installed_commit = remote_sha
            save_config(cfg)

            if updated_files:
                if status_cb:
                    status_cb(f"✨ Đã cập nhật {len(updated_files)} tệp lên bản {remote_sha[:7]} — Nhấn Khởi động lại để áp dụng!")
                if on_patched_cb:
                    on_patched_cb(remote_sha[:7], commit_msg, updated_files)
            elif force and status_cb:
                status_cb(f"✅ Tất cả các tệp đã ở phiên bản mới nhất ({remote_sha[:7]}).")
        except Exception as exc:
            if force and status_cb:
                status_cb(f"⚠ Lỗi kiểm tra cập nhật: {str(exc)[:80]}")

    threading.Thread(target=_worker, daemon=True, name="subflow_hotpatch").start()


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
        py_exe = _find_python_exe()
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
