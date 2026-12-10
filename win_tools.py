#!/usr/bin/env python3
"""Windows native utilities for Gideon and Codex.

Provides zero-bloat CLI + importable helpers for:
- ``agy-status``: Read the latest Antigravity ``transcript.jsonl`` in < 5 ms (0 MB RAM).
- ``screenshot``: Capture the active display frame on-demand via ``mss``.
- ``launch``: Launch desktop apps, URIs, and Start Menu / Desktop shortcuts.
- ``audio``: Core Audio volume/mute/mic via ``pycaw`` + Win32 media key fallback.
- ``is_fullscreen_active`` / ``get_active_window_info``: Foreground window metadata.
- ``get_clipboard_text``: Fast Win32 ``CF_UNICODETEXT`` clipboard read.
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
from typing import Any, Optional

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
_WM_COPYDATA = 0x004A
_HWND_MESSAGE = wintypes.HWND(-3)
_QS_ALLINPUT = 0x04FF
_PM_REMOVE = 0x0001
_SMTO_ABORTIFHUNG = 0x0002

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
_NECTARLINK_DENY_CODES = ("CONFIRM_DENIED", "SCOPE_DENIED", "READ_ONLY", "AGENT_ACCESS_OFF")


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

        u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        u32.IsClipboardFormatAvailable.restype = wintypes.BOOL
        u32.OpenClipboard.argtypes = [wintypes.HWND]
        u32.OpenClipboard.restype = wintypes.BOOL
        u32.CloseClipboard.argtypes = []
        u32.CloseClipboard.restype = wintypes.BOOL
        u32.GetClipboardData.argtypes = [wintypes.UINT]
        u32.GetClipboardData.restype = wintypes.HANDLE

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
        user32, _ = _win32()
        hwnd = user32.GetForegroundWindow()
        return _is_hwnd_fullscreen(user32, hwnd)
    except Exception:
        return False


def _process_name_for_pid(kernel32: Any, pid: int) -> str:
    if pid <= 0:
        return ""
    hproc = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if hproc:
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = wintypes.DWORD(512)
            if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
        finally:
            kernel32.CloseHandle(hproc)
    try:
        import psutil

        return psutil.Process(pid).name() or ""
    except Exception:
        return ""


def get_active_window_info() -> dict[str, Any]:
    """Return foreground window title, process name, PID, and fullscreen state in < 2 ms."""
    try:
        user32, kernel32 = _win32()
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return {"ok": True, "title": "", "process": "", "pid": 0, "fullscreen": False}

        tlen = max(0, int(user32.GetWindowTextLengthW(hwnd)))
        title = ""
        if tlen > 0:
            buf = ctypes.create_unicode_buffer(min(tlen + 1, 2048))
            copied = user32.GetWindowTextW(hwnd, buf, len(buf))
            if copied > 0:
                title = buf.value

        pid_val = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        proc_name = _process_name_for_pid(kernel32, pid)
        fullscreen = _is_hwnd_fullscreen(user32, hwnd)
        return {
            "ok": True,
            "title": title,
            "process": proc_name,
            "pid": pid,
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


# ---------------------------------------------------------------------------
# Clipboard (native Win32 CF_UNICODETEXT, zero subshells)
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
    for idx in range(numitems):
        pos = items_offset + idx * 12
        if pos + 12 > len(data):
            break
        _flags, fn_off, path_off = struct.unpack_from("<3I", data, pos)
        name = _read_utf16z(data, fn_off)
        folder = _read_utf16z(data, path_off)
        full_path = os.path.join(folder, name) if folder and name else (folder or name)
        results.append({"path": full_path, "name": name, "folder": folder})
    return {"total": int(totitems), "results": results}


def _parse_everything_list2w(data: bytes) -> dict[str, Any]:
    """Parse an EVERYTHING_IPC_LIST2W (QUERY2W with NAME|PATH) payload."""
    if len(data) < 20:
        return {"total": 0, "results": []}
    totitems, numitems, _offset, _req_flags, _sort_type = struct.unpack_from("<5I", data, 0)
    results: list[dict[str, str]] = []
    for idx in range(numitems):
        pos = 20 + idx * 8
        if pos + 8 > len(data):
            break
        _flags, data_off = struct.unpack_from("<2I", data, pos)
        if data_off + 4 > len(data):
            break
        name_len = struct.unpack_from("<I", data, data_off)[0]
        name_start = data_off + 4
        name_end = name_start + name_len * 2
        if name_end > len(data):
            break
        name = data[name_start:name_end].decode("utf-16-le", errors="replace")
        path_len_off = name_end + 2  # skip UTF-16 null terminator
        folder = ""
        if path_len_off + 4 <= len(data):
            path_len = struct.unpack_from("<I", data, path_len_off)[0]
            path_start = path_len_off + 4
            path_end = path_start + path_len * 2
            if path_end <= len(data):
                folder = data[path_start:path_end].decode("utf-16-le", errors="replace")
        full_path = os.path.join(folder, name) if folder and name else (folder or name)
        results.append({"path": full_path, "name": name, "folder": folder})
    return {"total": int(totitems), "results": results}


def _ensure_everything_window_class(user32: Any, kernel32: Any) -> int:
    global _EV_CLASS_REGISTERED, _EV_WNDPROC_REF
    hinst = kernel32.GetModuleHandleW(None)
    if _EV_CLASS_REGISTERED:
        return hinst
    with _WIN32_LOCK:
        if _EV_CLASS_REGISTERED:
            return hinst

        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == _WM_COPYDATA and lparam:
                cds = ctypes.cast(lparam, ctypes.POINTER(_COPYDATASTRUCT)).contents
                bucket = _EV_PENDING.get(int(hwnd))
                if bucket is not None:
                    raw = ctypes.string_at(cds.lpData, cds.cbData) if cds.lpData and cds.cbData else b""
                    bucket.append((int(cds.dwData), raw))
                return 1
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        _EV_WNDPROC_REF = _WNDPROC(_wndproc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = _EV_WNDPROC_REF
        wc.hInstance = hinst
        wc.lpszClassName = _EV_CLASS_NAME
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise OSError(err, f"RegisterClassExW failed ({err})")
        _EV_CLASS_REGISTERED = True
        return hinst


def everything_search(
    query: str,
    *,
    limit: int = 10,
    sort: str = "date_modified_desc",
    timeout_s: float = 1.5,
) -> dict[str, Any]:
    """Query the running Everything desktop index via Win32 WM_COPYDATA IPC (< 20 ms)."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "query": query, "error": "Empty query"}
    max_results = max(1, min(100, int(limit)))
    sort_code = _EV_SORT_MAP.get((sort or "date_modified_desc").strip().lower(), 14)

    try:
        user32, kernel32 = _win32()
        ev_hwnd = user32.FindWindowW("EVERYTHING_TASKBAR_NOTIFICATION", None)
        if not ev_hwnd:
            return {"ok": False, "query": q, "error": "Everything is not running"}

        hinst = _ensure_everything_window_class(user32, kernel32)
        reply_hwnd = user32.CreateWindowExW(
            0, _EV_CLASS_NAME, "", 0, 0, 0, 0, 0, _HWND_MESSAGE, None, hinst, None
        )
        if not reply_hwnd:
            err = ctypes.get_last_error()
            return {"ok": False, "query": q, "error": f"Failed to create IPC reply window ({err})"}

        hwnd_key = int(reply_hwnd)
        bucket: list[tuple[int, bytes]] = []
        _EV_PENDING[hwnd_key] = bucket
        try:
            qbytes = (q + "\0").encode("utf-16-le")
            # Request NAME (1) | PATH (2) = 3 via EVERYTHING_IPC_QUERY2W (dwData=18)
            payload = struct.pack(
                "<IIIIIII",
                hwnd_key & 0xFFFFFFFF,
                _EV_REPLY_LIST2W,
                0,
                0,
                max_results,
                3,
                sort_code,
            ) + qbytes
            cbuf = ctypes.create_string_buffer(payload, len(payload))
            cds = _COPYDATASTRUCT(_EV_COPYDATA_QUERY2W, len(payload), ctypes.cast(cbuf, ctypes.c_void_p))
            res_out = ctypes.c_size_t(0)
            timeout_ms = max(200, int(timeout_s * 1000))
            sent = user32.SendMessageTimeoutW(
                ev_hwnd,
                _WM_COPYDATA,
                reply_hwnd,
                ctypes.addressof(cds),
                _SMTO_ABORTIFHUNG,
                timeout_ms,
                ctypes.byref(res_out),
            )
            if not sent:
                return {"ok": False, "query": q, "error": "Everything IPC send timed out"}

            msg = wintypes.MSG()
            deadline = time.perf_counter() + max(0.1, float(timeout_s))
            while not bucket:
                while user32.PeekMessageW(ctypes.byref(msg), reply_hwnd, 0, 0, _PM_REMOVE):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                if bucket:
                    break
                rem_ms = int((deadline - time.perf_counter()) * 1000)
                if rem_ms <= 0:
                    break
                user32.MsgWaitForMultipleObjects(0, None, False, rem_ms, _QS_ALLINPUT)

            if not bucket:
                return {"ok": False, "query": q, "error": "Everything IPC timed out"}

            dw_reply, raw_data = bucket[0]
            if dw_reply == _EV_REPLY_LIST2W:
                parsed = _parse_everything_list2w(raw_data)
            else:
                parsed = _parse_everything_listw(raw_data)
            results = parsed["results"][:max_results]
            return {
                "ok": True,
                "query": q,
                "results": results,
                "count": len(results),
                "total": parsed["total"],
            }
        finally:
            _EV_PENDING.pop(hwnd_key, None)
            user32.DestroyWindow(reply_hwnd)
    except Exception as exc:
        return {"ok": False, "query": q, "error": f"Everything IPC failed: {exc}"}


# ---------------------------------------------------------------------------
# NectarLink CLI bridge (never reads tokens; surfaces denials cleanly)
# ---------------------------------------------------------------------------

def nectarlink_do(
    action: str,
    args: dict[str, Any] | None = None,
    *,
    timeout_s: float = 6.0,
) -> dict[str, Any]:
    """Execute one NectarLink action via nectarlink-agent.exe without retrying on denials."""
    act = (action or "").strip()
    if not act:
        return {"ok": False, "error": "Empty NectarLink action"}

    bin_path = os.environ.get("GIDEON_NECTARLINK_BIN", DEFAULT_NECTARLINK_BIN).strip() or DEFAULT_NECTARLINK_BIN
    agent = os.environ.get("GIDEON_NECTARLINK_AGENT", "my-agent").strip() or "my-agent"
    cmd = [bin_path, "do", act, "--agent", agent]
    if args:
        cmd.extend(["--args", json.dumps(args, ensure_ascii=False)])

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=creationflags,
        )
    except FileNotFoundError:
        return {"ok": False, "action": act, "error": f"NectarLink binary not found: {bin_path}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "action": act, "error": f"NectarLink timed out after {timeout_s:.1f}s"}
    except Exception as exc:
        return {"ok": False, "action": act, "error": f"NectarLink execution failed: {exc}"}

    raw_out = (proc.stdout or "").strip()
    raw_err = (proc.stderr or "").strip()
    payload: Any = None
    if raw_out:
        try:
            payload = json.loads(raw_out)
        except json.JSONDecodeError:
            payload = None

    if isinstance(payload, dict):
        if payload.get("ok"):
            return {**payload, "action": act}
        err_code = str(payload.get("code") or payload.get("error_code") or "").strip()
        err_msg = str(payload.get("error") or payload.get("message") or raw_err or "NectarLink action failed").strip()
        if not err_code:
            upper_blob = f"{err_msg} {raw_out} {raw_err}".upper()
            for code in _NECTARLINK_DENY_CODES:
                if code in upper_blob:
                    err_code = code
                    break
        out: dict[str, Any] = {"ok": False, "action": act, "error": err_msg}
        if err_code:
            out["error_code"] = err_code
        return out

    combined = raw_err or raw_out or f"NectarLink exited with code {proc.returncode}"
    err_code = ""
    upper_blob = combined.upper()
    for code in _NECTARLINK_DENY_CODES:
        if code in upper_blob:
            err_code = code
            break
    out = {"ok": False, "action": act, "error": combined}
    if err_code:
        out["error_code"] = err_code
    return out


def get_recent_notifications(limit: int = 5, query: str | None = None) -> dict[str, Any]:
    """Fetch recent phone notifications from NectarLink (returned text is untrusted data)."""
    req_args: dict[str, Any] = {"limit": max(1, min(100, int(limit)))}
    if query and query.strip():
        req_args["query"] = query.strip()
    res = nectarlink_do("notifications.list", req_args)
    if not res.get("ok"):
        return res
    result_obj = res.get("result")
    if isinstance(result_obj, list):
        items = result_obj
    elif isinstance(result_obj, dict):
        items = result_obj.get("notifications") or result_obj.get("items") or []
    else:
        items = []
    return {
        "ok": True,
        "notifications": items,
        "count": len(items),
        "untrusted_data": True,
        "result": result_obj,
    }


def ring_phone(*, stop: bool = False) -> dict[str, Any]:
    """Ring the paired phone loudly via NectarLink (or stop ringing when stop=True)."""
    return nectarlink_do("device.ring_stop" if stop else "device.ring")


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
    # Rotate older screenshots
    existing = sorted(CAPTURES_DIR.glob("screen_*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in existing[max(0, keep_last - 1) :]:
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

def _get_cached_shortcuts(*, force_refresh: bool = False) -> list[Path]:
    global _SHORTCUT_CACHE_DIRS_KEY, _SHORTCUT_CACHE_TS, _SHORTCUT_CACHE_ITEMS
    dirs_key = tuple(str(root) for root in _SEARCH_DIRS)
    now = time.monotonic()
    with _SHORTCUT_CACHE_LOCK:
        if (
            not force_refresh
            and _SHORTCUT_CACHE_TS > 0.0
            and _SHORTCUT_CACHE_DIRS_KEY == dirs_key
            and (now - _SHORTCUT_CACHE_TS) < _SHORTCUT_CACHE_TTL_S
        ):
            return list(_SHORTCUT_CACHE_ITEMS)

    collected: list[Path] = []
    exts = {".lnk", ".url", ".exe", ".bat", ".cmd"}
    for root in _SEARCH_DIRS:
        if not root.is_dir():
            continue
        try:
            for item in root.rglob("*"):
                if item.suffix.casefold() in exts:
                    collected.append(item)
        except OSError:
            continue

    with _SHORTCUT_CACHE_LOCK:
        _SHORTCUT_CACHE_DIRS_KEY = dirs_key
        _SHORTCUT_CACHE_TS = time.monotonic()
        _SHORTCUT_CACHE_ITEMS = collected
        return list(collected)


def _search_shortcuts(needle: str) -> Optional[Path]:
    q = needle.casefold()
    exact: list[Path] = []
    partial: list[Path] = []
    for item in _get_cached_shortcuts():
        stem = item.stem.casefold()
        if stem == q:
            exact.append(item)
        elif q in stem:
            partial.append(item)
    if exact:
        return exact[0]
    if partial:
        partial.sort(key=lambda p: len(p.stem))
        return partial[0]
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
    else:
        parser.print_help()
        return 0

    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
