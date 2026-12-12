"""
SubFlow Universal Installer GUI (v2) — Ready for GitHub distribution.
One-click install for ANY Windows 10/11 PC:
  - Auto-installs Python dependencies from requirements.txt (optional checkbox)
  - Optional NVIDIA GPU CUDA acceleration (nvidia-cublas-cu12, nvidia-cudnn-cu12)
  - Generates subflow.ico automatically if missing
  - Creates native Windows shortcuts on Desktop, Start Menu, and/or Startup
  - One-click Uninstall
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

APP_DIR = Path(__file__).resolve().parent
ROOT_DIR = APP_DIR.parent
APP_SCRIPT = APP_DIR / "app.py"
REQ_FILE = ROOT_DIR / "requirements.txt"
ICON_PATH = APP_DIR / "subflow.ico"


def _find_python_exe() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        py = exe.with_name("python.exe")
        if py.exists():
            return str(py)
    return str(exe)


def _find_pythonw() -> str:
    exe = Path(sys.executable)
    pw = exe.with_name("pythonw.exe")
    if pw.exists():
        return str(pw)
    found = shutil.which("pythonw.exe")
    if found and "windowsapps" not in found.lower():
        return found
    return str(exe)


def _has_nvidia_gpu() -> bool:
    return shutil.which("nvidia-smi") is not None


def _create_shortcut(
    lnk_path: Path,
    target_exe: str,
    arguments: str,
    work_dir: str,
    icon_path: str,
    desc: str,
) -> None:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    esc = lambda s: s.replace("'", "''")
    ps = (
        f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{esc(str(lnk_path))}'); "
        f"$s.TargetPath = '{esc(target_exe)}'; "
        f"$s.Arguments = '{esc(arguments)}'; "
        f"$s.WorkingDirectory = '{esc(work_dir)}'; "
        f"$s.IconLocation = '{esc(icon_path)},0'; "
        f"$s.Description = '{esc(desc)}'; "
        "$s.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
        check=True,
        creationflags=0x08000000,
    )


def _desktop_lnk() -> Path:
    return Path(os.path.expanduser("~")) / "Desktop" / "SubFlow.lnk"


def _start_menu_lnk() -> Path:
    appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "SubFlow.lnk"


def _startup_lnk() -> Path:
    appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "SubFlow.lnk"


class SubFlowInstaller:
    def __init__(self) -> None:
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SubFlow.Installer")
        except Exception:
            pass

        self.root = tk.Tk()
        self.root.title("Cài đặt ứng dụng SubFlow")
        self.root.geometry("500x470")
        self.root.resizable(False, False)
        self.root.configure(bg="#0F172A")

        if ICON_PATH.exists():
            try:
                self.root.iconbitmap(str(ICON_PATH))
            except Exception:
                pass

        self._installing = False
        self._setup_styles()
        self._build_ui()

    def _setup_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background="#0F172A")
        style.configure("Card.TFrame", background="#1E293B")
        style.configure("Title.TLabel", background="#0F172A", foreground="#F8FAFC", font=("Segoe UI", 16, "bold"))
        style.configure("Sub.TLabel", background="#0F172A", foreground="#94A3B8", font=("Segoe UI", 9))
        style.configure("Card.TCheckbutton", background="#1E293B", foreground="#F8FAFC", font=("Segoe UI", 9))
        style.map("Card.TCheckbutton", background=[("active", "#1E293B")])
        style.configure(
            "Install.TButton",
            background="#3B82F6",
            foreground="#FFFFFF",
            font=("Segoe UI", 11, "bold"),
            padding=(16, 10),
            borderwidth=0,
        )
        style.map("Install.TButton", background=[("active", "#2563EB")])
        style.configure(
            "Launch.TButton",
            background="#10B981",
            foreground="#FFFFFF",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 8),
            borderwidth=0,
        )
        style.map("Launch.TButton", background=[("active", "#059669")])
        style.configure(
            "Danger.TButton",
            background="#334155",
            foreground="#F87171",
            font=("Segoe UI", 9),
            padding=(12, 8),
            borderwidth=0,
        )
        style.map("Danger.TButton", background=[("active", "#475569")])

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=20)
        outer.pack(fill="both", expand=True)

        hdr = ttk.Frame(outer)
        hdr.pack(fill="x", pady=(0, 12))

        if ICON_PATH.exists():
            try:
                from PIL import Image, ImageTk

                im = Image.open(ICON_PATH).resize((54, 54), Image.LANCZOS)
                self._logo_img = ImageTk.PhotoImage(im)
                tk.Label(hdr, image=self._logo_img, bg="#0F172A").pack(side="left", padx=(0, 12))
            except Exception:
                pass

        txt_box = ttk.Frame(hdr)
        txt_box.pack(side="left", fill="x", expand=True)
        ttk.Label(txt_box, text="SubFlow Setup", style="Title.TLabel").pack(anchor="w")
        ttk.Label(txt_box, text="Phụ đề & Thuyết minh AI trực tiếp theo từng ứng dụng (Windows 10/11)", style="Sub.TLabel").pack(anchor="w")

        card = ttk.Frame(outer, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 12))

        self.var_deps = tk.BooleanVar(value=True)
        self.var_cuda = tk.BooleanVar(value=_has_nvidia_gpu())
        self.var_desktop = tk.BooleanVar(value=True)
        self.var_startmenu = tk.BooleanVar(value=True)
        self.var_startup = tk.BooleanVar(value=False)

        ttk.Checkbutton(
            card,
            text="📦 Cài đặt tự động các thư viện AI cần thiết (requirements.txt)",
            variable=self.var_deps,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=3)
        ttk.Checkbutton(
            card,
            text="⚡ Cài thêm tăng tốc GPU NVIDIA CUDA (nếu máy có card rời NVIDIA)",
            variable=self.var_cuda,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=3)
        ttk.Checkbutton(
            card,
            text="🖥 Tạo biểu tượng SubFlow trên màn hình chính (Desktop)",
            variable=self.var_desktop,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=3)
        ttk.Checkbutton(
            card,
            text="📌 Thêm vào Start Menu (tìm kiếm 'SubFlow' & ghim lên Taskbar)",
            variable=self.var_startmenu,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=3)
        ttk.Checkbutton(
            card,
            text="🚀 Tự động mở SubFlow cùng Windows",
            variable=self.var_startup,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=3)

        self.install_btn = ttk.Button(
            outer,
            text="⬇  Cài đặt ứng dụng SubFlow",
            style="Install.TButton",
            command=self._start_install,
        )
        self.install_btn.pack(fill="x", pady=(0, 10))

        row2 = ttk.Frame(outer)
        row2.pack(fill="x", pady=(0, 10))
        self.launch_btn = ttk.Button(row2, text="▶ Mở SubFlow ngay", style="Launch.TButton", command=self._launch_app)
        self.launch_btn.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(row2, text="🗑 Gỡ cài đặt", style="Danger.TButton", command=self._uninstall).pack(side="right")

        self.log_box = tk.Text(
            outer,
            height=5,
            bg="#0B1120",
            fg="#94A3B8",
            font=("Consolas", 8),
            relief="flat",
            padx=8,
            pady=6,
            state="disabled",
        )
        self.log_box.pack(fill="both", expand=True)
        self._log(self._check_installed_status())

    def _log(self, msg: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", msg + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _check_installed_status(self) -> str:
        installed = _desktop_lnk().exists() or _start_menu_lnk().exists()
        return "Trạng thái: Đã cài đặt biểu tượng trên máy." if installed else "Trạng thái: Sẵn sàng cài đặt."

    def _start_install(self) -> None:
        if self._installing:
            return
        self._installing = True
        self.install_btn.configure(state="disabled", text="⏳ Đang cài đặt...")
        threading.Thread(target=self._install_worker, daemon=True).start()

    def _install_worker(self) -> None:
        py_exe = _find_python_exe()
        pyw = _find_pythonw()
        args = f'"{APP_SCRIPT}"'
        work_dir = str(APP_DIR)
        desc = "SubFlow — Phụ đề & Thuyết minh AI trực tiếp theo từng ứng dụng"

        try:
            # 1) Install core Python packages
            if self.var_deps.get() and REQ_FILE.exists():
                self.root.after(0, lambda: self._log("1/3 Đang cài thư viện AI từ requirements.txt..."))
                proc = subprocess.run(
                    [py_exe, "-m", "pip", "install", "-r", str(REQ_FILE)],
                    capture_output=True,
                    text=True,
                    creationflags=0x08000000,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout or "").strip().splitlines()
                    raise RuntimeError(f"Lỗi pip install: {err[-1] if err else 'Unknown'}")
                self.root.after(0, lambda: self._log("    ✔ Đã cài đặt xong thư viện AI."))

            # 2) Optional NVIDIA CUDA acceleration
            if self.var_cuda.get():
                self.root.after(0, lambda: self._log("2/3 Đang cài thư viện GPU NVIDIA CUDA (cuBLAS/cuDNN)..."))
                proc_cu = subprocess.run(
                    [py_exe, "-m", "pip", "install", "nvidia-cublas-cu12", "nvidia-cudnn-cu12"],
                    capture_output=True,
                    text=True,
                    creationflags=0x08000000,
                )
                if proc_cu.returncode == 0:
                    self.root.after(0, lambda: self._log("    ✔ Đã kích hoạt tăng tốc GPU CUDA."))
                else:
                    self.root.after(0, lambda: self._log("    ⚠ Bỏ qua GPU CUDA (sẽ dùng chế độ CPU ổn định)."))

            # Icon path
            icon = str(ICON_PATH) if ICON_PATH.exists() else pyw

            # 3) Create Windows shortcuts
            self.root.after(0, lambda: self._log("3/3 Đang tạo biểu tượng ứng dụng Windows..."))
            created = []
            if self.var_desktop.get():
                _create_shortcut(_desktop_lnk(), pyw, args, work_dir, icon, desc)
                created.append("Desktop")
            if self.var_startmenu.get():
                _create_shortcut(_start_menu_lnk(), pyw, args, work_dir, icon, desc)
                created.append("Start Menu")
            if self.var_startup.get():
                _create_shortcut(_startup_lnk(), pyw, args, work_dir, icon, desc)
                created.append("Startup")

            summary = ", ".join(created) if created else "Thư mục hiện tại"
            # Force Windows Explorer to refresh desktop/start-menu shortcut icons immediately
            try:
                ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
            except Exception:
                pass
            self.root.after(0, lambda s=summary: self._on_install_done(True, f"Đã cài đặt SubFlow thành công ({s})!"))
        except Exception as exc:
            self.root.after(0, lambda e=str(exc): self._on_install_done(False, e))

    def _on_install_done(self, ok: bool, msg: str) -> None:
        self._installing = False
        self.install_btn.configure(state="normal", text="⬇  Cài đặt ứng dụng SubFlow")
        if ok:
            self._log(f"✅ {msg}")
            messagebox.showinfo("Cài đặt thành công", f"{msg}\n\nBạn có thể nhấn '▶ Mở SubFlow ngay' để sử dụng!")
        else:
            self._log(f"❌ Lỗi: {msg}")
            messagebox.showerror("Lỗi cài đặt", msg)

    def _uninstall(self) -> None:
        removed = []
        for label, path in [("Desktop", _desktop_lnk()), ("Start Menu", _start_menu_lnk()), ("Startup", _startup_lnk())]:
            if path.exists():
                try:
                    path.unlink()
                    removed.append(label)
                except Exception:
                    pass
        if removed:
            self._log(f"🗑 Đã gỡ biểu tượng tại: {', '.join(removed)}.")
            messagebox.showinfo("Đã gỡ cài đặt", f"Đã gỡ SubFlow khỏi: {', '.join(removed)}.")
        else:
            messagebox.showinfo("Thông báo", "Không tìm thấy biểu tượng SubFlow nào để gỡ.")

    def _launch_app(self) -> None:
        pyw = _find_pythonw()
        subprocess.Popen([pyw, str(APP_SCRIPT)], cwd=str(APP_DIR))
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    SubFlowInstaller().run()
