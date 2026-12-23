"""Native Win32 + 2x Supersampled Pillow / GDI+ click-through pill HUD for GIDEON Windows.

Renders an Apple Dynamic Island-styled status pill anchored at top-center
(below Windhawk's Dynamic Island by default) using ``UpdateLayeredWindow``
with a 2x supersampled Pillow renderer (LANCZOS downsample + SF Pro OTF fonts +
premultiplied BGRA DIB output) and automatic ``gdiplus.dll`` fallback.

IPC Inputs:
1. Atomic state JSON file: ``%LOCALAPPDATA%\\gideon-win\\state.json``
2. Optional push Named Pipe: ``\\\\.\\pipe\\gideon-ui`` (newline-delimited JSON)

Headless logic lives in :class:`HudStateController` so all state transitions,
fade/hide timings, truncation, fullscreen suppression, and geometry calculations
are unit-tested without spawning a Win32 window.
"""
from __future__ import annotations

import argparse
from collections import OrderedDict
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, replace
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Optional
import uuid
import webbrowser

import answer_view_win
from hud_status_win import (
    DOMAIN_ACCENTS,
    HudActivity,
    HudResolvedStatus,
    format_capture_elapsed,
    resolve_activity_status,
    should_preserve_recording_ownership,
)

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont
    _PILLOW_AVAILABLE = True
except ImportError:  # pragma: no cover - optional fallback path
    Image = None  # type: ignore[assignment]
    ImageChops = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFilter = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    _PILLOW_AVAILABLE = False


DEFAULT_PIPE_NAME = r"\\.\pipe\gideon-ui"
DEFAULT_Y_OFFSET_WITH_ISLAND = 58
DEFAULT_Y_OFFSET_STANDALONE = 14
DEFAULT_IDLE_HOLD_S = 2.2
DEFAULT_FADE_S = 0.26
DEFAULT_APPEAR_FADE_S = 0.08
DICTATION_APPEAR_FADE_S = 0.06
DICTATION_PASTED_HOLD_S = 0.85
DICTATION_COPIED_HOLD_S = 1.4
DICTATION_FADE_S = 0.22
PLASMA_IGNITE_DURATION_S = 0.85
AUDIO_LEVEL_FRESH_S = 0.35
AUDIO_SILENCE_THRESHOLD = 0.03
DEFAULT_STALE_STATE_S = 60.0
DEFAULT_LISTENING_HOT_MIC_STALE_S = 15.0
DEFAULT_LISTENING_PTT_STALE_S = 35.0

PILL_HEIGHT_PX = 42
DICTATION_PILL_WIDTH_PX = 212
MAX_PILL_WIDTH_PX = 540
SHADOW_PAD_X = 14
SHADOW_PAD_TOP = 10
SHADOW_PAD_BOTTOM = 18
PRIMARY_FONT_SIZE_PX = 15.5
DICTATION_TEXT_FONT_SIZE_PX = 13.0
BADGE_FONT_SIZE_PX = 11.5

HUD_STYLE_PLASMA = "plasma"
HUD_STYLE_COMPACT_BOTTOM = "compact_bottom"
_COMPACT_BOTTOM_ALIASES = frozenset({
    "compact_bottom",
    "wispr",
    "bottom_pill",
    "compact-bottom",
    "bottom-pill",
    "bottom",
})
DEFAULT_BOTTOM_MARGIN_PX = 18

# Ultra-minimal dictation-only bottom pill (exact Astra spec)
COMPACT_BOTTOM_PILL_W_PX = 92
COMPACT_BOTTOM_PILL_H_PX = 28
COMPACT_BOTTOM_PILL_RADIUS_PX = 14
COMPACT_BOTTOM_CANVAS_W_PX = COMPACT_BOTTOM_PILL_W_PX + 2 * SHADOW_PAD_X  # 120
COMPACT_BOTTOM_CANVAS_H_PX = COMPACT_BOTTOM_PILL_H_PX + SHADOW_PAD_TOP + SHADOW_PAD_BOTTOM  # 56
COMPACT_BOTTOM_PLASMA_W_PX = 66
COMPACT_BOTTOM_PLASMA_H_PX = 18
COMPACT_BOTTOM_PEAK_DISP_PX = 6.0
COMPACT_BOTTOM_LOCK_LIFT_S = 0.14
COMPACT_BOTTOM_FINALIZE_CYCLE_S = 1.2
COMPACT_BOTTOM_ACK_PASTED_W_PX = 108
COMPACT_BOTTOM_ACK_COPIED_W_PX = 116
COMPACT_BOTTOM_ACK_AUDIO_SAVED_W_PX = 138
COMPACT_BOTTOM_ACK_ERROR_MIN_W_PX = 128
COMPACT_BOTTOM_ACK_CROSSFADE_S = 0.12
COMPACT_BOTTOM_ACK_PASTED_HOLD_S = 0.85
COMPACT_BOTTOM_ACK_COPIED_HOLD_S = 1.40
COMPACT_BOTTOM_ACK_AUDIO_SAVED_HOLD_S = 1.60
COMPACT_BOTTOM_ACK_ERROR_HOLD_S = 3.50
COMPACT_BOTTOM_ACK_SETTLE_S = COMPACT_BOTTOM_ACK_CROSSFADE_S
COMPACT_BOTTOM_ACK_FADE_S = 0.18
COMPACT_BOTTOM_WIDTH_OMEGA = 32.0

# Native Dynamic Island expanded answer card (exact Astra spec)
EXPANDED_WIDTH_PX = 540
EXPANDED_MIN_HEIGHT_PX = 132
EXPANDED_MAX_HEIGHT_PX = 420
EXPANDED_MAX_WORK_H_FRAC = 0.48
EXPANDED_HEADER_H_PX = 42
EXPANDED_FOOTER_H_PX = 42
EXPANDED_BODY_PAD_X_PX = 18
EXPANDED_BODY_PAD_TOP_PX = 8
EXPANDED_BODY_PAD_BOTTOM_PX = 12
EXPANDED_ROW_H_PX = 32
EXPANDED_RADIUS_START_PX = 21.0
EXPANDED_RADIUS_END_PX = 24.0
EXPANDED_SCROLL_STEP_PX = 42.0
EXPANDED_OPEN_OMEGA_W = 18.0
EXPANDED_OPEN_OMEGA_H = 21.0
EXPANDED_CLOSE_OMEGA = 26.0
EXPANDED_INTERACTIVE_T = 0.15
EXPANDED_FOOTER_INTERACTIVE_T = 0.85
EXPANDED_REVEAL_T0 = 0.20
EXPANDED_REVEAL_T1 = 0.65

# Distinct follow-up popup class name (used by global Escape hook) & editor state machine
FOLLOWUP_POPUP_CLASS_NAME = "GideonHudFollowupPopup"
WM_APP_OPEN_FOLLOWUP = 0x8000 + 41
WM_APP_CHECK_FOCUS = 0x8000 + 42
WM_APP_FOLLOWUP_RESULT = 0x8000 + 43
FOLLOWUP_STATE_CLOSED = "CLOSED"
FOLLOWUP_STATE_OPENING = "OPENING"
FOLLOWUP_STATE_EDITING = "EDITING"
FOLLOWUP_STATE_SUBMITTING = "SUBMITTING"
FOLLOWUP_STATE_CLOSING = "CLOSING"

_READABLE_DICTATION_ERRORS = frozenset({
    "needs attention",
    "mic stalled",
    "copy failed",
    "audio failed",
})

_DOMAIN_BADGE_LABELS: dict[str, str] = {
    "pc_files": "FILES",
    "phone_files": "PHONE",
    "phone_to_pc": "PHONE",
    "pc_to_phone": "PHONE",
    "phone_notifications": "ALERTS",
    "phone_ring": "PHONE",
    "phone_contacts": "CONTACTS",
    "whatsapp": "WHATSAPP",
    "web": "WEB",
    "music": "MUSIC",
    "media_controls": "MEDIA",
    "windows_apps": "APPS",
    "screen": "SCREEN",
    "clipboard": "CLIPBOARD",
    "system_audio": "AUDIO",
    "codex": "CODEX",
    "warm_gideon": "GIDEON",
    "jori_speaking": "LIVE",
    "jori_listening": "LIVE",
    "dictation": "DICTATE",
    "reasoning": "GIDEON",
}

COMPACT_BOTTOM_LISTEN_H_PX = COMPACT_BOTTOM_PILL_H_PX
COMPACT_BOTTOM_PROC_H_PX = COMPACT_BOTTOM_PILL_H_PX
COMPACT_BOTTOM_ACK_H_PX = COMPACT_BOTTOM_PILL_H_PX
COMPACT_BOTTOM_LISTEN_MIN_W_PX = COMPACT_BOTTOM_PILL_W_PX
COMPACT_BOTTOM_PROC_MIN_W_PX = COMPACT_BOTTOM_PILL_W_PX
COMPACT_BOTTOM_ACK_MIN_W_PX = COMPACT_BOTTOM_PILL_W_PX
COMPACT_BOTTOM_MAX_W_PX = COMPACT_BOTTOM_PILL_W_PX
COMPACT_BOTTOM_PROC_MAX_W_PX = COMPACT_BOTTOM_PILL_W_PX
COMPACT_BOTTOM_LISTEN_FONT_PX = 12.0
COMPACT_BOTTOM_PROC_FONT_PX = 10.5
COMPACT_BOTTOM_ACK_FONT_PX = 11.5
COMPACT_BOTTOM_CHIP_FONT_PX = 9.5


def normalize_hud_style(raw: str = "") -> str:
    """Normalize HUD style string to ``plasma`` (default) or ``compact_bottom``."""
    val = str(raw or "").strip().lower()
    if val in _COMPACT_BOTTOM_ALIASES:
        return HUD_STYLE_COMPACT_BOTTOM
    return HUD_STYLE_PLASMA


def resolve_hud_style(explicit: Optional[str] = None) -> str:
    """Resolve active HUD style from explicit override or ``GIDEON_HUD_STYLE`` env var."""
    if explicit is not None and str(explicit).strip():
        return normalize_hud_style(explicit)
    env_val = os.environ.get("GIDEON_HUD_STYLE", "").strip()
    if env_val:
        return normalize_hud_style(env_val)
    return HUD_STYLE_PLASMA

MARQUEE_HOLD_START_S = 0.45
MARQUEE_SPEED_PX_S = 92.0
MARQUEE_HOLD_END_S = 2.0
MARQUEE_FEATHER_PX = 14
TAIL_TRACK_MAX_SPEED_PX_S = 260.0
LIVE_SPEAKING_MAX_SPEED_PX_S = 640.0

PLASMA_WIDTH_PX = 56.0
DICTATION_PLASMA_WIDTH_PX = 44.0
PLASMA_HEIGHT_PX = 24.0
PLASMA_PATCH_W_PX = 58
PLASMA_PATCH_H_PX = 28

ACTIVE_POLL_INTERVAL_S = 1.0 / 60.0  # Locked 60 FPS while active/animating/fading
IDLE_POLL_INTERVAL_S = 0.10          # 10 Hz low-CPU poll while completely hidden & idle

VALID_STATES = ("idle", "listening", "transcribing", "thinking", "speaking", "error")

DICTATION_ACCENT_HEX = "#9B72CF"
GIDEON_ACCENT_HEX = "#FB923C"
_GIDEON_ENGINES = frozenset({"codex", "hydrogen", "warm_gideon", "gideon"})

STATE_ACCENT_HEX: dict[str, str] = {
    "idle": "#94A3B8",
    "listening": "#38BDF8",
    "transcribing": DICTATION_ACCENT_HEX,
    "thinking": "#FBBF24",
    "speaking": "#34D399",
    "error": "#FB7185",
}

ENGINE_LABELS: dict[str, str] = {
    "codex": "CODEX",
    "hydrogen": "HYDROGEN",
    "agy": "AGY",
    "local_music": "MUSIC",
    "reflex": "FAST",
    "win_tools": "FAST",
    "gemini_live": "4 LIVE",
    "gemini_transcribe_live": "LIVE STT",
    "groq": "GROQ",
    "dictation": "DICTATE",
}

MODEL_BADGE_MAP: dict[str, str] = {
    "gemini-4-hydrogen": "HYDROGEN",
    "hydrogen": "HYDROGEN",
    "gemini-helium": "HELIUM",
    "helium": "HELIUM",
    "gemini-4-live": "4 LIVE",
    "models/gemini-4-live": "4 LIVE",
    "gemini-3.8-live": "3.8 LIVE",
    "gemini-transcribe-live-1": "LIVE STT",
    "groq": "GROQ",
    "dictation": "DICTATE",
    "gemini-2.5-flash": "2.5 FLASH",
    "gemini-3.5-flash-lite": "3.5 LITE",
    "gemini-3.5-flash": "3.5 FLASH",
    "gemini-3-flash-preview": "3 FLASH",
    "gemini-3-flash": "3 FLASH",
    "gemini-4-neon": "NEON",
    "gemini-4-carbon": "CARBON",
    "gpt-6.1-terra": "CODEX",
    "codex": "CODEX",
    "agy": "AGY",
    "local_music": "MUSIC",
    "win_tools": "FAST",
    "reflex": "FAST",
}


def format_model_badge(model: str = "", engine: str = "") -> str:
    """Map an active model/engine pair to a concise uppercase pill badge."""
    m = str(model or "").strip().lower()
    e = str(engine or "").strip().lower()
    if m:
        mapped = MODEL_BADGE_MAP.get(m)
        if mapped:
            return mapped
        if m.startswith("gemini-"):
            cleaned = m[len("gemini-"):]
            if cleaned.endswith("-preview"):
                cleaned = cleaned[: -len("-preview")]
            cleaned = " ".join(cleaned.replace("-", " ").split()).upper()
            if cleaned:
                return cleaned
        if m.startswith("gpt-"):
            return "CODEX"
        if e == "dictation" and m != "dictation":
            return " ".join(m.replace("-", " ").replace("_", " ").split()).upper()[:14]
    if e:
        mapped_e = ENGINE_LABELS.get(e)
        if mapped_e:
            return mapped_e
        return " ".join(e.replace("_", " ").split()).upper()[:14]
    if m:
        return " ".join(m.replace("-", " ").replace("_", " ").split()).upper()[:14]
    return ""


def default_hide_in_fullscreen() -> bool:
    """Default False so the HUD stays visible over fullscreen apps like Dynamic Island."""
    raw = os.environ.get("GIDEON_HUD_HIDE_FULLSCREEN", "").strip().lower()
    return raw in ("1", "true", "yes", "on")

_SHELL_WINDOW_CLASSES = frozenset({
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
})


def default_state_file() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return base / "gideon-win" / "state.json"


def default_audio_level_file() -> Path:
    override = os.environ.get("GIDEON_AUDIO_LEVEL_FILE", "").strip()
    if override:
        return Path(override)
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return base / "gideon-win" / "audio_level.bin"


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        return (56, 189, 248)
    try:
        return (
            int(cleaned[0:2], 16),
            int(cleaned[2:4], 16),
            int(cleaned[4:6], 16),
        )
    except ValueError:
        return (56, 189, 248)


def truncate_text(text: str, max_chars: int) -> str:
    clean = " ".join(str(text or "").split())
    if max_chars <= 0:
        return ""
    if len(clean) <= max_chars:
        return clean
    if max_chars <= 3:
        return clean[:max_chars]
    return clean[: max_chars - 3].rstrip() + "..."


def truncate_text_tail(text: str, max_chars: int) -> str:
    """Collapse whitespace and keep the latest ``max_chars`` tail when text overflows."""
    clean = " ".join(str(text or "").split())
    if max_chars <= 0:
        return ""
    if len(clean) <= max_chars:
        return clean
    if max_chars <= 3:
        return clean[-max_chars:]
    budget = max_chars - 3
    tail = clean[-budget:]
    if len(clean) > budget and clean[-budget - 1] != " ":
        space_idx = tail.find(" ")
        if 0 < space_idx < len(tail) // 2:
            tail = tail[space_idx + 1 :]
    return "..." + tail.lstrip()


_PLACEHOLDER_TEXTS = frozenset({"listening", "transcribing", "thinking", "speaking", "ready"})
_PUNCT_STRIP_RE = re.compile(r"[^\w\s]+")


def _norm_for_continuation(text: str) -> str:
    return " ".join(_PUNCT_STRIP_RE.sub("", text.lower()).split())


def _is_live_text_continuation(prev_text: str, new_text: str) -> bool:
    """Return True if ``new_text`` extends or mildly revises ``prev_text`` in a live stream."""
    prev_s = (prev_text or "").strip()
    new_s = (new_text or "").strip()
    if not prev_s or not new_s:
        return False
    if prev_s.lower() in _PLACEHOLDER_TEXTS:
        return False

    p_low = prev_s.lower()
    n_low = new_s.lower()
    prefix_len = min(10, len(p_low))
    if prefix_len >= 1 and n_low.startswith(p_low[:prefix_len]):
        return True

    p_norm = _norm_for_continuation(prev_s)
    n_norm = _norm_for_continuation(new_s)
    if not p_norm or not n_norm:
        return False
    norm_prefix_len = min(10, len(p_norm))
    if norm_prefix_len >= 1 and n_norm.startswith(p_norm[:norm_prefix_len]):
        return True

    if len(p_norm) >= 14:
        span = min(20, len(p_norm))
        for start in (
            0,
            max(0, len(p_norm) // 3),
            max(0, (len(p_norm) * 2) // 3),
            max(0, len(p_norm) - span),
        ):
            chunk = p_norm[start : start + span].strip()
            if len(chunk) >= 14 and chunk in n_norm:
                return True

    p_words = p_norm.split()
    n_words = n_norm.split()
    if len(p_words) >= 2 and len(n_words) >= 2:
        n_pairs = {(n_words[i], n_words[i + 1]) for i in range(len(n_words) - 1)}
        for i in range(len(p_words) - 1):
            pair = (p_words[i], p_words[i + 1])
            if (len(pair[0]) + len(pair[1]) >= 7) and pair in n_pairs:
                return True

    return False


def _normalize_hud_state(state_raw: str, detail: str = "") -> str:
    """Normalize HUD state, treating dictation-tagged listening payloads as ``transcribing``."""
    s = str(state_raw or "idle").strip().lower()
    if s not in VALID_STATES:
        return "idle"
    if s == "listening":
        detail_lc = str(detail or "").lower()
        if "dictat" in detail_lc or "transcrib" in detail_lc:
            return "transcribing"
    return s


_DICTATION_WARNINGS = {"live stalled", "retrying", "local audio", "recovering", "mic stalled"}
_DICTATION_RESULTS = {"audio saved", "copy failed", "audio failed", "needs attention"}
_DICTATION_SILENT_MODES = frozenset({
    "stopping",
    "cleaning up",
    "pasted",
    "copied",
    "audio saved",
    "copy failed",
    "audio failed",
    "needs attention",
    "mic stalled",
    "recovering",
})


def _is_active_healthy_capture(snap: "HudSnapshot") -> bool:
    return bool(
        snap.state == "transcribing"
        and snap.recording_active
        and snap.capture_health.strip().lower() == "healthy"
    )


def _dictation_stream_substatus(snap: "HudSnapshot") -> str:
    stream_lc = snap.stream_health.strip().lower()
    if stream_lc in {"live stalled", "retrying", "reconnecting"}:
        return "Reconnecting"
    if stream_lc in {"local audio", "recording locally"}:
        return "Recording locally"
    if snap.activity is not None and snap.activity.domain == "dictation" and snap.activity.action == "recording":
        tgt_lc = snap.activity.target.strip().lower()
        if tgt_lc == "reconnecting":
            return "Reconnecting"
        if tgt_lc == "recording locally":
            return "Recording locally"
    return ""


def _resolve_dictation_mode(state: str, detail: str = "", engine: str = "") -> str:
    """Classify dictation HUD sub-mode (``held``, ``locked``, ``stopping``, ``pasted``, ``copied``)."""
    state_lc = str(state or "").strip().lower()
    detail_lc = str(detail or "").strip().lower()
    engine_lc = str(engine or "").strip().lower()

    if state_lc == "transcribing" and detail_lc in _DICTATION_WARNINGS | _DICTATION_RESULTS:
        return detail_lc
    if (engine_lc == "dictation" or state_lc == "transcribing") and detail_lc in {"pasted", "copied"}:
        return detail_lc
    if (state_lc == "transcribing" or engine_lc == "dictation") and (
        detail_lc in {"cleaning up", "cleaning up (cloud)", "cleaning up · cloud", "cleaning up (local)"}
        or detail_lc.startswith("cleaning up")
    ):
        return "cleaning up"
    if (state_lc == "transcribing" or engine_lc == "dictation") and detail_lc in {
        "finalizing",
        "finalizing live",
        "transcribing recorded audio",
        "stopping",
        "pasting...",
    }:
        return "stopping"
    if state_lc == "transcribing":
        if "locked" in detail_lc:
            return "locked"
        return "held"
    return ""


def _resolve_accent_hex(snap: "HudSnapshot", effective_state: str, dictation_mode: str = "") -> str:
    """Resolve pill accent hex, preferring structured :class:`HudActivity` semantics when present."""
    if _is_active_healthy_capture(snap):
        return STATE_ACCENT_HEX["transcribing"]
    if snap.activity is not None:
        return resolve_activity_status(
            snap.activity,
            state=effective_state,
            detail=snap.detail,
            transcript=snap.transcript,
            reply=snap.reply,
            engine=snap.engine,
        ).accent_hex
    if dictation_mode in {"mic stalled", "copy failed", "audio failed", "needs attention"}:
        return "#FB7185"
    if dictation_mode in _DICTATION_WARNINGS or dictation_mode == "audio saved":
        return "#FBBF24"
    if dictation_mode or effective_state == "transcribing":
        return STATE_ACCENT_HEX["transcribing"]
    if effective_state in ("speaking", "listening"):
        engine_lc = snap.engine.strip().lower()
        detail_lc = snap.detail.strip().lower()
        if engine_lc in _GIDEON_ENGINES or "gideon" in detail_lc:
            return GIDEON_ACCENT_HEX
    return STATE_ACCENT_HEX.get(effective_state, STATE_ACCENT_HEX["idle"])


def _is_windows() -> bool:
    return sys.platform == "win32"


def _log_hud_diag(event: str, **fields: Any) -> None:
    """Append sanitized diagnostic record (NEVER include user draft text)."""
    record: dict[str, Any] = {
        "ts": round(time.time(), 3),
        "event": str(event or ""),
    }
    for key, val in fields.items():
        if key.lower() in {"draft", "text", "question", "payload", "body"}:
            continue
        record[key] = val
    try:
        log_dir_env = os.environ.get("GIDEON_LOG_DIR", "").strip()
        if log_dir_env:
            log_dir = Path(log_dir_env)
        else:
            local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
            log_dir = (Path(local_app_data) / "gideon-win" / "logs") if local_app_data else (Path.home() / "AppData" / "Local" / "gideon-win" / "logs")
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "hud_diag.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=True) + "\n")
    except Exception:
        pass


def configure_win64_signatures(
    user32: Any = None,
    kernel32: Any = None,
    gdi32: Any = None,
) -> None:
    """Explicitly declare Win64 pointer-sized ctypes argtypes/restype for HUD Win32 APIs."""
    if not _is_windows():
        return
    if kernel32 is not None:
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.GetLastError.argtypes = []
        kernel32.GetLastError.restype = wintypes.DWORD
        if hasattr(kernel32, "PeekNamedPipe"):
            kernel32.PeekNamedPipe.argtypes = [
                wintypes.HANDLE,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.PeekNamedPipe.restype = wintypes.BOOL
    if user32 is not None:
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.MonitorFromWindow.restype = wintypes.HMONITOR
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        if hasattr(user32, "GetDpiForWindow"):
            user32.GetDpiForWindow.argtypes = [wintypes.HWND]
            user32.GetDpiForWindow.restype = wintypes.UINT
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        user32.PeekMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.TranslateMessage.restype = wintypes.BOOL
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = ctypes.c_ssize_t
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.PostQuitMessage.restype = None
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallWindowProcW.restype = ctypes.c_ssize_t
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.GetFocus.argtypes = []
        user32.GetFocus.restype = wintypes.HWND
        user32.SetFocus.argtypes = [wintypes.HWND]
        user32.SetFocus.restype = wintypes.HWND
        user32.GetCapture.argtypes = []
        user32.GetCapture.restype = wintypes.HWND
        user32.SetCapture.argtypes = [wintypes.HWND]
        user32.SetCapture.restype = wintypes.HWND
        user32.ReleaseCapture.argtypes = []
        user32.ReleaseCapture.restype = wintypes.BOOL
        user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.c_void_p]
        user32.ClientToScreen.restype = wintypes.BOOL
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsChild.argtypes = [wintypes.HWND, wintypes.HWND]
        user32.IsChild.restype = wintypes.BOOL
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
        user32.SystemParametersInfoW.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        set_long_ptr = getattr(user32, "SetWindowLongPtrW", user32.GetWindowLongW)
        if hasattr(user32, "SetWindowLongPtrW"):
            set_long_ptr = user32.SetWindowLongPtrW
            set_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            set_long_ptr.restype = ctypes.c_ssize_t
        if hasattr(user32, "GetWindowLongPtrW"):
            get_long_ptr = user32.GetWindowLongPtrW
            get_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
            get_long_ptr.restype = ctypes.c_ssize_t
        user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        user32.SetWindowTextW.restype = wintypes.BOOL
        user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32.LoadCursorW.restype = wintypes.HANDLE
        user32.SetCursor.argtypes = [wintypes.HANDLE]
        user32.SetCursor.restype = wintypes.HANDLE
    if gdi32 is not None:
        gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
        gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
        gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
        gdi32.SetTextColor.restype = wintypes.COLORREF
        gdi32.SetBkColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
        gdi32.SetBkColor.restype = wintypes.COLORREF
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.CreateFontW.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.LPCWSTR,
        ]
        gdi32.CreateFontW.restype = wintypes.HFONT


def _get_win32_dlls() -> tuple[Any, Any, Any]:
    """Return ``(user32, kernel32, gdi32)`` configured with ``use_last_error=True`` and Win64 types."""
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    g32 = ctypes.WinDLL("gdi32", use_last_error=True)
    configure_win64_signatures(u32, k32, g32)
    return (u32, k32, g32)


def is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` is a running OS process."""
    if pid <= 0:
        return False
    if not _is_windows():
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    configure_win64_signatures(kernel32=kernel32)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        err = ctypes.get_last_error()
        # ERROR_ACCESS_DENIED (5) means the process exists at higher privilege.
        return err == 5
    try:
        exit_code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _inline_win32_fullscreen_active() -> bool:
    """Fallback Win32 fullscreen check when ``win_tools`` is unavailable."""
    if not _is_windows():
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        configure_win64_signatures(user32=user32)
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        cls_buf = ctypes.create_unicode_buffer(64)
        if user32.GetClassNameW(hwnd, cls_buf, 64) > 0:
            if cls_buf.value in _SHELL_WINDOW_CLASSES:
                return False

        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return False

        MONITOR_DEFAULTTONEAREST = 2
        hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return False

        class MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return False

        mon = mi.rcMonitor
        tol = 2
        return (
            rect.left <= mon.left + tol
            and rect.top <= mon.top + tol
            and rect.right >= mon.right - tol
            and rect.bottom >= mon.bottom - tol
        )
    except Exception:
        return False


def default_fullscreen_checker() -> bool:
    """Use ``win_tools.is_fullscreen_active()`` when importable, else inline Win32."""
    try:
        from win_tools import is_fullscreen_active  # type: ignore

        return bool(is_fullscreen_active())
    except Exception:
        return _inline_win32_fullscreen_active()


def find_dynamic_island_hwnd() -> int:
    """Return the Windhawk Dynamic Island overlay HWND if present, else 0."""
    if not _is_windows():
        return 0
    try:
        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        hwnd = user32.FindWindowW("Windhawk.DynamicIslandForWindows", None)
        return int(hwnd) if hwnd else 0
    except Exception:
        return 0


def detect_dynamic_island_active() -> bool:
    """Best-effort fast check whether Windhawk Dynamic Island is active."""
    if not _is_windows():
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        SYNCHRONIZE = 0x00100000
        h_mutex = kernel32.OpenMutexW(
            SYNCHRONIZE, False, "windhawk-tool-mod_dynamic-island-for-windows"
        )
        if h_mutex:
            kernel32.CloseHandle(h_mutex)
            return True
        if kernel32.GetLastError() == 5:  # ERROR_ACCESS_DENIED => mutex exists
            return True
    except Exception:
        pass
    return find_dynamic_island_hwnd() != 0


def compute_topmost_insert_after(
    di_hwnd: int,
    di_visible: bool,
    di_topmost: bool,
    self_hwnd: int = 0,
) -> int:
    """Return the ``hWndInsertAfter`` target for Z-order placement.

    When Windhawk's Dynamic Island window is visible and topmost, place the
    GIDEON pill directly *behind* it inside the topmost band so GIDEON stays
    above normal/fullscreen windows without ever triggering Dynamic Island's
    ``EnsureTopmost`` tug-of-war. Otherwise return ``-1`` (``HWND_TOPMOST``).
    """
    if di_hwnd and di_hwnd != self_hwnd and di_visible and di_topmost:
        return int(di_hwnd)
    return -1


def resolve_y_offset(
    explicit_y_offset: Optional[int] = None,
    dynamic_island_active: Optional[bool] = None,
) -> int:
    if explicit_y_offset is not None:
        return int(explicit_y_offset)
    env_val = os.environ.get("GIDEON_HUD_Y_OFFSET", "").strip()
    if env_val:
        try:
            return int(env_val)
        except ValueError:
            pass
    if dynamic_island_active is None:
        dynamic_island_active = detect_dynamic_island_active()
    return DEFAULT_Y_OFFSET_WITH_ISLAND if dynamic_island_active else DEFAULT_Y_OFFSET_STANDALONE


@dataclass(frozen=True)
class HudSnapshot:
    state: str = "idle"
    detail: str = ""
    transcript: str = ""
    reply: str = ""
    engine: str = ""
    model: str = ""
    hot_mic: bool = False
    ts: float = 0.0
    pid: int = 0
    recording_id: str = ""
    recording_active: bool = False
    heartbeat_seq: int = 0
    captured_samples: int = 0
    activity: Optional[HudActivity] = None
    background_job_active: bool = False
    elapsed_s: float = 0.0
    capture_health: str = ""
    stream_health: str = ""
    hud_style: str = ""
    destination_app: str = ""
    answer_revision: int = 0
    answer_active: bool = False
    answer_domain: str = ""
    _answer_active_explicit: bool = False

    @classmethod
    def from_payload(cls, raw: dict[str, Any]) -> "HudSnapshot":
        detail = truncate_text(str(raw.get("detail", "") or ""), 96)
        state = _normalize_hud_state(str(raw.get("state", "idle") or "idle"), detail)
        transcript = truncate_text_tail(str(raw.get("transcript", "") or ""), 260)
        reply = truncate_text(str(raw.get("reply", "") or ""), 420)
        engine = str(raw.get("engine", "") or "").strip().lower()
        model = str(raw.get("model", "") or "").strip().lower()
        hot_mic = bool(raw.get("hot_mic", False))
        activity = HudActivity.from_dict(raw.get("activity"))
        hud_style = str(raw.get("hud_style", "") or "").strip().lower()
        destination_app = truncate_text(str(raw.get("destination_app", "") or ""), 32)
        answer_domain = str(raw.get("answer_domain", "") or "").strip().lower()
        has_answer_active = "answer_active" in raw and raw.get("answer_active") is not None
        answer_active = bool(raw.get("answer_active", False)) if has_answer_active else False
        try:
            answer_revision = max(0, int(raw.get("answer_revision", 0) or 0))
        except (TypeError, ValueError):
            answer_revision = 0
        try:
            ts = float(raw.get("ts", 0.0) or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        try:
            pid = int(raw.get("pid", 0) or 0)
        except (TypeError, ValueError):
            pid = 0
        try:
            seq = int(raw.get("heartbeat_seq", 0))
            samples = int(raw.get("captured_samples", 0))
        except (ValueError, TypeError):
            seq = samples = 0
        try:
            elapsed_s = max(0.0, float(raw.get("elapsed_s", 0.0) or 0.0))
        except (ValueError, TypeError):
            elapsed_s = 0.0
        return cls(
            recording_id=str(raw.get("recording_id") or ""),
            recording_active=bool(raw.get("recording_active")),
            heartbeat_seq=seq,
            captured_samples=samples,
            activity=activity,
            background_job_active=bool(raw.get("background_job_active", False)),
            elapsed_s=elapsed_s,
            capture_health=str(raw.get("capture_health", "") or "").strip(),
            stream_health=str(raw.get("stream_health", "") or "").strip(),
            hud_style=hud_style,
            destination_app=destination_app,
            answer_revision=answer_revision,
            answer_active=answer_active,
            answer_domain=answer_domain,
            _answer_active_explicit=has_answer_active,
            state=state,
            detail=detail,
            transcript=transcript,
            reply=reply,
            engine=engine,
            model=model,
            hot_mic=hot_mic,
            ts=ts,
            pid=pid,
        )


@dataclass(frozen=True)
class HudRenderModel:
    visible: bool
    opacity: float
    state: str
    accent_hex: str
    primary_text: str
    secondary_text: str
    hot_mic: bool
    show_bars: bool
    show_pulse_dot: bool
    phase: float
    suppressed_fullscreen: bool
    poll_interval_s: float
    audio_level: float = 0.0
    ignite_t: float = -1.0
    kick: float = 0.0
    slide_y: float = 0.0
    pill_width_override: Optional[int] = None
    scroll_x: float = 0.0
    marquee_overflow_px: float = 0.0
    dictation_mode: str = ""
    listen_locked: bool = False
    glyph_kind: str = ""
    motion_kind: str = ""
    hud_style: str = HUD_STYLE_PLASMA
    destination_app: str = ""
    lock_boost: float = 0.0
    settle_t: float = -1.0
    recording_id: str = ""
    ack_kind: str = ""
    ack_label: str = ""
    ack_mix: float = 0.0
    ack_contract: float = 0.0
    bottom_error_fallback: bool = False
    answer_expanded: bool = False
    expand_t: float = 0.0
    expand_w: float = 0.0
    expand_h: float = 0.0
    scroll_y: float = 0.0
    scroll_fade: float = 0.0
    hover_id: str = ""
    pressed_id: str = ""
    copied_flash: float = 0.0


def _is_readable_dictation_error(model: HudRenderModel) -> bool:
    if model.state == "error" or str(getattr(model, "motion_kind", "") or "").strip().lower() == "error":
        return True
    dm = (getattr(model, "dictation_mode", "") or "").strip().lower()
    p_low = (getattr(model, "primary_text", "") or "").strip().lower()
    if dm in _READABLE_DICTATION_ERRORS or p_low in _READABLE_DICTATION_ERRORS:
        return True
    return any(err in p_low for err in _READABLE_DICTATION_ERRORS)


def _use_compact_bottom_style(model: HudRenderModel) -> bool:
    """Return True in hybrid ``compact_bottom`` mode for dictation states (and bottom error fallback).

    Jori Live, Warm Gideon, Codex, tools, and expanded answers ALWAYS remain in the Top Pill.
    Readable dictation errors stay in the Top Pill unless ``bottom_error_fallback`` is set
    because an expanded answer currently occupies the Top Pill.
    """
    if normalize_hud_style(getattr(model, "hud_style", HUD_STYLE_PLASMA)) != HUD_STYLE_COMPACT_BOTTOM:
        return False
    if getattr(model, "answer_expanded", False):
        return False
    if not _is_dictation_model(model):
        return False
    if _is_readable_dictation_error(model) and not getattr(model, "bottom_error_fallback", False):
        return False
    return True


def _is_compact_bottom(model: HudRenderModel) -> bool:
    return _use_compact_bottom_style(model)


def _minimal_bottom_ack_spec(model: HudRenderModel) -> Optional[tuple[str, str, int, float, str]]:
    """Return ``(ack_kind, label, width_1x, hold_s, accent_hex)`` for bottom dictation outcomes."""
    dm = _effective_dictation_mode(model)
    p_low = (model.primary_text or "").strip().lower()
    if getattr(model, "bottom_error_fallback", False) and _is_readable_dictation_error(model):
        if "copy failed" in dm or "copy failed" in p_low:
            label = "Copy failed"
        elif "mic stalled" in dm or "mic stalled" in p_low:
            label = "Mic stalled"
        elif "audio failed" in dm or "audio failed" in p_low:
            label = "Audio failed"
        else:
            label = "Needs attention"
        lbl_w = _measure_text_width(label, "primary", COMPACT_BOTTOM_ACK_FONT_PX)
        err_w = max(COMPACT_BOTTOM_ACK_ERROR_MIN_W_PX, int(math.ceil(lbl_w + 46.0)))
        return ("error", label, err_w, COMPACT_BOTTOM_ACK_ERROR_HOLD_S, "#FB7185")
    if dm == "pasted" or p_low == "pasted":
        return ("pasted", "Pasted", COMPACT_BOTTOM_ACK_PASTED_W_PX, COMPACT_BOTTOM_ACK_PASTED_HOLD_S, "#34D399")
    if dm == "copied" or p_low == "copied":
        return ("copied", "Copied", COMPACT_BOTTOM_ACK_COPIED_W_PX, COMPACT_BOTTOM_ACK_COPIED_HOLD_S, "#FBBF24")
    if dm == "audio saved" or p_low == "audio saved":
        return ("audio saved", "Audio saved", COMPACT_BOTTOM_ACK_AUDIO_SAVED_W_PX, COMPACT_BOTTOM_ACK_AUDIO_SAVED_HOLD_S, "#FBBF24")
    return None


def _minimal_bottom_motion_state(model: HudRenderModel) -> str:
    """Classify bottom dictation pill motion: ``listening``, ``locked``, ``finalizing``, or ``ack``."""
    if _minimal_bottom_ack_spec(model) is not None:
        return "ack"
    dm = _effective_dictation_mode(model)
    p_low = (model.primary_text or "").strip().lower()
    if (
        dm in ("stopping", "cleaning up", "recovering", "retrying", "live stalled", "local audio")
        or model.motion_kind == "indeterminate"
        or p_low.startswith(("finalizing", "transcribing recorded", "cleaning up", "pasting"))
    ):
        return "finalizing"
    if dm == "locked" or model.listen_locked or model.glyph_kind == "lock":
        return "locked"
    return "listening"


def _compact_bottom_phase(model: HudRenderModel) -> str:
    """Classify a model for ``compact_bottom`` layout: ``listening``, ``processing``, or ``ack``."""
    m = _minimal_bottom_motion_state(model)
    if m == "finalizing":
        return "processing"
    if m == "ack":
        return "ack"
    return "listening"


def _is_dictation_model(model: HudRenderModel) -> bool:
    return model.state == "transcribing" or bool(model.dictation_mode)


def _effective_dictation_mode(model: HudRenderModel) -> str:
    if model.dictation_mode:
        return model.dictation_mode
    if model.state == "transcribing":
        return "held"
    return ""


class AudioLevelReader:
    """Reads live audio RMS level from ``audio_level.bin`` (0.0 when missing/stale/silent)."""

    def __init__(
        self,
        path: Optional[Path] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.path = Path(path) if path is not None else default_audio_level_file()
        self._wall_clock = wall_clock or time.time

    def read_live_level(self) -> Optional[float]:
        try:
            with self.path.open("rb") as fh:
                raw = fh.read(16)
        except OSError:
            return None
        if len(raw) != 16:
            return None
        try:
            level, unix_ts = struct.unpack("<dd", raw)
        except struct.error:
            return None
        if not (math.isfinite(level) and math.isfinite(unix_ts)):
            return None
        if abs(float(self._wall_clock()) - unix_ts) > AUDIO_LEVEL_FRESH_S:
            return None
        return max(0.0, min(1.0, float(level)))

    def read_level(self, silence_floor: float = AUDIO_SILENCE_THRESHOLD) -> float:
        """Return live RMS level when fresh and >= ``silence_floor``, else 0.0."""
        live = self.read_live_level()
        if live is None or live < silence_floor:
            return 0.0
        return live

    @staticmethod
    def organic_fallback(state: str, phase: float) -> float:
        # Calm, straight filament on silence/stale audio (no artificial bounce).
        return 0.0


def _step_critically_damped_spring(
    current: float,
    velocity: float,
    target: float,
    dt: float,
    omega: float,
    snap_eps: float = 0.25,
) -> tuple[float, float]:
    """Advance an exact critically-damped 2nd-order spring over ``dt`` seconds."""
    if dt <= 0.0:
        return (current, velocity)
    x = current - target
    if abs(x) <= snap_eps and abs(velocity) <= snap_eps * 2.0:
        return (target, 0.0)
    exp_term = math.exp(-omega * dt)
    new_x = (x + (velocity + omega * x) * dt) * exp_term
    new_v = (velocity - (velocity + omega * x) * omega * dt) * exp_term
    if abs(new_x) <= snap_eps and abs(new_v) <= snap_eps * 2.0:
        return (target, 0.0)
    return (target + new_x, new_v)


class HudSpringAnimator:
    """60 FPS dt-driven spring animator for width morphing, slide-in/out, fade, and plasma."""

    def __init__(self, audio_reader: Optional[AudioLevelReader] = None) -> None:
        self._audio_reader = audio_reader or AudioLevelReader()
        self.current_width: Optional[float] = None
        self.width_vel: float = 0.0
        self.target_width: Optional[float] = None
        self.slide_y: float = -10.0
        self.slide_vel: float = 0.0
        self.opacity: float = 0.0
        self.audio_level: float = 0.0
        self.audio_slow: float = 0.0
        self.kick: float = 0.0
        self.plasma_phase: float = 0.0
        self.ignite_t: float = -1.0
        self._prev_state: str = "idle"
        self._was_visible: bool = False
        self._last_active_model: Optional[HudRenderModel] = None
        self.marquee_text: str = ""
        self.marquee_elapsed_s: float = 0.0
        self.scroll_x: float = 0.0
        self.marquee_overflow_px: float = 0.0
        self._marquee_state: str = "idle"
        self._live_speaking_active: bool = False
        # Ultra-minimal bottom dictation pill transitions & ack morph
        self._prev_listen_locked: bool = False
        self._lock_flash_s: float = -1.0
        self._ack_elapsed_s: float = -1.0
        self._ack_hold_s: float = 0.0
        self._ack_key: Optional[tuple[str, str]] = None
        self._ack_done_key: Optional[tuple[str, str]] = None
        self._ack_kind: str = ""
        self._ack_label: str = ""
        self.ack_mix: float = 0.0
        self.ack_contract: float = 0.0
        self.lock_boost: float = 0.0
        self.settle_t: float = -1.0
        # Dynamic Island expanded answer springs (isolated from compact resets!)
        self.expand_w: Optional[float] = None
        self.expand_w_vel: float = 0.0
        self.expand_h: Optional[float] = None
        self.expand_h_vel: float = 0.0
        self.expand_t: float = 0.0
        self.expand_t_vel: float = 0.0
        self.expand_target_w: float = float(EXPANDED_WIDTH_PX)
        self.expand_target_h: float = float(PILL_HEIGHT_PX)
        self._expand_active: bool = False

    @property
    def is_width_morphing(self) -> bool:
        if self.current_width is None or self.target_width is None:
            return False
        return abs(self.current_width - self.target_width) > 0.75

    @property
    def is_expanding(self) -> bool:
        return (
            self._expand_active
            or self.expand_t > 0.002
            or abs(self.expand_t_vel) > 0.01
        )

    @property
    def is_animating(self) -> bool:
        return (
            self._was_visible
            or self.opacity > 0.01
            or self.is_width_morphing
            or self.is_expanding
            or (0.0 <= self.ignite_t < 1.0)
            or (0.0 <= self._lock_flash_s < COMPACT_BOTTOM_LOCK_LIFT_S)
            or (0.0 <= self._ack_elapsed_s < (self._ack_hold_s + COMPACT_BOTTOM_ACK_FADE_S))
        )

    def reset_expand(self) -> None:
        self.expand_w = None
        self.expand_w_vel = 0.0
        self.expand_h = None
        self.expand_h_vel = 0.0
        self.expand_t = 0.0
        self.expand_t_vel = 0.0
        self._expand_active = False

    def reset_compact(self) -> None:
        """Reset compact pill state/opacity/audio/phase while PRESERVING expanded answer springs."""
        self.current_width = None
        self.width_vel = 0.0
        self.target_width = None
        self.slide_y = -10.0
        self.slide_vel = 0.0
        self.opacity = 0.0
        self.audio_level = 0.0
        self.audio_slow = 0.0
        self.ignite_t = -1.0
        self.kick = 0.0
        self._prev_state = "idle"
        self._was_visible = False
        self._last_active_model = None
        self.marquee_text = ""
        self.marquee_elapsed_s = 0.0
        self.scroll_x = 0.0
        self.marquee_overflow_px = 0.0
        self._marquee_state = "idle"
        self._live_speaking_active = False
        self._prev_listen_locked = False
        self._lock_flash_s = -1.0
        self._ack_elapsed_s = -1.0
        self._ack_hold_s = 0.0
        self._ack_key = None
        self._ack_kind = ""
        self._ack_label = ""
        self.ack_mix = 0.0
        self.ack_contract = 0.0
        self.lock_boost = 0.0
        self.settle_t = -1.0

    def reset_all(self) -> None:
        """Reset both compact pill and expanded answer animation lifecycles."""
        self.reset_compact()
        self._ack_done_key = None
        self.reset_expand()

    def reset(self) -> None:
        """Full lifecycle reset (compact + expanded). Use ``reset_compact()`` for compact fades."""
        self.reset_all()

    def update_expand(
        self,
        *,
        want_expanded: bool,
        compact_w: float,
        compact_h: float,
        expanded_w: float,
        expanded_h: float,
        dt: float,
    ) -> tuple[float, float, float]:
        """Step critically-damped expansion springs (open ω=18/21, close ω=26).

        Velocity is preserved seamlessly if open/close direction reverses mid-flight.
        Returns ``(expand_w, expand_h, expand_t)``.
        """
        dt = max(0.0, min(0.10, float(dt)))
        cw = float(compact_w)
        ch = float(compact_h)
        ew = float(expanded_w)
        eh = float(expanded_h)
        if self.expand_w is None:
            self.expand_w = cw
        if self.expand_h is None:
            self.expand_h = ch

        self._expand_active = bool(want_expanded)
        if want_expanded:
            tw, th, tt = ew, eh, 1.0
            omega_w = EXPANDED_OPEN_OMEGA_W
            omega_h = EXPANDED_OPEN_OMEGA_H
            omega_t = EXPANDED_OPEN_OMEGA_H
        else:
            tw, th, tt = cw, ch, 0.0
            omega_w = EXPANDED_CLOSE_OMEGA
            omega_h = EXPANDED_CLOSE_OMEGA
            omega_t = EXPANDED_CLOSE_OMEGA

        self.expand_target_w = tw
        self.expand_target_h = th
        if dt > 0.0:
            self.expand_w, self.expand_w_vel = _step_critically_damped_spring(
                self.expand_w, self.expand_w_vel, tw, dt, omega=omega_w, snap_eps=0.35
            )
            self.expand_h, self.expand_h_vel = _step_critically_damped_spring(
                self.expand_h, self.expand_h_vel, th, dt, omega=omega_h, snap_eps=0.35
            )
            self.expand_t, self.expand_t_vel = _step_critically_damped_spring(
                self.expand_t, self.expand_t_vel, tt, dt, omega=omega_t, snap_eps=0.002
            )
            self.expand_t = max(0.0, min(1.0, self.expand_t))
        return (self.expand_w, self.expand_h, self.expand_t)

    def update(
        self,
        model: HudRenderModel,
        target_pill_w: float,
        dt: float,
        dpi_scale: float = 1.0,
    ) -> HudRenderModel:
        dt = max(0.0, min(0.10, float(dt)))
        scale = max(0.75, min(2.5, float(dpi_scale)))

        if model.suppressed_fullscreen:
            # Preserve expanded answer animation state across transient fullscreen suppression.
            self.reset_compact()
            return model

        want_visible = bool(model.visible and model.opacity > 0.01)
        model_is_compact_bottom = _use_compact_bottom_style(model)
        model_ack_spec = _minimal_bottom_ack_spec(model) if (want_visible and model_is_compact_bottom) else None
        model_ack_key = ((model.recording_id or ""), model_ack_spec[0]) if model_ack_spec is not None else None

        # Suppress re-showing an already-finished (recording_id, ack_kind) from repeated snapshots
        if model_ack_key is not None and model_ack_key == self._ack_done_key:
            if not self._was_visible:
                return replace(
                    model,
                    visible=False,
                    opacity=0.0,
                    state="idle",
                    show_bars=False,
                    show_pulse_dot=False,
                    poll_interval_s=IDLE_POLL_INTERVAL_S,
                    ack_kind="",
                    ack_label="",
                    ack_mix=0.0,
                    ack_contract=1.0,
                )
            want_visible = False
        elif want_visible and model_is_compact_bottom and model_ack_spec is None:
            # New recording / listening / finalizing immediately clears any completed ack guard
            self._ack_done_key = None

        if want_visible:
            self._last_active_model = model

        base = model if want_visible else (self._last_active_model or model)
        model_is_dictation = _is_dictation_model(model)
        is_dictation = _is_dictation_model(base)
        is_compact_bottom = _use_compact_bottom_style(model)
        if want_visible and not self._was_visible:
            if model_is_compact_bottom and model_ack_spec is not None:
                # Start ack morphing out from the sleek 92px pill (or target if already wider)
                self.current_width = float(round(COMPACT_BOTTOM_PILL_W_PX * scale))
                self.width_vel = 0.0
                self.target_width = float(target_pill_w)
            else:
                self.current_width = float(target_pill_w)
                self.width_vel = 0.0
                self.target_width = float(target_pill_w)
            self.slide_y = 0.0 if (model_is_dictation or is_compact_bottom) else -10.0
            self.slide_vel = 0.0
            self.opacity = 0.0
            self.ignite_t = -1.0 if (model_is_dictation or is_compact_bottom) else 0.0
            self._prev_state = model.state
            self._prev_listen_locked = bool(model.listen_locked or model.dictation_mode == "locked")
            self._lock_flash_s = -1.0
            self._ack_elapsed_s = -1.0
            self._ack_hold_s = 0.0
            self._ack_key = None
            self._ack_kind = ""
            self._ack_label = ""
            self.ack_mix = 0.0
            self.ack_contract = 0.0
            self.lock_boost = 0.0
            self.settle_t = -1.0
            self._was_visible = True
        elif want_visible:
            if model_is_dictation or is_compact_bottom:
                self.ignite_t = -1.0
                self._prev_state = model.state
            elif model.state != self._prev_state and model.state in ("listening", "transcribing", "thinking", "speaking", "error"):
                self.ignite_t = 0.0
                self._prev_state = model.state
            now_locked = bool(model.listen_locked or model.dictation_mode == "locked")
            if now_locked and not self._prev_listen_locked:
                self._lock_flash_s = 0.0
            self._prev_listen_locked = now_locked
            # Ignore 1px live STT jitter while listening/transcribing once width has settled.
            if (
                base.state in ("listening", "transcribing")
                and not (model_is_compact_bottom and model_ack_spec is not None)
                and self.target_width is not None
                and not self.is_width_morphing
                and abs(float(target_pill_w) - self.target_width) <= 1.0
            ):
                pass
            else:
                self.target_width = float(target_pill_w)

        if not self._was_visible:
            return model

        base_is_compact_bottom = _use_compact_bottom_style(base)
        base_ack_spec = _minimal_bottom_ack_spec(base) if base_is_compact_bottom else None
        base_minimal_mode = "ack" if base_ack_spec is not None else (_minimal_bottom_motion_state(base) if base_is_compact_bottom else "")
        exiting = (not want_visible) or (model.state == "idle" and model.opacity < 0.999)
        target_slide = 0.0 if (is_dictation or base_is_compact_bottom) else (-8.0 if exiting else 0.0)
        target_opacity = 0.0 if not want_visible else float(model.opacity)
        appear_fade_s = DICTATION_APPEAR_FADE_S if is_dictation else DEFAULT_APPEAR_FADE_S
        exit_fade_s = (
            COMPACT_BOTTOM_ACK_FADE_S
            if (base_is_compact_bottom and base_minimal_mode == "ack")
            else (DICTATION_FADE_S if is_dictation else DEFAULT_FADE_S)
        )

        if dt > 0.0:
            if base_is_compact_bottom and base_ack_spec is not None:
                # Key ack deadline by (recording_id, ack_kind) so repeated snapshots NEVER restart it
                ack_key = ((base.recording_id or ""), base_ack_spec[0])
                if ack_key != self._ack_key:
                    self._ack_key = ack_key
                    self._ack_elapsed_s = 0.0
                    self._ack_hold_s = float(base_ack_spec[3])
                    self._ack_kind = base_ack_spec[0]
                    self._ack_label = base_ack_spec[1]
                else:
                    self._ack_elapsed_s += dt
                self.settle_t = max(0.0, min(1.0, self._ack_elapsed_s / COMPACT_BOTTOM_ACK_CROSSFADE_S))
                hold_s = self._ack_hold_s
                if self._ack_elapsed_s < hold_s:
                    self.ack_contract = 0.0
                    self.ack_mix = _smoothstep(self.settle_t)
                    # Hold full ack width and full opacity for exact outcome duration
                    self.target_width = float(round(base_ack_spec[2] * scale))
                    if self.opacity < 1.0:
                        self.opacity = min(1.0, self.opacity + dt / appear_fade_s)
                    else:
                        self.opacity = 1.0
                else:
                    fade_t = (self._ack_elapsed_s - hold_s) / COMPACT_BOTTOM_ACK_FADE_S
                    fade_clamped = max(0.0, min(1.0, fade_t))
                    self.ack_contract = fade_clamped
                    # Fade label slightly ahead of shell while contracting smoothly back to 92px
                    self.ack_mix = max(0.0, 1.0 - min(1.0, fade_clamped * 1.35))
                    self.target_width = float(round(COMPACT_BOTTOM_PILL_W_PX * scale))
                    self.opacity = max(0.0, 1.0 - fade_clamped)
                    if fade_clamped >= 1.0:
                        self._ack_done_key = ack_key
                        want_visible = False
            else:
                self._ack_elapsed_s = -1.0
                self._ack_hold_s = 0.0
                self._ack_key = None
                self._ack_kind = ""
                self._ack_label = ""
                self.ack_mix = 0.0
                self.ack_contract = 0.0
                self.settle_t = -1.0
                if target_opacity > self.opacity:
                    self.opacity = min(target_opacity, self.opacity + dt / appear_fade_s)
                elif target_opacity < self.opacity:
                    # Track controller fade cleanly or step down smoothly
                    self.opacity = max(target_opacity, self.opacity - dt / exit_fade_s)

            if 0.0 <= self._lock_flash_s < COMPACT_BOTTOM_LOCK_LIFT_S:
                self._lock_flash_s += dt
                if self._lock_flash_s >= COMPACT_BOTTOM_LOCK_LIFT_S:
                    self._lock_flash_s = -1.0
                    self.lock_boost = 0.0
                else:
                    u = self._lock_flash_s / COMPACT_BOTTOM_LOCK_LIFT_S
                    self.lock_boost = math.sin(math.pi * u)
            else:
                self.lock_boost = 0.0

            if self.current_width is not None and self.target_width is not None:
                width_omega = COMPACT_BOTTOM_WIDTH_OMEGA if base_is_compact_bottom else 18.0
                self.current_width, self.width_vel = _step_critically_damped_spring(
                    self.current_width,
                    self.width_vel,
                    self.target_width,
                    dt,
                    omega=width_omega,
                    snap_eps=0.35,
                )

            self.slide_y, self.slide_vel = _step_critically_damped_spring(
                self.slide_y,
                self.slide_vel,
                target_slide,
                dt,
                omega=22.0,
                snap_eps=0.15,
            )

            if 0.0 <= self.ignite_t < 1.0:
                self.ignite_t += dt / PLASMA_IGNITE_DURATION_S
                if self.ignite_t >= 1.0:
                    self.ignite_t = -1.0

            active_state = base.state
            is_dict_silent = _effective_dictation_mode(base) in _DICTATION_SILENT_MODES
            if is_dict_silent:
                target_level = 0.0
            elif active_state in ("listening", "transcribing", "speaking"):
                target_level = self._audio_reader.read_level()
            else:
                target_level = 0.0

            if is_dictation and target_level > 0.0:
                target_level = min(1.0, math.pow(target_level, 0.72))

            if is_dictation:
                attack_or_release = 0.24 if target_level >= self.audio_level else 0.12
            else:
                attack_or_release = 0.28 if target_level >= self.audio_level else 0.14
            alpha = 1.0 - ((1.0 - attack_or_release) ** max(0.25, dt * 60.0))
            self.audio_level += (target_level - self.audio_level) * alpha
            if target_level == 0.0 and self.audio_level < 0.002:
                self.audio_level = 0.0

            if is_dictation:
                self.audio_slow += (self.audio_level - self.audio_slow) * (1.0 - math.exp(-dt / 0.45))
                if is_dict_silent or target_level == 0.0:
                    self.kick = 0.0
                else:
                    beat = max(0.0, self.audio_level - self.audio_slow - 0.05)
                    self.kick = max(self.kick * math.exp(-dt / 0.18), max(0.0, min(1.0, beat * 1.3)))
                self.plasma_phase += 0.80 * dt * (1.2 + 2.8 * self.audio_level + 1.4 * self.kick)
            else:
                self.audio_slow += (self.audio_level - self.audio_slow) * (1.0 - math.exp(-dt / 0.45))
                beat = max(0.0, self.audio_level - self.audio_slow - 0.05)
                self.kick = max(self.kick * math.exp(-dt / 0.18), max(0.0, min(1.0, beat * 1.8)))
                self.plasma_phase += dt * (1.2 + 2.8 * self.audio_level + 1.8 * self.kick)

        # Text overflow scroll:
        # - listening: smooth capped tail-tracking so latest words stay right-anchored
        # - speaking (4 LIVE / streaming): smooth capped tail-tracking without snapping to 0.0
        # - speaking (static) / error: smooth start-hold -> horizontal marquee -> end-hold
        # - transcribing (dictation) / thinking / idle: no horizontal scroll
        tail_track_mode = (base.state == "listening") and not is_dictation
        marquee_mode = (base.state in ("speaking", "error")) and not is_dictation
        scroll_allowed = tail_track_mode or marquee_mode
        active_text = base.primary_text or ""
        same_state = base.state == self._marquee_state
        is_live_continuation = (
            (tail_track_mode or base.state == "speaking")
            and same_state
            and _is_live_text_continuation(self.marquee_text, active_text)
        )
        is_extension = is_live_continuation and (len(active_text) > len(self.marquee_text))
        if active_text != self.marquee_text:
            self.marquee_text = active_text
            self._marquee_state = base.state
            if not is_live_continuation:
                self.marquee_elapsed_s = 0.0
                self.scroll_x = 0.0
                self._live_speaking_active = False
            elif base.state == "speaking" and is_extension:
                self._live_speaking_active = True
        elif not same_state:
            self._marquee_state = base.state
            self._live_speaking_active = False

        if base.state != "speaking":
            self._live_speaking_active = False

        live_speaking_stream = (base.state == "speaking") and (
            base.secondary_text in ("4 LIVE", "3.8 LIVE", "LIVE")
            or is_extension
            or self._live_speaking_active
        )

        _, _, overflow_px = compute_marquee_metrics(base, float(target_pill_w), dpi_scale=dpi_scale)
        if not scroll_allowed or overflow_px <= 2.0:
            self.marquee_overflow_px = 0.0
            self.marquee_elapsed_s = 0.0
            self.scroll_x = 0.0
        elif tail_track_mode:
            self.marquee_overflow_px = overflow_px
            if (not same_state) or dt <= 0.0:
                self.scroll_x = overflow_px
            else:
                delta = overflow_px - self.scroll_x
                max_step = TAIL_TRACK_MAX_SPEED_PX_S * scale * dt
                step = delta * (1.0 - math.exp(-dt * 12.0))
                if abs(delta) > 0.5 and abs(step) > max_step:
                    step = math.copysign(max_step, delta)
                self.scroll_x += step
                if abs(overflow_px - self.scroll_x) <= 0.5:
                    self.scroll_x = overflow_px
            self.scroll_x = max(0.0, min(self.scroll_x, overflow_px))
        elif live_speaking_stream:
            self.marquee_overflow_px = overflow_px
            if dt <= 0.0:
                self.scroll_x = overflow_px
            else:
                delta = overflow_px - self.scroll_x
                max_step = LIVE_SPEAKING_MAX_SPEED_PX_S * scale * dt
                step = delta * (1.0 - math.exp(-dt * 14.0))
                if abs(delta) > 0.5 and abs(step) > max_step:
                    step = math.copysign(max_step, delta)
                self.scroll_x += step
                if abs(overflow_px - self.scroll_x) <= 0.5:
                    self.scroll_x = overflow_px
            self.scroll_x = max(0.0, min(self.scroll_x, overflow_px))
        else:
            self.marquee_overflow_px = overflow_px
            if dt > 0.0:
                self.marquee_elapsed_s += dt
            speed = MARQUEE_SPEED_PX_S * scale
            if self.marquee_elapsed_s <= MARQUEE_HOLD_START_S:
                self.scroll_x = 0.0
            else:
                pan_t = self.marquee_elapsed_s - MARQUEE_HOLD_START_S
                self.scroll_x = min(overflow_px, pan_t * speed)

        still_visible = self.opacity > 0.01
        if not still_visible and (not want_visible or (base_is_compact_bottom and self._ack_done_key is not None)):
            # CRITICAL: Only reset compact state — NEVER wipe an open expanded answer!
            self.reset_compact()
            return HudRenderModel(
                visible=False,
                opacity=0.0,
                state="idle",
                accent_hex=model.accent_hex,
                primary_text=model.primary_text,
                secondary_text=model.secondary_text,
                hot_mic=model.hot_mic,
                show_bars=False,
                show_pulse_dot=False,
                phase=self.plasma_phase,
                suppressed_fullscreen=False,
                poll_interval_s=IDLE_POLL_INTERVAL_S,
                hud_style=model.hud_style,
                destination_app=model.destination_app,
                recording_id=model.recording_id,
                bottom_error_fallback=model.bottom_error_fallback,
                answer_expanded=model.answer_expanded,
                expand_t=self.expand_t,
                expand_w=float(self.expand_w or 0.0),
                expand_h=float(self.expand_h or 0.0),
            )

        pill_w_int = int(round(self.current_width)) if self.current_width is not None else None
        return HudRenderModel(
            visible=still_visible,
            opacity=max(0.0, min(1.0, self.opacity)),
            state=base.state,
            accent_hex=base.accent_hex,
            primary_text=base.primary_text,
            secondary_text=base.secondary_text,
            hot_mic=base.hot_mic,
            show_bars=base.show_bars,
            show_pulse_dot=base.show_pulse_dot,
            phase=self.plasma_phase,
            suppressed_fullscreen=False,
            poll_interval_s=ACTIVE_POLL_INTERVAL_S,
            audio_level=self.audio_level,
            ignite_t=self.ignite_t,
            kick=self.kick,
            slide_y=self.slide_y,
            pill_width_override=pill_w_int,
            scroll_x=self.scroll_x,
            marquee_overflow_px=self.marquee_overflow_px,
            dictation_mode=base.dictation_mode,
            listen_locked=base.listen_locked,
            glyph_kind=base.glyph_kind,
            motion_kind=base.motion_kind,
            hud_style=base.hud_style,
            destination_app=base.destination_app,
            lock_boost=self.lock_boost,
            settle_t=self.settle_t,
            recording_id=base.recording_id,
            ack_kind=self._ack_kind,
            ack_label=self._ack_label,
            ack_mix=self.ack_mix,
            ack_contract=self.ack_contract,
            bottom_error_fallback=base.bottom_error_fallback,
            answer_expanded=base.answer_expanded,
            expand_t=self.expand_t,
            expand_w=float(self.expand_w or 0.0),
            expand_h=float(self.expand_h or 0.0),
            scroll_y=base.scroll_y,
            scroll_fade=base.scroll_fade,
            hover_id=base.hover_id,
            pressed_id=base.pressed_id,
            copied_flash=base.copied_flash,
        )


def _font_search_dirs() -> list[Path]:
    """Return Windows system and per-user font directories in priority order."""
    dirs: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        dirs.append(Path(local_app_data) / "Microsoft" / "Windows" / "Fonts")
    else:
        dirs.append(Path.home() / "AppData" / "Local" / "Microsoft" / "Windows" / "Fonts")
    windir = os.environ.get("WINDIR", r"C:\Windows").strip() or r"C:\Windows"
    dirs.append(Path(windir) / "Fonts")
    return dirs


_PRIMARY_FONT_CANDIDATES = (
    "SF-Pro-Text-Semibold.otf",
    "SF-Pro-Display-Semibold.otf",
    "SF-Pro-Text-Medium.otf",
    "SF-Pro-Display-Medium.otf",
    "SF-Pro.ttf",
    "segoeuib.ttf",
    "segoeui.ttf",
    "arialbd.ttf",
)

_BADGE_FONT_CANDIDATES = (
    "SF-Pro-Text-Bold.otf",
    "SF-Pro-Display-Bold.otf",
    "SF-Pro-Text-Semibold.otf",
    "SF-Pro-Display-Semibold.otf",
    "SF-Pro.ttf",
    "segoeuib.ttf",
    "arialbd.ttf",
)

_REGULAR_FONT_CANDIDATES = (
    "SF-Pro-Text-Regular.otf",
    "SF-Pro-Display-Regular.otf",
    "segoeui.ttf",
    "arial.ttf",
)

_MEDIUM_FONT_CANDIDATES = (
    "SF-Pro-Text-Medium.otf",
    "SF-Pro-Display-Medium.otf",
    "segoeuib.ttf",
    "segoeui.ttf",
)


def resolve_font_path(candidates: tuple[str, ...]) -> Optional[Path]:
    """Locate the first existing font file from ``candidates`` across Windows font dirs."""
    search_dirs = _font_search_dirs()
    for name in candidates:
        for base_dir in search_dirs:
            candidate = base_dir / name
            if candidate.is_file():
                return candidate
    return None


@lru_cache(maxsize=64)
def _load_pil_font(kind: str, pixel_size: int) -> Any:
    """Load and cache a Pillow FreeType/OpenType font at ``pixel_size`` px."""
    if not _PILLOW_AVAILABLE:
        return None
    if kind == "regular":
        candidates = _REGULAR_FONT_CANDIDATES
    elif kind == "medium":
        candidates = _MEDIUM_FONT_CANDIDATES
    elif kind == "badge":
        candidates = _BADGE_FONT_CANDIDATES
    else:
        candidates = _PRIMARY_FONT_CANDIDATES
    path = resolve_font_path(candidates)
    if path is not None:
        try:
            return ImageFont.truetype(str(path), size=max(8, int(pixel_size)))
        except Exception:
            pass
    for fallback in candidates:
        try:
            return ImageFont.truetype(fallback, size=max(8, int(pixel_size)))
        except Exception:
            continue
    return ImageFont.load_default()


def _measure_text_width(text: str, kind: str, px_size: float) -> float:
    """Measure rendered text width in pixels using SF Pro metrics when available."""
    if not text:
        return 0.0
    if _PILLOW_AVAILABLE:
        font = _load_pil_font(kind, max(8, int(round(px_size * 2))))
        if font is not None and hasattr(font, "getlength"):
            try:
                return float(font.getlength(text)) / 2.0
            except Exception:
                pass
    avg_char = px_size * (0.53 if kind == "primary" else 0.58)
    return len(text) * avg_char


def _ellipsize_to_width(text: str, font: Any, max_width: float) -> str:
    """Trim ``text`` with an ellipsis so its rendered width fits within ``max_width``."""
    if not text or max_width <= 8.0:
        return ""
    if not hasattr(font, "getlength"):
        return text
    if font.getlength(text) <= max_width:
        return text
    ellipsis = "..."
    if font.getlength(ellipsis) > max_width:
        return ""
    lo, hi = 0, len(text)
    best = ellipsis
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid].rstrip() + ellipsis
        if font.getlength(candidate) <= max_width:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


@dataclass(frozen=True)
class PillGeometry:
    x: int
    y: int
    width: int
    height: int
    pill_x: int = 0
    pill_y: int = 0
    pill_w: int = 0
    pill_h: int = 0


@dataclass(frozen=True)
class _PillContentLayout:
    is_dictation: bool
    has_plasma: bool
    plasma_pad_left: float
    plasma_w: float
    left_w: float
    badge_w: float
    badge_pad_right: float
    badge_gap: float
    right_w: float
    hot_chip_w: float = 0.0
    hot_chip_gap: float = 0.0


def _has_separate_hot_mic_chip(
    hot_mic: bool,
    secondary_text: str,
    state: str,
    is_dictation: bool,
) -> bool:
    return bool(hot_mic and not is_dictation and state == "listening" and secondary_text and secondary_text != "HOT MIC")


def _pill_content_layout(
    *,
    state: str,
    secondary_text: str,
    show_bars: bool,
    show_pulse_dot: bool,
    dictation_mode: str,
    scale: float,
    no_badge_pad: float = 17.0,
    hot_mic_chip: bool = False,
) -> _PillContentLayout:
    """Compute unified horizontal layout metrics for both standard and dictation pills."""
    is_dict = state == "transcribing" or bool(dictation_mode)
    has_plasma = is_dict or state != "idle" or show_bars or show_pulse_dot
    if is_dict:
        plasma_pad_left = 12.0 * scale
        plasma_w = DICTATION_PLASMA_WIDTH_PX * scale
        plasma_gap = 7.0 * scale
        left_w = plasma_pad_left + plasma_w + plasma_gap
    else:
        plasma_pad_left = 14.0 * scale
        plasma_w = PLASMA_WIDTH_PX * scale
        plasma_gap = 10.0 * scale
        left_w = (plasma_pad_left + plasma_w + plasma_gap) if has_plasma else 18.0 * scale

    secondary = secondary_text or ""
    hot_chip_w = 0.0
    hot_chip_gap = 0.0
    if secondary:
        badge_txt_w = _measure_text_width(secondary, "badge", BADGE_FONT_SIZE_PX * scale)
        if is_dict:
            badge_w = max(42.0 * scale, badge_txt_w + 14.0 * scale)
            badge_gap = 6.0 * scale
            badge_pad_right = 10.0 * scale
        else:
            badge_w = max(46.0 * scale, badge_txt_w + 18.0 * scale)
            badge_gap = 10.0 * scale
            badge_pad_right = 11.0 * scale
        if hot_mic_chip and not is_dict:
            hot_txt_w = _measure_text_width("HOT MIC", "badge", BADGE_FONT_SIZE_PX * scale)
            hot_chip_w = max(44.0 * scale, hot_txt_w + 12.0 * scale)
            hot_chip_gap = 5.0 * scale
        right_w = badge_gap + hot_chip_w + hot_chip_gap + badge_w + badge_pad_right
    else:
        badge_w = 0.0
        badge_gap = 0.0
        badge_pad_right = (12.0 if is_dict else no_badge_pad) * scale
        right_w = badge_pad_right

    return _PillContentLayout(
        is_dictation=is_dict,
        has_plasma=has_plasma,
        plasma_pad_left=plasma_pad_left,
        plasma_w=plasma_w,
        left_w=left_w,
        badge_w=badge_w,
        badge_pad_right=badge_pad_right,
        badge_gap=badge_gap,
        right_w=right_w,
        hot_chip_w=hot_chip_w,
        hot_chip_gap=hot_chip_gap,
    )


def compute_marquee_metrics(
    model: HudRenderModel,
    pill_w: float,
    dpi_scale: float = 1.0,
) -> tuple[float, float, float]:
    """Return ``(text_px, viewport_px, overflow_px)`` for ``model.primary_text`` inside ``pill_w``."""
    scale = max(0.75, min(2.5, float(dpi_scale)))
    is_dict = model.state == "transcribing" or bool(model.dictation_mode)
    layout = _pill_content_layout(
        state=model.state,
        secondary_text=model.secondary_text,
        show_bars=model.show_bars,
        show_pulse_dot=model.show_pulse_dot,
        dictation_mode=model.dictation_mode,
        scale=scale,
        hot_mic_chip=_has_separate_hot_mic_chip(model.hot_mic, model.secondary_text, model.state, is_dict),
    )
    if layout.is_dictation:
        return (0.0, max(24.0, float(pill_w) - layout.left_w - layout.right_w), 0.0)

    viewport_px = max(24.0, float(pill_w) - layout.left_w - layout.right_w)
    text_px = _measure_text_width(model.primary_text or "", "primary", PRIMARY_FONT_SIZE_PX * scale)
    raw_overflow = max(0.0, text_px - viewport_px)
    overflow_px = raw_overflow if raw_overflow > 2.0 else 0.0
    return (text_px, viewport_px, overflow_px)


def _compact_bottom_cloud_chip(model: HudRenderModel) -> bool:
    """Return True when cloud cleanup/processing should show an explicit ``CLOUD`` chip."""
    sec_up = (model.secondary_text or "").strip().upper()
    p_low = (model.primary_text or "").strip().lower()
    return sec_up == "CLOUD" or ("cloud" in p_low and "cleaning up" in p_low)


def _compact_bottom_substatus_chip(model: HudRenderModel) -> str:
    sec_up = (model.secondary_text or "").strip().upper()
    if sec_up in ("RECONNECTING", "RECORDING LOCALLY"):
        return sec_up
    return ""


def compute_target_pill_width(
    model: HudRenderModel,
    screen_rect: tuple[int, int, int, int],
    dpi_scale: float = 1.0,
) -> int:
    """Compute target inner pill width in pixels for ``model`` within ``screen_rect``."""
    left, _top, right, _bottom = screen_rect
    mon_w = max(320, int(right - left))
    scale = max(0.75, min(2.5, float(dpi_scale)))

    if _use_compact_bottom_style(model):
        ack_spec = _minimal_bottom_ack_spec(model)
        if ack_spec is not None:
            return int(round(ack_spec[2] * scale))
        return int(round(COMPACT_BOTTOM_PILL_W_PX * scale))

    min_pill_w = int(round(136 * scale))
    max_pill_w = min(int(round(MAX_PILL_WIDTH_PX * scale)), max(min_pill_w, mon_w - int(round(48 * scale))))

    is_dict = model.state == "transcribing" or bool(model.dictation_mode)
    layout = _pill_content_layout(
        state=model.state,
        secondary_text=model.secondary_text,
        show_bars=model.show_bars,
        show_pulse_dot=model.show_pulse_dot,
        dictation_mode=model.dictation_mode,
        scale=scale,
        no_badge_pad=18.0,
        hot_mic_chip=_has_separate_hot_mic_chip(model.hot_mic, model.secondary_text, model.state, is_dict),
    )
    if layout.is_dictation:
        fixed_w = int(round(DICTATION_PILL_WIDTH_PX * scale))
        eff_dict_mode = _effective_dictation_mode(model)
        primary_w = _measure_text_width(model.primary_text or "", "primary", DICTATION_TEXT_FONT_SIZE_PX * scale)
        show_inline_glyph = bool(
            (eff_dict_mode in _DICTATION_WARNINGS)
            or (eff_dict_mode in ("held", "locked") and model.primary_text)
        )
        glyph_w = (19.0 * scale) if show_inline_glyph else 0.0
        min_center_w = max(64.0 * scale, primary_w + glyph_w + (6.0 * scale if primary_w > 0 else 0.0))
        needed_w = int(math.ceil(layout.left_w + min_center_w + layout.right_w))
        return max(min_pill_w, min(max_pill_w, max(fixed_w, needed_w)))

    primary_w = _measure_text_width(model.primary_text or "", "primary", PRIMARY_FONT_SIZE_PX * scale)
    lock_w = (19.0 * scale) if model.listen_locked else 0.0
    content_w = int(math.ceil(layout.left_w + lock_w + primary_w + layout.right_w))
    return max(min_pill_w, min(max_pill_w, content_w))


def compute_pill_geometry(
    model: HudRenderModel,
    screen_rect: tuple[int, int, int, int],
    y_offset: int = DEFAULT_Y_OFFSET_WITH_ISLAND,
    dpi_scale: float = 1.0,
    bottom_margin: int = DEFAULT_BOTTOM_MARGIN_PX,
) -> PillGeometry:
    """Compute layered window & inner pill bounds within ``screen_rect``.

    For ``plasma`` (default): centered top-center using ``y_offset``.
    For ``compact_bottom``: centered near the bottom edge of ``screen_rect``
    (monitor work area) using ``bottom_margin`` scaled by DPI.
    """
    left, top, right, bottom = screen_rect
    mon_w = max(320, int(right - left))
    scale = max(0.75, min(2.5, float(dpi_scale)))

    pad_x = int(round(SHADOW_PAD_X * scale))
    pad_top = int(round(SHADOW_PAD_TOP * scale))
    pad_bottom = int(round(SHADOW_PAD_BOTTOM * scale))

    if _use_compact_bottom_style(model):
        min_bw = int(round(COMPACT_BOTTOM_PILL_W_PX * scale))
        max_bw = min(int(round(320 * scale)), max(min_bw, mon_w - int(round(32 * scale))))
        if model.pill_width_override is not None and int(model.pill_width_override) > 0:
            pill_w = max(min_bw, min(max_bw, int(model.pill_width_override)))
        else:
            pill_w = compute_target_pill_width(model, screen_rect, dpi_scale=dpi_scale)
        pill_h = int(round(COMPACT_BOTTOM_PILL_H_PX * scale))
        win_w = pill_w + 2 * pad_x
        win_h = pill_h + pad_top + pad_bottom
        screen_pill_x = int(left + (mon_w - pill_w) // 2)
        margin_px = int(round(bottom_margin * scale))
        raw_pill_y = int(bottom - pill_h - margin_px)
        base_pill_y = max(int(top + pad_top), min(int(bottom - pill_h), raw_pill_y))
        screen_pill_y = base_pill_y + int(round(model.slide_y * scale))
        return PillGeometry(
            x=screen_pill_x - pad_x,
            y=screen_pill_y - pad_top,
            width=win_w,
            height=win_h,
            pill_x=pad_x,
            pill_y=pad_top,
            pill_w=pill_w,
            pill_h=pill_h,
        )

    pill_h = int(round(PILL_HEIGHT_PX * scale))

    min_pill_w = int(round(136 * scale))
    max_pill_w = min(int(round(MAX_PILL_WIDTH_PX * scale)), max(min_pill_w, mon_w - int(round(48 * scale))))

    if model.pill_width_override is not None:
        pill_w = max(min_pill_w, min(max_pill_w, int(model.pill_width_override)))
    else:
        pill_w = compute_target_pill_width(model, screen_rect, dpi_scale=dpi_scale)

    win_w = pill_w + 2 * pad_x
    win_h = pill_h + pad_top + pad_bottom

    screen_pill_x = int(left + (mon_w - pill_w) // 2)
    raw_pill_y = int(top + round(y_offset * scale))
    max_pill_y = int(bottom - pill_h - round(16 * scale))
    base_pill_y = max(int(top + pad_top), min(max_pill_y, raw_pill_y))
    screen_pill_y = base_pill_y + int(round(model.slide_y * scale))

    win_x = screen_pill_x - pad_x
    win_y = screen_pill_y - pad_top
    return PillGeometry(
        x=win_x,
        y=win_y,
        width=win_w,
        height=win_h,
        pill_x=pad_x,
        pill_y=pad_top,
        pill_w=pill_w,
        pill_h=pill_h,
    )


def _normalize_answer_doc(doc_or_dict: Any) -> answer_view_win.AnswerDocument:
    """Parse an AnswerDocument, dict (accepting ``body`` alias for ``prose``), or raw string."""
    if isinstance(doc_or_dict, answer_view_win.AnswerDocument):
        return doc_or_dict
    if isinstance(doc_or_dict, dict):
        d = dict(doc_or_dict)
        if "prose" not in d and "body" in d:
            d["prose"] = d.get("body", "")
        return answer_view_win.parse_answer_payload(d)
    return answer_view_win.parse_answer_payload(doc_or_dict)


def resolve_answer_domain_accent(
    doc_or_dict: Any,
    answer_domain: str = "",
) -> tuple[str, str, str]:
    """Return ``(domain_key, accent_hex, badge_text)`` from ``DOMAIN_ACCENTS``."""
    raw_dom = str(answer_domain or "").strip().lower()
    if not raw_dom and isinstance(doc_or_dict, dict):
        raw_dom = str(doc_or_dict.get("domain", "") or "").strip().lower()
    if not raw_dom and hasattr(doc_or_dict, "domain"):
        raw_dom = str(getattr(doc_or_dict, "domain", "") or "").strip().lower()

    alias_map = {
        "files": "pc_files",
        "file": "pc_files",
        "pdf": "pc_files",
        "circle": "screen",
        "crop": "screen",
        "screen_ask": "screen",
        "gideon": "warm_gideon",
        "hydrogen": "warm_gideon",
        "live": "jori_speaking",
        "gemini_live": "jori_speaking",
        "jori": "jori_speaking",
    }
    dom = alias_map.get(raw_dom, raw_dom)
    if dom in DOMAIN_ACCENTS:
        return (dom, DOMAIN_ACCENTS[dom], _DOMAIN_BADGE_LABELS.get(dom, dom.upper()[:10]))

    doc = _normalize_answer_doc(doc_or_dict)
    prov = str(doc.provider or "").strip().lower()
    list_id = str(doc.list_id or "").strip().lower()
    att = doc.attachment if isinstance(doc.attachment, dict) else {}
    att_kind = str(att.get("kind", "") or att.get("type", "") or "").strip().lower()

    if (
        att
        and (
            "circle" in att_kind
            or "screen" in att_kind
            or "crop" in att_kind
            or "region" in att_kind
            or att.get("active") is True
            or "gemini" in prov
        )
    ) or "circle" in prov or "screen" in prov or "circle" in list_id:
        return ("screen", DOMAIN_ACCENTS["screen"], "SCREEN")
    if "codex" in prov:
        return ("codex", DOMAIN_ACCENTS["codex"], "CODEX")
    if "warm_gideon" in prov or "gideon" in prov:
        return ("warm_gideon", DOMAIN_ACCENTS["warm_gideon"], "GIDEON")
    if "live" in prov or "jori" in prov:
        return ("jori_speaking", DOMAIN_ACCENTS["jori_speaking"], "LIVE")
    if doc.items or "file" in list_id or "pdf" in list_id or "pc_files" in prov:
        return ("pc_files", DOMAIN_ACCENTS["pc_files"], "FILES")
    if doc.equations:
        return ("screen", DOMAIN_ACCENTS["screen"], "SCREEN")
    return ("pc_files", DOMAIN_ACCENTS["pc_files"], "FILES")


def _file_stat_sig(path: Path) -> Optional[tuple[int, int]]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


class HudStateController:
    """Headless state/fade/fullscreen/geometry controller for the GIDEON HUD."""

    def __init__(
        self,
        *,
        parent_pid: Optional[int] = None,
        idle_hold_s: Optional[float] = None,
        fade_s: Optional[float] = None,
        stale_state_s: Optional[float] = DEFAULT_STALE_STATE_S,
        y_offset: Optional[int] = None,
        dynamic_island_active: Optional[bool] = None,
        hide_in_fullscreen: Optional[bool] = None,
        hud_style: Optional[str] = None,
        answer_state_path: Optional[Path] = None,
        fullscreen_checker: Optional[Callable[[], bool]] = None,
        pid_alive_checker: Optional[Callable[[int], bool]] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.parent_pid = int(parent_pid) if parent_pid and parent_pid > 0 else None
        self._explicit_hud_style = (hud_style is not None and bool(str(hud_style).strip()))
        self.hud_style = resolve_hud_style(hud_style)
        self._explicit_idle_hold = (idle_hold_s is not None) or bool(
            os.environ.get("GIDEON_HUD_IDLE_HOLD_S", "").strip()
        )
        self._explicit_fade = (fade_s is not None) or bool(
            os.environ.get("GIDEON_HUD_FADE_S", "").strip()
        )
        if idle_hold_s is None:
            env_hold = os.environ.get("GIDEON_HUD_IDLE_HOLD_S", "").strip()
            try:
                idle_hold_s = float(env_hold) if env_hold else DEFAULT_IDLE_HOLD_S
            except ValueError:
                idle_hold_s = DEFAULT_IDLE_HOLD_S
        if fade_s is None:
            env_fade = os.environ.get("GIDEON_HUD_FADE_S", "").strip()
            try:
                fade_s = float(env_fade) if env_fade else DEFAULT_FADE_S
            except ValueError:
                fade_s = DEFAULT_FADE_S

        self.idle_hold_s = max(0.0, float(idle_hold_s))
        self.fade_s = max(0.05, float(fade_s))
        self.stale_state_s = float(stale_state_s) if stale_state_s is not None else None
        self._explicit_y_offset = (
            (y_offset is not None)
            or (dynamic_island_active is not None)
            or bool(os.environ.get("GIDEON_HUD_Y_OFFSET", "").strip())
        )
        self.y_offset = resolve_y_offset(y_offset, dynamic_island_active)
        self.hide_in_fullscreen = (
            default_hide_in_fullscreen()
            if hide_in_fullscreen is None
            else bool(hide_in_fullscreen)
        )

        self._fullscreen_checker = fullscreen_checker or default_fullscreen_checker
        self._pid_alive_checker = pid_alive_checker or is_pid_alive
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or time.time

        self._snapshot = HudSnapshot()
        self._display_snapshot = HudSnapshot()
        self._has_shown_active = False
        self._idle_since: Optional[float] = None
        self._anim_origin = self._clock()
        self._last_recording_beat = self._anim_origin
        self._last_active_ingest_mono = self._anim_origin
        self._display_text_changed_mono = self._anim_origin
        self._last_display_primary = ""
        # Expanded answer state: record boot baseline so stale answer_view.json never auto-opens
        self._answer_state_path = (
            Path(answer_state_path)
            if answer_state_path is not None
            else None
        )
        resolved_av = answer_view_win.resolve_answer_state_path(self._answer_state_path)
        self._boot_answer_stat: Optional[tuple[int, int]] = _file_stat_sig(resolved_av)
        self._last_answer_stat: Optional[tuple[int, int]] = self._boot_answer_stat
        self._answer_doc: Optional[answer_view_win.AnswerDocument] = None
        self._answer_open: bool = False
        self._answer_domain_key: str = "pc_files"
        self._answer_accent_hex: str = DOMAIN_ACCENTS["pc_files"]
        self._answer_badge_text: str = "FILES"
        self._answer_revision: int = 0
        self._answer_doc_revision: int = 0
        self._answer_dismissed_rev: int = -1
        self._answer_dismissed_doc_rev: int = -1
        self._answer_dismissed_stat: Optional[tuple[int, int]] = None
        self._last_answer_active_flag: bool = False
        self._ack_started_key: Optional[tuple[str, str]] = None
        self._ack_started_mono: float = 0.0
        self._lock = threading.Lock()

    @property
    def answer_open(self) -> bool:
        with self._lock:
            return self._answer_open

    @property
    def answer_doc(self) -> Optional[answer_view_win.AnswerDocument]:
        with self._lock:
            return self._answer_doc

    @property
    def answer_meta(self) -> tuple[str, str, str, int]:
        """Return ``(domain_key, accent_hex, badge_text, revision)``."""
        with self._lock:
            return (
                self._answer_domain_key,
                self._answer_accent_hex,
                self._answer_badge_text,
                self._answer_revision,
            )

    def answer_snapshot(self) -> tuple[bool, Optional[answer_view_win.AnswerDocument], str, str, str, int, int]:
        """Atomically read ``(open, doc, domain_key, accent_hex, badge_text, bus_rev, doc_rev)``."""
        with self._lock:
            return (
                self._answer_open,
                self._answer_doc,
                self._answer_domain_key,
                self._answer_accent_hex,
                self._answer_badge_text,
                self._answer_revision,
                self._answer_doc_revision,
            )

    def dismiss_answer(self) -> None:
        """Dismiss any expanded answer card and suppress re-opening the same revision/file."""
        with self._lock:
            self._answer_open = False
            self._answer_dismissed_rev = max(self._answer_dismissed_rev, self._answer_revision)
            if self._answer_doc is not None and self._answer_doc.revision > 0:
                self._answer_dismissed_doc_rev = max(self._answer_dismissed_doc_rev, int(self._answer_doc.revision))
            resolved_av = answer_view_win.resolve_answer_state_path(self._answer_state_path)
            self._answer_dismissed_stat = _file_stat_sig(resolved_av)
            self._last_answer_active_flag = False

    def _load_answer_locked(self, *, domain_hint: str = "", revision: int = 0) -> bool:
        resolved_av = answer_view_win.resolve_answer_state_path(self._answer_state_path)
        doc = answer_view_win.read_answer_state(path=resolved_av)
        if doc is None:
            return False
        # Reject stale document downgrade on the same answer_id
        if (
            doc.revision > 0
            and self._answer_doc is not None
            and doc.answer_id == self._answer_doc.answer_id
            and self._answer_doc.revision > 0
            and doc.revision < self._answer_doc.revision
        ):
            return False
        sig = _file_stat_sig(resolved_av)
        dom_key, accent_hex, badge_text = resolve_answer_domain_accent(doc, answer_domain=domain_hint)
        self._answer_doc = doc
        self._answer_open = True
        self._answer_domain_key = dom_key
        self._answer_accent_hex = accent_hex
        self._answer_badge_text = badge_text
        self._answer_doc_revision = int(doc.revision or 0)
        if revision > self._answer_revision:
            self._answer_revision = revision
        self._last_answer_stat = sig
        return True

    def poll_answer_file(self) -> bool:
        """Check ``answer_view.json`` for fresh writes after boot; return True if newly loaded."""
        with self._lock:
            resolved_av = answer_view_win.resolve_answer_state_path(self._answer_state_path)
            cur_stat = _file_stat_sig(resolved_av)
            if cur_stat is None:
                return False
            if cur_stat == self._last_answer_stat:
                return False
            if cur_stat == self._boot_answer_stat and self._answer_revision == 0:
                return False
            if cur_stat == self._answer_dismissed_stat:
                return False
            doc = answer_view_win.read_answer_state(path=resolved_av)
            if doc is None:
                return False
            if self._answer_dismissed_doc_rev > 0 and 0 < int(doc.revision or 0) <= self._answer_dismissed_doc_rev:
                self._last_answer_stat = cur_stat
                return False
            if (
                doc.revision > 0
                and self._answer_doc is not None
                and self._answer_doc.revision > 0
                and doc.revision < self._answer_doc.revision
            ):
                self._last_answer_stat = cur_stat
                return False
            dom_key, accent_hex, badge_text = resolve_answer_domain_accent(doc, answer_domain="")
            self._answer_doc = doc
            self._answer_open = True
            self._answer_domain_key = dom_key
            self._answer_accent_hex = accent_hex
            self._answer_badge_text = badge_text
            self._answer_doc_revision = int(doc.revision or 0)
            self._last_answer_stat = cur_stat
            return True

    @property
    def current_snapshot(self) -> HudSnapshot:
        with self._lock:
            return self._snapshot

    def refresh_y_offset(self) -> int:
        """Re-check Dynamic Island presence and env HUD style when not explicitly pinned."""
        if not self._explicit_y_offset:
            self.y_offset = resolve_y_offset()
        if not self._explicit_hud_style:
            self.hud_style = resolve_hud_style()
        return self.y_offset

    def should_exit_for_parent(self) -> bool:
        if self.parent_pid is None:
            return False
        return not bool(self._pid_alive_checker(self.parent_pid))

    def ingest_payload(self, payload: dict[str, Any], now: Optional[float] = None) -> None:
        snap = HudSnapshot.from_payload(payload)
        self.ingest_snapshot(snap, now=now)

    def ingest_snapshot(self, snap: HudSnapshot, now: Optional[float] = None) -> None:
        normalized_state = _normalize_hud_state(snap.state, snap.detail)
        if normalized_state != snap.state:
            snap = replace(snap, state=normalized_state)
        t = self._clock() if now is None else float(now)
        with self._lock:
            prev_snap = self._snapshot
            # Reject stale snapshots BEFORE mutating ANY answer or HUD state!
            if snap.ts > 0.0 and prev_snap.ts > 0.0 and (snap.ts + 1e-6) < prev_snap.ts:
                return

            # Handle answer card delivery / dismissal independently from ordinary idle state!
            if snap._answer_active_explicit:
                if snap.answer_revision < self._answer_revision:
                    # Stale answer revision (active or inactive): never retract newer or reopen dismissed!
                    pass
                elif snap.answer_active:
                    rev_advanced = snap.answer_revision > self._answer_revision
                    fresh_open = (
                        not self._answer_open
                        and snap.answer_revision > self._answer_dismissed_rev
                    )
                    if rev_advanced or fresh_open:
                        if self._load_answer_locked(domain_hint=snap.answer_domain, revision=snap.answer_revision):
                            self._last_answer_active_flag = True
                    elif snap.answer_domain and self._answer_open:
                        dk, ah, bt = resolve_answer_domain_accent(self._answer_doc, answer_domain=snap.answer_domain)
                        self._answer_domain_key = dk
                        self._answer_accent_hex = ah
                        self._answer_badge_text = bt
                else:
                    # Explicit answer_active=False dismisses ONLY when revision >= current revision
                    if self._answer_open and snap.answer_revision >= self._answer_revision:
                        self._answer_open = False
                        self._answer_dismissed_rev = max(self._answer_dismissed_rev, self._answer_revision, snap.answer_revision)
                        if self._answer_doc is not None and self._answer_doc.revision > 0:
                            self._answer_dismissed_doc_rev = max(self._answer_dismissed_doc_rev, int(self._answer_doc.revision))
                        resolved_av = answer_view_win.resolve_answer_state_path(self._answer_state_path)
                        self._answer_dismissed_stat = _file_stat_sig(resolved_av)
                        self._last_answer_active_flag = False
            elif snap.answer_revision > self._answer_revision and snap.answer_revision > 0:
                if self._load_answer_locked(domain_hint=snap.answer_domain, revision=snap.answer_revision):
                    self._last_answer_active_flag = True

            if should_preserve_recording_ownership(
                current_recording_active=bool(prev_snap.recording_active),
                current_recording_id=prev_snap.recording_id,
                current_state=prev_snap.state,
                incoming_recording_active=bool(snap.recording_active),
                incoming_recording_id=snap.recording_id,
                incoming_state=snap.state,
                incoming_activity=snap.activity,
            ):
                return
            prev_state = prev_snap.state
            self._snapshot = snap
            inc_dict_mode = _resolve_dictation_mode(snap.state, snap.detail, snap.engine)
            if snap.state != "idle":
                self._display_snapshot = snap
                self._has_shown_active = True
                self._idle_since = None
                if inc_dict_mode in ("pasted", "copied", "audio saved"):
                    ack_key = (snap.recording_id or "", inc_dict_mode)
                    if ack_key != self._ack_started_key:
                        self._ack_started_key = ack_key
                        self._ack_started_mono = t
                elif inc_dict_mode in ("held", "locked", "stopping", "cleaning up"):
                    self._ack_started_key = None
                new_primary, _ = self._format_display_text(snap)
                if new_primary != self._last_display_primary:
                    is_live_continuation = (
                        snap.state in ("listening", "transcribing", "speaking")
                        and prev_state == snap.state
                        and _is_live_text_continuation(self._last_display_primary, new_primary)
                    )
                    self._last_display_primary = new_primary
                    if not is_live_continuation:
                        self._display_text_changed_mono = t
                if (
                    prev_state != snap.state
                    or prev_snap.hot_mic != snap.hot_mic
                    or prev_snap.ts != snap.ts
                    or prev_snap.detail != snap.detail
                    or prev_snap.transcript != snap.transcript
                    or prev_snap.reply != snap.reply
                    or prev_snap.model != snap.model
                    or prev_snap.activity != snap.activity
                    or snap.ts <= 0.0
                ):
                    self._last_active_ingest_mono = t
                if (snap.recording_id != prev_snap.recording_id or snap.heartbeat_seq > prev_snap.heartbeat_seq
                        or snap.captured_samples > prev_snap.captured_samples):
                    self._last_recording_beat = t
                if prev_state == "idle":
                    self._anim_origin = t
            else:
                if prev_state != "idle" and self._has_shown_active:
                    if snap.engine == "dictation" and snap.detail.lower() in {"pasted", "copied", "audio saved"}:
                        self._display_snapshot = snap
                        ack_key = (snap.recording_id or "", snap.detail.lower())
                        if ack_key != self._ack_started_key:
                            self._ack_started_key = ack_key
                            self._ack_started_mono = t
                    self._idle_since = t

    def _is_snapshot_stale(self, snap: HudSnapshot, now_mono: Optional[float] = None) -> bool:
        if snap.state == "idle":
            return False
        if snap.pid > 0 and not bool(self._pid_alive_checker(snap.pid)):
            return True
        if snap.state == "transcribing" and snap.recording_active and snap.recording_id and snap.heartbeat_seq:
            now = self._clock() if now_mono is None else now_mono
            return (now - getattr(self, "_last_recording_beat", 0) > 6
                    or (snap.ts > 0 and self._wall_clock() - snap.ts > 6))
        if self.stale_state_s is not None and snap.ts > 0.0:
            age = float(self._wall_clock()) - snap.ts
            effective_stale_s = (
                max(float(self.stale_state_s), 300.0)
                if snap.background_job_active
                else float(self.stale_state_s)
            )
            if age > effective_stale_s:
                return True
        if snap.state in ("listening", "transcribing"):
            max_listen_age = (
                DEFAULT_LISTENING_HOT_MIC_STALE_S
                if snap.hot_mic
                else DEFAULT_LISTENING_PTT_STALE_S
            )
            if snap.ts > 0.0 and (float(self._wall_clock()) - snap.ts) > max_listen_age:
                return True
            t = self._clock() if now_mono is None else float(now_mono)
            if (t - self._last_active_ingest_mono) > max_listen_age:
                return True
        return False

    def _format_display_text(self, snap: HudSnapshot) -> tuple[str, str]:
        state = snap.state
        secondary = format_model_badge(snap.model, snap.engine)
        if _is_active_healthy_capture(snap):
            elapsed_txt = format_capture_elapsed(snap.elapsed_s)
            sub = _dictation_stream_substatus(snap)
            if sub and elapsed_txt:
                badge = f"{sub} · {elapsed_txt}"
            elif sub:
                badge = sub
            elif elapsed_txt:
                badge = elapsed_txt
            else:
                badge = secondary or "DICTATE"
            return ("Recording", badge)
        if snap.activity is not None:
            resolved = resolve_activity_status(
                snap.activity,
                state=state,
                detail=snap.detail,
                transcript=snap.transcript,
                reply=snap.reply,
                engine=snap.engine,
            )
            dict_mode = _resolve_dictation_mode(state, snap.detail, snap.engine)
            if secondary:
                badge = secondary
            elif state == "listening" and snap.hot_mic:
                badge = "HOT MIC"
            elif state == "error" or resolved.precedence == 1:
                badge = "ERR"
            elif state == "transcribing" or dict_mode or snap.activity.domain == "dictation":
                badge = "DICTATE"
            else:
                badge = ""
            primary_lbl = resolved.primary_label
            if (
                snap.activity.domain == "dictation"
                and snap.activity.action == "recording"
                and snap.activity.health not in {"error", "fatal", "mic_stalled", "offline"}
            ):
                primary_lbl = "Recording"
                elapsed_txt = format_capture_elapsed(snap.elapsed_s)
                sub = _dictation_stream_substatus(snap)
                if sub and elapsed_txt:
                    badge = f"{sub} · {elapsed_txt}"
                elif sub:
                    badge = sub
                elif elapsed_txt:
                    badge = elapsed_txt
            elif (
                snap.activity.action == "cleaning_up"
                or primary_lbl.startswith("Cleaning up")
            ):
                is_cloud = (
                    snap.activity.target.strip().lower() == "cloud"
                    or "cloud" in snap.detail.lower()
                )
                if is_cloud:
                    badge = "CLOUD"
                if snap.elapsed_s >= 1.0:
                    primary_lbl = f"{primary_lbl} · {int(snap.elapsed_s)}s"
            elif (
                snap.activity.action in {"finalizing", "finalizing_live", "transcribing_audio"}
                or primary_lbl in {"Finalizing Live", "Transcribing recorded audio"}
            ) and snap.elapsed_s >= 1.0:
                primary_lbl = f"{primary_lbl} · {int(snap.elapsed_s)}s"
            elif (
                snap.background_job_active
                and snap.elapsed_s >= 1.0
                and state == "thinking"
                and primary_lbl
                and (snap.activity.domain == "codex" or snap.engine == "codex")
            ):
                primary_lbl = f"{primary_lbl} · {int(snap.elapsed_s)}s"
            return (primary_lbl, badge)
        dict_mode = _resolve_dictation_mode(state, snap.detail, snap.engine)
        if dict_mode:
            badge = secondary or "DICTATE"
            if dict_mode in ("held", "locked"):
                return ("", badge)
            if dict_mode == "cleaning up":
                is_cloud = "cloud" in snap.detail.lower()
                base_clean = "Cleaning up · Cloud" if is_cloud else "Cleaning up"
                clean_badge = "CLOUD" if is_cloud else badge
                if snap.elapsed_s >= 1.0:
                    return (f"{base_clean} · {int(snap.elapsed_s)}s", clean_badge)
                return (base_clean, clean_badge)
            if dict_mode == "stopping":
                detail_lc = snap.detail.lower()
                if detail_lc == "transcribing recorded audio":
                    base_stop = "Transcribing recorded audio"
                elif detail_lc in {"finalizing", "finalizing live"}:
                    base_stop = "Finalizing Live"
                else:
                    base_stop = "Pasting..."
                if snap.elapsed_s >= 1.0 and base_stop != "Pasting...":
                    return (f"{base_stop} · {int(snap.elapsed_s)}s", badge)
                return (base_stop, badge)
            if dict_mode in _DICTATION_WARNINGS | _DICTATION_RESULTS:
                return (dict_mode.capitalize(), badge)
            if dict_mode == "pasted":
                return ("Pasted", badge)
            if dict_mode == "copied":
                return ("Copied", badge)

        if state == "listening":
            clean_transcript = " ".join(snap.transcript.split()) if snap.transcript else ""
            primary = clean_transcript if clean_transcript else "Listening"
            if snap.hot_mic:
                listen_badge = "HOT MIC"
            elif snap.engine == "warm_gideon" or "gideon" in snap.detail.lower():
                listen_badge = "GIDEON"
            elif (
                secondary == "4 LIVE"
                or snap.engine == "gemini_live"
                or snap.model in ("gemini-4-live", "models/gemini-4-live")
            ):
                listen_badge = "4 LIVE"
            else:
                listen_badge = ""
            return (primary, listen_badge)

        if state == "transcribing":
            return ("", secondary or "DICTATE")

        if state == "thinking":
            generic_thinking = {"thinking", "thinking...", "ptt", "hot-mic", "hot mic"}
            if snap.detail and snap.detail.lower() not in generic_thinking:
                primary = snap.detail
            else:
                primary = "Thinking"
            if snap.background_job_active and snap.elapsed_s >= 1.0 and snap.engine == "codex":
                primary = f"{primary} · {int(snap.elapsed_s)}s"
            return (primary, secondary)

        if state == "speaking":
            primary = snap.reply or snap.detail or "Speaking"
            return (primary, secondary)

        if state == "error":
            primary = snap.detail or snap.reply or "Voice pipeline error"
            return (primary, secondary or "ERR")

        return (snap.reply or snap.detail or "Ready", secondary)

    def step(self, now: Optional[float] = None) -> HudRenderModel:
        t = self._clock() if now is None else float(now)
        with self._lock:
            snap = self._snapshot
            if self._is_snapshot_stale(snap, now_mono=t):
                snap = HudSnapshot(state="idle", ts=snap.ts, pid=snap.pid)
                self._snapshot = snap
                if self._has_shown_active and self._idle_since is None:
                    self._idle_since = t

            display_snap = snap if snap.state != "idle" else self._display_snapshot
            display_dict_mode = _resolve_dictation_mode(
                display_snap.state, display_snap.detail, display_snap.engine
            )
            suppressed = bool(self.hide_in_fullscreen and self._fullscreen_checker())

            visible = False
            opacity = 0.0
            if snap.state != "idle":
                visible = True
                opacity = 1.0
            elif self._has_shown_active and self._idle_since is not None:
                elapsed_idle = max(0.0, t - self._idle_since)
                effective_hold_s = self.idle_hold_s
                effective_fade_s = self.fade_s
                effective_hud_style_hint = (
                    normalize_hud_style(display_snap.hud_style)
                    if display_snap.hud_style
                    else self.hud_style
                )
                if display_dict_mode in ("pasted", "copied", "audio saved"):
                    base_ack_hold = {
                        "pasted": COMPACT_BOTTOM_ACK_PASTED_HOLD_S if effective_hud_style_hint == HUD_STYLE_COMPACT_BOTTOM else DICTATION_PASTED_HOLD_S,
                        "copied": COMPACT_BOTTOM_ACK_COPIED_HOLD_S if effective_hud_style_hint == HUD_STYLE_COMPACT_BOTTOM else DICTATION_COPIED_HOLD_S,
                        "audio saved": COMPACT_BOTTOM_ACK_AUDIO_SAVED_HOLD_S,
                    }[display_dict_mode]
                    if not self._explicit_idle_hold:
                        if effective_hud_style_hint == HUD_STYLE_COMPACT_BOTTOM and self._ack_started_key == (display_snap.recording_id or "", display_dict_mode):
                            # Single deadline owner: subtract time already shown during daemon's hold (no double hold!)
                            already_shown = max(0.0, self._idle_since - self._ack_started_mono)
                            effective_hold_s = max(0.0, base_ack_hold - already_shown)
                        else:
                            effective_hold_s = base_ack_hold
                    if not self._explicit_fade:
                        effective_fade_s = COMPACT_BOTTOM_ACK_FADE_S if effective_hud_style_hint == HUD_STYLE_COMPACT_BOTTOM else DICTATION_FADE_S
                elif not self._explicit_idle_hold:
                    disp_primary, disp_secondary = self._format_display_text(display_snap)
                    has_semantic_hold = bool(
                        display_snap.activity is not None
                        and (
                            display_snap.activity.phase in ("success", "cancelled", "error")
                            or display_snap.activity.domain in ("confirmation", "destructive")
                        )
                    )
                    if has_semantic_hold:
                        effective_hold_s = min(self.idle_hold_s, 1.1)
                    elif display_snap.state in ("listening", "transcribing", "thinking") and display_dict_mode not in ("pasted", "copied"):
                        # Dismiss immediately when user releases Alt without speaking or cancels a turn
                        effective_hold_s = 0.0
                        if not self._explicit_fade:
                            effective_fade_s = min(self.fade_s, 0.14)
                    else:
                        is_live_speaking = (
                            display_snap.state == "speaking"
                            and (
                                display_snap.engine.strip().lower() == "gemini_live"
                                or display_snap.model.strip().lower()
                                in ("gemini-4-live", "models/gemini-4-live", "gemini-3.8-live")
                                or disp_secondary in ("4 LIVE", "3.8 LIVE", "LIVE")
                            )
                        )
                        if is_live_speaking:
                            effective_hold_s = min(self.idle_hold_s, 0.65)
                        else:
                            preview_state = (
                                display_snap.state
                                if display_snap.state != "idle"
                                else ("transcribing" if display_dict_mode else display_snap.state)
                            )
                            preview_model = HudRenderModel(
                                visible=True,
                                opacity=1.0,
                                state=preview_state,
                                accent_hex=_resolve_accent_hex(display_snap, preview_state, display_dict_mode),
                                primary_text=disp_primary,
                                secondary_text=disp_secondary,
                                hot_mic=display_snap.hot_mic,
                                show_bars=(preview_state in ("listening", "transcribing", "speaking")) or bool(display_dict_mode),
                                show_pulse_dot=(preview_state in ("thinking", "error")) and not display_dict_mode,
                                phase=0.0,
                                suppressed_fullscreen=False,
                                poll_interval_s=ACTIVE_POLL_INTERVAL_S,
                                dictation_mode=display_dict_mode,
                            )
                            target_w = compute_target_pill_width(preview_model, (0, 0, 1920, 1080))
                            _, _, overflow_px = compute_marquee_metrics(preview_model, float(target_w))
                            if display_snap.state in ("speaking", "error") and overflow_px > 2.0:
                                total_marquee_s = MARQUEE_HOLD_START_S + (overflow_px / MARQUEE_SPEED_PX_S) + 0.6
                                already_elapsed_s = max(0.0, self._idle_since - self._display_text_changed_mono)
                                remaining_marquee_s = max(0.0, total_marquee_s - already_elapsed_s)
                                extra_s = max(0.0, min(3.5, remaining_marquee_s - self.idle_hold_s))
                                effective_hold_s = self.idle_hold_s + extra_s
                if elapsed_idle < effective_hold_s:
                    visible = True
                    opacity = 1.0
                elif elapsed_idle < effective_hold_s + effective_fade_s:
                    visible = True
                    fade_progress = (elapsed_idle - effective_hold_s) / effective_fade_s
                    opacity = max(0.0, min(1.0, 1.0 - fade_progress))
                else:
                    visible = False
                    opacity = 0.0
                    self._has_shown_active = False
                    self._idle_since = None

            if suppressed:
                visible = False
                opacity = 0.0

            if visible and (display_snap.state != "idle" or display_dict_mode):
                effective_state = display_snap.state if display_snap.state != "idle" else "transcribing"
            else:
                effective_state = snap.state
            active_healthy_cap = visible and _is_active_healthy_capture(display_snap)
            if active_healthy_cap:
                cap_locked = bool(
                    (display_snap.activity is not None and display_snap.activity.locked)
                    or "locked" in display_snap.detail.lower()
                )
                effective_dict_mode = "locked" if cap_locked else "held"
            else:
                effective_dict_mode = display_dict_mode if visible else ""
            resolved_status: Optional[HudResolvedStatus] = None
            if display_snap.activity is not None:
                resolved_status = resolve_activity_status(
                    display_snap.activity,
                    state=effective_state,
                    detail=display_snap.detail,
                    transcript=display_snap.transcript,
                    reply=display_snap.reply,
                    engine=display_snap.engine,
                )
            effective_listen_locked = bool(
                visible
                and (
                    (active_healthy_cap and effective_dict_mode == "locked")
                    or (display_snap.activity is not None and display_snap.activity.locked)
                    or (effective_state == "listening" and "locked" in display_snap.detail.lower())
                )
            )
            if active_healthy_cap:
                accent_hex = DICTATION_ACCENT_HEX
            else:
                accent_hex = (
                    resolved_status.accent_hex
                    if resolved_status is not None
                    else _resolve_accent_hex(display_snap, effective_state, effective_dict_mode)
                )
            primary_text, secondary_text = self._format_display_text(display_snap)
            if active_healthy_cap:
                glyph_kind = "lock" if effective_dict_mode == "locked" else "mic"
                motion_kind = "dictation"
            else:
                glyph_kind = resolved_status.glyph_kind if resolved_status is not None else ""
                motion_kind = resolved_status.motion_kind if resolved_status is not None else ""
            if resolved_status is not None:
                show_bars = (
                    (effective_state in ("listening", "transcribing", "speaking"))
                    or bool(effective_dict_mode)
                    or motion_kind in ("listening", "locked_listening", "dictation", "music", "transfer_in", "transfer_out")
                )
                show_pulse_dot = (
                    (
                        (effective_state in ("thinking", "error"))
                        or motion_kind in ("reasoning", "scan", "approval", "retry", "error")
                    )
                    and not effective_dict_mode
                    and not show_bars
                )
            else:
                show_bars = (effective_state in ("listening", "transcribing", "speaking")) or bool(effective_dict_mode)
                show_pulse_dot = (effective_state in ("thinking", "error")) and not effective_dict_mode
            effective_hud_style = (
                normalize_hud_style(display_snap.hud_style)
                if display_snap.hud_style
                else self.hud_style
            )
            effective_dest_app = display_snap.destination_app
            phase = max(0.0, t - self._anim_origin)
            poll_interval = ACTIVE_POLL_INTERVAL_S if (visible or snap.state != "idle") else IDLE_POLL_INTERVAL_S

            return HudRenderModel(
                visible=visible,
                opacity=opacity,
                state=effective_state,
                accent_hex=accent_hex,
                primary_text=primary_text,
                secondary_text=secondary_text,
                hot_mic=display_snap.hot_mic,
                show_bars=show_bars,
                show_pulse_dot=show_pulse_dot,
                phase=phase,
                suppressed_fullscreen=suppressed,
                poll_interval_s=poll_interval,
                dictation_mode=effective_dict_mode,
                listen_locked=effective_listen_locked,
                glyph_kind=glyph_kind if visible else "",
                motion_kind=motion_kind if visible else "",
                hud_style=effective_hud_style,
                destination_app=effective_dest_app,
                recording_id=display_snap.recording_id,
            )


class StateFileWatcher:
    """Lightweight stat/mtime watcher for ``state.json``."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._last_mtime_ns: Optional[int] = None
        self._last_size: Optional[int] = None

    def poll(self) -> Optional[dict[str, Any]]:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            self._last_mtime_ns = None
            self._last_size = None
            return None
        except OSError:
            return None

        if st.st_mtime_ns == self._last_mtime_ns and st.st_size == self._last_size:
            return None

        try:
            raw_text = self.path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except (OSError, ValueError, json.JSONDecodeError):
            return None

        if not isinstance(payload, dict):
            return None

        self._last_mtime_ns = st.st_mtime_ns
        self._last_size = st.st_size
        return payload


class PipeUiListener(threading.Thread):
    """Optional background listener for ``\\\\.\\pipe\\gideon-ui`` push updates."""

    def __init__(
        self,
        pipe_name: str,
        on_payload: Callable[[dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> None:
        super().__init__(name="gideon-hud-pipe", daemon=True)
        self.pipe_name = pipe_name
        self.on_payload = on_payload
        self.stop_event = stop_event

    def run(self) -> None:
        if not _is_windows():
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        GENERIC_READ = 0x80000000
        OPEN_EXISTING = 3
        ERROR_BROKEN_PIPE = 109
        INVALID_HANDLE = ctypes.c_void_p(-1).value

        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        kernel32.ReadFile.restype = wintypes.BOOL
        kernel32.PeekNamedPipe.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.PeekNamedPipe.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        while not self.stop_event.is_set():
            handle = kernel32.CreateFileW(
                self.pipe_name,
                GENERIC_READ,
                0,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if not handle or handle == INVALID_HANDLE:
                self.stop_event.wait(1.0)
                continue

            buf = ctypes.create_string_buffer(4096)
            read_bytes = wintypes.DWORD(0)
            avail = wintypes.DWORD(0)
            pending = b""
            try:
                while not self.stop_event.is_set():
                    peek_ok = kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None)
                    if not peek_ok:
                        if ctypes.get_last_error() == ERROR_BROKEN_PIPE:
                            break
                        break
                    if avail.value <= 0:
                        self.stop_event.wait(0.05)
                        continue
                    to_read = min(4096, int(avail.value))
                    ok = kernel32.ReadFile(handle, buf, to_read, ctypes.byref(read_bytes), None)
                    if not ok or read_bytes.value == 0:
                        break
                    pending += buf.raw[: read_bytes.value]
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        text = line.decode("utf-8", errors="ignore").strip()
                        if not text:
                            continue
                        try:
                            payload = json.loads(text)
                            if isinstance(payload, dict):
                                self.on_payload(payload)
                        except json.JSONDecodeError:
                            continue
            finally:
                kernel32.CloseHandle(handle)
            self.stop_event.wait(0.25)


# ---------------------------------------------------------------------------
# Win32 Layered DIB Base + 2x Supersampled Pillow & GDI+ Renderers
# ---------------------------------------------------------------------------

def _argb(alpha: int, r: int, g: int, b: int) -> int:
    return ((alpha & 0xFF) << 24) | ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def _pill_box_for_canvas(width: int, height: int, dpi_scale: Optional[float] = None) -> tuple[float, float, float, float, float]:
    """Return ``(pill_x, pill_y, pill_w, pill_h, scale)`` inside a ``width x height`` canvas."""
    if height >= 54:
        scale = float(dpi_scale) if dpi_scale is not None else max(0.75, height / float(PILL_HEIGHT_PX + SHADOW_PAD_TOP + SHADOW_PAD_BOTTOM))
        pad_x = SHADOW_PAD_X * scale
        pad_top = SHADOW_PAD_TOP * scale
        pad_bottom = SHADOW_PAD_BOTTOM * scale
    else:
        scale = float(dpi_scale) if dpi_scale is not None else 1.0
        pad_x = 4.0
        pad_top = 3.0
        pad_bottom = 5.0
    pill_w = max(24.0, float(width) - pad_x * 2.0)
    pill_h = max(20.0, float(height) - pad_top - pad_bottom)
    return (pad_x, pad_top, pill_w, pill_h, scale)


def _smoothstep(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def _ease_in_out_cubic(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 4.0 * x * x * x if x < 0.5 else 1.0 - ((-2.0 * x + 2.0) ** 3) / 2.0


def _compute_plasma_strands(
    model: HudRenderModel,
    left_x: float,
    cy: float,
    w: float,
    h: float,
    *,
    num_pts: int = 34,
) -> tuple[list[list[tuple[float, float]]], Optional[tuple[float, float, float]]]:
    """Compute Dynamic Island Plasma Thread 2-strand polyline points and riding spark/glint.

    Straight and calm when silent or thinking; blooms smoothly into lower-frequency fluid waves
    only when live voice/TTS audio is active. Dictation mode keeps a low-amplitude gentle breath
    on speech and goes dead-flat immediately during stop/completion.
    """
    motion = str(getattr(model, "motion_kind", "") or "").strip().lower()
    is_dictation = _is_dictation_model(model)
    is_dict_flat = (
        _effective_dictation_mode(model) in _DICTATION_SILENT_MODES
        or motion in ("silence", "error", "approval", "success")
    )
    max_a = h * (0.36 if is_dictation else 0.46)
    t = -1.0 if is_dictation else float(model.ignite_t)
    phase = float(model.phase)
    raw_level = max(0.0, min(1.0, float(model.audio_level)))
    raw_kick = 0.0 if is_dict_flat else max(0.0, min(1.0, float(model.kick)))
    has_audio = (
        not is_dict_flat
        and model.state in ("listening", "transcribing", "speaking")
        and raw_level >= 0.005
    )
    level = raw_level if has_audio else 0.0
    kick = raw_kick if has_audio else 0.0
    if motion == "music" and not has_audio and not is_dict_flat and model.state == "thinking":
        level = 0.14 + 0.06 * (0.5 + 0.5 * math.sin(phase * 2.2))
    elif motion == "retry" and not has_audio and not is_dict_flat:
        level = 0.08 * (0.5 + 0.5 * math.sin(phase * 1.4))

    front = -0.4 if t < 0.15 else -0.4 + 1.9 * _ease_in_out_cubic((t - 0.15) / 0.78)
    strands: list[list[tuple[float, float]]] = [[], []]

    denom = float(max(1, num_pts - 1))
    for i in range(num_pts):
        xn = i / denom
        env = max(0.0, math.sin(math.pi * xn)) ** 0.7
        spatial = 0.5 + 0.5 * math.sin(xn * 4.6 - phase * 0.75) * math.cos(xn * 2.4 + phase * 0.40)
        band = max(0.0, min(1.15, level * (0.65 + 0.50 * spatial) + 0.16 * kick))

        if 0.0 <= t < 1.0:
            if t < 0.15:
                ignite = 1.0 - _smoothstep(t / 0.15)
                boost = 0.0
            else:
                ignite = _smoothstep((front - xn) / 0.22 + 0.15)
                g = (xn - front) / 0.16
                boost = (0.35 * min(1.0, level * 3.0)) * math.exp(-g * g)
        else:
            ignite = 1.0
            boost = 0.0

        amp = max_a * env * (band * ignite + boost * env)
        px = left_x + xn * w
        for strand in (0, 1):
            ph = phase + (math.pi if strand == 1 else 0.0)
            wave = (
                math.sin(xn * 5.8 - ph) * 0.72
                + math.sin(xn * 9.5 + ph * 0.45) * 0.28
            )
            py = cy + wave * amp * (-1.0 if strand == 1 else 1.0)
            strands[strand].append((px, py))

    spark: Optional[tuple[float, float, float]] = None
    if 0.15 <= t < 1.0 and -0.1 < front < 1.15:
        xd = max(0.0, min(1.0, front))
        spark_alpha = 1.0 - max(0.0, min(1.0, (t - 0.80) / 0.20))
        if spark_alpha > 0.01:
            spark = (left_x + xd * w, cy, spark_alpha)
    elif motion in ("transfer_out", "transfer_in") and not model.dictation_mode:
        prog = ((phase * 0.42) % 1.25) - 0.12
        xd = prog if motion == "transfer_out" else (1.0 - prog)
        if 0.0 <= xd <= 1.0:
            spark_alpha = 0.78 * math.sin(math.pi * xd)
            if spark_alpha > 0.02:
                spark = (left_x + xd * w, cy, spark_alpha)
    elif motion == "indeterminate" and not model.dictation_mode:
        ind_t = (phase * 0.55) % 2.0
        glint_xd = ind_t if ind_t <= 1.0 else (2.0 - ind_t)
        spark_alpha = 0.72 * (0.45 + 0.55 * math.sin(math.pi * glint_xd))
        spark = (left_x + glint_xd * w, cy, spark_alpha)
    elif motion == "indeterminate":
        ind_t = (phase * 0.55) % 2.0
        glint_xd = ind_t if ind_t <= 1.0 else (2.0 - ind_t)
        spark = (left_x + glint_xd * w, cy, 0.76)
    elif motion == "scan" and not model.dictation_mode:
        glint_xd = ((phase * 0.28) % 1.35) - 0.15
        if 0.0 <= glint_xd <= 1.0:
            glint_alpha = 0.68 * math.sin(math.pi * glint_xd)
            if glint_alpha > 0.02:
                spark = (left_x + glint_xd * w, cy, glint_alpha)
    elif motion in ("approval", "error") and not model.dictation_mode:
        spark = (left_x + w * 0.5, cy, 0.72)
    elif (motion == "reasoning" or (model.state == "thinking" and motion not in ("silence", "success"))) and not model.dictation_mode:
        glint_xd = ((phase * 0.18) % 1.4) - 0.2
        if 0.0 <= glint_xd <= 1.0:
            glint_alpha = 0.58 * math.sin(math.pi * glint_xd)
            if glint_alpha > 0.02:
                spark = (left_x + glint_xd * w, cy, glint_alpha)

    return strands, spark


def _plasma_patch_box(
    width: int,
    height: int,
    dpi_scale: Optional[float] = None,
    *,
    is_dictation: bool = False,
) -> tuple[int, int, int, int, float]:
    """Return ``(patch_x, patch_y, patch_w, patch_h, scale)`` for the Plasma Thread overlay."""
    px, py, _pw, ph, scale = _pill_box_for_canvas(width, height, dpi_scale=dpi_scale)
    if is_dictation:
        patch_w = max(24, int(round((DICTATION_PLASMA_WIDTH_PX + 2.0) * scale)))
        patch_x = int(round(px + 11.0 * scale))
    else:
        patch_w = max(28, int(round(PLASMA_PATCH_W_PX * scale)))
        patch_x = int(round(px + 13.0 * scale))
    patch_h = max(14, int(round(PLASMA_PATCH_H_PX * scale)))
    patch_y = int(round(py + (ph - patch_h) * 0.5))
    return (patch_x, patch_y, patch_w, patch_h, scale)


def render_plasma_patch(
    model: HudRenderModel,
    patch_w: int,
    patch_h: int,
    scale: float = 1.0,
) -> Any:
    """Render the 2-strand Dynamic Island Plasma Thread at 2x supersampling (~0.6ms)."""
    ss = 2
    pw2 = max(24, int(patch_w) * ss)
    ph2 = max(16, int(patch_h) * ss)
    is_dictation = _is_dictation_model(model)

    ar, ag, ab = hex_to_rgb(model.accent_hex)
    hot_r = int(round(ar + (255 - ar) * 0.6))
    hot_g = int(round(ag + (255 - ag) * 0.6))
    hot_b = int(round(ab + (255 - ab) * 0.6))
    kick = 0.0 if _effective_dictation_mode(model) in _DICTATION_SILENT_MODES else max(0.0, min(1.0, float(model.kick)))

    margin_x = 1.0 * scale * ss
    draw_w = max(8.0, float(pw2) - 2.0 * margin_x)
    draw_h = max(6.0, float(ph2) - 4.0 * scale * ss)
    cy = float(ph2) * 0.5

    strands, spark = _compute_plasma_strands(model, margin_x, cy, draw_w, draw_h, num_pts=34)

    patch2 = Image.new("RGBA", (pw2, ph2), (0, 0, 0, 0))
    glow_layer = Image.new("RGBA", (pw2, ph2), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow_layer)

    body_layer = Image.new("RGBA", (pw2, ph2), (0, 0, 0, 0))
    body_draw = ImageDraw.Draw(body_layer)

    hot_layer = Image.new("RGBA", (pw2, ph2), (0, 0, 0, 0))
    hot_draw = ImageDraw.Draw(hot_layer)

    glow_w = max(2, int(round(4.2 * scale * ss)))
    for strand in (0, 1):
        pts = strands[strand]
        glow_a = (28 if strand == 0 else 20) if is_dictation else (56 if strand == 0 else 41)
        body_a = 242 if strand == 0 else 158
        body_w = max(1, int(round((1.6 if strand == 0 else 1.1) * scale * ss)))

        glow_draw.line(pts, fill=(ar, ag, ab, glow_a), width=glow_w, joint="curve")
        body_draw.line(pts, fill=(ar, ag, ab, body_a), width=body_w, joint="curve")
        if strand == 0 and not is_dictation:
            hot_a = int(round((0.40 + 0.40 * kick) * 255))
            hot_w = max(1, int(round(0.7 * scale * ss)))
            hot_draw.line(pts, fill=(hot_r, hot_g, hot_b, hot_a), width=hot_w, joint="curve")

    if spark is not None:
        sx, sy, sa = spark
        halo_r = 5.5 * scale * ss
        dot_r = 2.2 * scale * ss
        glow_draw.ellipse(
            (sx - halo_r, sy - halo_r, sx + halo_r, sy + halo_r),
            fill=(ar, ag, ab, int(round(0.28 * sa * 255))),
        )
        hot_draw.ellipse(
            (sx - dot_r, sy - dot_r, sx + dot_r, sy + dot_r),
            fill=(hot_r, hot_g, hot_b, int(round(0.85 * sa * 255))),
        )

    patch2.alpha_composite(glow_layer)
    patch2.alpha_composite(body_layer)
    patch2.alpha_composite(hot_layer)

    resampling = getattr(Image, "Resampling", Image).BILINEAR
    return patch2.resize((patch_w, patch_h), resample=resampling)


def _draw_dictation_glyph_pil(
    draw: Any,
    cx: float,
    cy: float,
    unit: float,
    mode: str,
) -> None:
    """Draw a stationary vector microphone or closed padlock glyph centered at ``(cx, cy)``."""
    fg = (255, 255, 255, 240)
    stroke_w = max(1, int(round(1.6 * unit)))
    if mode == "locked":
        shackle_r = 3.2 * unit
        shackle_top_cy = cy - 3.4 * unit
        draw.arc(
            (
                cx - shackle_r,
                shackle_top_cy - shackle_r,
                cx + shackle_r,
                shackle_top_cy + shackle_r,
            ),
            start=180,
            end=360,
            fill=fg,
            width=stroke_w,
        )
        draw.line(
            (cx - shackle_r, shackle_top_cy, cx - shackle_r, cy - 0.8 * unit),
            fill=fg,
            width=stroke_w,
        )
        draw.line(
            (cx + shackle_r, shackle_top_cy, cx + shackle_r, cy - 0.8 * unit),
            fill=fg,
            width=stroke_w,
        )
        body_rad = max(2, int(round(1.9 * unit)))
        draw.rounded_rectangle(
            (
                int(round(cx - 5.0 * unit)),
                int(round(cy - 1.2 * unit)),
                int(round(cx + 5.0 * unit)),
                int(round(cy + 6.6 * unit)),
            ),
            radius=body_rad,
            fill=fg,
        )
        kh_r = 1.15 * unit
        kh_cy = cy + 1.4 * unit
        draw.ellipse(
            (cx - kh_r, kh_cy - kh_r, cx + kh_r, kh_cy + kh_r),
            fill=(0, 0, 0, 235),
        )
        draw.line(
            (cx, kh_cy + 0.3 * unit, cx, cy + 4.1 * unit),
            fill=(0, 0, 0, 235),
            width=max(1, int(round(1.3 * unit))),
        )
    else:
        cap_rx = 2.8 * unit
        cap_rad = max(2, int(round(cap_rx)))
        draw.rounded_rectangle(
            (
                int(round(cx - cap_rx)),
                int(round(cy - 7.0 * unit)),
                int(round(cx + cap_rx)),
                int(round(cy + 1.2 * unit)),
            ),
            radius=cap_rad,
            fill=fg,
        )
        cradle_rx = 5.0 * unit
        cradle_ry = 4.8 * unit
        cradle_cy = cy - 1.2 * unit
        draw.arc(
            (
                cx - cradle_rx,
                cradle_cy - cradle_ry,
                cx + cradle_rx,
                cradle_cy + cradle_ry,
            ),
            start=0,
            end=180,
            fill=fg,
            width=stroke_w,
        )
        stem_top = cy + 3.6 * unit
        stem_bot = cy + 6.5 * unit
        draw.line((cx, stem_top, cx, stem_bot), fill=fg, width=stroke_w)
        draw.line(
            (cx - 3.0 * unit, stem_bot, cx + 3.0 * unit, stem_bot),
            fill=fg,
            width=stroke_w,
        )


def _render_static_shell_image(
    width: int,
    height: int,
    state: str,
    primary_text: str,
    secondary_text: str,
    accent_hex: str,
    dpi_scale: Optional[float] = None,
    dictation_mode: str = "",
    *,
    hot_mic: bool = False,
    listen_locked: bool = False,
) -> Any:
    """Render the static 2x supersampled pill shell (shadow + pill + glow + rim + text + badge)."""
    w = max(32, int(width))
    h = max(24, int(height))
    ss = 2
    w2, h2 = w * ss, h * ss

    px, py, pw, ph, scale = _pill_box_for_canvas(w, h, dpi_scale=dpi_scale)
    px0 = int(round(px * ss))
    py0 = int(round(py * ss))
    px1 = int(round((px + pw) * ss))
    py1 = int(round((py + ph) * ss))
    ph2 = max(16, py1 - py0)
    radius = max(4, ph2 // 2)

    is_dictation = state == "transcribing" or bool(dictation_mode)
    eff_dict_mode = dictation_mode or ("held" if state == "transcribing" else "")
    hot_mic_chip = _has_separate_hot_mic_chip(hot_mic, secondary_text, state, is_dictation)
    layout = _pill_content_layout(
        state=state,
        secondary_text=secondary_text,
        show_bars=False,
        show_pulse_dot=False,
        dictation_mode=eff_dict_mode,
        scale=scale,
        hot_mic_chip=hot_mic_chip,
    )

    ar, ag, ab = hex_to_rgb(accent_hex)

    # 1. Soft Gaussian drop shadow padded inside canvas bounds
    canvas = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    if h >= 54:
        shadow = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        s_draw = ImageDraw.Draw(shadow)
        dy = int(round(2.0 * scale * ss))
        s_draw.rounded_rectangle(
            (px0, py0 + dy, px1, py1 + dy),
            radius=radius,
            fill=(0, 0, 0, 118),
        )
        shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(2.0, 5.5 * scale)))
        canvas = Image.alpha_composite(canvas, shadow)

    # 2. Pure jet-black pill body (#000000 @ ~96% opacity)
    pill_mask = Image.new("L", (w2, h2), 0)
    ImageDraw.Draw(pill_mask).rounded_rectangle((px0, py0, px1, py1), radius=radius, fill=255)

    pill_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    ImageDraw.Draw(pill_layer).rounded_rectangle((px0, py0, px1, py1), radius=radius, fill=(0, 0, 0, 245))

    # 3. Localized soft radial ambient glow behind the Plasma Thread on the left
    ind_cx = px0 + int(round((layout.plasma_pad_left + layout.plasma_w * 0.5) * ss))
    ind_cy = py0 + ph2 // 2
    glow_raw = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    g_draw = ImageDraw.Draw(glow_raw)
    rx_outer = int(round(32.0 * scale * ss))
    ry_outer = int(round(19.0 * scale * ss))
    rx_inner = int(round(18.0 * scale * ss))
    ry_inner = int(round(10.0 * scale * ss))
    outer_a = 32 if is_dictation else 64
    inner_a = 26 if is_dictation else 52
    g_draw.ellipse(
        (ind_cx - rx_outer, ind_cy - ry_outer, ind_cx + rx_outer, ind_cy + ry_outer),
        fill=(ar, ag, ab, outer_a),
    )
    g_draw.ellipse(
        (ind_cx - rx_inner, ind_cy - ry_inner, ind_cx + rx_inner, ind_cy + ry_inner),
        fill=(ar, ag, ab, inner_a),
    )
    glow_blurred = glow_raw.filter(ImageFilter.GaussianBlur(radius=max(3.0, 11.5 * scale)))
    glow_clipped = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    glow_clipped.paste(glow_blurred, (0, 0), pill_mask)
    pill_layer = Image.alpha_composite(pill_layer, glow_clipped)

    # 4. Rim + badge + text/glyph foreground layer
    fg_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    fg_draw = ImageDraw.Draw(fg_layer)

    fg_draw.rounded_rectangle(
        (px0 + 1, py0 + 1, px1 - 1, py1 - 1),
        radius=max(2, radius - 1),
        outline=(255, 255, 255, 36),
        width=2,
    )

    cursor_x = float(px0) + layout.left_w * ss
    cy = float(py0) + ph2 * 0.5

    primary_px = DICTATION_TEXT_FONT_SIZE_PX if is_dictation else PRIMARY_FONT_SIZE_PX
    primary_font = _load_pil_font("primary", max(10, int(round(primary_px * scale * ss))))
    badge_font = _load_pil_font("badge", max(8, int(round(BADGE_FONT_SIZE_PX * scale * ss))))

    if secondary_text:
        badge_w = layout.badge_w * ss
        badge_h = 21.0 * scale * ss
        bx1 = float(px1) - layout.badge_pad_right * ss
        bx0 = bx1 - badge_w
        by0 = cy - badge_h * 0.5
        by1 = by0 + badge_h
        b_rad = max(4, int(round(badge_h * 0.5)))

        fg_draw.rounded_rectangle(
            (int(round(bx0)), int(round(by0)), int(round(bx1)), int(round(by1))),
            radius=b_rad,
            fill=(ar, ag, ab, 44),
            outline=(ar, ag, ab, 112),
            width=2,
        )
        badge_fg = (min(255, ar + 60), min(255, ag + 60), min(255, ab + 60), 255)
        fg_draw.text(
            ((bx0 + bx1) * 0.5, cy),
            secondary_text,
            font=badge_font,
            fill=badge_fg,
            anchor="mm",
        )
        left_edge = bx0
        if hot_mic_chip and layout.hot_chip_w > 0.0:
            hx1 = bx0 - layout.hot_chip_gap * ss
            hx0 = hx1 - layout.hot_chip_w * ss
            hr, hg, hb = hex_to_rgb("#38BDF8")
            fg_draw.rounded_rectangle(
                (int(round(hx0)), int(round(by0)), int(round(hx1)), int(round(by1))),
                radius=b_rad,
                fill=(hr, hg, hb, 34),
                outline=(hr, hg, hb, 108),
                width=2,
            )
            fg_draw.text(
                ((hx0 + hx1) * 0.5, cy),
                "HOT MIC",
                font=badge_font,
                fill=(min(255, hr + 60), min(255, hg + 60), min(255, hb + 60), 255),
                anchor="mm",
            )
            left_edge = hx0
        text_right = left_edge - layout.badge_gap * ss
    else:
        text_right = float(px1) - layout.badge_pad_right * ss

    if is_dictation:
        center_x = (cursor_x + text_right) * 0.5
        if eff_dict_mode in ("held", "locked") and not primary_text:
            _draw_dictation_glyph_pil(fg_draw, center_x, cy, scale * ss, eff_dict_mode)
        elif primary_text:
            if eff_dict_mode in ("held", "locked"):
                _draw_dictation_glyph_pil(fg_draw, cursor_x + 8 * scale * ss, cy, scale * ss, eff_dict_mode)
                cursor_x += 19 * scale * ss
                center_x = (cursor_x + text_right) * .5
            elif eff_dict_mode in _DICTATION_WARNINGS:
                _draw_dictation_glyph_pil(fg_draw, cursor_x + 8 * scale * ss, cy, scale * ss, "locked" if listen_locked else "mic")
                cursor_x += 19 * scale * ss
                center_x = (cursor_x + text_right) * .5
            avail_w = max(24.0, text_right - cursor_x)
            fitted_text = _ellipsize_to_width(primary_text, primary_font, avail_w)
            if fitted_text:
                fg_draw.text(
                    (center_x, cy),
                    fitted_text,
                    font=primary_font,
                    fill=(255, 255, 255, 255),
                    anchor="mm",
                )
    else:
        avail_w = max(24.0, text_right - cursor_x)
        if listen_locked and avail_w >= 26.0 * scale * ss:
            _draw_dictation_glyph_pil(fg_draw, cursor_x + 7.5 * scale * ss, cy, scale * ss, "locked")
            cursor_x += 19.0 * scale * ss
            avail_w = max(24.0, text_right - cursor_x)
        fitted_text = _ellipsize_to_width(primary_text or "", primary_font, avail_w)
        if fitted_text:
            fg_draw.text(
                (cursor_x, cy),
                fitted_text,
                font=primary_font,
                fill=(255, 255, 255, 255),
                anchor="lm",
            )

    pill_layer = Image.alpha_composite(pill_layer, fg_layer)
    canvas = Image.alpha_composite(canvas, pill_layer)
    resampling = getattr(Image, "Resampling", Image).LANCZOS
    return canvas.resize((w, h), resample=resampling)


def _render_badge_chip(secondary_text: str, accent_hex: str, scale: float) -> Any:
    """Render a 2x->1x cached right-side badge pill for fast morph assembly."""
    ss = 2
    ar, ag, ab = hex_to_rgb(accent_hex)
    badge_font = _load_pil_font("badge", max(8, int(round(BADGE_FONT_SIZE_PX * scale * ss))))
    txt_w = float(badge_font.getlength(secondary_text)) if hasattr(badge_font, "getlength") else len(secondary_text) * 14.0
    bw_1x = max(24, int(math.ceil(max(46.0 * scale, txt_w / ss + 18.0 * scale))))
    bh_1x = max(14, int(round(21.0 * scale)))
    bw2, bh2 = bw_1x * ss, bh_1x * ss
    im2 = Image.new("RGBA", (bw2, bh2), (0, 0, 0, 0))
    d2 = ImageDraw.Draw(im2)
    b_rad = max(4, bh2 // 2)
    d2.rounded_rectangle(
        (0, 0, bw2 - 1, bh2 - 1),
        radius=b_rad,
        fill=(ar, ag, ab, 44),
        outline=(ar, ag, ab, 112),
        width=2,
    )
    badge_fg = (min(255, ar + 60), min(255, ag + 60), min(255, ab + 60), 255)
    d2.text((bw2 * 0.5, bh2 * 0.5), secondary_text, font=badge_font, fill=badge_fg, anchor="mm")
    resampling = getattr(Image, "Resampling", Image).LANCZOS
    return im2.resize((bw_1x, bh_1x), resample=resampling)


def _render_text_strip(
    primary_text: str,
    scale: float,
    pill_h: int,
    font_size_px: float = PRIMARY_FONT_SIZE_PX,
) -> Any:
    """Render a 2x->1x cached white primary text strip for fast morph & marquee assembly."""
    ss = 2
    primary_font = _load_pil_font("primary", max(10, int(round(font_size_px * scale * ss))))
    txt_w2 = (
        float(primary_font.getlength(primary_text))
        if (primary_text and hasattr(primary_font, "getlength"))
        else len(primary_text) * 16.0
    )
    w_1x = max(8, min(8192, int(math.ceil(txt_w2 / ss)) + 4))
    h_1x = max(16, int(pill_h))
    im2 = Image.new("RGBA", (w_1x * ss, h_1x * ss), (0, 0, 0, 0))
    if primary_text:
        d2 = ImageDraw.Draw(im2)
        d2.text((0, h_1x * ss * 0.5), primary_text, font=primary_font, fill=(255, 255, 255, 255), anchor="lm")
    resampling = getattr(Image, "Resampling", Image).LANCZOS
    return im2.resize((w_1x, h_1x), resample=resampling)


def _build_feather_mask(
    width: int,
    height: int,
    feather_px: int,
    fade_left: bool,
    fade_right: bool,
) -> Any:
    """Build a smoothstep L-mode horizontal edge-feather alpha mask for marquee text."""
    w = max(1, int(width))
    h = max(1, int(height))
    row = bytearray([255] * w)
    f = max(0, min(int(feather_px), w // 2))
    if f > 0:
        if fade_left:
            for i in range(f):
                t = (i + 0.5) / float(f)
                s = t * t * (3.0 - 2.0 * t)
                row[i] = max(0, min(255, int(round(255.0 * s))))
        if fade_right:
            for i in range(f):
                t = (i + 0.5) / float(f)
                s = t * t * (3.0 - 2.0 * t)
                row[w - 1 - i] = max(0, min(255, int(round(255.0 * s))))
    row_img = Image.frombytes("L", (w, 1), bytes(row))
    nearest = getattr(Image, "Resampling", Image).NEAREST
    return row_img.resize((w, h), resample=nearest)


def _text_viewport_bounds(
    width: int,
    height: int,
    model: HudRenderModel,
    scale: float,
) -> tuple[int, int, int, int]:
    """Return ``(cursor_x, py_int, vp_w, ph_int)`` for the primary text viewport."""
    px, py, pw, ph, _ = _pill_box_for_canvas(width, height, dpi_scale=scale)
    py_int = int(round(py))
    ph_int = max(16, int(round(ph)))
    is_dict = model.state == "transcribing" or bool(model.dictation_mode)
    hot_mic_chip = _has_separate_hot_mic_chip(model.hot_mic, model.secondary_text, model.state, is_dict)
    layout = _pill_content_layout(
        state=model.state,
        secondary_text=model.secondary_text,
        show_bars=model.show_bars,
        show_pulse_dot=model.show_pulse_dot,
        dictation_mode=model.dictation_mode,
        scale=scale,
        hot_mic_chip=hot_mic_chip,
    )
    cursor_x = int(round(px + layout.left_w))
    if model.listen_locked and not is_dict:
        cursor_x += int(round(19.0 * scale))
    text_right = int(round(px + pw - layout.right_w))
    vp_w = max(0, text_right - cursor_x)
    return (cursor_x, py_int, vp_w, ph_int)


def _composite_marquee_strip(
    frame: Any,
    strip: Any,
    cursor_x: int,
    py_int: int,
    vp_w: int,
    scroll_x: float,
    overflow_px: float,
    scale: float,
    mask_getter: Callable[[int, int, int, bool, bool], Any],
) -> None:
    """Crop ``strip`` at ``scroll_x`` to ``vp_w``, apply 14px edge feathering, and composite."""
    if vp_w < 8 or strip is None:
        return
    if overflow_px > 2.0 and strip.width > vp_w:
        max_sx = max(0, strip.width - vp_w)
        sx = max(0, min(max_sx, int(round(scroll_x))))
        crop_w = min(vp_w, strip.width - sx)
        if crop_w <= 0:
            return
        cropped = strip.crop((sx, 0, sx + crop_w, strip.height))
        fade_left = scroll_x > 1.0
        fade_right = scroll_x < (overflow_px - 2.0)
        if fade_left or fade_right:
            feather_px = max(4, int(round(MARQUEE_FEATHER_PX * scale)))
            mask = mask_getter(crop_w, strip.height, feather_px, fade_left, fade_right)
            cropped.putalpha(ImageChops.multiply(cropped.getchannel("A"), mask))
        frame.alpha_composite(cropped, dest=(cursor_x, py_int))
    else:
        crop_w = min(strip.width, vp_w)
        if crop_w > 0:
            cropped = strip if crop_w == strip.width else strip.crop((0, 0, crop_w, strip.height))
            frame.alpha_composite(cropped, dest=(cursor_x, py_int))


def _draw_compact_spark_pil(draw: Any, cx: float, cy: float, r: float, color: tuple[int, int, int, int]) -> None:
    """Draw a crisp 4-point sparkle glyph for transcript cleanup."""
    inner = r * 0.34
    pts = [
        (cx, cy - r),
        (cx + inner, cy - inner),
        (cx + r, cy),
        (cx + inner, cy + inner),
        (cx, cy + r),
        (cx - inner, cy + inner),
        (cx - r, cy),
        (cx - inner, cy - inner),
    ]
    draw.polygon(pts, fill=color)


def _draw_compact_check_pil(draw: Any, cx: float, cy: float, unit: float, color: tuple[int, int, int, int]) -> None:
    w = max(1, int(round(1.9 * unit)))
    pts = [
        (cx - 4.2 * unit, cy + 0.3 * unit),
        (cx - 1.2 * unit, cy + 3.4 * unit),
        (cx + 4.4 * unit, cy - 3.0 * unit),
    ]
    draw.line(pts, fill=color, width=w, joint="curve")


def _draw_compact_alert_pil(draw: Any, cx: float, cy: float, unit: float, color: tuple[int, int, int, int], *, error: bool) -> None:
    w = max(1, int(round(1.8 * unit)))
    if error:
        d = 3.3 * unit
        draw.line((cx - d, cy - d, cx + d, cy + d), fill=color, width=w)
        draw.line((cx - d, cy + d, cx + d, cy - d), fill=color, width=w)
    else:
        draw.line((cx, cy - 3.8 * unit, cx, cy + 1.0 * unit), fill=color, width=w)
        r = 1.15 * unit
        draw.ellipse((cx - r, cy + 3.2 * unit - r, cx + r, cy + 3.2 * unit + r), fill=color)


def _compute_minimal_bottom_strands(
    model: HudRenderModel,
    left_x: float,
    cy: float,
    w: float,
    h: float,
    *,
    scale: float = 1.0,
    num_pts: int = 38,
) -> tuple[list[list[tuple[float, float]]], float, float]:
    """Compute minimal bottom dictation pill multi-strand plasma + brightness multiplier.

    Returns ``(strands, brightness_scale, glow_scale)``.
    """
    motion_mode = _minimal_bottom_motion_state(model)
    phase = float(model.phase)
    raw_level = max(0.0, min(1.0, float(model.audio_level)))
    raw_kick = max(0.0, min(1.0, float(model.kick)))
    peak_disp = min(h * 0.44, COMPACT_BOTTOM_PEAK_DISP_PX * scale)

    brightness = 1.0
    glow_scale = 1.0
    if motion_mode == "ack":
        # Smoothly settle to a straight horizontal luminous line over 90ms
        st = float(getattr(model, "settle_t", -1.0))
        if st < 0.0:
            settle = 1.0
        else:
            settle = max(0.0, 1.0 - _smoothstep(st))
        amp_px = peak_disp * raw_level * settle * 0.25
        brightness = 0.88 + 0.12 * (1.0 - settle)
        glow_scale = 0.72
    elif motion_mode == "finalizing":
        # Calm horizontal thread with subtle breathing; distinct traveling pulse drawn in renderer
        cyc = math.sin((2.0 * math.pi * phase) / COMPACT_BOTTOM_FINALIZE_CYCLE_S)
        amp_px = (0.35 * scale) * (0.5 + 0.5 * cyc)
        brightness = 0.70 + 0.14 * cyc
        glow_scale = 0.72 + 0.14 * cyc
    else:
        # Listening (held) or locked: lively 4-6px peak-to-peak voice-reactive wave; silence -> flat line
        has_voice = raw_level >= 0.005
        if has_voice:
            amp_px = min(h * 0.46, (peak_disp * 1.18) * min(1.0, (raw_level ** 0.78) * 1.18 + 0.22 * raw_kick))
            brightness = 1.0 + 0.18 * raw_level
            glow_scale = 1.0 + 0.28 * raw_level
        else:
            amp_px = 0.0
        if motion_mode == "locked":
            lift = max(0.0, min(1.0, float(getattr(model, "lock_boost", 0.0))))
            brightness = brightness + 0.30 * lift
            glow_scale = glow_scale + 0.35 * lift

    strands: list[list[tuple[float, float]]] = [[], []]
    denom = float(max(1, num_pts - 1))
    for i in range(num_pts):
        xn = i / denom
        env = max(0.0, math.sin(math.pi * xn)) ** (0.52 if motion_mode != "finalizing" else 0.75)
        spatial = 0.76 + 0.24 * math.sin(xn * 5.0 - phase * 0.85) * math.cos(xn * 2.3 + phase * 0.42)
        px = left_x + xn * w
        for strand in (0, 1):
            ph = phase + (math.pi if strand == 1 else 0.0)
            if motion_mode == "finalizing":
                wave = math.sin(xn * math.pi * 2.0 - ph * 1.15)
            else:
                wave = (
                    math.sin(xn * 6.4 - ph) * 0.74
                    + math.sin(xn * 10.6 + ph * 0.55) * 0.26
                )
            sign = -1.0 if strand == 1 else 1.0
            py = cy + wave * amp_px * env * spatial * sign
            strands[strand].append((px, py))

    return (strands, brightness, glow_scale)


def _draw_compact_ack_icon_pil(
    draw: Any,
    ack_kind: str,
    cx: float,
    cy: float,
    size: float,
    rgb: tuple[int, int, int],
    alpha: int,
    *,
    stroke_w: int = 2,
) -> None:
    """Draw crisp 12px vector icon for bottom dictation ack outcomes (check/clipboard/save/alert)."""
    a = max(0, min(255, int(alpha)))
    if a <= 2:
        return
    col = (rgb[0], rgb[1], rgb[2], a)
    hs = size * 0.5
    sw = max(1, int(stroke_w))
    if ack_kind == "pasted":
        pts = [
            (cx - hs * 0.72, cy + hs * 0.04),
            (cx - hs * 0.18, cy + hs * 0.58),
            (cx + hs * 0.76, cy - hs * 0.50),
        ]
        draw.line(pts, fill=col, width=sw, joint="curve")
    elif ack_kind == "copied":
        # Crisp clipboard outline + top clip bar
        r = max(1, int(round(size * 0.14)))
        draw.rounded_rectangle(
            (cx - hs * 0.68, cy - hs * 0.56, cx + hs * 0.68, cy + hs * 0.82),
            radius=r,
            outline=col,
            width=sw,
        )
        draw.rounded_rectangle(
            (cx - hs * 0.34, cy - hs * 0.84, cx + hs * 0.34, cy - hs * 0.36),
            radius=max(1, r // 2),
            fill=(0, 0, 0, a),
            outline=col,
            width=sw,
        )
    elif ack_kind == "audio saved":
        # Crisp tray + downward arrow save icon
        draw.line((cx, cy - hs * 0.78, cx, cy + hs * 0.22), fill=col, width=sw)
        draw.line(
            [(cx - hs * 0.38, cy - hs * 0.12), (cx, cy + hs * 0.26), (cx + hs * 0.38, cy - hs * 0.12)],
            fill=col,
            width=sw,
            joint="curve",
        )
        draw.line(
            [
                (cx - hs * 0.74, cy + hs * 0.26),
                (cx - hs * 0.74, cy + hs * 0.70),
                (cx + hs * 0.74, cy + hs * 0.70),
                (cx + hs * 0.74, cy + hs * 0.26),
            ],
            fill=col,
            width=sw,
            joint="curve",
        )
    else:
        # Alert triangle + exclamation dot
        pts = [
            (cx, cy - hs * 0.78),
            (cx + hs * 0.80, cy + hs * 0.68),
            (cx - hs * 0.80, cy + hs * 0.68),
            (cx, cy - hs * 0.78),
        ]
        draw.line(pts, fill=col, width=sw, joint="curve")
        draw.line((cx, cy - hs * 0.26, cx, cy + hs * 0.18), fill=col, width=sw)
        dot_r = max(1.0, size * 0.085)
        draw.ellipse((cx - dot_r, cy + hs * 0.38 - dot_r, cx + dot_r, cy + hs * 0.38 + dot_r), fill=col)


def _scale_image_alpha(img: Any, factor: float) -> Any:
    f = max(0.0, min(1.0, float(factor)))
    if f >= 0.999:
        return img
    if f <= 0.001:
        return Image.new("RGBA", img.size, (0, 0, 0, 0))
    r_ch, g_ch, b_ch, a_ch = img.split()
    a_ch = a_ch.point(lambda v: int(round(v * f)))
    return Image.merge("RGBA", (r_ch, g_ch, b_ch, a_ch))


def _render_compact_bottom_image(
    model: HudRenderModel,
    width: int,
    height: int,
    dpi_scale: Optional[float] = None,
) -> Any:
    """Render the minimal bottom dictation pill (92x28 plasma; 108/116/138x28 ack morph @ 1x).

    Pure jet-black surface identical to the top pill, frosted 1px rim, soft Gaussian drop
    shadow, centered radial glow, and centered 66x18 multi-strand Plasma Thread that
    crossfades smoothly into a 12px vector icon + 6px gap + SF Pro Semibold 11.5px white
    outcome label (``Pasted``, ``Copied``, ``Audio saved``, or bottom error fallback).
    Listening, locked, and finalizing remain 100% text-free and icon-free.
    """
    if dpi_scale is not None:
        scale = max(0.75, min(2.5, float(dpi_scale)))
    else:
        scale = max(0.75, min(2.5, float(height) / float(COMPACT_BOTTOM_CANVAS_H_PX)))

    w = max(32, int(width))
    h = max(24, int(height))
    ss = 2
    w2, h2 = w * ss, h * ss

    pad_x = SHADOW_PAD_X * scale
    pad_top = SHADOW_PAD_TOP * scale
    pad_bottom = SHADOW_PAD_BOTTOM * scale
    px0 = int(round(pad_x * ss))
    py0 = int(round(pad_top * ss))
    px1 = int(round((float(w) - pad_x) * ss))
    py1 = int(round((float(h) - pad_bottom) * ss))
    pw2 = max(16, px1 - px0)
    ph2 = max(12, py1 - py0)
    radius = max(4, int(round(COMPACT_BOTTOM_PILL_RADIUS_PX * scale * ss)))
    radius = min(radius, ph2 // 2)
    cx = (px0 + px1) * 0.5
    cy = (py0 + py1) * 0.5

    ack_spec = _minimal_bottom_ack_spec(model)
    if ack_spec is not None:
        raw_mix = float(getattr(model, "ack_mix", 0.0) or 0.0)
        raw_contract = float(getattr(model, "ack_contract", 0.0) or 0.0)
        st = float(getattr(model, "settle_t", -1.0))
        if raw_mix > 0.001 or raw_contract > 0.001:
            ack_mix = max(0.0, min(1.0, raw_mix))
        elif st >= 0.0:
            ack_mix = _smoothstep(max(0.0, min(1.0, st)))
        else:
            ack_mix = 1.0
    else:
        ack_mix = 0.0
    plasma_mix = max(0.0, min(1.0, 1.0 - ack_mix))

    ar, ag, ab = hex_to_rgb(DICTATION_ACCENT_HEX)
    hot_r = int(round(ar + (255 - ar) * 0.62))
    hot_g = int(round(ag + (255 - ag) * 0.62))
    hot_b = int(round(ab + (255 - ab) * 0.62))

    # 1. Soft Gaussian drop shadow matching top pill
    canvas = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    dy = int(round(2.0 * scale * ss))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (px0, py0 + dy, px1, py1 + dy),
        radius=radius,
        fill=(0, 0, 0, 118),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(2.0, 5.5 * scale)))
    canvas = Image.alpha_composite(canvas, shadow)

    # 2. Pure jet-black body (#000000 @ 245) identical to top pill
    pill_mask = Image.new("L", (w2, h2), 0)
    ImageDraw.Draw(pill_mask).rounded_rectangle((px0, py0, px1, py1), radius=radius, fill=255)
    pill_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    ImageDraw.Draw(pill_layer).rounded_rectangle((px0, py0, px1, py1), radius=radius, fill=(0, 0, 0, 245))

    # 3. Plasma thread (crossfades cleanly to zero during ack morph)
    motion_mode = _minimal_bottom_motion_state(model)
    if plasma_mix > 0.01:
        plasma_w2 = min(pw2 - 12.0 * scale * ss, COMPACT_BOTTOM_PLASMA_W_PX * scale * ss)
        plasma_w2 = max(24.0 * scale * ss, plasma_w2)
        plasma_h2 = COMPACT_BOTTOM_PLASMA_H_PX * scale * ss
        plasma_left = cx - plasma_w2 * 0.5
        strands, brightness, glow_scale = _compute_minimal_bottom_strands(
            model, plasma_left, cy, plasma_w2, plasma_h2, scale=scale * ss, num_pts=38
        )

        # Localized soft radial #9B72CF glow clipped to pill_mask
        glow_raw = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        g_draw = ImageDraw.Draw(glow_raw)
        rx_outer = int(round(36.0 * scale * ss))
        ry_outer = int(round(16.0 * scale * ss))
        rx_inner = int(round(20.0 * scale * ss))
        ry_inner = int(round(9.0 * scale * ss))
        outer_a = max(0, min(255, int(round(36.0 * glow_scale * plasma_mix))))
        inner_a = max(0, min(255, int(round(28.0 * glow_scale * plasma_mix))))
        g_draw.ellipse((cx - rx_outer, cy - ry_outer, cx + rx_outer, cy + ry_outer), fill=(ar, ag, ab, outer_a))
        g_draw.ellipse((cx - rx_inner, cy - ry_inner, cx + rx_inner, cy + ry_inner), fill=(ar, ag, ab, inner_a))
        glow_blurred = glow_raw.filter(ImageFilter.GaussianBlur(radius=max(3.0, 9.5 * scale)))
        glow_clipped = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        glow_clipped.paste(glow_blurred, (0, 0), pill_mask)
        pill_layer = Image.alpha_composite(pill_layer, glow_clipped)

        plasma_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        p_glow = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        pg_draw = ImageDraw.Draw(p_glow)
        p_body = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        pb_draw = ImageDraw.Draw(p_body)
        p_hot = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        ph_draw = ImageDraw.Draw(p_hot)

        glow_w = max(2, int(round(4.0 * scale * ss)))
        b_scale = max(0.25, min(1.45, brightness))
        pulse_layer = None
        if motion_mode == "finalizing":
            pts_flat = [(plasma_left, cy), (plasma_left + plasma_w2, cy)]
            pg_draw.line(pts_flat, fill=(ar, ag, ab, max(0, min(255, int(round(36 * b_scale))))), width=glow_w)
            pb_draw.line(pts_flat, fill=(ar, ag, ab, max(0, min(255, int(round(190 * b_scale))))), width=max(1, int(round(1.4 * scale * ss))))
            ph_draw.line(pts_flat, fill=(hot_r, hot_g, hot_b, max(0, min(255, int(round(95 * b_scale))))), width=max(1, int(round(0.75 * scale * ss))))

            travel_u = 0.18 + 0.64 * (0.5 + 0.5 * math.sin((2.0 * math.pi * float(model.phase)) / COMPACT_BOTTOM_FINALIZE_CYCLE_S))
            pulse_cx = plasma_left + travel_u * plasma_w2
            pulse_raw = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
            pr_draw = ImageDraw.Draw(pulse_raw)
            pulse_rx = max(6.0, 14.0 * scale * ss)
            pulse_ry = max(2.5, 3.6 * scale * ss)
            pr_draw.ellipse((pulse_cx - pulse_rx, cy - pulse_ry, pulse_cx + pulse_rx, cy + pulse_ry), fill=(hot_r, hot_g, hot_b, 210))
            pr_draw.ellipse((pulse_cx - pulse_rx * 0.45, cy - pulse_ry * 0.50, pulse_cx + pulse_rx * 0.45, cy + pulse_ry * 0.50), fill=(255, 255, 255, 230))
            pulse_layer = pulse_raw.filter(ImageFilter.GaussianBlur(radius=max(2.0, 4.2 * scale)))
        else:
            for strand in (0, 1):
                pts = strands[strand]
                ga = max(0, min(255, int(round((38 if strand == 0 else 24) * b_scale))))
                ba = max(0, min(255, int(round((242 if strand == 0 else 158) * b_scale))))
                bw = max(1, int(round((1.65 if strand == 0 else 1.1) * scale * ss)))
                pg_draw.line(pts, fill=(ar, ag, ab, ga), width=glow_w, joint="curve")
                pb_draw.line(pts, fill=(ar, ag, ab, ba), width=bw, joint="curve")
                if strand == 0:
                    ha = max(0, min(255, int(round(135 * b_scale))))
                    hw = max(1, int(round(0.8 * scale * ss)))
                    ph_draw.line(pts, fill=(hot_r, hot_g, hot_b, ha), width=hw, joint="curve")

        plasma_layer.alpha_composite(p_glow)
        plasma_layer.alpha_composite(p_body)
        plasma_layer.alpha_composite(p_hot)
        if pulse_layer is not None:
            plasma_layer.alpha_composite(pulse_layer)
        if plasma_mix < 0.999:
            plasma_layer = _scale_image_alpha(plasma_layer, plasma_mix)
        plasma_clipped = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        plasma_clipped.paste(plasma_layer, (0, 0), pill_mask)
        pill_layer = Image.alpha_composite(pill_layer, plasma_clipped)

    # 4. Crisp outcome ack icon (12px) + 6px gap + SF Pro Semibold 11.5px white label
    if ack_spec is not None and ack_mix > 0.01:
        ack_kind, ack_label, _ack_w, _ack_hold, ack_hex = ack_spec
        kr, kg, kb = hex_to_rgb(ack_hex)

        # Subtle tinted glow anchored inside the pill
        ag_raw = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        ag_draw = ImageDraw.Draw(ag_raw)
        rx_a = int(round(34.0 * scale * ss))
        ry_a = int(round(14.0 * scale * ss))
        ag_draw.ellipse((cx - rx_a, cy - ry_a, cx + rx_a, cy + ry_a), fill=(kr, kg, kb, int(round(26.0 * ack_mix))))
        ag_blur = ag_raw.filter(ImageFilter.GaussianBlur(radius=max(3.0, 9.0 * scale)))
        ag_clip = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        ag_clip.paste(ag_blur, (0, 0), pill_mask)
        pill_layer = Image.alpha_composite(pill_layer, ag_clip)

        ack_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        ak_draw = ImageDraw.Draw(ack_layer)
        font_ack = _load_pil_font("primary", max(8, int(round(COMPACT_BOTTOM_ACK_FONT_PX * scale * ss))))
        icon_sz = 12.0 * scale * ss
        gap_px = 6.0 * scale * ss
        txt_w = float(font_ack.getlength(ack_label)) if hasattr(font_ack, "getlength") else len(ack_label) * 6.2 * scale * ss
        group_w = icon_sz + gap_px + txt_w
        gx0 = cx - group_w * 0.5
        icon_cx = gx0 + icon_sz * 0.5
        lbl_x = gx0 + icon_sz + gap_px
        alpha_i = max(0, min(255, int(round(255.0 * ack_mix))))
        _draw_compact_ack_icon_pil(
            ak_draw,
            ack_kind,
            icon_cx,
            cy,
            icon_sz,
            (kr, kg, kb),
            alpha_i,
            stroke_w=max(2, int(round(1.65 * scale * ss))),
        )
        ak_draw.text((lbl_x, cy), ack_label, font=font_ack, fill=(255, 255, 255, alpha_i), anchor="lm")
        ack_clipped = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        ack_clipped.paste(ack_layer, (0, 0), pill_mask)
        pill_layer = Image.alpha_composite(pill_layer, ack_clipped)

    # 5. Crisp 1px frosted white rim matching top pill
    rim_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    ImageDraw.Draw(rim_layer).rounded_rectangle(
        (px0 + 1, py0 + 1, px1 - 1, py1 - 1),
        radius=max(2, radius - 1),
        outline=(255, 255, 255, 36),
        width=2,
    )
    pill_layer = Image.alpha_composite(pill_layer, rim_layer)
    canvas = Image.alpha_composite(canvas, pill_layer)

    resampling = getattr(Image, "Resampling", Image).LANCZOS
    out = canvas.resize((w, h), resample=resampling)
    if model.opacity < 0.999:
        out = _scale_image_alpha(out, float(model.opacity))
    return out


def render_minimal_bottom_dictation_frame(
    model: HudRenderModel,
    *,
    dpi_scale: float = 1.0,
) -> Any:
    """Exported pure render helper for the minimal bottom dictation pill (92/108/116/138x28 @ 1x)."""
    if not _PILLOW_AVAILABLE:
        raise RuntimeError("Pillow is required for render_minimal_bottom_dictation_frame")
    scale = max(0.75, min(2.5, float(dpi_scale)))
    if model.pill_width_override is not None and int(model.pill_width_override) > 0:
        pill_w = max(int(round(COMPACT_BOTTOM_PILL_W_PX * scale)), int(model.pill_width_override))
    else:
        pill_w = compute_target_pill_width(
            replace(model, hud_style=HUD_STYLE_COMPACT_BOTTOM),
            (0, 0, 1920, 1080),
            dpi_scale=scale,
        )
    cw = pill_w + 2 * int(round(SHADOW_PAD_X * scale))
    ch = int(round(COMPACT_BOTTOM_CANVAS_H_PX * scale))
    return _render_compact_bottom_image(model, cw, ch, dpi_scale=scale)


# ---------------------------------------------------------------------------
# Native Dynamic Island Answer Expansion (Inside Top Pill)
# ---------------------------------------------------------------------------

def _wrap_text_lines(text: str, font: Any, max_width: float) -> list[str]:
    """Word-wrap ``text`` to fit within ``max_width`` using ``font`` metrics."""
    clean = str(text or "").strip()
    if not clean:
        return []
    if max_width <= 12.0 or not hasattr(font, "getlength"):
        return clean.splitlines()
    lines: list[str] = []
    for raw_para in clean.splitlines():
        para = raw_para.strip()
        if not para:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        words = para.split()
        cur = ""
        for word in words:
            cand = f"{cur} {word}".strip() if cur else word
            if font.getlength(cand) <= max_width:
                cur = cand
            else:
                if cur:
                    lines.append(cur)
                if font.getlength(word) <= max_width:
                    cur = word
                else:
                    # Hard-break very long token (e.g. URL/path/equation)
                    chunk = ""
                    for ch in word:
                        if font.getlength(chunk + ch) <= max_width or not chunk:
                            chunk += ch
                        else:
                            lines.append(chunk)
                            chunk = ch
                    cur = chunk
        if cur:
            lines.append(cur)
    return lines


def _format_answer_copy_text(doc_or_dict: Any) -> str:
    """Build clean plain-text copy content for the expanded card's Copy button."""
    doc = _normalize_answer_doc(doc_or_dict)
    parts: list[str] = []
    if doc.title:
        parts.append(doc.title)
    if doc.question:
        parts.append(f"Q: {doc.question}")
    if doc.short_answer:
        parts.append(doc.short_answer)
    if doc.items:
        item_lines = []
        for it in doc.items:
            meta = f"  ({it.size})" if it.size else ""
            item_lines.append(f"{it.index}. {it.name}{meta}")
        parts.append("\n".join(item_lines))
    if doc.prose:
        parts.append(doc.prose)
    if doc.equations:
        eq_lines = []
        for eq in doc.equations:
            rendered = answer_view_win.format_latex_unicode(eq.latex)
            if eq.label:
                eq_lines.append(f"{eq.label}: {rendered}")
            else:
                eq_lines.append(rendered)
        parts.append("\n".join(eq_lines))
    if doc.note:
        parts.append(doc.note)
    return "\n\n".join(p for p in parts if p.strip())


def _point_in_rounded_rect(
    x: float,
    y: float,
    rx0: float,
    ry0: float,
    rx1: float,
    ry1: float,
    radius: float,
) -> bool:
    """Return True if ``(x, y)`` lies inside the rounded rectangle."""
    if x < rx0 or x > rx1 or y < ry0 or y > ry1:
        return False
    r = max(0.0, min(radius, (rx1 - rx0) * 0.5, (ry1 - ry0) * 0.5))
    if r <= 0.0:
        return True
    cx0, cx1 = rx0 + r, rx1 - r
    cy0, cy1 = ry0 + r, ry1 - r
    dx = 0.0
    if x < cx0:
        dx = cx0 - x
    elif x > cx1:
        dx = x - cx1
    dy = 0.0
    if y < cy0:
        dy = cy0 - y
    elif y > cy1:
        dy = y - cy1
    return (dx * dx + dy * dy) <= (r * r)


def _draw_vector_icon_pil(
    draw: Any,
    icon_name: str,
    cx: float,
    cy: float,
    size: float,
    color: tuple[int, int, int, int],
    *,
    stroke_w: int = 2,
) -> None:
    """Draw crisp 14px-style vector icons (dismiss, copy, check, open, stop)."""
    hs = size * 0.5
    sw = max(1, int(stroke_w))
    if icon_name == "dismiss":
        d = hs * 0.68
        draw.line((cx - d, cy - d, cx + d, cy + d), fill=color, width=sw)
        draw.line((cx - d, cy + d, cx + d, cy - d), fill=color, width=sw)
    elif icon_name == "copy":
        r = max(2, int(round(size * 0.12)))
        # Crisp two-sheet overlapping document copy icon
        bx0, by0 = cx - hs * 0.24, cy - hs * 0.78
        bx1, by1 = cx + hs * 0.74, cy + hs * 0.34
        draw.rounded_rectangle((bx0, by0, bx1, by1), radius=r, outline=color, width=sw)
        fx0, fy0 = cx - hs * 0.74, cy - hs * 0.34
        fx1, fy1 = cx + hs * 0.24, cy + hs * 0.78
        draw.rounded_rectangle((fx0, fy0, fx1, fy1), radius=r, fill=(0, 0, 0, 245), outline=color, width=sw)
    elif icon_name == "check":
        pts = [
            (cx - hs * 0.62, cy + hs * 0.04),
            (cx - hs * 0.16, cy + hs * 0.50),
            (cx + hs * 0.64, cy - hs * 0.44),
        ]
        draw.line(pts, fill=color, width=sw, joint="curve")
    elif icon_name == "open":
        r = max(2, int(round(size * 0.12)))
        # Open frame box (bottom-left)
        x0, y0 = cx - hs * 0.68, cy - hs * 0.34
        x1, y1 = cx + hs * 0.34, cy + hs * 0.68
        draw.line((x0, y0, x0, y1), fill=color, width=sw)
        draw.line((x0, y1, x1, y1), fill=color, width=sw)
        draw.line((x1, y1, x1, cy + hs * 0.08), fill=color, width=sw)
        draw.line((x0, y0, cx - hs * 0.08, y0), fill=color, width=sw)
        # Diagonal arrow to top-right
        ax, ay = cx + hs * 0.68, cy - hs * 0.68
        draw.line((cx - hs * 0.05, cy + hs * 0.05, ax, ay), fill=color, width=sw)
        draw.line((ax - hs * 0.48, ay, ax, ay), fill=color, width=sw)
        draw.line((ax, ay, ax, ay + hs * 0.48), fill=color, width=sw)
    elif icon_name == "stop":
        d = hs * 0.56
        rad = max(2, int(round(size * 0.16)))
        draw.rounded_rectangle((cx - d, cy - d, cx + d, cy + d), radius=rad, fill=color)


@dataclass(frozen=True)
class _ExpandedBodyLayout:
    blocks: list[dict[str, Any]]
    content_h_1x: float


_EXPANDED_LAYOUT_CACHE: OrderedDict[tuple[Any, ...], _ExpandedBodyLayout] = OrderedDict()
_EXPANDED_BODY_CANVAS_CACHE: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
_EXPANDED_SHELL_CACHE: OrderedDict[tuple[Any, ...], tuple[Any, Any, Any]] = OrderedDict()
_EXPANDED_FEATHER_MASK_CACHE: OrderedDict[tuple[int, int, int], Any] = OrderedDict()
_EXPANDED_RIGHT_MASK_CACHE: OrderedDict[tuple[int, int, int], Any] = OrderedDict()
_EXPANDED_LAYOUT_CACHE_MAX = 16
_EXPANDED_BODY_CANVAS_CACHE_MAX = 8
_EXPANDED_SHELL_CACHE_MAX = 12
_EXPANDED_MASK_CACHE_MAX = 24


def _expanded_doc_sig(doc: answer_view_win.AnswerDocument) -> str:
    """Compact content digest so mutated documents with the same answer_id never serve stale cache."""
    h = hashlib.blake2b(digest_size=12)
    parts = [
        doc.answer_id,
        str(int(doc.revision or 0)),
        doc.title,
        doc.question,
        doc.short_answer,
        doc.prose,
        doc.note,
        doc.provider,
        doc.domain,
        doc.status,
    ]
    for it in doc.items:
        parts.append(f"I:{it.index}|{it.name}|{it.size}|{it.detail}")
    for eq in doc.equations:
        parts.append(f"E:{eq.latex}|{eq.label}|{eq.display}")
    if isinstance(doc.attachment, dict) and doc.attachment:
        parts.append("A:" + json.dumps(doc.attachment, sort_keys=True, ensure_ascii=False))
    h.update("\x1f".join(parts).encode("utf-8", errors="replace"))
    return h.hexdigest()


def _expanded_cache_get(cache: OrderedDict, key: Any) -> Any:
    val = cache.get(key)
    if val is not None:
        cache.move_to_end(key)
    return val


def _expanded_cache_put(cache: OrderedDict, key: Any, val: Any, limit: int) -> None:
    cache[key] = val
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


def _get_bottom_feather_mask(width: int, height: int, feather_h: int) -> Any:
    """Cached Pillow grayscale vertical gradient mask (replaces nested Python pixel loop!)."""
    w = max(1, int(width))
    h = max(1, int(height))
    fh = max(1, min(h, int(feather_h)))
    key = (w, h, fh)
    cached = _expanded_cache_get(_EXPANDED_FEATHER_MASK_CACHE, key)
    if cached is not None:
        return cached
    # Build 1xH vertical gradient once and stretch horizontally with NEAREST (fast C path)
    col = bytearray(h)
    solid_rows = h - fh
    for fy in range(solid_rows):
        col[fy] = 255
    denom = float(max(1, fh - 1))
    for i in range(fh):
        fy = solid_rows + i
        t_f = max(0.0, min(1.0, float(h - 1 - fy) / denom))
        s_f = t_f * t_f * (3.0 - 2.0 * t_f)
        col[fy] = max(0, min(255, int(round(255.0 * s_f))))
    strip = Image.frombytes("L", (1, h), bytes(col))
    mask = strip.resize((w, h), resample=getattr(Image, "Resampling", Image).NEAREST)
    _expanded_cache_put(_EXPANDED_FEATHER_MASK_CACHE, key, mask, _EXPANDED_MASK_CACHE_MAX)
    return mask


def _get_right_feather_mask(width: int, height: int, feather_w: int) -> Any:
    """Cached Pillow grayscale horizontal right-edge gradient mask for narrow expand frames."""
    w = max(1, int(width))
    h = max(1, int(height))
    fw = max(1, min(w, int(feather_w)))
    key = (w, h, fw)
    cached = _expanded_cache_get(_EXPANDED_RIGHT_MASK_CACHE, key)
    if cached is not None:
        return cached
    row = bytearray(w)
    solid_cols = w - fw
    for fx in range(solid_cols):
        row[fx] = 255
    denom = float(max(1, fw - 1))
    for i in range(fw):
        fx = solid_cols + i
        t_f = max(0.0, min(1.0, float(w - 1 - fx) / denom))
        s_f = t_f * t_f * (3.0 - 2.0 * t_f)
        row[fx] = max(0, min(255, int(round(255.0 * s_f))))
    strip = Image.frombytes("L", (w, 1), bytes(row))
    mask = strip.resize((w, h), resample=getattr(Image, "Resampling", Image).NEAREST)
    _expanded_cache_put(_EXPANDED_RIGHT_MASK_CACHE, key, mask, _EXPANDED_MASK_CACHE_MAX)
    return mask


def _build_expanded_body_layout(
    doc: answer_view_win.AnswerDocument,
    inner_w_1x: float,
    scale: float,
    *,
    doc_sig: Optional[str] = None,
) -> _ExpandedBodyLayout:
    """Lay out expanded card body ONCE at final logical width (cached by doc/rev/width/scale/sig)."""
    sig = doc_sig if doc_sig is not None else _expanded_doc_sig(doc)
    w_key = int(round(inner_w_1x))
    s_key = round(float(scale), 3)
    cache_key = (doc.answer_id, int(doc.revision or 0), w_key, s_key, sig)
    cached = _expanded_cache_get(_EXPANDED_LAYOUT_CACHE, cache_key)
    if cached is not None:
        return cached

    ss = 2
    u = scale * ss
    inner_w2 = max(40.0, inner_w_1x * u)

    f_q = _load_pil_font("medium", max(10, int(round(12.0 * u))))
    f_row_name = _load_pil_font("medium", max(10, int(round(13.5 * u))))
    f_row_meta = _load_pil_font("medium", max(10, int(round(12.0 * u))))
    f_prose = _load_pil_font("regular", max(10, int(round(14.0 * u))))
    f_short = _load_pil_font("medium", max(10, int(round(14.0 * u))))
    f_eq = _load_pil_font("medium", max(10, int(round(14.0 * u))))
    f_meta = _load_pil_font("medium", max(10, int(round(12.0 * u))))

    blocks: list[dict[str, Any]] = []
    y = float(EXPANDED_BODY_PAD_TOP_PX) * u

    def _add_gap(px_1x: float) -> None:
        nonlocal y
        y += px_1x * u

    # Optional muted question lead (12px Medium #A1A1AA)
    if doc.question:
        q_lines = _wrap_text_lines(doc.question, f_q, inner_w2)
        lh = 17.0 * u
        blocks.append({"kind": "question", "y": y, "lines": q_lines, "lh": lh, "font": f_q})
        y += len(q_lines) * lh
        _add_gap(8.0)

    # Numbered file/item rows (32px height each)
    if doc.items:
        row_h = float(EXPANDED_ROW_H_PX) * u
        for idx_i, it in enumerate(doc.items):
            blocks.append({
                "kind": "item_row",
                "y": y,
                "h": row_h,
                "index": it.index,
                "name": it.name,
                "meta": it.size or it.detail or "",
                "separator": idx_i < len(doc.items) - 1,
                "font_name": f_row_name,
                "font_meta": f_row_meta,
            })
            y += row_h
        if doc.short_answer or doc.prose or doc.equations or doc.note:
            _add_gap(8.0)

    # Short answer (when distinct from prose)
    if doc.short_answer and doc.short_answer.strip() != (doc.prose or "").strip():
        s_lines = _wrap_text_lines(doc.short_answer, f_short, inner_w2)
        lh = 21.0 * u
        blocks.append({"kind": "short_answer", "y": y, "lines": s_lines, "lh": lh, "font": f_short})
        y += len(s_lines) * lh
        if doc.prose or doc.equations or doc.note:
            _add_gap(8.0)

    # Prose body paragraphs (SF Pro Regular 14px, 21px line height, #E8E8EB)
    if doc.prose:
        paras = [p.strip() for p in re.split(r"\n{2,}", doc.prose.strip()) if p.strip()]
        lh = 21.0 * u
        for pi, para in enumerate(paras):
            p_lines = _wrap_text_lines(para, f_prose, inner_w2)
            blocks.append({"kind": "prose", "y": y, "lines": p_lines, "lh": lh, "font": f_prose})
            y += len(p_lines) * lh
            if pi < len(paras) - 1:
                _add_gap(8.0)
        if doc.equations or doc.note:
            _add_gap(8.0)

    # Equations (formatted via answer_view_win.format_latex_unicode)
    if doc.equations:
        eq_pad_x = 12.0 * u
        eq_pad_y = 9.0 * u
        eq_lh = 21.0 * u
        for ei, eq in enumerate(doc.equations):
            rendered = answer_view_win.format_latex_unicode(eq.latex)
            if not rendered:
                continue
            max_eq_w = max(40.0, inner_w2 - 2.0 * eq_pad_x)
            eq_label_bounded = _ellipsize_to_width(str(eq.label or ""), f_meta, inner_w2 * 0.32) if eq.label else ""
            if eq_label_bounded:
                lbl_w = float(f_meta.getlength(eq_label_bounded)) if hasattr(f_meta, "getlength") else len(eq_label_bounded) * 6.5 * u
                max_eq_w = max(40.0, max_eq_w - lbl_w - 12.0 * u)
            eq_lines = _wrap_text_lines(rendered, f_eq, max_eq_w)
            box_h = max(36.0 * u, len(eq_lines) * eq_lh + 2.0 * eq_pad_y)
            blocks.append({
                "kind": "equation",
                "y": y,
                "h": box_h,
                "lines": eq_lines,
                "lh": eq_lh,
                "pad_x": eq_pad_x,
                "pad_y": eq_pad_y,
                "label": eq_label_bounded,
                "font": f_eq,
                "font_label": f_meta,
            })
            y += box_h
            if ei < len(doc.equations) - 1:
                _add_gap(6.0)
        if doc.note or (isinstance(doc.attachment, dict) and doc.attachment):
            _add_gap(10.0)

    # Metadata / caveat line (attachment badge + note)
    meta_parts: list[str] = []
    if isinstance(doc.attachment, dict) and doc.attachment:
        att_lbl = answer_view_win._attachment_label(doc.attachment) or answer_view_win._short_crop_pill(doc.attachment)
        att_provider = str(doc.attachment.get("provider") or doc.provider or "").strip()
        if att_lbl:
            if att_provider and att_provider.lower() not in att_lbl.lower():
                att_lbl = f"{att_lbl} · {att_provider}"
            meta_parts.append(att_lbl)
    if doc.note:
        clean_note = re.sub(r"\s*\(ctime/mtime\)", "", str(doc.note)).strip()
        if clean_note:
            meta_parts.append(clean_note)
    if meta_parts:
        meta_txt = " · ".join(p for p in meta_parts if p.strip())
        m_lines = _wrap_text_lines(meta_txt, f_meta, inner_w2)
        lh = 17.0 * u
        blocks.append({"kind": "meta", "y": y, "lines": m_lines, "lh": lh, "font": f_meta})
        y += len(m_lines) * lh

    y += float(EXPANDED_BODY_PAD_BOTTOM_PX) * u
    layout_obj = _ExpandedBodyLayout(blocks=blocks, content_h_1x=y / u)
    _expanded_cache_put(_EXPANDED_LAYOUT_CACHE, cache_key, layout_obj, _EXPANDED_LAYOUT_CACHE_MAX)
    return layout_obj


def _get_expanded_body_canvas(
    doc: answer_view_win.AnswerDocument,
    layout: _ExpandedBodyLayout,
    inner_w_1x: float,
    scale: float,
    accent_hex: str,
    doc_sig: str,
) -> Any:
    """Return cached full rasterized body RGBA canvas at 2x supersampling."""
    w_key = int(round(inner_w_1x))
    s_key = round(float(scale), 3)
    cache_key = (doc.answer_id, int(doc.revision or 0), w_key, s_key, accent_hex, doc_sig)
    cached = _expanded_cache_get(_EXPANDED_BODY_CANVAS_CACHE, cache_key)
    if cached is not None:
        return cached

    ss = 2
    u = scale * ss
    ar, ag, ab = hex_to_rgb(accent_hex)
    full_body_w2 = max(40, int(round(inner_w_1x * u)))
    full_body_h2 = max(16, int(math.ceil(layout.content_h_1x * u)))
    body_canvas = Image.new("RGBA", (full_body_w2, full_body_h2), (0, 0, 0, 0))
    bd = ImageDraw.Draw(body_canvas)

    for blk in layout.blocks:
        kind = blk["kind"]
        by = float(blk["y"])
        if kind == "question":
            for li, line in enumerate(blk["lines"]):
                bd.text((0, by + li * blk["lh"]), line, font=blk["font"], fill=(161, 161, 170, 255), anchor="la")
        elif kind == "item_row":
            rh = float(blk["h"])
            rcy = by + rh * 0.5
            idx_txt = str(blk["index"])
            bd.text((0, rcy), idx_txt, font=blk["font_meta"], fill=(ar, ag, ab, 240), anchor="lm")
            raw_meta = str(blk["meta"] or "")
            meta_txt = _ellipsize_to_width(raw_meta, blk["font_meta"], full_body_w2 * 0.42) if raw_meta else ""
            name_right = float(full_body_w2)
            if meta_txt:
                bd.text((full_body_w2, rcy), meta_txt, font=blk["font_meta"], fill=(161, 161, 170, 255), anchor="rm")
                mw = float(blk["font_meta"].getlength(meta_txt)) if hasattr(blk["font_meta"], "getlength") else len(meta_txt) * 6.5 * u
                name_right = float(full_body_w2) - mw - 12.0 * u
            name_x = 22.0 * u
            fitted_name = _ellipsize_to_width(str(blk["name"] or ""), blk["font_name"], max(20.0, name_right - name_x))
            if fitted_name:
                bd.text((name_x, rcy), fitted_name, font=blk["font_name"], fill=(244, 246, 250, 255), anchor="lm")
            if blk["separator"]:
                sy_sep = int(round(by + rh - 1.0))
                bd.line((0, sy_sep, full_body_w2, sy_sep), fill=(255, 255, 255, 14), width=max(1, int(round(1.0 * scale))))
        elif kind == "short_answer":
            for li, line in enumerate(blk["lines"]):
                bd.text((0, by + li * blk["lh"]), line, font=blk["font"], fill=(244, 246, 250, 255), anchor="la")
        elif kind == "prose":
            for li, line in enumerate(blk["lines"]):
                bd.text((0, by + li * blk["lh"]), line, font=blk["font"], fill=(232, 232, 235, 255), anchor="la")
        elif kind == "equation":
            bh = float(blk["h"])
            bd.rounded_rectangle(
                (0, by, full_body_w2, by + bh),
                radius=max(4, int(round(10.0 * u))),
                fill=(255, 255, 255, 12),
            )
            eq_px = float(blk["pad_x"])
            eq_py = by + float(blk["pad_y"])
            for li, line in enumerate(blk["lines"]):
                bd.text((eq_px, eq_py + li * blk["lh"]), line, font=blk["font"], fill=(248, 250, 252, 255), anchor="la")
            if blk["label"]:
                fitted_eq_lbl = _ellipsize_to_width(str(blk["label"]), blk["font_label"], full_body_w2 * 0.32)
                if fitted_eq_lbl:
                    bd.text((full_body_w2 - eq_px, by + bh * 0.5), fitted_eq_lbl, font=blk["font_label"], fill=(161, 161, 170, 230), anchor="rm")
        elif kind == "meta":
            for li, line in enumerate(blk["lines"]):
                bd.text((0, by + li * blk["lh"]), line, font=blk["font"], fill=(161, 161, 170, 255), anchor="la")

    resampling = getattr(Image, "Resampling", Image).LANCZOS
    full_body_w1 = max(20, int(round(inner_w_1x * scale)))
    full_body_h1 = max(8, int(math.ceil(layout.content_h_1x * scale)))
    body_1x = body_canvas.resize((full_body_w1, full_body_h1), resample=resampling)
    _expanded_cache_put(_EXPANDED_BODY_CANVAS_CACHE, cache_key, body_1x, _EXPANDED_BODY_CANVAS_CACHE_MAX)
    return body_1x


def _get_expanded_shell_1x(
    canvas_w: int,
    canvas_h: int,
    px0: int,
    py0: int,
    px1: int,
    py1: int,
    radius_1x: int,
    accent_hex: str,
    scale: float,
) -> tuple[Any, Any, Any]:
    """Return cached 1x ``(shell_bg_rgba, pill_mask_L, rim_rgba)`` using half-res shadow & patch glow."""
    key = (canvas_w, canvas_h, px0, py0, px1, py1, radius_1x, accent_hex, round(scale, 3))
    cached = _expanded_cache_get(_EXPANDED_SHELL_CACHE, key)
    if cached is not None:
        return cached

    resampling = getattr(Image, "Resampling", Image)
    # 1. Soft Gaussian drop shadow rendered at half resolution (fast & smooth!)
    sw = max(16, canvas_w // 2)
    sh = max(16, canvas_h // 2)
    shadow_half = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    dy = 2.0 * scale
    ImageDraw.Draw(shadow_half).rounded_rectangle(
        (px0 * 0.5, (py0 + dy) * 0.5, px1 * 0.5, (py1 + dy) * 0.5),
        radius=max(2, int(round(radius_1x * 0.5))),
        fill=(0, 0, 0, 118),
    )
    shadow_half = shadow_half.filter(ImageFilter.GaussianBlur(radius=max(1.0, 1.4 * scale)))
    shell_bg = shadow_half.resize((canvas_w, canvas_h), resample=resampling.BILINEAR)

    # 2. Pure jet-black body (#000000 @ 245) + pill mask
    pill_mask = Image.new("L", (canvas_w, canvas_h), 0)
    ImageDraw.Draw(pill_mask).rounded_rectangle((px0, py0, px1, py1), radius=radius_1x, fill=255)
    body_black = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    ImageDraw.Draw(body_black).rounded_rectangle((px0, py0, px1, py1), radius=radius_1x, fill=(0, 0, 0, 245))

    # 3. Localized ambient glow blurred inside a tiny patch (NOT full canvas!)
    ar, ag, ab = hex_to_rgb(accent_hex)
    ind_cx = px0 + int(round((14.0 + PLASMA_WIDTH_PX * 0.5) * scale))
    ind_cy = py0 + int(round(21.0 * scale))
    blur_r = max(2.0, 5.75 * scale)
    patch_hw = int(math.ceil(36.0 * scale + blur_r * 3.0))
    patch_hh = int(math.ceil(20.0 * scale + blur_r * 3.0))
    gp_x0 = max(0, ind_cx - patch_hw)
    gp_y0 = max(0, ind_cy - patch_hh)
    gp_x1 = min(canvas_w, ind_cx + patch_hw)
    gp_y1 = min(canvas_h, ind_cy + patch_hh)
    if gp_x1 > gp_x0 and gp_y1 > gp_y0:
        glow_patch = Image.new("RGBA", (gp_x1 - gp_x0, gp_y1 - gp_y0), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow_patch)
        lcx = ind_cx - gp_x0
        lcy = ind_cy - gp_y0
        rx1 = int(round(36.0 * scale))
        ry1 = int(round(20.0 * scale))
        rx2 = int(round(18.0 * scale))
        ry2 = int(round(10.0 * scale))
        gd.ellipse((lcx - rx1, lcy - ry1, lcx + rx1, lcy + ry1), fill=(ar, ag, ab, 60))
        gd.ellipse((lcx - rx2, lcy - ry2, lcx + rx2, lcy + ry2), fill=(ar, ag, ab, 48))
        glow_patch = glow_patch.filter(ImageFilter.GaussianBlur(radius=blur_r))
        mask_crop = pill_mask.crop((gp_x0, gp_y0, gp_x1, gp_y1))
        clipped_patch = Image.new("RGBA", glow_patch.size, (0, 0, 0, 0))
        clipped_patch.paste(glow_patch, (0, 0), mask_crop)
        body_black.alpha_composite(clipped_patch, dest=(gp_x0, gp_y0))

    shell_bg = Image.alpha_composite(shell_bg, body_black)

    # 4. Crisp 1px frosted white rim
    rim_layer = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    ImageDraw.Draw(rim_layer).rounded_rectangle(
        (px0, py0, px1, py1),
        radius=radius_1x,
        outline=(255, 255, 255, 36),
        width=1,
    )
    out = (shell_bg, pill_mask, rim_layer)
    _expanded_cache_put(_EXPANDED_SHELL_CACHE, key, out, _EXPANDED_SHELL_CACHE_MAX)
    return out


def compute_expanded_card_size(
    doc_or_dict: Any,
    screen_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
    *,
    width: Optional[int] = None,
    height: Optional[int] = None,
    dpi_scale: float = 1.0,
) -> tuple[int, int, float]:
    """Return ``(pill_w_px, pill_h_px, max_scroll_px)`` in device pixels clamped to work area."""
    scale = max(0.75, min(2.5, float(dpi_scale)))
    left, top, right, bottom = screen_rect
    work_w_1x = max(168.0, float(right - left) / scale)
    work_h_1x = max(120.0, float(bottom - top) / scale)
    max_w_1x = max(136.0, work_w_1x - 32.0)
    usable_h_1x = max(float(PILL_HEIGHT_PX), work_h_1x - 24.0)
    max_h_1x = min(
        float(EXPANDED_MAX_HEIGHT_PX),
        usable_h_1x,
        max(min(float(EXPANDED_MIN_HEIGHT_PX), usable_h_1x), float(int(work_h_1x * EXPANDED_MAX_WORK_H_FRAC))),
    )

    target_w_1x = float(EXPANDED_WIDTH_PX) if width is None else float(width)
    min_w_1x = min(240.0, max_w_1x)
    pill_w_1x = max(min_w_1x, min(max_w_1x, target_w_1x))
    inner_w_1x = max(64.0, pill_w_1x - 2.0 * EXPANDED_BODY_PAD_X_PX)

    doc = _normalize_answer_doc(doc_or_dict)
    doc_sig = _expanded_doc_sig(doc)
    layout = _build_expanded_body_layout(doc, inner_w_1x, scale, doc_sig=doc_sig)
    chrome_h_1x = float(EXPANDED_HEADER_H_PX + EXPANDED_FOOTER_H_PX)
    natural_h_1x = chrome_h_1x + layout.content_h_1x

    if height is not None:
        pill_h_1x = max(float(PILL_HEIGHT_PX), min(max_h_1x, float(height)))
    else:
        min_h_1x = min(float(EXPANDED_MIN_HEIGHT_PX), max_h_1x)
        pill_h_1x = max(min_h_1x, min(max_h_1x, natural_h_1x))

    body_vp_1x = max(0.0, pill_h_1x - chrome_h_1x)
    max_scroll_1x = max(0.0, layout.content_h_1x - body_vp_1x)
    return (
        int(round(pill_w_1x * scale)),
        int(round(pill_h_1x * scale)),
        max_scroll_1x * scale,
    )


def compute_expanded_geometry(
    pill_w: int,
    pill_h: int,
    screen_rect: tuple[int, int, int, int],
    *,
    y_offset: int = DEFAULT_Y_OFFSET_WITH_ISLAND,
    dpi_scale: float = 1.0,
) -> PillGeometry:
    """Compute top-centered layered window geometry with fixed top edge ``y_top``."""
    scale = max(0.75, min(2.5, float(dpi_scale)))
    left, top, right, bottom = screen_rect
    mon_w = max(320, int(right - left))
    pad_x = int(round(SHADOW_PAD_X * scale))
    pad_top = int(round(SHADOW_PAD_TOP * scale))
    pad_bottom = int(round(SHADOW_PAD_BOTTOM * scale))
    pw = max(int(round(136 * scale)), int(pill_w))
    ph = max(int(round(PILL_HEIGHT_PX * scale)), int(pill_h))
    win_w = pw + 2 * pad_x
    win_h = ph + pad_top + pad_bottom
    screen_pill_x = int(left + (mon_w - pw) // 2)
    raw_pill_y = int(top + round(y_offset * scale))
    base_pill_y = max(int(top + pad_top), min(int(bottom - ph - round(8 * scale)), raw_pill_y))
    return PillGeometry(
        x=screen_pill_x - pad_x,
        y=base_pill_y - pad_top,
        width=win_w,
        height=win_h,
        pill_x=pad_x,
        pill_y=pad_top,
        pill_w=pw,
        pill_h=ph,
    )


def _render_expanded_answer_impl(
    doc_or_dict: Any,
    *,
    accent_hex: str = "#60A5FA",
    badge_text: str = "FILES",
    expand_t: float = 1.0,
    width: int = EXPANDED_WIDTH_PX,
    height: Optional[int] = None,
    current_pill_w: Optional[float] = None,
    current_pill_h: Optional[float] = None,
    scroll_y: float = 0.0,
    scroll_fade: float = 0.0,
    hover_id: str = "",
    pressed_id: str = "",
    show_followup: bool = True,
    show_stop: bool = False,
    followup_status: str = "",
    followup_status_error: bool = False,
    copied_flash: float = 0.0,
    audio_level: float = 0.35,
    phase: float = 1.2,
    dpi_scale: float = 1.0,
    screen_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
    final_size_hint: Optional[tuple[int, int, float]] = None,
) -> tuple[Any, dict[str, tuple[int, int, int, int]], float]:
    """Internal expanded renderer returning ``(rgba_image, hitboxes, max_scroll_px)``."""
    scale = max(0.75, min(2.5, float(dpi_scale)))
    ss = 2
    u = scale * ss
    t_exp = max(0.0, min(1.0, float(expand_t)))
    doc = _normalize_answer_doc(doc_or_dict)
    doc_sig = _expanded_doc_sig(doc)

    if final_size_hint is not None:
        final_pw, final_ph, _ = final_size_hint
    else:
        final_pw, final_ph, _ = compute_expanded_card_size(
            doc,
            screen_rect=screen_rect,
            width=width,
            height=height,
            dpi_scale=scale,
        )
    final_pw_1x = final_pw / scale
    final_ph_1x = final_ph / scale
    compact_w_1x = min(final_pw_1x, 420.0)
    compact_h_1x = float(PILL_HEIGHT_PX)
    # Delay footer reveal until expansion has sufficient height for clean body rows (no mid-row slicing)
    footer_alpha = max(0.0, min(1.0, (t_exp - 0.72) / 0.24)) if t_exp < 0.999 else 1.0

    if current_pill_w is not None:
        cur_pw = max(int(round(136 * scale)), int(round(current_pill_w)))
    else:
        cur_pw = int(round((compact_w_1x + (final_pw_1x - compact_w_1x) * t_exp) * scale))

    if current_pill_h is not None:
        cur_ph = max(int(round(PILL_HEIGHT_PX * scale)), int(round(current_pill_h)))
    else:
        cur_ph = int(round((compact_h_1x + (final_ph_1x - compact_h_1x) * t_exp) * scale))

    pad_x = int(round(SHADOW_PAD_X * scale))
    pad_top = int(round(SHADOW_PAD_TOP * scale))
    pad_bottom = int(round(SHADOW_PAD_BOTTOM * scale))
    canvas_w = cur_pw + 2 * pad_x
    canvas_h = cur_ph + pad_top + pad_bottom
    resampling_lanczos = getattr(Image, "Resampling", Image).LANCZOS

    px0 = pad_x
    py0 = pad_top
    px1 = pad_x + cur_pw
    py1 = pad_top + cur_ph
    pw1 = max(8, cur_pw)
    ph1 = max(8, cur_ph)

    radius_1x = max(2, min(ph1 // 2, int(round((EXPANDED_RADIUS_START_PX + (EXPANDED_RADIUS_END_PX - EXPANDED_RADIUS_START_PX) * t_exp) * scale))))
    ar, ag, ab = hex_to_rgb(accent_hex)
    header_h1 = float(EXPANDED_HEADER_H_PX) * scale
    footer_h1 = float(EXPANDED_FOOTER_H_PX) * scale
    reveal_alpha = _smoothstep((t_exp - EXPANDED_REVEAL_T0) / (EXPANDED_REVEAL_T1 - EXPANDED_REVEAL_T0))

    # 1. Cached 1x shell (half-res soft shadow + jet-black body + tiny-patch ambient glow + 1px frosted rim)
    shell_bg, pill_mask, rim_layer = _get_expanded_shell_1x(
        canvas_w, canvas_h, px0, py0, px1, py1, radius_1x, accent_hex, scale
    )
    canvas = shell_bg.copy()
    fg_1x = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    hitboxes: dict[str, tuple[int, int, int, int]] = {}

    def _draw_strip_icon_button(
        strip_draw: Any,
        strip_y0_1x: int,
        btn_id: str,
        icon_name: str,
        cx_btn_2x: float,
        cy_btn_2x: float,
        *,
        icon_rgb: tuple[int, int, int] = (232, 232, 236),
        hover_rgb: tuple[int, int, int] = (255, 255, 255),
        hover_a: int = 20,
        press_a: int = 36,
    ) -> tuple[float, float, float, float]:
        btn_sz = 30.0 * u
        bx0 = cx_btn_2x - btn_sz * 0.5
        by0 = cy_btn_2x - btn_sz * 0.5
        bx1 = cx_btn_2x + btn_sz * 0.5
        by1 = cy_btn_2x + btn_sz * 0.5
        if pressed_id == btn_id:
            strip_draw.rounded_rectangle((bx0, by0, bx1, by1), radius=int(round(8.0 * u)), fill=(*hover_rgb, press_a))
        elif hover_id == btn_id:
            strip_draw.rounded_rectangle((bx0, by0, bx1, by1), radius=int(round(8.0 * u)), fill=(*hover_rgb, hover_a))
        alpha_i = 255 if (btn_id == "dismiss") else int(round(255 * max(0.0, footer_alpha)))
        icon_px = 14.0 if btn_id == "dismiss" else 15.5
        if alpha_i > 4:
            _draw_vector_icon_pil(
                strip_draw,
                icon_name,
                cx_btn_2x,
                cy_btn_2x,
                icon_px * u,
                (*icon_rgb, alpha_i),
                stroke_w=max(2, int(round(1.65 * u))),
            )
        hitboxes[btn_id] = (
            px0 + int(round(bx0 / ss)),
            strip_y0_1x + int(round(by0 / ss)),
            px0 + int(round(bx1 / ss)),
            strip_y0_1x + int(round(by1 / ss)),
        )
        return (bx0, by0, bx1, by1)

    # 2. Header strip (rendered crisp at 2x ONLY over the small 42px strip, then downsampled!)
    hdr_strip_h1 = max(1, min(ph1, int(math.ceil(header_h1))))
    hdr_strip_2x = Image.new("RGBA", (pw1 * ss, hdr_strip_h1 * ss), (0, 0, 0, 0))
    hdr_draw = ImageDraw.Draw(hdr_strip_2x)
    hdr_cy_2x = 21.0 * u

    is_steady_domain = str(getattr(doc, "domain", "") or "").strip().lower() == "codex" or float(audio_level) <= 0.05
    plasma_model = HudRenderModel(
        visible=True,
        opacity=1.0,
        state="working" if is_steady_domain else "speaking",
        accent_hex=accent_hex,
        primary_text="",
        secondary_text="",
        hot_mic=False,
        show_bars=not is_steady_domain,
        show_pulse_dot=is_steady_domain,
        phase=float(phase),
        suppressed_fullscreen=False,
        poll_interval_s=ACTIVE_POLL_INTERVAL_S,
        audio_level=0.0 if is_steady_domain else max(0.0, min(1.0, float(audio_level))),
        ignite_t=-1.0,
        kick=0.0,
        motion_kind="steady" if is_steady_domain else "audio",
    )
    patch_w = max(28, int(round(PLASMA_WIDTH_PX * scale)))
    patch_h = max(14, int(round(PLASMA_HEIGHT_PX * scale)))
    patch_1x = render_plasma_patch(plasma_model, patch_w, patch_h, scale=scale)

    dismiss_cx = float(pw1 * ss) - 12.0 * u - 15.0 * u
    d_bx0, _, _, _ = _draw_strip_icon_button(hdr_draw, py0, "dismiss", "dismiss", dismiss_cx, hdr_cy_2x, icon_rgb=(212, 212, 218))
    hdr_right = d_bx0 - 6.0 * u

    badge_str = str(badge_text or "").strip().upper()
    title_left = (14.0 + PLASMA_WIDTH_PX + 10.0) * u
    if badge_str and (hdr_right - title_left) > 56.0 * u:
        b_font = _load_pil_font("badge", max(8, int(round(BADGE_FONT_SIZE_PX * u))))
        b_tw = float(b_font.getlength(badge_str)) if hasattr(b_font, "getlength") else len(badge_str) * 6.5 * u
        bw = max(44.0 * u, b_tw + 16.0 * u)
        bh = 21.0 * u
        if (hdr_right - bw) > (title_left + 12.0 * u):
            bx1 = hdr_right
            bx0 = bx1 - bw
            by0 = hdr_cy_2x - bh * 0.5
            by1 = hdr_cy_2x + bh * 0.5
            hdr_draw.rounded_rectangle(
                (bx0, by0, bx1, by1),
                radius=max(4, int(round(bh * 0.5))),
                fill=(ar, ag, ab, 44),
                outline=(ar, ag, ab, 112),
                width=2,
            )
            hdr_draw.text(
                ((bx0 + bx1) * 0.5, hdr_cy_2x),
                badge_str,
                font=b_font,
                fill=(min(255, ar + 60), min(255, ag + 60), min(255, ab + 60), 255),
                anchor="mm",
            )
            hdr_right = bx0 - 10.0 * u

    title_avail = hdr_right - title_left
    if title_avail > 16.0 * u:
        title_font = _load_pil_font("primary", max(10, int(round(PRIMARY_FONT_SIZE_PX * u))))
        title_txt = _ellipsize_to_width(doc.title or "Answer", title_font, title_avail)
        if title_txt:
            hdr_draw.text((title_left, hdr_cy_2x), title_txt, font=title_font, fill=(255, 255, 255, 255), anchor="lm")

    hdr_1x = hdr_strip_2x.resize((pw1, hdr_strip_h1), resample=resampling_lanczos)
    fg_1x.alpha_composite(hdr_1x, dest=(px0, py0))
    px_plasma = px0 + int(round(14.0 * scale))
    py_plasma = py0 + int(round(21.0 * scale - patch_h * 0.5))
    fg_1x.alpha_composite(patch_1x, dest=(px_plasma, py_plasma))

    # 3. Body (cropped directly from cached 1x supersampled body canvas + cached feather masks!)
    final_inner_w_1x = max(64.0, final_pw_1x - 2.0 * EXPANDED_BODY_PAD_X_PX)
    layout = _build_expanded_body_layout(doc, final_inner_w_1x, scale, doc_sig=doc_sig)
    final_body_vp_1x = max(0.0, final_ph_1x - EXPANDED_HEADER_H_PX - EXPANDED_FOOTER_H_PX)
    max_scroll_px = max(0.0, layout.content_h_1x - final_body_vp_1x) * scale
    clamped_scroll_px = max(0.0, min(max_scroll_px, float(scroll_y)))

    reserved_footer_h1 = (12.0 * scale) + (footer_h1 - 12.0 * scale) * footer_alpha
    show_footer = footer_alpha > 0.02 and ph1 >= (header_h1 + reserved_footer_h1 + 8.0 * scale)
    body_top1 = float(py0) + header_h1
    body_bot1 = float(py1) - reserved_footer_h1
    body_vp_h1 = max(0, int(round(body_bot1 - body_top1)))
    fg_draw_1x = ImageDraw.Draw(fg_1x)

    if reveal_alpha > 0.01 and body_vp_h1 > 2:
        div_a = int(round(22 * reveal_alpha))
        fg_draw_1x.line((px0 + 1, int(round(body_top1)), px1 - 1, int(round(body_top1))), fill=(255, 255, 255, div_a), width=1)

        body_canvas_1x = _get_expanded_body_canvas(doc, layout, final_inner_w_1x, scale, accent_hex, doc_sig)
        scroll_y1 = int(round(clamped_scroll_px))
        max_crop_y0 = max(0, body_canvas_1x.height - body_vp_h1)
        crop_y0 = max(0, min(max_crop_y0, scroll_y1))
        crop_y1 = min(body_canvas_1x.height, crop_y0 + body_vp_h1)
        body_vis = body_canvas_1x.crop((0, crop_y0, body_canvas_1x.width, crop_y1))

        cur_inner_w1 = max(1, pw1 - int(round(2.0 * EXPANDED_BODY_PAD_X_PX * scale)))
        needs_right_feather = body_vis.width > cur_inner_w1
        if needs_right_feather:
            body_vis = body_vis.crop((0, 0, cur_inner_w1, body_vis.height))

        if reveal_alpha < 0.999 or (t_exp < 0.96 and body_vis.height > 6) or (needs_right_feather and body_vis.width > 6):
            r_c, g_c, b_c, a_c = body_vis.split()
            if reveal_alpha < 0.999:
                a_c = a_c.point(lambda v: int(round(v * reveal_alpha)))
            if t_exp < 0.96 and body_vis.height > 6:
                feather_h = min(body_vis.height, max(2, int(round(26.0 * scale))))
                a_c = ImageChops.multiply(a_c, _get_bottom_feather_mask(body_vis.width, body_vis.height, feather_h))
            if needs_right_feather and body_vis.width > 6:
                feather_w = min(body_vis.width, max(2, int(round(22.0 * scale))))
                a_c = ImageChops.multiply(a_c, _get_right_feather_mask(body_vis.width, body_vis.height, feather_w))
            body_vis = Image.merge("RGBA", (r_c, g_c, b_c, a_c))

        fg_1x.alpha_composite(
            body_vis,
            dest=(px0 + int(round(EXPANDED_BODY_PAD_X_PX * scale)), int(round(body_top1))),
        )

        # Scrollbar thumb (3px rounded, strictly clamped inside track!)
        sf = max(0.0, min(1.0, float(scroll_fade)))
        if sf > 0.01 and max_scroll_px > 1.0 and body_vp_h1 > 10:
            total_content_h1 = max(1.0, layout.content_h_1x * scale)
            track_pad = 6.0 * scale
            track_h = max(4.0, float(body_vp_h1) - 2.0 * track_pad)
            thumb_h = min(track_h, max(min(track_h, 20.0 * scale), track_h * (float(body_vp_h1) / total_content_h1)))
            scroll_frac = clamped_scroll_px / max_scroll_px
            thumb_y0 = body_top1 + track_pad + max(0.0, track_h - thumb_h) * scroll_frac
            thumb_w = max(2.0, 3.0 * scale)
            tx1 = float(px1) - 6.0 * scale
            tx0 = tx1 - thumb_w
            thumb_a = int(round(70 * sf * reveal_alpha))
            fg_draw_1x.rounded_rectangle(
                (tx0, thumb_y0, tx1, thumb_y0 + thumb_h),
                radius=max(1, int(round(thumb_w * 0.5))),
                fill=(255, 255, 255, thumb_a),
            )

    # 4. Footer strip (rendered crisp at 2x ONLY over the small reserved footer strip!)
    if show_footer:
        ftr_strip_h1 = max(1, min(ph1, int(math.ceil(reserved_footer_h1))))
        fy0_1x = py1 - ftr_strip_h1
        ftr_strip_2x = Image.new("RGBA", (pw1 * ss, ftr_strip_h1 * ss), (0, 0, 0, 0))
        ftr_draw = ImageDraw.Draw(ftr_strip_2x)
        fcy_2x = max(ftr_strip_h1 * ss, footer_h1 * ss) * 0.5
        fdiv_a = int(round(18 * footer_alpha))
        ftr_draw.line((int(round(1.0 * u)), 0, pw1 * ss - int(round(1.0 * u)), 0), fill=(255, 255, 255, fdiv_a), width=max(1, int(round(1.0 * scale))))

        right_btn_cx = float(pw1 * ss) - 12.0 * u - 15.0 * u
        if show_stop:
            s_bx0, _, _, _ = _draw_strip_icon_button(
                ftr_draw,
                fy0_1x,
                "stop",
                "stop",
                right_btn_cx,
                fcy_2x,
                icon_rgb=(251, 113, 133),
                hover_rgb=(251, 113, 133),
                hover_a=28,
                press_a=48,
            )
            right_btn_cx = s_bx0 - 4.0 * u - 15.0 * u

        o_bx0, _, _, _ = _draw_strip_icon_button(ftr_draw, fy0_1x, "open", "open", right_btn_cx, fcy_2x)
        right_btn_cx = o_bx0 - 4.0 * u - 15.0 * u

        copied_on = float(copied_flash) > 0.01
        c_bx0, _, _, _ = _draw_strip_icon_button(
            ftr_draw,
            fy0_1x,
            "copy",
            "check" if copied_on else "copy",
            right_btn_cx,
            fcy_2x,
            icon_rgb=(52, 211, 153) if copied_on else (232, 232, 236),
        )
        left_of_btns = c_bx0 - 16.0 * u
        if copied_on:
            cf_font = _load_pil_font("medium", max(9, int(round(11.5 * u))))
            ftr_draw.text(
                (left_of_btns, fcy_2x),
                "Copied",
                font=cf_font,
                fill=(52, 211, 153, int(round(255 * footer_alpha))),
                anchor="rm",
            )
            left_of_btns -= 52.0 * u

        if show_followup and left_of_btns > (96.0 * u):
            chip_x0 = 14.0 * u
            chip_x1 = left_of_btns
            chip_h = 26.0 * u
            chip_y0 = fcy_2x - chip_h * 0.5
            chip_y1 = fcy_2x + chip_h * 0.5
            if pressed_id == "followup":
                cfill_a, crim_a = 36, 54
            elif hover_id == "followup":
                cfill_a, crim_a = 22, 42
            else:
                cfill_a, crim_a = 12, 28
            ftr_draw.rounded_rectangle(
                (chip_x0, chip_y0, chip_x1, chip_y1),
                radius=max(4, int(round(chip_h * 0.5))),
                fill=(255, 255, 255, int(round(cfill_a * footer_alpha))),
                outline=(255, 255, 255, int(round(crim_a * footer_alpha))),
                width=2,
            )
            fu_font = _load_pil_font("medium", max(9, int(round(12.5 * u))))
            default_placeholder = "Hold RAlt to follow up, or type..." if show_stop else "Ask follow-up..."
            chip_label = str(followup_status or "").strip() or default_placeholder
            if followup_status:
                chip_rgb = (251, 113, 133) if followup_status_error else (212, 212, 218)
            else:
                chip_rgb = (161, 161, 170)
            fu_txt = _ellipsize_to_width(chip_label, fu_font, max(20.0, (chip_x1 - chip_x0) - 20.0 * u))
            if fu_txt:
                ftr_draw.text(
                    (chip_x0 + 12.0 * u, fcy_2x),
                    fu_txt,
                    font=fu_font,
                    fill=(*chip_rgb, int(round(255 * footer_alpha))),
                    anchor="lm",
                )
            hitboxes["followup"] = (
                px0 + int(round(chip_x0 / ss)),
                fy0_1x + int(round(chip_y0 / ss)),
                px0 + int(round(chip_x1 / ss)),
                fy0_1x + int(round(chip_y1 / ss)),
            )

        ftr_1x = ftr_strip_2x.resize((pw1, ftr_strip_h1), resample=resampling_lanczos)
        fg_1x.alpha_composite(ftr_1x, dest=(px0, fy0_1x))

    # 5. Clip fg to rounded pill mask + crisp frosted white rim (NO full-card 2x resize!)
    fg_clipped = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    fg_clipped.paste(fg_1x, (0, 0), pill_mask)
    canvas = Image.alpha_composite(canvas, fg_clipped)
    canvas = Image.alpha_composite(canvas, rim_layer)
    return (canvas, hitboxes, max_scroll_px)


def render_expanded_answer_frame(
    doc_or_dict: Any,
    *,
    accent_hex: str = "#60A5FA",
    badge_text: str = "FILES",
    expand_t: float = 1.0,
    width: int = EXPANDED_WIDTH_PX,
    height: Optional[int] = None,
    scroll_y: float = 0.0,
    scroll_fade: float = 0.0,
    hover_id: str = "",
    pressed_id: str = "",
    show_followup: bool = True,
    show_stop: bool = False,
    copied_flash: float = 0.0,
    audio_level: float = 0.35,
    phase: float = 1.2,
    dpi_scale: float = 1.0,
) -> tuple[Any, dict[str, tuple[int, int, int, int]]]:
    """Exported pure render helper returning ``(PIL.Image RGBA, hitboxes_dict)``."""
    if not _PILLOW_AVAILABLE:
        raise RuntimeError("Pillow is required for render_expanded_answer_frame")
    out, hitboxes, _ = _render_expanded_answer_impl(
        doc_or_dict,
        accent_hex=accent_hex,
        badge_text=badge_text,
        expand_t=expand_t,
        width=width,
        height=height,
        scroll_y=scroll_y,
        scroll_fade=scroll_fade,
        hover_id=hover_id,
        pressed_id=pressed_id,
        show_followup=show_followup,
        show_stop=show_stop,
        copied_flash=copied_flash,
        audio_level=audio_level,
        phase=phase,
        dpi_scale=dpi_scale,
    )
    return (out, hitboxes)


def render_rgba_image(
    model: HudRenderModel,
    width: int,
    height: int,
    dpi_scale: Optional[float] = None,
) -> Any:
    """Render ``model`` at 2x supersampling into a straight-alpha ``width x height`` RGBA PIL Image."""
    if not _PILLOW_AVAILABLE:
        raise RuntimeError("Pillow is required for render_rgba_image")

    if _is_compact_bottom(model):
        return _render_compact_bottom_image(model, width, height, dpi_scale=dpi_scale)

    w = max(32, int(width))
    h = max(24, int(height))
    px, _py, pw, _ph, scale = _pill_box_for_canvas(w, h, dpi_scale=dpi_scale)
    is_dictation = _is_dictation_model(model)
    eff_dict_mode = _effective_dictation_mode(model)
    scroll_allowed = (model.state in ("listening", "speaking", "error")) and not is_dictation
    _, _, raw_overflow_px = compute_marquee_metrics(model, pw, dpi_scale=scale)
    overflow_px = raw_overflow_px if scroll_allowed else 0.0
    use_marquee = scroll_allowed and (overflow_px > 2.0 or model.scroll_x > 0.0)
    if (
        model.state == "listening"
        and not is_dictation
        and overflow_px > 2.0
        and model.marquee_overflow_px <= 0.0
        and model.scroll_x == 0.0
    ):
        effective_scroll_x = overflow_px
    else:
        effective_scroll_x = max(0.0, min(overflow_px, float(model.scroll_x)))

    out = _render_static_shell_image(
        w,
        h,
        model.state,
        "" if use_marquee else model.primary_text,
        model.secondary_text,
        model.accent_hex,
        dpi_scale=scale,
        dictation_mode=eff_dict_mode,
        hot_mic=model.hot_mic,
        listen_locked=model.listen_locked,
    )

    if use_marquee and model.primary_text:
        cursor_x, py_int, vp_w, ph_int = _text_viewport_bounds(w, h, model, scale)
        strip = _render_text_strip(model.primary_text, scale, ph_int, PRIMARY_FONT_SIZE_PX)
        _composite_marquee_strip(
            out,
            strip,
            cursor_x,
            py_int,
            vp_w,
            effective_scroll_x,
            overflow_px,
            scale,
            _build_feather_mask,
        )

    if is_dictation or model.state != "idle" or model.show_bars or model.show_pulse_dot:
        patch_x, patch_y, patch_w, patch_h, _ = _plasma_patch_box(
            w, h, dpi_scale=scale, is_dictation=is_dictation
        )
        patch = render_plasma_patch(model, patch_w, patch_h, scale=scale)
        out.alpha_composite(patch, dest=(patch_x, patch_y))

    if model.opacity < 0.999:
        alpha_scale = max(0.0, min(1.0, float(model.opacity)))
        r_ch, g_ch, b_ch, a_ch = out.split()
        a_ch = a_ch.point(lambda v: int(round(v * alpha_scale)))
        out = Image.merge("RGBA", (r_ch, g_ch, b_ch, a_ch))
    return out


class _DibLayeredBase:
    """Shared Win32 32-bit DIB section & ``UpdateLayeredWindow`` plumbing."""

    def __init__(self) -> None:
        if not _is_windows():
            raise RuntimeError("Win32 layered HUD renderer is only supported on Windows")
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        self._configure_layered_signatures()
        self._dib_w = 0
        self._dib_h = 0
        self._dib_cap_w = 0
        self._dib_cap_h = 0
        self._dib_stride = 0
        self._mem_dc: Any = None
        self._hbmp: Any = None
        self._old_bmp: Any = None
        self._bits_ptr = ctypes.c_void_p(0)
        self.last_present_ok: bool = False

    def _configure_layered_signatures(self) -> None:
        u32 = self.user32
        g32 = self.gdi32
        u32.GetDC.argtypes = [wintypes.HWND]
        u32.GetDC.restype = wintypes.HDC
        u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u32.ReleaseDC.restype = ctypes.c_int
        u32.UpdateLayeredWindow.argtypes = [
            wintypes.HWND,
            wintypes.HDC,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.HDC,
            ctypes.c_void_p,
            wintypes.COLORREF,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        u32.UpdateLayeredWindow.restype = wintypes.BOOL

        g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g32.CreateCompatibleDC.restype = wintypes.HDC
        g32.DeleteDC.argtypes = [wintypes.HDC]
        g32.DeleteDC.restype = wintypes.BOOL
        g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g32.SelectObject.restype = wintypes.HGDIOBJ
        g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g32.DeleteObject.restype = wintypes.BOOL
        g32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.c_void_p,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        g32.CreateDIBSection.restype = wintypes.HBITMAP

    def _ensure_dib(self, width: int, height: int) -> None:
        w = max(1, int(width))
        h = max(1, int(height))
        if self._mem_dc and self._bits_ptr and w <= self._dib_cap_w and h <= self._dib_cap_h:
            self._dib_w = w
            self._dib_h = h
            return

        cap_w = max(self._dib_cap_w, w)
        cap_h = max(self._dib_cap_h, h)
        self._release_dib()

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        screen_dc = self.user32.GetDC(None)
        if not screen_dc:
            raise OSError("GetDC(None) failed for HUD DIB creation")
        try:
            mem_dc = self.gdi32.CreateCompatibleDC(screen_dc)
            if not mem_dc:
                raise OSError("CreateCompatibleDC failed for HUD DIB")
            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth = cap_w
            bmi.biHeight = -cap_h  # top-down 32-bit DIB
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0  # BI_RGB
            bits = ctypes.c_void_p(0)
            hbmp = self.gdi32.CreateDIBSection(
                screen_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0
            )
            if not hbmp or not bits.value:
                self.gdi32.DeleteDC(mem_dc)
                raise OSError("CreateDIBSection failed for HUD DIB")
            old_bmp = self.gdi32.SelectObject(mem_dc, hbmp)
            if not old_bmp:
                self.gdi32.DeleteObject(hbmp)
                self.gdi32.DeleteDC(mem_dc)
                raise OSError("SelectObject failed for HUD DIB")
            self._mem_dc = mem_dc
            self._hbmp = hbmp
            self._bits_ptr = bits
            self._old_bmp = old_bmp
            self._dib_w = w
            self._dib_h = h
            self._dib_cap_w = cap_w
            self._dib_cap_h = cap_h
            self._dib_stride = cap_w * 4
        finally:
            self.user32.ReleaseDC(None, screen_dc)

    def _blit_bgra_to_dib(self, premul_bgra: bytes, width: int, height: int) -> None:
        """Copy tightly-packed ``width*height*4`` BGRA bytes honoring actual DIB row stride."""
        if not self._bits_ptr or not self._bits_ptr.value:
            raise RuntimeError("HUD DIB bits pointer is null")
        src_stride = width * 4
        expected_len = src_stride * height
        if len(premul_bgra) != expected_len:
            raise ValueError(f"BGRA buffer length {len(premul_bgra)} != expected {expected_len}")
        dst_stride = self._dib_stride or src_stride
        if height > self._dib_cap_h or src_stride > dst_stride:
            raise RuntimeError("HUD DIB capacity insufficient for blit")
        if dst_stride == src_stride:
            ctypes.memmove(self._bits_ptr, premul_bgra, expected_len)
            return
        base_addr = int(self._bits_ptr.value or 0)
        if not base_addr:
            raise RuntimeError("HUD DIB base address is null")
        mv = memoryview(premul_bgra)
        for row in range(height):
            s0 = row * src_stride
            s1 = s0 + src_stride
            ctypes.memmove(base_addr + row * dst_stride, mv[s0:s1].tobytes(), src_stride)

    def _release_dib(self) -> None:
        if self._mem_dc and self._old_bmp:
            self.gdi32.SelectObject(self._mem_dc, self._old_bmp)
            self._old_bmp = None
        if self._hbmp:
            self.gdi32.DeleteObject(self._hbmp)
            self._hbmp = None
        if self._mem_dc:
            self.gdi32.DeleteDC(self._mem_dc)
            self._mem_dc = None
        self._bits_ptr = ctypes.c_void_p(0)
        self._dib_w = 0
        self._dib_h = 0
        self._dib_cap_w = 0
        self._dib_cap_h = 0
        self._dib_stride = 0

    def render_image_to_hwnd(
        self,
        hwnd: int,
        geom: PillGeometry,
        rgba_image: Any,
        *,
        master_alpha: int = 255,
    ) -> bytes:
        """Upload a pre-rendered RGBA PIL image via reusable DIB + ``UpdateLayeredWindow``."""
        w = max(1, int(geom.width))
        h = max(1, int(geom.height))
        if rgba_image.size != (w, h):
            w, h = rgba_image.size
        self._ensure_dib(w, h)
        premul_bgra = rgba_image.convert("RGBa").tobytes("raw", "BGRa")
        self._blit_bgra_to_dib(premul_bgra, w, h)

        class POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

        class SIZE(ctypes.Structure):
            _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

        class BLENDFUNCTION(ctypes.Structure):
            _fields_ = [
                ("BlendOp", ctypes.c_ubyte),
                ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte),
                ("AlphaFormat", ctypes.c_ubyte),
            ]

        pt_dst = POINT(geom.x, geom.y)
        sz = SIZE(w, h)
        pt_src = POINT(0, 0)
        blend = BLENDFUNCTION(0, 0, max(0, min(255, int(master_alpha))), 1)
        screen_dc = self.user32.GetDC(None)
        if not screen_dc:
            self.last_present_ok = False
            return premul_bgra
        try:
            ok = bool(self.user32.UpdateLayeredWindow(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                self._mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                2,  # ULW_ALPHA
            ))
            self.last_present_ok = ok
            if not ok:
                _log_hud_diag("ulw_failed", kind="image", err=ctypes.get_last_error(), w=w, h=h)
        finally:
            self.user32.ReleaseDC(None, screen_dc)
        return premul_bgra

    def paint_to_dib(self, model: HudRenderModel, width: int, height: int, *, morphing: bool = False) -> None:
        raise NotImplementedError

    def render_to_hwnd(
        self,
        hwnd: int,
        geom: PillGeometry,
        model: HudRenderModel,
        *,
        apply_master_alpha: bool = True,
        morphing: bool = False,
    ) -> None:
        self.paint_to_dib(model, geom.width, geom.height, morphing=morphing)

        class POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

        class SIZE(ctypes.Structure):
            _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

        class BLENDFUNCTION(ctypes.Structure):
            _fields_ = [
                ("BlendOp", ctypes.c_ubyte),
                ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte),
                ("AlphaFormat", ctypes.c_ubyte),
            ]

        pt_dst = POINT(geom.x, geom.y)
        sz = SIZE(geom.width, geom.height)
        pt_src = POINT(0, 0)
        master_alpha = max(0, min(255, int(round(model.opacity * 255)))) if apply_master_alpha else 255
        blend = BLENDFUNCTION(0, 0, master_alpha, 1)  # AC_SRC_OVER, AC_SRC_ALPHA
        ULW_ALPHA = 2

        screen_dc = self.user32.GetDC(None)
        if not screen_dc:
            self.last_present_ok = False
            return
        try:
            ok = bool(self.user32.UpdateLayeredWindow(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                self._mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            ))
            self.last_present_ok = ok
            if not ok:
                _log_hud_diag("ulw_failed", kind="compact", err=ctypes.get_last_error(), w=geom.width, h=geom.height)
        finally:
            self.user32.ReleaseDC(None, screen_dc)

    def close(self) -> None:
        self._release_dib()


class _PillowRenderer(_DibLayeredBase):
    """2x supersampled cached-shell + 60 FPS Plasma Thread + Feathered Marquee Pillow renderer."""

    _MAX_SHELL_CACHE = 16
    _MAX_SLICE_CACHE = 8
    _MAX_TEXT_CACHE = 24
    _MAX_MASK_CACHE = 32

    def __init__(self) -> None:
        if not _PILLOW_AVAILABLE:
            raise RuntimeError("Pillow is not installed")
        super().__init__()
        self._last_bgra: bytes = b""
        self._shell_cache: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._slice_cache: OrderedDict[tuple[Any, ...], tuple[Any, Any, Any, int, int]] = OrderedDict()
        self._badge_cache: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._text_cache: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._feather_mask_cache: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._last_width: int = 0
        self._last_render_ts: float = 0.0

    @staticmethod
    def _lru_get(cache: OrderedDict, key: tuple[Any, ...]) -> Any:
        val = cache.get(key)
        if val is not None:
            cache.move_to_end(key)
        return val

    @staticmethod
    def _lru_put(cache: OrderedDict, key: tuple[Any, ...], value: Any, max_entries: int) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_entries:
            cache.popitem(last=False)

    def _get_static_shell(
        self,
        width: int,
        height: int,
        model: HudRenderModel,
        dpi_key: int,
        scale: float,
        *,
        include_primary: bool = True,
    ) -> Any:
        eff_dict_mode = _effective_dictation_mode(model)
        primary_key = model.primary_text if include_primary else ""
        key = (
            int(width),
            int(height),
            model.state,
            eff_dict_mode,
            primary_key,
            model.secondary_text,
            model.accent_hex,
            bool(model.hot_mic),
            bool(model.listen_locked),
            dpi_key,
        )
        cached = self._lru_get(self._shell_cache, key)
        if cached is not None:
            return cached
        shell = _render_static_shell_image(
            width,
            height,
            model.state,
            primary_key,
            model.secondary_text,
            model.accent_hex,
            dpi_scale=scale,
            dictation_mode=eff_dict_mode,
            hot_mic=model.hot_mic,
            listen_locked=model.listen_locked,
        )
        self._lru_put(self._shell_cache, key, shell, self._MAX_SHELL_CACHE)
        return shell

    def _get_shell_slices(self, height: int, accent_hex: str, dpi_key: int, scale: float) -> tuple[Any, Any, Any, int, int]:
        key = (int(height), accent_hex, dpi_key)
        cached = self._lru_get(self._slice_cache, key)
        if cached is not None:
            return cached
        canon_w = max(180, int(round((180.0 + 2.0 * SHADOW_PAD_X) * scale)))
        base = _render_static_shell_image(
            canon_w,
            height,
            "listening",
            "",
            "",
            accent_hex,
            dpi_scale=scale,
        )
        left_w = min(canon_w // 2, int(round((SHADOW_PAD_X + 74.0) * scale)))
        right_w = min(canon_w // 3, int(round((SHADOW_PAD_X + 24.0) * scale)))
        center_span = max(8, canon_w - left_w - right_w)
        left_slice = base.crop((0, 0, left_w, height))
        center_slice = base.crop((left_w, 0, left_w + min(16, center_span), height))
        right_slice = base.crop((canon_w - right_w, 0, canon_w, height))
        bundle = (left_slice, center_slice, right_slice, left_w, right_w)
        self._lru_put(self._slice_cache, key, bundle, self._MAX_SLICE_CACHE)
        return bundle

    def _get_badge_chip(self, secondary_text: str, accent_hex: str, dpi_key: int, scale: float) -> Any:
        key = (secondary_text, accent_hex, dpi_key)
        cached = self._lru_get(self._badge_cache, key)
        if cached is not None:
            return cached
        chip = _render_badge_chip(secondary_text, accent_hex, scale)
        self._lru_put(self._badge_cache, key, chip, self._MAX_SHELL_CACHE)
        return chip

    def _get_text_strip(
        self,
        primary_text: str,
        font_size_px: float,
        dpi_key: int,
        scale: float,
        pill_h: int,
    ) -> Any:
        key = (primary_text, round(float(font_size_px), 2), dpi_key, int(pill_h))
        cached = self._lru_get(self._text_cache, key)
        if cached is not None:
            return cached
        strip = _render_text_strip(primary_text, scale, pill_h, font_size_px=font_size_px)
        self._lru_put(self._text_cache, key, strip, self._MAX_TEXT_CACHE)
        return strip

    def _get_feather_mask(
        self,
        width: int,
        height: int,
        feather_px: int,
        fade_left: bool,
        fade_right: bool,
    ) -> Any:
        key = (int(width), int(height), int(feather_px), bool(fade_left), bool(fade_right))
        cached = self._lru_get(self._feather_mask_cache, key)
        if cached is not None:
            return cached
        mask = _build_feather_mask(width, height, feather_px, fade_left, fade_right)
        self._lru_put(self._feather_mask_cache, key, mask, self._MAX_MASK_CACHE)
        return mask

    def _compose_morph_shell(
        self,
        width: int,
        height: int,
        model: HudRenderModel,
        dpi_key: int,
        scale: float,
        overflow_px: float = 0.0,
        scroll_x: Optional[float] = None,
    ) -> Any:
        left_slice, center_slice, right_slice, left_w, right_w = self._get_shell_slices(
            height, model.accent_hex, dpi_key, scale
        )
        if _is_dictation_model(model) or width <= left_w + right_w + 2:
            eff_dict_mode = _effective_dictation_mode(model)
            return _render_static_shell_image(
                width,
                height,
                model.state,
                "" if overflow_px > 2.0 else model.primary_text,
                model.secondary_text,
                model.accent_hex,
                dpi_scale=scale,
                dictation_mode=eff_dict_mode,
                hot_mic=model.hot_mic,
                listen_locked=model.listen_locked,
            )

        frame = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        frame.paste(left_slice, (0, 0))
        frame.paste(right_slice, (width - right_w, 0))
        center_w = width - left_w - right_w
        if center_w > 0:
            nearest = getattr(Image, "Resampling", Image).NEAREST
            stretched = center_slice.resize((center_w, height), resample=nearest)
            frame.paste(stretched, (left_w, 0))

        px, py, pw, ph, _ = _pill_box_for_canvas(width, height, dpi_scale=scale)
        py_int = int(round(py))
        ph_int = max(16, int(round(ph)))
        has_plasma = model.state != "idle" or model.show_bars or model.show_pulse_dot
        cursor_x = int(round(px + ((14.0 + PLASMA_WIDTH_PX + 10.0) * scale if has_plasma else 18.0 * scale)))

        if model.secondary_text:
            chip = self._get_badge_chip(model.secondary_text, model.accent_hex, dpi_key, scale)
            bx = int(round(px + pw - 11.0 * scale)) - chip.width
            by = py_int + (ph_int - chip.height) // 2
            if bx > cursor_x + 8:
                frame.alpha_composite(chip, dest=(bx, by))
            left_edge = bx
            if _has_separate_hot_mic_chip(model.hot_mic, model.secondary_text, model.state, False):
                hot_chip = self._get_badge_chip("HOT MIC", "#38BDF8", dpi_key, scale)
                hx = bx - int(round(5.0 * scale)) - hot_chip.width
                hy = py_int + (ph_int - hot_chip.height) // 2
                if hx > cursor_x + 8:
                    frame.alpha_composite(hot_chip, dest=(hx, hy))
                    left_edge = hx
            text_right = left_edge - int(round(10.0 * scale))
        else:
            text_right = int(round(px + pw - 17.0 * scale))

        avail_w = max(0, text_right - cursor_x)
        if model.listen_locked and avail_w >= int(round(20.0 * scale)):
            from PIL import ImageDraw as _IDraw

            _draw_dictation_glyph_pil(
                _IDraw.Draw(frame, "RGBA"),
                cursor_x + 7.5 * scale,
                py_int + ph_int * 0.5,
                scale,
                "locked",
            )
            cursor_x += int(round(19.0 * scale))
            avail_w = max(0, text_right - cursor_x)
        if model.primary_text and avail_w >= 8:
            strip = self._get_text_strip(model.primary_text, PRIMARY_FONT_SIZE_PX, dpi_key, scale, ph_int)
            eff_scroll_x = model.scroll_x if scroll_x is None else scroll_x
            _composite_marquee_strip(
                frame,
                strip,
                cursor_x,
                py_int,
                avail_w,
                eff_scroll_x,
                overflow_px,
                scale,
                self._get_feather_mask,
            )

        return frame

    def paint_to_dib(self, model: HudRenderModel, width: int, height: int, *, morphing: bool = False) -> bytes:
        w = max(32, int(width))
        h = max(24, int(height))
        self._ensure_dib(w, h)

        if _use_compact_bottom_style(model):
            # Render ultra-minimal compact_bottom purely on demand -> zero extra persistent caches.
            frame = _render_compact_bottom_image(
                HudRenderModel(**{**model.__dict__, "opacity": 1.0}) if model.opacity < 0.999 else model,
                w,
                h,
            )
            premul_bgra = frame.convert("RGBa").tobytes("raw", "BGRa")
            self._blit_bgra_to_dib(premul_bgra, w, h)
            self._last_bgra = premul_bgra
            return premul_bgra

        now_perf = time.perf_counter()
        auto_morph = (
            self._last_width != 0
            and self._last_width != w
            and (now_perf - self._last_render_ts) < 0.25
        )
        is_morphing = morphing or auto_morph
        self._last_width = w
        self._last_render_ts = now_perf

        _, _, pw, _, scale = _pill_box_for_canvas(w, h)
        dpi_key = int(round(scale * 100))
        is_dictation = _is_dictation_model(model)
        scroll_allowed = (model.state in ("listening", "speaking", "error")) and not is_dictation
        _, _, computed_overflow = compute_marquee_metrics(model, pw, dpi_scale=scale)
        overflow_px = max(computed_overflow, float(model.marquee_overflow_px)) if scroll_allowed else 0.0
        use_marquee = scroll_allowed and (overflow_px > 2.0 or model.scroll_x > 0.0)
        if (
            model.state == "listening"
            and not is_dictation
            and overflow_px > 2.0
            and model.marquee_overflow_px <= 0.0
            and model.scroll_x == 0.0
        ):
            effective_scroll_x = overflow_px
        else:
            effective_scroll_x = max(0.0, min(overflow_px, float(model.scroll_x)))

        if is_morphing and not is_dictation:
            frame = self._compose_morph_shell(
                w, h, model, dpi_key, scale, overflow_px=overflow_px, scroll_x=effective_scroll_x
            )
        elif use_marquee:
            frame = self._get_static_shell(
                w, h, model, dpi_key, scale, include_primary=False
            ).copy()
            if model.primary_text:
                cursor_x, py_int, vp_w, ph_int = _text_viewport_bounds(w, h, model, scale)
                strip = self._get_text_strip(model.primary_text, PRIMARY_FONT_SIZE_PX, dpi_key, scale, ph_int)
                _composite_marquee_strip(
                    frame,
                    strip,
                    cursor_x,
                    py_int,
                    vp_w,
                    effective_scroll_x,
                    overflow_px,
                    scale,
                    self._get_feather_mask,
                )
        else:
            frame = self._get_static_shell(w, h, model, dpi_key, scale, include_primary=True).copy()

        if is_dictation or model.state != "idle" or model.show_bars or model.show_pulse_dot:
            patch_x, patch_y, patch_w, patch_h, _ = _plasma_patch_box(
                w, h, dpi_scale=scale, is_dictation=is_dictation
            )
            patch = render_plasma_patch(model, patch_w, patch_h, scale=scale)
            frame.alpha_composite(patch, dest=(patch_x, patch_y))

        premul_bgra = frame.convert("RGBa").tobytes("raw", "BGRa")
        self._blit_bgra_to_dib(premul_bgra, w, h)
        self._last_bgra = premul_bgra
        return premul_bgra


class _GdiPlusRenderer(_DibLayeredBase):
    """Fallback Win32 ``gdiplus.dll`` + ``UpdateLayeredWindow`` renderer using SF Pro."""

    def __init__(self) -> None:
        super().__init__()
        self.gdiplus = ctypes.windll.gdiplus
        self.kernel32 = ctypes.windll.kernel32
        self._configure_gdiplus_signatures()

        class GdiplusStartupInput(ctypes.Structure):
            _fields_ = [
                ("GdiplusVersion", wintypes.UINT),
                ("DebugEventCallback", ctypes.c_void_p),
                ("SuppressBackgroundThread", wintypes.BOOL),
                ("SuppressExternalCodecs", wintypes.BOOL),
            ]

        self._token = ctypes.c_void_p(0)
        startup_in = GdiplusStartupInput(1, None, False, False)
        status = self.gdiplus.GdiplusStartup(ctypes.byref(self._token), ctypes.byref(startup_in), None)
        if status != 0:
            raise OSError(f"GdiplusStartup failed with status {status}")

        self._font_family = ctypes.c_void_p(0)
        for family_name in (
            "SF Pro Semibold",
            "SF Pro Display",
            "SF Pro Text",
            "SF Pro",
            "Segoe UI Variable Text",
            "Segoe UI",
        ):
            if self.gdiplus.GdipCreateFontFamilyFromName(family_name, None, ctypes.byref(self._font_family)) == 0:
                break
        else:
            self.gdiplus.GdipGetGenericFontFamilySansSerif(ctypes.byref(self._font_family))

        self._str_fmt_left = ctypes.c_void_p(0)
        self.gdiplus.GdipCreateStringFormat(0, 0, ctypes.byref(self._str_fmt_left))
        self.gdiplus.GdipSetStringFormatFlags(self._str_fmt_left, 0x1000)
        self.gdiplus.GdipSetStringFormatTrimming(self._str_fmt_left, 3)
        self.gdiplus.GdipSetStringFormatLineAlign(self._str_fmt_left, 1)

        self._str_fmt_left_nowrap = ctypes.c_void_p(0)
        self.gdiplus.GdipCreateStringFormat(0, 0, ctypes.byref(self._str_fmt_left_nowrap))
        self.gdiplus.GdipSetStringFormatFlags(self._str_fmt_left_nowrap, 0x1000)
        self.gdiplus.GdipSetStringFormatTrimming(self._str_fmt_left_nowrap, 0)
        self.gdiplus.GdipSetStringFormatLineAlign(self._str_fmt_left_nowrap, 1)

        self._str_fmt_center = ctypes.c_void_p(0)
        self.gdiplus.GdipCreateStringFormat(0, 0, ctypes.byref(self._str_fmt_center))
        self.gdiplus.GdipSetStringFormatFlags(self._str_fmt_center, 0x1000)
        self.gdiplus.GdipSetStringFormatAlign(self._str_fmt_center, 1)
        self.gdiplus.GdipSetStringFormatLineAlign(self._str_fmt_center, 1)

    def _configure_gdiplus_signatures(self) -> None:
        gp = self.gdiplus

        c_float = ctypes.c_float
        c_void_p = ctypes.c_void_p
        gp.GdiplusStartup.argtypes = [ctypes.POINTER(c_void_p), c_void_p, c_void_p]
        gp.GdiplusStartup.restype = ctypes.c_int
        gp.GdiplusShutdown.argtypes = [c_void_p]
        gp.GdiplusShutdown.restype = None

        gp.GdipCreateFromHDC.argtypes = [wintypes.HDC, ctypes.POINTER(c_void_p)]
        gp.GdipDeleteGraphics.argtypes = [c_void_p]
        gp.GdipSetSmoothingMode.argtypes = [c_void_p, ctypes.c_int]
        gp.GdipSetTextRenderingHint.argtypes = [c_void_p, ctypes.c_int]
        gp.GdipGraphicsClear.argtypes = [c_void_p, wintypes.DWORD]

        gp.GdipCreatePath.argtypes = [ctypes.c_int, ctypes.POINTER(c_void_p)]
        gp.GdipDeletePath.argtypes = [c_void_p]
        gp.GdipAddPathArc.argtypes = [c_void_p, c_float, c_float, c_float, c_float, c_float, c_float]
        gp.GdipAddPathLine.argtypes = [c_void_p, c_float, c_float, c_float, c_float]
        gp.GdipStartPathFigure.argtypes = [c_void_p]
        gp.GdipClosePathFigure.argtypes = [c_void_p]

        gp.GdipCreateSolidFill.argtypes = [wintypes.DWORD, ctypes.POINTER(c_void_p)]
        gp.GdipDeleteBrush.argtypes = [c_void_p]
        gp.GdipFillPath.argtypes = [c_void_p, c_void_p, c_void_p]
        gp.GdipFillEllipse.argtypes = [c_void_p, c_void_p, c_float, c_float, c_float, c_float]
        gp.GdipFillRectangle.argtypes = [c_void_p, c_void_p, c_float, c_float, c_float, c_float]

        gp.GdipCreatePen1.argtypes = [wintypes.DWORD, c_float, ctypes.c_int, ctypes.POINTER(c_void_p)]
        gp.GdipDeletePen.argtypes = [c_void_p]
        gp.GdipSetPenLineJoin.argtypes = [c_void_p, ctypes.c_int]
        gp.GdipSetPenStartCap.argtypes = [c_void_p, ctypes.c_int]
        gp.GdipSetPenEndCap.argtypes = [c_void_p, ctypes.c_int]
        gp.GdipDrawPath.argtypes = [c_void_p, c_void_p, c_void_p]

        gp.GdipCreateFontFamilyFromName.argtypes = [wintypes.LPCWSTR, c_void_p, ctypes.POINTER(c_void_p)]
        gp.GdipGetGenericFontFamilySansSerif.argtypes = [ctypes.POINTER(c_void_p)]
        gp.GdipDeleteFontFamily.argtypes = [c_void_p]
        gp.GdipCreateFont.argtypes = [c_void_p, c_float, ctypes.c_int, ctypes.c_int, ctypes.POINTER(c_void_p)]
        gp.GdipDeleteFont.argtypes = [c_void_p]

        gp.GdipCreateStringFormat.argtypes = [ctypes.c_int, ctypes.c_ushort, ctypes.POINTER(c_void_p)]
        gp.GdipDeleteStringFormat.argtypes = [c_void_p]
        gp.GdipSetStringFormatFlags.argtypes = [c_void_p, ctypes.c_int]
        gp.GdipSetStringFormatTrimming.argtypes = [c_void_p, ctypes.c_int]
        gp.GdipSetStringFormatAlign.argtypes = [c_void_p, ctypes.c_int]
        gp.GdipSetStringFormatLineAlign.argtypes = [c_void_p, ctypes.c_int]
        gp.GdipDrawString.argtypes = [c_void_p, wintypes.LPCWSTR, ctypes.c_int, c_void_p, c_void_p, c_void_p, c_void_p]
        gp.GdipSetClipRect.argtypes = [c_void_p, c_float, c_float, c_float, c_float, ctypes.c_int]
        gp.GdipResetClip.argtypes = [c_void_p]

    def _create_round_rect_path(self, x: float, y: float, w: float, h: float, r: float) -> ctypes.c_void_p:
        path = ctypes.c_void_p(0)
        self.gdiplus.GdipCreatePath(0, ctypes.byref(path))
        d = max(2.0, min(r * 2.0, w, h))
        self.gdiplus.GdipAddPathArc(path, x, y, d, d, 180.0, 90.0)
        self.gdiplus.GdipAddPathArc(path, x + w - d, y, d, d, 270.0, 90.0)
        self.gdiplus.GdipAddPathArc(path, x + w - d, y + h - d, d, d, 0.0, 90.0)
        self.gdiplus.GdipAddPathArc(path, x, y + h - d, d, d, 90.0, 90.0)
        self.gdiplus.GdipClosePathFigure(path)
        return path

    def _draw_plasma_gdip(
        self,
        graphics: ctypes.c_void_p,
        model: HudRenderModel,
        left_x: float,
        cy: float,
        w: float,
        h: float,
        scale: float,
    ) -> None:
        gp = self.gdiplus
        ar, ag, ab = hex_to_rgb(model.accent_hex)
        hot_r = int(round(ar + (255 - ar) * 0.6))
        hot_g = int(round(ag + (255 - ag) * 0.6))
        hot_b = int(round(ab + (255 - ab) * 0.6))
        is_dictation = _is_dictation_model(model)
        kick = 0.0 if _effective_dictation_mode(model) in _DICTATION_SILENT_MODES else max(0.0, min(1.0, float(model.kick)))
        strands, spark = _compute_plasma_strands(model, left_x, cy, w, h, num_pts=34)

        def _stroke_path(pts: list[tuple[float, float]], argb_val: int, width_px: float) -> None:
            path = ctypes.c_void_p(0)
            gp.GdipCreatePath(0, ctypes.byref(path))
            gp.GdipStartPathFigure(path)
            for idx in range(len(pts) - 1):
                x0, y0 = pts[idx]
                x1, y1 = pts[idx + 1]
                gp.GdipAddPathLine(path, x0, y0, x1, y1)
            pen = ctypes.c_void_p(0)
            gp.GdipCreatePen1(argb_val, width_px, 2, ctypes.byref(pen))
            gp.GdipSetPenLineJoin(pen, 2)   # LineJoinRound
            gp.GdipSetPenStartCap(pen, 2)   # LineCapRound
            gp.GdipSetPenEndCap(pen, 2)     # LineCapRound
            gp.GdipDrawPath(graphics, pen, path)
            gp.GdipDeletePen(pen)
            gp.GdipDeletePath(path)

        for strand in (0, 1):
            pts = strands[strand]
            glow_a = (28 if strand == 0 else 20) if is_dictation else (56 if strand == 0 else 41)
            body_a = 242 if strand == 0 else 158
            _stroke_path(pts, _argb(glow_a, ar, ag, ab), 4.2 * scale)
            _stroke_path(pts, _argb(body_a, ar, ag, ab), (1.6 if strand == 0 else 1.1) * scale)
            if strand == 0 and not is_dictation:
                hot_a = int(round((0.40 + 0.40 * kick) * 255))
                _stroke_path(pts, _argb(hot_a, hot_r, hot_g, hot_b), 0.7 * scale)

        if spark is not None:
            sx, sy, sa = spark
            hr = 5.5 * scale
            dr = 2.2 * scale
            hb = ctypes.c_void_p(0)
            gp.GdipCreateSolidFill(_argb(int(round(0.28 * sa * 255)), ar, ag, ab), ctypes.byref(hb))
            gp.GdipFillEllipse(graphics, hb, sx - hr, sy - hr, hr * 2.0, hr * 2.0)
            gp.GdipDeleteBrush(hb)
            db = ctypes.c_void_p(0)
            gp.GdipCreateSolidFill(_argb(int(round(0.85 * sa * 255)), hot_r, hot_g, hot_b), ctypes.byref(db))
            gp.GdipFillEllipse(graphics, db, sx - dr, sy - dr, dr * 2.0, dr * 2.0)
            gp.GdipDeleteBrush(db)

    def _draw_dictation_glyph_gdip(
        self,
        graphics: ctypes.c_void_p,
        cx: float,
        cy: float,
        scale: float,
        mode: str,
    ) -> None:
        gp = self.gdiplus
        fg_brush = ctypes.c_void_p(0)
        gp.GdipCreateSolidFill(_argb(240, 255, 255, 255), ctypes.byref(fg_brush))
        pen = ctypes.c_void_p(0)
        gp.GdipCreatePen1(_argb(240, 255, 255, 255), 1.6 * scale, 2, ctypes.byref(pen))
        gp.GdipSetPenLineJoin(pen, 2)
        gp.GdipSetPenStartCap(pen, 2)
        gp.GdipSetPenEndCap(pen, 2)
        try:
            if mode == "locked":
                shackle_r = 3.2 * scale
                shackle_top_cy = cy - 3.4 * scale
                shackle_path = ctypes.c_void_p(0)
                gp.GdipCreatePath(0, ctypes.byref(shackle_path))
                gp.GdipStartPathFigure(shackle_path)
                gp.GdipAddPathLine(shackle_path, cx - shackle_r, cy - 0.8 * scale, cx - shackle_r, shackle_top_cy)
                gp.GdipAddPathArc(
                    shackle_path,
                    cx - shackle_r,
                    shackle_top_cy - shackle_r,
                    shackle_r * 2.0,
                    shackle_r * 2.0,
                    180.0,
                    180.0,
                )
                gp.GdipAddPathLine(shackle_path, cx + shackle_r, shackle_top_cy, cx + shackle_r, cy - 0.8 * scale)
                gp.GdipDrawPath(graphics, pen, shackle_path)
                gp.GdipDeletePath(shackle_path)

                body_path = self._create_round_rect_path(
                    cx - 5.0 * scale,
                    cy - 1.2 * scale,
                    10.0 * scale,
                    7.8 * scale,
                    1.9 * scale,
                )
                gp.GdipFillPath(graphics, fg_brush, body_path)
                gp.GdipDeletePath(body_path)

                kh_brush = ctypes.c_void_p(0)
                gp.GdipCreateSolidFill(_argb(235, 0, 0, 0), ctypes.byref(kh_brush))
                kh_r = 1.15 * scale
                kh_cy = cy + 1.4 * scale
                gp.GdipFillEllipse(graphics, kh_brush, cx - kh_r, kh_cy - kh_r, kh_r * 2.0, kh_r * 2.0)
                gp.GdipFillRectangle(
                    graphics,
                    kh_brush,
                    cx - 0.65 * scale,
                    kh_cy + 0.3 * scale,
                    1.3 * scale,
                    2.6 * scale,
                )
                gp.GdipDeleteBrush(kh_brush)
            else:
                cap_path = self._create_round_rect_path(
                    cx - 2.8 * scale,
                    cy - 7.0 * scale,
                    5.6 * scale,
                    8.2 * scale,
                    2.8 * scale,
                )
                gp.GdipFillPath(graphics, fg_brush, cap_path)
                gp.GdipDeletePath(cap_path)

                cradle_path = ctypes.c_void_p(0)
                gp.GdipCreatePath(0, ctypes.byref(cradle_path))
                gp.GdipStartPathFigure(cradle_path)
                gp.GdipAddPathArc(
                    cradle_path,
                    cx - 5.0 * scale,
                    (cy - 1.2 * scale) - 4.8 * scale,
                    10.0 * scale,
                    9.6 * scale,
                    0.0,
                    180.0,
                )
                gp.GdipDrawPath(graphics, pen, cradle_path)
                gp.GdipDeletePath(cradle_path)

                stem_path = ctypes.c_void_p(0)
                gp.GdipCreatePath(0, ctypes.byref(stem_path))
                gp.GdipStartPathFigure(stem_path)
                gp.GdipAddPathLine(stem_path, cx, cy + 3.6 * scale, cx, cy + 6.5 * scale)
                gp.GdipStartPathFigure(stem_path)
                gp.GdipAddPathLine(stem_path, cx - 3.0 * scale, cy + 6.5 * scale, cx + 3.0 * scale, cy + 6.5 * scale)
                gp.GdipDrawPath(graphics, pen, stem_path)
                gp.GdipDeletePath(stem_path)
        finally:
            gp.GdipDeletePen(pen)
            gp.GdipDeleteBrush(fg_brush)

    def _paint_compact_bottom_gdip(
        self,
        graphics: ctypes.c_void_p,
        model: HudRenderModel,
        width: int,
        height: int,
    ) -> None:
        """Render minimal bottom dictation pill via GDI+ (92px plasma; 108/116/138px ack morph)."""
        gp = self.gdiplus
        scale = max(0.75, min(2.5, float(height) / float(COMPACT_BOTTOM_CANVAS_H_PX)))
        pill_x = SHADOW_PAD_X * scale
        pill_y = SHADOW_PAD_TOP * scale
        pill_w = max(24.0, float(width) - pill_x * 2.0)
        pill_h = max(16.0, float(height) - pill_y - SHADOW_PAD_BOTTOM * scale)
        radius = min(pill_h * 0.5, COMPACT_BOTTOM_PILL_RADIUS_PX * scale)
        cx = pill_x + pill_w * 0.5
        cy = pill_y + pill_h * 0.5

        ack_spec = _minimal_bottom_ack_spec(model)
        if ack_spec is not None:
            raw_mix = float(getattr(model, "ack_mix", 0.0) or 0.0)
            raw_contract = float(getattr(model, "ack_contract", 0.0) or 0.0)
            st = float(getattr(model, "settle_t", -1.0))
            if raw_mix > 0.001 or raw_contract > 0.001:
                ack_mix = max(0.0, min(1.0, raw_mix))
            elif st >= 0.0:
                ack_mix = _smoothstep(max(0.0, min(1.0, st)))
            else:
                ack_mix = 1.0
        else:
            ack_mix = 0.0
        plasma_mix = max(0.0, min(1.0, 1.0 - ack_mix))

        ar, ag, ab = hex_to_rgb(DICTATION_ACCENT_HEX)
        hot_r = int(round(ar + (255 - ar) * 0.62))
        hot_g = int(round(ag + (255 - ag) * 0.62))
        hot_b = int(round(ab + (255 - ab) * 0.62))

        # 1. Soft multi-ring drop shadow matching top pill
        for expand, alpha in ((4.5, 16), (2.8, 30), (1.3, 46)):
            sp = self._create_round_rect_path(
                pill_x - expand,
                pill_y + 2.0 * scale - expand * 0.5,
                pill_w + expand * 2.0,
                pill_h + expand * 2.0,
                radius + expand,
            )
            sb = ctypes.c_void_p(0)
            gp.GdipCreateSolidFill(_argb(alpha, 0, 0, 0), ctypes.byref(sb))
            gp.GdipFillPath(graphics, sb, sp)
            gp.GdipDeleteBrush(sb)
            gp.GdipDeletePath(sp)

        # 2. Pure jet-black body (#000000 @ 245) + plasma / ack crossfade + 1px frosted rim
        pill_path = self._create_round_rect_path(pill_x, pill_y, pill_w, pill_h, radius)
        try:
            bg_brush = ctypes.c_void_p(0)
            gp.GdipCreateSolidFill(_argb(245, 0, 0, 0), ctypes.byref(bg_brush))
            gp.GdipFillPath(graphics, bg_brush, pill_path)
            gp.GdipDeleteBrush(bg_brush)

            gp.GdipSetClipRect(graphics, pill_x, pill_y, pill_w, pill_h, 0)
            try:
                def _stroke_pts(pts: list[tuple[float, float]], argb_val: int, w_px: float) -> None:
                    spath = ctypes.c_void_p(0)
                    gp.GdipCreatePath(0, ctypes.byref(spath))
                    gp.GdipStartPathFigure(spath)
                    for idx in range(len(pts) - 1):
                        x0, y0 = pts[idx]
                        x1, y1 = pts[idx + 1]
                        gp.GdipAddPathLine(spath, x0, y0, x1, y1)
                    pen = ctypes.c_void_p(0)
                    gp.GdipCreatePen1(argb_val, w_px, 2, ctypes.byref(pen))
                    gp.GdipSetPenLineJoin(pen, 2)
                    gp.GdipSetPenStartCap(pen, 2)
                    gp.GdipSetPenEndCap(pen, 2)
                    gp.GdipDrawPath(graphics, pen, spath)
                    gp.GdipDeletePen(pen)
                    gp.GdipDeletePath(spath)

                if plasma_mix > 0.01:
                    plasma_w = min(pill_w - 12.0 * scale, COMPACT_BOTTOM_PLASMA_W_PX * scale)
                    plasma_w = max(24.0 * scale, plasma_w)
                    plasma_h = COMPACT_BOTTOM_PLASMA_H_PX * scale
                    plasma_left = cx - plasma_w * 0.5
                    strands, brightness, glow_scale = _compute_minimal_bottom_strands(
                        model, plasma_left, cy, plasma_w, plasma_h, scale=scale, num_pts=38
                    )
                    for rx, ry, base_a in ((36.0 * scale, 16.0 * scale, 36.0), (20.0 * scale, 9.0 * scale, 28.0)):
                        ga = max(0, min(255, int(round(base_a * glow_scale * 0.65 * plasma_mix))))
                        gb = ctypes.c_void_p(0)
                        gp.GdipCreateSolidFill(_argb(ga, ar, ag, ab), ctypes.byref(gb))
                        gp.GdipFillEllipse(graphics, gb, cx - rx, cy - ry, rx * 2.0, ry * 2.0)
                        gp.GdipDeleteBrush(gb)

                    b_scale = max(0.25, min(1.45, brightness)) * plasma_mix
                    for strand in (0, 1):
                        pts = strands[strand]
                        ga = max(0, min(255, int(round((38 if strand == 0 else 24) * b_scale))))
                        ba = max(0, min(255, int(round((242 if strand == 0 else 158) * b_scale))))
                        _stroke_pts(pts, _argb(ga, ar, ag, ab), 4.0 * scale)
                        _stroke_pts(pts, _argb(ba, ar, ag, ab), (1.65 if strand == 0 else 1.1) * scale)
                        if strand == 0:
                            ha = max(0, min(255, int(round(135 * b_scale))))
                            _stroke_pts(pts, _argb(ha, hot_r, hot_g, hot_b), 0.8 * scale)

                if ack_spec is not None and ack_mix > 0.01:
                    ack_kind, ack_label, _ack_w, _ack_hold, ack_hex = ack_spec
                    kr, kg, kb = hex_to_rgb(ack_hex)
                    ga = max(0, min(255, int(round(22.0 * ack_mix))))
                    gb = ctypes.c_void_p(0)
                    gp.GdipCreateSolidFill(_argb(ga, kr, kg, kb), ctypes.byref(gb))
                    gp.GdipFillEllipse(graphics, gb, cx - 32.0 * scale, cy - 12.0 * scale, 64.0 * scale, 24.0 * scale)
                    gp.GdipDeleteBrush(gb)

                    icon_sz = 12.0 * scale
                    gap_px = 6.0 * scale
                    txt_w = _measure_text_width(ack_label, "primary", COMPACT_BOTTOM_ACK_FONT_PX * scale)
                    group_w = icon_sz + gap_px + txt_w
                    gx0 = cx - group_w * 0.5
                    icx = gx0 + icon_sz * 0.5
                    hs = icon_sz * 0.5
                    alpha_i = max(0, min(255, int(round(255.0 * ack_mix))))
                    icon_argb = _argb(alpha_i, kr, kg, kb)
                    stroke_w = max(1.2, 1.65 * scale)
                    if ack_kind == "pasted":
                        _stroke_pts(
                            [(icx - hs * 0.72, cy + hs * 0.04), (icx - hs * 0.18, cy + hs * 0.58), (icx + hs * 0.76, cy - hs * 0.50)],
                            icon_argb,
                            stroke_w,
                        )
                    elif ack_kind == "copied":
                        _stroke_pts(
                            [
                                (icx - hs * 0.65, cy - hs * 0.55),
                                (icx + hs * 0.65, cy - hs * 0.55),
                                (icx + hs * 0.65, cy + hs * 0.78),
                                (icx - hs * 0.65, cy + hs * 0.78),
                                (icx - hs * 0.65, cy - hs * 0.55),
                            ],
                            icon_argb,
                            stroke_w,
                        )
                        _stroke_pts(
                            [(icx - hs * 0.30, cy - hs * 0.78), (icx + hs * 0.30, cy - hs * 0.78)],
                            icon_argb,
                            stroke_w,
                        )
                    elif ack_kind == "audio saved":
                        _stroke_pts([(icx, cy - hs * 0.75), (icx, cy + hs * 0.22)], icon_argb, stroke_w)
                        _stroke_pts([(icx - hs * 0.38, cy - hs * 0.12), (icx, cy + hs * 0.26), (icx + hs * 0.38, cy - hs * 0.12)], icon_argb, stroke_w)
                        _stroke_pts(
                            [(icx - hs * 0.72, cy + hs * 0.26), (icx - hs * 0.72, cy + hs * 0.70), (icx + hs * 0.72, cy + hs * 0.70), (icx + hs * 0.72, cy + hs * 0.26)],
                            icon_argb,
                            stroke_w,
                        )
                    else:
                        _stroke_pts(
                            [(icx, cy - hs * 0.76), (icx + hs * 0.78, cy + hs * 0.66), (icx - hs * 0.78, cy + hs * 0.66), (icx, cy - hs * 0.76)],
                            icon_argb,
                            stroke_w,
                        )
                        _stroke_pts([(icx, cy - hs * 0.24), (icx, cy + hs * 0.16)], icon_argb, stroke_w)

                    font = ctypes.c_void_p(0)
                    gp.GdipCreateFont(self._font_family, COMPACT_BOTTOM_ACK_FONT_PX * scale, 1, 2, ctypes.byref(font))
                    txt_brush = ctypes.c_void_p(0)
                    gp.GdipCreateSolidFill(_argb(alpha_i, 255, 255, 255), ctypes.byref(txt_brush))

                    class RECTF(ctypes.Structure):
                        _fields_ = [
                            ("x", ctypes.c_float),
                            ("y", ctypes.c_float),
                            ("w", ctypes.c_float),
                            ("h", ctypes.c_float),
                        ]

                    lbl_x = gx0 + icon_sz + gap_px
                    layout_rc = RECTF(lbl_x, pill_y, max(20.0, pill_x + pill_w - lbl_x), pill_h)
                    gp.GdipDrawString(
                        graphics,
                        ack_label,
                        -1,
                        font,
                        ctypes.byref(layout_rc),
                        self._str_fmt_left_nowrap,
                        txt_brush,
                    )
                    gp.GdipDeleteBrush(txt_brush)
                    gp.GdipDeleteFont(font)
            finally:
                gp.GdipResetClip(graphics)

            # Crisp 1px frosted white rim matching top pill
            rim_pen = ctypes.c_void_p(0)
            gp.GdipCreatePen1(_argb(36, 255, 255, 255), 1.0, 2, ctypes.byref(rim_pen))
            gp.GdipDrawPath(graphics, rim_pen, pill_path)
            gp.GdipDeletePen(rim_pen)
        finally:
            gp.GdipDeletePath(pill_path)

    def paint_to_dib(self, model: HudRenderModel, width: int, height: int, *, morphing: bool = False) -> None:
        self._ensure_dib(width, height)
        gp = self.gdiplus

        graphics = ctypes.c_void_p(0)
        gp.GdipCreateFromHDC(self._mem_dc, ctypes.byref(graphics))
        try:
            gp.GdipSetSmoothingMode(graphics, 4)       # SmoothingModeAntiAlias
            gp.GdipSetTextRenderingHint(graphics, 4)  # TextRenderingHintAntiAlias
            gp.GdipGraphicsClear(graphics, 0x00000000)

            if _is_compact_bottom(model):
                self._paint_compact_bottom_gdip(graphics, model, width, height)
                return

            pill_x, pill_y, pill_w, pill_h, scale = _pill_box_for_canvas(width, height)
            radius = pill_h * 0.5
            ar, ag, ab = hex_to_rgb(model.accent_hex)
            is_dictation = _is_dictation_model(model)
            eff_dict_mode = _effective_dictation_mode(model)
            hot_mic_chip = _has_separate_hot_mic_chip(model.hot_mic, model.secondary_text, model.state, is_dictation)
            layout = _pill_content_layout(
                state=model.state,
                secondary_text=model.secondary_text,
                show_bars=model.show_bars,
                show_pulse_dot=model.show_pulse_dot,
                dictation_mode=eff_dict_mode,
                scale=scale,
                hot_mic_chip=hot_mic_chip,
            )

            # Soft multi-ring drop shadow
            if height >= 54:
                for expand, alpha in ((5.0, 14), (3.0, 26), (1.5, 42)):
                    sp = self._create_round_rect_path(
                        pill_x - expand, pill_y + 2.0 - expand * 0.5,
                        pill_w + expand * 2.0, pill_h + expand * 2.0,
                        radius + expand,
                    )
                    sb = ctypes.c_void_p(0)
                    gp.GdipCreateSolidFill(_argb(alpha, 0, 0, 0), ctypes.byref(sb))
                    gp.GdipFillPath(graphics, sb, sp)
                    gp.GdipDeleteBrush(sb)
                    gp.GdipDeletePath(sp)

            pill_path = self._create_round_rect_path(pill_x, pill_y, pill_w, pill_h, radius)
            try:
                # Pure jet-black fill (#000000 at 96% alpha -> 245)
                bg_brush = ctypes.c_void_p(0)
                gp.GdipCreateSolidFill(_argb(245, 0, 0, 0), ctypes.byref(bg_brush))
                gp.GdipFillPath(graphics, bg_brush, pill_path)
                gp.GdipDeleteBrush(bg_brush)

                # Localized left indicator ambient glow behind Plasma Thread
                glow_cx = pill_x + layout.plasma_pad_left + layout.plasma_w * 0.5
                glow_cy = pill_y + pill_h * 0.5
                glow_rings = ((24.0, 11), (14.0, 16)) if is_dictation else ((24.0, 22), (14.0, 32))
                for gr, ga in glow_rings:
                    gb = ctypes.c_void_p(0)
                    gp.GdipCreateSolidFill(_argb(ga, ar, ag, ab), ctypes.byref(gb))
                    gp.GdipFillEllipse(graphics, gb, glow_cx - gr, glow_cy - gr, gr * 2.0, gr * 2.0)
                    gp.GdipDeleteBrush(gb)

                # Razor-thin 1px specular inner hairline rim
                rim_pen = ctypes.c_void_p(0)
                gp.GdipCreatePen1(_argb(36, 255, 255, 255), 1.0, 2, ctypes.byref(rim_pen))
                gp.GdipDrawPath(graphics, rim_pen, pill_path)
                gp.GdipDeletePen(rim_pen)
            finally:
                gp.GdipDeletePath(pill_path)

            center_y = pill_y + pill_h * 0.5
            if layout.has_plasma:
                self._draw_plasma_gdip(
                    graphics,
                    model,
                    pill_x + layout.plasma_pad_left,
                    center_y,
                    layout.plasma_w,
                    PLASMA_HEIGHT_PX * scale,
                    scale,
                )
            cursor_x = pill_x + layout.left_w

            class RectF(ctypes.Structure):
                _fields_ = [
                    ("X", ctypes.c_float),
                    ("Y", ctypes.c_float),
                    ("Width", ctypes.c_float),
                    ("Height", ctypes.c_float),
                ]

            if model.secondary_text:
                badge_w = layout.badge_w
                badge_h = 21.0 * scale
                badge_x = pill_x + pill_w - badge_w - layout.badge_pad_right
                badge_y = center_y - badge_h * 0.5
                badge_path = self._create_round_rect_path(badge_x, badge_y, badge_w, badge_h, badge_h * 0.5)
                try:
                    badge_fill = ctypes.c_void_p(0)
                    gp.GdipCreateSolidFill(_argb(44, ar, ag, ab), ctypes.byref(badge_fill))
                    gp.GdipFillPath(graphics, badge_fill, badge_path)
                    gp.GdipDeleteBrush(badge_fill)

                    badge_pen = ctypes.c_void_p(0)
                    gp.GdipCreatePen1(_argb(108, ar, ag, ab), 1.0, 2, ctypes.byref(badge_pen))
                    gp.GdipDrawPath(graphics, badge_pen, badge_path)
                    gp.GdipDeletePen(badge_pen)
                finally:
                    gp.GdipDeletePath(badge_path)

                badge_font = ctypes.c_void_p(0)
                gp.GdipCreateFont(self._font_family, BADGE_FONT_SIZE_PX * scale, 1, 2, ctypes.byref(badge_font))
                badge_txt_brush = ctypes.c_void_p(0)
                gp.GdipCreateSolidFill(_argb(255, min(255, ar + 55), min(255, ag + 55), min(255, ab + 55)), ctypes.byref(badge_txt_brush))
                b_rect = RectF(badge_x, badge_y - 0.5, badge_w, badge_h)
                gp.GdipDrawString(
                    graphics,
                    model.secondary_text,
                    len(model.secondary_text),
                    badge_font,
                    ctypes.byref(b_rect),
                    self._str_fmt_center,
                    badge_txt_brush,
                )
                gp.GdipDeleteBrush(badge_txt_brush)
                left_edge = badge_x
                if hot_mic_chip and layout.hot_chip_w > 0.0:
                    hr, hg, hb = hex_to_rgb("#38BDF8")
                    hx = badge_x - layout.hot_chip_gap - layout.hot_chip_w
                    hot_path = self._create_round_rect_path(hx, badge_y, layout.hot_chip_w, badge_h, badge_h * 0.5)
                    try:
                        hot_fill = ctypes.c_void_p(0)
                        gp.GdipCreateSolidFill(_argb(34, hr, hg, hb), ctypes.byref(hot_fill))
                        gp.GdipFillPath(graphics, hot_fill, hot_path)
                        gp.GdipDeleteBrush(hot_fill)
                        hot_pen = ctypes.c_void_p(0)
                        gp.GdipCreatePen1(_argb(108, hr, hg, hb), 1.0, 2, ctypes.byref(hot_pen))
                        gp.GdipDrawPath(graphics, hot_pen, hot_path)
                        gp.GdipDeletePen(hot_pen)
                    finally:
                        gp.GdipDeletePath(hot_path)
                    hot_brush = ctypes.c_void_p(0)
                    gp.GdipCreateSolidFill(_argb(255, min(255, hr + 60), min(255, hg + 60), min(255, hb + 60)), ctypes.byref(hot_brush))
                    h_rect = RectF(hx, badge_y - 0.5, layout.hot_chip_w, badge_h)
                    gp.GdipDrawString(graphics, "HOT MIC", 7, badge_font, ctypes.byref(h_rect), self._str_fmt_center, hot_brush)
                    gp.GdipDeleteBrush(hot_brush)
                    left_edge = hx
                gp.GdipDeleteFont(badge_font)
                text_right = left_edge - layout.badge_gap
            else:
                text_right = pill_x + pill_w - layout.badge_pad_right

            text_w = max(24.0, text_right - cursor_x)
            if is_dictation and eff_dict_mode in ("held", "locked") and not model.primary_text:
                self._draw_dictation_glyph_gdip(
                    graphics,
                    cursor_x + text_w * 0.5,
                    center_y,
                    scale,
                    eff_dict_mode,
                )
            elif is_dictation:
                if eff_dict_mode in ("held", "locked"):
                    self._draw_dictation_glyph_gdip(graphics, cursor_x + 8 * scale, center_y, scale, eff_dict_mode)
                    cursor_x += 19 * scale
                    text_w = max(24.0, text_right - cursor_x)
                elif eff_dict_mode in _DICTATION_WARNINGS:
                    self._draw_dictation_glyph_gdip(graphics, cursor_x + 8 * scale, center_y, scale, "locked" if model.listen_locked else "mic")
                    cursor_x += 19 * scale
                    text_w = max(24.0, text_right - cursor_x)
                if model.primary_text:
                    font = ctypes.c_void_p(0)
                    gp.GdipCreateFont(self._font_family, DICTATION_TEXT_FONT_SIZE_PX * scale, 1, 2, ctypes.byref(font))
                    txt_brush = ctypes.c_void_p(0)
                    gp.GdipCreateSolidFill(_argb(255, 255, 255, 255), ctypes.byref(txt_brush))
                    t_rect = RectF(cursor_x, pill_y, text_w, pill_h)
                    gp.GdipDrawString(
                        graphics,
                        model.primary_text,
                        len(model.primary_text),
                        font,
                        ctypes.byref(t_rect),
                        self._str_fmt_center,
                        txt_brush,
                    )
                    gp.GdipDeleteBrush(txt_brush)
                    gp.GdipDeleteFont(font)
            else:
                if model.listen_locked and text_w >= 26.0 * scale:
                    self._draw_dictation_glyph_gdip(
                        graphics,
                        cursor_x + 7.5 * scale,
                        center_y,
                        scale,
                        "locked",
                    )
                    cursor_x += 19.0 * scale
                    text_w = max(24.0, text_right - cursor_x)
                font = ctypes.c_void_p(0)
                gp.GdipCreateFont(self._font_family, PRIMARY_FONT_SIZE_PX * scale, 1, 2, ctypes.byref(font))
                txt_brush = ctypes.c_void_p(0)
                gp.GdipCreateSolidFill(_argb(255, 255, 255, 255), ctypes.byref(txt_brush))
                use_marquee = (model.state in ("listening", "speaking", "error")) and (
                    model.marquee_overflow_px > 2.0 or model.scroll_x > 0.0
                )
                if use_marquee:
                    sx = max(0.0, float(model.scroll_x))
                    gp.GdipSetClipRect(graphics, cursor_x, pill_y, text_w, pill_h, 0)
                    draw_w = max(text_w, text_w + sx + model.marquee_overflow_px + 64.0)
                    t_rect = RectF(cursor_x - sx, pill_y, draw_w, pill_h)
                    fmt = self._str_fmt_left_nowrap
                else:
                    t_rect = RectF(cursor_x, pill_y, text_w, pill_h)
                    fmt = self._str_fmt_left
                gp.GdipDrawString(
                    graphics,
                    model.primary_text,
                    len(model.primary_text),
                    font,
                    ctypes.byref(t_rect),
                    fmt,
                    txt_brush,
                )
                if use_marquee:
                    gp.GdipResetClip(graphics)
                gp.GdipDeleteBrush(txt_brush)
                gp.GdipDeleteFont(font)
        finally:
            gp.GdipDeleteGraphics(graphics)

    def close(self) -> None:
        super().close()
        if self._str_fmt_left:
            self.gdiplus.GdipDeleteStringFormat(self._str_fmt_left)
            self._str_fmt_left = ctypes.c_void_p(0)
        if getattr(self, "_str_fmt_left_nowrap", None):
            self.gdiplus.GdipDeleteStringFormat(self._str_fmt_left_nowrap)
            self._str_fmt_left_nowrap = ctypes.c_void_p(0)
        if self._str_fmt_center:
            self.gdiplus.GdipDeleteStringFormat(self._str_fmt_center)
            self._str_fmt_center = ctypes.c_void_p(0)
        if self._font_family:
            self.gdiplus.GdipDeleteFontFamily(self._font_family)
            self._font_family = ctypes.c_void_p(0)
        if self._token:
            self.gdiplus.GdiplusShutdown(self._token)
            self._token = ctypes.c_void_p(0)


def create_hud_renderer() -> _DibLayeredBase:
    """Instantiate the 2x supersampled Pillow renderer, falling back to GDI+."""
    if _PILLOW_AVAILABLE:
        try:
            return _PillowRenderer()
        except Exception:
            pass
    return _GdiPlusRenderer()


def _get_primary_monitor_rect(user32: Any) -> tuple[int, int, int, int]:
    SM_CXSCREEN = 0
    SM_CYSCREEN = 1
    w = int(user32.GetSystemMetrics(SM_CXSCREEN) or 1920)
    h = int(user32.GetSystemMetrics(SM_CYSCREEN) or 1080)
    return (0, 0, w, h)


def _get_monitor_rects_for_hwnd(user32: Any, hwnd: Any = None) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Return ``(monitor_rect, work_rect)`` for the monitor containing ``hwnd`` (or foreground)."""
    try:
        configure_win64_signatures(user32=user32)
        target_hwnd = hwnd or user32.GetForegroundWindow()
        MONITOR_DEFAULTTONEAREST = 2
        hmon = user32.MonitorFromWindow(target_hwnd, MONITOR_DEFAULTTONEAREST) if target_hwnd else user32.MonitorFromWindow(None, MONITOR_DEFAULTTONEAREST)
        if hmon:
            class MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD),
                ]

            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                mr = mi.rcMonitor
                wr = mi.rcWork
                mon_rect = (int(mr.left), int(mr.top), int(mr.right), int(mr.bottom))
                work_rect = (int(wr.left), int(wr.top), int(wr.right), int(wr.bottom))
                if (work_rect[2] - work_rect[0]) >= 200 and (work_rect[3] - work_rect[1]) >= 160:
                    return (mon_rect, work_rect)
    except Exception:
        pass
    prim = _get_primary_monitor_rect(user32)
    try:
        SPI_GETWORKAREA = 0x0030
        rc = wintypes.RECT()
        if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rc), 0):
            wr = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
            if (wr[2] - wr[0]) >= 200 and (wr[3] - wr[1]) >= 160:
                return (prim, wr)
    except Exception:
        pass
    return (prim, prim)


def _get_primary_monitor_work_rect(user32: Any, hwnd: Any = None) -> tuple[int, int, int, int]:
    """Return active monitor work-area rect ``(left, top, right, bottom)`` excluding taskbar."""
    _mon, work = _get_monitor_rects_for_hwnd(user32, hwnd=hwnd)
    return work


def _hud_visual_signature(geom: PillGeometry, model: HudRenderModel) -> tuple[Any, ...]:
    """Return a hashable signature of all pixels + geometry for ``UpdateLayeredWindow``."""
    alpha_byte = max(0, min(255, int(round(model.opacity * 255.0))))
    is_dictation = _is_dictation_model(model)
    is_compact = _use_compact_bottom_style(model)
    minimal_mode = _minimal_bottom_motion_state(model) if is_compact else ""
    eff_dict_mode = _effective_dictation_mode(model)
    is_dict_flat = eff_dict_mode in _DICTATION_SILENT_MODES
    has_plasma = is_dictation or model.state != "idle" or model.show_bars or model.show_pulse_dot
    has_audio = (
        not is_dict_flat
        and model.state in ("listening", "transcribing", "speaking")
        and float(model.audio_level) >= 0.005
    )
    igniting = 0.0 <= float(model.ignite_t) < 1.0
    motion = str(getattr(model, "motion_kind", "") or "").strip().lower()
    motion_animates = (
        motion in ("reasoning", "scan", "transfer_in", "transfer_out", "music", "indeterminate")
        or (motion == "retry" and not is_dict_flat)
    )
    ack_mix_val = float(getattr(model, "ack_mix", 0.0) or 0.0)
    ack_contract_val = float(getattr(model, "ack_contract", 0.0) or 0.0)
    compact_animates = is_compact and (
        minimal_mode == "finalizing"
        or (minimal_mode == "ack" and (0.0 < ack_mix_val < 1.0 or ack_contract_val > 0.001))
        or (minimal_mode == "locked" and float(getattr(model, "lock_boost", 0.0)) > 0.005)
        or (minimal_mode in ("listening", "locked") and float(model.audio_level) >= 0.005)
    )
    plasma_animates = compact_animates or (
        has_plasma and (
            has_audio or igniting or motion_animates or (model.state == "thinking" and not is_dictation and motion not in ("silence", "error", "approval", "success"))
        )
    )
    scroll_allowed = (not is_compact) and (model.state in ("listening", "speaking", "error")) and not is_dictation
    scroll_key = (
        int(round(model.scroll_x * 4.0))
        if scroll_allowed and (model.marquee_overflow_px > 2.0 or model.scroll_x > 0.0)
        else 0
    )
    return (
        geom.x,
        geom.y,
        geom.width,
        geom.height,
        alpha_byte,
        model.state,
        eff_dict_mode,
        model.hot_mic,
        model.listen_locked,
        model.glyph_kind,
        motion,
        normalize_hud_style(getattr(model, "hud_style", HUD_STYLE_PLASMA)),
        model.destination_app,
        minimal_mode,
        str(getattr(model, "ack_kind", "") or ""),
        str(getattr(model, "ack_label", "") or ""),
        round(ack_mix_val, 3) if is_compact else 0.0,
        round(ack_contract_val, 3) if is_compact else 0.0,
        bool(getattr(model, "bottom_error_fallback", False)),
        round(float(getattr(model, "lock_boost", 0.0)), 3) if is_compact else 0.0,
        round(float(getattr(model, "settle_t", -1.0)), 3) if is_compact else -1.0,
        model.accent_hex,
        model.primary_text,
        model.secondary_text,
        model.show_bars,
        model.show_pulse_dot,
        scroll_key,
        int(round(model.marquee_overflow_px)) if scroll_allowed else 0,
        (round(model.phase, 3), round(model.audio_level, 3), round(model.kick, 3), round(model.ignite_t, 3))
        if plasma_animates
        else None,
    )


def _copy_text_to_clipboard_win32(hwnd: int, text: str) -> bool:
    """Copy UTF-16 text to the Windows clipboard, allocating BEFORE ``EmptyClipboard``."""
    if not _is_windows():
        return False
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock.restype = wintypes.BOOL
    k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    k32.GlobalFree.restype = wintypes.HGLOBAL
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.OpenClipboard.restype = wintypes.BOOL
    u32.EmptyClipboard.argtypes = []
    u32.EmptyClipboard.restype = wintypes.BOOL
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE
    u32.CloseClipboard.argtypes = []
    u32.CloseClipboard.restype = wintypes.BOOL

    raw = (str(text or "") + "\0").encode("utf-16-le")
    hmem = k32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
    if not hmem:
        return False
    ptr = k32.GlobalLock(hmem)
    if not ptr:
        k32.GlobalFree(hmem)
        return False
    try:
        ctypes.memmove(ptr, raw, len(raw))
    except Exception:
        k32.GlobalUnlock(hmem)
        k32.GlobalFree(hmem)
        return False
    k32.GlobalUnlock(hmem)

    if not u32.OpenClipboard(hwnd or None):
        k32.GlobalFree(hmem)
        return False
    try:
        if not u32.EmptyClipboard():
            return False
        if not u32.SetClipboardData(CF_UNICODETEXT, hmem):
            return False
        hmem = None
        return True
    except Exception:
        return False
    finally:
        if hmem:
            try:
                k32.GlobalFree(hmem)
            except Exception:
                pass
        u32.CloseClipboard()


def _open_answer_html_in_browser(doc: answer_view_win.AnswerDocument) -> None:
    """Write self-contained HTML+MathML to a temp file and open in default browser."""
    try:
        html_src = answer_view_win.render_answer_html(doc)
        tmp_dir = Path(tempfile.gettempdir()) / "gideon-answer-views"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_-]+", "_", doc.answer_id or "answer")[:48]
        out_path = tmp_dir / f"{safe_id}.html"
        out_path.write_text(html_src, encoding="utf-8")
        webbrowser.open(out_path.as_uri())
    except Exception:
        pass


def _extract_active_crop_id(doc: Optional[answer_view_win.AnswerDocument]) -> str:
    """Return non-empty ``crop_id`` ONLY when ``doc`` has an active, non-expired circle attachment."""
    if doc is None or not answer_view_win._has_active_circle_attachment(doc):
        return ""
    att = doc.attachment
    if not isinstance(att, dict):
        return ""
    return str(att.get("crop_id") or "").strip()


def _sanitize_followup_error(raw_err: Any) -> str:
    msg = " ".join(str(raw_err or "Send failed").split()).strip()
    if not msg:
        return "Send failed"
    return msg[:48]


class FollowupEditorState:
    """Explicit follow-up editor state machine binding submissions to ``(answer_id, revision, crop_id)``."""

    def __init__(self) -> None:
        self.state: str = FOLLOWUP_STATE_CLOSED
        self.answer_id: str = ""
        self.revision: int = 0
        self.bus_revision: int = 0
        self.crop_id: str = ""
        self.draft_text: str = ""
        self.status_text: str = ""
        self.status_is_error: bool = False
        self.request_id: str = ""
        self.submit_gen: int = 0

    def begin_open(
        self,
        doc: Optional[answer_view_win.AnswerDocument],
        *,
        bus_revision: int = 0,
    ) -> bool:
        if doc is None:
            return False
        new_id = str(doc.answer_id or "")
        new_rev = int(doc.revision or 0)
        if new_id != self.answer_id or new_rev != self.revision:
            self.draft_text = ""
            self.status_text = ""
            self.status_is_error = False
            self.submit_gen += 1
        self.answer_id = new_id
        self.revision = new_rev
        self.bus_revision = int(bus_revision or 0)
        self.crop_id = _extract_active_crop_id(doc)
        self.state = FOLLOWUP_STATE_OPENING
        return True

    def mark_editing(self) -> None:
        if self.state in (FOLLOWUP_STATE_OPENING, FOLLOWUP_STATE_SUBMITTING):
            self.state = FOLLOWUP_STATE_EDITING

    def build_submission_payload(self, raw_text: str) -> Optional[tuple[int, dict[str, Any]]]:
        """Validate & bind draft to captured ``(answer_id, revision, crop_id)``; preserve draft."""
        q = str(raw_text or "").strip()
        if not q:
            return None
        self.draft_text = q
        self.submit_gen += 1
        self.request_id = f"fu_{uuid.uuid4().hex[:10]}"
        self.state = FOLLOWUP_STATE_SUBMITTING
        self.status_text = "Sending..."
        self.status_is_error = False
        payload: dict[str, Any] = {
            "cmd": "answer_followup",
            "question": q,
            "text": q,
            "answer_id": self.answer_id,
            "revision": self.revision,
            "request_id": self.request_id,
        }
        if self.crop_id:
            payload["crop_id"] = self.crop_id
        return (self.submit_gen, payload)

    def apply_result(self, submit_gen: int, resp: Any) -> str:
        """Apply daemon response: return ``'accepted'``, ``'error'``, or ``'stale'``."""
        if int(submit_gen) != self.submit_gen:
            return "stale"
        if isinstance(resp, dict) and bool(resp.get("ok")):
            self.draft_text = ""
            self.status_text = ""
            self.status_is_error = False
            self.request_id = ""
            self.state = FOLLOWUP_STATE_CLOSING
            return "accepted"
        err_raw = resp.get("error") or resp.get("status") if isinstance(resp, dict) else "Invalid response"
        self.status_text = _sanitize_followup_error(err_raw)
        self.status_is_error = True
        self.state = FOLLOWUP_STATE_EDITING
        return "error"

    def begin_close(self) -> None:
        if self.state != FOLLOWUP_STATE_CLOSED:
            self.state = FOLLOWUP_STATE_CLOSING

    def mark_closed(self) -> None:
        self.state = FOLLOWUP_STATE_CLOSED

    def invalidate_for_new_answer(self) -> None:
        self.submit_gen += 1
        self.answer_id = ""
        self.revision = 0
        self.bus_revision = 0
        self.crop_id = ""
        self.draft_text = ""
        self.status_text = ""
        self.status_is_error = False
        self.request_id = ""
        self.state = FOLLOWUP_STATE_CLOSED


def _send_daemon_cmd_bg(
    payload: dict[str, Any],
    *,
    timeout_s: float = 15.0,
    on_result: Optional[Callable[[dict[str, Any]], None]] = None,
) -> None:
    """Send daemon pipe command on a background thread (never blocks Win32 pump)."""
    def _runner() -> None:
        try:
            resp = answer_view_win.send_daemon_cmd(payload, timeout_s=timeout_s)
            if not isinstance(resp, dict):
                resp = {"ok": False, "status": "error", "error": "Invalid daemon response"}
        except Exception as exc:
            resp = {"ok": False, "status": "error", "error": str(exc) or type(exc).__name__}
            _log_hud_diag("daemon_cmd_failed", cmd=str(payload.get("cmd") or ""), err=type(exc).__name__)
        if on_result is not None:
            try:
                on_result(resp)
            except Exception:
                pass

    threading.Thread(target=_runner, name="gideon-hud-cmd", daemon=True).start()


class HudZOrderManager:
    """Tracks Win32 Z-order placement without periodic ``HWND_TOPMOST`` thrashing."""

    def __init__(self) -> None:
        self.is_shown: bool = False
        self.last_fg_hwnd: int = 0

    def plan_show_zorder(
        self,
        *,
        self_hwnd: int,
        fg_hwnd: int,
        fg_is_topmost: bool,
        fg_is_fullscreen: bool,
        self_is_topmost: bool,
        di_hwnd: int,
        di_visible: bool,
        di_topmost: bool,
    ) -> tuple[bool, int, bool]:
        """Return ``(should_set_window_pos, insert_after_hwnd, include_swp_show)``."""
        insert_after = compute_topmost_insert_after(
            di_hwnd=di_hwnd,
            di_visible=di_visible,
            di_topmost=di_topmost,
            self_hwnd=self_hwnd,
        )
        if not self.is_shown:
            self.is_shown = True
            self.last_fg_hwnd = int(fg_hwnd or 0)
            return (True, insert_after, True)

        fg_changed = bool(fg_hwnd) and int(fg_hwnd) != self.last_fg_hwnd
        if fg_changed:
            self.last_fg_hwnd = int(fg_hwnd)
            if fg_hwnd not in (self_hwnd, di_hwnd) and (
                not self_is_topmost or fg_is_topmost or fg_is_fullscreen
            ):
                return (True, insert_after, False)
        elif not self_is_topmost:
            return (True, insert_after, False)

        return (False, 0, False)

    def mark_hidden(self) -> None:
        self.is_shown = False
        self.last_fg_hwnd = 0


def run_hud_loop(
    *,
    state_file: Optional[Path] = None,
    pipe_name: Optional[str] = DEFAULT_PIPE_NAME,
    parent_pid: Optional[int] = None,
    y_offset: Optional[int] = None,
    idle_hold_s: Optional[float] = None,
    hud_style: Optional[str] = None,
) -> int:
    """Run the native Win32/GDI+ dual-HWND HUD event loop.

    - ``hwnd`` (top): dynamic island pill + interactive native expanded answer card.
    - ``bottom_hwnd`` (bottom): always click-through ultra-minimal dictation-only pill
      used exclusively in ``compact_bottom`` hybrid mode so dictation never displaces
      an active top pill or expanded answer.
    """
    if not _is_windows():
        raise RuntimeError("hud_win.py requires Windows")

    user32, kernel32, gdi32 = _get_win32_dlls()
    try:
        # Task Scheduler launches scheduled logon tasks at Below Normal (priority 7),
        # starving the HUD under load. Normalize to NORMAL_PRIORITY_CLASS (0x20).
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetPriorityClass.argtypes = [wintypes.HANDLE]
        kernel32.GetPriorityClass.restype = wintypes.DWORD
        kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetPriorityClass.restype = wintypes.BOOL
        _hproc = kernel32.GetCurrentProcess()
        _prio = int(kernel32.GetPriorityClass(_hproc) or 0)
        if _prio in {0, 0x00000040, 0x00004000}:  # IDLE or BELOW_NORMAL
            kernel32.SetPriorityClass(_hproc, 0x00000020)
    except Exception:
        pass
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

    controller = HudStateController(
        parent_pid=parent_pid,
        idle_hold_s=idle_hold_s,
        y_offset=y_offset,
        hud_style=hud_style,
    )
    watcher = StateFileWatcher(state_file or default_state_file())
    stop_event = threading.Event()
    wake_event = threading.Event()
    last_pipe_rx_mono = [0.0]
    pipe_thread: Optional[PipeUiListener] = None
    if pipe_name:
        def _on_pipe_payload(payload: dict[str, Any]) -> None:
            last_pipe_rx_mono[0] = time.monotonic()
            controller.ingest_payload(payload)
            wake_event.set()

        pipe_thread = PipeUiListener(pipe_name, _on_pipe_payload, stop_event)
        pipe_thread.start()

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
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

    class TRACKMOUSEEVENT(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("hwndTrack", wintypes.HWND),
            ("dwHoverTime", wintypes.DWORD),
        ]

    WS_POPUP = 0x80000000
    WS_CHILD = 0x40000000
    WS_VISIBLE = 0x10000000
    ES_AUTOHSCROLL = 0x0080
    WS_EX_TOPMOST = 0x00000008
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_LAYERED = 0x00080000
    WS_EX_NOACTIVATE = 0x08000000

    SW_HIDE = 0
    SW_SHOW = 5
    GWL_EXSTYLE = -20
    GWLP_WNDPROC = -4
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SWP_FRAMECHANGED = 0x0020
    SWP_SHOWWINDOW = 0x0040
    SWP_NOOWNERZORDER = 0x0200
    TME_LEAVE = 0x00000002
    IDC_ARROW = 32512
    IDC_HAND = 32649
    WM_SETFONT = 0x0030
    WM_CTLCOLOREDIT = 0x0133
    WM_KEYDOWN = 0x0100
    WM_KILLFOCUS = 0x0008
    WM_CANCELMODE = 0x001F
    WM_CAPTURECHANGED = 0x0215
    ERROR_CLASS_ALREADY_EXISTS = 1410
    VK_RETURN = 0x0D
    VK_ESCAPE = 0x1B

    configure_win64_signatures(user32, kernel32, gdi32)
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    set_long_ptr = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    get_long_ptr = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
    user32.TrackMouseEvent.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]
    user32.TrackMouseEvent.restype = wintypes.BOOL

    cur_arrow = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
    cur_hand = user32.LoadCursorW(None, ctypes.c_void_p(IDC_HAND))
    dark_brush = gdi32.CreateSolidBrush(0x00120E0D)  # #0D0E12 BGR COLORREF
    edit_font: Any = None
    edit_font_dpi: float = 0.0
    followup_popup_hwnd: Any = None
    followup_edit_hwnd: Any = None
    orig_edit_wndproc: int = 0
    edit_subclass_cb_ref: list[Any] = []
    followup_state = FollowupEditorState()
    followup_results_q: queue.Queue[tuple[int, dict[str, Any]]] = queue.Queue()

    # Shared interactive state for expanded top pill
    top_interactive = [False]
    cur_expand_t = [0.0]
    last_top_geom: list[Optional[PillGeometry]] = [None]
    last_card_activity = time.monotonic()
    left_was_down = False
    last_top_radius: list[float] = [21.0]
    expanded_hitboxes: list[dict[str, tuple[int, int, int, int]]] = [{}]
    hover_id = [""]
    pressed_id = [""]
    tracking_mouse = [False]
    scroll_y = [0.0]
    max_scroll_y = [0.0]
    scroll_fade = [0.0]
    scroll_active_until = [0.0]
    copied_flash_until = [0.0]
    last_dpi = [1.0]
    last_answer_id = [""]
    last_answer_doc_rev = [0]
    hwnd_ref: list[Any] = [None]
    expand_return_w: list[Optional[float]] = [None]
    anchor_locked = [False]
    anchor_mon_rect: list[tuple[int, int, int, int]] = [(0, 0, 1920, 1080)]
    anchor_work_rect: list[tuple[int, int, int, int]] = [(0, 0, 1920, 1080)]
    anchor_dpi = [1.0]
    last_active_exp_doc: list[Optional[answer_view_win.AnswerDocument]] = [None]

    def _is_valid_hwnd(h: Any) -> bool:
        try:
            return bool(h) and bool(user32.IsWindow(h))
        except Exception:
            return False

    def _diag_state(op: str, err: int = 0, **extra: Any) -> None:
        try:
            fg_h = int(user32.GetForegroundWindow() or 0)
            foc_h = int(user32.GetFocus() or 0)
            cap_h = int(user32.GetCapture() or 0)
        except Exception:
            fg_h = foc_h = cap_h = 0
        _log_hud_diag(
            op,
            winerror=int(err),
            editor_state=followup_state.state,
            popup_valid=_is_valid_hwnd(followup_popup_hwnd),
            edit_valid=_is_valid_hwnd(followup_edit_hwnd),
            capture_hwnd=cap_h,
            fg_hwnd=fg_h,
            focus_hwnd=foc_h,
            expand_t=round(cur_expand_t[0], 3),
            **extra,
        )

    def _read_edit_text_raw() -> str:
        if not _is_valid_hwnd(followup_edit_hwnd):
            return ""
        try:
            length = int(user32.GetWindowTextLengthW(followup_edit_hwnd) or 0)
            if length <= 0:
                return ""
            buf = ctypes.create_unicode_buffer(length + 2)
            user32.GetWindowTextW(followup_edit_hwnd, buf, length + 2)
            return buf.value
        except Exception as exc:
            _diag_state("edit_read_failed", ctypes.get_last_error(), exc=type(exc).__name__)
            return ""

    def _destroy_followup_controls() -> None:
        nonlocal followup_popup_hwnd, followup_edit_hwnd, orig_edit_wndproc, edit_font, edit_font_dpi
        if orig_edit_wndproc and _is_valid_hwnd(followup_edit_hwnd):
            try:
                set_long_ptr(followup_edit_hwnd, GWLP_WNDPROC, orig_edit_wndproc)
            except Exception as exc:
                _diag_state("restore_wndproc_failed", ctypes.get_last_error(), exc=type(exc).__name__)
        orig_edit_wndproc = 0
        if _is_valid_hwnd(followup_edit_hwnd):
            try:
                user32.DestroyWindow(followup_edit_hwnd)
            except Exception:
                pass
        followup_edit_hwnd = None
        if _is_valid_hwnd(followup_popup_hwnd):
            try:
                user32.DestroyWindow(followup_popup_hwnd)
            except Exception:
                pass
        followup_popup_hwnd = None
        edit_subclass_cb_ref.clear()
        if edit_font:
            try:
                gdi32.DeleteObject(edit_font)
            except Exception:
                pass
            edit_font = None
            edit_font_dpi = 0.0

    def _ensure_edit_font_for_dpi(dpi_val: float) -> None:
        nonlocal edit_font, edit_font_dpi
        if not _is_valid_hwnd(followup_edit_hwnd):
            return
        if edit_font and abs(dpi_val - edit_font_dpi) <= 0.01:
            return
        font_h = -max(12, int(round(14.0 * dpi_val)))
        new_font = gdi32.CreateFontW(
            font_h, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "SF Pro Text"
        )
        if not new_font:
            _diag_state("create_font_failed", ctypes.get_last_error())
            return
        old_font = edit_font
        edit_font = new_font
        edit_font_dpi = dpi_val
        user32.SendMessageW(followup_edit_hwnd, WM_SETFONT, edit_font, 1)
        if old_font:
            gdi32.DeleteObject(old_font)

    def _compute_followup_screen_rect(box: tuple[int, int, int, int]) -> Optional[tuple[int, int, int, int]]:
        bx0, by0, bx1, by1 = box
        sw = max(120, int(bx1 - bx0))
        sh = max(24, int(by1 - by0))
        if _is_valid_hwnd(hwnd_ref[0]):
            pt = wintypes.POINT(int(bx0), int(by0))
            if user32.ClientToScreen(hwnd_ref[0], ctypes.byref(pt)):
                return (int(pt.x), int(pt.y), sw, sh)
        g = last_top_geom[0]
        if g is None:
            return None
        return (int(g.x + bx0), int(g.y + by0), sw, sh)

    def _reposition_followup_popup() -> None:
        if followup_state.state not in (FOLLOWUP_STATE_OPENING, FOLLOWUP_STATE_EDITING, FOLLOWUP_STATE_SUBMITTING):
            return
        if not (_is_valid_hwnd(followup_popup_hwnd) and _is_valid_hwnd(followup_edit_hwnd)):
            return
        box = expanded_hitboxes[0].get("followup")
        if box is None:
            return
        rect = _compute_followup_screen_rect(box)
        if rect is None:
            return
        sx, sy, sw, sh = rect
        user32.SetWindowPos(
            followup_popup_hwnd,
            wintypes.HWND(-1),
            sx, sy, sw, sh,
            SWP_NOACTIVATE | SWP_NOOWNERZORDER,
        )
        user32.SetWindowPos(
            followup_edit_hwnd,
            None,
            6, 2, max(80, sw - 12), max(18, sh - 4),
            SWP_NOZORDER | SWP_NOACTIVATE,
        )
        _ensure_edit_font_for_dpi(last_dpi[0])

    def _hit_test_buttons(lx: int, ly: int) -> str:
        hb = expanded_hitboxes[0]
        footer_ready = cur_expand_t[0] >= EXPANDED_FOOTER_INTERACTIVE_T
        for btn_id in ("dismiss", "stop", "open", "copy", "followup"):
            if btn_id != "dismiss" and not footer_ready:
                continue
            box = hb.get(btn_id)
            if box is None:
                continue
            bx0, by0, bx1, by1 = box
            if bx0 <= lx <= bx1 and by0 <= ly <= by1:
                return btn_id
        return ""

    def _hide_followup_popup(*, preserve_draft: bool = True) -> None:
        if followup_state.state == FOLLOWUP_STATE_CLOSED and not (followup_popup_hwnd and user32.IsWindowVisible(followup_popup_hwnd)):
            return
        if preserve_draft and _is_valid_hwnd(followup_edit_hwnd) and followup_state.state != FOLLOWUP_STATE_CLOSING:
            followup_state.draft_text = _read_edit_text_raw()
        followup_state.begin_close()
        if _is_valid_hwnd(followup_popup_hwnd):
            try:
                user32.ShowWindow(followup_popup_hwnd, SW_HIDE)
            except Exception as exc:
                _diag_state("hide_popup_failed", ctypes.get_last_error(), exc=type(exc).__name__)
        followup_state.mark_closed()

    def _drain_followup_results() -> None:
        while True:
            try:
                gen, resp = followup_results_q.get_nowait()
            except queue.Empty:
                break
            outcome = followup_state.apply_result(gen, resp)
            if outcome == "accepted":
                if _is_valid_hwnd(followup_edit_hwnd):
                    user32.SetWindowTextW(followup_edit_hwnd, "")
                _hide_followup_popup(preserve_draft=False)
                wake_event.set()
            elif outcome == "error":
                _diag_state("followup_submit_error")
                wake_event.set()

    def _submit_followup_text() -> None:
        if not _is_valid_hwnd(followup_edit_hwnd):
            _diag_state("submit_invalid_edit")
            return
        if followup_state.state == FOLLOWUP_STATE_SUBMITTING:
            return
        txt = _read_edit_text_raw()
        submission = followup_state.build_submission_payload(txt)
        if submission is None:
            _hide_followup_popup(preserve_draft=False)
            wake_event.set()
            return
        gen, payload = submission
        wake_event.set()

        def _on_res(resp: dict[str, Any]) -> None:
            followup_results_q.put((gen, resp))
            if _is_valid_hwnd(hwnd_ref[0]):
                user32.PostMessageW(hwnd_ref[0], WM_APP_FOLLOWUP_RESULT, 0, 0)
            wake_event.set()

        _send_daemon_cmd_bg(payload, timeout_s=120.0, on_result=_on_res)

    def _set_click_through(target_hwnd: Any, click_through: bool) -> None:
        try:
            cur_ex = int(get_long_ptr(target_hwnd, GWL_EXSTYLE) or 0)
            if click_through:
                new_ex = cur_ex | WS_EX_TRANSPARENT
            else:
                new_ex = cur_ex & ~WS_EX_TRANSPARENT
            if new_ex != cur_ex:
                ctypes.set_last_error(0)
                set_long_ptr(target_hwnd, GWL_EXSTYLE, new_ex)
                user32.SetWindowPos(
                    target_hwnd,
                    None,
                    0,
                    0,
                    0,
                    0,
                    SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
                )
        except Exception as exc:
            _diag_state("set_click_through_failed", ctypes.get_last_error(), exc=type(exc).__name__)

    def _activate_button(btn_id: str) -> None:
        doc = controller.answer_doc
        if btn_id == "dismiss":
            _hide_followup_popup(preserve_draft=False)
            followup_state.invalidate_for_new_answer()
            controller.dismiss_answer()
            hover_id[0] = ""
            pressed_id[0] = ""
            if _is_valid_hwnd(hwnd_ref[0]):
                if int(user32.GetCapture() or 0) == int(hwnd_ref[0]):
                    user32.ReleaseCapture()
                _set_click_through(hwnd_ref[0], True)
            top_interactive[0] = False
            _send_daemon_cmd_bg({"cmd": "answer_dismiss"})
        elif btn_id == "copy" and doc is not None:
            txt = _format_answer_copy_text(doc)
            if hwnd_ref[0] and _copy_text_to_clipboard_win32(int(hwnd_ref[0]), txt):
                copied_flash_until[0] = time.monotonic() + 1.4
        elif btn_id == "open" and doc is not None:
            threading.Thread(
                target=_open_answer_html_in_browser,
                args=(doc,),
                name="gideon-hud-open-html",
                daemon=True,
            ).start()
        elif btn_id == "stop":
            _send_daemon_cmd_bg({"cmd": "answer_stop"})
        elif btn_id == "followup":
            if cur_expand_t[0] < EXPANDED_FOOTER_INTERACTIVE_T:
                return
            if _is_valid_hwnd(hwnd_ref[0]):
                if int(user32.GetCapture() or 0) == int(hwnd_ref[0]):
                    user32.ReleaseCapture()
                if not user32.PostMessageW(hwnd_ref[0], WM_APP_OPEN_FOLLOWUP, 0, 0):
                    _diag_state("post_open_followup_failed", ctypes.get_last_error())

    def _edit_subclass_proc(hwnd_e: Any, msg_e: int, wp_e: Any, lp_e: Any) -> int:
        try:
            if msg_e == WM_KEYDOWN:
                vk = int(wp_e) & 0xFFFF
                if vk == VK_RETURN:
                    _submit_followup_text()
                    return 0
                if vk == VK_ESCAPE:
                    _hide_followup_popup(preserve_draft=True)
                    wake_event.set()
                    return 0
            elif msg_e == WM_KILLFOCUS:
                if followup_state.state not in (FOLLOWUP_STATE_OPENING, FOLLOWUP_STATE_CLOSING, FOLLOWUP_STATE_SUBMITTING):
                    if _is_valid_hwnd(hwnd_ref[0]):
                        user32.PostMessageW(hwnd_ref[0], WM_APP_CHECK_FOCUS, 0, 0)
        except Exception as exc:
            _diag_state("edit_subclass_exc", ctypes.get_last_error(), exc=type(exc).__name__)
        if orig_edit_wndproc:
            return int(user32.CallWindowProcW(ctypes.c_void_p(orig_edit_wndproc), hwnd_e, msg_e, wp_e, lp_e))
        return int(user32.DefWindowProcW(hwnd_e, msg_e, wp_e, lp_e))

    def _popup_wnd_proc(hwnd_p: Any, msg_p: int, wp_p: Any, lp_p: Any) -> int:
        try:
            if msg_p == WM_CTLCOLOREDIT:
                hdc = wintypes.HDC(wp_p)
                gdi32.SetTextColor(hdc, 0x00FAF6F4)  # #F4F6FA BGR
                gdi32.SetBkColor(hdc, 0x00120E0D)    # #0D0E12 BGR
                return int(dark_brush or 0)
            if msg_p == 0x0014:  # WM_ERASEBKGND
                return 1
            if msg_p == WM_KEYDOWN and (int(wp_p) & 0xFFFF) == VK_ESCAPE:
                _hide_followup_popup(preserve_draft=True)
                wake_event.set()
                return 0
            if msg_p == WM_KILLFOCUS:
                if followup_state.state not in (FOLLOWUP_STATE_OPENING, FOLLOWUP_STATE_CLOSING, FOLLOWUP_STATE_SUBMITTING):
                    if _is_valid_hwnd(hwnd_ref[0]):
                        user32.PostMessageW(hwnd_ref[0], WM_APP_CHECK_FOCUS, 0, 0)
        except Exception as exc:
            _diag_state("popup_wndproc_exc", ctypes.get_last_error(), exc=type(exc).__name__)
        return int(user32.DefWindowProcW(hwnd_p, msg_p, wp_p, lp_p))

    def _show_followup_popup() -> None:
        nonlocal followup_popup_hwnd, followup_edit_hwnd, orig_edit_wndproc, edit_font, edit_font_dpi
        if cur_expand_t[0] < EXPANDED_FOOTER_INTERACTIVE_T:
            return
        ans_open_now, doc, _dk, _ah, _bt, bus_rev, _doc_rev = controller.answer_snapshot()
        if not ans_open_now or doc is None:
            return
        box = expanded_hitboxes[0].get("followup")
        if box is None or not _is_valid_hwnd(hwnd_ref[0]):
            return
        rect = _compute_followup_screen_rect(box)
        if rect is None:
            return
        sx, sy, sw, sh = rect
        followup_state.begin_open(doc, bus_revision=bus_rev)

        if (followup_popup_hwnd or followup_edit_hwnd) and not (
            _is_valid_hwnd(followup_popup_hwnd) and _is_valid_hwnd(followup_edit_hwnd)
        ):
            _diag_state("followup_recreate_invalid_hwnd")
            _destroy_followup_controls()

        if not followup_popup_hwnd:
            local_popup = None
            local_edit = None
            local_font = None
            ctypes.set_last_error(0)
            local_popup = user32.CreateWindowExW(
                WS_EX_TOOLWINDOW | WS_EX_TOPMOST,
                popup_cls_name,
                "",
                WS_POPUP,
                sx, sy, sw, sh,
                hwnd_ref[0],
                None,
                hinst,
                None,
            )
            if not local_popup:
                _diag_state("create_popup_failed", ctypes.get_last_error())
                followup_state.mark_closed()
                return
            ctypes.set_last_error(0)
            local_edit = user32.CreateWindowExW(
                0,
                "EDIT",
                "",
                WS_CHILD | WS_VISIBLE | ES_AUTOHSCROLL,
                6, 2, max(80, sw - 12), max(18, sh - 4),
                local_popup,
                None,
                hinst,
                None,
            )
            if not local_edit:
                err = ctypes.get_last_error()
                user32.DestroyWindow(local_popup)
                _diag_state("create_edit_failed", err)
                followup_state.mark_closed()
                return
            font_h = -max(12, int(round(14.0 * last_dpi[0])))
            local_font = gdi32.CreateFontW(
                font_h, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "SF Pro Text"
            )
            if local_font:
                user32.SendMessageW(local_edit, WM_SETFONT, local_font, 1)
            cb = WNDPROC(_edit_subclass_proc)
            cb_addr = int(ctypes.cast(cb, ctypes.c_void_p).value or 0)
            ctypes.set_last_error(0)
            prev_proc = int(set_long_ptr(local_edit, GWLP_WNDPROC, cb_addr) or 0)
            sub_err = ctypes.get_last_error()
            if prev_proc == 0 and sub_err != 0:
                user32.DestroyWindow(local_edit)
                user32.DestroyWindow(local_popup)
                if local_font:
                    gdi32.DeleteObject(local_font)
                _diag_state("subclass_edit_failed", sub_err)
                followup_state.mark_closed()
                return
            edit_subclass_cb_ref.clear()
            edit_subclass_cb_ref.append(cb)
            orig_edit_wndproc = prev_proc
            edit_font = local_font
            edit_font_dpi = last_dpi[0]
            followup_popup_hwnd = local_popup
            followup_edit_hwnd = local_edit
        else:
            user32.SetWindowPos(
                followup_popup_hwnd,
                wintypes.HWND(-1),
                sx, sy, sw, sh,
                SWP_SHOWWINDOW | SWP_NOOWNERZORDER,
            )
            user32.SetWindowPos(
                followup_edit_hwnd,
                None,
                6, 2, max(80, sw - 12), max(18, sh - 4),
                SWP_NOZORDER,
            )
            _ensure_edit_font_for_dpi(last_dpi[0])

        if followup_state.draft_text and not _read_edit_text_raw():
            user32.SetWindowTextW(followup_edit_hwnd, followup_state.draft_text)

        user32.ShowWindow(followup_popup_hwnd, SW_SHOW)
        fg_ok = bool(user32.SetForegroundWindow(followup_popup_hwnd))
        user32.SetFocus(followup_edit_hwnd)
        fg_now = int(user32.GetForegroundWindow() or 0)
        foc_now = int(user32.GetFocus() or 0)
        if not fg_ok or fg_now != int(followup_popup_hwnd) or foc_now not in (int(followup_popup_hwnd), int(followup_edit_hwnd)):
            _diag_state("followup_focus_refused", ctypes.get_last_error(), fg_ok=fg_ok)
        followup_state.mark_editing()
        wake_event.set()

    def _top_wnd_proc(hwnd_t: Any, msg_t: int, wparam: Any, lparam: Any) -> int:
        try:
            if msg_t == 0x0021:  # WM_MOUSEACTIVATE
                return 3  # MA_NOACTIVATE
            if msg_t == 0x0084:  # WM_NCHITTEST
                if not top_interactive[0]:
                    return -1  # HTTRANSPARENT
                g = last_top_geom[0]
                if g is None:
                    return -1
                sx = ctypes.c_short(int(lparam) & 0xFFFF).value
                sy = ctypes.c_short((int(lparam) >> 16) & 0xFFFF).value
                lx = sx - g.x
                ly = sy - g.y
                if _point_in_rounded_rect(lx, ly, g.pill_x, g.pill_y, g.pill_x + g.pill_w, g.pill_y + g.pill_h, last_top_radius[0]):
                    return 1  # HTCLIENT
                return -1  # HTTRANSPARENT in shadow margin
            if msg_t == 0x0200:  # WM_MOUSEMOVE
                if not tracking_mouse[0]:
                    tme = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT), TME_LEAVE, hwnd_t, 0)
                    user32.TrackMouseEvent(ctypes.byref(tme))
                    tracking_mouse[0] = True
                lx = ctypes.c_short(int(lparam) & 0xFFFF).value
                ly = ctypes.c_short((int(lparam) >> 16) & 0xFFFF).value
                hit = _hit_test_buttons(lx, ly)
                if hit != hover_id[0]:
                    hover_id[0] = hit
                    wake_event.set()
                user32.SetCursor(cur_hand if hit else cur_arrow)
                return 0
            if msg_t == 0x02A3:  # WM_MOUSELEAVE
                tracking_mouse[0] = False
                if hover_id[0] or (not pressed_id[0]):
                    hover_id[0] = ""
                    wake_event.set()
                return 0
            if msg_t == 0x0201:  # WM_LBUTTONDOWN
                lx = ctypes.c_short(int(lparam) & 0xFFFF).value
                ly = ctypes.c_short((int(lparam) >> 16) & 0xFFFF).value
                hit = _hit_test_buttons(lx, ly)
                if hit:
                    pressed_id[0] = hit
                    user32.SetCapture(hwnd_t)
                    wake_event.set()
                return 0
            if msg_t == 0x0202:  # WM_LBUTTONUP
                if pressed_id[0]:
                    # ReleaseCapture synchronously sends WM_CAPTURECHANGED, which
                    # clears pressed_id before this handler resumes.
                    act = pressed_id[0]
                    pressed_id[0] = ""
                    try:
                        user32.ReleaseCapture()
                    except Exception:
                        pass
                    lx = ctypes.c_short(int(lparam) & 0xFFFF).value
                    ly = ctypes.c_short((int(lparam) >> 16) & 0xFFFF).value
                    hit = _hit_test_buttons(lx, ly)
                    if hit == act:
                        _activate_button(act)
                    wake_event.set()
                return 0
            if msg_t == WM_CAPTURECHANGED:
                if pressed_id[0]:
                    pressed_id[0] = ""
                    wake_event.set()
                return 0
            if msg_t == WM_CANCELMODE:
                if pressed_id[0]:
                    pressed_id[0] = ""
                if int(user32.GetCapture() or 0) == int(hwnd_t):
                    user32.ReleaseCapture()
                wake_event.set()
                return 0
            if msg_t == WM_APP_OPEN_FOLLOWUP:
                _show_followup_popup()
                return 0
            if msg_t == WM_APP_CHECK_FOCUS:
                if followup_state.state == FOLLOWUP_STATE_EDITING and _is_valid_hwnd(followup_popup_hwnd):
                    fg_now = int(user32.GetForegroundWindow() or 0)
                    foc_now = int(user32.GetFocus() or 0)
                    p_int = int(followup_popup_hwnd)
                    e_int = int(followup_edit_hwnd or 0)
                    in_popup = (
                        fg_now in (p_int, e_int)
                        or foc_now in (p_int, e_int)
                        or (foc_now and bool(user32.IsChild(followup_popup_hwnd, foc_now)))
                    )
                    if not in_popup:
                        _hide_followup_popup(preserve_draft=True)
                        wake_event.set()
                return 0
            if msg_t == WM_APP_FOLLOWUP_RESULT:
                _drain_followup_results()
                return 0
            if msg_t == 0x020A:  # WM_MOUSEWHEEL
                if top_interactive[0] and max_scroll_y[0] > 0.5:
                    delta = ctypes.c_short((int(wparam) >> 16) & 0xFFFF).value / 120.0
                    scroll_y[0] = max(0.0, min(max_scroll_y[0], scroll_y[0] - delta * EXPANDED_SCROLL_STEP_PX * last_dpi[0]))
                    scroll_fade[0] = 1.0
                    scroll_active_until[0] = time.monotonic() + 0.9
                    wake_event.set()
                return 0
            if msg_t == WM_KEYDOWN and (int(wparam) & 0xFFFF) == VK_ESCAPE:
                if _is_valid_hwnd(followup_popup_hwnd) and user32.IsWindowVisible(followup_popup_hwnd):
                    _hide_followup_popup(preserve_draft=True)
                elif controller.answer_open:
                    _activate_button("dismiss")
                wake_event.set()
                return 0
            if msg_t == 0x0014:  # WM_ERASEBKGND
                return 1
            if msg_t == 0x0010:  # WM_CLOSE
                user32.DestroyWindow(hwnd_t)
                return 0
            if msg_t == 0x0002:  # WM_DESTROY
                user32.PostQuitMessage(0)
                return 0
        except Exception as exc:
            _diag_state("top_wndproc_exc", ctypes.get_last_error(), exc=type(exc).__name__, msg=int(msg_t))
        return int(user32.DefWindowProcW(hwnd_t, msg_t, wparam, lparam))

    def _bottom_wnd_proc(hwnd_b: Any, msg_b: int, wparam: Any, lparam: Any) -> int:
        try:
            if msg_b == 0x0021:  # WM_MOUSEACTIVATE
                return 3  # MA_NOACTIVATE
            if msg_b == 0x0084:  # WM_NCHITTEST
                return -1  # ALWAYS HTTRANSPARENT
            if msg_b == 0x0014:  # WM_ERASEBKGND
                return 1
        except Exception:
            pass
        return int(user32.DefWindowProcW(hwnd_b, msg_b, wparam, lparam))

    top_wnd_proc_cb = WNDPROC(_top_wnd_proc)
    bottom_wnd_proc_cb = WNDPROC(_bottom_wnd_proc)
    popup_wnd_proc_cb = WNDPROC(_popup_wnd_proc)
    hinst = kernel32.GetModuleHandleW(None)
    cls_name = f"GideonHudPill_{os.getpid()}"
    bottom_cls_name = f"GideonHudBottomPill_{os.getpid()}"
    popup_cls_name = FOLLOWUP_POPUP_CLASS_NAME
    registered_classes: list[str] = []

    for c_name, cb_proc in (
        (cls_name, top_wnd_proc_cb),
        (bottom_cls_name, bottom_wnd_proc_cb),
        (popup_cls_name, popup_wnd_proc_cb),
    ):
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = cb_proc
        wc.hInstance = hinst
        wc.lpszClassName = c_name
        ctypes.set_last_error(0)
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err != ERROR_CLASS_ALREADY_EXISTS:
                raise OSError(f"RegisterClassExW failed for {c_name} (WinError {err})")
        else:
            registered_classes.append(c_name)

    base_ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
    hwnd = user32.CreateWindowExW(
        base_ex,
        cls_name,
        "GIDEON HUD",
        WS_POPUP,
        0, 0, 240, PILL_HEIGHT_PX + SHADOW_PAD_TOP + SHADOW_PAD_BOTTOM,
        None, None, hinst, None,
    )
    if not hwnd:
        raise OSError("CreateWindowExW failed for top HUD")
    hwnd_ref[0] = hwnd

    bottom_hwnd = user32.CreateWindowExW(
        base_ex,
        bottom_cls_name,
        "GIDEON DICTATION PILL",
        WS_POPUP,
        0, 0, COMPACT_BOTTOM_CANVAS_W_PX, COMPACT_BOTTOM_CANVAS_H_PX,
        None, None, hinst, None,
    )
    if not bottom_hwnd:
        raise OSError("CreateWindowExW failed for bottom dictation HUD")

    top_renderer = create_hud_renderer()
    bottom_renderer = create_hud_renderer()
    top_animator = HudSpringAnimator()
    bottom_animator = HudSpringAnimator()
    top_zorder = HudZOrderManager()
    bottom_zorder = HudZOrderManager()
    last_top_sig: Optional[tuple[Any, ...]] = None
    last_bottom_sig: Optional[tuple[Any, ...]] = None

    msg = wintypes.MSG()
    PM_REMOVE = 0x0001

    winmm = None
    timer_period_set = False
    try:
        winmm = ctypes.windll.winmm
        timer_period_set = winmm.timeBeginPeriod(1) == 0
    except Exception:
        timer_period_set = False

    prev_perf = time.perf_counter()
    next_tick = prev_perf
    last_answer_poll_mono = 0.0

    _di_cache_ts = [0.0]
    _di_cache_state = [0, False, False]  # [di_hwnd, di_visible, di_topmost]

    def _apply_zorder(target_hwnd: Any, mgr: HudZOrderManager) -> None:
        now_z = time.monotonic()
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        if (now_z - _di_cache_ts[0]) >= 0.5 or not mgr.is_shown:
            _di_cache_ts[0] = now_z
            di_h = int(user32.FindWindowW("Windhawk.DynamicIslandForWindows", None) or 0)
            di_v = bool(di_h and user32.IsWindowVisible(di_h))
            di_t = bool(di_h and (user32.GetWindowLongW(di_h, GWL_EXSTYLE) & WS_EX_TOPMOST))
            _di_cache_state[0], _di_cache_state[1], _di_cache_state[2] = di_h, di_v, di_t
        di_hwnd, di_visible, di_topmost = _di_cache_state[0], _di_cache_state[1], _di_cache_state[2]
        self_topmost = bool(user32.GetWindowLongW(target_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
        fg_topmost = bool(fg_hwnd and (user32.GetWindowLongW(fg_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST))
        fg_fs = bool(fg_hwnd and fg_hwnd != mgr.last_fg_hwnd and _inline_win32_fullscreen_active())
        should_pos, insert_after, include_show = mgr.plan_show_zorder(
            self_hwnd=int(target_hwnd),
            fg_hwnd=fg_hwnd,
            fg_is_topmost=fg_topmost,
            fg_is_fullscreen=fg_fs,
            self_is_topmost=self_topmost,
            di_hwnd=di_hwnd,
            di_visible=di_visible,
            di_topmost=di_topmost,
        )
        if should_pos:
            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER
            if include_show:
                flags |= SWP_SHOWWINDOW
            user32.SetWindowPos(target_hwnd, wintypes.HWND(insert_after), 0, 0, 0, 0, flags)

    try:
        while not stop_event.is_set():
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                if msg.message == 0x0012:  # WM_QUIT
                    stop_event.set()
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))

            if stop_event.is_set():
                break

            if controller.should_exit_for_parent():
                break

            now_mono = time.monotonic()
            if (now_mono - last_pipe_rx_mono[0]) >= 1.0:
                payload = watcher.poll()
                if payload is not None:
                    controller.ingest_payload(payload)
            if (now_mono - last_answer_poll_mono) >= 0.15:
                last_answer_poll_mono = now_mono
                controller.poll_answer_file()

            now_perf = time.perf_counter()
            dt = max(0.001, min(0.10, now_perf - prev_perf))
            prev_perf = now_perf

            # Update scrollbar fade timer
            if scroll_fade[0] > 0.0 and now_mono > scroll_active_until[0]:
                scroll_fade[0] = max(0.0, scroll_fade[0] - dt / 0.35)

            raw_model = controller.step()
            _drain_followup_results()
            ans_open, ans_doc_live, _dom_key, ans_accent, ans_badge, _ans_bus_rev, ans_doc_rev = controller.answer_snapshot()
            if ans_open and ans_doc_live is not None and top_interactive[0]:
                left_down = bool(user32.GetAsyncKeyState(1) & 0x8000)
                pt = wintypes.POINT()
                g = last_top_geom[0]
                if g and user32.GetCursorPos(ctypes.byref(pt)):
                    inside = _point_in_rounded_rect(
                        pt.x - g.x, pt.y - g.y, g.pill_x, g.pill_y,
                        g.pill_x + g.pill_w, g.pill_y + g.pill_h, last_top_radius[0])
                    if (inside or pressed_id[0] or followup_state.state != FOLLOWUP_STATE_CLOSED
                            or ans_doc_rev != last_answer_doc_rev[0]
                            or raw_model.state in {"listening", "transcribing", "thinking"}):
                        last_card_activity = now_mono
                    elif (left_down and not left_was_down) or now_mono - last_card_activity >= 30.0:
                        _activate_button("dismiss")
                        ans_open = False
                left_was_down = left_down
            else:
                last_card_activity = now_mono
                left_was_down = bool(ans_open and user32.GetAsyncKeyState(1) & 0x8000)
            if ans_doc_live is not None:
                last_active_exp_doc[0] = ans_doc_live
            ans_doc = ans_doc_live if (ans_open or top_animator.expand_t > 0.002) else (last_active_exp_doc[0] if top_animator.is_expanding else None)

            lifecycle_active = bool(raw_model.visible or ans_open or top_animator.is_expanding or top_zorder.is_shown)
            if not anchor_locked[0] or not lifecycle_active:
                mon_r, work_r = _get_monitor_rects_for_hwnd(user32)
                dpi_now = float(user32.GetDpiForWindow(hwnd) or 96) / 96.0 if hasattr(user32, "GetDpiForWindow") else 1.0
                anchor_mon_rect[0] = mon_r
                anchor_work_rect[0] = work_r
                anchor_dpi[0] = dpi_now
                if lifecycle_active:
                    anchor_locked[0] = True
            dpi = anchor_dpi[0]
            last_dpi[0] = dpi
            top_rect = anchor_mon_rect[0]
            work_rect = anchor_work_rect[0]

            is_compact_style = (normalize_hud_style(raw_model.hud_style) == HUD_STYLE_COMPACT_BOTTOM)
            error_fallback_bottom = bool(
                is_compact_style
                and _is_dictation_model(raw_model)
                and _is_readable_dictation_error(raw_model)
                and ans_open
            )
            route_to_bottom = _use_compact_bottom_style(raw_model) or error_fallback_bottom
            if route_to_bottom:
                bottom_raw = replace(
                    raw_model,
                    bottom_error_fallback=error_fallback_bottom,
                    hud_style=HUD_STYLE_COMPACT_BOTTOM,
                )
                top_raw = replace(
                    raw_model,
                    visible=False,
                    opacity=0.0,
                    state="idle",
                    dictation_mode="",
                    show_bars=False,
                    show_pulse_dot=False,
                    hud_style=HUD_STYLE_PLASMA,
                )
            else:
                bottom_raw = replace(
                    raw_model,
                    visible=False,
                    opacity=0.0,
                    state="idle",
                    dictation_mode="",
                    show_bars=False,
                    show_pulse_dot=False,
                    hud_style=HUD_STYLE_COMPACT_BOTTOM,
                )
                top_raw = replace(raw_model, hud_style=HUD_STYLE_PLASMA)

            if ans_doc is not None and (ans_doc.answer_id != last_answer_id[0] or (ans_open and ans_doc_rev != last_answer_doc_rev[0])):
                if ans_doc.answer_id != last_answer_id[0]:
                    _hide_followup_popup(preserve_draft=False)
                    followup_state.invalidate_for_new_answer()
                    scroll_y[0] = 0.0
                    scroll_fade[0] = 0.0
                    copied_flash_until[0] = 0.0
                last_answer_id[0] = ans_doc.answer_id
                last_answer_doc_rev[0] = ans_doc_rev

            compact_target_w = compute_target_pill_width(top_raw, top_rect, dpi_scale=dpi)
            prev_display_w = float(top_animator.current_width) if top_animator.current_width is not None else float(compact_target_w)
            top_model_compact = top_animator.update(top_raw, float(compact_target_w), dt, dpi_scale=dpi)
            if ans_doc is not None and (ans_open or top_animator.expand_t > 0.002 or abs(top_animator.expand_t_vel) > 0.01) and _PILLOW_AVAILABLE:
                exp_pw, exp_ph, exp_max_scroll_hint = compute_expanded_card_size(ans_doc, work_rect, dpi_scale=dpi)
                if top_animator.expand_w is None:
                    top_animator.expand_w = prev_display_w
                    top_animator.expand_h = float(round(PILL_HEIGHT_PX * dpi))
                    expand_return_w[0] = prev_display_w
                    try:
                        pad_x_r = int(round(SHADOW_PAD_X * dpi))
                        pad_t_r = int(round(SHADOW_PAD_TOP * dpi))
                        pad_b_r = int(round(SHADOW_PAD_BOTTOM * dpi))
                        top_renderer._ensure_dib(exp_pw + 2 * pad_x_r, exp_ph + pad_t_r + pad_b_r)
                    except Exception:
                        pass
                ret_w = expand_return_w[0] if expand_return_w[0] is not None else float(compact_target_w)
                cur_ew, cur_eh, cur_et = top_animator.update_expand(
                    want_expanded=ans_open,
                    compact_w=ret_w,
                    compact_h=float(round(PILL_HEIGHT_PX * dpi)),
                    expanded_w=float(exp_pw),
                    expanded_h=float(exp_ph),
                    dt=dt,
                )
                exp_size_hint: Optional[tuple[int, int, float]] = (exp_pw, exp_ph, exp_max_scroll_hint)
            else:
                cur_ew, cur_eh, cur_et = (float(compact_target_w), float(round(PILL_HEIGHT_PX * dpi)), 0.0)
                exp_size_hint = None
                if (not ans_open) and top_animator.expand_t <= 0.002 and abs(top_animator.expand_t_vel) <= 0.01:
                    top_animator.reset_expand()
                    expand_return_w[0] = None
                    last_active_exp_doc[0] = None
            cur_expand_t[0] = cur_et

            want_interactive = bool(ans_open and ans_doc is not None and cur_et > EXPANDED_INTERACTIVE_T and _PILLOW_AVAILABLE)
            if want_interactive != top_interactive[0]:
                top_interactive[0] = want_interactive
                _set_click_through(hwnd, not want_interactive)
                if not want_interactive:
                    if int(user32.GetCapture() or 0) == int(hwnd):
                        user32.ReleaseCapture()
                    _hide_followup_popup(preserve_draft=True)
                    hover_id[0] = ""
                    pressed_id[0] = ""

            show_expanded = bool(
                _PILLOW_AVAILABLE
                and ans_doc is not None
                and (ans_open or cur_et > 0.002)
                and not raw_model.suppressed_fullscreen
            )
            if show_expanded and ans_doc is not None:
                if not top_zorder.is_shown:
                    controller.refresh_y_offset()
                copied_flash = 1.0 if now_mono < copied_flash_until[0] else 0.0
                show_stop = bool(answer_view_win._has_active_circle_attachment(ans_doc))
                is_steady_hdr = (
                    str(getattr(ans_doc, "domain", "") or "").strip().lower() == "codex"
                    or float(top_animator.audio_level) <= 0.05
                )
                header_animates = (not is_steady_hdr) or (cur_et < 0.998)
                fu_status = followup_state.status_text
                fu_err = followup_state.status_is_error
                exp_sig = (
                    "expanded",
                    ans_doc.answer_id,
                    ans_doc_rev,
                    ans_accent,
                    ans_badge,
                    work_rect,
                    controller.y_offset,
                    int(round(cur_ew)),
                    int(round(cur_eh)),
                    round(cur_et, 3),
                    round(scroll_y[0], 1),
                    round(scroll_fade[0], 2),
                    hover_id[0],
                    pressed_id[0],
                    copied_flash > 0.0,
                    show_stop,
                    fu_status,
                    fu_err,
                    round(top_animator.audio_level, 2),
                    round(top_animator.plasma_phase, 2) if header_animates else None,
                    round(dpi, 2),
                )
                if (not top_zorder.is_shown) or (exp_sig != last_top_sig):
                    exp_img, exp_hb, exp_max_scroll = _render_expanded_answer_impl(
                        ans_doc,
                        accent_hex=ans_accent,
                        badge_text=ans_badge,
                        expand_t=cur_et,
                        current_pill_w=cur_ew,
                        current_pill_h=cur_eh,
                        scroll_y=scroll_y[0],
                        scroll_fade=scroll_fade[0],
                        hover_id=hover_id[0],
                        pressed_id=pressed_id[0],
                        show_followup=True,
                        show_stop=show_stop,
                        followup_status=fu_status,
                        followup_status_error=fu_err,
                        copied_flash=copied_flash,
                        audio_level=top_animator.audio_level,
                        phase=top_animator.plasma_phase,
                        dpi_scale=dpi,
                        screen_rect=work_rect,
                        final_size_hint=exp_size_hint,
                    )
                    pad_x = int(round(SHADOW_PAD_X * dpi))
                    pad_top = int(round(SHADOW_PAD_TOP * dpi))
                    pad_bot = int(round(SHADOW_PAD_BOTTOM * dpi))
                    vis_pw = max(1, exp_img.width - 2 * pad_x)
                    vis_ph = max(1, exp_img.height - pad_top - pad_bot)
                    eg = compute_expanded_geometry(
                        vis_pw, vis_ph, work_rect, y_offset=controller.y_offset, dpi_scale=dpi
                    )
                    top_renderer.render_image_to_hwnd(hwnd, eg, exp_img, master_alpha=255)
                    if top_renderer.last_present_ok:
                        max_scroll_y[0] = exp_max_scroll
                        scroll_y[0] = max(0.0, min(exp_max_scroll, scroll_y[0]))
                        expanded_hitboxes[0] = exp_hb
                        last_top_geom[0] = eg
                        last_top_radius[0] = (EXPANDED_RADIUS_START_PX + (EXPANDED_RADIUS_END_PX - EXPANDED_RADIUS_START_PX) * cur_et) * dpi
                        last_top_sig = exp_sig
                        _reposition_followup_popup()
                _apply_zorder(hwnd, top_zorder)
            elif top_model_compact.visible and top_model_compact.opacity > 0.01:
                if not top_zorder.is_shown:
                    controller.refresh_y_offset()
                geom = compute_pill_geometry(top_model_compact, top_rect, y_offset=controller.y_offset, dpi_scale=dpi)
                top_sig = _hud_visual_signature(geom, top_model_compact)
                if (not top_zorder.is_shown) or (top_sig != last_top_sig):
                    top_renderer.render_to_hwnd(hwnd, geom, top_model_compact, morphing=top_animator.is_width_morphing)
                    if top_renderer.last_present_ok:
                        last_top_geom[0] = geom
                        last_top_sig = top_sig
                _apply_zorder(hwnd, top_zorder)
            else:
                if top_zorder.is_shown:
                    _hide_followup_popup(preserve_draft=True)
                    user32.ShowWindow(hwnd, SW_HIDE)
                    top_zorder.mark_hidden()
                    last_top_sig = None

            b_dpi = float(user32.GetDpiForWindow(bottom_hwnd) or 96) / 96.0 if hasattr(user32, "GetDpiForWindow") else dpi
            b_target_w = compute_target_pill_width(bottom_raw, work_rect, dpi_scale=b_dpi)
            bottom_model = bottom_animator.update(bottom_raw, float(b_target_w), dt, dpi_scale=b_dpi)
            if bottom_model.visible and bottom_model.opacity > 0.01 and _use_compact_bottom_style(bottom_model):
                b_geom = compute_pill_geometry(bottom_model, work_rect, y_offset=controller.y_offset, dpi_scale=b_dpi)
                b_sig = _hud_visual_signature(b_geom, bottom_model)
                if (not bottom_zorder.is_shown) or (b_sig != last_bottom_sig):
                    bottom_renderer.render_to_hwnd(bottom_hwnd, b_geom, bottom_model, morphing=bottom_animator.is_width_morphing)
                    if bottom_renderer.last_present_ok:
                        last_bottom_sig = b_sig
                _apply_zorder(bottom_hwnd, bottom_zorder)
            else:
                if bottom_zorder.is_shown:
                    user32.ShowWindow(bottom_hwnd, SW_HIDE)
                    bottom_zorder.mark_hidden()
                    last_bottom_sig = None

            expanded_needs_frames = bool(
                show_expanded
                and (
                    cur_et < 0.998
                    or (top_animator.is_expanding and not ans_open)
                    or (ans_doc is not None and str(getattr(ans_doc, "domain", "") or "").strip().lower() != "codex" and float(top_animator.audio_level) >= 0.05)
                )
            )
            active_loop = (
                top_model_compact.visible
                or bottom_model.visible
                or expanded_needs_frames
                or top_animator.is_animating
                or bottom_animator.is_animating
                or scroll_fade[0] > 0.01
                or (now_mono < copied_flash_until[0])
            )
            interval = ACTIVE_POLL_INTERVAL_S if active_loop else IDLE_POLL_INTERVAL_S
            next_tick += interval
            after_perf = time.perf_counter()
            if next_tick < after_perf or (next_tick - after_perf) > interval * 1.5:
                next_tick = after_perf + interval
            sleep_s = next_tick - after_perf
            if sleep_s > 0.0005:
                if wake_event.wait(sleep_s):
                    wake_event.clear()
                    next_tick = time.perf_counter()
    except KeyboardInterrupt:
        pass
    finally:
        if timer_period_set and winmm is not None:
            try:
                winmm.timeEndPeriod(1)
            except Exception:
                pass
        stop_event.set()
        if pipe_thread is not None:
            pipe_thread.join(timeout=0.5)
        _destroy_followup_controls()
        for h_win in (bottom_hwnd, hwnd):
            if _is_valid_hwnd(h_win):
                try:
                    user32.DestroyWindow(h_win)
                except Exception:
                    pass
        if dark_brush:
            try:
                gdi32.DeleteObject(dark_brush)
            except Exception:
                pass
        for c_name in reversed(registered_classes):
            try:
                user32.UnregisterClassW(c_name, hinst)
            except Exception:
                pass
        top_renderer.close()
        bottom_renderer.close()

    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="GIDEON Native Top-Center Pill HUD")
    p.add_argument("--parent-pid", type=int, default=None, help="Exit automatically when parent Gideon PID exits")
    p.add_argument("--state-file", type=Path, default=None, help="Path to state.json")
    p.add_argument("--pipe", type=str, default=DEFAULT_PIPE_NAME, help="Named Pipe for push state updates")
    p.add_argument("--no-pipe", action="store_true", help="Disable Named Pipe listener and poll state.json only")
    p.add_argument("--y-offset", type=int, default=None, help="Top Y offset in px (default: 58 w/ Dynamic Island, else 14)")
    p.add_argument("--idle-hold", type=float, default=None, help="Seconds to hold after speaking/activity before fading")
    p.add_argument("--hud-style", type=str, default=None, help="HUD style: plasma (default) or compact_bottom / wispr")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    return run_hud_loop(
        state_file=args.state_file,
        pipe_name=None if args.no_pipe else args.pipe,
        parent_pid=args.parent_pid,
        y_offset=args.y_offset,
        idle_hold_s=args.idle_hold,
        hud_style=args.hud_style,
    )


if __name__ == "__main__":
    raise SystemExit(main())
