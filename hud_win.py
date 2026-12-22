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
import json
import math
import os
from pathlib import Path
import re
import struct
import sys
import threading
import time
from typing import Any, Callable, Optional

from hud_status_win import (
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

COMPACT_BOTTOM_LISTEN_H_PX = 34
COMPACT_BOTTOM_PROC_H_PX = 24
COMPACT_BOTTOM_ACK_H_PX = 28
COMPACT_BOTTOM_LISTEN_MIN_W_PX = 168
COMPACT_BOTTOM_PROC_MIN_W_PX = 116
COMPACT_BOTTOM_ACK_MIN_W_PX = 88
COMPACT_BOTTOM_MAX_W_PX = 420
COMPACT_BOTTOM_PROC_MAX_W_PX = 240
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

    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        err = kernel32.GetLastError()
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
        user32 = ctypes.windll.user32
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


def _is_compact_bottom(model: HudRenderModel) -> bool:
    return normalize_hud_style(getattr(model, "hud_style", HUD_STYLE_PLASMA)) == HUD_STYLE_COMPACT_BOTTOM


def _compact_bottom_phase(model: HudRenderModel) -> str:
    """Classify a model for ``compact_bottom`` layout: ``listening``, ``processing``, or ``ack``."""
    dm = _effective_dictation_mode(model)
    p_low = (model.primary_text or "").strip().lower()
    if dm in ("pasted", "copied", "audio saved", "copy failed", "audio failed", "needs attention", "mic stalled"):
        return "ack"
    if p_low in ("pasted", "copied", "audio saved", "copy failed", "audio failed", "needs attention", "mic stalled"):
        return "ack"
    if model.state == "error" or model.motion_kind == "error":
        return "ack"
    if (
        dm in ("stopping", "cleaning up", "recovering", "retrying", "live stalled")
        or model.motion_kind == "indeterminate"
        or p_low.startswith(("finalizing", "transcribing recorded", "cleaning up", "pasting"))
    ):
        return "processing"
    if dm in ("held", "locked") or model.state in ("listening", "transcribing"):
        return "listening"
    if model.state == "thinking":
        return "processing"
    return "ack"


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

    @property
    def is_width_morphing(self) -> bool:
        if self.current_width is None or self.target_width is None:
            return False
        return abs(self.current_width - self.target_width) > 0.75

    @property
    def is_animating(self) -> bool:
        return (
            self._was_visible
            or self.opacity > 0.01
            or self.is_width_morphing
            or (0.0 <= self.ignite_t < 1.0)
        )

    def reset(self) -> None:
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

    def update(
        self,
        model: HudRenderModel,
        target_pill_w: float,
        dt: float,
        dpi_scale: float = 1.0,
    ) -> HudRenderModel:
        dt = max(0.0, min(0.10, float(dt)))

        if model.suppressed_fullscreen:
            self.reset()
            return model

        want_visible = bool(model.visible and model.opacity > 0.01)
        if want_visible:
            self._last_active_model = model

        base = model if want_visible else (self._last_active_model or model)
        model_is_dictation = _is_dictation_model(model)
        is_dictation = _is_dictation_model(base)
        is_compact_bottom = _is_compact_bottom(model)
        if want_visible and not self._was_visible:
            self.current_width = float(target_pill_w)
            self.width_vel = 0.0
            self.target_width = float(target_pill_w)
            self.slide_y = 0.0 if (model_is_dictation or is_compact_bottom) else -10.0
            self.slide_vel = 0.0
            self.opacity = 0.0
            self.ignite_t = -1.0 if (model_is_dictation or is_compact_bottom) else 0.0
            self._prev_state = model.state
            self._was_visible = True
        elif want_visible:
            if model_is_dictation or is_compact_bottom:
                self.ignite_t = -1.0
                self._prev_state = model.state
            elif model.state != self._prev_state and model.state in ("listening", "transcribing", "thinking", "speaking", "error"):
                self.ignite_t = 0.0
                self._prev_state = model.state
            # Ignore 1px live STT jitter while listening/transcribing once width has settled.
            if (
                base.state in ("listening", "transcribing")
                and self.target_width is not None
                and not self.is_width_morphing
                and abs(float(target_pill_w) - self.target_width) <= 1.0
            ):
                pass
            else:
                self.target_width = float(target_pill_w)

        if not self._was_visible:
            return model

        exiting = (not want_visible) or (model.state == "idle" and model.opacity < 0.999)
        target_slide = 0.0 if (is_dictation or _is_compact_bottom(base)) else (-8.0 if exiting else 0.0)
        target_opacity = 0.0 if not want_visible else float(model.opacity)
        appear_fade_s = DICTATION_APPEAR_FADE_S if is_dictation else DEFAULT_APPEAR_FADE_S
        exit_fade_s = DICTATION_FADE_S if is_dictation else DEFAULT_FADE_S

        if dt > 0.0:
            if target_opacity > self.opacity:
                self.opacity = min(target_opacity, self.opacity + dt / appear_fade_s)
            elif target_opacity < self.opacity:
                # Track controller fade cleanly or step down smoothly
                self.opacity = max(target_opacity, self.opacity - dt / exit_fade_s)

            if self.current_width is not None and self.target_width is not None:
                self.current_width, self.width_vel = _step_critically_damped_spring(
                    self.current_width,
                    self.width_vel,
                    self.target_width,
                    dt,
                    omega=18.0,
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
        scale = max(0.75, min(2.5, float(dpi_scale)))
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
        if not still_visible and not want_visible:
            self.reset()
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


def resolve_font_path(candidates: tuple[str, ...]) -> Optional[Path]:
    """Locate the first existing font file from ``candidates`` across Windows font dirs."""
    search_dirs = _font_search_dirs()
    for name in candidates:
        for base_dir in search_dirs:
            candidate = base_dir / name
            if candidate.is_file():
                return candidate
    return None


@lru_cache(maxsize=16)
def _load_pil_font(kind: str, pixel_size: int) -> Any:
    """Load and cache a Pillow FreeType/OpenType font at ``pixel_size`` px."""
    if not _PILLOW_AVAILABLE:
        return None
    candidates = _PRIMARY_FONT_CANDIDATES if kind == "primary" else _BADGE_FONT_CANDIDATES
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

    if _is_compact_bottom(model):
        phase_kind = _compact_bottom_phase(model)
        max_allowed = max(int(round(116 * scale)), mon_w - int(round(36 * scale)))
        if phase_kind == "listening":
            min_w = int(round(COMPACT_BOTTOM_LISTEN_MIN_W_PX * scale))
            max_w = min(int(round(COMPACT_BOTTOM_MAX_W_PX * scale)), max_allowed)
            bars_w = (12.0 + 34.0 + 8.0) * scale
            glyph_w = 15.0 * scale
            lbl_text = model.primary_text or ("Recording · Locked" if model.listen_locked else "Recording")
            lbl_w = _measure_text_width(lbl_text, "primary", COMPACT_BOTTOM_LISTEN_FONT_PX * scale)
            sub_chip = _compact_bottom_substatus_chip(model)
            sub_w = (
                (_measure_text_width(sub_chip, "badge", COMPACT_BOTTOM_CHIP_FONT_PX * scale) + 16.0 * scale)
                if sub_chip
                else 0.0
            )
            dest = (model.destination_app or "").strip()
            dest_w = (
                (_measure_text_width(dest, "badge", COMPACT_BOTTOM_CHIP_FONT_PX * scale) + 16.0 * scale)
                if dest
                else 0.0
            )
            needed_w = int(math.ceil(bars_w + glyph_w + lbl_w + sub_w + dest_w + 16.0 * scale))
            return max(min_w, min(max_w, needed_w))
        if phase_kind == "processing":
            min_w = int(round(COMPACT_BOTTOM_PROC_MIN_W_PX * scale))
            max_w = min(int(round(COMPACT_BOTTOM_PROC_MAX_W_PX * scale)), max_allowed)
            lbl_text = model.primary_text or "Processing"
            if _compact_bottom_cloud_chip(model) and "· cloud" in lbl_text.lower():
                lbl_text = re.sub(r"\s*·\s*cloud\b", "", lbl_text, flags=re.IGNORECASE).strip() or "Cleaning up"
            lbl_w = _measure_text_width(lbl_text, "primary", COMPACT_BOTTOM_PROC_FONT_PX * scale)
            cloud_w = (
                (_measure_text_width("CLOUD", "badge", COMPACT_BOTTOM_CHIP_FONT_PX * scale) + 16.0 * scale)
                if _compact_bottom_cloud_chip(model)
                else 0.0
            )
            ind_w = 24.0 * scale
            needed_w = int(math.ceil(ind_w + lbl_w + cloud_w + 20.0 * scale))
            return max(min_w, min(max_w, needed_w))
        # ack — tight, symmetric around icon + label (+ optional destination chip)
        min_w = int(round(COMPACT_BOTTOM_ACK_MIN_W_PX * scale))
        max_w = min(int(round(COMPACT_BOTTOM_MAX_W_PX * scale)), max_allowed)
        lbl_text = model.primary_text or "Done"
        lbl_w = _measure_text_width(lbl_text, "primary", COMPACT_BOTTOM_ACK_FONT_PX * scale)
        dest = (model.destination_app or "").strip() if lbl_text.lower().startswith("pasted") else ""
        dest_w = (
            (_measure_text_width(dest, "badge", COMPACT_BOTTOM_CHIP_FONT_PX * scale) + 16.0 * scale)
            if dest
            else 0.0
        )
        needed_w = int(math.ceil(26.0 * scale + lbl_w + dest_w + 16.0 * scale))
        return max(min_w, min(max_w, needed_w))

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

    if _is_compact_bottom(model):
        phase_kind = _compact_bottom_phase(model)
        if phase_kind == "listening":
            pill_h = int(round(COMPACT_BOTTOM_LISTEN_H_PX * scale))
            min_pill_w = int(round(COMPACT_BOTTOM_LISTEN_MIN_W_PX * scale))
            max_pill_w = min(int(round(COMPACT_BOTTOM_MAX_W_PX * scale)), max(min_pill_w, mon_w - int(round(36 * scale))))
        elif phase_kind == "processing":
            pill_h = int(round(COMPACT_BOTTOM_PROC_H_PX * scale))
            min_pill_w = int(round(COMPACT_BOTTOM_PROC_MIN_W_PX * scale))
            max_pill_w = min(int(round(COMPACT_BOTTOM_PROC_MAX_W_PX * scale)), max(min_pill_w, mon_w - int(round(36 * scale))))
        else:
            pill_h = int(round(COMPACT_BOTTOM_ACK_H_PX * scale))
            min_pill_w = int(round(COMPACT_BOTTOM_ACK_MIN_W_PX * scale))
            max_pill_w = min(int(round(COMPACT_BOTTOM_MAX_W_PX * scale)), max(min_pill_w, mon_w - int(round(36 * scale))))

        if model.pill_width_override is not None:
            pill_w = max(min_pill_w, min(max_pill_w, int(model.pill_width_override)))
        else:
            pill_w = compute_target_pill_width(model, screen_rect, dpi_scale=dpi_scale)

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
        self._lock = threading.Lock()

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
            if snap.ts > 0.0 and prev_snap.ts > 0.0 and (snap.ts + 1e-6) < prev_snap.ts:
                return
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
            if snap.state != "idle":
                self._display_snapshot = snap
                self._has_shown_active = True
                self._idle_since = None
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
                    if snap.engine == "dictation" and snap.detail.lower() in {"pasted", "copied"}:
                        self._display_snapshot = snap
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
            is_locked = bool(
                (snap.activity is not None and snap.activity.locked)
                or "locked" in snap.detail.lower()
            )
            base_lbl = "Recording · Locked" if is_locked else "Recording"
            elapsed_txt = format_capture_elapsed(snap.elapsed_s)
            primary_lbl = f"{base_lbl} · {elapsed_txt}" if elapsed_txt else base_lbl
            sub = _dictation_stream_substatus(snap)
            badge = sub.upper() if sub else (secondary or "DICTATE")
            return (primary_lbl, badge)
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
                elapsed_txt = format_capture_elapsed(snap.elapsed_s)
                if elapsed_txt:
                    primary_lbl = f"{primary_lbl} · {elapsed_txt}"
                sub = _dictation_stream_substatus(snap)
                if sub:
                    badge = sub.upper()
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
                if display_dict_mode == "pasted":
                    if not self._explicit_idle_hold:
                        effective_hold_s = DICTATION_PASTED_HOLD_S
                    if not self._explicit_fade:
                        effective_fade_s = DICTATION_FADE_S
                elif display_dict_mode == "copied":
                    if not self._explicit_idle_hold:
                        effective_hold_s = DICTATION_COPIED_HOLD_S
                    if not self._explicit_fade:
                        effective_fade_s = DICTATION_FADE_S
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
        kernel32 = ctypes.windll.kernel32
        GENERIC_READ = 0x80000000
        OPEN_EXISTING = 3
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
            pending = b""
            try:
                while not self.stop_event.is_set():
                    ok = kernel32.ReadFile(handle, buf, 4096, ctypes.byref(read_bytes), None)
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


def _render_compact_bottom_image(
    model: HudRenderModel,
    width: int,
    height: int,
    dpi_scale: Optional[float] = None,
) -> Any:
    """Render the Wispr Flow-style compact bottom-centre pill on demand (zero extra idle cache).

    Three distinct states:
      - ``listening``: expanded pill with responsive waveform bars, lock/mic glyph,
        elapsed/status label, quiet retry sub-status chip, and optional ``destination_app`` tag.
      - ``processing``: sleek thinner pill with smooth indeterminate shimmer sweep
        (never invented percentages!), spark glyph for cleanup, and explicit ``CLOUD`` chip.
      - ``ack``: brief crisp confirmation pill (``Pasted``, ``Copied``, ``Needs attention``, etc.).
    """
    w = max(32, int(width))
    h = max(24, int(height))
    phase_kind = _compact_bottom_phase(model)
    canon_pill_h = (
        COMPACT_BOTTOM_LISTEN_H_PX
        if phase_kind == "listening"
        else (COMPACT_BOTTOM_PROC_H_PX if phase_kind == "processing" else COMPACT_BOTTOM_ACK_H_PX)
    )
    if dpi_scale is not None:
        scale = max(0.75, min(2.5, float(dpi_scale)))
    else:
        scale = max(0.75, min(2.5, h / float(canon_pill_h + SHADOW_PAD_TOP + SHADOW_PAD_BOTTOM)))

    ss = 2
    w2, h2 = w * ss, h * ss
    pad_x = SHADOW_PAD_X * scale
    pad_top = SHADOW_PAD_TOP * scale
    pad_bottom = SHADOW_PAD_BOTTOM * scale
    px0 = int(round(pad_x * ss))
    py0 = int(round(pad_top * ss))
    px1 = int(round((float(w) - pad_x) * ss))
    py1 = int(round((float(h) - pad_bottom) * ss))
    pw2 = max(24, px1 - px0)
    ph2 = max(16, py1 - py0)
    radius = max(4, ph2 // 2)
    cy = float(py0) + ph2 * 0.5
    unit = scale * ss

    ar, ag, ab = hex_to_rgb(model.accent_hex)
    canvas = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))

    # Soft grounded drop shadow
    shadow = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    dy = int(round(2.5 * unit))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (px0, py0 + dy, px1, py1 + dy),
        radius=radius,
        fill=(0, 0, 0, 145),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(2.0, 5.5 * scale)))
    canvas = Image.alpha_composite(canvas, shadow)

    # Clean matte obsidian capsule (zero neon blobs, zero smeared ellipses)
    pill_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    pill_draw = ImageDraw.Draw(pill_layer)
    pill_draw.rounded_rectangle((px0, py0, px1, py1), radius=radius, fill=(11, 11, 14, 248))

    fg_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    fg_draw = ImageDraw.Draw(fg_layer)
    # Razor-crisp 1px hairline border matching the top HUD's obsidian craft
    fg_draw.rounded_rectangle(
        (px0, py0, px1, py1),
        radius=radius,
        outline=(255, 255, 255, 34),
        width=1,
    )
    # Subtle top interior hairline sheen (1px, clean glass edge)
    fg_draw.line(
        (px0 + radius, py0 + 1, px1 - radius, py0 + 1),
        fill=(255, 255, 255, 24),
        width=1,
    )

    chip_font = _load_pil_font("badge", max(8, int(round(COMPACT_BOTTOM_CHIP_FONT_PX * unit))))

    def _draw_chip_right(text: str, edge_right: float, rgb: tuple[int, int, int], *, subtle: bool = False) -> float:
        cr, cg, cb = rgb
        tw = float(chip_font.getlength(text)) if hasattr(chip_font, "getlength") else len(text) * 6.0 * unit
        cw = tw + 11.0 * unit
        ch = min(float(ph2) - 9.0 * unit, 16.0 * unit)
        bx1 = edge_right
        bx0 = bx1 - cw
        by0 = cy - ch * 0.5
        by1 = cy + ch * 0.5
        fill_a = 18 if subtle else 30
        out_a = 42 if subtle else 86
        fg_draw.rounded_rectangle(
            (int(round(bx0)), int(round(by0)), int(round(bx1)), int(round(by1))),
            radius=max(3, int(round(ch * 0.5))),
            fill=(cr, cg, cb, fill_a),
            outline=(cr, cg, cb, out_a),
            width=1,
        )
        fg_draw.text(
            ((bx0 + bx1) * 0.5, cy),
            text,
            font=chip_font,
            fill=(min(255, cr + 75), min(255, cg + 75), min(255, cb + 75), 240),
            anchor="mm",
        )
        return bx0 - 5.0 * unit

    right_cursor = float(px1) - 10.0 * unit

    if phase_kind == "listening":
        # Crisp 9-bar Wispr-style clean white/lavender equalizer (no neon smear behind it)
        bars_left = float(px0) + 12.0 * unit
        n_bars = 9
        bar_w = max(2.0, 2.0 * unit)
        bar_step = 3.7 * unit
        max_bar_h = float(ph2) * 0.56
        min_bar_h = 2.6 * unit
        level = max(0.0, min(1.0, float(model.audio_level)))
        kick = max(0.0, min(1.0, float(model.kick)))
        ph = float(model.phase)
        for i in range(n_bars):
            env = math.sin(math.pi * (i + 0.65) / float(n_bars + 0.3))
            if level >= 0.01:
                ripple = 0.52 + 0.48 * math.sin(ph * 3.4 + i * 0.85)
                bar_h = min_bar_h + (max_bar_h - min_bar_h) * min(1.0, env * (level * (0.72 + 0.55 * ripple) + 0.22 * kick))
                # Pure crisp off-white blended lightly toward accent
                br = int(round(244 * 0.72 + ar * 0.28))
                bg_c = int(round(246 * 0.72 + ag * 0.28))
                bb = int(round(252 * 0.72 + ab * 0.28))
                alpha_b = 248
            else:
                bar_h = min_bar_h
                br, bg_c, bb = 160, 168, 182
                alpha_b = 140
            bx = bars_left + i * bar_step
            fg_draw.rounded_rectangle(
                (int(round(bx)), int(round(cy - bar_h * 0.5)), int(round(bx + bar_w)), int(round(cy + bar_h * 0.5))),
                radius=max(1, int(round(bar_w * 0.5))),
                fill=(br, bg_c, bb, alpha_b),
            )

        cursor_x = bars_left + n_bars * bar_step + 7.0 * unit
        dest_app = (model.destination_app or "").strip()
        if dest_app:
            right_cursor = _draw_chip_right(dest_app, right_cursor, (148, 163, 184), subtle=True)
        sub_chip = _compact_bottom_substatus_chip(model)
        if sub_chip:
            right_cursor = _draw_chip_right(sub_chip, right_cursor, (234, 179, 8), subtle=False)

        glyph_mode = "locked" if (model.listen_locked or model.dictation_mode == "locked" or model.glyph_kind == "lock") else "mic"
        _draw_dictation_glyph_pil(fg_draw, cursor_x + 5.0 * unit, cy, 0.68 * unit, glyph_mode)
        cursor_x += 14.0 * unit

        lbl_font = _load_pil_font("primary", max(10, int(round(COMPACT_BOTTOM_LISTEN_FONT_PX * unit))))
        lbl_text = model.primary_text or ("Recording · Locked" if glyph_mode == "locked" else "Recording")
        avail_w = max(16.0, right_cursor - cursor_x)
        fitted = _ellipsize_to_width(lbl_text, lbl_font, avail_w)
        if fitted:
            fg_draw.text((cursor_x, cy), fitted, font=lbl_font, fill=(246, 248, 252, 246), anchor="lm")

    elif phase_kind == "processing":
        lbl_text = model.primary_text or "Processing"
        show_cloud = _compact_bottom_cloud_chip(model)
        if show_cloud:
            if "· cloud" in lbl_text.lower():
                lbl_text = re.sub(r"\s*·\s*cloud\b", "", lbl_text, flags=re.IGNORECASE).strip() or "Cleaning up"
            right_cursor = _draw_chip_right("CLOUD", right_cursor, (125, 211, 252), subtle=False)

        cursor_x = float(px0) + 11.0 * unit
        is_cleanup = (model.glyph_kind == "spark") or ("cleaning up" in (model.primary_text or "").lower())
        if is_cleanup:
            pulse = 0.78 + 0.22 * math.sin(float(model.phase) * 3.8)
            _draw_compact_spark_pil(
                fg_draw,
                cursor_x + 5.0 * unit,
                cy,
                4.6 * unit * pulse,
                (224, 212, 255, 250),
            )
            cursor_x += 14.0 * unit
        else:
            # Three crisp monochrome/soft-lavender indeterminate traveling dots (zero background neon smear)
            for i in range(3):
                wave = 0.5 + 0.5 * math.sin(float(model.phase) * 4.4 - i * 1.15)
                dr = (1.4 + 0.75 * wave) * unit
                da = int(round(95 + 155 * wave))
                dx = cursor_x + 2.5 * unit + i * 5.0 * unit
                fg_draw.ellipse(
                    (dx - dr, cy - dr, dx + dr, cy + dr),
                    fill=(232, 236, 244, da),
                )
            cursor_x += 18.0 * unit

        lbl_font = _load_pil_font("primary", max(9, int(round(COMPACT_BOTTOM_PROC_FONT_PX * unit))))
        avail_w = max(16.0, right_cursor - cursor_x)
        fitted = _ellipsize_to_width(lbl_text, lbl_font, avail_w)
        if fitted:
            fg_draw.text((cursor_x, cy), fitted, font=lbl_font, fill=(232, 236, 242, 242), anchor="lm")

    else:
        # Tight, symmetrically balanced acknowledgement micro-pill
        lbl_text = model.primary_text or "Done"
        p_low = lbl_text.lower()
        dest_app = (model.destination_app or "").strip() if p_low.startswith("pasted") else ""
        if dest_app:
            right_cursor = _draw_chip_right(dest_app, right_cursor, (148, 163, 184), subtle=True)

        lbl_font = _load_pil_font("primary", max(9, int(round(COMPACT_BOTTOM_ACK_FONT_PX * unit))))
        lbl_w_px = float(lbl_font.getlength(lbl_text)) if hasattr(lbl_font, "getlength") else len(lbl_text) * 6.5 * unit
        icon_slot = 14.5 * unit
        total_content = icon_slot + lbl_w_px
        left_edge = float(px0) + 10.0 * unit
        avail_span = max(16.0, right_cursor - left_edge)
        cursor_x = left_edge + max(0.0, (avail_span - total_content) * 0.5)

        if p_low.startswith("pasted"):
            _draw_compact_check_pil(fg_draw, cursor_x + 4.5 * unit, cy, 0.88 * unit, (52, 211, 153, 255))
        elif p_low.startswith("copied"):
            _draw_compact_check_pil(fg_draw, cursor_x + 4.5 * unit, cy, 0.88 * unit, (56, 189, 248, 255))
        elif p_low in ("audio saved",) or p_low.startswith("audio saved"):
            _draw_compact_alert_pil(fg_draw, cursor_x + 4.5 * unit, cy, 0.88 * unit, (251, 191, 36, 255), error=False)
        elif p_low in ("needs attention", "audio failed", "copy failed", "mic stalled") or model.state == "error" or model.motion_kind == "error":
            _draw_compact_alert_pil(fg_draw, cursor_x + 4.5 * unit, cy, 0.88 * unit, (251, 113, 133, 255), error=True)
        else:
            _draw_compact_check_pil(fg_draw, cursor_x + 4.5 * unit, cy, 0.88 * unit, (226, 232, 240, 255))
        cursor_x += icon_slot

        avail_w = max(16.0, right_cursor - cursor_x)
        fitted = _ellipsize_to_width(lbl_text, lbl_font, avail_w)
        if fitted:
            fg_draw.text((cursor_x, cy), fitted, font=lbl_font, fill=(246, 248, 252, 248), anchor="lm")

    pill_layer = Image.alpha_composite(pill_layer, fg_layer)
    canvas = Image.alpha_composite(canvas, pill_layer)
    resampling = getattr(Image, "Resampling", Image).LANCZOS
    out = canvas.resize((w, h), resample=resampling)
    if model.opacity < 0.999:
        alpha_scale = max(0.0, min(1.0, float(model.opacity)))
        r_ch, g_ch, b_ch, a_ch = out.split()
        a_ch = a_ch.point(lambda v: int(round(v * alpha_scale)))
        out = Image.merge("RGBA", (r_ch, g_ch, b_ch, a_ch))
    return out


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
        self._mem_dc: Any = None
        self._hbmp: Any = None
        self._old_bmp: Any = None
        self._bits_ptr = ctypes.c_void_p(0)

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
        if self._mem_dc and self._dib_w == width and self._dib_h == height:
            return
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
        try:
            self._mem_dc = self.gdi32.CreateCompatibleDC(screen_dc)
            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth = width
            bmi.biHeight = -height  # top-down 32-bit DIB
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0  # BI_RGB
            bits = ctypes.c_void_p(0)
            self._hbmp = self.gdi32.CreateDIBSection(
                screen_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0
            )
            self._bits_ptr = bits
            self._old_bmp = self.gdi32.SelectObject(self._mem_dc, self._hbmp)
            self._dib_w = width
            self._dib_h = height
        finally:
            self.user32.ReleaseDC(None, screen_dc)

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
        try:
            self.user32.UpdateLayeredWindow(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                self._mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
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

        if _is_compact_bottom(model):
            # Render compact_bottom purely on demand -> zero extra persistent idle buffers.
            frame = _render_compact_bottom_image(
                HudRenderModel(**{**model.__dict__, "opacity": 1.0}) if model.opacity < 0.999 else model,
                w,
                h,
            )
            premul_bgra = frame.convert("RGBa").tobytes("raw", "BGRa")
            if self._bits_ptr:
                ctypes.memmove(self._bits_ptr, premul_bgra, len(premul_bgra))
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
        if self._bits_ptr:
            ctypes.memmove(self._bits_ptr, premul_bgra, len(premul_bgra))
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
        gp = self.gdiplus

        class RectF(ctypes.Structure):
            _fields_ = [
                ("X", ctypes.c_float),
                ("Y", ctypes.c_float),
                ("Width", ctypes.c_float),
                ("Height", ctypes.c_float),
            ]

        cb_phase = _compact_bottom_phase(model)
        cb_canon_h = (
            COMPACT_BOTTOM_LISTEN_H_PX
            if cb_phase == "listening"
            else (COMPACT_BOTTOM_PROC_H_PX if cb_phase == "processing" else COMPACT_BOTTOM_ACK_H_PX)
        )
        scale = max(0.75, min(2.5, float(height) / float(cb_canon_h + SHADOW_PAD_TOP + SHADOW_PAD_BOTTOM)))
        pill_x = SHADOW_PAD_X * scale
        pill_y = SHADOW_PAD_TOP * scale
        pill_w = max(24.0, float(width) - pill_x * 2.0)
        pill_h = max(16.0, float(height) - pill_y - SHADOW_PAD_BOTTOM * scale)
        radius = pill_h * 0.5
        cy = pill_y + radius
        ar, ag, ab = hex_to_rgb(model.accent_hex)

        # Soft grounded drop shadow
        if height >= 36:
            for expand, alpha in ((3.5, 16), (2.0, 30), (1.0, 48)):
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

        # Clean matte obsidian capsule (zero neon blobs)
        pill_path = self._create_round_rect_path(pill_x, pill_y, pill_w, pill_h, radius)
        try:
            bg_brush = ctypes.c_void_p(0)
            gp.GdipCreateSolidFill(_argb(248, 11, 11, 14), ctypes.byref(bg_brush))
            gp.GdipFillPath(graphics, bg_brush, pill_path)
            gp.GdipDeleteBrush(bg_brush)

            # Razor-crisp 1px rim matching _render_compact_bottom_image
            rim_pen = ctypes.c_void_p(0)
            gp.GdipCreatePen1(_argb(34, 255, 255, 255), 1.0, 2, ctypes.byref(rim_pen))
            gp.GdipDrawPath(graphics, rim_pen, pill_path)
            gp.GdipDeletePen(rim_pen)
        finally:
            gp.GdipDeletePath(pill_path)

        # Subtle 1px top interior hairline sheen
        sheen_x0 = pill_x + radius
        sheen_x1 = pill_x + pill_w - radius
        if sheen_x1 > sheen_x0 + 2.0:
            sheen_path = ctypes.c_void_p(0)
            gp.GdipCreatePath(0, ctypes.byref(sheen_path))
            gp.GdipStartPathFigure(sheen_path)
            gp.GdipAddPathLine(sheen_path, sheen_x0, pill_y + 1.0, sheen_x1, pill_y + 1.0)
            sheen_pen = ctypes.c_void_p(0)
            gp.GdipCreatePen1(_argb(24, 255, 255, 255), 1.0, 2, ctypes.byref(sheen_pen))
            gp.GdipDrawPath(graphics, sheen_pen, sheen_path)
            gp.GdipDeletePen(sheen_pen)
            gp.GdipDeletePath(sheen_path)

        def _draw_chip_right(text: str, edge_right: float, rgb: tuple[int, int, int], *, subtle: bool = False) -> float:
            cr, cg, cb = rgb
            cw = max(24.0 * scale, len(text) * 5.8 * scale + 11.0 * scale)
            ch = min(pill_h - 9.0 * scale, 16.0 * scale)
            bx1 = edge_right
            bx0 = bx1 - cw
            by0 = cy - ch * 0.5
            fill_a = 18 if subtle else 30
            out_a = 42 if subtle else 86
            cpath = self._create_round_rect_path(bx0, by0, cw, ch, max(2.0, ch * 0.5))
            try:
                cb_brush = ctypes.c_void_p(0)
                gp.GdipCreateSolidFill(_argb(fill_a, cr, cg, cb), ctypes.byref(cb_brush))
                gp.GdipFillPath(graphics, cb_brush, cpath)
                gp.GdipDeleteBrush(cb_brush)
                cp_pen = ctypes.c_void_p(0)
                gp.GdipCreatePen1(_argb(out_a, cr, cg, cb), 1.0, 2, ctypes.byref(cp_pen))
                gp.GdipDrawPath(graphics, cp_pen, cpath)
                gp.GdipDeletePen(cp_pen)
            finally:
                gp.GdipDeletePath(cpath)
            cfont = ctypes.c_void_p(0)
            gp.GdipCreateFont(self._font_family, COMPACT_BOTTOM_CHIP_FONT_PX * scale, 1, 2, ctypes.byref(cfont))
            tbrush = ctypes.c_void_p(0)
            gp.GdipCreateSolidFill(
                _argb(240, min(255, cr + 75), min(255, cg + 75), min(255, cb + 75)),
                ctypes.byref(tbrush),
            )
            crect = RectF(bx0, by0, cw, ch)
            gp.GdipDrawString(graphics, text, len(text), cfont, ctypes.byref(crect), self._str_fmt_center, tbrush)
            gp.GdipDeleteBrush(tbrush)
            gp.GdipDeleteFont(cfont)
            return bx0 - 5.0 * scale

        def _draw_line_icon(pts_pairs: list[tuple[tuple[float, float], tuple[float, float]]], argb_val: int, w_px: float) -> None:
            ipath = ctypes.c_void_p(0)
            gp.GdipCreatePath(0, ctypes.byref(ipath))
            for (x0, y0), (x1, y1) in pts_pairs:
                gp.GdipStartPathFigure(ipath)
                gp.GdipAddPathLine(ipath, x0, y0, x1, y1)
            ipen = ctypes.c_void_p(0)
            gp.GdipCreatePen1(argb_val, w_px, 2, ctypes.byref(ipen))
            gp.GdipSetPenStartCap(ipen, 2)
            gp.GdipSetPenEndCap(ipen, 2)
            gp.GdipSetPenLineJoin(ipen, 2)
            gp.GdipDrawPath(graphics, ipen, ipath)
            gp.GdipDeletePen(ipen)
            gp.GdipDeletePath(ipath)

        right_cursor = pill_x + pill_w - 10.0 * scale

        if cb_phase == "listening":
            bars_left = pill_x + 12.0 * scale
            n_bars = 9
            bar_w = max(1.8, 2.0 * scale)
            bar_step = 3.7 * scale
            max_bar_h = pill_h * 0.56
            min_bar_h = 2.6 * scale
            level = max(0.0, min(1.0, float(model.audio_level)))
            kick = max(0.0, min(1.0, float(model.kick)))
            ph = float(model.phase)
            for i in range(n_bars):
                env = math.sin(math.pi * (i + 0.65) / float(n_bars + 0.3))
                if level >= 0.01:
                    ripple = 0.52 + 0.48 * math.sin(ph * 3.4 + i * 0.85)
                    bar_h = min_bar_h + (max_bar_h - min_bar_h) * min(1.0, env * (level * (0.72 + 0.55 * ripple) + 0.22 * kick))
                    br = int(round(244 * 0.72 + ar * 0.28))
                    bg_c = int(round(246 * 0.72 + ag * 0.28))
                    bb = int(round(252 * 0.72 + ab * 0.28))
                    ba = 248
                else:
                    bar_h = min_bar_h
                    br, bg_c, bb, ba = 160, 168, 182, 140
                bx = bars_left + i * bar_step
                bpath = self._create_round_rect_path(bx, cy - bar_h * 0.5, bar_w, bar_h, bar_w * 0.5)
                bbrush = ctypes.c_void_p(0)
                gp.GdipCreateSolidFill(_argb(ba, br, bg_c, bb), ctypes.byref(bbrush))
                gp.GdipFillPath(graphics, bbrush, bpath)
                gp.GdipDeleteBrush(bbrush)
                gp.GdipDeletePath(bpath)

            cursor_x = bars_left + n_bars * bar_step + 7.0 * scale
            dest_app = (model.destination_app or "").strip()
            if dest_app:
                right_cursor = _draw_chip_right(dest_app, right_cursor, (148, 163, 184), subtle=True)
            sub_chip = _compact_bottom_substatus_chip(model)
            if sub_chip:
                right_cursor = _draw_chip_right(sub_chip, right_cursor, (234, 179, 8), subtle=False)

            glyph_mode = "locked" if (model.listen_locked or model.dictation_mode == "locked" or model.glyph_kind == "lock") else "mic"
            self._draw_dictation_glyph_gdip(graphics, cursor_x + 5.0 * scale, cy, 0.68 * scale, glyph_mode)
            cursor_x += 14.0 * scale
            lbl_text = model.primary_text or ("Recording · Locked" if glyph_mode == "locked" else "Recording")
            lbl_font_px = COMPACT_BOTTOM_LISTEN_FONT_PX * scale
            lbl_color = _argb(246, 246, 248, 252)
            fmt = self._str_fmt_left
        elif cb_phase == "processing":
            lbl_text = model.primary_text or "Processing"
            if _compact_bottom_cloud_chip(model):
                if "· cloud" in lbl_text.lower():
                    lbl_text = re.sub(r"\s*·\s*cloud\b", "", lbl_text, flags=re.IGNORECASE).strip() or "Cleaning up"
                right_cursor = _draw_chip_right("CLOUD", right_cursor, (125, 211, 252), subtle=False)

            cursor_x = pill_x + 11.0 * scale
            is_cleanup = (model.glyph_kind == "spark") or ("cleaning up" in (model.primary_text or "").lower())
            if is_cleanup:
                pulse = 0.78 + 0.22 * math.sin(float(model.phase) * 3.8)
                sr = 4.6 * scale * pulse
                sx = cursor_x + 5.0 * scale
                _draw_line_icon(
                    [((sx, cy - sr), (sx, cy + sr)), ((sx - sr, cy), (sx + sr, cy))],
                    _argb(250, 224, 212, 255),
                    max(1.2, 1.5 * scale),
                )
                cursor_x += 14.0 * scale
            else:
                for i in range(3):
                    wave = 0.5 + 0.5 * math.sin(float(model.phase) * 4.4 - i * 1.15)
                    dr = (1.4 + 0.75 * wave) * scale
                    da = int(round(95 + 155 * wave))
                    dx = cursor_x + 2.5 * scale + i * 5.0 * scale
                    dbrush = ctypes.c_void_p(0)
                    gp.GdipCreateSolidFill(_argb(da, 232, 236, 244), ctypes.byref(dbrush))
                    gp.GdipFillEllipse(graphics, dbrush, dx - dr, cy - dr, dr * 2.0, dr * 2.0)
                    gp.GdipDeleteBrush(dbrush)
                cursor_x += 18.0 * scale
            lbl_font_px = COMPACT_BOTTOM_PROC_FONT_PX * scale
            lbl_color = _argb(242, 232, 236, 242)
            fmt = self._str_fmt_left
        else:
            lbl_text = model.primary_text or "Done"
            p_low = lbl_text.lower()
            dest_app = (model.destination_app or "").strip() if p_low.startswith("pasted") else ""
            if dest_app:
                right_cursor = _draw_chip_right(dest_app, right_cursor, (148, 163, 184), subtle=True)
            icon_slot = 14.5 * scale
            left_edge = pill_x + 10.0 * scale
            lbl_est_w = len(lbl_text) * 6.2 * scale
            avail_span = max(16.0, right_cursor - left_edge)
            cursor_x = left_edge + max(0.0, (avail_span - (icon_slot + lbl_est_w)) * 0.5)
            ix = cursor_x + 4.5 * scale
            iw = max(1.4, 1.8 * scale)
            if p_low.startswith("pasted"):
                _draw_line_icon(
                    [((ix - 3.6 * scale, cy + 0.2 * scale), (ix - 0.8 * scale, cy + 3.0 * scale)), ((ix - 0.8 * scale, cy + 3.0 * scale), (ix + 4.2 * scale, cy - 2.8 * scale))],
                    _argb(255, 52, 211, 153),
                    iw,
                )
            elif p_low.startswith("copied"):
                _draw_line_icon(
                    [((ix - 3.6 * scale, cy + 0.2 * scale), (ix - 0.8 * scale, cy + 3.0 * scale)), ((ix - 0.8 * scale, cy + 3.0 * scale), (ix + 4.2 * scale, cy - 2.8 * scale))],
                    _argb(255, 56, 189, 248),
                    iw,
                )
            elif p_low.startswith("audio saved"):
                _draw_line_icon(
                    [((ix, cy - 3.6 * scale), (ix, cy + 1.0 * scale)), ((ix, cy + 2.8 * scale), (ix, cy + 3.4 * scale))],
                    _argb(255, 251, 191, 36),
                    iw,
                )
            elif p_low in ("needs attention", "audio failed", "copy failed", "mic stalled") or model.state == "error" or model.motion_kind == "error":
                _draw_line_icon(
                    [((ix, cy - 3.6 * scale), (ix, cy + 1.0 * scale)), ((ix, cy + 2.8 * scale), (ix, cy + 3.4 * scale))],
                    _argb(255, 251, 113, 133),
                    iw,
                )
            else:
                _draw_line_icon(
                    [((ix - 3.6 * scale, cy + 0.2 * scale), (ix - 0.8 * scale, cy + 3.0 * scale)), ((ix - 0.8 * scale, cy + 3.0 * scale), (ix + 4.2 * scale, cy - 2.8 * scale))],
                    _argb(255, 226, 232, 240),
                    iw,
                )
            cursor_x += icon_slot
            lbl_font_px = COMPACT_BOTTOM_ACK_FONT_PX * scale
            lbl_color = _argb(248, 246, 248, 252)
            fmt = self._str_fmt_left

        avail_w = max(16.0, right_cursor - cursor_x)
        if lbl_text:
            lfont = ctypes.c_void_p(0)
            gp.GdipCreateFont(self._font_family, lbl_font_px, 1, 2, ctypes.byref(lfont))
            tbrush = ctypes.c_void_p(0)
            gp.GdipCreateSolidFill(lbl_color, ctypes.byref(tbrush))
            lrect = RectF(cursor_x, pill_y, avail_w, pill_h)
            gp.GdipDrawString(graphics, lbl_text, len(lbl_text), lfont, ctypes.byref(lrect), fmt, tbrush)
            gp.GdipDeleteBrush(tbrush)
            gp.GdipDeleteFont(lfont)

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


def _get_primary_monitor_work_rect(user32: Any) -> tuple[int, int, int, int]:
    """Return active monitor work-area rect ``(left, top, right, bottom)`` excluding taskbar."""
    try:
        hwnd = user32.GetForegroundWindow()
        MONITOR_DEFAULTTONEAREST = 2
        hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST) if hwnd else user32.MonitorFromWindow(None, MONITOR_DEFAULTTONEAREST)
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
                wr = mi.rcWork
                if (wr.right - wr.left) >= 320 and (wr.bottom - wr.top) >= 240:
                    return (int(wr.left), int(wr.top), int(wr.right), int(wr.bottom))
    except Exception:
        pass
    try:
        SPI_GETWORKAREA = 0x0030
        rc = wintypes.RECT()
        if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rc), 0):
            if (rc.right - rc.left) >= 320 and (rc.bottom - rc.top) >= 240:
                return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
    except Exception:
        pass
    return _get_primary_monitor_rect(user32)


def _hud_visual_signature(geom: PillGeometry, model: HudRenderModel) -> tuple[Any, ...]:
    """Return a hashable signature of all pixels + geometry for ``UpdateLayeredWindow``."""
    alpha_byte = max(0, min(255, int(round(model.opacity * 255.0))))
    is_dictation = _is_dictation_model(model)
    is_compact = _is_compact_bottom(model)
    compact_phase = _compact_bottom_phase(model) if is_compact else ""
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
    compact_animates = is_compact and (compact_phase == "processing" or (compact_phase == "listening" and float(model.audio_level) >= 0.01))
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
        compact_phase,
        model.accent_hex,
        model.primary_text,
        model.secondary_text,
        model.show_bars,
        model.show_pulse_dot,
        scroll_key,
        int(round(model.marquee_overflow_px)) if scroll_allowed else 0,
        # Force frame key to vary only when pixels actually animate.
        (round(model.phase, 3), round(model.audio_level, 3), round(model.kick, 3), round(model.ignite_t, 3))
        if plasma_animates
        else None,
    )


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
    """Run the native Win32/GDI+ HUD event loop."""
    if not _is_windows():
        raise RuntimeError("hud_win.py requires Windows")

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    try:
        # Task Scheduler launches scheduled logon tasks at Below Normal (priority 7),
        # starving the HUD under load. Normalize to NORMAL_PRIORITY_CLASS (0x20).
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _k32.GetCurrentProcess.argtypes = []
        _k32.GetCurrentProcess.restype = wintypes.HANDLE
        _k32.GetPriorityClass.argtypes = [wintypes.HANDLE]
        _k32.GetPriorityClass.restype = wintypes.DWORD
        _k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        _k32.SetPriorityClass.restype = wintypes.BOOL
        _hproc = _k32.GetCurrentProcess()
        _prio = int(_k32.GetPriorityClass(_hproc) or 0)
        if _prio in {0, 0x00000040, 0x00004000}:  # IDLE or BELOW_NORMAL
            _k32.SetPriorityClass(_hproc, 0x00000020)
    except Exception:
        pass
    try:
        # Per-monitor DPI aware v2 (-4) if supported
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

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t

    def _wnd_proc(hwnd: Any, msg: int, wparam: Any, lparam: Any) -> int:
        if msg == 0x0021:  # WM_MOUSEACTIVATE
            return 3  # MA_NOACTIVATE
        if msg == 0x0084:  # WM_NCHITTEST
            return -1  # HTTRANSPARENT
        if msg == 0x0014:  # WM_ERASEBKGND
            return 1
        if msg == 0x0010:  # WM_CLOSE
            user32.DestroyWindow(hwnd)
            return 0
        if msg == 0x0002:  # WM_DESTROY
            user32.PostQuitMessage(0)
            return 0
        return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    wnd_proc_cb = WNDPROC(_wnd_proc)
    hinst = kernel32.GetModuleHandleW(None)
    cls_name = f"GideonHudPill_{os.getpid()}"

    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = wnd_proc_cb
    wc.hInstance = hinst
    wc.lpszClassName = cls_name

    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    if not user32.RegisterClassExW(ctypes.byref(wc)):
        raise OSError("RegisterClassExW failed")

    WS_POPUP = 0x80000000
    WS_EX_TOPMOST = 0x00000008
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_LAYERED = 0x00080000
    WS_EX_NOACTIVATE = 0x08000000

    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND

    hwnd = user32.CreateWindowExW(
        WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
        cls_name,
        "GIDEON HUD",
        WS_POPUP,
        0,
        0,
        240,
        PILL_HEIGHT_PX + SHADOW_PAD_TOP + SHADOW_PAD_BOTTOM,
        None,
        None,
        hinst,
        None,
    )
    if not hwnd:
        raise OSError("CreateWindowExW failed")

    renderer = create_hud_renderer()
    animator = HudSpringAnimator()
    zorder = HudZOrderManager()
    last_render_sig: Optional[tuple[Any, ...]] = None
    SW_HIDE = 0
    GWL_EXSTYLE = -20
    SWP_NOMOVE = 0x0002
    SWP_NOSIZE = 0x0001
    SWP_NOACTIVATE = 0x0010
    SWP_SHOWWINDOW = 0x0040
    SWP_NOOWNERZORDER = 0x0200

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

            if (time.monotonic() - last_pipe_rx_mono[0]) >= 1.0:
                payload = watcher.poll()
                if payload is not None:
                    controller.ingest_payload(payload)

            now_perf = time.perf_counter()
            dt = max(0.001, min(0.10, now_perf - prev_perf))
            prev_perf = now_perf

            raw_model = controller.step()
            screen_rect = (
                _get_primary_monitor_work_rect(user32)
                if _is_compact_bottom(raw_model)
                else _get_primary_monitor_rect(user32)
            )
            dpi = float(user32.GetDpiForWindow(hwnd) or 96) / 96.0 if hasattr(user32, "GetDpiForWindow") else 1.0
            target_pill_w = compute_target_pill_width(raw_model, screen_rect, dpi_scale=dpi)
            model = animator.update(raw_model, float(target_pill_w), dt, dpi_scale=dpi)

            if model.visible and model.opacity > 0.01:
                if not zorder.is_shown:
                    # Re-resolve y_offset right before appearing so Dynamic Island restarts are respected.
                    controller.refresh_y_offset()
                geom = compute_pill_geometry(model, screen_rect, y_offset=controller.y_offset, dpi_scale=dpi)
                render_sig = _hud_visual_signature(geom, model)
                if (not zorder.is_shown) or (render_sig != last_render_sig):
                    renderer.render_to_hwnd(hwnd, geom, model, morphing=animator.is_width_morphing)
                    last_render_sig = render_sig

                fg_hwnd = int(user32.GetForegroundWindow() or 0)
                di_hwnd = int(user32.FindWindowW("Windhawk.DynamicIslandForWindows", None) or 0)
                di_visible = bool(di_hwnd and user32.IsWindowVisible(di_hwnd))
                di_topmost = bool(di_hwnd and (user32.GetWindowLongW(di_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST))
                self_topmost = bool(user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
                fg_topmost = bool(fg_hwnd and (user32.GetWindowLongW(fg_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST))
                fg_fs = bool(fg_hwnd and fg_hwnd != zorder.last_fg_hwnd and _inline_win32_fullscreen_active())

                should_pos, insert_after, include_show = zorder.plan_show_zorder(
                    self_hwnd=int(hwnd),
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
                    user32.SetWindowPos(
                        hwnd,
                        wintypes.HWND(insert_after),
                        0,
                        0,
                        0,
                        0,
                        flags,
                    )
            else:
                if zorder.is_shown:
                    user32.ShowWindow(hwnd, SW_HIDE)
                    zorder.mark_hidden()
                    last_render_sig = None

            interval = model.poll_interval_s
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
        try:
            user32.DestroyWindow(hwnd)
        except Exception:
            pass
        try:
            user32.UnregisterClassW(cls_name, hinst)
        except Exception:
            pass
        renderer.close()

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
