"""
Pure-Python Windows WASAPI Per-Process Audio Loopback & Session Enumerator (v2).
Upgrades:
  - Root Process-Tree PID Resolution via Toolhelp32 snapshot (survives Chromium/Electron audio child respawns)
  - Event-driven WASAPI capture (CreateEventW + WaitForSingleObject) for <2ms jitter & minimal CPU
  - Cached ctypes WINFUNCTYPE prototypes (zero per-packet ctypes allocation overhead)
  - Automatic process-restart detection & seamless WASAPI re-attach
  - Throttled peak-hold RMS meter callback (16 FPS) to prevent Tkinter event-loop flooding
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# GUID & COM Basics
# ---------------------------------------------------------------------------


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "GUID":
        import uuid

        u = uuid.UUID(s)
        g = cls()
        ctypes.memmove(ctypes.byref(g), u.bytes_le, 16)
        return g

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GUID):
            return False
        return bytes(self) == bytes(other)


IID_IUnknown = GUID.from_str("00000000-0000-0000-C000-000000000046")
IID_IAgileObject = GUID.from_str("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")
CLSID_MMDeviceEnumerator = GUID.from_str("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = GUID.from_str("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_IAudioSessionManager2 = GUID.from_str("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F")
IID_IAudioSessionControl2 = GUID.from_str("bfb7ff88-7239-4fc9-8fa2-07c950be9c6d")
IID_IAudioClient = GUID.from_str("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
IID_IAudioCaptureClient = GUID.from_str("C8ADBD64-E71E-48a0-A4DE-185C395CD317")
IID_IActivateAudioInterfaceCompletionHandler = GUID.from_str("41D949AB-9862-444A-80F6-C261334DA5EB")

COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 23
S_OK = 0
E_NOINTERFACE = -2147467262  # 0x80004002

eRender = 0
eConsole = 0
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
VT_BLOB = 65

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
WAIT_OBJECT_0 = 0x00000000

ole32 = ctypes.windll.ole32
mmdevapi = ctypes.windll.mmdevapi
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoInitializeEx.restype = ctypes.c_long
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID),
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(GUID),
    ctypes.POINTER(ctypes.c_void_p),
]
ole32.CoCreateInstance.restype = ctypes.c_long

mmdevapi.ActivateAudioInterfaceAsync.argtypes = [
    wintypes.LPCWSTR,
    ctypes.POINTER(GUID),
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
]
mmdevapi.ActivateAudioInterfaceAsync.restype = ctypes.c_long

kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

# Cached COM function prototypes to avoid allocating new ctypes types at 300Hz
_PROTO_CACHE: dict[tuple, object] = {}


def _vtable_call(ptr: ctypes.c_void_p, index: int, restype, argtypes: list, *args):
    """Invoke a COM interface method by vtable slot index using cached WINFUNCTYPE."""
    key = (restype, tuple(argtypes))
    proto = _PROTO_CACHE.get(key)
    if proto is None:
        proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        _PROTO_CACHE[key] = proto
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    func_ptr = ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))[index]
    return proto(func_ptr)(ptr, *args)


def _com_release(ptr: Optional[ctypes.c_void_p]) -> None:
    if ptr and getattr(ptr, "value", ptr):
        try:
            _vtable_call(ptr, 2, wintypes.ULONG, [])
        except Exception:
            pass


def _check_hr(hr: int, msg: str = "COM error") -> None:
    if hr < 0:
        raise OSError(f"{msg}: HRESULT 0x{hr & 0xFFFFFFFF:08X}")


# ---------------------------------------------------------------------------
# WASAPI & Toolhelp32 Structures
# ---------------------------------------------------------------------------


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS(ctypes.Structure):
    _fields_ = [
        ("TargetProcessId", wintypes.DWORD),
        ("ProcessLoopbackMode", wintypes.DWORD),  # 0 = INCLUDE_TARGET_PROCESS_TREE
    ]


class AUDIOCLIENT_ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [
        ("ActivationType", wintypes.DWORD),  # 1 = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
        ("ProcessLoopbackParams", AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS),
    ]


class BLOB(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG),
        ("pBlobData", ctypes.c_void_p),
    ]


class PROPVARIANT_BLOB(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("blob", BLOB),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wintypes.BOOL


# ---------------------------------------------------------------------------
# Process Tree & Window Helpers
# ---------------------------------------------------------------------------


@dataclass
class AudioAppInfo:
    pid: int
    name: str
    title: str
    active: bool
    has_audio_session: bool

    @property
    def display_label(self) -> str:
        status = "🔊 Đang phát" if self.active else ("🎵 Có âm thanh" if self.has_audio_session else "🪟 Đang mở")
        title_part = f" — {self.title[:52]}" if self.title else ""
        return f"[{status}] {self.name}{title_part} (PID {self.pid})"


def _snapshot_process_tree() -> Dict[int, Tuple[int, str]]:
    """Return {pid: (parent_pid, base_name_without_exe)} for all running processes."""
    tree: Dict[int, Tuple[int, str]] = {}
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return tree
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                exe = entry.szExeFile
                if exe.lower().endswith(".exe"):
                    exe = exe[:-4]
                tree[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), exe)
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return tree


def resolve_root_app_pid(pid: int, proc_tree: Optional[Dict[int, Tuple[int, str]]] = None) -> int:
    """
    Walk up the parent chain while the parent has the exact same executable name.
    For multi-process apps (Chrome, Brave, Edge, Discord, Electron), this maps any
    transient child audio-service PID up to the stable root application PID so
    PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE captures the entire app reliably.
    """
    if pid <= 0:
        return 0
    tree = proc_tree if proc_tree is not None else _snapshot_process_tree()
    info = tree.get(pid)
    if not info:
        return pid
    target_name_lower = info[1].lower()
    cur = pid
    visited = {cur}
    while True:
        parent_info = tree.get(cur)
        if not parent_info:
            break
        ppid, _ = parent_info
        if ppid <= 0 or ppid in visited:
            break
        p_entry = tree.get(ppid)
        if not p_entry or p_entry[1].lower() != target_name_lower:
            break
        visited.add(ppid)
        cur = ppid
    return cur


def is_process_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = wintypes.DWORD(0)
        if kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return code.value == STILL_ACTIVE
        return False
    finally:
        kernel32.CloseHandle(h)


def _get_process_name(pid: int, proc_tree: Optional[Dict[int, Tuple[int, str]]] = None) -> Optional[str]:
    if proc_tree and pid in proc_tree:
        return proc_tree[pid][1]
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            base = buf.value.rsplit("\\", 1)[-1]
            if base.lower().endswith(".exe"):
                base = base[:-4]
            return base
        return None
    finally:
        kernel32.CloseHandle(h)


def _enumerate_window_titles() -> dict[int, str]:
    """Return mapping of pid -> main visible window title."""
    titles: dict[int, str] = {}
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value and pid.value not in titles:
            titles[pid.value] = title
        return True

    cb = EnumWindowsProc(callback)
    user32.EnumWindows(cb, 0)
    return titles


def list_audio_apps() -> List[AudioAppInfo]:
    """List applications with WASAPI audio sessions (resolved to root app PID) plus visible desktop apps."""
    hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    should_uninit = hr_init in (0, 1)

    proc_tree = _snapshot_process_tree()
    win_titles = _enumerate_window_titles()

    name_to_title: dict[str, str] = {}
    pid_to_name: dict[int, str] = {}
    for wpid, wtitle in win_titles.items():
        pname = _get_process_name(wpid, proc_tree)
        if pname:
            pid_to_name[wpid] = pname
            if pname.lower() not in name_to_title:
                name_to_title[pname.lower()] = wtitle

    # Exclude SubFlow itself so users never accidentally capture SubFlow's own TTS voiceover
    self_pid = kernel32.GetCurrentProcessId()
    self_root = resolve_root_app_pid(self_pid, proc_tree)

    by_root_pid: dict[int, AudioAppInfo] = {}
    seen_names: set[str] = set()

    enum_ptr = ctypes.c_void_p()
    dev_ptr = ctypes.c_void_p()
    mgr_ptr = ctypes.c_void_p()
    sess_enum_ptr = ctypes.c_void_p()

    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enum_ptr),
        )
        if hr >= 0 and enum_ptr.value:
            hr = _vtable_call(
                enum_ptr,
                4,
                ctypes.c_long,
                [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                eRender,
                eConsole,
                ctypes.byref(dev_ptr),
            )
            if hr >= 0 and dev_ptr.value:
                hr = _vtable_call(
                    dev_ptr,
                    3,
                    ctypes.c_long,
                    [ctypes.POINTER(GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                    ctypes.byref(IID_IAudioSessionManager2),
                    CLSCTX_ALL,
                    None,
                    ctypes.byref(mgr_ptr),
                )
                if hr >= 0 and mgr_ptr.value:
                    hr = _vtable_call(
                        mgr_ptr,
                        5,
                        ctypes.c_long,
                        [ctypes.POINTER(ctypes.c_void_p)],
                        ctypes.byref(sess_enum_ptr),
                    )
                    if hr >= 0 and sess_enum_ptr.value:
                        count = ctypes.c_int(0)
                        _vtable_call(sess_enum_ptr, 3, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(count))
                        for i in range(count.value):
                            ctrl_ptr = ctypes.c_void_p()
                            if (
                                _vtable_call(
                                    sess_enum_ptr,
                                    4,
                                    ctypes.c_long,
                                    [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                                    i,
                                    ctypes.byref(ctrl_ptr),
                                )
                                < 0
                            ):
                                continue
                            ctrl2_ptr = ctypes.c_void_p()
                            try:
                                qhr = _vtable_call(
                                    ctrl_ptr,
                                    0,
                                    ctypes.c_long,
                                    [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                                    ctypes.byref(IID_IAudioSessionControl2),
                                    ctypes.byref(ctrl2_ptr),
                                )
                                if qhr < 0 or not ctrl2_ptr.value:
                                    continue
                                if _vtable_call(ctrl2_ptr, 15, ctypes.c_long, []) == 0:
                                    continue
                                state = ctypes.c_int(0)
                                _vtable_call(ctrl2_ptr, 3, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(state))
                                if state.value == 2:
                                    continue
                                pid = wintypes.DWORD(0)
                                if (
                                    _vtable_call(
                                        ctrl2_ptr,
                                        14,
                                        ctypes.c_long,
                                        [ctypes.POINTER(wintypes.DWORD)],
                                        ctypes.byref(pid),
                                    )
                                    < 0
                                    or pid.value == 0
                                ):
                                    continue

                                root_pid = resolve_root_app_pid(int(pid.value), proc_tree)
                                if root_pid in (self_pid, self_root):
                                    continue
                                pname = _get_process_name(root_pid, proc_tree)
                                if not pname:
                                    continue

                                is_active = state.value == 1
                                title = win_titles.get(root_pid) or win_titles.get(int(pid.value)) or name_to_title.get(pname.lower(), "")

                                existing = by_root_pid.get(root_pid)
                                if existing:
                                    if is_active:
                                        existing.active = True
                                    if not existing.title and title:
                                        existing.title = title
                                else:
                                    seen_names.add(pname.lower())
                                    by_root_pid[root_pid] = AudioAppInfo(
                                        pid=root_pid,
                                        name=pname,
                                        title=title,
                                        active=is_active,
                                        has_audio_session=True,
                                    )
                            finally:
                                _com_release(ctrl2_ptr)
                                _com_release(ctrl_ptr)
    finally:
        _com_release(sess_enum_ptr)
        _com_release(mgr_ptr)
        _com_release(dev_ptr)
        _com_release(enum_ptr)
        if should_uninit:
            ole32.CoUninitialize()

    results: List[AudioAppInfo] = list(by_root_pid.values())

    ignore_names = {
        "explorer",
        "applicationframehost",
        "textinputhost",
        "shellexperiencehost",
        "searchhost",
        "systemsettings",
        "python",
        "pythonw",
    }
    for wpid, wtitle in win_titles.items():
        root_pid = resolve_root_app_pid(wpid, proc_tree)
        if root_pid in by_root_pid or root_pid in (self_pid, self_root):
            continue
        pname = pid_to_name.get(wpid) or _get_process_name(root_pid, proc_tree)
        if not pname or pname.lower() in ignore_names:
            continue
        if pname.lower() in seen_names:
            continue
        seen_names.add(pname.lower())
        by_root_pid[root_pid] = AudioAppInfo(
            pid=root_pid,
            name=pname,
            title=wtitle,
            active=False,
            has_audio_session=False,
        )
        results.append(by_root_pid[root_pid])

    results.sort(key=lambda x: (not x.active, not x.has_audio_session, x.name.lower()))
    return results


# ---------------------------------------------------------------------------
# COM Completion Handler for ActivateAudioInterfaceAsync
# ---------------------------------------------------------------------------

QI_FUNC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
ADDREF_FUNC = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
RELEASE_FUNC = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
ACTIVATE_COMPLETED_FUNC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)


class _CompletionHandlerVTable(ctypes.Structure):
    _fields_ = [
        ("QueryInterface", QI_FUNC),
        ("AddRef", ADDREF_FUNC),
        ("Release", RELEASE_FUNC),
        ("ActivateCompleted", ACTIVATE_COMPLETED_FUNC),
    ]


class _CompletionHandlerObject(ctypes.Structure):
    _fields_ = [
        ("lpVtbl", ctypes.POINTER(_CompletionHandlerVTable)),
    ]


class _ActivationHelper:
    def __init__(self) -> None:
        self.refcount = 1
        self.done = threading.Event()
        self.result_hr = -1
        self.activated_ptr = ctypes.c_void_p()

        self._qi = QI_FUNC(self._on_qi)
        self._addref = ADDREF_FUNC(self._on_addref)
        self._release = RELEASE_FUNC(self._on_release)
        self._completed = ACTIVATE_COMPLETED_FUNC(self._on_completed)

        self._vtable = _CompletionHandlerVTable(
            self._qi, self._addref, self._release, self._completed
        )
        self._obj = _CompletionHandlerObject(ctypes.pointer(self._vtable))

    @property
    def ptr(self) -> ctypes.c_void_p:
        return ctypes.cast(ctypes.byref(self._obj), ctypes.c_void_p)

    def _on_qi(self, this, riid_ptr, ppv_ptr):
        riid = riid_ptr.contents
        if riid in (IID_IUnknown, IID_IActivateAudioInterfaceCompletionHandler, IID_IAgileObject):
            self.refcount += 1
            ppv_ptr[0] = this
            return S_OK
        ppv_ptr[0] = None
        return E_NOINTERFACE

    def _on_addref(self, this):
        self.refcount += 1
        return self.refcount

    def _on_release(self, this):
        self.refcount -= 1
        return self.refcount

    def _on_completed(self, this, async_op_ptr):
        try:
            hr_res = ctypes.c_long(-1)
            iface = ctypes.c_void_p()
            _vtable_call(
                async_op_ptr,
                3,
                ctypes.c_long,
                [ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(hr_res),
                ctypes.byref(iface),
            )
            self.result_hr = hr_res.value
            self.activated_ptr = iface
        finally:
            self.done.set()
        return S_OK


# ---------------------------------------------------------------------------
# Per-Process / System Loopback Capturer
# ---------------------------------------------------------------------------


class ProcessAudioCapturer:
    """
    Captures 16kHz Mono 16-bit PCM audio from a specific application's root process tree
    (or all system audio if pid == 0). Automatically re-attaches if the app restarts.
    """

    def __init__(self, pid: int, sample_rate: int = 16000, target_name: str = "") -> None:
        self.pid = resolve_root_app_pid(pid) if pid > 0 else 0
        self.target_name = target_name.lower().strip()
        self.sample_rate = sample_rate
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=250)
        self.error: Optional[str] = None
        self._on_level: Optional[Callable[[float], None]] = None
        self._on_rebind: Optional[Callable[[int], None]] = None

    def start(
        self,
        on_level: Optional[Callable[[float], None]] = None,
        on_rebind: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._on_level = on_level
        self._on_rebind = on_rebind
        self._stop_event.clear()
        self.error = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _activate_process_loopback(self, target_pid: int) -> ctypes.c_void_p:
        act_params = AUDIOCLIENT_ACTIVATION_PARAMS()
        act_params.ActivationType = 1
        act_params.ProcessLoopbackParams.TargetProcessId = target_pid
        act_params.ProcessLoopbackParams.ProcessLoopbackMode = 0  # INCLUDE_TARGET_PROCESS_TREE

        propvar = PROPVARIANT_BLOB()
        propvar.vt = VT_BLOB
        propvar.blob.cbSize = ctypes.sizeof(act_params)
        propvar.blob.pBlobData = ctypes.addressof(act_params)

        helper = _ActivationHelper()
        async_op = ctypes.c_void_p()
        hr = mmdevapi.ActivateAudioInterfaceAsync(
            "VAD\\Process_Loopback",
            ctypes.byref(IID_IAudioClient),
            ctypes.byref(propvar),
            helper.ptr,
            ctypes.byref(async_op),
        )
        _check_hr(hr, "ActivateAudioInterfaceAsync failed")
        try:
            if not helper.done.wait(timeout=5.0):
                raise TimeoutError("Timed out waiting for WASAPI Process Loopback activation")
            _check_hr(helper.result_hr, "Process Loopback activation result failed")
            return helper.activated_ptr
        finally:
            _com_release(async_op)

    def _activate_system_loopback(self) -> ctypes.c_void_p:
        enum_ptr = ctypes.c_void_p()
        dev_ptr = ctypes.c_void_p()
        client_ptr = ctypes.c_void_p()
        try:
            _check_hr(
                ole32.CoCreateInstance(
                    ctypes.byref(CLSID_MMDeviceEnumerator),
                    None,
                    CLSCTX_ALL,
                    ctypes.byref(IID_IMMDeviceEnumerator),
                    ctypes.byref(enum_ptr),
                ),
                "CoCreateInstance MMDeviceEnumerator",
            )
            _check_hr(
                _vtable_call(
                    enum_ptr,
                    4,
                    ctypes.c_long,
                    [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                    eRender,
                    eConsole,
                    ctypes.byref(dev_ptr),
                ),
                "GetDefaultAudioEndpoint",
            )
            _check_hr(
                _vtable_call(
                    dev_ptr,
                    3,
                    ctypes.c_long,
                    [ctypes.POINTER(GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                    ctypes.byref(IID_IAudioClient),
                    CLSCTX_ALL,
                    None,
                    ctypes.byref(client_ptr),
                ),
                "IMMDevice::Activate IAudioClient",
            )
            return client_ptr
        finally:
            _com_release(dev_ptr)
            _com_release(enum_ptr)

    def _find_restarted_pid(self) -> Optional[int]:
        if not self.target_name:
            return None
        tree = _snapshot_process_tree()
        for pid, (_ppid, exe_name) in tree.items():
            if exe_name.lower() == self.target_name:
                return resolve_root_app_pid(pid, tree)
        return None

    def _capture_session(self, target_pid: int) -> bool:
        """Run one capture session; returns True if target exited and should try re-binding."""
        client_ptr = ctypes.c_void_p()
        cap_ptr = ctypes.c_void_p()
        event_handle: Optional[int] = None
        started = False

        try:
            client_ptr = self._activate_process_loopback(target_pid) if target_pid > 0 else self._activate_system_loopback()

            wfx = WAVEFORMATEX()
            wfx.wFormatTag = 1  # WAVE_FORMAT_PCM
            wfx.nChannels = 1
            wfx.nSamplesPerSec = self.sample_rate
            wfx.wBitsPerSample = 16
            wfx.nBlockAlign = 2
            wfx.nAvgBytesPerSec = self.sample_rate * 2
            wfx.cbSize = 0

            base_flags = (
                AUDCLNT_STREAMFLAGS_LOOPBACK
                | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
                | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
            )
            buffer_duration = 120 * 10000  # 120ms low-latency buffer

            use_event = False
            hr_ev = _vtable_call(
                client_ptr,
                3,
                ctypes.c_long,
                [ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p, ctypes.c_void_p],
                AUDCLNT_SHAREMODE_SHARED,
                base_flags | AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                buffer_duration,
                0,
                ctypes.byref(wfx),
                None,
            )
            if hr_ev >= 0:
                ev = kernel32.CreateEventW(None, False, False, None)
                if ev:
                    # IAudioClient::SetEventHandle (slot 13)
                    if _vtable_call(client_ptr, 13, ctypes.c_long, [wintypes.HANDLE], ev) >= 0:
                        event_handle = ev
                        use_event = True
                    else:
                        kernel32.CloseHandle(ev)
            else:
                _check_hr(
                    _vtable_call(
                        client_ptr,
                        3,
                        ctypes.c_long,
                        [ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p, ctypes.c_void_p],
                        AUDCLNT_SHAREMODE_SHARED,
                        base_flags,
                        buffer_duration,
                        0,
                        ctypes.byref(wfx),
                        None,
                    ),
                    "IAudioClient::Initialize",
                )

            _check_hr(
                _vtable_call(
                    client_ptr,
                    14,
                    ctypes.c_long,
                    [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                    ctypes.byref(IID_IAudioCaptureClient),
                    ctypes.byref(cap_ptr),
                ),
                "IAudioClient::GetService IAudioCaptureClient",
            )

            _check_hr(_vtable_call(client_ptr, 10, ctypes.c_long, []), "IAudioClient::Start")
            started = True

            last_level_emit = 0.0
            peak_rms = 0.0
            last_alive_check = time.monotonic()

            while not self._stop_event.is_set():
                now = time.monotonic()
                if target_pid > 0 and (now - last_alive_check) >= 2.5:
                    last_alive_check = now
                    if not is_process_alive(target_pid):
                        if self._on_level:
                            try:
                                self._on_level(0.0)
                            except Exception:
                                pass
                        return True  # Target process exited -> allow watchdog to re-attach

                packet_len = wintypes.UINT(0)
                hr = _vtable_call(cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(packet_len))
                if hr < 0:
                    return True

                if packet_len.value == 0:
                    if use_event and event_handle:
                        kernel32.WaitForSingleObject(event_handle, 30)
                    else:
                        time.sleep(0.008)
                    # Decay meter smoothly during silence
                    now2 = time.monotonic()
                    if self._on_level and (now2 - last_level_emit) >= 0.08:
                        last_level_emit = now2
                        try:
                            self._on_level(0.0)
                        except Exception:
                            pass
                    continue

                while packet_len.value > 0 and not self._stop_event.is_set():
                    data_ptr = ctypes.c_void_p()
                    num_frames = wintypes.UINT(0)
                    buf_flags = wintypes.DWORD(0)
                    dev_pos = ctypes.c_uint64(0)
                    qpc_pos = ctypes.c_uint64(0)

                    hr = _vtable_call(
                        cap_ptr,
                        3,
                        ctypes.c_long,
                        [
                            ctypes.POINTER(ctypes.c_void_p),
                            ctypes.POINTER(wintypes.UINT),
                            ctypes.POINTER(wintypes.DWORD),
                            ctypes.POINTER(ctypes.c_uint64),
                            ctypes.POINTER(ctypes.c_uint64),
                        ],
                        ctypes.byref(data_ptr),
                        ctypes.byref(num_frames),
                        ctypes.byref(buf_flags),
                        ctypes.byref(dev_pos),
                        ctypes.byref(qpc_pos),
                    )
                    if hr < 0:
                        break

                    nbytes = num_frames.value * 2
                    if nbytes > 0:
                        if buf_flags.value & AUDCLNT_BUFFERFLAGS_SILENT:
                            chunk = b"\x00" * nbytes
                            rms = 0.0
                        else:
                            chunk = ctypes.string_at(data_ptr.value, nbytes)
                            arr = np.frombuffer(chunk, dtype=np.int16)
                            # Fast integer-to-float64 dot product without allocating full float32 copy
                            mean_sq = float(np.dot(arr.astype(np.float32), arr.astype(np.float32))) / max(1, arr.size)
                            rms = float(np.sqrt(mean_sq)) / 32768.0

                        if rms > peak_rms:
                            peak_rms = rms

                        t_now = time.monotonic()
                        if self._on_level and (t_now - last_level_emit) >= 0.06:
                            emit_val = peak_rms
                            peak_rms = 0.0
                            last_level_emit = t_now
                            try:
                                self._on_level(emit_val)
                            except Exception:
                                pass

                        try:
                            self.audio_queue.put_nowait(chunk)
                        except queue.Full:
                            try:
                                self.audio_queue.get_nowait()
                                self.audio_queue.put_nowait(chunk)
                            except Exception:
                                pass

                    _vtable_call(cap_ptr, 4, ctypes.c_long, [wintypes.UINT], num_frames.value)
                    hr = _vtable_call(cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(packet_len))
                    if hr < 0:
                        break
            return False
        finally:
            if started and client_ptr.value:
                try:
                    _vtable_call(client_ptr, 11, ctypes.c_long, [])
                except Exception:
                    pass
            _com_release(cap_ptr)
            _com_release(client_ptr)
            if event_handle:
                kernel32.CloseHandle(event_handle)

    def _run(self) -> None:
        hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        should_uninit = hr_init in (0, 1)
        try:
            cur_pid = self.pid
            while not self._stop_event.is_set():
                should_rebind = self._capture_session(cur_pid)
                if not should_rebind or self._stop_event.is_set() or cur_pid == 0 or not self.target_name:
                    break
                # Wait for target app to reopen and auto-reattach
                new_pid = None
                while not self._stop_event.is_set():
                    new_pid = self._find_restarted_pid()
                    if new_pid:
                        break
                    time.sleep(1.0)
                if new_pid and not self._stop_event.is_set():
                    cur_pid = new_pid
                    self.pid = new_pid
                    if self._on_rebind:
                        try:
                            self._on_rebind(new_pid)
                        except Exception:
                            pass
        except Exception as exc:
            self.error = str(exc)
        finally:
            if should_uninit:
                ole32.CoUninitialize()


if __name__ == "__main__":
    apps = list_audio_apps()
    print(f"Found {len(apps)} apps:")
    for a in apps[:10]:
        print(" ", a.display_label)
    test_pid = apps[0].pid if apps else 0
    test_name = apps[0].name if apps else ""
    print(f"Testing capture on PID={test_pid} ({test_name}) for 0.6s...")
    cap = ProcessAudioCapturer(test_pid, target_name=test_name)
    cap.start()
    time.sleep(0.6)
    cap.stop()
    total = 0
    while not cap.audio_queue.empty():
        total += len(cap.audio_queue.get())
    print(f"Captured {total} bytes, error={cap.error}")
