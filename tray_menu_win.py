"""Modular Windows system-tray helpers for GIDEON.

This module is intentionally standalone and headless-testable (it never starts
``pystray`` or spawns side effects on import). ``gideon_win.py`` wires these
helpers into the live tray icon in Priority 6B.

Public API:
    - ``generate_gideon_icon_image(size=256)``
    - ``write_gideon_icon(path=None, size=256)``
    - ``build_tray_icon_image(size=64, icon_path=None)``
    - ``enable_windows_dark_menus()``
    - ``inspect_provider_roles(environ=None, active_overrides=None)``
    - ``inspect_optional_services(daemon=None, root=None)``
    - ``run_quick_health_summary(doctor_runner=None)``
    - ``trigger_clean_restart(stop_event, *, manage_script=None, launcher=None)``
    - ``GamingModeController``
    - ``build_tray_menu_model(...)``
"""

from __future__ import annotations

import ctypes
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

ROOT = Path(__file__).resolve().parent
DEFAULT_ICON_PATH = ROOT / "icon.png"
DEFAULT_MANAGE_SCRIPT = ROOT / "manage_gideon.ps1"
DEFAULT_ENV_FILE = Path.home() / ".config" / "gideon" / "gideon.env"

_UNSET: Any = object()

try:
    from live_engine_win import DEFAULT_LIVE_MODEL as _DEFAULT_LIVE_MODEL
    from live_engine_win import LIVE_MODEL_CATALOG as _LIVE_MODEL_CATALOG
    from live_engine_win import LIVE_MODELS as _LIVE_MODELS
    from live_engine_win import LIVE_VOICES as _LIVE_VOICES
except Exception:  # pragma: no cover - standalone fallback
    _DEFAULT_LIVE_MODEL = "gemini-4-live"
    _LIVE_MODEL_CATALOG = {
        "gemini-4-live": {"label": "gemini-4-live (Default)", "transport": "bidi", "rpd": None},
        "gemini-live-1": {"label": "gemini-live-1 (20 RPD)", "transport": "bidi", "rpd": 20},
        "gemini-live-duplex-1": {"label": "gemini-live-duplex-1 (5 RPD)", "transport": "interactions_live", "rpd": 5},
    }
    _LIVE_MODELS = tuple(_LIVE_MODEL_CATALOG.keys())
    _LIVE_VOICES = (
        "Jori",
        "Zephyr",
        "Kore",
        "Aoede",
        "Leda",
        "Puck",
        "Charon",
        "Fenrir",
        "Orus",
        "Sulafat",
    )

try:
    from engines_win import DEFAULT_CODEX_MODEL as _DEFAULT_CODEX_MODEL
    from engines_win import DEFAULT_HYDROGEN_FALLBACK_MODELS as _DEFAULT_HYDROGEN_FALLBACK_MODELS
    from engines_win import DEFAULT_HYDROGEN_MODEL as _DEFAULT_HYDROGEN_MODEL
except Exception:  # pragma: no cover - standalone fallback
    _DEFAULT_CODEX_MODEL = "gpt-6.1-terra"
    _DEFAULT_HYDROGEN_MODEL = "gemini-helium"
    _DEFAULT_HYDROGEN_FALLBACK_MODELS = (
        "gemini-4-hydrogen",
        "gemini-2.5-flash",
        "gemini-3.5-flash-lite",
        "gemma-4-31b-it",
    )

try:
    from stt_win import DEFAULT_GROQ_STT_MODEL as _DEFAULT_GROQ_STT_MODEL
    from stt_win import GEMINI_TRANSCRIBE_BATCH_MODEL as _GEMINI_TRANSCRIBE_BATCH_MODEL
    from stt_win import GEMINI_TRANSCRIBE_LIVE_MODEL as _GEMINI_TRANSCRIBE_LIVE_MODEL
except Exception:  # pragma: no cover - standalone fallback
    _DEFAULT_GROQ_STT_MODEL = "whisper-large-v3"
    _GEMINI_TRANSCRIBE_BATCH_MODEL = "gemini-transcribe-1"
    _GEMINI_TRANSCRIBE_LIVE_MODEL = "models/gemini-transcribe-live-1"

try:
    from transcript_cleanup_win import DEFAULT_GEMINI_CLEANUP_MODEL as _DEFAULT_GEMINI_CLEANUP_MODEL
    from transcript_cleanup_win import DEFAULT_GROQ_MODEL as _DEFAULT_GROQ_CLEANUP_MODEL
except Exception:  # pragma: no cover - standalone fallback
    _DEFAULT_GEMINI_CLEANUP_MODEL = "gemma-4-31b-it"
    _DEFAULT_GROQ_CLEANUP_MODEL = "qwen/qwen3-32b"

LIVE_VOICES: tuple[str, ...] = tuple(_LIVE_VOICES)
LIVE_MODELS: tuple[str, ...] = tuple(_LIVE_MODELS)
LIVE_MODEL_CATALOG: dict[str, dict[str, Any]] = {k: dict(v) for k, v in _LIVE_MODEL_CATALOG.items()}
_GEMINI_STT_LIVE_LABEL = _GEMINI_TRANSCRIBE_LIVE_MODEL.removeprefix("models/")
_GEMINI_STT_BATCH_LABEL = _GEMINI_TRANSCRIBE_BATCH_MODEL.removeprefix("models/")

HUD_STYLES: tuple[tuple[str, str], ...] = (
    ("plasma_pill", "Top Pill"),
    ("compact_bottom_pill", "Top Pill + Bottom Dictation"),
)
_HUD_STYLE_IDS = {k for k, _ in HUD_STYLES}

CLEANUP_MODES: tuple[tuple[str, str], ...] = (
    ("off", "Off"),
    ("local", "Local"),
    ("cloud", "Cloud"),
)
_CLEANUP_MODE_IDS = {k for k, _ in CLEANUP_MODES}

PROVIDER_ROLES: tuple[str, ...] = (
    "transcription",
    "live",
    "routing",
    "reasoning",
    "tts",
    "cleanup",
)

# Strictly enumerated secret-bearing env var names. Never scan PATH or echo values.
_KNOWN_CREDENTIAL_ENV_VARS: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "GEMINI_API_KEYS",
    "GROQ_API_KEY",
    "FISH_API_KEY",
    "GIDEON_DICTATION_CLEANUP_API_KEY",
    "OPENAI_API_KEY",
)

_FALLBACK_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)([?&]key=)[^&\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"), "Bearer [REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bgsk_[A-Za-z0-9\-_]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-(?:proj-|ant-|svcacct-)?[A-Za-z0-9\-_]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\b\d{7,15}@s\.whatsapp\.net\b"), "[REDACTED_JID]"),
    (re.compile(r"(?<!\w)\+\d{7,15}\b"), "[REDACTED_PHONE]"),
)

# Windows process creation flags for a clean detached restart helper.
# Note: DETACHED_PROCESS (0x08) and CREATE_NO_WINDOW (0x08000000) are mutually
# exclusive on Windows and must never be combined.
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000

# uxtheme.dll undocumented ordinals (Windows 10 1903+ / Windows 11).
_UXTHEME_SET_PREFERRED_APP_MODE = 135
_UXTHEME_FLUSH_MENU_THEMES = 136
_PREFERRED_APP_MODE_ALLOW_DARK = 1


# ---------------------------------------------------------------------------
# Icon Generation & Loading
# ---------------------------------------------------------------------------


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _clamp01(x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    return x


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = _clamp01((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def generate_gideon_icon_image(size: int = 256) -> Any:
    """Generate a crisp square RGBA GIDEON tray icon using Pillow.

    Renders a dark obsidian rounded-square badge with a glowing violet-to-cyan
    plasma ring and luminous central orb emblem. Supersampled at 2x-4x and
    downsampled with Lanczos so edges remain sharp at 16x16, 32x32, and 64x64.
    """
    from PIL import Image, ImageDraw

    target_size = max(16, int(size))
    supersample = 4 if target_size <= 128 else 2
    hi = target_size * supersample
    half = hi / 2.0

    # Palette (obsidian badge + violet-to-cyan plasma emblem).
    bg_top = (14, 18, 32)
    bg_bot = (7, 10, 18)
    violet = (147, 51, 234)   # #9333EA
    indigo = (124, 58, 237)   # #7C3AED
    cyan = (34, 211, 238)     # #22D3EE
    ice = (228, 250, 255)

    # Rounded-square mask.
    pad = hi * 0.05
    corner_r = hi * 0.23
    mask = Image.new("L", (hi, hi), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle(
        (pad, pad, hi - pad - 1, hi - pad - 1),
        radius=corner_r,
        fill=255,
    )

    # Subtle vertical obsidian gradient fill.
    badge = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(badge)
    for y in range(hi):
        t = y / max(1, hi - 1)
        r = int(_lerp(bg_top[0], bg_bot[0], t))
        g = int(_lerp(bg_top[1], bg_bot[1], t))
        b = int(_lerp(bg_top[2], bg_bot[2], t))
        bdraw.line((0, y, hi, y), fill=(r, g, b, 255))

    # Build violet-to-cyan gradient layer for plasma ring + luminous central orb.
    ring_layer = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    pixels = ring_layer.load()

    ring_r = hi * 0.305
    ring_half_w = hi * 0.062
    glow_sigma = hi * 0.074
    orb_r = hi * 0.130
    orb_hx = half - hi * 0.036
    orb_hy = half - hi * 0.036

    for y in range(hi):
        dy = (y + 0.5) - half
        for x in range(hi):
            dx = (x + 0.5) - half
            dist = math.hypot(dx, dy)

            # Diagonal sweep (upper-left violet -> lower-right bright cyan).
            diag = _clamp01(((dx + dy) / (hi * 0.62) + 1.0) * 0.5)
            if diag < 0.38:
                st = diag / 0.38
                cr = _lerp(violet[0], indigo[0], st)
                cg = _lerp(violet[1], indigo[1], st)
                cb = _lerp(violet[2], indigo[2], st)
            else:
                st = (diag - 0.38) / 0.62
                cr = _lerp(indigo[0], cyan[0], st)
                cg = _lerp(indigo[1], cyan[1], st)
                cb = _lerp(indigo[2], cyan[2], st)

            # Plasma ring body (crisp antialiased annulus + subtle bloom).
            ring_dist = abs(dist - ring_r)
            ring_core = 1.0 - _smoothstep(ring_half_w * 0.74, ring_half_w * 1.10, ring_dist)
            ring_glow = math.exp(-0.5 * (ring_dist / glow_sigma) ** 2) * 0.48
            ring_hot = math.exp(-0.5 * (ring_dist / (ring_half_w * 0.34)) ** 2) * 0.52

            # Central luminous orb with upper-left specular glint.
            orb_alpha = 1.0 - _smoothstep(orb_r * 0.80, orb_r * 1.08, dist)
            orb_glow = math.exp(-0.5 * (dist / (orb_r * 1.38)) ** 2) * 0.28
            h_dist = math.hypot((x + 0.5) - orb_hx, (y + 0.5) - orb_hy)
            orb_spec = math.exp(-0.5 * (h_dist / (orb_r * 0.56)) ** 2)

            alpha = max(ring_core, ring_glow, orb_alpha, orb_glow)
            if alpha <= 0.004:
                continue

            pr, pg, pb = cr, cg, cb
            if ring_hot > 0.0 and ring_core > 0.01:
                hm = ring_hot * ring_core
                pr = _lerp(pr, ice[0], hm * 0.42)
                pg = _lerp(pg, ice[1], hm * 0.42)
                pb = _lerp(pb, ice[2], hm * 0.42)

            if orb_alpha > 0.01 or orb_glow > 0.01:
                edge_t = _clamp01(dist / max(1.0, orb_r))
                or_r = _lerp(ice[0], cr, edge_t * 0.82)
                or_g = _lerp(ice[1], cg, edge_t * 0.70)
                or_b = _lerp(ice[2], cb, edge_t * 0.42)
                if orb_spec > 0.01:
                    or_r = _lerp(or_r, 255.0, orb_spec * 0.60)
                    or_g = _lerp(or_g, 255.0, orb_spec * 0.60)
                    or_b = _lerp(or_b, 255.0, orb_spec * 0.48)
                mix = _clamp01(orb_alpha * 1.18)
                pr = _lerp(pr, or_r, mix)
                pg = _lerp(pg, or_g, mix)
                pb = _lerp(pb, or_b, mix)

            pixels[x, y] = (
                int(min(255, max(0, round(pr)))),
                int(min(255, max(0, round(pg)))),
                int(min(255, max(0, round(pb)))),
                int(min(255, max(0, round(_clamp01(alpha) * 255)))),
            )

    badge.alpha_composite(ring_layer)

    # Flush hairline rim sitting right on the rounded-square edge.
    rim = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    rdraw = ImageDraw.Draw(rim)
    rim_w = max(2, int(round(hi * 0.014)))
    rdraw.rounded_rectangle(
        (pad, pad, hi - pad - 1, hi - pad - 1),
        radius=corner_r,
        outline=(128, 144, 240, 175),
        width=rim_w,
    )
    badge.alpha_composite(rim)

    # Apply rounded-square alpha mask so corners are cleanly transparent.
    out = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    out.paste(badge, (0, 0), mask)

    if out.size != (target_size, target_size):
        out = out.resize((target_size, target_size), Image.Resampling.LANCZOS)
    return out


def write_gideon_icon(path: Optional[Path | str] = None, size: int = 256) -> Path:
    """Generate and save a crisp optimized square RGBA PNG icon (< 30 KB)."""
    from PIL import Image

    out_path = Path(path) if path is not None else DEFAULT_ICON_PATH
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img = generate_gideon_icon_image(size=size)
    # Fast-octree quantize then restore true RGBA so PNG keeps mode == "RGBA"
    # while DEFLATE shrinks smoothly to well under 30 KB with zero visible banding.
    paletted = img.quantize(colors=192, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
    rgba = paletted.convert("RGBA")
    rgba.save(out_path, format="PNG", optimize=True, compress_level=9)
    return out_path


def build_tray_icon_image(size: int = 64, icon_path: Optional[Path | str] = None) -> Any:
    """Load and resize ``icon.png`` to a clean square RGBA image for ``pystray``.

    Preserves aspect ratio (zero squashing) by centering any non-square input on
    a transparent square canvas before downscaling with Lanczos. Falls back to
    ``generate_gideon_icon_image(size)`` if the file is missing or unreadable.
    """
    from PIL import Image

    target_size = max(16, int(size))
    candidate = Path(icon_path) if icon_path is not None else DEFAULT_ICON_PATH
    if candidate.is_file():
        try:
            with Image.open(candidate) as raw:
                img = raw.convert("RGBA")
            w, h = img.size
            if w != h:
                side = max(w, h)
                square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
                square.paste(img, ((side - w) // 2, (side - h) // 2), img)
                img = square
            if img.size != (target_size, target_size):
                img = img.resize((target_size, target_size), Image.Resampling.LANCZOS)
            return img
        except Exception:
            pass
    return generate_gideon_icon_image(size=target_size)


# ---------------------------------------------------------------------------
# Windows Dark Mode Context Menu Styling
# ---------------------------------------------------------------------------


def enable_windows_dark_menus(
    *,
    _is_windows: Optional[bool] = None,
    _dll_loader: Optional[Callable[[str], Any]] = None,
) -> bool:
    """Opt the current process into dark Win32 popup/context menus when supported.

    Uses ``uxtheme.dll`` ordinals 135 (``SetPreferredAppMode(AllowDark=1)``) and
    136 (``FlushMenuThemes()``). Never raises on unsupported OS versions or
    missing ordinals.
    """
    is_win = (os.name == "nt") if _is_windows is None else bool(_is_windows)
    if not is_win:
        return False

    try:
        if _dll_loader is not None:
            uxtheme = _dll_loader("uxtheme")
        else:
            uxtheme = ctypes.WinDLL("uxtheme", use_last_error=True)

        set_mode = uxtheme[_UXTHEME_SET_PREFERRED_APP_MODE]
        try:
            set_mode.argtypes = [ctypes.c_int]
            set_mode.restype = ctypes.c_int
        except Exception:
            pass
        set_mode(_PREFERRED_APP_MODE_ALLOW_DARK)

        flush = uxtheme[_UXTHEME_FLUSH_MENU_THEMES]
        try:
            flush.argtypes = []
            flush.restype = None
        except Exception:
            pass
        flush()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Env Parsing & Redaction Helpers (Zero Secret Leakage)
# ---------------------------------------------------------------------------


def _read_env_file_readonly(path: Path) -> dict[str, str]:
    """Read key=value entries from ``gideon.env`` into a new dict without mutating ``os.environ``."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.lstrip("\ufeff").strip()
            val = val.strip().strip('"').strip("'")
            if key:
                out[key] = val
    except OSError:
        return {}
    return out


def _effective_env(
    environ: Optional[Mapping[str, str]] = None,
    env_file: Any = _UNSET,
) -> dict[str, str]:
    """Return an isolated dict of env settings without touching ``os.environ``."""
    if environ is not None:
        merged = {str(k): str(v) for k, v in environ.items() if v is not None}
        if env_file is not _UNSET and env_file is not None:
            for k, v in _read_env_file_readonly(Path(env_file)).items():
                merged.setdefault(k, v)
        return merged

    merged = {str(k): str(v) for k, v in os.environ.items()}
    file_path = DEFAULT_ENV_FILE if env_file is _UNSET else env_file
    if file_path is not None:
        for k, v in _read_env_file_readonly(Path(file_path)).items():
            merged.setdefault(k, v)
    return merged


def _key_present(env: Mapping[str, str], var_name: str) -> bool:
    raw = str(env.get(var_name, "") or "").strip()
    if not raw:
        return False
    if var_name == "GEMINI_API_KEYS":
        return any(part.strip() for part in raw.split(","))
    return True


def _collect_env_secrets(env: Optional[Mapping[str, str]] = None) -> list[str]:
    source = os.environ if env is None else env
    secrets: list[str] = []
    for name in _KNOWN_CREDENTIAL_ENV_VARS:
        raw = str(source.get(name, "") or "").strip()
        if not raw:
            continue
        if name == "GEMINI_API_KEYS":
            for part in raw.split(","):
                p = part.strip()
                if len(p) >= 6:
                    secrets.append(p)
        elif len(raw) >= 6:
            secrets.append(raw)
    return secrets


def _redact_text(text: str, extra_secrets: Sequence[str] = ()) -> str:
    cleaned = str(text or "")
    try:
        from doctor_win import redact_text as _doctor_redact

        cleaned = _doctor_redact(cleaned, extra_secrets)
    except Exception:
        for secret in extra_secrets:
            s = str(secret or "").strip()
            if s:
                cleaned = cleaned.replace(s, "[REDACTED]")
        for pattern, repl in _FALLBACK_SECRET_PATTERNS:
            cleaned = pattern.sub(repl, cleaned)

    # Extra belt-and-suspenders pass for any explicitly provided secrets.
    for secret in extra_secrets:
        s = str(secret or "").strip()
        if s and s in cleaned:
            cleaned = cleaned.replace(s, "[REDACTED]")
    return cleaned


def _safe_non_secret_model(value: Any, *, known_secrets: Sequence[str] = ()) -> str:
    """Return a clean model/mode token while blocking accidental secret echo."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) > 80:
        return ""
    for sec in known_secrets:
        if sec and (sec in raw or raw in sec and len(raw) >= 8):
            return ""
    if re.search(r"(?i)(?:AIza[0-9A-Za-z\-_]{10,}|gsk_[0-9A-Za-z\-_]{8,}|sk-[0-9A-Za-z\-_]{8,}|bearer\s+)", raw):
        return ""
    return raw


def validate_hud_style(raw: Any, default: str = "plasma_pill") -> str:
    token = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if token in _HUD_STYLE_IDS:
        return token
    if token in {"compact", "compact_bottom", "bottom", "bottom_pill", "wispr", "wispr_pill", "hybrid"}:
        return "compact_bottom_pill"
    if token in {"plasma", "orb", "top_pill", "default"}:
        return "plasma_pill"
    return default


def validate_cleanup_mode(raw: Any, default: str = "off") -> str:
    token = str(raw or "").strip().lower()
    if token in _CLEANUP_MODE_IDS:
        return token
    return default


# ---------------------------------------------------------------------------
# Provider & Model Role Introspection (Presence-Only)
# ---------------------------------------------------------------------------


def _count_gemini_key_file(path: Optional[Path]) -> int:
    """Count non-comment key lines in a Gemini key-pool file without returning or storing values."""
    if path is None:
        return 0
    try:
        from decision_router import _read_keys_file

        return len(_read_keys_file(path))
    except Exception:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return 0
        count = 0
        for line in text.splitlines():
            if line.split("#", 1)[0].strip():
                count += 1
        return count


def _probe_gemini_key_count(
    environ: Optional[Mapping[str, str]],
    *,
    gemini_key_count: Optional[int] = None,
) -> tuple[int, int]:
    """Return ``(key_file_count, total_runtime_gemini_count)`` without storing key text.

    When ``environ`` is explicitly supplied (e.g. in unit tests), never silently
    probe the host's ``~/.config/gideon/gemini_keys.txt`` unless
    ``gemini_key_count`` is explicitly passed or ``GIDEON_GEMINI_KEYS_FILE`` is
    set inside ``environ``.
    """
    if gemini_key_count is not None:
        n = max(0, int(gemini_key_count))
        return n, n

    if environ is not None:
        raw_path = str(environ.get("GIDEON_GEMINI_KEYS_FILE") or "").strip()
        if not raw_path:
            return 0, 0
        n = _count_gemini_key_file(Path(raw_path).expanduser())
        return n, n

    # Live runtime (environ is None): probe decision_router for key-file count only.
    file_count = 0
    total_count = 0
    try:
        import decision_router

        file_path = decision_router.gemini_keys_file_path()
        file_count = _count_gemini_key_file(file_path)
        total_count = len(decision_router.gemini_api_keys())
    except Exception:
        fallback_path = Path.home() / ".config" / "gideon" / "gemini_keys.txt"
        file_count = _count_gemini_key_file(fallback_path)
        total_count = file_count
    return file_count, max(file_count, total_count)


def _parse_role_override(raw: Any, known_secrets: Sequence[str]) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, str):
        val = _safe_non_secret_model(raw, known_secrets=known_secrets)
        return {"actual_active_model": val} if val else {}
    if not isinstance(raw, Mapping):
        return {}

    out: dict[str, Any] = {}
    for key in ("manual_selection", "actual_active_model", "provider", "backend"):
        if key in raw and raw[key] is not None:
            cleaned = _safe_non_secret_model(raw[key], known_secrets=known_secrets)
            if cleaned:
                out[key] = cleaned
    if "fallback_active" in raw:
        out["fallback_active"] = bool(raw["fallback_active"])
    if "automatic_fallback" in raw and isinstance(raw["automatic_fallback"], (list, tuple)):
        out["automatic_fallback"] = [
            c for item in raw["automatic_fallback"]
            if (c := _safe_non_secret_model(item, known_secrets=known_secrets))
        ]
    return out


def inspect_provider_roles(
    environ: Optional[Mapping[str, str]] = None,
    active_overrides: Optional[Mapping[str, Any]] = None,
    *,
    env_file: Any = _UNSET,
    gemini_key_count: Optional[int] = None,
) -> dict[str, Any]:
    """Introspect configured providers, models, and credential presence by role.

    Strictly checks credential *presence* (and count for ``gemini_keys.txt``)
    from ``environ``, ``gideon.env``, and—when ``environ is None``—the Gemini
    key-pool file via ``decision_router.gemini_api_keys()``. Never scans ``PATH``
    for keys and never returns, formats, or logs any secret value or substring.
    """
    env = _effective_env(environ, env_file=env_file)
    known_secrets = _collect_env_secrets(env)
    overrides = active_overrides if isinstance(active_overrides, Mapping) else {}

    cred_present: dict[str, bool] = {
        var: _key_present(env, var) for var in _KNOWN_CREDENTIAL_ENV_VARS
    }
    file_gemini_count, total_gemini_count = _probe_gemini_key_count(
        environ,
        gemini_key_count=gemini_key_count,
    )
    if file_gemini_count > 0:
        cred_present["gemini_keys.txt"] = True
    has_gemini = (
        cred_present["GEMINI_API_KEY"]
        or cred_present["GEMINI_API_KEYS"]
        or file_gemini_count > 0
        or total_gemini_count > 0
    )
    has_groq = cred_present["GROQ_API_KEY"]
    has_fish = cred_present["FISH_API_KEY"]
    has_cleanup_custom = cred_present["GIDEON_DICTATION_CLEANUP_API_KEY"]

    def _cred_list(*names: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for n in names:
            if n == "gemini_keys.txt":
                if file_gemini_count > 0:
                    out.append({"env": "gemini_keys.txt", "present": True, "count": file_gemini_count})
            else:
                out.append({"env": n, "present": bool(cred_present.get(n, False))})
        return out

    def _resolve_role(
        role: str,
        label: str,
        provider: str,
        cred_vars: tuple[str, ...],
        any_present: bool,
        manual_env: Optional[str],
        default_model: str,
        fallback_chain: list[str],
        options: list[str],
        *,
        allow_local_without_key: bool = False,
    ) -> dict[str, Any]:
        ov = _parse_role_override(overrides.get(role), known_secrets)
        manual_val = ov.get("manual_selection") or (
            _safe_non_secret_model(manual_env, known_secrets=known_secrets) if manual_env else ""
        ) or None
        chain = list(ov.get("automatic_fallback", fallback_chain))
        runtime_actual = ov.get("actual_active_model")
        fallback_active = bool(ov.get("fallback_active", False))

        if runtime_actual:
            actual = runtime_actual
            if fallback_active or (manual_val and runtime_actual != manual_val):
                source = "fallback"
            elif manual_val and runtime_actual == manual_val:
                source = "manual"
            else:
                source = "runtime"
        elif any_present or allow_local_without_key:
            if manual_val:
                actual = manual_val
                source = "manual"
            else:
                actual = default_model
                source = "default"
        elif chain:
            actual = chain[0]
            source = "fallback"
        else:
            actual = "unconfigured"
            source = "unconfigured"

        return {
            "role": role,
            "label": label,
            "provider": str(ov.get("provider") or provider),
            "credentials": _cred_list(*cred_vars),
            "any_credential_present": bool(any_present),
            "manual_selection": manual_val,
            "automatic_fallback": chain,
            "actual_active_model": actual,
            "selection_source": source,
            "fallback_active": source == "fallback",
            "options": list(options),
        }

    # --- 1. Transcription (STT) ---
    stt_ov = _parse_role_override(overrides.get("transcription"), known_secrets)
    stt_backend = (
        _safe_non_secret_model(overrides.get("stt_backend") or stt_ov.get("backend"), known_secrets=known_secrets).lower()
        or _safe_non_secret_model(env.get("GIDEON_STT_BACKEND"), known_secrets=known_secrets).lower()
        or "auto"
    )
    groq_stt_model = (
        _safe_non_secret_model(env.get("GIDEON_GROQ_STT_MODEL"), known_secrets=known_secrets)
        or _DEFAULT_GROQ_STT_MODEL
    )
    groq_stt_label = f"{groq_stt_model} (groq)"
    live_stt_env = str(env.get("GIDEON_LIVE_STT_ENABLED", "") or "").strip().lower()
    live_stt_disabled = live_stt_env in {"0", "false", "no", "off"}

    stt_manual: Optional[str] = None
    if stt_backend == "live":
        stt_manual = _GEMINI_STT_LIVE_LABEL
    elif stt_backend == "gemini_batch":
        stt_manual = _GEMINI_STT_BATCH_LABEL
    elif stt_backend == "groq":
        stt_manual = groq_stt_label
    elif stt_backend == "whispercpp":
        stt_manual = "whisper.cpp"
    elif stt_backend and stt_backend != "auto":
        stt_manual = stt_backend

    if stt_backend == "live":
        stt_default = _GEMINI_STT_LIVE_LABEL
        stt_fallbacks = [
            m for m in (_GEMINI_STT_BATCH_LABEL, groq_stt_label if has_groq else "", "whisper.cpp") if m
        ]
        stt_provider = "gemini"
    elif stt_backend == "gemini_batch":
        stt_default = _GEMINI_STT_BATCH_LABEL
        stt_fallbacks = []
        stt_provider = "gemini"
    elif stt_backend == "groq":
        stt_default = groq_stt_label
        stt_fallbacks = ["whisper.cpp"]
        stt_provider = "groq"
    elif stt_backend == "whispercpp":
        stt_default = "whisper.cpp"
        stt_fallbacks = []
        stt_provider = "local"
    elif has_gemini and not live_stt_disabled:
        stt_default = _GEMINI_STT_LIVE_LABEL
        stt_fallbacks = [
            m for m in (_GEMINI_STT_BATCH_LABEL, groq_stt_label if has_groq else "", "whisper.cpp") if m
        ]
        stt_provider = "gemini"
    elif has_gemini:
        stt_default = _GEMINI_STT_BATCH_LABEL
        stt_fallbacks = [m for m in (groq_stt_label if has_groq else "", "whisper.cpp") if m]
        stt_provider = "gemini"
    elif has_groq:
        stt_default = groq_stt_label
        stt_fallbacks = ["whisper.cpp"]
        stt_provider = "groq"
    else:
        stt_default = "whisper.cpp"
        stt_fallbacks = []
        stt_provider = "local"

    transcription = _resolve_role(
        role="transcription",
        label="Transcription",
        provider=stt_provider,
        cred_vars=("GEMINI_API_KEY", "GEMINI_API_KEYS", "gemini_keys.txt", "GROQ_API_KEY"),
        any_present=has_gemini or has_groq,
        manual_env=stt_manual,
        default_model=stt_default,
        fallback_chain=stt_fallbacks,
        options=["auto", _GEMINI_STT_LIVE_LABEL, _GEMINI_STT_BATCH_LABEL, groq_stt_label, "whisper.cpp"],
        allow_local_without_key=True,
    )
    transcription["backend"] = stt_backend

    # --- 2. Live ---
    live_manual = _safe_non_secret_model(env.get("GIDEON_LIVE_MODEL"), known_secrets=known_secrets) or None
    live = _resolve_role(
        role="live",
        label="Live Voice",
        provider="gemini",
        cred_vars=("GEMINI_API_KEY", "GEMINI_API_KEYS", "gemini_keys.txt"),
        any_present=has_gemini,
        manual_env=live_manual,
        default_model=_DEFAULT_LIVE_MODEL,
        fallback_chain=["classic (fish audio)"] if has_fish else [],
        options=list(LIVE_MODELS),
        allow_local_without_key=False,
    )
    live["model_catalog"] = {k: dict(v) for k, v in LIVE_MODEL_CATALOG.items()}

    # --- 3. Routing ---
    routing_raw = _safe_non_secret_model(env.get("GIDEON_TIER1_ROUTER"), known_secrets=known_secrets)
    routing_manual = None if routing_raw.lower() in {"", "decision", "auto", "default"} else routing_raw
    routing_fallbacks = ["gemini-decision-1", "local-reflex"] if has_gemini else ["local-reflex"]
    routing = _resolve_role(
        role="routing",
        label="Routing",
        provider="gemini" if has_gemini else "local",
        cred_vars=("GEMINI_API_KEY", "GEMINI_API_KEYS", "gemini_keys.txt"),
        any_present=has_gemini,
        manual_env=routing_manual,
        default_model="gemini-decision-2",
        fallback_chain=routing_fallbacks,
        options=["gemini-decision-2", "gemini-decision-1", "local-reflex"],
        allow_local_without_key=False,
    )

    # --- 4. Reasoning ---
    codex_env_model = _safe_non_secret_model(env.get("GIDEON_CODEX_MODEL"), known_secrets=known_secrets)
    codex_model = codex_env_model or _DEFAULT_CODEX_MODEL
    hydrogen_env_model = _safe_non_secret_model(env.get("GIDEON_HYDROGEN_MODEL"), known_secrets=known_secrets)
    hydrogen_model = hydrogen_env_model or _DEFAULT_HYDROGEN_MODEL
    reasoning_provider_env = (
        _safe_non_secret_model(env.get("GIDEON_REASONING_PROVIDER"), known_secrets=known_secrets).lower()
    )
    raw_h_fb = _safe_non_secret_model(env.get("GIDEON_HYDROGEN_FALLBACK_MODELS"), known_secrets=known_secrets)
    if raw_h_fb:
        h_fallbacks = [m.strip() for m in raw_h_fb.split(",") if m.strip()]
    else:
        h_fallbacks = list(_DEFAULT_HYDROGEN_FALLBACK_MODELS)

    def _dedupe(items: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            if item and item not in seen:
                seen.add(item)
                out.append(item)
        return out

    if reasoning_provider_env == "codex" or (not has_gemini and not hydrogen_env_model):
        reasoning_provider = "codex"
        reasoning_default = codex_model
        reasoning_manual = codex_env_model or None
        reasoning_fallbacks = _dedupe([hydrogen_model, *h_fallbacks])
        reasoning_options = _dedupe([codex_model, hydrogen_model, *h_fallbacks])
    else:
        reasoning_provider = "gemini"
        reasoning_default = hydrogen_model
        reasoning_manual = hydrogen_env_model or None
        reasoning_fallbacks = _dedupe(
            [m for m in [*h_fallbacks, codex_model] if m != hydrogen_model]
        )
        reasoning_options = _dedupe([hydrogen_model, *h_fallbacks, codex_model])

    reasoning = _resolve_role(
        role="reasoning",
        label="Reasoning",
        provider=reasoning_provider,
        cred_vars=("GEMINI_API_KEY", "GEMINI_API_KEYS", "gemini_keys.txt", "OPENAI_API_KEY"),
        any_present=has_gemini or cred_present["OPENAI_API_KEY"],
        manual_env=reasoning_manual,
        default_model=reasoning_default,
        fallback_chain=reasoning_fallbacks,
        options=reasoning_options,
        allow_local_without_key=True,  # Codex CLI manages its own session login
    )

    # --- 5. TTS ---
    tts_manual = _safe_non_secret_model(env.get("FISH_MODEL"), known_secrets=known_secrets) or None
    tts = _resolve_role(
        role="tts",
        label="Speech Output (TTS)",
        provider="fish",
        cred_vars=("FISH_API_KEY",),
        any_present=has_fish,
        manual_env=tts_manual,
        default_model="s3-pro-free",
        fallback_chain=["live-audio"] if has_gemini else [],
        options=["s3-pro-free"],
        allow_local_without_key=False,
    )

    # --- 6. Dictation Cleanup ---
    cleanup_ov = _parse_role_override(overrides.get("cleanup"), known_secrets)
    cleanup_mode_raw = (
        _safe_non_secret_model(overrides.get("cleanup_mode") or cleanup_ov.get("manual_selection"), known_secrets=known_secrets).lower()
        or str(env.get("GIDEON_DICTATION_CLEANUP") or "").strip().lower()
        or "off"
    )
    cleanup_mode_env = cleanup_mode_raw if cleanup_mode_raw in {"off", "local", "cloud", "auto"} else "off"
    cleanup_model_ov = _safe_non_secret_model(
        overrides.get("cleanup_model") or cleanup_ov.get("actual_active_model"),
        known_secrets=known_secrets,
    )
    cleanup_model_env = cleanup_model_ov or _safe_non_secret_model(
        env.get("GIDEON_DICTATION_CLEANUP_MODEL"),
        known_secrets=known_secrets,
    )
    cleanup_local_url = bool(str(env.get("GIDEON_DICTATION_CLEANUP_LOCAL_URL") or "").strip())
    gemini_cleanup_label = f"{_DEFAULT_GEMINI_CLEANUP_MODEL} (gemini)"
    groq_cleanup_label = f"{_DEFAULT_GROQ_CLEANUP_MODEL} (groq)"
    if cleanup_mode_env == "off":
        cleanup_default = "off (raw)"
        cleanup_manual = None
        cleanup_fb: list[str] = ["raw (passthrough)"]
    elif cleanup_mode_env == "local":
        cleanup_default = "qwen3:1.7b (local)"
        cleanup_manual = cleanup_model_env or "local"
        cleanup_fb = ["raw (passthrough)"]
    elif cleanup_mode_env == "cloud":
        cloud_def = (
            gemini_cleanup_label
            if has_gemini
            else (groq_cleanup_label if has_groq else "raw (passthrough)")
        )
        cleanup_default = cloud_def
        cleanup_manual = cleanup_model_env or None
        cleanup_fb = [
            m for m in (
                gemini_cleanup_label if has_gemini else "",
                groq_cleanup_label if has_groq else "",
                "raw (passthrough)",
            )
            if m and m != cloud_def
        ]
    elif cleanup_mode_env == "auto":
        if cleanup_local_url:
            cleanup_default = "qwen3:1.7b (local)"
        elif has_gemini:
            cleanup_default = gemini_cleanup_label
        elif has_groq:
            cleanup_default = groq_cleanup_label
        else:
            cleanup_default = "raw (passthrough)"
        cleanup_manual = cleanup_model_env or None
        cleanup_fb = [
            m for m in (
                gemini_cleanup_label if has_gemini else "",
                groq_cleanup_label if has_groq else "",
                "raw (passthrough)",
            )
            if m and m != cleanup_default
        ]
    else:
        cleanup_default = "off (raw)"
        cleanup_manual = cleanup_model_env or None
        cleanup_fb = ["raw (passthrough)"]

    cleanup_provider = (
        "local" if (cleanup_mode_env == "local" or (cleanup_mode_env == "auto" and cleanup_local_url))
        else ("groq" if (cleanup_mode_env in {"cloud", "auto"} and "/" in cleanup_model_env)
              else ("gemini" if (cleanup_mode_env in {"cloud", "auto"} and has_gemini)
                    else ("groq" if (cleanup_mode_env in {"cloud", "auto"} and has_groq) else "none")))
    )
    cleanup_opts = ["off", "auto", "cloud"] + (["local"] if cleanup_local_url else [])
    cleanup = _resolve_role(
        role="cleanup",
        label="Dictation Cleanup",
        provider=cleanup_provider,
        cred_vars=("GEMINI_API_KEY", "GEMINI_API_KEYS", "gemini_keys.txt", "GROQ_API_KEY", "GIDEON_DICTATION_CLEANUP_API_KEY"),
        any_present=has_groq or has_gemini or has_cleanup_custom,
        manual_env=cleanup_manual,
        default_model=cleanup_default,
        fallback_chain=cleanup_fb,
        options=cleanup_opts,
        allow_local_without_key=True,
    )

    roles = {
        "transcription": transcription,
        "live": live,
        "routing": routing,
        "reasoning": reasoning,
        "tts": tts,
        "cleanup": cleanup,
    }
    return {
        "roles": roles,
        "role_order": list(PROVIDER_ROLES),
        "credentials_present": dict(cred_present),
        "gemini_key_count": file_gemini_count,
        "keys_scanned_from_path": False,
    }


# ---------------------------------------------------------------------------
# Installed / Warm Optional Services Introspection
# ---------------------------------------------------------------------------


def format_idle_remaining(seconds: Optional[float]) -> str:
    """Format remaining idle exit seconds concisely for tray menu labels."""
    if seconds is None:
        return ""
    secs = max(0, int(round(float(seconds))))
    if secs <= 0:
        return "exiting"
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    if rem == 0:
        return f"{mins}m"
    return f"{mins}m {rem}s"


def _compute_idle_remaining(
    deadline: Any,
    now_monotonic: float,
) -> Optional[float]:
    if deadline is None:
        return None
    try:
        rem = float(deadline) - float(now_monotonic)
    except (TypeError, ValueError):
        return None
    if rem <= 0.0:
        return 0.0
    return round(rem, 1)


def _proc_is_alive(proc: Any) -> bool:
    if proc is None:
        return False
    poll = getattr(proc, "poll", None)
    if callable(poll):
        try:
            return poll() is None
        except Exception:
            return False
    return bool(getattr(proc, "is_alive", False) or getattr(proc, "pid", None))


def inspect_optional_services(
    daemon: Any = None,
    root: Optional[Path | str] = None,
    *,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
    lyrics_probe_fn: Optional[Callable[..., dict[str, Any]]] = None,
    now_monotonic: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Return installed optional services with warm state and remaining idle time.

    Uninstalled components are omitted completely so the tray menu never offers
    dead controls.
    """
    repo_root = Path(root) if root is not None else ROOT
    resolver = shutil.which if which_fn is None else which_fn
    probe_host_paths = which_fn is None
    now_m = time.monotonic() if now_monotonic is None else float(now_monotonic)

    services: list[dict[str, Any]] = []

    # 1. Codex CLI
    codex_path = resolver("codex")
    if not codex_path and probe_host_paths:
        local_app = os.environ.get("LOCALAPPDATA", "")
        app_data = os.environ.get("APPDATA", "")
        for cand in (
            Path(app_data) / "npm" / "codex.cmd" if app_data else None,
            Path(app_data) / "npm" / "codex.exe" if app_data else None,
            Path(local_app) / "Programs" / "nodejs-22.23.4" / "codex.cmd" if local_app else None,
        ):
            if cand is not None and cand.is_file():
                codex_path = str(cand)
                break
    codex_proc = getattr(daemon, "_codex_proc", None) if daemon is not None else None
    codex_engine = getattr(daemon, "codex_engine", None) or getattr(daemon, "_codex", None) if daemon is not None else None
    if codex_path or codex_engine is not None or _proc_is_alive(codex_proc):
        warm_until = getattr(daemon, "_gideon_warm_until", None) if daemon is not None else None
        warm_backend = str(getattr(daemon, "_gideon_warm_backend", "codex") or "codex").lower() if daemon is not None else "codex"
        codex_idle_rem = _compute_idle_remaining(warm_until, now_m) if warm_backend == "codex" else None
        explicit_rem = getattr(daemon, "codex_idle_remaining_s", None) if daemon is not None else None
        if explicit_rem is not None:
            try:
                codex_idle_rem = max(0.0, round(float(explicit_rem), 1))
            except (TypeError, ValueError):
                pass
        active_job = getattr(daemon, "_active_codex_job", None) if daemon is not None else None
        is_warm = bool(
            _proc_is_alive(codex_proc)
            or active_job is not None
            or (codex_idle_rem is not None and codex_idle_rem > 0.0)
            or bool(getattr(codex_engine, "is_warm", False))
        )
        if active_job is not None:
            status = "active"
            detail = "Active job"
        elif is_warm:
            status = "warm"
            rem_label = format_idle_remaining(codex_idle_rem)
            detail = f"Warm (exits in {rem_label})" if rem_label else "Warm"
        else:
            status = "idle"
            detail = "Cold (0 MB)"
        services.append(
            {
                "id": "codex",
                "label": "Codex CLI",
                "installed": True,
                "warm": is_warm,
                "idle_remaining_s": codex_idle_rem if is_warm else None,
                "status": status,
                "detail": detail,
                "can_unload": is_warm,
            }
        )

    # 2. Antigravity CLI (agy)
    agy_path = resolver("agy")
    if not agy_path and probe_host_paths:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            cand = Path(local_app) / "agy" / "bin" / "agy.exe"
            if cand.is_file():
                agy_path = str(cand)
    agy_proc = getattr(daemon, "_agy_proc", None) if daemon is not None else None
    agy_engine = (
        getattr(daemon, "agy_engine", None)
        or getattr(daemon, "agy", None)
        or getattr(daemon, "_agy", None)
        if daemon is not None
        else None
    )
    if agy_path or agy_engine is not None or _proc_is_alive(agy_proc):
        agy_rem = getattr(daemon, "agy_idle_remaining_s", None) if daemon is not None else None
        if agy_rem is not None:
            try:
                agy_rem = max(0.0, round(float(agy_rem), 1))
            except (TypeError, ValueError):
                agy_rem = None
        else:
            warm_until = getattr(daemon, "_gideon_warm_until", None) if daemon is not None else None
            warm_backend = str(getattr(daemon, "_gideon_warm_backend", "") or "").lower() if daemon is not None else ""
            if warm_backend == "agy":
                agy_rem = _compute_idle_remaining(warm_until, now_m)
        is_warm = bool(
            _proc_is_alive(agy_proc)
            or (agy_rem is not None and agy_rem > 0.0)
            or bool(getattr(agy_engine, "is_warm", False))
        )
        rem_label = format_idle_remaining(agy_rem)
        services.append(
            {
                "id": "agy",
                "label": "Antigravity CLI (agy)",
                "installed": True,
                "warm": is_warm,
                "idle_remaining_s": agy_rem if is_warm else None,
                "status": "warm" if is_warm else "idle",
                "detail": (f"Warm (exits in {rem_label})" if rem_label else "Warm") if is_warm else "Cold (0 MB)",
                "can_unload": is_warm,
            }
        )

    # 3. WhatsApp Courier
    if (repo_root / "wa_courier" / "wa_send.mjs").is_file():
        wa_proc = getattr(daemon, "_wa_proc", None) if daemon is not None else None
        wa_warm = _proc_is_alive(wa_proc)
        services.append(
            {
                "id": "wa_courier",
                "label": "WhatsApp Courier",
                "installed": True,
                "warm": wa_warm,
                "idle_remaining_s": None,
                "status": "warm" if wa_warm else "idle",
                "detail": "Running" if wa_warm else "On-demand (0 MB)",
                "can_unload": wa_warm,
            }
        )

    # 4. Native Plasma HUD
    if (repo_root / "hud_win.py").is_file():
        hud_proc = getattr(daemon, "_hud_proc", None) if daemon is not None else None
        hud_warm = bool(
            _proc_is_alive(hud_proc)
            or (daemon is not None and bool(getattr(daemon, "hud_alive", False)))
        )
        services.append(
            {
                "id": "hud",
                "label": "Plasma HUD",
                "installed": True,
                "warm": hud_warm,
                "idle_remaining_s": None,
                "status": "warm" if hud_warm else "idle",
                "detail": "Running" if hud_warm else "Stopped",
                "can_unload": hud_warm,
            }
        )

    # 5. Answer View
    if (repo_root / "answer_view_win.py").is_file():
        av_proc = getattr(daemon, "_answer_view_proc", None) if daemon is not None else None
        av_warm = bool(
            _proc_is_alive(av_proc)
            or (daemon is not None and bool(getattr(daemon, "answer_view_open", False)))
        )
        services.append(
            {
                "id": "answer_view",
                "label": "Answer View",
                "installed": True,
                "warm": av_warm,
                "idle_remaining_s": None,
                "status": "warm" if av_warm else "idle",
                "detail": "Open" if av_warm else "On-demand",
                "can_unload": av_warm,
            }
        )

    # 6. Windhawk Dynamic Island Lyrics probe
    probe_result: Optional[dict[str, Any]] = None
    if lyrics_probe_fn is not None:
        try:
            probe_result = dict(lyrics_probe_fn() or {})
        except Exception:
            probe_result = None
    else:
        try:
            from lyrics_sync_win import probe_dynamic_island_lyrics_status

            probe_result = dict(probe_dynamic_island_lyrics_status() or {})
        except Exception:
            probe_result = None

    if probe_result and bool(probe_result.get("community_mod_installed")):
        mod_enabled = probe_result.get("community_mod_enabled")
        mod_status = str(probe_result.get("status") or "unknown")
        version = str(probe_result.get("community_mod_version") or "").strip()
        cached_count = int(probe_result.get("cached_file_count") or 0)
        if mod_enabled is True:
            detail = f"Enabled (cache: {cached_count})"
        elif mod_enabled is False:
            detail = f"Disabled (cache: {cached_count})"
        else:
            detail = f"Status unknown (cache: {cached_count})"
        if version:
            detail = f"v{version} · {detail}"
        services.append(
            {
                "id": "lyrics",
                "label": "Windhawk Lyrics Island",
                "installed": True,
                "warm": mod_enabled is True,
                "idle_remaining_s": None,
                "status": mod_status,
                "detail": detail,
                "visibility_confirmed": bool(probe_result.get("visibility_confirmed", False)),
                "can_unload": False,
            }
        )

    return services


# ---------------------------------------------------------------------------
# Quick Health Summary Helper (Independent of Doctor Card)
# ---------------------------------------------------------------------------


def run_quick_health_summary(
    doctor_runner: Optional[Callable[..., dict[str, Any]]] = None,
    *,
    extra_secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """Run ``doctor_win.run_doctor(quick=True)`` and return a redacted summary.

    Returns both a clean human-readable ``summary_text`` and a validated
    ``AnswerDocument``-compatible ``answer_payload`` dict so the tray menu can
    display results immediately in Answer View or a dialog without blocking the
    UI thread or depending on any future Doctor card.
    """
    secrets = list(_collect_env_secrets())
    secrets.extend(str(s) for s in extra_secrets if s)

    runner = doctor_runner
    if runner is None:
        from doctor_win import run_doctor

        def runner(**kwargs: Any) -> dict[str, Any]:
            return run_doctor(**kwargs)

    now_ts = time.time()
    try:
        report = runner(quick=True)
    except Exception as exc:
        err_msg = _redact_text(f"{type(exc).__name__}: {exc}", secrets)
        summary_text = f"GIDEON Quick Health Check failed to run.\n{err_msg}"
        payload = {
            "answer_id": f"ans_health_{uuid.uuid4().hex[:8]}",
            "title": "Quick Health Check",
            "question": "Is GIDEON healthy?",
            "short_answer": "Health check error",
            "prose": summary_text,
            "items": [],
            "equations": [],
            "note": "Redacted diagnostic output (quick mode).",
            "speech_summary": "The quick health check hit an error.",
            "attachment": None,
            "list_id": "",
            "provider": "doctor_win",
            "status": "error",
            "created_ts": now_ts,
            "expires_at": 0.0,
        }
        return {
            "ok": False,
            "status": "error",
            "title": "Quick Health Check",
            "short_summary": "Quick Health: error",
            "summary_text": summary_text,
            "counts": {"ok": 0, "slow": 0, "rate_limited": 0, "warn": 0, "failed": 1, "skipped": 0},
            "elapsed_ms": 0.0,
            "answer_payload": payload,
        }

    raw_summary = report.get("summary") if isinstance(report, Mapping) else {}
    summary = raw_summary if isinstance(raw_summary, Mapping) else {}
    checks = list(report.get("checks") or []) if isinstance(report, Mapping) else []
    elapsed_ms = float(report.get("elapsed_ms") or 0.0) if isinstance(report, Mapping) else 0.0

    counts = {
        "ok": int(summary.get("ok", summary.get("healthy", 0)) or 0),
        "slow": int(summary.get("slow", 0) or 0),
        "rate_limited": int(summary.get("rate_limited", 0) or 0),
        "warn": int(summary.get("warn", 0) or 0),
        "failed": int(summary.get("failed", 0) or 0),
        "skipped": int(summary.get("skipped", 0) or 0),
    }

    report_ok = bool(report.get("ok", counts["failed"] == 0)) if isinstance(report, Mapping) else False
    if not report_ok or counts["failed"] > 0:
        status = "fail"
        headline = f"{counts['failed']} failed, {counts['ok']} ok"
    elif counts["warn"] > 0 or counts["rate_limited"] > 0 or counts["slow"] > 0:
        status = "degraded"
        headline = f"{counts['ok']} ok, {counts['warn'] + counts['rate_limited'] + counts['slow']} warning(s)"
    else:
        status = "ok"
        headline = f"All {counts['ok']} checks passed"

    items: list[dict[str, Any]] = []
    lines = [
        f"Quick Health Check ({elapsed_ms:.0f} ms): {headline}",
        (
            f"OK: {counts['ok']} | Slow: {counts['slow']} | 429: {counts['rate_limited']} | "
            f"Degraded: {counts['warn']} | Fail: {counts['failed']} | Skip: {counts['skipped']}"
        ),
    ]

    for idx, entry in enumerate(checks, start=1):
        if not isinstance(entry, Mapping):
            continue
        target = _redact_text(str(entry.get("target") or entry.get("id") or f"check-{idx}"), secrets)
        check_status = _redact_text(str(entry.get("status_label") or entry.get("status") or "UNKNOWN"), secrets)
        detail = _redact_text(str(entry.get("detail") or entry.get("error") or ""), secrets)
        lat = entry.get("latency_ms")
        lat_str = f"{float(lat):.0f} ms" if isinstance(lat, (int, float)) else ""
        item_detail = " · ".join(part for part in (check_status, detail) if part)
        items.append(
            {
                "index": idx,
                "name": target,
                "size": lat_str,
                "detail": item_detail,
                "path": "",
            }
        )
        line_suffix = f" ({lat_str})" if lat_str else ""
        line_detail = f" - {detail}" if detail else ""
        lines.append(f"{idx}. [{check_status}] {target}{line_suffix}{line_detail}")

    summary_text = _redact_text("\n".join(lines), secrets)
    short_summary = _redact_text(f"Quick Health: {headline}", secrets)
    speech_summary = _redact_text(
        f"Quick health check finished: {headline}."
        + (f" {counts['skipped']} checks were skipped." if counts["skipped"] else ""),
        secrets,
    )

    answer_payload = {
        "answer_id": f"ans_health_{uuid.uuid4().hex[:8]}",
        "title": "Quick Health Check",
        "question": "Is GIDEON healthy?",
        "short_answer": _redact_text(headline, secrets),
        "prose": summary_text,
        "items": items,
        "equations": [],
        "note": "Redacted diagnostic output (quick mode). Skipped probes are unknown.",
        "speech_summary": speech_summary,
        "attachment": None,
        "list_id": "",
        "provider": "doctor_win",
        "status": "ok" if status == "ok" else status,
        "created_ts": now_ts,
        "expires_at": 0.0,
    }

    # Validate against AnswerDocument schema when available without failing standalone.
    try:
        from answer_view_win import validate_answer_payload

        _valid, _warnings, doc = validate_answer_payload(answer_payload)
        answer_payload = doc.to_dict()
    except Exception:
        pass

    return {
        "ok": report_ok and counts["failed"] == 0,
        "status": status,
        "title": "Quick Health Check",
        "short_summary": short_summary,
        "summary_text": summary_text,
        "counts": counts,
        "elapsed_ms": round(elapsed_ms, 1),
        "answer_payload": answer_payload,
    }


# ---------------------------------------------------------------------------
# Clean Single-Instance Restart Helper
# ---------------------------------------------------------------------------


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def trigger_clean_restart(
    stop_event: Any,
    *,
    manage_script: Optional[Path | str] = None,
    launcher: Optional[Callable[[list[str]], Any]] = None,
    powershell_exe: str = "powershell",
) -> dict[str, Any]:
    """Launch ``manage_gideon.ps1 -Action restart`` detached, then signal stop.

    Signaling ``stop_event.set()`` only after spawning the restart helper lets
    the current daemon release its single-instance mutex cleanly before the new
    process finishes binding hotkeys and creating its single tray icon.

    On Windows, this avoids combining ``DETACHED_PROCESS`` with
    ``CREATE_NO_WINDOW`` (mutually exclusive), attempts
    ``CREATE_BREAKAWAY_FROM_JOB`` so Task Scheduler's Job Object termination
    does not kill the restart helper mid-restart, and logs output to
    ``%LOCALAPPDATA%\\gideon-win\\logs\\restart.log``.
    """
    script_path = Path(manage_script) if manage_script is not None else DEFAULT_MANAGE_SCRIPT
    local_app_data = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    log_path = local_app_data / "gideon-win" / "logs" / "restart.log"
    ps_script = (
        f"$log = {_ps_single_quote(str(log_path))}; "
        "New-Item -ItemType Directory -Force -Path (Split-Path -Parent $log) | Out-Null; "
        f"try {{ \"$(Get-Date -Format o) Starting restart...\" | Out-File -FilePath $log -Append -Encoding utf8; "
        "Start-Sleep -Milliseconds 600; "
        f"& {_ps_single_quote(str(script_path))} -Action restart *>&1 | Out-File -FilePath $log -Append -Encoding utf8 }} "
        "catch { (\"$(Get-Date -Format o) RESTART ERROR: \" + ($_ | Out-String)) | Out-File -FilePath $log -Append -Encoding utf8; exit 1 }"
    )
    cmd = [
        str(powershell_exe or "powershell"),
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-Command",
        ps_script,
    ]

    if launcher is None and not script_path.is_file():
        return {
            "ok": False,
            "command": cmd,
            "stop_signaled": False,
            "pid": None,
            "error": f"Restart script not found: {script_path}",
        }

    try:
        if launcher is not None:
            proc = launcher(cmd)
        else:
            popen_kwargs: dict[str, Any] = {
                "cwd": str(script_path.parent),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            }
            if os.name == "nt":
                primary_flags = (
                    _CREATE_BREAKAWAY_FROM_JOB
                    | _CREATE_NEW_PROCESS_GROUP
                    | _CREATE_NO_WINDOW
                )
                fallback_flags = _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW
                try:
                    proc = subprocess.Popen(cmd, creationflags=primary_flags, **popen_kwargs)
                except OSError:
                    proc = subprocess.Popen(cmd, creationflags=fallback_flags, **popen_kwargs)
            else:
                popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(cmd, **popen_kwargs)
    except Exception as exc:
        return {
            "ok": False,
            "command": cmd,
            "stop_signaled": False,
            "pid": None,
            "error": f"{type(exc).__name__}: {exc}",
        }

    stop_signaled = False
    if stop_event is not None and callable(getattr(stop_event, "set", None)):
        stop_event.set()
        stop_signaled = True

    return {
        "ok": True,
        "command": cmd,
        "stop_signaled": stop_signaled,
        "pid": getattr(proc, "pid", None),
        "error": "",
    }


# ---------------------------------------------------------------------------
# Gaming Mode Controller
# ---------------------------------------------------------------------------


_DEFAULT_GAMING_PREFS: dict[str, Any] = {
    "hud_enabled": True,
    "hud_style": "plasma_pill",
    "cleanup_mode": "off",
    "answer_view_enabled": True,
}


class GamingModeController:
    """Toggle low-overhead Gaming Mode while preserving exact prior preferences.

    Sheds optional UI (HUD, Answer View, transcript cleanup) and calls
    ``unload_idle_fn`` for expensive idle services, while explicitly keeping
    dictation, hotkeys, and essential voice active. Restores exact prior
    preferences on exit.
    """

    def __init__(
        self,
        *,
        initial_preferences: Optional[Mapping[str, Any]] = None,
        get_preferences: Optional[Callable[[], Mapping[str, Any]]] = None,
        apply_preferences: Optional[Callable[[dict[str, Any]], Any]] = None,
        unload_idle_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._get_preferences = get_preferences
        self._apply_preferences = apply_preferences
        self._unload_idle_fn = unload_idle_fn
        self._active = False
        self._saved_preferences: Optional[dict[str, Any]] = None
        self._preferences = self._normalize_prefs(initial_preferences)

    @staticmethod
    def _normalize_prefs(raw: Optional[Mapping[str, Any]]) -> dict[str, Any]:
        src = raw if isinstance(raw, Mapping) else {}
        return {
            "hud_enabled": bool(src.get("hud_enabled", _DEFAULT_GAMING_PREFS["hud_enabled"])),
            "hud_style": validate_hud_style(src.get("hud_style"), default=_DEFAULT_GAMING_PREFS["hud_style"]),
            "cleanup_mode": validate_cleanup_mode(src.get("cleanup_mode"), default=_DEFAULT_GAMING_PREFS["cleanup_mode"]),
            "answer_view_enabled": bool(
                src.get("answer_view_enabled", _DEFAULT_GAMING_PREFS["answer_view_enabled"])
            ),
        }

    def _read_current_locked(self) -> dict[str, Any]:
        if self._get_preferences is not None:
            self._preferences = self._normalize_prefs(self._get_preferences())
        return dict(self._preferences)

    def _build_status_locked(
        self,
        *,
        unloaded_idle: bool = False,
        unload_error: str = "",
        restored: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        return {
            "active": self._active,
            "current_preferences": dict(self._preferences),
            "saved_preferences": dict(self._saved_preferences) if self._saved_preferences is not None else None,
            "restored_preferences": dict(restored) if restored is not None else None,
            "dictation_active": True,
            "hotkeys_active": True,
            "essential_voice_active": True,
            "unloaded_idle": bool(unloaded_idle),
            "unload_error": unload_error,
        }

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def enter(self) -> dict[str, Any]:
        with self._lock:
            if self._active:
                return self._build_status_locked()
            prior = self._read_current_locked()
            self._saved_preferences = dict(prior)

            gaming_prefs = {
                "hud_enabled": False,
                "hud_style": "compact_bottom_pill",
                "cleanup_mode": "off",
                "answer_view_enabled": False,
            }
            self._preferences = dict(gaming_prefs)
            self._active = True

            if self._apply_preferences is not None:
                self._apply_preferences(dict(gaming_prefs))

            unloaded_idle = False
            unload_error = ""
            if self._unload_idle_fn is not None:
                try:
                    self._unload_idle_fn()
                    unloaded_idle = True
                except Exception as exc:
                    unload_error = f"{type(exc).__name__}: {exc}"

            return self._build_status_locked(
                unloaded_idle=unloaded_idle,
                unload_error=unload_error,
            )

    def exit(self) -> dict[str, Any]:
        with self._lock:
            if not self._active:
                return self._build_status_locked()
            restored = dict(self._saved_preferences or _DEFAULT_GAMING_PREFS)
            self._preferences = dict(restored)
            self._saved_preferences = None
            self._active = False

            if self._apply_preferences is not None:
                self._apply_preferences(dict(restored))

            return self._build_status_locked(restored=restored)

    def toggle(self) -> dict[str, Any]:
        with self._lock:
            return self.exit() if self._active else self.enter()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._build_status_locked()


# ---------------------------------------------------------------------------
# Pure-Data Tray Menu Model Builder (Headlessly Testable)
# ---------------------------------------------------------------------------


def build_tray_menu_model(
    *,
    voice_mode: str = "live",
    live_voice: str = "Jori",
    live_voices: Sequence[str] = LIVE_VOICES,
    live_model: Optional[str] = None,
    hud_style: str = "plasma_pill",
    cleanup_mode: str = "off",
    gaming_mode: bool = False,
    provider_roles: Optional[Mapping[str, Any]] = None,
    optional_services: Optional[Sequence[Mapping[str, Any]]] = None,
    environ: Optional[Mapping[str, str]] = None,
    app_title: str = "GIDEON (Windows)",
) -> dict[str, Any]:
    """Build a pure-data representation of the Windows tray menu.

    Preserves all existing controls (Live/Classic switch, Live Voice radio list,
    Unload Engines, Open Music Folder, Quit) and adds Restart, Quick Health Check,
    HUD Style, Dictation Cleanup, Providers & Models (presence-only), Warm
    Services (installed-only), and Gaming Mode.
    """
    norm_voice_mode = "classic" if str(voice_mode or "").strip().lower() == "classic" else "live"
    norm_hud_style = validate_hud_style(hud_style)
    norm_cleanup = validate_cleanup_mode(cleanup_mode)
    is_gaming = bool(gaming_mode)

    if provider_roles is None:
        roles_report = inspect_provider_roles(environ=environ)
    elif "roles" in provider_roles and isinstance(provider_roles["roles"], Mapping):
        roles_report = dict(provider_roles)
    else:
        roles_report = {"roles": dict(provider_roles), "role_order": list(provider_roles.keys())}

    roles_map = roles_report.get("roles", {}) if isinstance(roles_report.get("roles"), Mapping) else {}
    role_order = list(roles_report.get("role_order") or PROVIDER_ROLES)

    # Voice submenu (preserves existing LIVE_VOICES radio selection).
    voice_children = [
        {
            "id": f"live_voice:{v.lower()}",
            "label": str(v),
            "kind": "radio",
            "enabled": True,
            "checked": str(v).lower() == str(live_voice or "").strip().lower(),
            "action": "set_live_voice",
            "value": str(v),
        }
        for v in live_voices
    ]

    # HUD style submenu.
    hud_children = [
        {
            "id": f"hud_style:{key}",
            "label": label,
            "kind": "radio",
            "enabled": True,
            "checked": key == norm_hud_style,
            "action": "set_hud_style",
            "value": key,
        }
        for key, label in HUD_STYLES
    ]

    # Dictation cleanup submenu.
    cleanup_children = [
        {
            "id": f"cleanup_mode:{key}",
            "label": label,
            "kind": "radio",
            "enabled": True,
            "checked": key == norm_cleanup,
            "action": "set_cleanup_mode",
            "value": key,
        }
        for key, label in CLEANUP_MODES
    ]

    # Providers & Models submenu (presence-only, never displays key values).
    provider_children: list[dict[str, Any]] = []
    for role_key in role_order:
        info = roles_map.get(role_key)
        if not isinstance(info, Mapping):
            continue
        role_label = str(info.get("label") or role_key.title())
        active_model = str(info.get("actual_active_model") or "unconfigured")
        source = str(info.get("selection_source") or "default")
        manual = info.get("manual_selection")
        fallbacks = [str(f) for f in (info.get("automatic_fallback") or [])]
        creds = info.get("credentials") or []

        cred_summary_parts = []
        for cred in creds:
            if not isinstance(cred, Mapping):
                continue
            env_name = str(cred.get("env") or "")
            present = bool(cred.get("present"))
            count = cred.get("count")
            if env_name:
                if present and isinstance(count, int) and count > 0:
                    cred_summary_parts.append(f"{env_name}: present ({count} keys)")
                else:
                    cred_summary_parts.append(f"{env_name}: {'present' if present else 'missing'}")

        sub_items: list[dict[str, Any]] = [
            {
                "id": f"provider:{role_key}:active",
                "label": f"Active: {active_model} ({source})",
                "kind": "info",
                "enabled": False,
                "checked": False,
                "action": None,
                "value": active_model,
            },
            {
                "id": f"provider:{role_key}:manual",
                "label": f"Manual: {manual or 'auto'}",
                "kind": "info",
                "enabled": False,
                "checked": False,
                "action": None,
                "value": manual,
            },
            {
                "id": f"provider:{role_key}:fallback",
                "label": f"Fallback: {', '.join(fallbacks) if fallbacks else 'none'}",
                "kind": "info",
                "enabled": False,
                "checked": False,
                "action": None,
                "value": fallbacks,
            },
        ]
        if cred_summary_parts:
            sub_items.append(
                {
                    "id": f"provider:{role_key}:creds",
                    "label": "Keys: " + ", ".join(cred_summary_parts),
                    "kind": "info",
                    "enabled": False,
                    "checked": False,
                    "action": None,
                    "value": {str(c.get("env")): bool(c.get("present")) for c in creds if isinstance(c, Mapping) and c.get("env")},
                }
            )
        if role_key == "live":
            live_role_catalog = (
                info.get("model_catalog")
                if isinstance(info.get("model_catalog"), Mapping)
                else LIVE_MODEL_CATALOG
            )
            selected_live_model = str(live_model or active_model or _DEFAULT_LIVE_MODEL).strip()
            for model_id, spec in live_role_catalog.items():
                label = str(spec.get("label") or model_id) if isinstance(spec, Mapping) else str(model_id)
                sub_items.append(
                    {
                        "id": f"live_model:{model_id}",
                        "label": label,
                        "kind": "radio",
                        "enabled": True,
                        "checked": str(model_id) == selected_live_model,
                        "action": "set_live_model",
                        "value": str(model_id),
                    }
                )
        provider_children.append(
            {
                "id": f"provider:{role_key}",
                "label": f"{role_label}: {active_model}",
                "kind": "submenu",
                "enabled": True,
                "checked": False,
                "action": None,
                "value": role_key,
                "children": sub_items,
            }
        )

    # Warm Services submenu (installed-only).
    installed_list = [
        dict(svc)
        for svc in (optional_services or ())
        if isinstance(svc, Mapping) and bool(svc.get("installed", True))
    ]
    if installed_list:
        service_children = []
        for svc in installed_list:
            svc_id = str(svc.get("id") or "service")
            svc_label = str(svc.get("label") or svc_id)
            svc_detail = str(svc.get("detail") or svc.get("status") or "installed")
            service_children.append(
                {
                    "id": f"service:{svc_id}",
                    "label": f"{svc_label} — {svc_detail}",
                    "kind": "action" if svc.get("can_unload") else "info",
                    "enabled": bool(svc.get("can_unload")),
                    "checked": bool(svc.get("warm")),
                    "action": f"unload_service:{svc_id}" if svc.get("can_unload") else None,
                    "value": svc_id,
                }
            )
    else:
        service_children = [
            {
                "id": "service:none",
                "label": "No optional services installed",
                "kind": "info",
                "enabled": False,
                "checked": False,
                "action": None,
                "value": None,
            }
        ]

    items: list[dict[str, Any]] = [
        {
            "id": "header",
            "label": str(app_title),
            "kind": "header",
            "enabled": False,
            "checked": False,
            "action": None,
            "value": None,
        },
        {"id": "sep_top", "label": "", "kind": "separator", "enabled": False, "checked": False, "action": None, "value": None},
        {
            "id": "voice_mode",
            "label": (
                "Voice Mode: Gemini Live"
                if norm_voice_mode == "live"
                else "Voice Mode: Classic (Fish Audio)"
            ),
            "kind": "toggle",
            "enabled": True,
            "checked": norm_voice_mode == "live",
            "action": "toggle_voice_mode",
            "value": norm_voice_mode,
        },
        {
            "id": "live_voice",
            "label": "Live Voice",
            "kind": "submenu",
            "enabled": True,
            "checked": False,
            "action": None,
            "value": live_voice,
            "children": voice_children,
        },
        {
            "id": "hud_style",
            "label": "HUD Style",
            "kind": "submenu",
            "enabled": True,
            "checked": False,
            "action": None,
            "value": norm_hud_style,
            "children": hud_children,
        },
        {
            "id": "cleanup_mode",
            "label": "Dictation Cleanup",
            "kind": "submenu",
            "enabled": True,
            "checked": False,
            "action": None,
            "value": norm_cleanup,
            "children": cleanup_children,
        },
        {
            "id": "gaming_mode",
            "label": "Gaming Mode",
            "kind": "toggle",
            "enabled": True,
            "checked": is_gaming,
            "action": "toggle_gaming_mode",
            "value": is_gaming,
        },
        {"id": "sep_inspect", "label": "", "kind": "separator", "enabled": False, "checked": False, "action": None, "value": None},
        {
            "id": "providers_models",
            "label": "Providers & Models",
            "kind": "submenu",
            "enabled": True,
            "checked": False,
            "action": None,
            "value": None,
            "children": provider_children,
        },
        {
            "id": "warm_services",
            "label": "Warm Services",
            "kind": "submenu",
            "enabled": True,
            "checked": False,
            "action": None,
            "value": None,
            "children": service_children,
        },
        {"id": "sep_actions", "label": "", "kind": "separator", "enabled": False, "checked": False, "action": None, "value": None},
        {
            "id": "quick_health_check",
            "label": "Health Check (Quick)",
            "kind": "action",
            "enabled": True,
            "checked": False,
            "action": "quick_health_check",
            "value": None,
        },
        {
            "id": "unload_engines",
            "label": "Unload Engines (Bye Bye)",
            "kind": "action",
            "enabled": True,
            "checked": False,
            "action": "unload_engines",
            "value": None,
        },
        {
            "id": "open_music_folder",
            "label": "Open Music Folder",
            "kind": "action",
            "enabled": True,
            "checked": False,
            "action": "open_music_folder",
            "value": None,
        },
        {
            "id": "restart_gideon",
            "label": "Restart GIDEON",
            "kind": "action",
            "enabled": True,
            "checked": False,
            "action": "restart_gideon",
            "value": None,
        },
        {"id": "sep_quit", "label": "", "kind": "separator", "enabled": False, "checked": False, "action": None, "value": None},
        {
            "id": "quit",
            "label": "Quit",
            "kind": "action",
            "enabled": True,
            "checked": False,
            "action": "quit",
            "value": None,
        },
    ]

    return {
        "title": str(app_title),
        "dark_mode_preferred": True,
        "voice_mode": norm_voice_mode,
        "live_voice": str(live_voice),
        "hud_style": norm_hud_style,
        "cleanup_mode": norm_cleanup,
        "gaming_mode": is_gaming,
        "items": items,
    }


__all__ = [
    "CLEANUP_MODES",
    "DEFAULT_ICON_PATH",
    "DEFAULT_MANAGE_SCRIPT",
    "GamingModeController",
    "HUD_STYLES",
    "LIVE_MODELS",
    "LIVE_MODEL_CATALOG",
    "LIVE_VOICES",
    "PROVIDER_ROLES",
    "build_tray_icon_image",
    "build_tray_menu_model",
    "enable_windows_dark_menus",
    "format_idle_remaining",
    "generate_gideon_icon_image",
    "inspect_optional_services",
    "inspect_provider_roles",
    "run_quick_health_summary",
    "trigger_clean_restart",
    "validate_cleanup_mode",
    "validate_hud_style",
    "write_gideon_icon",
]
