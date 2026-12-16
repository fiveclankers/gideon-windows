#!/usr/bin/env python3
"""Windows native utilities for Gideon and Codex.

Provides zero-bloat CLI + importable helpers for:
- ``agy-status``: Read the latest Antigravity ``transcript.jsonl`` in < 5 ms (0 MB RAM).
- ``screenshot``: Capture the active display frame on-demand via ``mss``.
- ``launch``: Launch desktop apps, URIs, and Start Menu / Desktop shortcuts.
- ``audio``: Core Audio volume/mute/mic via ``pycaw`` + Win32 media key fallback.
- ``is_fullscreen_active`` / ``get_active_window_info``: Foreground window metadata.
- ``get_clipboard_text`` / ``copy_to_clipboard`` / ``paste_text``: Fast Win32 clipboard & auto-paste.
- ``everything_search``: Native Win32 ``WM_COPYDATA`` IPC search against Everything.
- ``nectarlink_do`` / ``get_recent_notifications`` / ``ring_phone``: NectarLink CLI bridge.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Optional

BRAIN_DIR = Path(
    os.environ.get(
        "GIDEON_AGY_BRAIN_DIR",
        str(Path.home() / ".gemini" / "antigravity" / "brain"),
    )
).expanduser()
CAPTURES_DIR = (
    Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    / "gideon-win"
    / "captures"
)

APP_MAP: dict[str, str] = {
    "obsidian": "obsidian://open?vault=Obsidian%20Vault",
    "notes": "obsidian://open?vault=Obsidian%20Vault",
    "foobar": "foobar2000",
    "foobar2000": "foobar2000",
    "chrome": "chrome",
    "google chrome": "chrome",
    "brave": "brave",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "opencode": r"C:\Users\cat\AppData\Local\Programs\@opencodedesktop\OpenCode.exe",
    "open code": r"C:\Users\cat\AppData\Local\Programs\@opencodedesktop\OpenCode.exe",
    "code": "code",
    "vscode": "code",
    "terminal": "wt",
    "windows terminal": "wt",
    "powershell": "powershell",
    "cmd": "cmd",
    "notepad": "notepad",
    "calculator": "calc",
    "calc": "calc",
    "task manager": "taskmgr",
    "taskmgr": "taskmgr",
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "explorer": "explorer",
    "file explorer": "explorer",
    "steam": "steam://",
    "discord": "discord://",
    "spotify": "spotify:",
    "antigravity": str(Path.home() / "Desktop" / "Antigravity.lnk"),
    "t3": str(Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "T3 Code (Nightly).lnk"),
    "t3 code": str(Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "T3 Code (Nightly).lnk"),
}

_SEARCH_DIRS = [
    Path.home() / "Desktop",
    Path.home() / "Desktop" / "Games",
    Path.home() / "Desktop" / "Tools",
    Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
]


# ---------------------------------------------------------------------------
# Fullscreen & Active Window detection (Win32 ctypes, < 2 ms)
# ---------------------------------------------------------------------------

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
_INPUT_KEYBOARD = 1
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_VK_CONTROL = 0x11
_VK_V = 0x56
_RELEASE_MODIFIER_VKS = (0xA5, 0xA1, 0xA4, 0xA0, 0x5B, 0x5C)  # RMENU, RSHIFT, LMENU, LSHIFT, LWIN, RWIN
_EXTENDED_VKS = frozenset({0xA5, 0xA3, 0x5B, 0x5C})
_WM_CLOSE = 0x0010
_WM_COPYDATA = 0x004A
_SW_MAXIMIZE = 3
_SW_MINIMIZE = 6
_SW_RESTORE = 9
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_GW_OWNER = 4
_HWND_MESSAGE = wintypes.HWND(-3)
_QS_ALLINPUT = 0x04FF
_PM_REMOVE = 0x0001
_SMTO_ABORTIFHUNG = 0x0002

_PROTECTED_WINDOW_CLASSES = frozenset({
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "GideonHudWindow",
    "Windhawk.DynamicIslandForWindows",
})
_PROTECTED_WINDOW_CLASSES_CF = frozenset(c.casefold() for c in _PROTECTED_WINDOW_CLASSES)

_WINDOW_TARGET_ALIASES: dict[str, tuple[str, ...]] = {
    "vs code": ("visual studio code", "code.exe"),
    "vscode": ("visual studio code", "code.exe"),
    "visual studio code": ("visual studio code", "code.exe"),
    "ego": ("ego", "ego.exe", "ego-browser.exe", "ego-lite"),
    "ego browser": ("ego", "ego.exe", "ego-browser.exe", "ego-lite"),
    "t3": ("t3 code", "t3 code (nightly).exe"),
    "t3 code": ("t3 code", "t3 code (nightly).exe"),
    "chrome": ("google chrome", "chrome.exe"),
    "google chrome": ("google chrome", "chrome.exe"),
    "edge": ("microsoft edge", "msedge.exe"),
    "microsoft edge": ("microsoft edge", "msedge.exe"),
    "terminal": ("windows terminal", "windowsterminal.exe"),
    "windows terminal": ("windows terminal", "windowsterminal.exe"),
    "explorer": ("file explorer", "explorer.exe"),
    "file explorer": ("file explorer", "explorer.exe"),
    "notepad": ("notepad", "notepad.exe"),
    "discord": ("discord", "discord.exe"),
    "spotify": ("spotify", "spotify.exe"),
    "obsidian": ("obsidian", "obsidian.exe"),
}

_EV_COPYDATA_QUERYW = 2
_EV_COPYDATA_QUERY2W = 18
_EV_REPLY_LISTW = 0x5131
_EV_REPLY_LIST2W = 0x5132

_EV_SORT_MAP: dict[str, int] = {
    "name_asc": 1,
    "name_desc": 2,
    "path_asc": 3,
    "path_desc": 4,
    "size_asc": 5,
    "size_desc": 6,
    "ext_asc": 7,
    "ext_desc": 8,
    "date_created_asc": 11,
    "date_created_desc": 12,
    "date_modified_asc": 13,
    "date_modified_desc": 14,
}

_WIN32_LOCK = threading.Lock()
_WIN32_INITIALIZED = False
_USER32: Any = None
_KERNEL32: Any = None
_EV_CLASS_NAME = "GideonEverythingIpcWindow"
_EV_CLASS_REGISTERED = False
_EV_WNDPROC_REF: Any = None
_EV_PENDING: dict[int, list[tuple[int, bytes]]] = {}

_SHORTCUT_CACHE_TTL_S = 120.0
_SHORTCUT_CACHE_LOCK = threading.Lock()
_SHORTCUT_CACHE_DIRS_KEY: tuple[str, ...] = ()
_SHORTCUT_CACHE_TS: float = 0.0
_SHORTCUT_CACHE_ITEMS: list[Path] = []

DEFAULT_NECTARLINK_BIN = r"C:\Program Files\Nectarlink\nectarlink-agent.exe"
DEFAULT_NECTARLINK_AGENT = "my-agent"
_NECTARLINK_DENY_CODES = ("CONFIRM_DENIED", "SCOPE_DENIED", "READ_ONLY", "AGENT_ACCESS_OFF")

_CAPTURE_PROTECT_LOCK = threading.Lock()
_CAPTURE_PROTECT_CHECKERS: list[Callable[[Path], bool]] = []


def register_capture_protect_checker(fn: Callable[[Path], bool]) -> None:
    """Register a callback that returns True when a capture path must not be rotated out."""
    with _CAPTURE_PROTECT_LOCK:
        if fn not in _CAPTURE_PROTECT_CHECKERS:
            _CAPTURE_PROTECT_CHECKERS.append(fn)


def _is_capture_protected(path: Path) -> bool:
    with _CAPTURE_PROTECT_LOCK:
        checkers = list(_CAPTURE_PROTECT_CHECKERS)
    for fn in checkers:
        try:
            if fn(path):
                return True
        except Exception:
            continue
    return False


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [
        ("dwData", ctypes.c_size_t),
        ("cbData", wintypes.DWORD),
        ("lpData", ctypes.c_void_p),
    ]


_LRESULT = ctypes.c_ssize_t
_WPARAM = ctypes.c_size_t
_LPARAM = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM)
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, _LPARAM)
_DWMAPI: Any = None
_DWMAPI_LOADED = False


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


def _win32():
    global _WIN32_INITIALIZED, _USER32, _KERNEL32
    if _WIN32_INITIALIZED:
        return _USER32, _KERNEL32
    with _WIN32_LOCK:
        if _WIN32_INITIALIZED:
            return _USER32, _KERNEL32
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wintypes.HWND
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetWindowRect.restype = wintypes.BOOL
        u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u32.MonitorFromWindow.restype = wintypes.HMONITOR
        u32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
        u32.GetMonitorInfoW.restype = wintypes.BOOL
        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL
        u32.BringWindowToTop.argtypes = [wintypes.HWND]
        u32.BringWindowToTop.restype = wintypes.BOOL
        u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
        u32.PostMessageW.restype = wintypes.BOOL
        u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.GetWindowLongW.restype = wintypes.LONG
        u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u32.GetWindow.restype = wintypes.HWND
        u32.EnumWindows.argtypes = [_WNDENUMPROC, _LPARAM]
        u32.EnumWindows.restype = wintypes.BOOL

        u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        u32.IsClipboardFormatAvailable.restype = wintypes.BOOL
        u32.OpenClipboard.argtypes = [wintypes.HWND]
        u32.OpenClipboard.restype = wintypes.BOOL
        u32.EmptyClipboard.argtypes = []
        u32.EmptyClipboard.restype = wintypes.BOOL
        u32.CloseClipboard.argtypes = []
        u32.CloseClipboard.restype = wintypes.BOOL
        u32.GetClipboardData.argtypes = [wintypes.UINT]
        u32.GetClipboardData.restype = wintypes.HANDLE
        u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u32.SetClipboardData.restype = wintypes.HANDLE
        u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u32.GetAsyncKeyState.restype = ctypes.c_short
        u32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
        u32.SendInput.restype = wintypes.UINT

        u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u32.FindWindowW.restype = wintypes.HWND
        u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
        u32.DefWindowProcW.restype = _LRESULT
        u32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        u32.RegisterClassExW.restype = wintypes.ATOM
        u32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
        ]
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.DestroyWindow.argtypes = [wintypes.HWND]
        u32.DestroyWindow.restype = wintypes.BOOL
        u32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
        ]
        u32.SendMessageTimeoutW.restype = _LRESULT
        u32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        u32.PeekMessageW.restype = wintypes.BOOL
        u32.MsgWaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, wintypes.DWORD]
        u32.MsgWaitForMultipleObjects.restype = wintypes.DWORD
        u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u32.TranslateMessage.restype = wintypes.BOOL
        u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u32.DispatchMessageW.restype = _LRESULT

        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k32.GlobalAlloc.restype = wintypes.HGLOBAL
        k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        k32.GlobalFree.restype = wintypes.HGLOBAL
        k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        k32.GlobalUnlock.restype = wintypes.BOOL
        k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k32.GetModuleHandleW.restype = wintypes.HMODULE

        _USER32 = u32
        _KERNEL32 = k32
        _WIN32_INITIALIZED = True
        return _USER32, _KERNEL32


def _is_hwnd_fullscreen(user32: Any, hwnd: int) -> bool:
    if not hwnd:
        return False
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    monitor = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    if not monitor:
        return False
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    if not user32.GetMonitorInfoW(monitor, ctypes.byref(mi)):
        return False
    mon = mi.rcMonitor
    cls_buf = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(hwnd, cls_buf, 64)
    if cls_buf.value in {"Progman", "WorkerW", "Shell_TrayWnd"}:
        return False
    return (
        rect.left <= mon.left
        and rect.top <= mon.top
        and rect.right >= mon.right
        and rect.bottom >= mon.bottom
    )


def is_fullscreen_active() -> bool:
    """Return True when the foreground window covers its entire monitor (games/video)."""
    try:
        user32, _kernel32 = _win32()
        hwnd = user32.GetForegroundWindow()
        return _is_hwnd_fullscreen(user32, hwnd)
    except Exception:
        return False


def _is_window_cloaked(hwnd: int) -> bool:
    global _DWMAPI, _DWMAPI_LOADED
    if not _DWMAPI_LOADED:
        _DWMAPI_LOADED = True
        try:
            dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
            dwm.DwmGetWindowAttribute.argtypes = [
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            dwm.DwmGetWindowAttribute.restype = ctypes.c_long
            _DWMAPI = dwm
        except Exception:
            _DWMAPI = None
    if _DWMAPI is None:
        return False
    try:
        cloaked = wintypes.DWORD(0)
        hr = _DWMAPI.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        return hr == 0 and bool(cloaked.value)
    except Exception:
        return False


def _get_window_class_name(user32: Any, hwnd: int) -> str:
    cls_buf = ctypes.create_unicode_buffer(128)
    try:
        length = int(user32.GetClassNameW(hwnd, cls_buf, 128) or 0)
    except Exception:
        return ""
    if length <= 0:
        return str(cls_buf.value or "")
    return str(cls_buf.value or "")


def _is_protected_window_class(cls_name: str) -> bool:
    return bool(cls_name) and cls_name.casefold() in _PROTECTED_WINDOW_CLASSES_CF


def _read_window_identity(user32: Any, kernel32: Any, hwnd: int) -> tuple[str, str, int, str]:
    length = int(user32.GetWindowTextLengthW(hwnd) or 0)
    title = ""
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    pid_val = int(pid.value)

    proc_name = ""
    if pid_val:
        hproc = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid_val)
        if hproc:
            try:
                pbuf = ctypes.create_unicode_buffer(512)
                psize = wintypes.DWORD(512)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(psize)):
                    proc_name = Path(pbuf.value).name
            finally:
                kernel32.CloseHandle(hproc)

    cls_name = _get_window_class_name(user32, hwnd)
    return title, proc_name, pid_val, cls_name


def get_active_window_info() -> dict[str, Any]:
    """Return foreground window title, executable name, PID, and fullscreen flag."""
    try:
        user32, kernel32 = _win32()
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return {"ok": True, "title": "", "process": "", "pid": 0, "fullscreen": False}

        title, proc_name, pid_val, _cls_name = _read_window_identity(user32, kernel32, hwnd)
        fullscreen = bool(_is_hwnd_fullscreen(user32, hwnd))
        return {
            "ok": True,
            "title": title,
            "process": proc_name,
            "pid": pid_val,
            "fullscreen": fullscreen,
        }
    except Exception as exc:
        return {
            "ok": False,
            "title": "",
            "process": "",
            "pid": 0,
            "fullscreen": False,
            "error": str(exc),
        }


def _enum_top_windows(
    user32: Any,
    kernel32: Any,
    *,
    include_protected: bool = False,
) -> list[dict[str, Any]]:
    windows: list[dict[str, Any]] = []

    def _on_window(hwnd: int, _lparam: int) -> bool:
        try:
            if not hwnd or not user32.IsWindowVisible(hwnd):
                return True
            cls_name = _get_window_class_name(user32, hwnd)
            is_protected = _is_protected_window_class(cls_name)
            if is_protected and not include_protected:
                return True

            if not is_protected:
                exstyle = int(user32.GetWindowLongW(hwnd, _GWL_EXSTYLE) or 0)
                is_app_win = bool(exstyle & _WS_EX_APPWINDOW)
                if (exstyle & _WS_EX_TOOLWINDOW) and not is_app_win:
                    return True
                owner = user32.GetWindow(hwnd, _GW_OWNER)
                if owner and not is_app_win:
                    return True

            title, proc_name, pid_val, _ = _read_window_identity(user32, kernel32, hwnd)
            if not title.strip() and not is_protected:
                return True
            if not is_protected and _is_window_cloaked(hwnd):
                return True

            windows.append(
                {
                    "hwnd": int(hwnd),
                    "title": title,
                    "process": proc_name,
                    "pid": pid_val,
                    "class": cls_name,
                    "minimized": bool(user32.IsIconic(hwnd)),
                    "protected": is_protected,
                }
            )
        except Exception:
            pass
        return True

    cb = _WNDENUMPROC(_on_window)
    user32.EnumWindows(cb, 0)
    return windows


def _match_window_target(windows: list[dict[str, Any]], target: str) -> Optional[dict[str, Any]]:
    cleaned = " ".join(str(target or "").split()).strip()
    cleaned = re.sub(r"^(?:the|my)\s+", "", cleaned, flags=re.I).strip()
    cleaned = re.sub(r"\s+window$", "", cleaned, flags=re.I).strip()
    if not cleaned:
        return None

    q = cleaned.casefold()
    q_compact = q.replace(" ", "")
    q_tokens = [tok for tok in re.split(r"[^a-z0-9]+", q) if tok]
    aliases = _WINDOW_TARGET_ALIASES.get(q, ())

    best_score = 0
    best_win: Optional[dict[str, Any]] = None
    for win in windows:
        title_cf = str(win.get("title") or "").casefold()
        proc_cf = str(win.get("process") or "").casefold()
        proc_stem = Path(proc_cf).stem if proc_cf else ""
        cls_cf = str(win.get("class") or "").casefold()

        score = 0
        if q in {title_cf, proc_cf, proc_stem, cls_cf}:
            score = 500
        elif aliases and any(
            al == proc_cf or al == proc_stem or al in title_cf or al in proc_cf
            for al in aliases
        ):
            score = 400
        elif q in title_cf or q in proc_cf or q in cls_cf:
            score = 300
        elif q_tokens and all(tok in f"{title_cf} {proc_cf} {cls_cf}" for tok in q_tokens):
            score = 200
        elif len(q_compact) >= 4 and q_compact in title_cf.replace(" ", ""):
            score = 100

        if score > best_score:
            best_score = score
            best_win = win

    return best_win


def _focus_hwnd(user32: Any, hwnd: int) -> None:
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, _SW_RESTORE)
    try:
        user32.BringWindowToTop(hwnd)
    except Exception:
        pass
    user32.SetForegroundWindow(hwnd)


def window_control(action: str, target: str = "") -> dict[str, Any]:
    """Execute instant native Win32 window controls (<15ms, no Codex)."""
    act = (action or "").strip().lower()
    if act == "focus":
        act = "switch"
    elif act == "min":
        act = "minimize"
    elif act == "max":
        act = "maximize"

    if act not in {"minimize", "maximize", "restore", "close", "switch", "list"}:
        return {"ok": False, "error": f"Unknown window action: {action}"}

    try:
        user32, kernel32 = _win32()
        clean_target = " ".join(str(target or "").split()).strip()

        if act == "list":
            windows = _enum_top_windows(user32, kernel32, include_protected=False)
            cleaned_list = [
                {
                    "hwnd": w["hwnd"],
                    "title": w["title"],
                    "process": w["process"],
                    "pid": w["pid"],
                    "minimized": w["minimized"],
                }
                for w in windows
            ]
            return {
                "ok": True,
                "action": "list",
                "count": len(cleaned_list),
                "windows": cleaned_list,
            }

        if act == "switch":
            windows = _enum_top_windows(user32, kernel32, include_protected=False)
            if clean_target:
                chosen = _match_window_target(windows, clean_target)
                if not chosen:
                    return {
                        "ok": False,
                        "action": "switch",
                        "error": f"No open window matching '{clean_target}'",
                    }
            else:
                fg_hwnd = int(user32.GetForegroundWindow() or 0)
                candidates = [
                    w for w in windows
                    if not w["minimized"] and w["hwnd"] != fg_hwnd
                ]
                if not candidates:
                    return {
                        "ok": False,
                        "action": "switch",
                        "error": "No other non-minimized window to switch to",
                    }
                chosen = candidates[0]

            _focus_hwnd(user32, int(chosen["hwnd"]))
            return {
                "ok": True,
                "action": "switch",
                "hwnd": int(chosen["hwnd"]),
                "title": chosen["title"],
                "process": chosen["process"],
            }

        # minimize / maximize / restore / close
        if clean_target:
            include_prot = act == "close"
            windows = _enum_top_windows(user32, kernel32, include_protected=include_prot)
            chosen = _match_window_target(windows, clean_target)
            if not chosen:
                return {
                    "ok": False,
                    "action": act,
                    "error": f"No open window matching '{clean_target}'",
                }
            hwnd = int(chosen["hwnd"])
            title = str(chosen["title"])
            proc_name = str(chosen["process"])
            cls_name = str(chosen["class"])
        else:
            hwnd = int(user32.GetForegroundWindow() or 0)
            if not hwnd:
                return {"ok": False, "action": act, "error": "No active foreground window"}
            title, proc_name, _pid_val, cls_name = _read_window_identity(user32, kernel32, hwnd)

        if act == "close":
            if _is_protected_window_class(cls_name):
                return {
                    "ok": False,
                    "action": "close",
                    "protected": True,
                    "class": cls_name,
                    "error": f"Refused to close protected system/HUD window ({cls_name})",
                }
            user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
        elif act == "minimize":
            user32.ShowWindow(hwnd, _SW_MINIMIZE)
        elif act == "maximize":
            user32.ShowWindow(hwnd, _SW_MAXIMIZE)
        elif act == "restore":
            user32.ShowWindow(hwnd, _SW_RESTORE)

        return {
            "ok": True,
            "action": act,
            "hwnd": hwnd,
            "title": title,
            "process": proc_name,
        }
    except Exception as exc:
        return {"ok": False, "action": act, "error": str(exc)}


# ---------------------------------------------------------------------------
# Clipboard & Auto-Paste (native Win32 CF_UNICODETEXT + SendInput)
# ---------------------------------------------------------------------------

def get_clipboard_text(max_chars: int = 2000) -> str:
    """Read CF_UNICODETEXT from the Windows clipboard safely without spawning PowerShell."""
    try:
        user32, kernel32 = _win32()
        if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return ""
        opened = False
        for attempt in range(4):
            if user32.OpenClipboard(None):
                opened = True
                break
            if attempt < 3:
                time.sleep(0.01)
        if not opened:
            return ""
        try:
            handle = user32.GetClipboardData(_CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                text = ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
        if max_chars and max_chars > 0:
            return text[:max_chars]
        return text
    except Exception:
        return ""


def copy_to_clipboard(text: str) -> dict[str, Any]:
    """Copy Unicode text to the Windows clipboard via CF_UNICODETEXT with lock retries."""
    payload = text if isinstance(text, str) else str(text or "")
    if not payload:
        return {"ok": False, "error": "Empty text", "chars": 0}
    try:
        user32, kernel32 = _win32()
    except Exception as exc:
        return {"ok": False, "error": f"Win32 clipboard unavailable: {exc}", "chars": len(payload)}

    opened = False
    for attempt in range(6):
        if user32.OpenClipboard(None):
            opened = True
            break
        if attempt < 5:
            time.sleep(0.015)
    if not opened:
        err = ctypes.get_last_error()
        return {"ok": False, "error": f"OpenClipboard failed (err={err})", "chars": len(payload)}

    hmem = None
    try:
        if not user32.EmptyClipboard():
            err = ctypes.get_last_error()
            return {"ok": False, "error": f"EmptyClipboard failed (err={err})", "chars": len(payload)}

        encoded = payload.encode("utf-16-le") + b"\x00\x00"
        hmem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
        if not hmem:
            err = ctypes.get_last_error()
            return {"ok": False, "error": f"GlobalAlloc failed (err={err})", "chars": len(payload)}

        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            err = ctypes.get_last_error()
            kernel32.GlobalFree(hmem)
            hmem = None
            return {"ok": False, "error": f"GlobalLock failed (err={err})", "chars": len(payload)}

        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hmem)

        if not user32.SetClipboardData(_CF_UNICODETEXT, hmem):
            err = ctypes.get_last_error()
            kernel32.GlobalFree(hmem)
            hmem = None
            return {"ok": False, "error": f"SetClipboardData failed (err={err})", "chars": len(payload)}

        # Windows owns hmem once SetClipboardData succeeds.
        hmem = None
        return {"ok": True, "action": "copied", "chars": len(payload), "text": payload}
    except Exception as exc:
        if hmem:
            try:
                kernel32.GlobalFree(hmem)
            except Exception:
                pass
        return {"ok": False, "error": str(exc), "chars": len(payload)}
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def _make_keyboard_input(vk: int, *, keyup: bool = False) -> _INPUT:
    flags = _KEYEVENTF_KEYUP if keyup else 0
    if vk in _EXTENDED_VKS:
        flags |= _KEYEVENTF_EXTENDEDKEY
    inp = _INPUT()
    inp.type = _INPUT_KEYBOARD
    inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def paste_text(text: str, *, settle_s: float = 0.04, trailing_space: bool = False) -> dict[str, Any]:
    """Copy text to the clipboard, clear held modifier keys, and send Ctrl+V via SendInput."""
    payload = text if isinstance(text, str) else str(text or "")
    if not payload:
        return {"ok": False, "error": "Empty text", "chars": 0}
    if trailing_space and not payload[-1].isspace():
        payload = payload + " "

    clip_res = copy_to_clipboard(payload)
    if not clip_res.get("ok"):
        return clip_res

    if settle_s > 0:
        time.sleep(settle_s)

    try:
        user32, _kernel32 = _win32()
        events: list[_INPUT] = []
        for mod_vk in _RELEASE_MODIFIER_VKS:
            if user32.GetAsyncKeyState(mod_vk) & 0x8000:
                events.append(_make_keyboard_input(mod_vk, keyup=True))
        events.extend(
            [
                _make_keyboard_input(_VK_CONTROL, keyup=False),
                _make_keyboard_input(_VK_V, keyup=False),
                _make_keyboard_input(_VK_V, keyup=True),
                _make_keyboard_input(_VK_CONTROL, keyup=True),
            ]
        )
        arr = (_INPUT * len(events))(*events)
        sent = int(user32.SendInput(len(events), ctypes.byref(arr), ctypes.sizeof(_INPUT)))
        if sent != len(events):
            err = ctypes.get_last_error()
            return {
                "ok": False,
                "action": "copied",
                "copied": True,
                "pasted": False,
                "chars": len(payload),
                "text": payload,
                "error": f"SendInput sent {sent}/{len(events)} events (err={err})",
            }
        return {
            "ok": True,
            "action": "pasted",
            "copied": True,
            "pasted": True,
            "chars": len(payload),
            "text": payload,
        }
    except Exception as exc:
        return {
            "ok": False,
            "action": "copied",
            "copied": True,
            "pasted": False,
            "chars": len(payload),
            "text": payload,
            "error": str(exc),
        }


# ---------------------------------------------------------------------------
# Everything native Win32 WM_COPYDATA IPC (< 20 ms)
# ---------------------------------------------------------------------------

def _read_utf16z(data: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(data):
        return ""
    end = offset
    limit = len(data) - 1
    while end < limit:
        if data[end] == 0 and data[end + 1] == 0:
            break
        end += 2
    return data[offset:end].decode("utf-16-le", errors="replace")


def _join_ev_path(folder: str, name: str) -> str:
    if folder and name:
        return f"{folder.rstrip(chr(92))}\\{name}"
    return folder or name


def _parse_everything_listw(data: bytes) -> dict[str, Any]:
    """Parse an EVERYTHING_IPC_LISTW payload into structured result dicts."""
    if len(data) < 24:
        return {"total": 0, "results": []}
    if len(data) >= 28:
        _totf, _totfile, totitems, _nf, _nfile, numitems, _offset = struct.unpack_from("<7I", data, 0)
        items_offset = 28
    else:
        _totf, _totfile, totitems, _nf, _nfile, numitems = struct.unpack_from("<6I", data, 0)
        items_offset = 24
    results: list[dict[str, str]] = []
    for i in range(numitems):
        off = items_offset + i * 12
        if off + 12 > len(data):
            break
        _flags, fn_off, path_off = struct.unpack_from("<3I", data, off)
        name = _read_utf16z(data, fn_off)
        folder = _read_utf16z(data, path_off)
        results.append({"path": _join_ev_path(folder, name), "name": name, "folder": folder})
    return {"total": int(totitems), "results": results}


def _parse_everything_list2w(data: bytes) -> dict[str, Any]:
    """Parse an EVERYTHING_IPC_LIST2W payload into structured result dicts."""
    if len(data) < 20:
        return {"total": 0, "results": []}
    totitems, numitems, _offset, request_flags, _sort_type = struct.unpack_from("<5I", data, 0)
    items_offset = 20
    results: list[dict[str, str]] = []
    for i in range(numitems):
        off = items_offset + i * 8
        if off + 8 > len(data):
            break
        _flags, data_off = struct.unpack_from("<2I", data, off)
        pos = data_off
        name = ""
        folder = ""
        if request_flags & 0x01:
            if pos + 4 > len(data):
                break
            nlen = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            name = _read_utf16z(data, pos)
            pos += (nlen + 1) * 2
        if request_flags & 0x02:
            if pos + 4 > len(data):
                break
            flen = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            folder = _read_utf16z(data, pos)
            pos += (flen + 1) * 2
        results.append({"path": _join_ev_path(folder, name), "name": name, "folder": folder})
    return {"total": int(totitems), "results": results}


def _ensure_ev_wndclass(user32: Any, hinst: int) -> None:
    global _EV_CLASS_REGISTERED, _EV_WNDPROC_REF
    if _EV_CLASS_REGISTERED:
        return

    def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == _WM_COPYDATA and lparam:
            cds = ctypes.cast(lparam, ctypes.POINTER(_COPYDATASTRUCT)).contents
            if cds.dwData in (_EV_REPLY_LISTW, _EV_REPLY_LIST2W) and cds.lpData and cds.cbData > 0:
                buf = ctypes.string_at(cds.lpData, cds.cbData)
                _EV_PENDING.setdefault(int(hwnd), []).append((int(cds.dwData), buf))
                return 1
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    _EV_WNDPROC_REF = _WNDPROC(_wndproc)
    wc = _WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    wc.lpfnWndProc = _EV_WNDPROC_REF
    wc.hInstance = hinst
    wc.lpszClassName = _EV_CLASS_NAME
    if user32.RegisterClassExW(ctypes.byref(wc)):
        _EV_CLASS_REGISTERED = True


def everything_search(query: str, *, limit: int = 10, sort: str = "date_modified_desc") -> dict[str, Any]:
    """Search files via Everything's native Win32 WM_COPYDATA IPC (< 20 ms)."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "Empty search query", "results": []}
    try:
        user32, kernel32 = _win32()
        ev_hwnd = user32.FindWindowW("EVERYTHING_TASKBAR_NOTIFICATION", None)
        if not ev_hwnd:
            return {"ok": False, "error": "Everything search service is not running.", "results": []}

        hinst = kernel32.GetModuleHandleW(None)
        _ensure_ev_wndclass(user32, hinst)
        reply_hwnd = user32.CreateWindowExW(
            0, _EV_CLASS_NAME, "GideonEvReply", 0, 0, 0, 0, 0, _HWND_MESSAGE, None, hinst, None
        )
        if not reply_hwnd:
            return {"ok": False, "error": "Could not create Everything IPC reply window.", "results": []}

        hwnd_key = int(reply_hwnd)
        _EV_PENDING[hwnd_key] = []
        try:
            sort_id = _EV_SORT_MAP.get(sort, 14)
            q_bytes = (q + "\0").encode("utf-16-le")
            # EVERYTHING_IPC_QUERY2: reply_hwnd(I), reply_copydata_message(I), search_flags(I),
            # offset(I), max_results(I), request_flags(I), sort_type(I) + WCHAR search_string[]
            header = struct.pack("<7I", hwnd_key & 0xFFFFFFFF, _EV_REPLY_LIST2W, 0, 0, max(1, int(limit)), 0x03, sort_id)
            payload = header + q_bytes
            buf = ctypes.create_string_buffer(payload, len(payload))
            cds = _COPYDATASTRUCT()
            cds.dwData = _EV_COPYDATA_QUERY2W
            cds.cbData = len(payload)
            cds.lpData = ctypes.addressof(buf)

            res_dword = ctypes.c_size_t(0)
            sent = user32.SendMessageTimeoutW(
                ev_hwnd,
                _WM_COPYDATA,
                wintypes.WPARAM(reply_hwnd),
                ctypes.addressof(cds),
                _SMTO_ABORTIFHUNG,
                1500,
                ctypes.byref(res_dword),
            )
            if not sent:
                # Fallback to legacy EVERYTHING_IPC_QUERYW (dwData = 2)
                legacy_hdr = struct.pack("<5I", hwnd_key & 0xFFFFFFFF, _EV_REPLY_LISTW, 0, 0, max(1, int(limit)))
                legacy_payload = legacy_hdr + q_bytes
                buf = ctypes.create_string_buffer(legacy_payload, len(legacy_payload))
                cds.dwData = _EV_COPYDATA_QUERYW
                cds.cbData = len(legacy_payload)
                cds.lpData = ctypes.addressof(buf)
                sent = user32.SendMessageTimeoutW(
                    ev_hwnd,
                    _WM_COPYDATA,
                    wintypes.WPARAM(reply_hwnd),
                    ctypes.addressof(cds),
                    _SMTO_ABORTIFHUNG,
                    1500,
                    ctypes.byref(res_dword),
                )
            if not sent:
                return {"ok": False, "error": "Everything IPC timed out.", "results": []}

            msg = wintypes.MSG()
            deadline = time.monotonic() + 1.5
            while not _EV_PENDING.get(hwnd_key) and time.monotonic() < deadline:
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, _PM_REMOVE):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                if _EV_PENDING.get(hwnd_key):
                    break
                rem_ms = max(1, int((deadline - time.monotonic()) * 1000.0))
                user32.MsgWaitForMultipleObjects(0, None, False, min(rem_ms, 50), _QS_ALLINPUT)

            replies = _EV_PENDING.get(hwnd_key, [])
            if not replies:
                return {"ok": False, "error": "Timed out waiting for Everything search reply.", "results": []}
            msg_id, raw_data = replies[-1]
            parsed = _parse_everything_list2w(raw_data) if msg_id == _EV_REPLY_LIST2W else _parse_everything_listw(raw_data)
            items = parsed["results"][: max(1, int(limit))]
            return {
                "ok": True,
                "query": q,
                "count": len(items),
                "total": parsed["total"],
                "results": items,
            }
        finally:
            _EV_PENDING.pop(hwnd_key, None)
            user32.DestroyWindow(reply_hwnd)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "results": []}


# ---------------------------------------------------------------------------
# NectarLink CLI bridge (Android notifications + phone ringing)
# ---------------------------------------------------------------------------

def nectarlink_do(action: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Invoke nectarlink-agent.exe in agent mode once (never retries on policy denial)."""
    bin_path = os.environ.get("GIDEON_NECTARLINK_BIN", "").strip() or DEFAULT_NECTARLINK_BIN
    agent_name = os.environ.get("GIDEON_NECTARLINK_AGENT", "").strip() or DEFAULT_NECTARLINK_AGENT
    cmd = [bin_path, "do", action, "--agent", agent_name]
    if params:
        cmd.extend(["--args", json.dumps(params)])
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            creationflags=creationflags,
        )
    except FileNotFoundError:
        return {"ok": False, "error": f"NectarLink binary not found at {bin_path}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"NectarLink action '{action}' timed out"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        data = {"ok": proc.returncode == 0, "raw": raw}

    if not isinstance(data, dict):
        data = {"ok": proc.returncode == 0, "result": data}

    code = str(data.get("code") or data.get("error_code") or "").strip()
    if code in _NECTARLINK_DENY_CODES or not data.get("ok") or proc.returncode != 0:
        err = str(data.get("error") or data.get("message") or raw or f"exit {proc.returncode}")
        out: dict[str, Any] = {"ok": False, "error": err}
        if code:
            out["error_code"] = code
        return out
    return data


def get_recent_notifications(*, limit: int = 5, query: Optional[str] = None) -> dict[str, Any]:
    """Fetch recent Android notifications from NectarLink (tagged untrusted_data=True)."""
    params: dict[str, Any] = {"limit": max(1, int(limit))}
    if query:
        params["query"] = query
    res = nectarlink_do("notifications.list", params)
    if not res.get("ok"):
        return {**res, "untrusted_data": True}
    raw_items = res.get("result")
    if raw_items is None:
        raw_items = res.get("notifications")
    items = list(raw_items) if isinstance(raw_items, list) else []
    if query:
        ql = query.casefold()
        filtered = [
            it for it in items
            if isinstance(it, dict) and (
                ql in str(it.get("title") or "").casefold()
                or ql in str(it.get("text") or "").casefold()
                or ql in str(it.get("app") or "").casefold()
            )
        ]
        items = filtered
    items = items[: max(1, int(limit))]
    return {
        "ok": True,
        "untrusted_data": True,
        "count": len(items),
        "notifications": items,
    }


def _indian_phonetic_key(text: str) -> str:
    """Normalize Indian/English contact names for spelling-tolerant STT matching."""
    import unicodedata

    raw = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in raw if not unicodedata.combining(ch)).casefold()
    cleaned = re.sub(r"[^a-z0-9\s]", " ", stripped)
    tokens = []
    for tok in cleaned.split():
        # Order matters: handle multi-char aspirated/transliterated groups before single letters
        t = tok
        t = t.replace("chh", "c").replace("ch", "c").replace("sh", "s").replace("zh", "z")
        t = t.replace("ph", "f").replace("bh", "b").replace("dh", "d").replace("gh", "g")
        t = t.replace("jh", "j").replace("kh", "k").replace("th", "t")
        t = t.replace("x", "ks").replace("ck", "k").replace("qu", "k").replace("q", "k")
        t = re.sub(r"c(?=[ei])", "s", t)
        t = t.replace("c", "k")
        t = t.replace("w", "v")
        t = t.replace("aa", "a").replace("ee", "i").replace("ii", "i").replace("oo", "u").replace("uu", "u")
        t = t.replace("ae", "e").replace("ai", "e").replace("au", "o").replace("ou", "o").replace("ow", "o")
        t = t.replace("iy", "i").replace("ya", "ia")
        t = re.sub(r"([a-z])\1+", r"\1", t)
        t = re.sub(r"(?<=[a-z])h$", "", t)
        tokens.append(t)
    return " ".join(tok for tok in tokens if tok)


def _score_contact_match(query: str, name: str) -> float:
    """Return similarity score in [0.0, 1.0] using case-insensitive + Indian phonetic matching."""
    from difflib import SequenceMatcher

    q_norm = " ".join(re.sub(r"[^\w\s]", " ", (query or "").casefold()).split())
    n_norm = " ".join(re.sub(r"[^\w\s]", " ", (name or "").casefold()).split())
    if not q_norm or not n_norm:
        return 0.0
    if q_norm == n_norm:
        return 1.0
    if q_norm in n_norm:
        return 0.96

    q_phon = _indian_phonetic_key(q_norm)
    n_phon = _indian_phonetic_key(n_norm)
    if q_phon and n_phon:
        if q_phon == n_phon:
            return 0.95
        if q_phon in n_phon:
            return 0.91

    scores = [
        SequenceMatcher(None, q_norm, n_norm).ratio(),
        SequenceMatcher(None, q_norm.replace(" ", ""), n_norm.replace(" ", "")).ratio(),
    ]
    if q_phon and n_phon:
        scores.append(0.95 * SequenceMatcher(None, q_phon, n_phon).ratio())
        scores.append(0.95 * SequenceMatcher(None, q_phon.replace(" ", ""), n_phon.replace(" ", "")).ratio())
        q_toks = q_phon.split()
        n_toks = n_phon.split()
        if q_toks and n_toks:
            tok_best = max(
                SequenceMatcher(None, qt, nt).ratio()
                for qt in q_toks
                for nt in n_toks
            )
            scores.append(0.92 * tok_best)
    return max(scores)


def _phonetic_fallback_queries(clean_query: str) -> list[str]:
    """Generate up to 2 safe >=3-char fallback queries when exact contacts.search misses."""
    variants: list[str] = []
    seen: set[str] = {clean_query.casefold()}

    # Targeted common Indian transliteration flips
    swaps = (
        ("oo", "u"), ("u", "oo"),
        ("ee", "i"), ("i", "ee"),
        ("th", "t"), ("dh", "d"), ("bh", "b"), ("kh", "k"), ("sh", "s"),
        ("ph", "f"), ("aa", "a"),
    )
    ql = clean_query.casefold()
    for src, dst in swaps:
        if src in ql:
            cand = ql.replace(src, dst, 1).strip()
            if len(cand) >= 3 and cand not in seen:
                seen.add(cand)
                variants.append(cand)
                break

    first_tok = clean_query.split()[0] if clean_query.split() else ""
    if len(first_tok) >= 4:
        stem = first_tok[:3]
        if len(stem) >= 3 and stem.casefold() not in seen:
            seen.add(stem.casefold())
            variants.append(stem)

    return variants[:2]


def _normalize_nectar_contacts(res: dict[str, Any]) -> list[dict[str, Any]]:
    raw_result = res.get("result")
    if isinstance(raw_result, dict):
        raw_items = raw_result.get("contacts")
    elif isinstance(raw_result, list):
        raw_items = raw_result
    else:
        raw_items = res.get("contacts")
    if not isinstance(raw_items, list):
        return []

    contacts: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split()).strip()
        raw_nums = item.get("numbers")
        nums: list[str] = []
        seen_nums: set[str] = set()
        if isinstance(raw_nums, list):
            for n in raw_nums:
                s = str(n or "").strip()
                if s and s not in seen_nums:
                    seen_nums.add(s)
                    nums.append(s)
        else:
            single = str(item.get("number") or item.get("phone") or "").strip()
            if single:
                nums.append(single)
        if not name and not nums:
            continue
        contacts.append(
            {
                "id": str(item.get("id") or "").strip(),
                "name": name,
                "numbers": nums,
                "starred": bool(item.get("starred", False)),
            }
        )
    return contacts


def search_phone_contacts(query: str, limit: int = 8) -> dict[str, Any]:
    """Search Android phone contacts via NectarLink contacts.search (confirm: never, untrusted_data=True)."""
    clean_query = " ".join(str(query or "").split()).strip()
    if not clean_query:
        return {
            "ok": False,
            "untrusted_data": True,
            "error": "Contact search query cannot be empty",
            "count": 0,
            "contacts": [],
        }

    cap = max(1, int(limit))
    res = nectarlink_do("contacts.search", {"query": clean_query})
    if not res.get("ok"):
        return {**res, "untrusted_data": True}

    contacts = _normalize_nectar_contacts(res)
    used_fallback = False

    if not contacts and len(clean_query) >= 3:
        for alt_q in _phonetic_fallback_queries(clean_query):
            alt_res = nectarlink_do("contacts.search", {"query": alt_q})
            if not alt_res.get("ok"):
                if alt_res.get("error_code") in _NECTARLINK_DENY_CODES:
                    return {**alt_res, "untrusted_data": True}
                continue
            alt_contacts = _normalize_nectar_contacts(alt_res)
            filtered_alt = [
                c for c in alt_contacts
                if _score_contact_match(clean_query, c["name"]) >= 0.72
            ]
            if filtered_alt:
                contacts = filtered_alt
                used_fallback = True
                break

    # Deduplicate by (id or name) and rank via case-insensitive + Indian phonetic similarity
    deduped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for c in contacts:
        key = c["id"] or c["name"].casefold()
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(c)

    scored = sorted(
        deduped,
        key=lambda c: (
            -_score_contact_match(clean_query, c["name"]),
            not c["starred"],
            c["name"].casefold(),
        ),
    )[:cap]

    return {
        "ok": True,
        "untrusted_data": True,
        "query": clean_query,
        "phonetic_fallback": used_fallback,
        "count": len(scored),
        "contacts": scored,
    }


def ring_phone(*, stop: bool = False) -> dict[str, Any]:
    """Ring (or stop ringing) the linked Android phone via NectarLink."""
    action = "device.ring_stop" if stop else "device.ring"
    return nectarlink_do(action, {})


# ---------------------------------------------------------------------------
# Antigravity transcript inspector (0 MB RAM, < 5 ms)
# ---------------------------------------------------------------------------

def _read_tail_lines(path: Path, max_lines: int = 35, chunk_bytes: int = 65536) -> list[str]:
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        start = max(0, size - chunk_bytes)
        fh.seek(start)
        raw = fh.read().decode("utf-8", errors="replace")
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if start > 0 and len(lines) > max_lines:
        lines = lines[-max_lines:]
    return lines[-max_lines:]


def _is_gideon_voice_transcript(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            for _ in range(3):
                line = fh.readline()
                if not line:
                    break
                if b"[Directive: Voice Operating Mode" in line:
                    return True
    except OSError:
        pass
    return False


def _format_elapsed(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec} seconds ago"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins} minute{'' if mins == 1 else 's'} ago"
    hours = mins // 60
    return f"{hours} hour{'' if hours == 1 else 's'} ago"


def get_agy_status(*, include_voice: bool = False) -> dict[str, Any]:
    """Inspect the latest Antigravity ``transcript.jsonl`` without spawning agy."""
    if not BRAIN_DIR.is_dir():
        return {"ok": False, "state": "none", "spoken_summary": "I couldn't find any Antigravity sessions on disk."}

    candidates: list[tuple[float, Path]] = []
    for p in BRAIN_DIR.glob("*/.system_generated/logs/transcript.jsonl"):
        try:
            st = p.stat()
            if st.st_size > 0:
                candidates.append((st.st_mtime, p))
        except OSError:
            continue
    candidates.sort(key=lambda item: item[0], reverse=True)

    target: Path | None = None
    mtime = 0.0
    for ts, p in candidates:
        if not include_voice and _is_gideon_voice_transcript(p):
            continue
        target = p
        mtime = ts
        break

    if target is None:
        return {"ok": True, "state": "none", "spoken_summary": "No active Antigravity workspace sessions found."}

    now = time.time()
    elapsed_s = max(0.0, now - mtime)
    elapsed_txt = _format_elapsed(elapsed_s)
    conv_id = target.parents[2].name

    steps: list[dict[str, Any]] = []
    for line in _read_tail_lines(target, max_lines=30):
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                steps.append(obj)
        except json.JSONDecodeError:
            continue

    if not steps:
        return {
            "ok": True,
            "conversation_id": conv_id,
            "state": "unknown",
            "elapsed_s": round(elapsed_s, 1),
            "spoken_summary": f"Antigravity's latest session was touched {elapsed_txt}, but the log tail is empty.",
        }

    last = steps[-1]
    stype = str(last.get("type") or "")
    status = str(last.get("status") or "").upper()
    tool_calls = last.get("tool_calls") or []
    last_tool = None
    if isinstance(tool_calls, list) and tool_calls:
        tc = tool_calls[-1]
        if isinstance(tc, dict):
            last_tool = tc.get("name") or tc.get("tool_name")

    content_excerpt = ""
    raw_content = last.get("content")
    if isinstance(raw_content, str) and raw_content.strip():
        cleaned = re.sub(r"\s+", " ", raw_content).strip()
        content_excerpt = cleaned[:260]

    # Extract concrete recent activity so follow-ups ("what is it actually doing?") have real context
    user_task = ""
    recent_activity: list[str] = []
    for step in steps[-12:]:
        s_type = str(step.get("type") or "")
        s_content = step.get("content")
        s_text = re.sub(r"\s+", " ", s_content).strip() if isinstance(s_content, str) else ""
        if s_type == "USER_INPUT" and s_text:
            user_task = s_text[:240]
            recent_activity.append(f"User asked: {s_text[:180]}")
        elif s_type == "PLANNER_RESPONSE":
            tcs = step.get("tool_calls") or []
            if isinstance(tcs, list) and tcs:
                tc_parts = []
                for tc in tcs[:4]:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or tc.get("tool_name") or "tool")
                    targs = tc.get("arguments") or tc.get("args") or {}
                    detail = ""
                    if isinstance(targs, dict):
                        for k in ("focus", "toolSummary", "Path", "path", "CommandLine", "query", "Description"):
                            if targs.get(k):
                                detail = str(targs[k])[:100]
                                break
                    tc_parts.append(f"{tname}({detail})" if detail else tname)
                if tc_parts:
                    recent_activity.append("Tools: " + ", ".join(tc_parts))
            if s_text:
                recent_activity.append(f"Assistant: {s_text[:200]}")
        elif s_type == "TOOL_RESULT" and s_text:
            recent_activity.append(f"Tool output: {s_text[:140]}")
    recent_activity = recent_activity[-8:]

    # Heuristic state determination from Antigravity transcript step structure
    if status == "ERROR":
        state = "error"
        spoken = f"Antigravity hit an error {elapsed_txt}."
    elif stype == "USER_INPUT":
        state = "running"
        spoken = f"Antigravity got a prompt {elapsed_txt} and is still working on it."
    elif stype == "PLANNER_RESPONSE" and tool_calls:
        state = "running"
        tool_note = f" ({last_tool})" if last_tool else ""
        spoken = f"Still running — it fired a tool call{tool_note} {elapsed_txt}."
    elif stype == "PLANNER_RESPONSE" and status == "DONE":
        state = "done"
        spoken = f"Yeah, Antigravity finished {elapsed_txt} and is waiting on you."
    elif status in {"ACTIVE", "RUNNING", "PENDING"} or elapsed_s < 12.0:
        state = "running"
        spoken = f"Still churning — last activity was {elapsed_txt}."
    else:
        state = "waiting_or_idle"
        spoken = f"Last Antigravity step was {stype.lower()} ({status.lower()}) {elapsed_txt}."

    return {
        "ok": True,
        "conversation_id": conv_id,
        "transcript": str(target),
        "state": state,
        "last_step_type": stype,
        "last_status": status,
        "last_tool": last_tool,
        "elapsed_s": round(elapsed_s, 1),
        "user_task": user_task,
        "recent_activity": recent_activity,
        "excerpt": content_excerpt,
        "spoken_summary": spoken,
    }


# ---------------------------------------------------------------------------
# On-demand screenshot capture (mss, 0 MB idle)
# ---------------------------------------------------------------------------

def take_screenshot(*, keep_last: int = 5) -> dict[str, Any]:
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    # Rotate older screenshots (skipping any capture currently pinned by an active transfer)
    existing = sorted(CAPTURES_DIR.glob("screen_*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    unprotected_seen = 0
    keep_limit = max(0, keep_last - 1)
    for old in existing:
        if _is_capture_protected(old):
            continue
        unprotected_seen += 1
        if unprotected_seen <= keep_limit:
            continue
        try:
            old.unlink()
        except OSError:
            pass

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = CAPTURES_DIR / f"screen_{stamp}.png"

    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

    try:
        import mss
        import mss.tools

        with mss.MSS() as sct:
            mon_idx = 1 if len(sct.monitors) > 1 else 0
            try:
                user32 = ctypes.windll.user32
                hwnd = user32.GetForegroundWindow()
                if hwnd:
                    rect = wintypes.RECT()
                    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                        cx = (rect.left + rect.right) // 2
                        cy = (rect.top + rect.bottom) // 2
                        for idx, mon in enumerate(sct.monitors[1:], start=1):
                            if mon["left"] <= cx < mon["left"] + mon["width"] and mon["top"] <= cy < mon["top"] + mon["height"]:
                                mon_idx = idx
                                break
            except Exception:
                pass
            shot = sct.grab(sct.monitors[mon_idx])
            mss.tools.to_png(shot.rgb, shot.size, output=str(out_path))
        return {"ok": True, "path": str(out_path), "width": shot.width, "height": shot.height}
    except Exception as mss_exc:
        try:
            from PIL import ImageGrab

            img = ImageGrab.grab(all_screens=False)
            img.save(str(out_path), format="PNG")
            return {"ok": True, "path": str(out_path), "width": img.width, "height": img.height}
        except Exception as pil_exc:
            return {"ok": False, "error": f"Screen capture unavailable ({mss_exc}; {pil_exc})"}


# ---------------------------------------------------------------------------
# Windows app launcher
# ---------------------------------------------------------------------------

def _get_cached_shortcuts() -> list[Path]:
    global _SHORTCUT_CACHE_DIRS_KEY, _SHORTCUT_CACHE_TS, _SHORTCUT_CACHE_ITEMS
    dirs_key = tuple(str(d) for d in _SEARCH_DIRS)
    now = time.monotonic()
    with _SHORTCUT_CACHE_LOCK:
        if (
            _SHORTCUT_CACHE_TS > 0.0
            and _SHORTCUT_CACHE_DIRS_KEY == dirs_key
            and (now - _SHORTCUT_CACHE_TS) < _SHORTCUT_CACHE_TTL_S
        ):
            return list(_SHORTCUT_CACHE_ITEMS)

        items: list[Path] = []
        for root in _SEARCH_DIRS:
            if not root.is_dir():
                continue
            for item in root.rglob("*"):
                if item.suffix.casefold() in {".lnk", ".url", ".exe", ".bat", ".cmd"}:
                    items.append(item)
        _SHORTCUT_CACHE_DIRS_KEY = dirs_key
        _SHORTCUT_CACHE_TS = time.monotonic()
        _SHORTCUT_CACHE_ITEMS = items
        return list(items)


def _search_shortcuts(needle: str) -> Optional[Path]:
    q = needle.casefold().strip()
    if not q:
        return None
    q_tokens = [tok for tok in re.split(r"[^a-z0-9]+", q) if tok]
    exact: list[Path] = []
    partial: list[Path] = []
    token_hits: list[Path] = []
    for item in _get_cached_shortcuts():
        stem = item.stem.casefold()
        if stem.startswith("uninstall") or "uninstall " in stem:
            continue
        if stem == q:
            exact.append(item)
        elif q in stem:
            partial.append(item)
        elif q_tokens and all(tok in stem for tok in q_tokens):
            token_hits.append(item)
    if exact:
        return exact[0]
    if partial:
        partial.sort(key=lambda p: (0 if p.suffix.casefold() == ".lnk" else 1, len(p.stem)))
        return partial[0]
    if token_hits:
        token_hits.sort(key=lambda p: (0 if p.suffix.casefold() == ".lnk" else 1, len(p.stem)))
        return token_hits[0]
    return None


def resolve_app(query: str) -> dict[str, Any]:
    cleaned = re.sub(r"^(?:open|launch|start|run|pull\s+up|bring\s+up)\s+", "", query.strip(), flags=re.I).strip()
    cleaned = re.sub(r"\s+(?:app|application|program|please|for\s+me)[.!?]*$", "", cleaned, flags=re.I).strip()
    cleaned = re.sub(r"^(?:the|my)\s+", "", cleaned, flags=re.I).strip()
    if not cleaned:
        return {"ok": False, "error": "Empty launch target"}

    key = cleaned.casefold()
    if key in APP_MAP:
        return {"ok": True, "label": cleaned, "target": APP_MAP[key], "source": "app_map"}

    exe = shutil.which(cleaned)
    if exe:
        return {"ok": True, "label": cleaned, "target": exe, "source": "path"}

    shortcut = _search_shortcuts(cleaned)
    if shortcut is not None:
        return {"ok": True, "label": shortcut.stem, "target": str(shortcut), "source": "shortcut"}

    # Alias partial lookup in APP_MAP
    for alias, target in APP_MAP.items():
        if key in alias or alias in key:
            return {"ok": True, "label": alias, "target": target, "source": "app_map_fuzzy"}

    return {"ok": False, "error": f"Could not find application '{cleaned}'", "query": cleaned}


def launch_app(query: str, *, dry_run: bool = False) -> dict[str, Any]:
    resolved = resolve_app(query)
    if not resolved.get("ok"):
        return resolved
    if dry_run:
        return {**resolved, "dry_run": True}
    target = resolved["target"]
    try:
        os.startfile(target)
        return {**resolved, "launched": True}
    except OSError:
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.Popen(["cmd", "/c", "start", "", target], creationflags=creationflags)
            return {**resolved, "launched": True}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to launch {resolved['label']}: {exc}"}


# ---------------------------------------------------------------------------
# Core Audio (pycaw) + Win32 Media Keys
# ---------------------------------------------------------------------------

def _get_endpoint_volume(data_flow: int = 0):
    """data_flow: 0 = eRender (speakers/headphones), 1 = eCapture (mic)."""
    import comtypes
    from ctypes import POINTER, cast
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    comtypes.CoInitialize()
    if data_flow == 0:
        device = AudioUtilities.GetSpeakers()
    else:
        enumerator = AudioUtilities.GetDeviceEnumerator()
        device = enumerator.GetDefaultAudioEndpoint(1, 1)  # eCapture, eCommunications
    interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(interface, POINTER(IAudioEndpointVolume)), comtypes


def audio_control(action: str, value: Optional[float] = None) -> dict[str, Any]:
    act = action.strip().lower()
    if act in {"media_play_pause", "media_next", "media_prev", "media_stop"}:
        vk_map = {
            "media_play_pause": 0xB3,
            "media_next": 0xB0,
            "media_prev": 0xB1,
            "media_stop": 0xB2,
        }
        _send_vk(vk_map[act])
        return {"ok": True, "action": act}

    data_flow = 1 if act.startswith("mic_") else 0
    comtypes_mod = None
    try:
        vol, comtypes_mod = _get_endpoint_volume(data_flow)
        if act in {"mute", "mic_mute"}:
            vol.SetMute(1, None)
            return {"ok": True, "action": act, "muted": True}
        if act in {"unmute", "mic_unmute"}:
            vol.SetMute(0, None)
            return {"ok": True, "action": act, "muted": False}
        if act in {"mute_toggle", "mic_toggle"}:
            cur = bool(vol.GetMute())
            vol.SetMute(0 if cur else 1, None)
            return {"ok": True, "action": act, "muted": not cur}
        if act == "volume_set":
            if value is None:
                return {"ok": False, "error": "volume_set requires a 0-100 value"}
            pct = max(0.0, min(100.0, float(value)))
            vol.SetMasterVolumeLevelScalar(pct / 100.0, None)
            return {"ok": True, "action": act, "volume": int(round(pct))}
        if act in {"volume_up", "volume_down"}:
            step = float(value if value is not None else 10.0)
            cur = float(vol.GetMasterVolumeLevelScalar()) * 100.0
            nxt = max(0.0, min(100.0, cur + step if act == "volume_up" else cur - step))
            vol.SetMasterVolumeLevelScalar(nxt / 100.0, None)
            return {"ok": True, "action": act, "volume": int(round(nxt))}
        if act == "status":
            return {
                "ok": True,
                "volume": int(round(float(vol.GetMasterVolumeLevelScalar()) * 100.0)),
                "muted": bool(vol.GetMute()),
            }
        return {"ok": False, "error": f"Unknown audio action: {action}"}
    except Exception as exc:
        return {"ok": False, "error": f"Core Audio failed: {exc}"}
    finally:
        if comtypes_mod is not None:
            try:
                comtypes_mod.CoUninitialize()
            except Exception:
                pass


def _send_vk(vk_code: int) -> None:
    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    user32.keybd_event(vk_code, 0, 0, 0)
    user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="win_tools")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="cmd")

    agy_p = sub.add_parser("agy-status")
    agy_p.add_argument("--include-voice", action="store_true")
    agy_p.add_argument("--json", action="store_true")

    ss_p = sub.add_parser("screenshot")
    ss_p.add_argument("--json", action="store_true")

    ln_p = sub.add_parser("launch")
    ln_p.add_argument("query")
    ln_p.add_argument("--dry-run", action="store_true")
    ln_p.add_argument("--json", action="store_true")

    au_p = sub.add_parser("audio")
    au_p.add_argument("action")
    au_p.add_argument("value", nargs="?", type=float)
    au_p.add_argument("--json", action="store_true")

    fs_p = sub.add_parser("fullscreen")
    fs_p.add_argument("--json", action="store_true")

    aw_p = sub.add_parser("active-window")
    aw_p.add_argument("--json", action="store_true")

    cb_p = sub.add_parser("clipboard")
    cb_p.add_argument("--max-chars", type=int, default=2000)
    cb_p.add_argument("--json", action="store_true")

    ev_p = sub.add_parser("everything")
    ev_p.add_argument("query")
    ev_p.add_argument("--limit", type=int, default=10)
    ev_p.add_argument("--sort", default="date_modified_desc")
    ev_p.add_argument("--json", action="store_true")

    nt_p = sub.add_parser("notifications")
    nt_p.add_argument("--limit", type=int, default=5)
    nt_p.add_argument("--query", default=None)
    nt_p.add_argument("--json", action="store_true")

    rp_p = sub.add_parser("ring-phone")
    rp_p.add_argument("--stop", action="store_true")
    rp_p.add_argument("--json", action="store_true")

    win_p = sub.add_parser("window")
    win_p.add_argument("action")
    win_p.add_argument("target", nargs="?", default="")
    win_p.add_argument("--json", action="store_true")

    ct_p = sub.add_parser("contacts")
    ct_p.add_argument("query")
    ct_p.add_argument("--limit", type=int, default=8)
    ct_p.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "agy-status":
        res = get_agy_status(include_voice=args.include_voice)
    elif args.cmd == "screenshot":
        res = take_screenshot()
    elif args.cmd == "launch":
        res = launch_app(args.query, dry_run=args.dry_run)
    elif args.cmd == "audio":
        res = audio_control(args.action, args.value)
    elif args.cmd == "fullscreen":
        res = {"ok": True, "fullscreen": is_fullscreen_active()}
    elif args.cmd == "active-window":
        res = get_active_window_info()
    elif args.cmd == "clipboard":
        txt = get_clipboard_text(max_chars=args.max_chars)
        res = {"ok": True, "text": txt, "length": len(txt)}
    elif args.cmd == "everything":
        res = everything_search(args.query, limit=args.limit, sort=args.sort)
    elif args.cmd == "notifications":
        res = get_recent_notifications(limit=args.limit, query=args.query)
    elif args.cmd == "ring-phone":
        res = ring_phone(stop=args.stop)
    elif args.cmd == "window":
        res = window_control(args.action, args.target)
    elif args.cmd == "contacts":
        res = search_phone_contacts(args.query, limit=args.limit)
    else:
        parser.print_help()
        return 0

    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
