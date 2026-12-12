"""
SubFlow v2 — Production-Grade Live Per-App Subtitle, Translation & Voiceover App for Windows.
Key Features:
  - Per-Application WASAPI Process-Tree Audio Loopback (with auto-reconnect if target app restarts)
  - Instant hot-swapping between running applications without stopping
  - SmartSegmentBuffer + Valley-Cut VAD + Voice-Band Pre-Emphasis (zero lost sentences, zero mid-word cuts)
  - GPU CUDA Streaming Whisper + Pooled Failover Translation + Gemini / Groq / OpenAI Online modes
  - Pipelined Neural/Google Voiceover (TTS) with native MCI speed & volume control
  - Win32 Click-Through Overlay + System-wide Global Hotkeys (Alt+S, Alt+L, Alt+R)
  - Standard .SRT video subtitle export & .TXT transcript export
  - Built-in Self-Benchmark & Background 7-Day Auto-Updater
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import datetime
import os
import queue
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import List, Optional

from audio_capture import AudioAppInfo, ProcessAudioCapturer, list_audio_apps
from benchmark import TEST_SENTENCE_EN, run_self_benchmark
from config import AppConfig, load_config, save_config
from engines import (
    AudioSegmenter,
    GeminiSubtitleEngine,
    GroqSubtitleEngine,
    LocalWhisperEngine,
    OpenAISubtitleEngine,
    SmartSegmentBuffer,
    SubtitleResult,
    translate_google_free,
)
from overlay import SubtitleOverlay
from tts_player import LiveVoiceoverPlayer, TTS_RATE_OPTIONS, TTS_VOICE_OPTIONS
from updater import check_and_apply_github_patch, run_auto_update_if_due


ENGINE_OPTIONS = [
    ("hybrid", "⚡ Hybrid: Whisper GPU/CPU + Dịch Online (Miễn phí, không cần Key)"),
    ("offline", "🔒 Offline 100%: Whisper Local (Gốc / Tiếng Anh)"),
    ("gemini", "✨ Online Gemini AI (Dịch Tiếng Việt tự nhiên — cần Key)"),
    ("groq", "🚀 Online Groq Whisper-v3-Turbo (Siêu tốc — cần Key)"),
    ("openai", "🤖 Online OpenAI Whisper + GPT-4o-mini (cần Key)"),
]

OUTPUT_MODE_OPTIONS = [
    ("bilingual_vi", "Song ngữ (Tiếng gốc + Tiếng Việt)"),
    ("vi", "Chỉ Tiếng Việt"),
    ("bilingual_en", "Song ngữ (Tiếng gốc + Tiếng Anh)"),
    ("en", "Chỉ Tiếng Anh"),
    ("original", "Chỉ Ngôn ngữ gốc"),
]

SOURCE_LANG_OPTIONS = [
    ("auto", "Tự nhận diện (Auto)"),
    ("en", "Tiếng Anh (English)"),
    ("ja", "Tiếng Nhật (Japanese)"),
    ("ko", "Tiếng Hàn (Korean)"),
    ("zh", "Tiếng Trung (Chinese)"),
    ("fr", "Tiếng Pháp (French)"),
    ("de", "Tiếng Đức (German)"),
    ("es", "Tiếng Tây Ban Nha (Spanish)"),
    ("ru", "Tiếng Nga (Russian)"),
    ("th", "Tiếng Thái (Thai)"),
    ("vi", "Tiếng Việt (Vietnamese)"),
]

WHISPER_MODEL_OPTIONS = [
    ("tiny", "tiny (Siêu nhẹ, nhanh nhất — hợp máy yếu)"),
    ("base", "base (Nhẹ, rất nhanh — hợp máy trung bình)"),
    ("small", "small (Chuẩn & nhanh trên GPU — Khuyên dùng)"),
    ("medium", "medium (Rất chuẩn, nặng hơn)"),
    ("large-v3-turbo", "large-v3-turbo (Chuẩn nhất, tốn VRAM/RAM)"),
]

PERF_MODE_OPTIONS = [
    ("auto", "⚡ Tự động (GPU = YouTube Live siêu tốc | CPU = Tiết kiệm máy yếu)"),
    ("turbo", "🚀 YouTube Live Turbo (Chữ nhảy liên tục 0.3s — cho máy có GPU)"),
    ("lite", "🪶 Máy yếu / Tiết kiệm CPU (Giãn nhịp để không giật video)"),
]

MAX_UI_LOG_BLOCKS = 250


@dataclass
class SrtEntry:
    index: int
    start_s: float
    end_s: float
    original: str
    translated: str


def _format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(ms_total, 3600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


class GlobalHotkeyListener:
    """System-wide Win32 hotkey listener (Alt+S: Overlay, Alt+L: Click-through, Alt+R: Start/Stop)."""

    MOD_ALT = 0x0001
    MOD_NOREPEAT = 0x4000
    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012

    def __init__(self, callbacks: dict[int, callable]) -> None:
        self.callbacks = callbacks
        self._thread: Optional[threading.Thread] = None
        self._tid: int = 0
        self._running = False

    def start(self) -> None:
        if os.name != "nt" or self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._tid = kernel32.GetCurrentThreadId()

        # 1: Alt+S (0x53), 2: Alt+L (0x4C), 3: Alt+R (0x52)
        bindings = [(1, 0x53), (2, 0x4C), (3, 0x52)]
        registered = []
        for hk_id, vk in bindings:
            if user32.RegisterHotKey(None, hk_id, self.MOD_ALT | self.MOD_NOREPEAT, vk):
                registered.append(hk_id)

        msg = wintypes.MSG()
        try:
            while self._running:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0 or msg.message == self.WM_QUIT:
                    break
                if msg.message == self.WM_HOTKEY:
                    cb = self.callbacks.get(int(msg.wParam))
                    if cb:
                        try:
                            cb()
                        except Exception:
                            pass
        finally:
            for hk_id in registered:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass


class SubFlowApp:
    def __init__(self) -> None:
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SubFlow.LiveSubtitle.App")
        except Exception:
            pass

        self.cfg: AppConfig = load_config()
        self.root = tk.Tk()
        self.root.title("SubFlow — Phụ đề & Thuyết minh AI trực tiếp theo từng ứng dụng")
        self.root.geometry("790x700")
        self.root.minsize(700, 610)
        self.root.configure(bg="#0F172A")

        ico_path = Path(__file__).resolve().parent / "subflow.ico"
        if ico_path.exists():
            try:
                self.root.iconbitmap(str(ico_path))
            except Exception:
                pass

        self._setup_styles()

        # Runtime state
        self.apps: List[AudioAppInfo] = []
        self.capturer: Optional[ProcessAudioCapturer] = None
        self._active_app_name: str = ""
        self.worker_threads: List[threading.Thread] = []
        self.segment_buffer = SmartSegmentBuffer(max_finals=5)
        self._trans_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="subflow_trans")
        self._stt_ema_s: float = 0.35
        self._seq_counter = 0
        self._last_displayed_seq = -1
        self._seq_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.is_running = False
        self._session_start_mono = time.monotonic()
        self._last_sub_end_s = 0.0
        self.transcript_lines: List[str] = []
        self.srt_entries: List[SrtEntry] = []
        self._ui_log_count = 0

        # Engines (lazy initialized)
        self.local_engine = LocalWhisperEngine(status_cb=self._schedule_status)
        self.gemini_engine = GeminiSubtitleEngine()
        self.groq_engine = GroqSubtitleEngine()
        self.openai_engine = OpenAISubtitleEngine()

        self.tts_player = LiveVoiceoverPlayer(translator_fn=translate_google_free)
        self.tts_player.set_volume(self.cfg.tts_volume)
        self.tts_player.set_enabled(self.cfg.tts_enabled)
        self.tts_player.start()

        # Overlay window
        self.overlay = SubtitleOverlay(
            self.root,
            self.cfg,
            on_geometry_change=self._on_overlay_geometry,
            on_click_through_change=self._on_overlay_click_through_changed,
        )

        self._build_ui()
        self.refresh_apps()

        # Global hotkeys: Alt+S (toggle overlay), Alt+L (toggle click-through), Alt+R (start/stop)
        self.hotkeys = GlobalHotkeyListener(
            {
                1: lambda: self.root.after(0, self._toggle_overlay),
                2: lambda: self.root.after(0, self._toggle_click_through),
                3: lambda: self.root.after(0, self.toggle_capture),
            }
        )
        if self.cfg.hotkeys_enabled:
            self.hotkeys.start()

        # Game-style hot-patch check on every launch (~0.2s in background) + 7-day AI core upgrade
        self.root.after(
            1500,
            lambda: check_and_apply_github_patch(
                self.cfg,
                status_cb=self._schedule_status,
                on_patched_cb=self._on_patch_applied,
                force=False,
            ),
        )
        self.root.after(5000, lambda: run_auto_update_if_due(self.cfg, status_cb=self._schedule_status, force=False))

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _setup_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        bg = "#0F172A"
        card = "#1E293B"
        fg = "#F8FAFC"
        muted = "#94A3B8"
        accent = "#3B82F6"

        style.configure("TFrame", background=bg)
        style.configure("Card.TFrame", background=card)
        style.configure("TLabel", background=bg, foreground=fg, font=("Segoe UI", 10))
        style.configure("Card.TLabel", background=card, foreground=fg, font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background=card, foreground=muted, font=("Segoe UI", 9))
        style.configure("Title.TLabel", background=bg, foreground=fg, font=("Segoe UI", 15, "bold"))
        style.configure("Subtitle.TLabel", background=bg, foreground=muted, font=("Segoe UI", 9))

        style.configure(
            "TCombobox",
            fieldbackground="#0F172A",
            background="#334155",
            foreground=fg,
            arrowcolor=fg,
            padding=5,
        )
        style.map("TCombobox", fieldbackground=[("readonly", "#0F172A")], foreground=[("readonly", fg)])

        style.configure(
            "Accent.TButton",
            background=accent,
            foreground="#FFFFFF",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 8),
            borderwidth=0,
        )
        style.map("Accent.TButton", background=[("active", "#2563EB")])

        style.configure(
            "Stop.TButton",
            background="#EF4444",
            foreground="#FFFFFF",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 8),
            borderwidth=0,
        )
        style.map("Stop.TButton", background=[("active", "#DC2626")])

        style.configure(
            "Secondary.TButton",
            background="#334155",
            foreground=fg,
            font=("Segoe UI", 9),
            padding=(10, 6),
            borderwidth=0,
        )
        style.map("Secondary.TButton", background=[("active", "#475569")])

        style.configure("TProgressbar", troughcolor="#0F172A", background="#22C55E", thickness=8)
        style.configure("Card.TCheckbutton", background=card, foreground=fg, font=("Segoe UI", 9, "bold"))
        style.map("Card.TCheckbutton", background=[("active", card)])

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, padding=14)
        container.pack(fill="both", expand=True)

        # Header
        hdr = ttk.Frame(container)
        hdr.pack(fill="x", pady=(0, 10))
        hdr_top = ttk.Frame(hdr)
        hdr_top.pack(fill="x")
        ttk.Label(hdr_top, text="SubFlow — Phụ đề & Thuyết minh AI trực tiếp", style="Title.TLabel").pack(side="left")
        ttk.Button(hdr_top, text="📥 Cài đặt App", style="Secondary.TButton", command=self._open_installer).pack(side="right")
        ttk.Label(
            hdr,
            text="Tách âm thanh riêng từng ứng dụng • Đổi app tức thì • Phím tắt: Alt+R (Chạy/Dừng) | Alt+S (Ẩn/Hiện) | Alt+L (Xuyên chuột)",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 0))

        # Hidden-by-default hot-patch banner (shown automatically when a new GitHub patch is downloaded!)
        self.update_banner = tk.Frame(container, bg="#064E3B", padx=12, pady=7)
        self.update_banner_lbl = tk.Label(
            self.update_banner,
            text="",
            bg="#064E3B",
            fg="#ECFDF5",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.update_banner_lbl.pack(side="left", fill="x", expand=True)
        ttk.Button(
            self.update_banner,
            text="🔄 Khởi động lại ngay",
            style="Accent.TButton",
            command=self._restart_app,
        ).pack(side="right", padx=(8, 0))
        self._header_frame = hdr

        # --- Card 1: Target Application ---
        app_card = ttk.Frame(container, style="Card.TFrame", padding=11)
        app_card.pack(fill="x", pady=(0, 9))

        row1 = ttk.Frame(app_card, style="Card.TFrame")
        row1.pack(fill="x")
        ttk.Label(row1, text="1. Chọn ứng dụng cần nghe (đổi trực tiếp ngay cả khi đang chạy):", style="Card.TLabel", font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(row1, text="🔄 Làm mới", style="Secondary.TButton", command=self.refresh_apps).pack(side="right")

        self.app_var = tk.StringVar()
        self.app_combo = ttk.Combobox(app_card, textvariable=self.app_var, state="readonly", font=("Segoe UI", 10))
        self.app_combo.pack(fill="x", pady=(7, 5))
        self.app_combo.bind("<<ComboboxSelected>>", self._on_target_app_changed)

        meter_row = ttk.Frame(app_card, style="Card.TFrame")
        meter_row.pack(fill="x")
        ttk.Label(meter_row, text="Tín hiệu âm thanh:", style="Muted.TLabel").pack(side="left", padx=(0, 8))
        self.level_bar = ttk.Progressbar(meter_row, mode="determinate", maximum=100)
        self.level_bar.pack(side="left", fill="x", expand=True)

        # --- Card 2: Engine, Language & Voiceover ---
        cfg_card = ttk.Frame(container, style="Card.TFrame", padding=11)
        cfg_card.pack(fill="x", pady=(0, 9))

        ttk.Label(cfg_card, text="2. Động cơ AI, Ngôn ngữ & Thuyết minh:", style="Card.TLabel", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(0, 6))

        grid = ttk.Frame(cfg_card, style="Card.TFrame")
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        grid.columnconfigure(3, weight=1)

        ttk.Label(grid, text="Động cơ AI:", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
        self.engine_var = tk.StringVar(value=self._label_for(ENGINE_OPTIONS, self.cfg.engine))
        self.engine_combo = ttk.Combobox(
            grid,
            textvariable=self.engine_var,
            values=[x[1] for x in ENGINE_OPTIONS],
            state="readonly",
        )
        self.engine_combo.grid(row=0, column=1, columnspan=3, sticky="ew", pady=3)
        self.engine_combo.bind("<<ComboboxSelected>>", self._on_settings_changed)

        ttk.Label(grid, text="Hiển thị phụ đề:", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
        self.output_var = tk.StringVar(value=self._label_for(OUTPUT_MODE_OPTIONS, self.cfg.output_mode))
        self.output_combo = ttk.Combobox(
            grid,
            textvariable=self.output_var,
            values=[x[1] for x in OUTPUT_MODE_OPTIONS],
            state="readonly",
        )
        self.output_combo.grid(row=1, column=1, sticky="ew", padx=(0, 12), pady=3)
        self.output_combo.bind("<<ComboboxSelected>>", self._on_settings_changed)

        ttk.Label(grid, text="Ngôn ngữ gốc:", style="Card.TLabel").grid(row=1, column=2, sticky="w", padx=(0, 8), pady=3)
        self.src_lang_var = tk.StringVar(value=self._label_for(SOURCE_LANG_OPTIONS, self.cfg.source_lang))
        self.src_lang_combo = ttk.Combobox(
            grid,
            textvariable=self.src_lang_var,
            values=[x[1] for x in SOURCE_LANG_OPTIONS],
            state="readonly",
        )
        self.src_lang_combo.grid(row=1, column=3, sticky="ew", pady=3)
        self.src_lang_combo.bind("<<ComboboxSelected>>", self._on_settings_changed)

        ttk.Label(grid, text="Model Whisper:", style="Card.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=3)
        self.whisper_var = tk.StringVar(value=self._label_for(WHISPER_MODEL_OPTIONS, self.cfg.whisper_model))
        self.whisper_combo = ttk.Combobox(
            grid,
            textvariable=self.whisper_var,
            values=[x[1] for x in WHISPER_MODEL_OPTIONS],
            state="readonly",
        )
        self.whisper_combo.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(0, 12), pady=3)
        self.whisper_combo.bind("<<ComboboxSelected>>", self._on_settings_changed)

        ttk.Button(grid, text="🔑 Cài đặt API Key", style="Secondary.TButton", command=self._open_api_dialog).grid(
            row=2, column=3, sticky="ew", pady=3
        )

        # Voiceover (TTS) row
        tts_row = ttk.Frame(cfg_card, style="Card.TFrame")
        tts_row.pack(fill="x", pady=(7, 0))

        self.tts_enabled_var = tk.BooleanVar(value=self.cfg.tts_enabled)
        ttk.Checkbutton(
            tts_row,
            text="🔊 Thuyết minh",
            variable=self.tts_enabled_var,
            style="Card.TCheckbutton",
            command=self._on_settings_changed,
        ).pack(side="left", padx=(0, 8))

        self.tts_voice_var = tk.StringVar(value=self._label_for(TTS_VOICE_OPTIONS, self.cfg.tts_voice))
        self.tts_voice_combo = ttk.Combobox(
            tts_row,
            textvariable=self.tts_voice_var,
            values=[x[1] for x in TTS_VOICE_OPTIONS],
            state="readonly",
            width=28,
        )
        self.tts_voice_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.tts_voice_combo.bind("<<ComboboxSelected>>", self._on_settings_changed)

        self.tts_rate_var = tk.StringVar(value=self._label_for(TTS_RATE_OPTIONS, self.cfg.tts_rate))
        self.tts_rate_combo = ttk.Combobox(
            tts_row,
            textvariable=self.tts_rate_var,
            values=[x[1] for x in TTS_RATE_OPTIONS],
            state="readonly",
            width=18,
        )
        self.tts_rate_combo.pack(side="left", padx=(0, 8))
        self.tts_rate_combo.bind("<<ComboboxSelected>>", self._on_settings_changed)

        ttk.Label(tts_row, text="Âm lượng:", style="Muted.TLabel").pack(side="left")
        self.tts_vol_var = tk.IntVar(value=self.cfg.tts_volume)
        tk.Scale(
            tts_row,
            from_=15,
            to=100,
            orient="horizontal",
            variable=self.tts_vol_var,
            showvalue=False,
            bg="#1E293B",
            fg="#F8FAFC",
            highlightthickness=0,
            troughcolor="#0F172A",
            length=75,
            command=lambda _v: self._on_tts_volume_changed(),
        ).pack(side="left", padx=(4, 0))

        # --- Card 3: Overlay Controls & Action Buttons ---
        ctrl_card = ttk.Frame(container, style="Card.TFrame", padding=11)
        ctrl_card.pack(fill="x", pady=(0, 9))

        btn_row = ttk.Frame(ctrl_card, style="Card.TFrame")
        btn_row.pack(fill="x")

        self.start_btn = ttk.Button(btn_row, text="▶ Bắt đầu tạo phụ đề", style="Accent.TButton", command=self.toggle_capture)
        self.start_btn.pack(side="left", padx=(0, 6))

        self.overlay_btn = ttk.Button(btn_row, text="👁 Ẩn/Hiện", style="Secondary.TButton", command=self._toggle_overlay)
        self.overlay_btn.pack(side="left", padx=(0, 6))

        ttk.Button(btn_row, text="🧪 Kiểm tra & Tối ưu", style="Secondary.TButton", command=self._open_benchmark_dialog).pack(side="left", padx=(0, 6))
        ttk.Button(btn_row, text="⚙ Tinh chỉnh", style="Secondary.TButton", command=self._open_tuning_dialog).pack(side="left", padx=(0, 6))

        ttk.Button(btn_row, text="💾 Xuất .SRT / .TXT", style="Secondary.TButton", command=self._export_transcript).pack(side="right")

        style_row = ttk.Frame(ctrl_card, style="Card.TFrame")
        style_row.pack(fill="x", pady=(9, 0))

        ttk.Label(style_row, text="Cỡ chữ:", style="Muted.TLabel").pack(side="left")
        self.font_var = tk.IntVar(value=self.cfg.font_size)
        tk.Scale(
            style_row,
            from_=14,
            to=36,
            orient="horizontal",
            variable=self.font_var,
            bg="#1E293B",
            fg="#F8FAFC",
            highlightthickness=0,
            troughcolor="#0F172A",
            length=120,
            command=lambda _v: self._on_overlay_style_changed(),
        ).pack(side="left", padx=(4, 14))

        ttk.Label(style_row, text="Độ mờ nền:", style="Muted.TLabel").pack(side="left")
        self.alpha_var = tk.DoubleVar(value=self.cfg.bg_opacity)
        tk.Scale(
            style_row,
            from_=0.30,
            to=1.0,
            resolution=0.05,
            orient="horizontal",
            variable=self.alpha_var,
            bg="#1E293B",
            fg="#F8FAFC",
            highlightthickness=0,
            troughcolor="#0F172A",
            length=120,
            command=lambda _v: self._on_overlay_style_changed(),
        ).pack(side="left", padx=(4, 16))

        self.click_through_var = tk.BooleanVar(value=self.cfg.overlay_click_through)
        ttk.Checkbutton(
            style_row,
            text="🖱 Khóa xuyên chuột (Alt+L)",
            variable=self.click_through_var,
            style="Card.TCheckbutton",
            command=lambda: self.overlay.set_click_through(bool(self.click_through_var.get())),
        ).pack(side="left", pady=(10, 0))

        # --- Card 4: Live Transcript History ---
        log_card = ttk.Frame(container, style="Card.TFrame", padding=10)
        log_card.pack(fill="both", expand=True)

        log_hdr = ttk.Frame(log_card, style="Card.TFrame")
        log_hdr.pack(fill="x", pady=(0, 5))
        ttk.Label(log_hdr, text="Lịch sử phụ đề trực tiếp:", style="Card.TLabel", font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(log_hdr, text="📋 Sao chép", style="Secondary.TButton", command=self._copy_log).pack(side="right", padx=(6, 0))
        ttk.Button(log_hdr, text="Xóa", style="Secondary.TButton", command=self._clear_log).pack(side="right")

        self.log_text = tk.Text(
            log_card,
            bg="#0B1120",
            fg="#E2E8F0",
            font=("Segoe UI", 10),
            wrap="word",
            relief="flat",
            padx=10,
            pady=8,
            state="disabled",
        )
        self.log_text.pack(fill="both", expand=True)
        self.log_text.tag_configure("orig", foreground="#94A3B8")
        self.log_text.tag_configure("trans", foreground="#F8FAFC", font=("Segoe UI", 10, "bold"))
        self.log_text.tag_configure("meta", foreground="#64748B", font=("Segoe UI", 8))

        # Status bar
        self.status_var = tk.StringVar(value="Sẵn sàng. Chọn ứng dụng rồi nhấn Bắt đầu (hoặc Alt+R).")
        ttk.Label(container, textvariable=self.status_var, style="Subtitle.TLabel").pack(anchor="w", pady=(7, 0))

    @staticmethod
    def _label_for(options: list[tuple[str, str]], key: str) -> str:
        for k, label in options:
            if k == key:
                return label
        return options[0][1]

    @staticmethod
    def _key_for(options: list[tuple[str, str]], label: str) -> str:
        for k, lbl in options:
            if lbl == label:
                return k
        return options[0][0]

    def _on_settings_changed(self, _event=None) -> None:
        prev_lang = self.cfg.source_lang
        self.cfg.engine = self._key_for(ENGINE_OPTIONS, self.engine_var.get())
        self.cfg.output_mode = self._key_for(OUTPUT_MODE_OPTIONS, self.output_var.get())
        self.cfg.source_lang = self._key_for(SOURCE_LANG_OPTIONS, self.src_lang_var.get())
        self.cfg.whisper_model = self._key_for(WHISPER_MODEL_OPTIONS, self.whisper_var.get())
        self.cfg.tts_enabled = bool(self.tts_enabled_var.get())
        self.cfg.tts_voice = self._key_for(TTS_VOICE_OPTIONS, self.tts_voice_var.get())
        self.cfg.tts_rate = self._key_for(TTS_RATE_OPTIONS, self.tts_rate_var.get())
        self.tts_player.set_enabled(self.cfg.tts_enabled)
        # Clear Whisper rolling prompt when source language changes so English text never poisons Korean/Japanese/Chinese!
        if self.cfg.source_lang != prev_lang:
            self.local_engine.reset_context()
            self.tts_player.clear_queue()
        save_config(self.cfg)

    def _on_tts_volume_changed(self) -> None:
        self.cfg.tts_volume = int(self.tts_vol_var.get())
        self.tts_player.set_volume(self.cfg.tts_volume)
        save_config(self.cfg)

    def _on_overlay_style_changed(self) -> None:
        self.cfg.font_size = int(self.font_var.get())
        self.cfg.bg_opacity = float(self.alpha_var.get())
        self.overlay.apply_style(self.cfg.font_size, self.cfg.bg_opacity)
        save_config(self.cfg)

    def _on_overlay_geometry(self, x: int, y: int, w: int) -> None:
        self.cfg.overlay_x = x
        self.cfg.overlay_y = y
        self.cfg.overlay_width = w
        save_config(self.cfg)

    def _on_overlay_click_through_changed(self, enabled: bool) -> None:
        self.cfg.overlay_click_through = enabled
        self.click_through_var.set(enabled)
        save_config(self.cfg)

    def _toggle_overlay(self) -> None:
        self.overlay.toggle()

    def _toggle_click_through(self) -> None:
        self.overlay.set_click_through(not self.overlay.click_through)

    def _open_installer(self) -> None:
        import subprocess
        import sys

        inst = Path(__file__).resolve().parent / "installer.py"
        if not inst.exists():
            messagebox.showerror("Không tìm thấy", "Không tìm thấy file installer.py trong thư mục ứng dụng.")
            return
        py_exe = Path(sys.executable)
        pyw = py_exe.with_name("pythonw.exe")
        runner = str(pyw) if pyw.exists() else str(py_exe)
        subprocess.Popen([runner, str(inst)], cwd=str(inst.parent))

    def _on_patch_applied(self, short_sha: str, commit_msg: str, updated_files: list[str]) -> None:
        short_msg = (commit_msg[:62] + "…") if len(commit_msg) > 63 else commit_msg
        text = f"✨ Đã tải xong bản cập nhật mới ({short_sha} — {len(updated_files)} tệp): {short_msg}"

        def _show_banner():
            self.update_banner_lbl.configure(text=text)
            if not self.update_banner.winfo_ismapped():
                self.update_banner.pack(fill="x", after=self._header_frame, pady=(0, 9))

        self.root.after(0, _show_banner)

    def _restart_app(self) -> None:
        import subprocess
        import sys

        py_exe = Path(sys.executable)
        pyw = py_exe.with_name("pythonw.exe")
        runner = str(pyw) if pyw.exists() else str(py_exe)
        app_script = Path(__file__).resolve()
        self.stop_capture()
        self.hotkeys.stop()
        self.tts_player.stop()
        self._trans_executor.shutdown(wait=False, cancel_futures=True)
        save_config(self.cfg)
        subprocess.Popen([runner, str(app_script)], cwd=str(app_script.parent))
        self.root.destroy()

    def refresh_apps(self) -> None:
        prev_pid, prev_name = self._selected_target() if self.apps else (-1, "")
        try:
            self.apps = list_audio_apps()
        except Exception as exc:
            self.apps = []
            self.status_var.set(f"Lỗi quét ứng dụng: {exc}")

        labels = [a.display_label for a in self.apps]
        labels.append("[🌐 Tất cả] Toàn bộ âm thanh hệ thống (All System Audio)")
        self.app_combo["values"] = labels

        # Preserve user's selected app by PID or process name across refreshes
        matched_idx = -1
        for idx, a in enumerate(self.apps):
            if a.pid == prev_pid or (prev_name and a.name.lower() == prev_name.lower()):
                matched_idx = idx
                break
        if matched_idx >= 0:
            self.app_combo.current(matched_idx)
        elif prev_pid == 0 and len(labels) > 0:
            self.app_combo.current(len(labels) - 1)
        elif labels:
            self.app_combo.current(0)

    def _selected_target(self) -> tuple[int, str]:
        idx = self.app_combo.current()
        if 0 <= idx < len(self.apps):
            a = self.apps[idx]
            return a.pid, a.name
        return 0, "Hệ thống"

    def _on_target_app_changed(self, _event=None) -> None:
        """Hot-swap audio capture to the newly selected app immediately if already running!"""
        if not self.is_running:
            return
        new_pid, new_name = self._selected_target()
        if self.capturer and self.capturer.pid == new_pid:
            return

        old_cap = self.capturer
        self._active_app_name = new_name
        self.segment_buffer.clear()
        self.local_engine.reset_context()
        self.tts_player.clear_queue()

        new_cap = ProcessAudioCapturer(pid=new_pid, sample_rate=16000, target_name=new_name if new_pid > 0 else "")
        new_cap.start(
            on_level=self._on_audio_level,
            on_rebind=lambda pid, nm=new_name: self._schedule_status(f"🔄 Đã tự kết nối lại với {nm} (PID {pid})"),
        )
        self.capturer = new_cap
        if old_cap:
            threading.Thread(target=old_cap.stop, daemon=True).start()

        dev_tag = f" ({'GPU CUDA' if self.local_engine.active_device == 'cuda' else 'CPU'})" if self.cfg.engine in ("hybrid", "offline") else ""
        badge = f"● Đang nghe: {new_name} (PID {new_pid}){dev_tag}" if new_pid > 0 else f"● Đang nghe: Toàn hệ thống{dev_tag}"
        self.overlay.set_badge(badge, active=True)
        self.overlay.set_subtitle(f"Đã chuyển sang lắng nghe {new_name}...")
        self.status_var.set(f"Đã chuyển tức thì sang: {new_name} (PID {new_pid})")

    def _open_api_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("Cài đặt API Key (Chế độ Online)")
        dlg.geometry("500x310")
        dlg.configure(bg="#1E293B")
        dlg.transient(self.root)
        dlg.grab_set()

        pad = ttk.Frame(dlg, style="Card.TFrame", padding=16)
        pad.pack(fill="both", expand=True)

        ttk.Label(
            pad,
            text="Nhập API Key cho các chế độ Online (để trống nếu chỉ dùng Hybrid/Offline miễn phí):",
            style="Card.TLabel",
            wraplength=460,
        ).pack(anchor="w", pady=(0, 12))

        fields = [
            ("Gemini API Key (aistudio.google.com):", self.cfg.gemini_api_key),
            ("Groq API Key (console.groq.com):", self.cfg.groq_api_key),
            ("OpenAI API Key (platform.openai.com):", self.cfg.openai_api_key),
        ]
        vars_list = []
        for label, val in fields:
            ttk.Label(pad, text=label, style="Muted.TLabel").pack(anchor="w", pady=(4, 2))
            v = tk.StringVar(value=val)
            entry = tk.Entry(
                pad,
                textvariable=v,
                show="•",
                bg="#0F172A",
                fg="#F8FAFC",
                insertbackground="#F8FAFC",
                relief="flat",
                font=("Segoe UI", 10),
            )
            entry.pack(fill="x", ipady=5)
            vars_list.append(v)

        def save_keys():
            self.cfg.gemini_api_key = vars_list[0].get().strip()
            self.cfg.groq_api_key = vars_list[1].get().strip()
            self.cfg.openai_api_key = vars_list[2].get().strip()
            save_config(self.cfg)
            dlg.destroy()
            self.status_var.set("Đã lưu API Key.")

        btn_f = ttk.Frame(pad, style="Card.TFrame")
        btn_f.pack(fill="x", pady=(16, 0))
        ttk.Button(btn_f, text="Lưu", style="Accent.TButton", command=save_keys).pack(side="right")
        ttk.Button(btn_f, text="Hủy", style="Secondary.TButton", command=dlg.destroy).pack(side="right", padx=(0, 8))

    def _open_tuning_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("⚙ Tinh chỉnh tốc độ, độ nhạy & cập nhật AI")
        dlg.geometry("540x520")
        dlg.configure(bg="#1E293B")
        dlg.transient(self.root)
        dlg.grab_set()

        pad = ttk.Frame(dlg, style="Card.TFrame", padding=16)
        pad.pack(fill="both", expand=True)

        ttk.Label(pad, text="Chọn nhanh cấu hình (áp dụng ngay lập tức):", style="Card.TLabel", font=("Segoe UI", 10, "bold")).pack(anchor="w")

        v_thresh = tk.DoubleVar(value=self.cfg.silence_threshold)
        v_sil = tk.DoubleVar(value=self.cfg.silence_duration)
        v_partial = tk.DoubleVar(value=self.cfg.partial_interval)
        v_maxsec = tk.DoubleVar(value=self.cfg.max_segment_seconds)
        v_adapt = tk.BooleanVar(value=self.cfg.adaptive_vad)
        v_perf = tk.StringVar(value=self._label_for(PERF_MODE_OPTIONS, self.cfg.perf_mode))
        v_gmodel = tk.StringVar(value=self.cfg.gemini_model)

        def apply_preset(sil: float, part: float, maxs: float):
            v_sil.set(sil)
            v_partial.set(part)
            v_maxsec.set(maxs)

        prow = ttk.Frame(pad, style="Card.TFrame")
        prow.pack(fill="x", pady=(6, 10))
        ttk.Button(prow, text="⚡ YouTube Live (0.3s)", style="Secondary.TButton", command=lambda: apply_preset(0.25, 0.32, 4.5)).pack(side="left", padx=(0, 6))
        ttk.Button(prow, text="⚖ Cân bằng", style="Secondary.TButton", command=lambda: apply_preset(0.30, 0.55, 5.0)).pack(side="left", padx=(0, 6))
        ttk.Button(prow, text="🪶 Máy yếu (Nhẹ CPU)", style="Secondary.TButton", command=lambda: apply_preset(0.40, 1.15, 5.5)).pack(side="left")

        ttk.Label(pad, text="Chế độ hiệu năng (GPU / Máy yếu):", style="Muted.TLabel").pack(anchor="w", pady=(2, 2))
        ttk.Combobox(
            pad,
            textvariable=v_perf,
            values=[x[1] for x in PERF_MODE_OPTIONS],
            state="readonly",
        ).pack(fill="x", pady=(0, 4))

        sliders = [
            ("Thời gian nghỉ để cắt câu (giây — nhỏ = nhanh hơn):", v_sil, 0.15, 1.0, 0.02),
            ("Nhịp cập nhật chữ đang nói (giây — nhỏ = bám sát kiểu YouTube):", v_partial, 0.25, 1.5, 0.05),
            ("Độ dài câu tối đa trước khi tự tách theo nhịp thở (giây):", v_maxsec, 2.5, 8.0, 0.2),
            ("Ngưỡng âm lượng bắt giọng cơ sở:", v_thresh, 0.003, 0.040, 0.002),
        ]
        for lbl, var, lo, hi, res in sliders:
            ttk.Label(pad, text=lbl, style="Muted.TLabel").pack(anchor="w", pady=(3, 0))
            tk.Scale(
                pad,
                from_=lo,
                to=hi,
                resolution=res,
                orient="horizontal",
                variable=var,
                bg="#1E293B",
                fg="#F8FAFC",
                highlightthickness=0,
                troughcolor="#0F172A",
            ).pack(fill="x")

        ttk.Checkbutton(
            pad,
            text="🎚 Tự động lọc nhạc nền & thích ứng độ ồn (Adaptive Voice-Band VAD)",
            variable=v_adapt,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=(6, 0))

        ttk.Label(pad, text="Tên model Gemini:", style="Muted.TLabel").pack(anchor="w", pady=(6, 2))
        tk.Entry(pad, textvariable=v_gmodel, bg="#0F172A", fg="#F8FAFC", insertbackground="#F8FAFC", relief="flat", font=("Segoe UI", 10)).pack(fill="x", ipady=4)

        v_autoupd = tk.BooleanVar(value=self.cfg.auto_update_enabled)
        ttk.Checkbutton(
            pad,
            text="🔄 Tự động cập nhật lõi AI & model mới mỗi 7 ngày (chạy ngầm)",
            variable=v_autoupd,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=(8, 0))

        def save_tuning():
            self.cfg.silence_threshold = float(v_thresh.get())
            self.cfg.silence_duration = float(v_sil.get())
            self.cfg.partial_interval = float(v_partial.get())
            self.cfg.max_segment_seconds = float(v_maxsec.get())
            self.cfg.adaptive_vad = bool(v_adapt.get())
            self.cfg.perf_mode = self._key_for(PERF_MODE_OPTIONS, v_perf.get())
            self.cfg.auto_update_enabled = bool(v_autoupd.get())
            if v_gmodel.get().strip():
                self.cfg.gemini_model = v_gmodel.get().strip()
            save_config(self.cfg)
            dlg.destroy()
            self.status_var.set("✅ Đã áp dụng tinh chỉnh trực tiếp!")

        def update_now():
            dlg.destroy()
            self.status_var.set("🔄 Đang kiểm tra bản vá mới từ GitHub & lõi AI...")
            check_and_apply_github_patch(
                self.cfg,
                status_cb=self._schedule_status,
                on_patched_cb=self._on_patch_applied,
                force=True,
            )
            run_auto_update_if_due(self.cfg, status_cb=self._schedule_status, force=True)

        bf = ttk.Frame(pad, style="Card.TFrame")
        bf.pack(fill="x", pady=(12, 0))
        ttk.Button(bf, text="🔄 Kiểm tra cập nhật ngay", style="Secondary.TButton", command=update_now).pack(side="left")
        ttk.Button(bf, text="Lưu & Áp dụng ngay", style="Accent.TButton", command=save_tuning).pack(side="right")
        ttk.Button(bf, text="Hủy", style="Secondary.TButton", command=dlg.destroy).pack(side="right", padx=(0, 8))

    def _open_benchmark_dialog(self) -> None:
        self._on_settings_changed()
        dlg = tk.Toplevel(self.root)
        dlg.title("🧪 Kiểm tra tốc độ & độ chuẩn xác thực chiến")
        dlg.geometry("580x440")
        dlg.configure(bg="#1E293B")
        dlg.transient(self.root)

        pad = ttk.Frame(dlg, style="Card.TFrame", padding=16)
        pad.pack(fill="both", expand=True)

        ttk.Label(
            pad,
            text="SubFlow tự sinh câu tiếng Anh thực tế, đo tốc độ phản hồi chữ Live, tốc độ chốt câu, tốc độ dịch và độ chuẩn (%):",
            style="Card.TLabel",
            wraplength=540,
        ).pack(anchor="w", pady=(0, 8))

        out_box = tk.Text(
            pad,
            bg="#0B1120",
            fg="#E2E8F0",
            font=("Segoe UI", 10),
            wrap="word",
            relief="flat",
            padx=10,
            pady=8,
            height=14,
        )
        out_box.pack(fill="both", expand=True, pady=(0, 10))
        out_box.insert("end", "Đang khởi chạy bài kiểm chứng...\n")
        out_box.configure(state="disabled")

        suggested_holder = {"model": ""}

        btn_row = ttk.Frame(pad, style="Card.TFrame")
        btn_row.pack(fill="x")

        apply_btn = ttk.Button(btn_row, text="✨ Áp dụng model tối ưu đề xuất", style="Accent.TButton", state="disabled")
        apply_btn.pack(side="left")

        def apply_suggested():
            m = suggested_holder["model"]
            if m:
                self.cfg.whisper_model = m
                self.whisper_var.set(self._label_for(WHISPER_MODEL_OPTIONS, m))
                save_config(self.cfg)
                self.status_var.set(f"Đã tự động tối ưu sang model Whisper: {m}")
                dlg.destroy()

        apply_btn.configure(command=apply_suggested)
        ttk.Button(btn_row, text="Đóng", style="Secondary.TButton", command=dlg.destroy).pack(side="right")

        def append_text(msg: str):
            if not dlg.winfo_exists():
                return
            out_box.configure(state="normal")
            out_box.insert("end", msg + "\n")
            out_box.see("end")
            out_box.configure(state="disabled")

        def worker():
            try:
                rep = run_self_benchmark(
                    self.cfg,
                    self.local_engine,
                    progress_cb=lambda m: dlg.after(0, lambda s=m: append_text(s)),
                )
                summary = (
                    "\n================ KẾT QUẢ KIỂM CHỨNG ================\n"
                    f"• Thiết bị chạy AI     : {rep.device} (Model: {rep.model_name})\n"
                    f"• Độ chuẩn xác         : {rep.accuracy_pct}%\n"
                    f"• Tốc độ chữ đang nói  : {rep.partial_stt_s:.2f} giây (Streaming)\n"
                    f"• Tốc độ chốt cả câu   : {rep.stt_latency_s:.2f} giây\n"
                    f"• Tốc độ dịch Anh→Việt : {rep.trans_latency_s:.2f} giây\n"
                    f"• Tốc độ giọng đọc TTS : {rep.tts_latency_s:.2f} giây\n"
                    f"• Tổng độ trễ hiển thị : {rep.partial_stt_s + rep.trans_latency_s:.2f} giây\n\n"
                    f"Câu mẫu gốc  : {TEST_SENTENCE_EN}\n"
                    f"App nghe được: {rep.recognized_text}\n"
                    f"Bản dịch Việt: {rep.translated_text}\n\n"
                    f"💡 Đánh giá: {rep.recommendation}"
                )
                suggested_holder["model"] = rep.suggested_model

                def finish_ui():
                    append_text(summary)
                    if rep.suggested_model and rep.suggested_model != self.cfg.whisper_model:
                        apply_btn.configure(state="normal", text=f"✨ Áp dụng model '{rep.suggested_model}'")

                dlg.after(0, finish_ui)
            except Exception as exc:
                dlg.after(0, lambda e=str(exc): append_text(f"\n⚠ Lỗi kiểm tra: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def toggle_capture(self) -> None:
        if self.is_running:
            self.stop_capture()
        else:
            self.start_capture()

    def start_capture(self) -> None:
        self._on_settings_changed()

        if self.cfg.engine == "gemini" and not self.cfg.get_gemini_key():
            messagebox.showwarning("Thiếu API Key", "Vui lòng nhập Gemini API Key hoặc chuyển sang chế độ Hybrid (Miễn phí).")
            self._open_api_dialog()
            return
        if self.cfg.engine == "groq" and not self.cfg.get_groq_key():
            messagebox.showwarning("Thiếu API Key", "Vui lòng nhập Groq API Key hoặc chuyển sang chế độ Hybrid (Miễn phí).")
            self._open_api_dialog()
            return
        if self.cfg.engine == "openai" and not self.cfg.get_openai_key():
            messagebox.showwarning("Thiếu API Key", "Vui lòng nhập OpenAI API Key hoặc chuyển sang chế độ Hybrid (Miễn phí).")
            self._open_api_dialog()
            return

        pid, app_name = self._selected_target()
        self._active_app_name = app_name
        self.stop_event.clear()
        if not self.srt_entries:
            self._session_start_mono = time.monotonic()
            self._last_sub_end_s = 0.0

        self.capturer = ProcessAudioCapturer(pid=pid, sample_rate=16000, target_name=app_name if pid > 0 else "")
        self.capturer.start(
            on_level=self._on_audio_level,
            on_rebind=lambda npid, nm=app_name: self._schedule_status(f"🔄 Đã tự kết nối lại với {nm} (PID {npid})"),
        )

        self.is_running = True
        self.start_btn.configure(text="⏹ Dừng lại", style="Stop.TButton")
        self.overlay.show()
        self.overlay.set_badge(f"● Đang nghe: {app_name} (PID {pid})" if pid > 0 else "● Đang nghe: Toàn hệ thống", active=True)
        self.overlay.set_subtitle(f"Đang lắng nghe âm thanh từ {app_name}...")
        self.status_var.set(f"Đang chạy — Lắng nghe riêng: {app_name} (PID {pid})")

        self.worker_threads = []
        self._seq_counter = 0
        self._last_displayed_seq = -1
        self.segment_buffer.clear()
        self.local_engine.reset_context()

        seg_thread = threading.Thread(target=self._segmenter_loop, daemon=True)
        seg_thread.start()
        self.worker_threads.append(seg_thread)

        # 2 workers handle concurrent online calls or overlapping final+partial requests cleanly
        for _ in range(2):
            w = threading.Thread(target=self._inference_loop, daemon=True)
            w.start()
            self.worker_threads.append(w)

    def stop_capture(self) -> None:
        self.stop_event.set()
        self.tts_player.clear_queue()
        if self.capturer:
            self.capturer.stop()
            self.capturer = None
        self.is_running = False
        self.start_btn.configure(text="▶ Bắt đầu tạo phụ đề", style="Accent.TButton")
        self.level_bar["value"] = 0
        self.overlay.set_badge("● SubFlow — Đã dừng", active=False)
        self.status_var.set("Đã dừng.")

    def _on_audio_level(self, rms: float) -> None:
        pct = min(100.0, rms * 450.0)
        self.root.after(0, lambda p=pct: self.level_bar.configure(value=p))

    def _schedule_status(self, msg: str) -> None:
        self.root.after(0, lambda m=msg: self.status_var.set(m))

    def _get_engine(self):
        eng = self.cfg.engine
        if eng == "gemini":
            return self.gemini_engine
        if eng == "groq":
            return self.groq_engine
        if eng == "openai":
            return self.openai_engine
        return self.local_engine

    def _segmenter_loop(self) -> None:
        segmenter = AudioSegmenter(
            sample_rate=16000,
            silence_threshold=self.cfg.silence_threshold,
            silence_duration=self.cfg.silence_duration,
            max_speech_duration=self.cfg.max_segment_seconds,
            adaptive=self.cfg.adaptive_vad,
        )
        warmed_model_key: tuple[str, str, str] = ("", "", "")

        while not self.stop_event.is_set():
            is_local = self.cfg.engine in ("hybrid", "offline")
            app_name = self._active_app_name or "Ứng dụng"

            # Dynamically pre-warm local Whisper whenever Hybrid/Offline is active or model changes
            if is_local:
                cur_key = (self.cfg.whisper_model, self.cfg.whisper_device, self.cfg.source_lang)
                if warmed_model_key != cur_key:
                    try:
                        self.root.after(0, lambda m=self.cfg.whisper_model: self.overlay.set_subtitle(f"Đang tải model Whisper ({m})..."))
                        self.local_engine._ensure_model(self.cfg.whisper_model, self.cfg.whisper_device, self.cfg.source_lang)
                        warmed_model_key = cur_key
                        dev_label = "GPU CUDA" if self.local_engine.active_device == "cuda" else "CPU Lite"
                        self.root.after(0, lambda a=app_name, d=dev_label: self.overlay.set_badge(f"● Đang nghe: {a} ({d})", active=True))
                        self.root.after(0, lambda a=app_name: self.overlay.set_subtitle(f"Đang lắng nghe âm thanh từ {a}..."))
                    except Exception as exc:
                        self._schedule_status(f"Lỗi tải Whisper: {exc}")
                        self.root.after(0, lambda m=str(exc): self.overlay.set_subtitle(f"⚠ Lỗi tải Whisper: {m[:100]}"))
                        self.root.after(0, self.stop_capture)
                        return

            # Apply live slider tuning + language-adaptive VAD for SOV/Asian languages (KO/JA/ZH/TH)
            # so Korean/Japanese sentence-final verbs aren't sliced off mid-sentence
            active_lang = self.cfg.source_lang if self.cfg.source_lang != "auto" else self.local_engine._auto_locked_lang
            is_sov_asian = active_lang in ("ko", "ja", "zh", "th")
            eff_sil = max(self.cfg.silence_duration, 0.42) if is_sov_asian else self.cfg.silence_duration
            eff_max = max(self.cfg.max_segment_seconds, 5.5) if is_sov_asian else self.cfg.max_segment_seconds
            segmenter.update_params(
                silence_threshold=self.cfg.silence_threshold,
                silence_duration=eff_sil,
                max_speech_duration=eff_max,
                adaptive=self.cfg.adaptive_vad,
            )

            cap = self.capturer
            if cap is None:
                break
            if cap.error:
                self._schedule_status(f"Lỗi thu âm thanh: {cap.error}")
                self.root.after(0, self.stop_capture)
                break

            try:
                chunk = cap.audio_queue.get(timeout=0.08)
            except queue.Empty:
                continue

            if is_local:
                # Dynamic adaptive partial pacing:
                # - GPU CUDA / Turbo: 0.32s YouTube-Live instant word streaming!
                # - CPU-only / Lite mode: auto-paces partial_interval based on real STT speed so weak CPUs never lag!
                is_lite = (self.cfg.perf_mode == "lite") or (
                    self.cfg.perf_mode == "auto" and self.local_engine.active_device == "cpu"
                )
                if is_lite:
                    if self._stt_ema_s > 1.35:
                        # Very weak CPU: skip partials completely so video stays 100% smooth
                        eff_partial = 999.0
                    else:
                        eff_partial = max(1.05, min(2.0, self._stt_ema_s * 1.65))
                else:
                    eff_partial = self.cfg.partial_interval

                emitted = segmenter.feed_streaming(chunk, partial_interval=eff_partial)
                if not emitted:
                    continue
                segment, is_final = emitted
            else:
                segment = segmenter.feed(chunk)
                if not segment:
                    continue
                is_final = True

            self._seq_counter += 1
            self.segment_buffer.put(self._seq_counter, segment, is_final)

        # Flush remaining buffered speech cleanly when stopping
        tail = segmenter.flush()
        if tail:
            self._seq_counter += 1
            self.segment_buffer.put(self._seq_counter, tail, True)

    def _publish_result(self, seq_id: int, res: SubtitleResult, is_final: bool, seg_dur_s: float) -> None:
        with self._seq_lock:
            if is_final or seq_id > self._last_displayed_seq:
                is_newest = seq_id >= self._last_displayed_seq
                if is_newest:
                    self._last_displayed_seq = seq_id
                self.root.after(
                    0,
                    lambda r=res, f=is_final, nw=is_newest, dur=seg_dur_s: self._display_result(
                        r, is_final=f, update_overlay=nw, seg_dur_s=dur
                    ),
                )

    def _inference_loop(self) -> None:
        while not self.stop_event.is_set():
            item = self.segment_buffer.get(timeout=0.12)
            if item is None:
                continue
            seq_id, segment, is_final = item
            app_name = self._active_app_name or "Ứng dụng"
            seg_dur_s = len(segment) / 32000.0

            try:
                engine = self._get_engine()
                if isinstance(engine, LocalWhisperEngine):
                    # Stage 1: Instant Whisper STT (zero network wait!)
                    stt_res = engine.transcribe_only(segment, self.cfg, is_final=is_final)
                    if not stt_res:
                        continue
                    self._stt_ema_s = 0.7 * self._stt_ema_s + 0.3 * stt_res.latency_s

                    # If no network translation needed, publish immediately!
                    if self.cfg.engine == "offline" or self.cfg.output_mode == "original":
                        self._publish_result(seq_id, stt_res, is_final, seg_dur_s)
                        continue

                    # YouTube-Live Stage-1 instant feedback: in bilingual modes, show spoken words IMMEDIATELY (~0.3s)
                    # while Stage 2 translates in parallel on a separate thread!
                    if self.cfg.output_mode in ("bilingual_vi", "bilingual_en") and stt_res.original:
                        with self._seq_lock:
                            if seq_id >= self._last_displayed_seq:
                                self.root.after(0, lambda txt=stt_res.original: self.overlay.set_original_live(txt))

                    # Stage 2: Non-blocking async translation so GPU/CPU Whisper NEVER stalls on HTTP!
                    cfg_snapshot = self.cfg
                    def _run_stage2(s_id=seq_id, s_res=stt_res, fin=is_final, dur=seg_dur_s, eng=engine, cfg_s=cfg_snapshot):
                        try:
                            full_res = eng.translate_result(s_res, cfg_s, is_final=fin)
                            self._publish_result(s_id, full_res, fin, dur)
                        except Exception:
                            self._publish_result(s_id, s_res, fin, dur)

                    self._trans_executor.submit(_run_stage2)
                else:
                    self.root.after(0, lambda a=app_name: self.overlay.set_badge(f"● Đang dịch ({a})...", active=True))
                    res = engine.process(segment, self.cfg)
                    self.root.after(0, lambda a=app_name: self.overlay.set_badge(f"● Đang nghe: {a}", active=True))
                    if res:
                        self._publish_result(seq_id, res, is_final, seg_dur_s)
            except Exception as exc:
                err_short = str(exc).splitlines()[0][:120]
                self._schedule_status(f"Lỗi xử lý phụ đề: {err_short}")
                self.root.after(0, lambda m=err_short: self.overlay.set_subtitle(f"⚠ Lỗi AI: {m}"))

    def _display_result(
        self,
        res: SubtitleResult,
        is_final: bool = True,
        update_overlay: bool = True,
        seg_dur_s: float = 2.0,
    ) -> None:
        mode = self.cfg.output_mode
        if mode == "original":
            primary = res.original or res.translated
            secondary = ""
        elif mode in ("vi", "en"):
            primary = res.translated or res.original
            secondary = ""
        else:
            primary = res.translated or res.original
            secondary = res.original if (res.original and res.original != primary) else ""

        if update_overlay:
            self.overlay.set_subtitle(primary=primary, secondary=secondary, is_final=is_final)

        ts = datetime.datetime.now().strftime("%H:%M:%S")
        lang_tag = f" [{res.detected_lang}]" if res.detected_lang else ""
        role_label = {
            "male_deep": " 🧔 Nam trầm",
            "male": " 👨 Nam",
            "female": " 👩 Nữ",
        }.get(res.speaker_role, "")
        live_tag = "" if is_final else " (live)"
        self.status_var.set(f"Đang hoạt động{lang_tag}{role_label}{live_tag} — Độ trễ xử lý: {res.latency_s:.2f}s")

        if not is_final:
            return

        if self.cfg.tts_enabled and primary:
            tgt_lang = "original" if mode == "original" else ("en" if mode in ("en", "bilingual_en") else "vi")
            src_lang = res.detected_lang or self.cfg.source_lang or "auto"
            self.tts_player.feed_fragment(
                original=res.original or "",
                translated=primary,
                source_lang=src_lang,
                target_lang=tgt_lang,
                voice=self.cfg.tts_voice,
                rate=self.cfg.tts_rate,
                speaker_role=res.speaker_role,
            )

        # Record SRT timestamped entry
        end_s = max(self._last_sub_end_s + 0.4, time.monotonic() - self._session_start_mono)
        start_s = max(self._last_sub_end_s, end_s - max(0.8, seg_dur_s))
        self._last_sub_end_s = end_s
        self.srt_entries.append(
            SrtEntry(
                index=len(self.srt_entries) + 1,
                start_s=start_s,
                end_s=end_s,
                original=secondary,
                translated=primary,
            )
        )

        self.log_text.configure(state="normal")
        # Trim oldest lines in UI widget if session runs for hours so Tkinter stays snappy
        self._ui_log_count += 1
        if self._ui_log_count > MAX_UI_LOG_BLOCKS:
            self.log_text.delete("1.0", "4.0")
            self._ui_log_count -= 1

        self.log_text.insert("end", f"[{ts}{lang_tag}{role_label}] ", "meta")
        if secondary:
            self.log_text.insert("end", f"{secondary}\n", "orig")
            self.log_text.insert("end", f"  → {primary}\n\n", "trans")
            self.transcript_lines.append(f"[{ts}] {secondary}\n  -> {primary}")
        else:
            self.log_text.insert("end", f"{primary}\n\n", "trans")
            self.transcript_lines.append(f"[{ts}] {primary}")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _copy_log(self) -> None:
        if not self.transcript_lines:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(self.transcript_lines))
        self.status_var.set("📋 Đã sao chép toàn bộ lịch sử phụ đề vào Clipboard.")

    def _clear_log(self) -> None:
        self.transcript_lines.clear()
        self.srt_entries.clear()
        self._ui_log_count = 0
        self._session_start_mono = time.monotonic()
        self._last_sub_end_s = 0.0
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _export_transcript(self) -> None:
        if not self.srt_entries and not self.transcript_lines:
            messagebox.showinfo("Trống", "Chưa có phụ đề nào để lưu.")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".srt",
            filetypes=[("SubRip Subtitle (.srt)", "*.srt"), ("Text file (.txt)", "*.txt")],
            initialfile=f"subflow_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.srt",
        )
        if not path:
            return
        if path.lower().endswith(".srt"):
            blocks = []
            for entry in self.srt_entries:
                t_line = f"{_format_srt_time(entry.start_s)} --> {_format_srt_time(entry.end_s)}"
                body = f"{entry.original}\n{entry.translated}" if entry.original else entry.translated
                blocks.append(f"{entry.index}\n{t_line}\n{body}\n")
            Path(path).write_text("\n".join(blocks), encoding="utf-8")
        else:
            Path(path).write_text("\n".join(self.transcript_lines), encoding="utf-8")
        self.status_var.set(f"💾 Đã xuất phụ đề tại: {path}")

    def _on_close(self) -> None:
        self.stop_capture()
        self.hotkeys.stop()
        self.tts_player.stop()
        self._trans_executor.shutdown(wait=False, cancel_futures=True)
        save_config(self.cfg)
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    SubFlowApp().run()
