"""
Floating always-on-top subtitle overlay window for SubFlow (v2).
Upgrades:
  - Win32 native Click-Through mode (WS_EX_LAYERED | WS_EX_TRANSPARENT) so mouse clicks pass
    straight through subtitles to the video player underneath
  - Zero-flicker geometry caching (only resizes DWM surface when height/width actually changes)
  - Visual distinction between live streaming partial text and locked-in final subtitle
"""

from __future__ import annotations

import ctypes
import os
import time
import tkinter as tk
from typing import Callable, Optional

from config import AppConfig

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020


class SubtitleOverlay:
    """Frameless, draggable, always-on-top subtitle bar with optional Win32 click-through."""

    def __init__(
        self,
        parent: tk.Tk,
        cfg: AppConfig,
        on_geometry_change: Optional[Callable[[int, int, int], None]] = None,
        on_click_through_change: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.parent = parent
        self.cfg = cfg
        self.on_geometry_change = on_geometry_change
        self.on_click_through_change = on_click_through_change

        self.win = tk.Toplevel(parent)
        self.win.title("SubFlow Overlay")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", cfg.bg_opacity)
        self.win.configure(bg="#0D1117")

        self._drag_x = 0
        self._drag_y = 0
        self._resizing = False
        self._resize_start_x = 0
        self._resize_start_w = cfg.overlay_width
        self._fade_after_id: Optional[str] = None
        self._last_applied_wh: tuple[int, int] = (0, 0)
        self._height_hold_until: float = 0.0
        self.click_through = False

        # Outer border frame
        self.frame = tk.Frame(
            self.win,
            bg="#0D1117",
            highlightbackground="#30363D",
            highlightthickness=1,
            padx=20,
            pady=10,
        )
        self.frame.pack(fill="both", expand=True)

        # Top subtle status row (drag handle + lock + hide button)
        top_bar = tk.Frame(self.frame, bg="#0D1117")
        top_bar.pack(fill="x", pady=(0, 3))

        self.badge_lbl = tk.Label(
            top_bar,
            text="● SubFlow — Kéo để di chuyển (Alt+S ẩn/hiện, Alt+L xuyên chuột)",
            fg="#64748B",
            bg="#0D1117",
            font=("Segoe UI", 8),
            anchor="w",
        )
        self.badge_lbl.pack(side="left")

        self.close_btn = tk.Label(
            top_bar,
            text="✕",
            fg="#64748B",
            bg="#0D1117",
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            padx=4,
        )
        self.close_btn.pack(side="right")
        self.close_btn.bind("<Button-1>", lambda _e: self.hide())
        self.close_btn.bind("<Enter>", lambda _e: self.close_btn.configure(fg="#F87171"))
        self.close_btn.bind("<Leave>", lambda _e: self.close_btn.configure(fg="#64748B"))

        self.lock_btn = tk.Label(
            top_bar,
            text="🖱 Khóa xuyên chuột",
            fg="#64748B",
            bg="#0D1117",
            font=("Segoe UI", 8),
            cursor="hand2",
            padx=6,
        )
        self.lock_btn.pack(side="right")
        self.lock_btn.bind("<Button-1>", lambda _e: self.set_click_through(True))
        self.lock_btn.bind("<Enter>", lambda _e: self.lock_btn.configure(fg="#38BDF8"))
        self.lock_btn.bind("<Leave>", lambda _e: self.lock_btn.configure(fg="#64748B"))

        # Original language line (shown in bilingual modes)
        self.orig_lbl = tk.Label(
            self.frame,
            text="",
            fg="#94A3B8",
            bg="#0D1117",
            font=("Segoe UI", max(11, cfg.font_size - 5)),
            justify="center",
            wraplength=cfg.overlay_width - 48,
        )

        # Primary subtitle line
        self.main_lbl = tk.Label(
            self.frame,
            text="Chọn ứng dụng rồi nhấn Bắt đầu để hiện phụ đề...",
            fg="#F8FAFC",
            bg="#0D1117",
            font=("Segoe UI", cfg.font_size, "bold"),
            justify="center",
            wraplength=cfg.overlay_width - 48,
        )
        self.main_lbl.pack(fill="x", expand=True)

        # Resize grip on bottom-right
        self.grip = tk.Label(
            self.win,
            text="⋮",
            fg="#475569",
            bg="#0D1117",
            font=("Segoe UI", 10),
            cursor="size_we",
        )
        self.grip.place(relx=1.0, rely=1.0, anchor="se", x=-2, y=-2)
        self.grip.bind("<Button-1>", self._start_resize)
        self.grip.bind("<B1-Motion>", self._do_resize)
        self.grip.bind("<ButtonRelease-1>", self._end_resize)

        for widget in (self.frame, top_bar, self.badge_lbl, self.orig_lbl, self.main_lbl):
            widget.bind("<Button-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._do_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)

        self._position_initial()
        self.visible = True
        if cfg.overlay_click_through:
            self.win.after(150, lambda: self.set_click_through(True, notify=False))

    def _get_hwnd(self) -> int:
        self.win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(self.win.winfo_id())
        return hwnd or self.win.winfo_id()

    def set_click_through(self, enabled: bool, notify: bool = True) -> None:
        """Enable/disable Win32 transparent mouse pass-through on the overlay window."""
        self.click_through = enabled
        if os.name == "nt":
            try:
                user32 = ctypes.windll.user32
                hwnd = self._get_hwnd()
                ex_style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
                if enabled:
                    ex_style |= WS_EX_LAYERED | WS_EX_TRANSPARENT
                else:
                    ex_style &= ~WS_EX_TRANSPARENT
                user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex_style)
                # Re-assert opacity after modifying WS_EX_LAYERED
                self.win.attributes("-alpha", max(0.25, min(1.0, self.cfg.bg_opacity)))
            except Exception:
                pass

        if enabled:
            self.lock_btn.configure(text="🔒 Xuyên chuột (Alt+L mở khóa)", fg="#38BDF8")
        else:
            self.lock_btn.configure(text="🖱 Khóa xuyên chuột", fg="#64748B")

        if notify and self.on_click_through_change:
            self.on_click_through_change(enabled)

    def _position_initial(self) -> None:
        self.win.update_idletasks()
        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()
        w = max(360, min(self.cfg.overlay_width, sw - 40))
        x = self.cfg.overlay_x if self.cfg.overlay_x >= 0 else (sw - w) // 2
        y = self.cfg.overlay_y if self.cfg.overlay_y >= 0 else sh - 170
        x = max(0, min(x, sw - 200))
        y = max(0, min(y, sh - 80))
        self.win.geometry(f"{w}x106+{x}+{y}")
        self._update_wrap(w, force=True)

    def _update_wrap(self, width: int, force: bool = False) -> None:
        wrap = max(280, width - 48)
        self.orig_lbl.configure(wraplength=wrap)
        self.main_lbl.configure(wraplength=wrap)
        self.win.update_idletasks()
        req_h = max(80, self.frame.winfo_reqheight() + 4)
        prev_w, prev_h = self._last_applied_wh
        now = time.monotonic()
        # Anti-jitter height hysteresis: grow immediately, hold height 3s before shrinking
        if not force and width == prev_w:
            if req_h > prev_h:
                self._height_hold_until = now + 3.0
            elif req_h < prev_h and now < self._height_hold_until:
                req_h = prev_h
        if force or (width, req_h) != self._last_applied_wh:
            self._last_applied_wh = (width, req_h)
            x = self.win.winfo_x()
            y = self.win.winfo_y()
            self.win.geometry(f"{width}x{req_h}+{x}+{y}")

    def _start_drag(self, event) -> None:
        if self.click_through:
            return
        self._drag_x = event.x_root - self.win.winfo_x()
        self._drag_y = event.y_root - self.win.winfo_y()

    def _do_drag(self, event) -> None:
        if self.click_through:
            return
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        self.win.geometry(f"+{x}+{y}")

    def _end_drag(self, _event) -> None:
        if self.on_geometry_change:
            self.on_geometry_change(self.win.winfo_x(), self.win.winfo_y(), self.win.winfo_width())

    def _start_resize(self, event) -> None:
        if self.click_through:
            return
        self._resizing = True
        self._resize_start_x = event.x_root
        self._resize_start_w = self.win.winfo_width()

    def _do_resize(self, event) -> None:
        if not self._resizing or self.click_through:
            return
        new_w = max(360, min(1600, self._resize_start_w + (event.x_root - self._resize_start_x)))
        self._update_wrap(new_w, force=True)

    def _end_resize(self, _event) -> None:
        self._resizing = False
        if self.on_geometry_change:
            self.on_geometry_change(self.win.winfo_x(), self.win.winfo_y(), self.win.winfo_width())

    def apply_style(self, font_size: int, opacity: float) -> None:
        self.win.attributes("-alpha", max(0.25, min(1.0, opacity)))
        self.main_lbl.configure(font=("Segoe UI", font_size, "bold"))
        self.orig_lbl.configure(font=("Segoe UI", max(10, font_size - 5)))
        self._update_wrap(self.win.winfo_width(), force=True)

    def set_badge(self, text: str, active: bool = False) -> None:
        color = "#34D399" if active else "#64748B"
        self.badge_lbl.configure(text=text, fg=color)

    def set_original_live(self, original: str) -> None:
        """Instantly update the top original-language line (~0.3s) while translation runs in parallel."""
        if not original:
            return
        self.orig_lbl.configure(text=original, fg="#CBD5E1")
        if not self.orig_lbl.winfo_ismapped():
            self.orig_lbl.pack(fill="x", before=self.main_lbl, pady=(0, 3))
        self._update_wrap(self.win.winfo_width())

    def set_subtitle(self, primary: str, secondary: str = "", is_final: bool = True) -> None:
        if self._fade_after_id:
            try:
                self.win.after_cancel(self._fade_after_id)
            except Exception:
                pass
            self._fade_after_id = None

        if secondary:
            self.orig_lbl.configure(text=secondary, fg="#94A3B8")
            if not self.orig_lbl.winfo_ismapped():
                self.orig_lbl.pack(fill="x", before=self.main_lbl, pady=(0, 3))
        else:
            if self.orig_lbl.winfo_ismapped():
                self.orig_lbl.pack_forget()

        fg_color = "#F8FAFC" if is_final else "#E2E8F0"
        self.main_lbl.configure(text=primary, fg=fg_color)
        self._update_wrap(self.win.winfo_width())

        self._fade_after_id = self.win.after(12000, self._dim_stale)

    def _dim_stale(self) -> None:
        self.main_lbl.configure(fg="#94A3B8")
        self.orig_lbl.configure(fg="#64748B")

    def show(self) -> None:
        self.win.deiconify()
        self.win.attributes("-topmost", True)
        self.visible = True
        if self.click_through:
            self.set_click_through(True, notify=False)

    def hide(self) -> None:
        self.win.withdraw()
        self.visible = False

    def toggle(self) -> bool:
        if self.visible:
            self.hide()
        else:
            self.show()
        return self.visible
