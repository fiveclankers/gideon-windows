#!/usr/bin/env python3
"""GIDEON Windows Health Check ("Doctor").

Runs lightweight live probes in parallel across all GIDEON Windows subsystems:
1. GIDEON Daemon & HUD (process PIDs, state.json age, Named Pipes)
2. Gemini REST API Keys (per-key health against primary + fallback models)
3. Gemini Live WebSockets (setup handshake for gemini-4-live + gemini-transcribe-live-1)
4. Groq Whisper STT (tiny 0.35s 440Hz WAV transcription endpoint check)
5. Fish Audio TTS (lightweight authenticated WS/REST check, zero audio playback)
6. Codex Engine (binary, auth status, child PID, recent cooldown logs)
7. NectarLink Phone Bridge (devices.list)
8. Everything Search IPC (WM_COPYDATA query)
9. WhatsApp Courier (live verify=True status check, zero messages sent)
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
from dataclasses import asdict, dataclass, field
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import time
from typing import Any, Awaitable, Callable, Iterable, Optional, Sequence
import wave

import httpx

ROOT = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = Path.home() / ".config" / "gideon" / "gideon.env"

STATUS_OK = "OK"
STATUS_SLOW = "SLOW"
STATUS_RATE_LIMITED = "RATE_LIMITED"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"
STATUS_SKIP = "SKIP"

DEFAULT_TIMEOUT_S = 10.0
DEFAULT_SLOW_MS = 3000.0
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
FISH_WS_URL_DEFAULT = "wss://api.fish.audio/v1/tts/live"
FISH_CREDIT_URL = "https://api.fish.audio/wallet/self/api-credit"

_EXTRA_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)([?&]key=)[^&\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"), "Bearer [REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bgsk_[A-Za-z0-9\-_]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-(?:proj-|ant-|svcacct-)?[A-Za-z0-9\-_]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\b\d{7,15}@s\.whatsapp\.net\b"), "[REDACTED_JID]"),
    (re.compile(r"(?<!\w)\+\d{7,15}\b"), "[REDACTED_PHONE]"),
)

_STATUS_LABELS: dict[str, str] = {
    STATUS_OK: "OK",
    STATUS_SLOW: "SLOW",
    STATUS_RATE_LIMITED: "429 QUOTA",
    STATUS_WARN: "DEGRADED",
    STATUS_FAIL: "FAIL",
    STATUS_SKIP: "SKIP",
}

_ANSI_CODES: dict[str, str] = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "red": "\033[31m",
    "magenta": "\033[35m",
    "cyan": "\033[36m",
    "white": "\033[97m",
}

_STATUS_COLOR: dict[str, str] = {
    STATUS_OK: "green",
    STATUS_SLOW: "yellow",
    STATUS_RATE_LIMITED: "magenta",
    STATUS_WARN: "yellow",
    STATUS_FAIL: "red",
    STATUS_SKIP: "cyan",
}


@dataclass
class CheckResult:
    """Structured result for a single health probe."""

    id: str
    group: str
    target: str
    status: str
    latency_ms: Optional[float] = None
    detail: str = ""
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if self.latency_ms is not None:
            payload["latency_ms"] = round(float(self.latency_ms), 1)
        payload["status_label"] = _STATUS_LABELS.get(self.status, self.status)
        return _redact_value(payload)


def load_env_file(path: Optional[Path] = None) -> Optional[Path]:
    """Load key=value pairs from gideon.env without overriding existing env vars."""
    override = os.environ.get("GIDEON_ENV_FILE", "").strip()
    env_path = Path(path or (override if override else DEFAULT_ENV_FILE)).expanduser()
    if not env_path.is_file():
        return None
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.lstrip("\ufeff").strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        return None
    return env_path


def mask_key(key: str, index: Optional[int] = None) -> str:
    """Return a masked key label like ``Key #1 (...XXXX)`` without leaking secrets."""
    clean = str(key or "").strip()
    suffix = f"...{clean[-4:]}" if len(clean) >= 4 else "***"
    if index is not None:
        return f"Key #{index} ({suffix})"
    return f"({suffix})"


def _collect_known_secrets(extra: Iterable[str] = ()) -> list[str]:
    secrets: list[str] = []
    for env_name in (
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "FISH_API_KEY",
        "GIDEON_DICTATION_CLEANUP_API_KEY",
        "OPENAI_API_KEY",
    ):
        val = os.environ.get(env_name, "").strip()
        if len(val) >= 6:
            secrets.append(val)
    for part in os.environ.get("GEMINI_API_KEYS", "").split(","):
        cleaned = part.strip()
        if len(cleaned) >= 6:
            secrets.append(cleaned)
    try:
        import decision_router

        for k in decision_router.gemini_api_keys():
            if len(k) >= 6:
                secrets.append(k)
    except Exception:
        pass
    for item in extra:
        s = str(item or "").strip()
        if len(s) >= 6:
            secrets.append(s)
    # Longest first so partial substrings don't mask longer secrets imperfectly.
    return sorted(set(secrets), key=len, reverse=True)


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub API keys, bearer tokens, and phone numbers from any output string."""
    if not text:
        return ""
    cleaned = str(text)
    for secret in _collect_known_secrets(extra_secrets):
        cleaned = cleaned.replace(secret, "[REDACTED]")
    try:
        from conversation_store_win import redact_secrets as _store_redact

        cleaned = _store_redact(cleaned)
    except Exception:
        pass
    for pattern, repl in _EXTRA_SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return " ".join(cleaned.split())


def _redact_value(value: Any, extra_secrets: Iterable[str] = ()) -> Any:
    """Recursively scrub secrets from all strings inside JSON-like structures."""
    if isinstance(value, str):
        return redact_text(value, extra_secrets)
    if isinstance(value, dict):
        return {k: _redact_value(v, extra_secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v, extra_secrets) for v in value]
    if isinstance(value, tuple):
        return [_redact_value(v, extra_secrets) for v in value]
    return value


def sanitize_untrusted(text: Any, max_len: int = 48) -> str:
    """Treat external/phone strings strictly as inert single-line data."""
    raw = str(text or "")
    stripped = "".join(ch if ch.isprintable() and ch not in "\r\n\t" else " " for ch in raw)
    collapsed = " ".join(stripped.split())
    if len(collapsed) > max_len:
        return collapsed[: max_len - 3] + "..."
    return collapsed


def classify_http_probe(
    status_code: int,
    latency_ms: float,
    body_text: str = "",
    *,
    slow_ms: float = DEFAULT_SLOW_MS,
) -> tuple[str, str]:
    """Classify an HTTP probe response into status + concise redacted detail."""
    low = body_text.lower()
    if status_code == 200:
        if latency_ms > slow_ms:
            return STATUS_SLOW, f"HTTP 200 (>{slow_ms / 1000:.0f}s)"
        return STATUS_OK, "HTTP 200"
    if status_code == 429 or "resource_exhausted" in low or "quota" in low or "rate limit" in low:
        return STATUS_RATE_LIMITED, f"HTTP {status_code} quota/rate-limit"
    if status_code in (401, 403):
        return STATUS_FAIL, f"HTTP {status_code} auth failed"
    if status_code == 404:
        return STATUS_FAIL, "HTTP 404 model/endpoint not found"
    if status_code == 503 and "high demand" in low:
        return STATUS_FAIL, "HTTP 503 high demand"
    if status_code >= 500:
        return STATUS_FAIL, f"HTTP {status_code} server error"
    return STATUS_FAIL, f"HTTP {status_code}"


def classify_ws_error(exc: BaseException) -> tuple[str, str]:
    """Classify a WebSocket connection/setup exception."""
    msg = redact_text(str(exc))
    low = msg.lower()
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    if status_code == 429 or "429" in low or "quota" in low or "resource_exhausted" in low:
        return STATUS_RATE_LIMITED, "429 quota/rate-limit"
    if "1011" in low or "high demand" in low or "overloaded" in low:
        return STATUS_RATE_LIMITED, "1011 high demand"
    if status_code in (401, 403) or "401" in low or "403" in low:
        return STATUS_FAIL, f"Auth failed ({status_code or '401/403'})"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return STATUS_FAIL, "WS handshake timeout"
    short = msg[:90] if msg else type(exc).__name__
    return STATUS_FAIL, f"{type(exc).__name__}: {short}"


def build_tiny_wav_bytes(duration_s: float = 0.35, sample_rate: int = 16000, freq_hz: float = 440.0) -> bytes:
    """Generate an in-memory mono PCM16 WAV clip (quiet 440Hz tone) for STT probing."""
    n_samples = max(160, int(round(duration_s * sample_rate)))
    samples = [int(1600 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)) for i in range(n_samples)]
    pcm = struct.pack("<" + "h" * len(samples), *samples)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _runtime_dir() -> Path:
    override = os.environ.get("GIDEON_RUNTIME_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
    return base / "gideon-win"


def _is_pid_alive(pid: Optional[int]) -> bool:
    """Check whether a Windows PID is currently alive (safe across elevation boundaries)."""
    if not pid or int(pid) <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_ulong(0)
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok and code.value == STILL_ACTIVE)
    finally:
        k32.CloseHandle(handle)


def _list_named_pipes() -> set[str]:
    """List lowercase Windows Named Pipe basenames under ``\\\\.\\pipe\\``."""
    if os.name != "nt":
        return set()
    try:
        return {name.lower() for name in os.listdir(r"\\.\pipe\\")}
    except OSError:
        return set()


def _format_age(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


def probe_daemon_hud() -> CheckResult:
    """Check GIDEON daemon + HUD processes, state.json age, and Named Pipes."""
    t0 = time.perf_counter()
    rt = _runtime_dir()
    pid_file = rt / "runtime.pid.json"
    state_file_env = os.environ.get("GIDEON_STATE_FILE", "").strip()
    state_file = Path(state_file_env).expanduser() if state_file_env else (rt / "state.json")

    daemon_pid: Optional[int] = None
    hud_pid: Optional[int] = None
    codex_pid: Optional[int] = None
    if pid_file.is_file():
        try:
            meta = json.loads(pid_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(meta, dict):
                daemon_pid = int(meta["pid"]) if meta.get("pid") else None
                hud_pid = int(meta["hud_pid"]) if meta.get("hud_pid") else None
                codex_pid = int(meta["codex_pid"]) if meta.get("codex_pid") else None
        except Exception:
            pass

    state_age_s: Optional[float] = None
    state_name = ""
    state_engine = ""
    if state_file.is_file():
        try:
            st_stat = state_file.stat()
            state_age_s = max(0.0, time.time() - st_stat.st_mtime)
            st_data = json.loads(state_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(st_data, dict):
                if daemon_pid is None and st_data.get("pid"):
                    daemon_pid = int(st_data["pid"])
                state_name = str(st_data.get("state") or "").strip()
                state_engine = str(st_data.get("engine") or "").strip()
                if isinstance(st_data.get("ts"), (int, float)):
                    state_age_s = max(0.0, time.time() - float(st_data["ts"]))
        except Exception:
            pass

    daemon_alive = _is_pid_alive(daemon_pid)
    hud_alive = _is_pid_alive(hud_pid)

    ui_pipe = (os.environ.get("GIDEON_UI_PIPE", "").strip() or r"\\.\pipe\gideon-ui").rsplit("\\", 1)[-1].lower()
    cmd_pipe = (os.environ.get("GIDEON_CMD_PIPE", "").strip() or r"\\.\pipe\gideon-cmd").rsplit("\\", 1)[-1].lower()
    pipes = _list_named_pipes()
    has_ui_pipe = ui_pipe in pipes
    has_cmd_pipe = cmd_pipe in pipes

    parts: list[str] = []
    parts.append(f"daemon={'PID ' + str(daemon_pid) if daemon_alive else 'DOWN'}")
    parts.append(f"HUD={'PID ' + str(hud_pid) if hud_alive else 'DOWN'}")
    if state_age_s is not None:
        st_desc = f"{state_name or 'unknown'} ({_format_age(state_age_s)} ago)"
        if state_engine:
            st_desc = f"{state_name or 'unknown'}/{state_engine} ({_format_age(state_age_s)} ago)"
        parts.append(f"state={st_desc}")
    else:
        parts.append("state=missing")
    pipe_bits = []
    if has_ui_pipe:
        pipe_bits.append(ui_pipe)
    if has_cmd_pipe:
        pipe_bits.append(cmd_pipe)
    parts.append(f"pipes={','.join(pipe_bits) if pipe_bits else 'none'}")

    if daemon_alive and hud_alive and has_ui_pipe and has_cmd_pipe:
        status = STATUS_OK
    elif daemon_alive or hud_alive:
        status = STATUS_WARN
    else:
        status = STATUS_FAIL

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return CheckResult(
        id="daemon_hud",
        group="Daemon & HUD",
        target="gideon_win + hud_win",
        status=status,
        latency_ms=elapsed_ms,
        detail="; ".join(parts),
        meta={
            "daemon_alive": daemon_alive,
            "daemon_pid": daemon_pid if daemon_alive else None,
            "hud_alive": hud_alive,
            "hud_pid": hud_pid if hud_alive else None,
            "codex_pid_alive": _is_pid_alive(codex_pid),
            "state_age_s": round(state_age_s, 1) if state_age_s is not None else None,
            "state": state_name or None,
            "pipes": sorted(pipe_bits),
        },
    )


def _gemini_models_to_probe() -> list[str]:
    primary = os.environ.get("GIDEON_HYDROGEN_MODEL", "gemini-helium").strip() or "gemini-helium"
    fallback = "gemini-4-hydrogen"
    raw_fb = os.environ.get("GIDEON_HYDROGEN_FALLBACK_MODELS", "").strip()
    if raw_fb:
        cands = [m.strip() for m in raw_fb.split(",") if m.strip() and m.strip() != primary]
        if "gemini-4-hydrogen" in cands:
            fallback = "gemini-4-hydrogen"
        elif "gemini-2.5-flash" in cands:
            fallback = "gemini-2.5-flash"
        elif cands:
            fallback = cands[0]
    elif primary == "gemini-4-hydrogen":
        fallback = "gemini-2.5-flash"
    models = [primary]
    if fallback != primary:
        models.append(fallback)
    return models


def _gemini_rest_payload(model: str) -> dict[str, Any]:
    gen_cfg: dict[str, Any] = {"maxOutputTokens": 4, "temperature": 0.0}
    m_low = model.strip().lower()
    if m_low.startswith("gemini-2.5"):
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
    elif m_low.startswith("gemini-4") or m_low.startswith("gemini-3") or m_low.startswith("gemini-helium"):
        gen_cfg["thinkingConfig"] = {"thinkingLevel": "low", "includeThoughts": False}
    return {
        "contents": [{"role": "user", "parts": [{"text": "Reply OK"}]}],
        "generationConfig": gen_cfg,
    }


async def _probe_single_gemini_rest(
    client: httpx.AsyncClient,
    *,
    key: str,
    key_index: int,
    model: str,
    timeout_s: float,
    slow_ms: float,
) -> CheckResult:
    masked = mask_key(key, key_index)
    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    t0 = time.perf_counter()
    try:
        resp = await client.post(
            url,
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json=_gemini_rest_payload(model),
            timeout=timeout_s,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        status, detail = classify_http_probe(resp.status_code, latency_ms, resp.text, slow_ms=slow_ms)
        if resp.status_code == 200:
            try:
                data = resp.json()
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
                clean_reply = redact_text(str(text).strip()[:24], [key])
                if clean_reply:
                    detail = f"{detail} ({clean_reply})"
            except Exception:
                pass
        return CheckResult(
            id=f"gemini_rest_k{key_index}_{model}",
            group="Gemini REST",
            target=f"{masked} / {model}",
            status=status,
            latency_ms=latency_ms,
            detail=detail,
            meta={"key_label": masked, "model": model, "http_status": resp.status_code},
        )
    except Exception as exc:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        err_msg = redact_text(f"{type(exc).__name__}: {exc}", [key])[:90]
        return CheckResult(
            id=f"gemini_rest_k{key_index}_{model}",
            group="Gemini REST",
            target=f"{masked} / {model}",
            status=STATUS_FAIL,
            latency_ms=latency_ms,
            detail=err_msg,
            error=err_msg,
            meta={"key_label": masked, "model": model},
        )


def _get_gemini_keys() -> tuple[str, ...]:
    import decision_router

    return decision_router.gemini_api_keys()


async def probe_gemini_live_ws_model(
    *,
    model: str,
    role_label: str,
    setup_payload: dict[str, Any],
    keys: Sequence[str],
    timeout_s: float,
    slow_ms: float,
    quick: bool = False,
) -> CheckResult:
    """Perform a minimal WebSocket open -> setup -> setupComplete -> close probe."""
    cid = f"gemini_ws_{model}"
    target = f"{model} ({role_label})"
    if not keys:
        return CheckResult(
            id=cid,
            group="Gemini Live WS",
            target=target,
            status=STATUS_FAIL,
            detail="No Gemini API keys configured",
        )
    if quick:
        return CheckResult(
            id=cid,
            group="Gemini Live WS",
            target=target,
            status=STATUS_SKIP,
            detail="Skipped in --quick mode",
        )

    # Match live_engine_win.py / stt_win.py pool slicing (Keys #3+ reserved for Live when >=3 keys exist).
    if len(keys) >= 3:
        pool = [(i + 1, k) for i, k in enumerate(keys) if i >= 2]
    else:
        pool = [(i + 1, k) for i, k in enumerate(keys)]

    import websockets

    failures: list[str] = []
    t_overall = time.perf_counter()
    for pool_pos, (key_idx, key) in enumerate(pool):
        masked = mask_key(key, key_idx)
        url = f"{GEMINI_LIVE_WS_URL}?key={key}"
        t0 = time.perf_counter()
        try:
            async with websockets.connect(
                url,
                open_timeout=min(timeout_s, 6.0),
                close_timeout=1.5,
            ) as ws:
                await ws.send(json.dumps(setup_payload))
                deadline = time.monotonic() + min(timeout_s, 6.0)
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError("Timed out waiting for setupComplete")
                    raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                    if isinstance(raw, (bytes, bytearray)):
                        raw = raw.decode("utf-8", errors="ignore")
                    msg = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
                    if isinstance(msg, dict) and "error" in msg:
                        raise RuntimeError(redact_text(str(msg["error"]), [key]))
                    if isinstance(msg, dict) and "setupComplete" in msg:
                        latency_ms = (time.perf_counter() - t0) * 1000.0
                        if failures:
                            status = STATUS_WARN
                            detail = f"{masked} setupComplete (after {'; '.join(failures)})"
                        elif latency_ms > slow_ms:
                            status = STATUS_SLOW
                            detail = f"{masked} setupComplete (>{slow_ms / 1000:.0f}s)"
                        else:
                            status = STATUS_OK
                            detail = f"{masked} setupComplete"
                        return CheckResult(
                            id=cid,
                            group="Gemini Live WS",
                            target=target,
                            status=status,
                            latency_ms=latency_ms,
                            detail=detail,
                            meta={"model": model, "key_label": masked},
                        )
        except Exception as exc:
            st, reason = classify_ws_error(exc)
            failures.append(f"{masked}: {reason}")
            if pool_pos == len(pool) - 1:
                latency_ms = (time.perf_counter() - t_overall) * 1000.0
                return CheckResult(
                    id=cid,
                    group="Gemini Live WS",
                    target=target,
                    status=st,
                    latency_ms=latency_ms,
                    detail="; ".join(failures),
                    error="; ".join(failures),
                    meta={"model": model},
                )
    return CheckResult(
        id=cid,
        group="Gemini Live WS",
        target=target,
        status=STATUS_FAIL,
        detail="No pool keys tested",
    )


async def probe_groq_stt(
    client: httpx.AsyncClient,
    *,
    timeout_s: float,
    slow_ms: float,
    quick: bool = False,
) -> CheckResult:
    """Send a tiny 0.35s 440Hz WAV to Groq Whisper STT to verify live endpoint health."""
    model = os.environ.get("GIDEON_GROQ_STT_MODEL", "whisper-large-v3").strip() or "whisper-large-v3"
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        return CheckResult(
            id="groq_stt",
            group="Groq STT",
            target=model,
            status=STATUS_FAIL,
            detail="GROQ_API_KEY not set",
        )
    if quick:
        return CheckResult(
            id="groq_stt",
            group="Groq STT",
            target=f"{model} {mask_key(key)}",
            status=STATUS_SKIP,
            detail="Skipped in --quick mode",
        )

    wav_bytes = build_tiny_wav_bytes()
    t0 = time.perf_counter()
    try:
        resp = await client.post(
            GROQ_STT_URL,
            headers={"Authorization": f"Bearer {key}"},
            data={"model": model, "language": "en", "response_format": "json"},
            files={"file": ("probe.wav", wav_bytes, "audio/wav")},
            timeout=timeout_s,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        status, detail = classify_http_probe(resp.status_code, latency_ms, resp.text, slow_ms=slow_ms)
        return CheckResult(
            id="groq_stt",
            group="Groq STT",
            target=f"{model} {mask_key(key)}",
            status=status,
            latency_ms=latency_ms,
            detail=f"{detail} (0.35s WAV)",
            meta={"model": model, "http_status": resp.status_code},
        )
    except Exception as exc:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        err_msg = redact_text(f"{type(exc).__name__}: {exc}", [key])[:90]
        return CheckResult(
            id="groq_stt",
            group="Groq STT",
            target=f"{model} {mask_key(key)}",
            status=STATUS_FAIL,
            latency_ms=latency_ms,
            detail=err_msg,
            error=err_msg,
        )


async def probe_fish_tts(
    client: httpx.AsyncClient,
    *,
    timeout_s: float,
    slow_ms: float,
    quick: bool = False,
) -> CheckResult:
    """Lightweight authenticated Fish Audio TTS probe (WS connect/close or REST credit, zero audio)."""
    fish_model = os.environ.get("FISH_MODEL", "s3-pro-free").strip() or "s3-pro-free"
    fish_ws_url = os.environ.get("GIDEON_FISH_WS_URL", FISH_WS_URL_DEFAULT).strip() or FISH_WS_URL_DEFAULT
    ws_flag = os.environ.get("GIDEON_FISH_WS", "1").strip().lower() not in {"0", "false", "no", "off"}
    key = os.environ.get("FISH_API_KEY", "").strip()

    if not key:
        return CheckResult(
            id="fish_tts",
            group="Fish Audio TTS",
            target=fish_model,
            status=STATUS_FAIL,
            detail="FISH_API_KEY not set",
        )
    if quick:
        return CheckResult(
            id="fish_tts",
            group="Fish Audio TTS",
            target=f"{fish_model} {mask_key(key)}",
            status=STATUS_SKIP,
            detail="Skipped in --quick mode",
        )

    t0 = time.perf_counter()
    if ws_flag:
        try:
            import websockets

            async with websockets.connect(
                fish_ws_url,
                additional_headers={"Authorization": f"Bearer {key}", "model": fish_model},
                open_timeout=min(timeout_s, 7.0),
                close_timeout=1.5,
            ):
                latency_ms = (time.perf_counter() - t0) * 1000.0
            status = STATUS_SLOW if latency_ms > slow_ms else STATUS_OK
            detail = "WS auth OK (zero audio)" + (f" (>{slow_ms / 1000:.0f}s)" if status == STATUS_SLOW else "")
            return CheckResult(
                id="fish_tts",
                group="Fish Audio TTS",
                target=f"{fish_model} {mask_key(key)}",
                status=status,
                latency_ms=latency_ms,
                detail=detail,
                meta={"mode": "websocket", "model": fish_model},
            )
        except Exception as exc:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            st, reason = classify_ws_error(exc)
            return CheckResult(
                id="fish_tts",
                group="Fish Audio TTS",
                target=f"{fish_model} {mask_key(key)}",
                status=st,
                latency_ms=latency_ms,
                detail=reason,
                error=reason,
            )

    try:
        resp = await client.get(
            FISH_CREDIT_URL,
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout_s,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        status, detail = classify_http_probe(resp.status_code, latency_ms, resp.text, slow_ms=slow_ms)
        return CheckResult(
            id="fish_tts",
            group="Fish Audio TTS",
            target=f"{fish_model} {mask_key(key)}",
            status=status,
            latency_ms=latency_ms,
            detail=f"{detail} (REST credit check)",
            meta={"mode": "rest", "http_status": resp.status_code},
        )
    except Exception as exc:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        err_msg = redact_text(f"{type(exc).__name__}: {exc}", [key])[:90]
        return CheckResult(
            id="fish_tts",
            group="Fish Audio TTS",
            target=f"{fish_model} {mask_key(key)}",
            status=STATUS_FAIL,
            latency_ms=latency_ms,
            detail=err_msg,
            error=err_msg,
        )


def _run_codex_subcmd(codex_bin: str, args: list[str], env: dict[str, str], timeout_s: float) -> subprocess.CompletedProcess[str]:
    if codex_bin.lower().endswith((".cmd", ".bat")):
        argv = ["cmd.exe", "/c", codex_bin, *args]
    else:
        argv = [codex_bin, *args]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout_s,
        creationflags=creationflags,
    )


def _scan_recent_codex_cooldown(log_path: Path, window_s: float = 900.0) -> Optional[str]:
    """Scan the tail of gideon_win.log for recent Codex quota/cooldown events."""
    if not log_path.is_file():
        return None
    try:
        size = log_path.stat().st_size
        with log_path.open("rb") as fh:
            if size > 65536:
                fh.seek(size - 65536)
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None

    now = time.time()
    ts_re = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
    for line in reversed(tail.splitlines()):
        low = line.lower()
        if "codex quota cooldown" in low or ("codex" in low and "usage_limit" in low):
            m = ts_re.match(line)
            if m:
                try:
                    t_evt = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                    if (now - t_evt) <= window_s:
                        return f"recent cooldown at {m.group(1)}"
                except Exception:
                    pass
    return None


def probe_codex_engine(timeout_s: float = 8.0) -> CheckResult:
    """Verify Codex CLI binary, auth status, active child PID, and recent cooldown logs."""
    t0 = time.perf_counter()
    import engines_win

    model = os.environ.get("GIDEON_CODEX_MODEL", engines_win.DEFAULT_CODEX_MODEL).strip() or engines_win.DEFAULT_CODEX_MODEL
    codex_bin = engines_win.resolve_codex_bin()
    bin_ok = Path(codex_bin).is_file() or bool(shutil.which(codex_bin))
    if not bin_ok:
        return CheckResult(
            id="codex_engine",
            group="Codex Engine",
            target=model,
            status=STATUS_FAIL,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            detail=f"codex binary not found ({codex_bin})",
        )

    rt = _runtime_dir()
    pid_file = rt / "runtime.pid.json"
    codex_pid: Optional[int] = None
    if pid_file.is_file():
        try:
            meta = json.loads(pid_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(meta, dict) and meta.get("codex_pid"):
                codex_pid = int(meta["codex_pid"])
        except Exception:
            pass
    child_alive = _is_pid_alive(codex_pid)

    env = os.environ.copy()
    codex_home = rt / "codex_home"
    if codex_home.is_dir():
        env["CODEX_HOME"] = str(codex_home)

    version_str = ""
    auth_str = ""
    auth_ok = False
    try:
        ver_proc = _run_codex_subcmd(codex_bin, ["--version"], env, timeout_s=min(timeout_s, 4.0))
        raw_ver = ((ver_proc.stdout or "") + " " + (ver_proc.stderr or "")).strip()
        ver_lines = raw_ver.splitlines()
        version_str = redact_text(ver_lines[0]) if ver_lines else ""
    except Exception as exc:
        version_str = f"ver err ({type(exc).__name__})"

    try:
        auth_proc = _run_codex_subcmd(codex_bin, ["login", "status"], env, timeout_s=min(timeout_s, 5.0))
        raw_auth = ((auth_proc.stdout or "") + " " + (auth_proc.stderr or "")).strip()
        auth_str = redact_text(sanitize_untrusted(raw_auth, max_len=48))
        auth_ok = auth_proc.returncode == 0 and "logged in" in raw_auth.lower()
    except Exception as exc:
        auth_str = f"{type(exc).__name__}"
        auth_ok = False

    log_dir_env = os.environ.get("GIDEON_LOG_DIR", "").strip()
    log_dir = Path(log_dir_env).expanduser() if log_dir_env else (rt / "logs")
    cooldown_note = _scan_recent_codex_cooldown(log_dir / "gideon_win.log")

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    parts = [p for p in (version_str, auth_str or "auth unknown") if p]
    parts.append(f"child={'PID ' + str(codex_pid) if child_alive else 'idle'}")
    if cooldown_note:
        parts.append(cooldown_note)

    if not auth_ok:
        status = STATUS_FAIL
    elif cooldown_note:
        status = STATUS_WARN
    else:
        status = STATUS_OK

    return CheckResult(
        id="codex_engine",
        group="Codex Engine",
        target=model,
        status=status,
        latency_ms=elapsed_ms,
        detail="; ".join(parts),
        meta={
            "model": model,
            "binary": str(codex_bin),
            "version": version_str,
            "auth_ok": auth_ok,
            "child_alive": child_alive,
            "cooldown": cooldown_note,
        },
    )


def probe_nectarlink() -> CheckResult:
    """Check NectarLink phone bridge via ``devices.list`` (treat output strictly as data)."""
    import win_tools

    t0 = time.perf_counter()
    res = win_tools.nectarlink_do("devices.list", None)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if not res.get("ok"):
        code = str(res.get("error_code") or "").strip()
        err = redact_text(str(res.get("error") or "NectarLink failed"))
        if code == "CONFIRM_DENIED":
            return CheckResult(
                id="nectarlink",
                group="NectarLink",
                target="devices.list",
                status=STATUS_FAIL,
                latency_ms=elapsed_ms,
                detail="CONFIRM_DENIED (stopped)",
                error="CONFIRM_DENIED",
            )
        return CheckResult(
            id="nectarlink",
            group="NectarLink",
            target="devices.list",
            status=STATUS_FAIL,
            latency_ms=elapsed_ms,
            detail=err[:90],
            error=err,
        )

    result_obj = res.get("result") if isinstance(res.get("result"), dict) else res
    devices = result_obj.get("devices") if isinstance(result_obj, dict) else None
    if not isinstance(devices, list) or not devices:
        return CheckResult(
            id="nectarlink",
            group="NectarLink",
            target="devices.list",
            status=STATUS_WARN,
            latency_ms=elapsed_ms,
            detail="No paired devices",
        )

    dev_summaries: list[str] = []
    any_online = False
    for dev in devices[:3]:
        if not isinstance(dev, dict):
            continue
        name = sanitize_untrusted(dev.get("name") or dev.get("kind") or "phone", max_len=32)
        online = bool(dev.get("online"))
        link = sanitize_untrusted(dev.get("link") or "unknown", max_len=16)
        if online:
            any_online = True
        dev_summaries.append(f"{name} ({'online' if online else 'offline'}, link={link})")

    return CheckResult(
        id="nectarlink",
        group="NectarLink",
        target="devices.list",
        status=STATUS_OK if any_online else STATUS_WARN,
        latency_ms=elapsed_ms,
        detail="; ".join(dev_summaries),
        meta={"device_count": len(devices), "any_online": any_online},
    )


def probe_everything_ipc() -> CheckResult:
    """Probe Everything Search native Win32 WM_COPYDATA IPC."""
    import win_tools

    t0 = time.perf_counter()
    res = win_tools.everything_search("gideon_win.py", limit=1)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if not res.get("ok"):
        err = redact_text(str(res.get("error") or "Everything IPC failed"))[:90]
        return CheckResult(
            id="everything_ipc",
            group="Everything IPC",
            target="WM_COPYDATA",
            status=STATUS_FAIL,
            latency_ms=elapsed_ms,
            detail=err,
            error=err,
        )

    count = int(res.get("count") or len(res.get("results") or []))
    total = int(res.get("total") or count)
    status = STATUS_OK if count >= 1 else STATUS_WARN
    return CheckResult(
        id="everything_ipc",
        group="Everything IPC",
        target="WM_COPYDATA",
        status=status,
        latency_ms=elapsed_ms,
        detail=f"hits={count} (total={total})",
        meta={"count": count, "total": total},
    )


def probe_whatsapp_courier() -> CheckResult:
    """Verify WhatsApp courier status live (``verify=True``), zero messages sent."""
    import whatsapp_win

    t0 = time.perf_counter()
    if not whatsapp_win.is_whatsapp_enabled():
        return CheckResult(
            id="whatsapp_courier",
            group="WhatsApp Courier",
            target="wa_courier",
            status=STATUS_SKIP,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            detail="Disabled (GIDEON_WHATSAPP_ENABLED=0)",
        )

    res = whatsapp_win.get_whatsapp_status(verify=True)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    linked = bool(res.get("linked"))
    verified = bool(res.get("verified"))
    contact_count = int(res.get("contact_count") or 0)
    courier_err = redact_text(str(res.get("courier_error") or res.get("contacts_error") or ""))

    if courier_err:
        return CheckResult(
            id="whatsapp_courier",
            group="WhatsApp Courier",
            target="wa_courier",
            status=STATUS_FAIL,
            latency_ms=elapsed_ms,
            detail=courier_err[:90],
            error=courier_err,
            meta={"linked": linked, "verified": verified, "contact_count": contact_count},
        )
    if not linked:
        return CheckResult(
            id="whatsapp_courier",
            group="WhatsApp Courier",
            target="wa_courier",
            status=STATUS_FAIL,
            latency_ms=elapsed_ms,
            detail=f"not linked, contacts={contact_count}",
            meta={"linked": False, "verified": verified, "contact_count": contact_count},
        )

    status = STATUS_OK if verified else STATUS_WARN
    return CheckResult(
        id="whatsapp_courier",
        group="WhatsApp Courier",
        target="wa_courier",
        status=status,
        latency_ms=elapsed_ms,
        detail=f"linked=True, verified={verified}, allowlist={contact_count}",
        meta={"linked": linked, "verified": verified, "contact_count": contact_count},
    )


async def _run_with_timeout(
    coro: Awaitable[CheckResult],
    *,
    timeout_s: float,
    fallback_id: str,
    fallback_group: str,
    fallback_target: str,
) -> CheckResult:
    t0 = time.perf_counter()
    try:
        return await asyncio.wait_for(coro, timeout=timeout_s)
    except (TimeoutError, asyncio.TimeoutError):
        return CheckResult(
            id=fallback_id,
            group=fallback_group,
            target=fallback_target,
            status=STATUS_FAIL,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            detail=f"Timed out after {timeout_s:.1f}s",
            error=f"Timed out after {timeout_s:.1f}s",
        )
    except Exception as exc:
        err = redact_text(f"{type(exc).__name__}: {exc}")[:90]
        return CheckResult(
            id=fallback_id,
            group=fallback_group,
            target=fallback_target,
            status=STATUS_FAIL,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            detail=err,
            error=err,
        )


def summarize_results(results: Sequence[CheckResult]) -> dict[str, int]:
    """Compute summary counts from check results."""
    counts = {
        "total": len(results),
        "healthy": 0,
        "degraded": 0,
        "slow": 0,
        "warn": 0,
        "rate_limited": 0,
        "failed": 0,
        "skipped": 0,
    }
    for r in results:
        if r.status == STATUS_OK:
            counts["healthy"] += 1
        elif r.status == STATUS_SLOW:
            counts["slow"] += 1
            counts["degraded"] += 1
        elif r.status == STATUS_WARN:
            counts["warn"] += 1
            counts["degraded"] += 1
        elif r.status == STATUS_RATE_LIMITED:
            counts["rate_limited"] += 1
            counts["degraded"] += 1
        elif r.status == STATUS_SKIP:
            counts["skipped"] += 1
        else:
            counts["failed"] += 1
    return counts


async def run_doctor_async(
    *,
    quick: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    slow_ms: float = DEFAULT_SLOW_MS,
) -> dict[str, Any]:
    """Execute all GIDEON Windows health checks in parallel and return a structured report."""
    t_start = time.perf_counter()
    timeout_s = max(0.1, float(timeout_s))
    keys = _get_gemini_keys()
    models = _gemini_models_to_probe()

    live_voice_setup = {
        "setup": {
            "model": "models/gemini-4-live",
            "generationConfig": {"responseModalities": ["AUDIO"]},
        }
    }
    live_stt_setup = {
        "setup": {
            "model": "models/gemini-transcribe-live-1",
            "generationConfig": {"responseModalities": ["TEXT"]},
            "inputAudioTranscription": {"languageCodes": ["en-US"], "mode": "SMART"},
        }
    }

    async with httpx.AsyncClient() as client:
        tasks: list[Awaitable[CheckResult]] = []

        # 1. Daemon & HUD
        tasks.append(
            _run_with_timeout(
                asyncio.to_thread(probe_daemon_hud),
                timeout_s=timeout_s,
                fallback_id="daemon_hud",
                fallback_group="Daemon & HUD",
                fallback_target="gideon_win + hud_win",
            )
        )

        # 2. Gemini REST per-key × model
        if not keys:
            tasks.append(
                asyncio.sleep(
                    0.0,
                    result=CheckResult(
                        id="gemini_rest_missing",
                        group="Gemini REST",
                        target="all keys",
                        status=STATUS_FAIL,
                        detail="No Gemini API keys configured",
                    ),
                )
            )
        elif quick:
            for idx, key in enumerate(keys, start=1):
                tasks.append(
                    asyncio.sleep(
                        0.0,
                        result=CheckResult(
                            id=f"gemini_rest_k{idx}",
                            group="Gemini REST",
                            target=f"{mask_key(key, idx)} / {', '.join(models)}",
                            status=STATUS_SKIP,
                            detail="Skipped in --quick mode",
                        ),
                    )
                )
        else:
            for idx, key in enumerate(keys, start=1):
                for model in models:
                    tasks.append(
                        _run_with_timeout(
                            _probe_single_gemini_rest(
                                client,
                                key=key,
                                key_index=idx,
                                model=model,
                                timeout_s=timeout_s,
                                slow_ms=slow_ms,
                            ),
                            timeout_s=timeout_s + 0.5,
                            fallback_id=f"gemini_rest_k{idx}_{model}",
                            fallback_group="Gemini REST",
                            fallback_target=f"{mask_key(key, idx)} / {model}",
                        )
                    )

        # 3. Gemini Live WS (Voice + STT)
        tasks.append(
            _run_with_timeout(
                probe_gemini_live_ws_model(
                    model="gemini-4-live",
                    role_label="Jori",
                    setup_payload=live_voice_setup,
                    keys=keys,
                    timeout_s=timeout_s,
                    slow_ms=slow_ms,
                    quick=quick,
                ),
                timeout_s=timeout_s + 0.5,
                fallback_id="gemini_ws_gemini-4-live",
                fallback_group="Gemini Live WS",
                fallback_target="gemini-4-live (Jori)",
            )
        )
        tasks.append(
            _run_with_timeout(
                probe_gemini_live_ws_model(
                    model="gemini-transcribe-live-1",
                    role_label="STT",
                    setup_payload=live_stt_setup,
                    keys=keys,
                    timeout_s=timeout_s,
                    slow_ms=slow_ms,
                    quick=quick,
                ),
                timeout_s=timeout_s + 0.5,
                fallback_id="gemini_ws_gemini-transcribe-live-1",
                fallback_group="Gemini Live WS",
                fallback_target="gemini-transcribe-live-1 (STT)",
            )
        )

        # 4. Groq Whisper STT
        tasks.append(
            _run_with_timeout(
                probe_groq_stt(client, timeout_s=timeout_s, slow_ms=slow_ms, quick=quick),
                timeout_s=timeout_s + 0.5,
                fallback_id="groq_stt",
                fallback_group="Groq STT",
                fallback_target="whisper-large-v3",
            )
        )

        # 5. Fish Audio TTS
        tasks.append(
            _run_with_timeout(
                probe_fish_tts(client, timeout_s=timeout_s, slow_ms=slow_ms, quick=quick),
                timeout_s=timeout_s + 0.5,
                fallback_id="fish_tts",
                fallback_group="Fish Audio TTS",
                fallback_target="s3-pro-free",
            )
        )

        # 6. Codex Engine
        tasks.append(
            _run_with_timeout(
                asyncio.to_thread(probe_codex_engine, timeout_s),
                timeout_s=timeout_s + 0.5,
                fallback_id="codex_engine",
                fallback_group="Codex Engine",
                fallback_target="codex",
            )
        )

        # 7. NectarLink
        tasks.append(
            _run_with_timeout(
                asyncio.to_thread(probe_nectarlink),
                timeout_s=timeout_s + 0.5,
                fallback_id="nectarlink",
                fallback_group="NectarLink",
                fallback_target="devices.list",
            )
        )

        # 8. Everything Search IPC
        tasks.append(
            _run_with_timeout(
                asyncio.to_thread(probe_everything_ipc),
                timeout_s=timeout_s,
                fallback_id="everything_ipc",
                fallback_group="Everything IPC",
                fallback_target="WM_COPYDATA",
            )
        )

        # 9. WhatsApp Courier
        tasks.append(
            _run_with_timeout(
                asyncio.to_thread(probe_whatsapp_courier),
                timeout_s=timeout_s + 1.0,
                fallback_id="whatsapp_courier",
                fallback_group="WhatsApp Courier",
                fallback_target="wa_courier",
            )
        )

        results = list(await asyncio.gather(*tasks))

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
    summary = summarize_results(results)
    return {
        "ok": summary["failed"] == 0,
        "quick": bool(quick),
        "elapsed_ms": total_ms,
        "summary": summary,
        "checks": [r.to_dict() for r in results],
    }


def run_doctor(
    *,
    quick: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    slow_ms: float = DEFAULT_SLOW_MS,
    load_env: bool = True,
) -> dict[str, Any]:
    """Synchronous wrapper for ``run_doctor_async``."""
    if load_env:
        load_env_file()
    return asyncio.run(run_doctor_async(quick=quick, timeout_s=timeout_s, slow_ms=slow_ms))


def _enable_windows_ansi() -> bool:
    """Enable VT100 ANSI colors on Windows console handles when attached to a TTY."""
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        STD_OUTPUT_HANDLE = -11
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        handle = k32.GetStdHandle(STD_OUTPUT_HANDLE)
        if not handle or handle == ctypes.c_void_p(-1).value:
            return False
        mode = ctypes.c_ulong(0)
        if not k32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            return True
        return bool(k32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except Exception:
        return False


def _colorize(text: str, style: str, *, use_color: bool) -> str:
    if not use_color:
        return text
    code = _ANSI_CODES.get(style, "")
    return f"{code}{text}{_ANSI_CODES['reset']}" if code else text


def format_report_table(report: dict[str, Any], *, use_color: bool = True) -> str:
    """Render a crisp, color-coded terminal table and summary footer."""
    checks = report.get("checks") or []
    summary = report.get("summary") or {}
    elapsed_ms = report.get("elapsed_ms", 0.0)
    mode_tag = " [QUICK]" if report.get("quick") else ""

    lines: list[str] = []
    title = f"GIDEON Windows Doctor{mode_tag}  ({elapsed_ms:.0f} ms total)"
    lines.append(_colorize(title, "bold", use_color=use_color))
    lines.append(_colorize("=" * 102, "dim", use_color=use_color))

    w_group = 16
    w_target = 36
    w_status = 11
    w_lat = 9
    header = (
        f"{'SUBSYSTEM':<{w_group}}  "
        f"{'TARGET':<{w_target}}  "
        f"{'STATUS':<{w_status}}  "
        f"{'LATENCY':>{w_lat}}  "
        f"DETAIL"
    )
    lines.append(_colorize(header, "bold", use_color=use_color))
    lines.append(_colorize("-" * 102, "dim", use_color=use_color))

    for item in checks:
        group = str(item.get("group") or "")[:w_group]
        target = str(item.get("target") or "")
        if len(target) > w_target:
            target = target[: w_target - 3] + "..."
        status = str(item.get("status") or STATUS_FAIL)
        label = str(item.get("status_label") or _STATUS_LABELS.get(status, status))
        lat_val = item.get("latency_ms")
        lat_str = f"{float(lat_val):.0f} ms" if lat_val is not None else "-"
        detail = redact_text(str(item.get("detail") or ""))
        if len(detail) > 110:
            detail = detail[:107] + "..."

        color_name = _STATUS_COLOR.get(status, "white")
        status_padded = f"{label:<{w_status}}"
        status_styled = _colorize(status_padded, color_name, use_color=use_color)
        lines.append(
            f"{group:<{w_group}}  {target:<{w_target}}  {status_styled}  {lat_str:>{w_lat}}  {detail}"
        )

    lines.append(_colorize("-" * 102, "dim", use_color=use_color))
    healthy = int(summary.get("healthy", 0))
    degraded = int(summary.get("degraded", 0))
    failed = int(summary.get("failed", 0))
    skipped = int(summary.get("skipped", 0))
    total = int(summary.get("total", len(checks)))
    checked_total = max(0, total - skipped) if skipped else total
    footer = f"Summary: {healthy}/{checked_total} healthy, {degraded} degraded/slow, {failed} failed"
    if skipped:
        footer += f", {skipped} skipped"
    footer_style = "green" if failed == 0 and degraded == 0 else ("yellow" if failed == 0 else "red")
    lines.append(_colorize(footer, footer_style, use_color=use_color))
    return "\n".join(lines)


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="GIDEON Windows Health Check (Doctor)")
    parser.add_argument("--json", action="store_true", help="Print redacted JSON report")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI color output")
    parser.add_argument("--quick", action="store_true", help="Skip paid/token API probes")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="Per-check timeout in seconds")
    parser.add_argument("--no-pause", action="store_true", help="Accepted for wrapper compatibility")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    load_env_file()
    report = run_doctor(quick=bool(args.quick), timeout_s=float(args.timeout), load_env=False)
    if args.json:
        print(json.dumps(_redact_value(report), indent=2, ensure_ascii=False))
    else:
        want_color = not args.no_color and not os.environ.get("NO_COLOR")
        if want_color and sys.stdout.isatty():
            want_color = _enable_windows_ansi()
        elif want_color and not sys.stdout.isatty():
            want_color = False
        print(format_report_table(report, use_color=want_color))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
