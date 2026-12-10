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
from dataclasses import dataclass
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import struct
import sys
import threading
import time
from typing import Any, Callable, Optional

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
DEFAULT_APPEAR_FADE_S = 0.14
PLASMA_IGNITE_DURATION_S = 0.85
AUDIO_LEVEL_FRESH_S = 0.35
AUDIO_SILENCE_THRESHOLD = 0.03
DEFAULT_STALE_STATE_S = 60.0
DEFAULT_LISTENING_HOT_MIC_STALE_S = 15.0
DEFAULT_LISTENING_PTT_STALE_S = 35.0

PILL_HEIGHT_PX = 42
MAX_PILL_WIDTH_PX = 540
SHADOW_PAD_X = 14
SHADOW_PAD_TOP = 10
SHADOW_PAD_BOTTOM = 18
PRIMARY_FONT_SIZE_PX = 15.5
BADGE_FONT_SIZE_PX = 11.5

MARQUEE_HOLD_START_S = 0.65
MARQUEE_SPEED_PX_S = 72.0
MARQUEE_HOLD_END_S = 2.0
MARQUEE_FEATHER_PX = 14

PLASMA_WIDTH_PX = 56.0
PLASMA_HEIGHT_PX = 24.0
PLASMA_PATCH_W_PX = 58
PLASMA_PATCH_H_PX = 28

ACTIVE_POLL_INTERVAL_S = 1.0 / 60.0  # Locked 60 FPS while active/animating/fading
IDLE_POLL_INTERVAL_S = 0.10          # 10 Hz low-CPU poll while completely hidden & idle

VALID_STATES = ("idle", "listening", "thinking", "speaking", "error")

STATE_ACCENT_HEX: dict[str, str] = {
    "idle": "#94A3B8",
    "listening": "#38BDF8",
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
}

MODEL_BADGE_MAP: dict[str, str] = {
    "gemini-4-hydrogen": "HYDROGEN",
    "hydrogen": "HYDROGEN",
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
    return False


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

    @classmethod
    def from_payload(cls, raw: dict[str, Any]) -> "HudSnapshot":
        state_raw = str(raw.get("state", "idle") or "idle").strip().lower()
        state = state_raw if state_raw in VALID_STATES else "idle"
        detail = truncate_text(str(raw.get("detail", "") or ""), 96)
        transcript = truncate_text(str(raw.get("transcript", "") or ""), 260)
        reply = truncate_text(str(raw.get("reply", "") or ""), 420)
        engine = str(raw.get("engine", "") or "").strip().lower()
        model = str(raw.get("model", "") or "").strip().lower()
        hot_mic = bool(raw.get("hot_mic", False))
        try:
            ts = float(raw.get("ts", 0.0) or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        try:
            pid = int(raw.get("pid", 0) or 0)
        except (TypeError, ValueError):
            pid = 0
        return cls(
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
        if want_visible and not self._was_visible:
            self.current_width = float(target_pill_w)
            self.width_vel = 0.0
            self.target_width = float(target_pill_w)
            self.slide_y = -10.0
            self.slide_vel = 0.0
            self.opacity = 0.0
            self.ignite_t = 0.0
            self._prev_state = model.state
            self._was_visible = True
        elif want_visible:
            if model.state != self._prev_state and model.state in ("listening", "thinking", "speaking", "error"):
                self.ignite_t = 0.0
                self._prev_state = model.state
            self.target_width = float(target_pill_w)

        if not self._was_visible:
            return model

        exiting = (not want_visible) or (model.state == "idle" and model.opacity < 0.999)
        target_slide = -8.0 if exiting else 0.0
        target_opacity = 0.0 if not want_visible else float(model.opacity)

        if dt > 0.0:
            if target_opacity > self.opacity:
                self.opacity = min(target_opacity, self.opacity + dt / DEFAULT_APPEAR_FADE_S)
            elif target_opacity < self.opacity:
                # Track controller fade cleanly or step down over ~260ms
                self.opacity = max(target_opacity, self.opacity - dt / DEFAULT_FADE_S)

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
            if active_state in ("listening", "speaking"):
                target_level = self._audio_reader.read_level()
            else:
                target_level = 0.0
            attack_or_release = 0.28 if target_level >= self.audio_level else 0.14
            alpha = 1.0 - ((1.0 - attack_or_release) ** max(0.25, dt * 60.0))
            self.audio_level += (target_level - self.audio_level) * alpha
            if target_level == 0.0 and self.audio_level < 0.002:
                self.audio_level = 0.0

            self.audio_slow += (self.audio_level - self.audio_slow) * (1.0 - math.exp(-dt / 0.45))
            beat = max(0.0, self.audio_level - self.audio_slow - 0.05)
            self.kick = max(self.kick * math.exp(-dt / 0.18), max(0.0, min(1.0, beat * 1.8)))
            self.plasma_phase += dt * (1.2 + 2.8 * self.audio_level + 1.8 * self.kick)

        # Horizontal marquee pan state: reset whenever primary_text changes
        active_text = base.primary_text or ""
        if active_text != self.marquee_text:
            self.marquee_text = active_text
            self.marquee_elapsed_s = 0.0
            self.scroll_x = 0.0

        _, _, overflow_px = compute_marquee_metrics(base, float(target_pill_w), dpi_scale=dpi_scale)
        if overflow_px <= 2.0:
            self.marquee_overflow_px = 0.0
            self.marquee_elapsed_s = 0.0
            self.scroll_x = 0.0
        else:
            self.marquee_overflow_px = overflow_px
            if dt > 0.0:
                self.marquee_elapsed_s += dt
            scale = max(0.75, min(2.5, float(dpi_scale)))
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


def compute_marquee_metrics(
    model: HudRenderModel,
    pill_w: float,
    dpi_scale: float = 1.0,
) -> tuple[float, float, float]:
    """Return ``(text_px, viewport_px, overflow_px)`` for ``model.primary_text`` inside ``pill_w``."""
    scale = max(0.75, min(2.5, float(dpi_scale)))
    if model.state != "idle" or model.show_bars or model.show_pulse_dot:
        left_w = (14.0 + PLASMA_WIDTH_PX + 10.0) * scale
    else:
        left_w = 18.0 * scale

    secondary = model.secondary_text or ""
    if secondary:
        badge_txt_w = _measure_text_width(secondary, "badge", BADGE_FONT_SIZE_PX * scale)
        badge_w = max(46.0 * scale, badge_txt_w + 18.0 * scale)
        right_w = (10.0 + 11.0) * scale + badge_w
    else:
        right_w = 17.0 * scale

    viewport_px = max(24.0, float(pill_w) - left_w - right_w)
    text_px = _measure_text_width(model.primary_text or "", "primary", PRIMARY_FONT_SIZE_PX * scale)
    raw_overflow = max(0.0, text_px - viewport_px)
    overflow_px = raw_overflow if raw_overflow > 2.0 else 0.0
    return (text_px, viewport_px, overflow_px)


def compute_target_pill_width(
    model: HudRenderModel,
    screen_rect: tuple[int, int, int, int],
    dpi_scale: float = 1.0,
) -> int:
    """Compute target inner pill width in pixels for ``model`` within ``screen_rect``."""
    left, _top, right, _bottom = screen_rect
    mon_w = max(320, int(right - left))
    scale = max(0.75, min(2.5, float(dpi_scale)))

    min_pill_w = int(round(136 * scale))
    max_pill_w = min(int(round(MAX_PILL_WIDTH_PX * scale)), max(min_pill_w, mon_w - int(round(48 * scale))))

    primary_w = _measure_text_width(model.primary_text or "", "primary", PRIMARY_FONT_SIZE_PX * scale)
    secondary = model.secondary_text or ""
    if secondary:
        badge_txt_w = _measure_text_width(secondary, "badge", BADGE_FONT_SIZE_PX * scale)
        badge_w = max(46.0 * scale, badge_txt_w + 18.0 * scale)
        right_w = 10.0 * scale + badge_w + 11.0 * scale
    else:
        right_w = 18.0 * scale

    if model.state != "idle" or model.show_bars or model.show_pulse_dot:
        left_w = (14.0 + PLASMA_WIDTH_PX + 10.0) * scale
    else:
        left_w = 18.0 * scale

    content_w = int(math.ceil(left_w + primary_w + right_w))
    return max(min_pill_w, min(max_pill_w, content_w))


def compute_pill_geometry(
    model: HudRenderModel,
    screen_rect: tuple[int, int, int, int],
    y_offset: int = DEFAULT_Y_OFFSET_WITH_ISLAND,
    dpi_scale: float = 1.0,
) -> PillGeometry:
    """Compute centered top-center layered window & inner pill bounds within ``screen_rect``."""
    left, top, right, bottom = screen_rect
    mon_w = max(320, int(right - left))
    scale = max(0.75, min(2.5, float(dpi_scale)))

    pill_h = int(round(PILL_HEIGHT_PX * scale))
    pad_x = int(round(SHADOW_PAD_X * scale))
    pad_top = int(round(SHADOW_PAD_TOP * scale))
    pad_bottom = int(round(SHADOW_PAD_BOTTOM * scale))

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
        fullscreen_checker: Optional[Callable[[], bool]] = None,
        pid_alive_checker: Optional[Callable[[int], bool]] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.parent_pid = int(parent_pid) if parent_pid and parent_pid > 0 else None
        self._explicit_idle_hold = (idle_hold_s is not None) or bool(
            os.environ.get("GIDEON_HUD_IDLE_HOLD_S", "").strip()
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
        self._last_active_ingest_mono = self._anim_origin
        self._display_text_changed_mono = self._anim_origin
        self._last_display_primary = ""
        self._lock = threading.Lock()

    @property
    def current_snapshot(self) -> HudSnapshot:
        with self._lock:
            return self._snapshot

    def should_exit_for_parent(self) -> bool:
        if self.parent_pid is None:
            return False
        return not bool(self._pid_alive_checker(self.parent_pid))

    def ingest_payload(self, payload: dict[str, Any], now: Optional[float] = None) -> None:
        snap = HudSnapshot.from_payload(payload)
        self.ingest_snapshot(snap, now=now)

    def ingest_snapshot(self, snap: HudSnapshot, now: Optional[float] = None) -> None:
        t = self._clock() if now is None else float(now)
        with self._lock:
            prev_snap = self._snapshot
            prev_state = prev_snap.state
            self._snapshot = snap
            if snap.state != "idle":
                self._display_snapshot = snap
                self._has_shown_active = True
                self._idle_since = None
                new_primary, _ = self._format_display_text(snap)
                if new_primary != self._last_display_primary:
                    self._last_display_primary = new_primary
                    self._display_text_changed_mono = t
                if (
                    prev_state != snap.state
                    or prev_snap.hot_mic != snap.hot_mic
                    or prev_snap.ts != snap.ts
                    or prev_snap.detail != snap.detail
                    or prev_snap.model != snap.model
                    or snap.ts <= 0.0
                ):
                    self._last_active_ingest_mono = t
                if prev_state == "idle":
                    self._anim_origin = t
            else:
                if prev_state != "idle" and self._has_shown_active:
                    self._idle_since = t

    def _is_snapshot_stale(self, snap: HudSnapshot, now_mono: Optional[float] = None) -> bool:
        if snap.state == "idle":
            return False
        if snap.pid > 0 and not bool(self._pid_alive_checker(snap.pid)):
            return True
        if self.stale_state_s is not None and snap.ts > 0.0:
            age = float(self._wall_clock()) - snap.ts
            if age > self.stale_state_s:
                return True
        if snap.state == "listening":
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

        if state == "listening":
            generic_details = {"listening", "listening...", "hot mic", "ptt"}
            if snap.detail and snap.detail.lower() not in generic_details:
                primary = snap.detail
            else:
                primary = "Listening"
            listen_badge = "HOT MIC" if snap.hot_mic else ""
            return (truncate_text(primary, 96), listen_badge)

        if state == "thinking":
            generic_thinking = {"thinking", "thinking...", "ptt", "hot-mic", "hot mic"}
            if snap.detail and snap.detail.lower() not in generic_thinking:
                primary = snap.detail
            elif snap.transcript:
                primary = snap.transcript
            else:
                primary = "Thinking"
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
            suppressed = bool(self.hide_in_fullscreen and self._fullscreen_checker())

            visible = False
            opacity = 0.0
            if snap.state != "idle":
                visible = True
                opacity = 1.0
            elif self._has_shown_active and self._idle_since is not None:
                elapsed_idle = max(0.0, t - self._idle_since)
                effective_hold_s = self.idle_hold_s
                if not self._explicit_idle_hold:
                    disp_primary, disp_secondary = self._format_display_text(display_snap)
                    preview_model = HudRenderModel(
                        visible=True,
                        opacity=1.0,
                        state=display_snap.state,
                        accent_hex=STATE_ACCENT_HEX.get(display_snap.state, STATE_ACCENT_HEX["idle"]),
                        primary_text=disp_primary,
                        secondary_text=disp_secondary,
                        hot_mic=display_snap.hot_mic,
                        show_bars=display_snap.state in ("listening", "speaking"),
                        show_pulse_dot=display_snap.state in ("thinking", "error"),
                        phase=0.0,
                        suppressed_fullscreen=False,
                        poll_interval_s=ACTIVE_POLL_INTERVAL_S,
                    )
                    target_w = compute_target_pill_width(preview_model, (0, 0, 1920, 1080))
                    _, _, overflow_px = compute_marquee_metrics(preview_model, float(target_w))
                    if overflow_px > 2.0:
                        total_marquee_s = MARQUEE_HOLD_START_S + (overflow_px / MARQUEE_SPEED_PX_S) + 0.6
                        already_elapsed_s = max(0.0, self._idle_since - self._display_text_changed_mono)
                        remaining_marquee_s = max(0.0, total_marquee_s - already_elapsed_s)
                        extra_s = max(0.0, min(3.5, remaining_marquee_s - self.idle_hold_s))
                        effective_hold_s = self.idle_hold_s + extra_s
                if elapsed_idle < effective_hold_s:
                    visible = True
                    opacity = 1.0
                elif elapsed_idle < effective_hold_s + self.fade_s:
                    visible = True
                    fade_progress = (elapsed_idle - effective_hold_s) / self.fade_s
                    opacity = max(0.0, min(1.0, 1.0 - fade_progress))
                else:
                    visible = False
                    opacity = 0.0
                    self._has_shown_active = False
                    self._idle_since = None

            if suppressed:
                visible = False
                opacity = 0.0

            effective_state = display_snap.state if (visible and display_snap.state != "idle") else snap.state
            accent_hex = STATE_ACCENT_HEX.get(effective_state, STATE_ACCENT_HEX["idle"])
            primary_text, secondary_text = self._format_display_text(display_snap)
            show_bars = effective_state in ("listening", "speaking")
            show_pulse_dot = effective_state in ("thinking", "error")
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
    only when live voice/TTS audio is active.
    """
    max_a = h * 0.46
    t = float(model.ignite_t)
    phase = float(model.phase)
    raw_level = max(0.0, min(1.0, float(model.audio_level)))
    raw_kick = max(0.0, min(1.0, float(model.kick)))
    has_audio = model.state in ("listening", "speaking") and raw_level >= 0.005
    level = raw_level if has_audio else 0.0
    kick = raw_kick if has_audio else 0.0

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
    elif model.state == "thinking":
        glint_xd = ((phase * 0.18) % 1.4) - 0.2
        if 0.0 <= glint_xd <= 1.0:
            glint_alpha = 0.58 * math.sin(math.pi * glint_xd)
            if glint_alpha > 0.02:
                spark = (left_x + glint_xd * w, cy, glint_alpha)

    return strands, spark


def _plasma_patch_box(width: int, height: int, dpi_scale: Optional[float] = None) -> tuple[int, int, int, int, float]:
    """Return ``(patch_x, patch_y, patch_w, patch_h, scale)`` for the Plasma Thread overlay."""
    px, py, _pw, ph, scale = _pill_box_for_canvas(width, height, dpi_scale=dpi_scale)
    patch_w = max(28, int(round(PLASMA_PATCH_W_PX * scale)))
    patch_h = max(14, int(round(PLASMA_PATCH_H_PX * scale)))
    patch_x = int(round(px + 13.0 * scale))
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

    ar, ag, ab = hex_to_rgb(model.accent_hex)
    hot_r = int(round(ar + (255 - ar) * 0.6))
    hot_g = int(round(ag + (255 - ag) * 0.6))
    hot_b = int(round(ab + (255 - ab) * 0.6))
    kick = max(0.0, min(1.0, float(model.kick)))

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
        glow_a = 56 if strand == 0 else 41
        body_a = 242 if strand == 0 else 158
        body_w = max(1, int(round((1.6 if strand == 0 else 1.1) * scale * ss)))

        glow_draw.line(pts, fill=(ar, ag, ab, glow_a), width=glow_w, joint="curve")
        body_draw.line(pts, fill=(ar, ag, ab, body_a), width=body_w, joint="curve")
        if strand == 0:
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


def _render_static_shell_image(
    width: int,
    height: int,
    state: str,
    primary_text: str,
    secondary_text: str,
    accent_hex: str,
    dpi_scale: Optional[float] = None,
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
    ind_cx = px0 + int(round((14.0 + PLASMA_WIDTH_PX * 0.5) * scale * ss))
    ind_cy = py0 + ph2 // 2
    glow_raw = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    g_draw = ImageDraw.Draw(glow_raw)
    rx_outer = int(round(32.0 * scale * ss))
    ry_outer = int(round(19.0 * scale * ss))
    rx_inner = int(round(18.0 * scale * ss))
    ry_inner = int(round(10.0 * scale * ss))
    g_draw.ellipse(
        (ind_cx - rx_outer, ind_cy - ry_outer, ind_cx + rx_outer, ind_cy + ry_outer),
        fill=(ar, ag, ab, 64),
    )
    g_draw.ellipse(
        (ind_cx - rx_inner, ind_cy - ry_inner, ind_cx + rx_inner, ind_cy + ry_inner),
        fill=(ar, ag, ab, 52),
    )
    glow_blurred = glow_raw.filter(ImageFilter.GaussianBlur(radius=max(3.0, 11.5 * scale)))
    glow_clipped = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    glow_clipped.paste(glow_blurred, (0, 0), pill_mask)
    pill_layer = Image.alpha_composite(pill_layer, glow_clipped)

    # 4. Rim + badge + text foreground layer
    fg_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    fg_draw = ImageDraw.Draw(fg_layer)

    fg_draw.rounded_rectangle(
        (px0 + 1, py0 + 1, px1 - 1, py1 - 1),
        radius=max(2, radius - 1),
        outline=(255, 255, 255, 36),
        width=2,
    )

    cursor_x = float(px0) + (14.0 + PLASMA_WIDTH_PX + 10.0) * scale * ss if state != "idle" else float(px0) + 18.0 * scale * ss
    cy = float(py0) + ph2 * 0.5

    primary_font = _load_pil_font("primary", max(10, int(round(PRIMARY_FONT_SIZE_PX * scale * ss))))
    badge_font = _load_pil_font("badge", max(8, int(round(BADGE_FONT_SIZE_PX * scale * ss))))

    if secondary_text:
        txt_w = float(badge_font.getlength(secondary_text)) if hasattr(badge_font, "getlength") else len(secondary_text) * 14.0
        badge_w = max(46.0 * scale * ss, txt_w + 18.0 * scale * ss)
        badge_h = 21.0 * scale * ss
        bx1 = float(px1) - 11.0 * scale * ss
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
        text_right = bx0 - 10.0 * scale * ss
    else:
        text_right = float(px1) - 17.0 * scale * ss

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
    has_plasma = model.state != "idle" or model.show_bars or model.show_pulse_dot
    cursor_x = int(round(px + ((14.0 + PLASMA_WIDTH_PX + 10.0) * scale if has_plasma else 18.0 * scale)))
    if model.secondary_text:
        badge_txt_w = _measure_text_width(model.secondary_text, "badge", BADGE_FONT_SIZE_PX * scale)
        badge_w = max(46.0 * scale, badge_txt_w + 18.0 * scale)
        text_right = int(round(px + pw - (10.0 + 11.0) * scale - badge_w))
    else:
        text_right = int(round(px + pw - 17.0 * scale))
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
        fade_left = scroll_x > 2.0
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


def render_rgba_image(
    model: HudRenderModel,
    width: int,
    height: int,
    dpi_scale: Optional[float] = None,
) -> Any:
    """Render ``model`` at 2x supersampling into a straight-alpha ``width x height`` RGBA PIL Image."""
    if not _PILLOW_AVAILABLE:
        raise RuntimeError("Pillow is required for render_rgba_image")

    w = max(32, int(width))
    h = max(24, int(height))
    px, _py, pw, _ph, scale = _pill_box_for_canvas(w, h, dpi_scale=dpi_scale)
    _, _, overflow_px = compute_marquee_metrics(model, pw, dpi_scale=scale)
    use_marquee = overflow_px > 2.0 or model.scroll_x > 0.0

    out = _render_static_shell_image(
        w,
        h,
        model.state,
        "" if use_marquee else model.primary_text,
        model.secondary_text,
        model.accent_hex,
        dpi_scale=scale,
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
            model.scroll_x,
            overflow_px,
            scale,
            _build_feather_mask,
        )

    if model.state != "idle" or model.show_bars or model.show_pulse_dot:
        patch_x, patch_y, patch_w, patch_h, _ = _plasma_patch_box(w, h, dpi_scale=scale)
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
        primary_key = model.primary_text if include_primary else ""
        key = (
            int(width),
            int(height),
            model.state,
            primary_key,
            model.secondary_text,
            model.accent_hex,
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
    ) -> Any:
        left_slice, center_slice, right_slice, left_w, right_w = self._get_shell_slices(
            height, model.accent_hex, dpi_key, scale
        )
        if width <= left_w + right_w + 2:
            return _render_static_shell_image(
                width,
                height,
                model.state,
                "" if overflow_px > 2.0 else model.primary_text,
                model.secondary_text,
                model.accent_hex,
                dpi_scale=scale,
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
            text_right = bx - int(round(10.0 * scale))
        else:
            text_right = int(round(px + pw - 17.0 * scale))

        avail_w = max(0, text_right - cursor_x)
        if model.primary_text and avail_w >= 8:
            strip = self._get_text_strip(model.primary_text, PRIMARY_FONT_SIZE_PX, dpi_key, scale, ph_int)
            _composite_marquee_strip(
                frame,
                strip,
                cursor_x,
                py_int,
                avail_w,
                model.scroll_x,
                overflow_px,
                scale,
                self._get_feather_mask,
            )

        return frame

    def paint_to_dib(self, model: HudRenderModel, width: int, height: int, *, morphing: bool = False) -> bytes:
        w = max(32, int(width))
        h = max(24, int(height))
        self._ensure_dib(w, h)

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
        _, _, computed_overflow = compute_marquee_metrics(model, pw, dpi_scale=scale)
        overflow_px = max(computed_overflow, float(model.marquee_overflow_px))
        use_marquee = overflow_px > 2.0 or model.scroll_x > 0.0

        if is_morphing:
            frame = self._compose_morph_shell(w, h, model, dpi_key, scale, overflow_px=overflow_px)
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
                    model.scroll_x,
                    overflow_px,
                    scale,
                    self._get_feather_mask,
                )
        else:
            frame = self._get_static_shell(w, h, model, dpi_key, scale, include_primary=True).copy()

        if model.state != "idle" or model.show_bars or model.show_pulse_dot:
            patch_x, patch_y, patch_w, patch_h, _ = _plasma_patch_box(w, h, dpi_scale=scale)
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
        kick = max(0.0, min(1.0, float(model.kick)))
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
            glow_a = 56 if strand == 0 else 41
            body_a = 242 if strand == 0 else 158
            _stroke_path(pts, _argb(glow_a, ar, ag, ab), 4.2 * scale)
            _stroke_path(pts, _argb(body_a, ar, ag, ab), (1.6 if strand == 0 else 1.1) * scale)
            if strand == 0:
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

    def paint_to_dib(self, model: HudRenderModel, width: int, height: int, *, morphing: bool = False) -> None:
        self._ensure_dib(width, height)
        gp = self.gdiplus

        graphics = ctypes.c_void_p(0)
        gp.GdipCreateFromHDC(self._mem_dc, ctypes.byref(graphics))
        try:
            gp.GdipSetSmoothingMode(graphics, 4)       # SmoothingModeAntiAlias
            gp.GdipSetTextRenderingHint(graphics, 4)  # TextRenderingHintAntiAlias
            gp.GdipGraphicsClear(graphics, 0x00000000)

            pill_x, pill_y, pill_w, pill_h, scale = _pill_box_for_canvas(width, height)
            radius = pill_h * 0.5
            ar, ag, ab = hex_to_rgb(model.accent_hex)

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
                glow_cx = pill_x + (14.0 + PLASMA_WIDTH_PX * 0.5) * scale
                glow_cy = pill_y + pill_h * 0.5
                for gr, ga in ((24.0, 22), (14.0, 32)):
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
            if model.state != "idle" or model.show_bars or model.show_pulse_dot:
                self._draw_plasma_gdip(
                    graphics,
                    model,
                    pill_x + 14.0 * scale,
                    center_y,
                    PLASMA_WIDTH_PX * scale,
                    PLASMA_HEIGHT_PX * scale,
                    scale,
                )
                cursor_x = pill_x + (14.0 + PLASMA_WIDTH_PX + 10.0) * scale
            else:
                cursor_x = pill_x + 18.0 * scale

            class RectF(ctypes.Structure):
                _fields_ = [
                    ("X", ctypes.c_float),
                    ("Y", ctypes.c_float),
                    ("Width", ctypes.c_float),
                    ("Height", ctypes.c_float),
                ]

            badge_reserved = 17.0 * scale
            if model.secondary_text:
                badge_w = max(46.0 * scale, len(model.secondary_text) * 7.2 * scale + 18.0 * scale)
                badge_h = 21.0 * scale
                badge_x = pill_x + pill_w - badge_w - 11.0 * scale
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
                gp.GdipDeleteFont(badge_font)
                badge_reserved = badge_w + 21.0 * scale

            text_w = max(24.0, (pill_x + pill_w - badge_reserved) - cursor_x)
            font = ctypes.c_void_p(0)
            gp.GdipCreateFont(self._font_family, PRIMARY_FONT_SIZE_PX * scale, 1, 2, ctypes.byref(font))
            txt_brush = ctypes.c_void_p(0)
            gp.GdipCreateSolidFill(_argb(255, 255, 255, 255), ctypes.byref(txt_brush))
            use_marquee = model.marquee_overflow_px > 2.0 or model.scroll_x > 0.0
            if use_marquee:
                gp.GdipSetClipRect(graphics, cursor_x, pill_y, text_w, pill_h, 0)
                draw_w = max(text_w, text_w + model.scroll_x + model.marquee_overflow_px + 64.0)
                t_rect = RectF(cursor_x - model.scroll_x, pill_y, draw_w, pill_h)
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


def run_hud_loop(
    *,
    state_file: Optional[Path] = None,
    pipe_name: Optional[str] = DEFAULT_PIPE_NAME,
    parent_pid: Optional[int] = None,
    y_offset: Optional[int] = None,
    idle_hold_s: Optional[float] = None,
) -> int:
    """Run the native Win32/GDI+ HUD event loop."""
    if not _is_windows():
        raise RuntimeError("hud_win.py requires Windows")

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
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
    )
    watcher = StateFileWatcher(state_file or default_state_file())
    stop_event = threading.Event()
    pipe_thread: Optional[PipeUiListener] = None
    if pipe_name:
        pipe_thread = PipeUiListener(pipe_name, controller.ingest_payload, stop_event)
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
    is_shown = False
    last_topmost_ts = 0.0
    SW_HIDE = 0
    SW_SHOWNOACTIVATE = 4
    HWND_TOPMOST = wintypes.HWND(-1)
    SWP_NOMOVE = 0x0002
    SWP_NOSIZE = 0x0001
    SWP_NOACTIVATE = 0x0010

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

            payload = watcher.poll()
            if payload is not None:
                controller.ingest_payload(payload)

            now_perf = time.perf_counter()
            dt = max(0.001, min(0.10, now_perf - prev_perf))
            prev_perf = now_perf

            raw_model = controller.step()
            screen_rect = _get_primary_monitor_rect(user32)
            dpi = float(user32.GetDpiForWindow(hwnd) or 96) / 96.0 if hasattr(user32, "GetDpiForWindow") else 1.0
            target_pill_w = compute_target_pill_width(raw_model, screen_rect, dpi_scale=dpi)
            model = animator.update(raw_model, float(target_pill_w), dt, dpi_scale=dpi)

            if model.visible and model.opacity > 0.01:
                geom = compute_pill_geometry(model, screen_rect, y_offset=controller.y_offset, dpi_scale=dpi)
                renderer.render_to_hwnd(hwnd, geom, model, morphing=animator.is_width_morphing)
                if not is_shown:
                    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                    is_shown = True
                    last_topmost_ts = now_perf
                elif (now_perf - last_topmost_ts) >= 0.5:
                    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                    last_topmost_ts = now_perf
            else:
                if is_shown:
                    user32.ShowWindow(hwnd, SW_HIDE)
                    is_shown = False
                    last_topmost_ts = 0.0

            interval = model.poll_interval_s
            next_tick += interval
            after_perf = time.perf_counter()
            if next_tick < after_perf or (next_tick - after_perf) > interval * 1.5:
                next_tick = after_perf + interval
            sleep_s = next_tick - after_perf
            if sleep_s > 0.0005:
                time.sleep(sleep_s)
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
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    return run_hud_loop(
        state_file=args.state_file,
        pipe_name=None if args.no_pipe else args.pipe,
        parent_pid=args.parent_pid,
        y_offset=args.y_offset,
        idle_hold_s=args.idle_hold,
    )


if __name__ == "__main__":
    raise SystemExit(main())
