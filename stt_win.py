"""Zero-idle-RAM Speech-to-Text for Windows Gideon.

Supports real-time streaming ``gemini-transcribe-live-1`` (Keys #3-#4 pool)
with automatic fallback to:
1. ``groq``: Cloud Groq Whisper (``whisper-large-v3``) when ``GROQ_API_KEY`` is set.
2. ``whispercpp``: On-demand ``bin\\whisper\\whisper-cli.exe`` with ``ggml-base.en-q5_1.bin``
   spawned only during transcription and exiting immediately to 0 MB RAM.
"""
from __future__ import annotations

import array
import asyncio
import base64
from collections import deque
from dataclasses import dataclass, field
from concurrent.futures import Future, ThreadPoolExecutor, wait as wait_futures
from difflib import SequenceMatcher
import inspect
import io
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Optional, Sequence
import wave

import httpx

logger = logging.getLogger("gideon.win.stt")

ROOT = Path(__file__).resolve().parent
WHISPER_DIR = ROOT / "bin" / "whisper"
WHISPER_MODEL_DEFAULT = WHISPER_DIR / "ggml-base.en-q5_1.bin"

GEMINI_TRANSCRIBE_LIVE_MODEL = "models/gemini-transcribe-live-1"
GEMINI_TRANSCRIBE_BATCH_MODEL = "gemini-transcribe-1"
DEFAULT_GROQ_STT_MODEL = "whisper-large-v3"
GEMINI_GENERATE_URL_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
GEMINI_LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

_BASE_LIVE_VOCAB_TERMS: tuple[str, ...] = (
    "Gideon",
    "Antigravity",
    "Codex",
    "Hydrogen",
    "NectarLink",
    "Windhawk",
    "Dynamic Island",
    "Sinh",
    "mpv",
    "Spotify",
    "T3 Code",
    "PowerShell",
    "Jori",
    "Kore",
    "Zephyr",
    "Fenrir",
    "Charon",
    "Puck",
    "Classic mode",
    "Live mode",
)
_VOCAB_CACHE_TTL_S = 300.0
_VOCAB_CACHE_LOCK = threading.Lock()
_VOCAB_CACHE: dict[tuple[str, int], tuple[float, list[str]]] = {}
_LIVE_KEY_COOLDOWN_S = 30.0
_BATCH_KEY_COOLDOWN_ESCALATION_S: tuple[float, ...] = (62.0, 300.0, 3600.0)
_TRANSIENT_STT_COOLDOWN_S = 10.0


@dataclass(frozen=True)
class BatchTranscriptionResult:
    """Structured outcome from a batch STT provider chain execution."""

    text: str
    backend: str
    model: str
    elapsed_ms: float = 0.0
    reason: str = ""


def _parse_retry_after_seconds(headers: Any) -> Optional[float]:
    try:
        from decision_router import parse_retry_after_seconds

        return parse_retry_after_seconds(headers)
    except Exception:
        return None

WHISPER_HALLUCINATION_PHRASES: frozenset[str] = frozenset({
    "thank you",
    "thank you.",
    "thanks",
    "thanks.",
    "thanks for watching",
    "thanks for watching.",
    "thank you for watching",
    "thank you for watching.",
    "bye",
    "bye.",
    "you",
    "you.",
    "the end",
    "the end.",
    "subtitles by",
    "amara.org",
    "silence",
})

_NON_SPEECH_TAG_RE = re.compile(r"^\s*(?:\[[^\]]+\]|\([^)]+\))\s*$")

SILENCE_PEAK_THRESHOLD = 0.002
SILENCE_RMS_THRESHOLD = 0.0008
TRIM_FRAME_MS = 20
TRIM_PADDING_MS = 320
TRIM_ACTIVE_PEAK = 0.0018


def _find_whisper_cli() -> Optional[Path]:
    env_bin = os.environ.get("GIDEON_WHISPER_CLI", "").strip()
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)
    for p in WHISPER_DIR.rglob("whisper-cli.exe"):
        return p
    for p in WHISPER_DIR.rglob("main.exe"):
        return p
    return None


def _find_whisper_model() -> Optional[Path]:
    env_model = os.environ.get("GIDEON_WHISPER_MODEL", "").strip()
    if env_model and Path(env_model).is_file():
        return Path(env_model)
    if WHISPER_MODEL_DEFAULT.is_file():
        return WHISPER_MODEL_DEFAULT
    for p in WHISPER_DIR.rglob("ggml-*.bin"):
        return p
    return None


def is_hallucination(text: str | None) -> bool:
    if not text:
        return True
    stripped = text.strip()
    if not stripped or _NON_SPEECH_TAG_RE.match(stripped):
        return True
    norm = re.sub(r"\s+", " ", stripped.lower()).strip()
    if norm in WHISPER_HALLUCINATION_PHRASES:
        return True
    if not any(ch.isalnum() for ch in norm):
        return True
    return False


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def pcm16_peak_and_rms(pcm_bytes: bytes) -> tuple[float, float]:
    """Compute normalized peak and RMS amplitude for little-endian signed 16-bit PCM."""
    even_len = len(pcm_bytes) & ~1
    if even_len <= 0:
        return 0.0, 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:even_len])
    n = len(samples)
    if n <= 0:
        return 0.0, 0.0
    max_abs = max(abs(min(samples)), abs(max(samples)))
    peak = max_abs / 32768.0
    if peak < SILENCE_PEAK_THRESHOLD:
        # Still compute exact RMS only when needed; for dead silence peak*1.0 is already below threshold
        rms_sq = sum(s * s for s in samples) / n
        return peak, (rms_sq ** 0.5) / 32768.0
    rms_sq = sum(s * s * 1 for s in samples) / n
    return peak, (rms_sq ** 0.5) / 32768.0


def trim_pcm16_silence(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    padding_ms: int = TRIM_PADDING_MS,
    active_peak: float = TRIM_ACTIVE_PEAK,
) -> bytes:
    """Trim excessive leading/trailing dead silence while preserving ~320ms padding."""
    even_len = len(pcm_bytes) & ~1
    if even_len < 4:
        return pcm_bytes[:even_len]
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:even_len])
    total_samples = len(samples)
    frame_samples = max(1, (sample_rate * max(1, channels) * TRIM_FRAME_MS) // 1000)
    thresh_int = int(active_peak * 32768.0)

    first_active: Optional[int] = None
    last_active: Optional[int] = None
    num_frames = (total_samples + frame_samples - 1) // frame_samples
    for idx in range(num_frames):
        start = idx * frame_samples
        frame = samples[start : start + frame_samples]
        if not frame:
            continue
        fmax = max(abs(min(frame)), abs(max(frame)))
        if fmax >= thresh_int:
            if first_active is None:
                first_active = idx
            last_active = idx

    if first_active is None or last_active is None:
        return pcm_bytes[:even_len]

    pad_frames = max(0, (padding_ms + TRIM_FRAME_MS - 1) // TRIM_FRAME_MS)
    start_sample = max(0, (first_active - pad_frames) * frame_samples)
    end_sample = min(total_samples, (last_active + 1 + pad_frames) * frame_samples)
    return pcm_bytes[start_sample * 2 : end_sample * 2]


def active_speech_seconds(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> float:
    """Estimate active (non-silent) speech duration in seconds from PCM16 audio."""
    even_len = len(pcm_bytes) & ~1
    if even_len < 4:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:even_len])
    total_samples = len(samples)
    if total_samples <= 0:
        return 0.0
    overall_peak = max(abs(min(samples)), abs(max(samples))) / 32768.0
    if overall_peak < SILENCE_PEAK_THRESHOLD:
        return 0.0
    frame_samples = max(1, (sample_rate * max(1, channels) * TRIM_FRAME_MS) // 1000)
    thresh_peak = max(TRIM_ACTIVE_PEAK, min(0.006, overall_peak * 0.12))
    thresh_int = int(thresh_peak * 32768.0)
    active_frames = 0
    for start in range(0, total_samples, frame_samples):
        frame = samples[start : start + frame_samples]
        if not frame:
            continue
        if max(abs(min(frame)), abs(max(frame))) >= thresh_int:
            active_frames += 1
    return active_frames * (frame_samples / float(max(1, sample_rate * max(1, channels))))


def split_pcm16_chunks(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    max_chunk_s: float = 120.0,
    search_window_s: float = 30.0,
) -> list[bytes]:
    """Split long PCM16 audio into <=max_chunk_s chunks at quiet frame boundaries."""
    frame_bytes = max(2, max(1, int(channels)) * 2)
    aligned_len = (len(pcm_bytes) // frame_bytes) * frame_bytes
    if aligned_len <= 0:
        return []
    bytes_per_sec = max(frame_bytes, int(sample_rate) * frame_bytes)
    max_bytes = max(frame_bytes, int(max(1.0, float(max_chunk_s)) * bytes_per_sec))
    max_bytes = (max_bytes // frame_bytes) * frame_bytes
    if aligned_len <= max_bytes:
        return [pcm_bytes[:aligned_len]]

    win_bytes = max(frame_bytes, int(max(0.0, float(search_window_s)) * bytes_per_sec))
    step_bytes = max(frame_bytes, ((bytes_per_sec // 10) // frame_bytes) * frame_bytes)  # ~100ms
    chunks: list[bytes] = []
    offset = 0
    while offset < aligned_len:
        end = min(aligned_len, offset + max_bytes)
        if end < aligned_len and (end - offset) > win_bytes:
            search_start = max(offset + frame_bytes, end - win_bytes)
            best_split = end
            best_energy: Optional[int] = None
            samples = array.array("h")
            pos = search_start
            while pos + step_bytes <= end:
                samples.frombytes(pcm_bytes[pos : pos + step_bytes])
                energy = sum(s * s for s in samples)
                del samples[:]
                if best_energy is None or energy < best_energy:
                    best_energy = energy
                    best_split = pos + (step_bytes // 2)
                    best_split = (best_split // frame_bytes) * frame_bytes
                pos += step_bytes
            if best_split > offset:
                end = best_split
        chunks.append(pcm_bytes[offset:end])
        offset = end
    return chunks


def _load_gemini_api_keys() -> tuple[str, ...]:
    """Load Gemini API keys from ``decision_router`` if available."""
    try:
        from decision_router import gemini_api_keys

        return tuple(gemini_api_keys())
    except Exception:
        return ()


def select_live_stt_keys(all_keys: Sequence[str]) -> tuple[str, ...]:
    """Select Keys #3+ for live STT when 3+ keys exist, else fall back to all keys."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in all_keys:
        key = str(raw or "").strip()
        if key and key not in seen:
            seen.add(key)
            cleaned.append(key)
    if len(cleaned) >= 3:
        return tuple(cleaned[2:])
    return tuple(cleaned)


def build_live_stt_vocabulary(
    max_terms: int = 300,
    tracks_path: Optional[Path] = None,
) -> list[str]:
    """Build a TTL-cached custom vocabulary seeded with GIDEON + music library terms."""
    if max_terms <= 0:
        return []
    cap = min(int(max_terms), 1000)

    if tracks_path is not None:
        resolved_path = Path(tracks_path).expanduser()
    else:
        music_dir = Path(os.environ.get("GIDEON_MUSIC_DIR", str(Path.home() / "Music"))).expanduser()
        resolved_path = music_dir / ".music-meta" / "tracks.json"

    root = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local") / "gideon-win"
    cache_key = (str(root) + "|" + str(resolved_path), cap)
    now = time.monotonic()
    with _VOCAB_CACHE_LOCK:
        cached = _VOCAB_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _VOCAB_CACHE_TTL_S:
            return list(cached[1])

    terms: list[str] = []
    seen: set[str] = set()

    def _add_term(raw: Any) -> bool:
        if len(terms) >= cap:
            return False
        val = str(raw or "").strip()
        if not val or len(val) > 100 or not any(ch.isalnum() for ch in val):
            return True
        norm = val.casefold()
        if norm not in seen:
            seen.add(norm)
            terms.append(val)
        return len(terms) < cap

    for seed in _BASE_LIVE_VOCAB_TERMS:
        if not _add_term(seed):
            break

    for filename, field in (("dictation-vocabulary.json", "terms"), ("whatsapp_contacts.json", "contacts")):
        try:
            data = json.loads((root / filename).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        entries = data.get(field) if isinstance(data, dict) else data
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if field == "terms":
                if isinstance(entry, str):
                    _add_term(entry)
            elif isinstance(entry, dict) and entry.get("approved", True) is True:
                aliases = entry.get("aliases")
                for name in [entry.get("name"), entry.get("display_name"), *(aliases if isinstance(aliases, list) else [])]:
                    if isinstance(name, str) and not re.search(r"[\d@\r\n]", name):
                        _add_term(name)

    if len(terms) < cap and resolved_path.is_file():
        try:
            data = json.loads(resolved_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw_tracks = data.get("tracks", [])
            elif isinstance(data, list):
                raw_tracks = data
            else:
                raw_tracks = []
            if isinstance(raw_tracks, list):
                artists: list[Any] = []
                titles: list[Any] = []
                albums: list[Any] = []
                for item in raw_tracks:
                    if not isinstance(item, dict):
                        continue
                    if item.get("artist"):
                        artists.append(item.get("artist"))
                    if item.get("title"):
                        titles.append(item.get("title"))
                    if item.get("album"):
                        albums.append(item.get("album"))
                for group in (artists, titles, albums):
                    for entry in group:
                        if not _add_term(entry):
                            break
                    if len(terms) >= cap:
                        break
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("[STT] Vocabulary tracks load fallback (%s): %s", resolved_path, exc)

    with _VOCAB_CACHE_LOCK:
        _VOCAB_CACHE[cache_key] = (time.monotonic(), list(terms))
    return list(terms)


_WS_KEY_RE = re.compile(r"([?&]key=)[^&\s\"']+", re.IGNORECASE)


def _redact_ws_secret(value: Any) -> str:
    return _WS_KEY_RE.sub(r"\1***", str(value or ""))


async def _open_ws_connection(connector: Optional[Callable[..., Any]], url: str) -> tuple[Any, Any]:
    """Open a WebSocket via injected test connector or ``websockets.connect``."""
    if connector is not None:
        res = connector(url)
    else:
        import websockets

        res = websockets.connect(url, open_timeout=5.0, close_timeout=1.5)

    if hasattr(res, "__aenter__"):
        ws = await res.__aenter__()
        return ws, res
    if inspect.isawaitable(res):
        awaited = await res
        if hasattr(awaited, "__aenter__"):
            ws = await awaited.__aenter__()
            return ws, awaited
        return awaited, None
    return res, None


async def _close_ws_connection(ws: Any, cm: Any) -> None:
    if cm is not None:
        try:
            await asyncio.wait_for(cm.__aexit__(None, None, None), timeout=1.5)
            return
        except Exception:
            pass
    if ws is not None and hasattr(ws, "close"):
        try:
            await asyncio.wait_for(ws.close(), timeout=1.5)
        except Exception:
            pass


def _normalize_transcript_prefix(text: str) -> str:
    """Lowercase, strip punctuation, and collapse whitespace for prefix/overlap matching."""
    return " ".join(re.sub(r"[^\w\s]", "", str(text or "").lower()).split())


def _common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


def _strip_sealed_prefix(incoming: str, segments: Sequence["LiveSegment"]) -> str:
    """Strip an exact cumulative prefix matching prior sealed segments without mutating history.

    Preserves repeated sentence openings (e.g. two distinct sentences starting with the
    same 6 words) because only a full match of the preceding sealed segment(s) followed
    by a word boundary (or an exact duplicate) is stripped.
    """
    cleaned = incoming.strip()
    if not cleaned or not segments:
        return cleaned

    inc_words = [
        (m.start(), m.end(), _normalize_transcript_prefix(m.group(0)))
        for m in re.finditer(r"\S+", cleaned)
    ]
    inc_words = [w for w in inc_words if w[2]]
    if not inc_words:
        return cleaned

    candidates: list[str] = []
    if len(segments) > 2:
        candidates.append(" ".join(seg.text for seg in segments if seg.text))
    if len(segments) >= 2:
        candidates.append(" ".join(seg.text for seg in segments[-2:] if seg.text))
    if segments[-1].text:
        candidates.append(segments[-1].text)

    for cand in candidates:
        cand_words = _normalize_transcript_prefix(cand).split()
        if not cand_words or len(inc_words) < len(cand_words):
            continue
        if [w[2] for w in inc_words[: len(cand_words)]] != cand_words:
            continue
        if len(inc_words) == len(cand_words):
            return ""
        return cleaned[inc_words[len(cand_words)][0] :].lstrip()

    return cleaned


def _match_revised_sealed_suffix(incoming: str, segments: Sequence["LiveSegment"]) -> Optional[int]:
    """Return ``start_idx`` if ``incoming`` is a SMART-mode revised cumulative version of ``segments[start_idx:]``.

    Gemini ``gemini-transcribe-live-1`` (``mode="SMART"``) periodically revises a word
    (e.g. ``"don't not"`` -> ``"don't mean"``) or replaces a pause-boundary artifact
    (e.g. ``"Over and out."``) when re-emitting its cumulative ``inputTranscription``.
    Exact prefix stripping fails on that 1-word edit and would otherwise duplicate the
    entire prior paragraph. This detector requires strong word-level alignment so genuine
    distinct sentences sharing a 6-word opening are never merged.
    """
    cleaned = incoming.strip()
    if not cleaned or not segments:
        return None
    inc_words = _normalize_transcript_prefix(cleaned).split()
    if len(inc_words) < 6:
        return None

    for start_idx in range(len(segments)):
        cand = " ".join(seg.text for seg in segments[start_idx:] if seg.text)
        cand_words = _normalize_transcript_prefix(cand).split()
        n_cand = len(cand_words)
        if n_cand < 6:
            continue

        # Count exact leading word match
        lcp = 0
        for a_w, b_w in zip(cand_words, inc_words):
            if a_w == b_w:
                lcp += 1
            else:
                break

        # Signal A: revised cumulative prefix (same or longer continuation)
        prefix_slice = inc_words[: min(len(inc_words), n_cand + 4)]
        sm_prefix = SequenceMatcher(None, cand_words, prefix_slice, autojunk=False)
        matched = sum(b.size for b in sm_prefix.get_matching_blocks())
        coverage = matched / float(n_cand)

        if n_cand >= 10 and lcp >= 4 and coverage >= 0.80:
            return start_idx
        if n_cand >= 6 and lcp >= 3 and len(inc_words) >= n_cand and coverage >= 0.85:
            return start_idx

        # Signal B: revised replacement slightly shorter than prior sealed text (e.g. stutter removed)
        if n_cand >= 10 and len(inc_words) >= int(0.75 * n_cand) and lcp >= 4:
            if SequenceMatcher(None, cand_words, inc_words, autojunk=False).ratio() >= 0.82:
                return start_idx

        # Signal C: first word(s) edited (e.g. capitalization/contraction split) on a long near-identical paragraph
        if n_cand >= 14 and coverage >= 0.88 and len(inc_words) >= int(0.85 * n_cand):
            return start_idx

    return None


@dataclass(frozen=True)
class LiveSegment:
    text: str
    end_byte: int


@dataclass(frozen=True)
class LiveSessionResult:
    reason: str
    segments: tuple[LiveSegment, ...]
    captured_bytes: int
    sent_bytes: int
    meaningful_events: int
    transport_events: int
    active_s: float
    overflows: int
    peak_draft_words: int = 0

    @property
    def text(self) -> str:
        return " ".join(seg.text for seg in self.segments)

    @property
    def verified(self) -> bool:
        return self.reason in {"completed", "already_final_before_release", "sealed_filler_tail"}


@dataclass(frozen=True)
class DictationResult:
    text: str
    backend: str
    sessions: tuple[LiveSessionResult, ...]
    fallback_reason: str = ""
    timing: dict[str, Any] = field(default_factory=dict)


class GeminiTranscribeLiveSession:
    """Real-time WebSocket session for ``gemini-transcribe-live-1``.

    When ``continuous=True`` (used for long-form dictation), finalized segments are
    accumulated across pauses (``turnComplete`` / ``generationComplete`` boundaries)
    until ``finish()`` sends ``audioStreamEnd`` and the final turn completes.
    """

    def __init__(
        self,
        *,
        api_keys: Optional[Sequence[str]] = None,
        vocabulary: Optional[Sequence[str]] = None,
        on_interim: Optional[Callable[[str], None]] = None,
        sample_rate: int = 16000,
        ws_connector: Optional[Callable[..., Any]] = None,
        on_key_failure: Optional[Callable[[str, str], None]] = None,
        on_key_success: Optional[Callable[[str], None]] = None,
        continuous: bool = False,
    ) -> None:
        if api_keys is None:
            resolved_keys = select_live_stt_keys(_load_gemini_api_keys())
        else:
            resolved_keys = tuple(str(k).strip() for k in api_keys if k and str(k).strip())
        self._api_keys: tuple[str, ...] = resolved_keys
        self._vocabulary: list[str] = (
            list(vocabulary) if vocabulary is not None else build_live_stt_vocabulary()
        )
        self._on_interim = on_interim
        self._sample_rate = max(8000, int(sample_rate))
        self._ws_connector = ws_connector
        self._on_key_failure = on_key_failure
        self._on_key_success = on_key_success
        self._continuous = bool(continuous)

        self._lock = threading.Lock()
        self._pcm_queue: deque[tuple[bytes, float]] = deque(maxlen=8000)
        self._done_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._async_wake: Optional[asyncio.Event] = None
        self._main_task: Optional[asyncio.Task[Any]] = None

        self._started = False
        self._ready = False
        self._failed = False
        self._cancelled = False
        self._finish_requested = False
        self._audio_stream_end_sent = False
        self._last_interim = ""
        self._peak_draft_words = 0
        self._segments: list[LiveSegment] = []
        self._captured = self._last_speech = self._final_byte = 0
        self._events = self._transport = self._overflows = 0
        self._active_s = self._progress_s = self._sealed_s = self._final_s = 0.0
        self._sealed_byte = 0
        self._sent_active_s = 0.0
        self._pending_interim = False
        self._failure_reason = ""
        self._last_final = ""
        self._active_segment: str = ""
        self._bytes_sent = 0
        self._bytes_sent_at_last_rx = 0
        self._setup_ms: Optional[float] = None
        self._generation_complete = False

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._ready and not self._cancelled and not self._failed

    @property
    def failed(self) -> bool:
        with self._lock:
            return self._failed

    @property
    def last_interim(self) -> str:
        with self._lock:
            return self._last_interim

    @property
    def bytes_sent(self) -> int:
        with self._lock:
            return self._bytes_sent

    @property
    def bytes_sent_at_last_rx(self) -> int:
        with self._lock:
            return self._bytes_sent_at_last_rx

    @property
    def setup_ms(self) -> Optional[float]:
        with self._lock:
            return self._setup_ms

    def _wake_async_loop(self) -> None:
        with self._lock:
            loop = self._loop
            wake = self._async_wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    def start_preconnect(self) -> None:
        """Non-blocking WS connect + setup (sends zero audio bytes)."""
        with self._lock:
            if self._started or self._cancelled:
                return
            self._started = True
            if not self._api_keys:
                self._failed = True
                self._done_event.set()
                return
            thread = threading.Thread(
                target=self._thread_entry,
                name="gideon-stt-live",
                daemon=True,
            )
            self._thread = thread
        thread.start()

    def push_pcm(self, pcm_chunk: bytes) -> None:
        """Thread-safe, non-blocking enqueue of 16 kHz mono PCM16 frames."""
        if not pcm_chunk:
            return
        try:
            chunk = bytes(pcm_chunk)
        except Exception:
            return
        if not chunk:
            return
        with self._lock:
            if self._cancelled or self._finish_requested or self._failed:
                return
            self._captured += len(chunk)
            if len(self._pcm_queue) == self._pcm_queue.maxlen:
                self._overflows += 1
            speech = active_speech_seconds(chunk, sample_rate=self._sample_rate)
            if speech:
                self._last_speech = self._captured
                self._active_s += speech
            self._pcm_queue.append((chunk, speech))
            loop = self._loop
            wake = self._async_wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    def progress(self) -> tuple[float, float, float]:
        with self._lock:
            return (self._active_s - self._progress_s, self._active_s - max(self._sealed_s, self._final_s),
                    (self._captured - self._last_speech) / (2 * self._sample_rate))

    def _sealed_locked(self) -> bool:
        last_seg_end = self._segments[-1].end_byte if self._segments else 0
        return bool(self._segments and not self._active_segment and not self._pending_interim
                    and max(last_seg_end, self._sealed_byte) >= self._last_speech
                    and not self._pcm_queue and self._bytes_sent == self._captured)

    def finish_result(self, timeout_s: float = 3.5, *, failure: str = "") -> LiveSessionResult:
        with self._lock:
            early = self._continuous and self._sealed_locked()
            unsealed_start_s = self._active_s - max(self._sealed_s, self._final_s)
            filler_tail_candidate = bool(
                self._continuous
                and self._segments
                and not self._active_segment
                and not self._pending_interim
                and not self._overflows
                and unsealed_start_s <= 1.0
            )
            self._finish_requested = True
            started = self._started and not self._cancelled
        self._wake_async_loop()
        wait_limit = min(timeout_s, 0.9) if (early or filler_tail_candidate) else timeout_s
        done = started and not failure and self._done_event.wait(wait_limit)
        tail_diag: Optional[tuple[float, int, bool, int, bool, int]] = None
        with self._lock:
            unsealed_s = self._active_s - max(self._sealed_s, self._final_s)
            still_filler_tail = bool(
                self._continuous
                and self._segments
                and not self._active_segment
                and not self._pending_interim
                and self._audio_stream_end_sent
                and self._bytes_sent == self._captured
                and not self._overflows
                and unsealed_s <= 1.0
            )
            if failure:
                reason = failure
            elif self._cancelled:
                reason = "cancelled"
            elif self._failed or not self._started:
                reason = self._failure_reason or ("setup_failed" if self._setup_ms is None else "socket_closed")
            elif self._bytes_sent != self._captured or self._overflows:
                reason = "incomplete_audio"
            elif early and self._sealed_locked() and self._audio_stream_end_sent:
                reason = "already_final_before_release"
            elif not done and still_filler_tail:
                reason = "sealed_filler_tail"
            elif not done:
                reason = "tail_timeout"
                tail_diag = (
                    unsealed_s,
                    len(self._segments),
                    self._pending_interim,
                    len(self._active_segment),
                    self._audio_stream_end_sent,
                    max(0, self._captured - self._bytes_sent),
                )
            elif self._generation_complete and (self._sealed_locked() or (not self._last_speech and not self._pending_interim and not self._active_segment)):
                reason = "completed"
            else:
                reason = "incomplete_audio"
            result = LiveSessionResult(reason, tuple(self._segments), self._captured, self._bytes_sent,
                                        self._events, self._transport, self._active_s, self._overflows,
                                        self._peak_draft_words)
        if tail_diag is not None:
            logger.info(
                "[Dictation] tail_timeout detail: unsealed=%.2fs segments=%d pending_interim=%s "
                "active_seg_len=%d end_sent=%s sent_deficit=%d",
                *tail_diag,
            )
        if not done:
            self.cancel()
        return result

    def finish(self, timeout_s: float = 2.5) -> Optional[str]:
        result = self.finish_result(timeout_s)
        return result.text if result.verified and not is_hallucination(result.text) else None

    def cancel(self) -> None:
        """Abort and close the WebSocket cleanly."""
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            self._ready = False
            self._pcm_queue.clear()
            started = self._started
            loop = self._loop
            wake = self._async_wake
            main_task = self._main_task
        if not started:
            self._done_event.set()
            return
        if loop is not None:
            if wake is not None:
                try:
                    loop.call_soon_threadsafe(wake.set)
                except RuntimeError:
                    pass
            if main_task is not None:
                try:
                    loop.call_soon_threadsafe(main_task.cancel)
                except RuntimeError:
                    pass

    def _thread_entry(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            task = loop.create_task(self._run_async(loop))
            with self._lock:
                self._loop = loop
                self._main_task = task
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("[STT-Live] Worker error: %s", _redact_ws_secret(exc))
            with self._lock:
                self._failed = True
                self._ready = False
        finally:
            with self._lock:
                self._ready = False
                self._loop = None
                self._async_wake = None
                self._main_task = None
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass
            self._done_event.set()

    def _combined_text_locked(self) -> str:
        parts = [seg.text for seg in self._segments]
        if self._active_segment:
            tail = _strip_sealed_prefix(self._active_segment, self._segments)
            if tail:
                parts.append(tail)
        return " ".join(parts)

    def _merge_active_segment_locked(self, incoming: str) -> None:
        cleaned = incoming.strip()
        if not cleaned:
            return
        prev = self._active_segment
        if not prev:
            self._active_segment = cleaned
            return
        norm_prev = _normalize_transcript_prefix(prev)
        norm_new = _normalize_transcript_prefix(cleaned)
        if not norm_new:
            return
        if not norm_prev:
            self._active_segment = cleaned
            return
        if norm_new == norm_prev:
            self._active_segment = cleaned
            return
        if (len(norm_prev) >= 3 and norm_new.startswith(norm_prev)) or norm_new.startswith(norm_prev + " "):
            self._active_segment = cleaned
            return
        if (len(norm_new) >= 3 and norm_prev.startswith(norm_new)) or norm_prev.startswith(norm_new + " "):
            return
        cp = _common_prefix_len(norm_prev, norm_new)
        min_len = min(len(norm_prev), len(norm_new))
        if cp >= 12 or (min_len >= 6 and cp >= 0.60 * min_len):
            self._active_segment = cleaned
            return
        self._active_segment = f"{prev} {cleaned}".strip()

    def _commit_active_segment_locked(self) -> None:
        raw = self._active_segment.strip()
        self._active_segment = ""
        if not raw:
            return
        seg = _strip_sealed_prefix(raw, self._segments)
        if not seg:
            if self._segments:
                self._sealed_byte = max(self._sealed_byte, self._final_byte)
                self._sealed_s = max(self._sealed_s, self._final_s)
                self._last_final = ""
            return
        if seg == raw and self._segments:
            rev_idx = _match_revised_sealed_suffix(raw, self._segments)
            if rev_idx is not None:
                replaced_n = len(self._segments) - rev_idx
                self._segments[rev_idx:] = [LiveSegment(raw, self._final_byte)]
                self._sealed_byte = max(self._sealed_byte, self._final_byte)
                self._sealed_s = max(self._sealed_s, self._final_s)
                self._last_final = ""
                logger.info(
                    "[Dictation] Replaced %d revised sealed segment(s) with updated cumulative final",
                    replaced_n,
                )
                return
        self._segments.append(LiveSegment(seg, self._final_byte))
        self._sealed_byte = max(self._sealed_byte, self._final_byte)
        self._sealed_s = self._final_s
        self._last_final = ""

    def _emit_interim(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        with self._lock:
            self._bytes_sent_at_last_rx = max(self._bytes_sent_at_last_rx, self._bytes_sent)
            accumulated = " ".join(seg.text for seg in self._segments)
            preview = cleaned
            if self._continuous and accumulated:
                stripped = _strip_sealed_prefix(cleaned, self._segments)
                if stripped != cleaned:
                    preview = f"{accumulated} {stripped}".strip() if stripped else accumulated
                elif not cleaned.startswith(accumulated):
                    preview = f"{accumulated} {cleaned}"
            if preview == self._last_interim or (
                self._continuous and
                _normalize_transcript_prefix(preview) == _normalize_transcript_prefix(self._last_interim)
            ):
                return
            self._peak_draft_words = max(self._peak_draft_words, len(preview.split()))
            self._pending_interim = True
            self._events += 1
            self._progress_s = self._sent_active_s
            self._last_interim = preview
            cb = self._on_interim
        if cb is not None:
            try:
                cb(preview)
            except Exception:
                pass

    def _record_final_segment(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        emit_preview = ""
        cb: Optional[Callable[[str], None]] = None
        with self._lock:
            self._bytes_sent_at_last_rx = max(self._bytes_sent_at_last_rx, self._bytes_sent)
            if cleaned == self._last_final:
                self._pending_interim = False
                self._final_byte = self._bytes_sent
                self._final_s = self._progress_s = self._sent_active_s
                return
            self._last_final = cleaned
            self._pending_interim = False
            self._events += 1
            self._final_byte = self._bytes_sent
            self._final_s = self._progress_s = self._sent_active_s
            self._merge_active_segment_locked(cleaned)
            if self._continuous:
                accumulated = self._combined_text_locked()
                if accumulated and accumulated != self._last_interim:
                    self._last_interim = accumulated
                    emit_preview = accumulated
                    cb = self._on_interim
        if cb is not None and emit_preview:
            try:
                cb(emit_preview)
            except Exception:
                pass

    async def _connect_and_setup(self, key: str) -> tuple[Any, Any]:
        url = f"{GEMINI_LIVE_WS_URL}?key={key}"
        t_start = time.perf_counter()
        ws, cm = await _open_ws_connection(self._ws_connector, url)
        try:
            setup_payload = {
                "setup": {
                    "model": GEMINI_TRANSCRIBE_LIVE_MODEL,
                    "generationConfig": {"responseModalities": ["TEXT"]},
                    "inputAudioTranscription": {
                        "languageCodes": ["en-US"],
                        "customVocabulary": list(self._vocabulary),
                        "mode": "SMART",
                    },
                }
            }
            await ws.send(json.dumps(setup_payload))
            deadline = time.monotonic() + 5.0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for setupComplete")
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                msg = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else {}
                if not isinstance(msg, dict):
                    continue
                if "error" in msg:
                    raise RuntimeError(f"Setup error: {msg['error']}")
                if "setupComplete" in msg:
                    setup_ms = (time.perf_counter() - t_start) * 1000.0
                    with self._lock:
                        self._setup_ms = setup_ms
                        self._ready = True
                    return ws, cm
        except Exception:
            await _close_ws_connection(ws, cm)
            raise

    async def _send_loop(self, ws: Any, wake: asyncio.Event) -> bool:
        """Stream queued PCM16 chunks and finally ``audioStreamEnd``; return whether any audio was sent."""
        mime = f"audio/pcm;rate={self._sample_rate}"
        while True:
            with self._lock:
                if self._cancelled or self._failed:
                    return False
                chunk = self._pcm_queue.popleft() if self._pcm_queue else None
                finishing = self._finish_requested
                sent_so_far = self._bytes_sent

            if chunk is not None:
                chunk, speech = chunk
                payload = {
                    "realtimeInput": {
                        "audio": {
                            "mimeType": mime,
                            "data": base64.b64encode(chunk).decode("ascii"),
                        }
                    }
                }
                await ws.send(json.dumps(payload))
                with self._lock:
                    self._bytes_sent += len(chunk)
                    self._sent_active_s += speech
                continue

            if finishing:
                if sent_so_far > 0:
                    await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))
                    with self._lock:
                        self._audio_stream_end_sent = True
                        if self._continuous and (self._sealed_locked() or not self._last_speech):
                            self._generation_complete = True
                            return False
                    return True
                return False

            wake.clear()
            with self._lock:
                should_wait = (
                    not self._pcm_queue
                    and not self._finish_requested
                    and not self._cancelled
                    and not self._failed
                )
            if should_wait:
                await wake.wait()

    async def _recv_loop(self, ws: Any, active_key: str) -> None:
        while True:
            with self._lock:
                if self._cancelled:
                    return
            try:
                raw = await ws.recv()
            except Exception as exc:
                name = type(exc).__name__
                with self._lock:
                    done = self._generation_complete or self._cancelled
                if "ConnectionClosedOK" in name:
                    if done:
                        return
                    logger.warning("[STT-Live] WebSocket closed before stream end; triggering fallback.")
                    with self._lock:
                        self._failed = True
                    self._wake_async_loop()
                    return
                if done:
                    return
                if self._on_key_failure is not None:
                    try:
                        self._on_key_failure(active_key, _redact_ws_secret(exc))
                    except Exception:
                        pass
                with self._lock:
                    self._failed = True
                self._wake_async_loop()
                raise

            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", errors="replace")
            if not isinstance(raw, str):
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if "error" in msg:
                if self._on_key_failure is not None:
                    try:
                        self._on_key_failure(active_key, _redact_ws_secret(msg.get("error")))
                    except Exception:
                        pass
                with self._lock:
                    self._failed = True
                self._wake_async_loop()
                return

            with self._lock:
                self._transport += 1
                self._bytes_sent_at_last_rx = self._bytes_sent
            sc = msg.get("serverContent")
            if not isinstance(sc, dict):
                continue
            interim = sc.get("interimInputTranscription")
            if isinstance(interim, dict):
                self._emit_interim(str(interim.get("text") or ""))

            final_tr = sc.get("inputTranscription")
            if isinstance(final_tr, dict):
                self._record_final_segment(str(final_tr.get("text") or ""))

            if sc.get("generationComplete") or sc.get("turnComplete"):
                with self._lock:
                    self._commit_active_segment_locked()
                    end_sent = self._audio_stream_end_sent
                    continuous = self._continuous
                    if (
                        continuous
                        and end_sent
                        and self._segments
                        and not self._active_segment
                        and not self._pending_interim
                        and (self._active_s - max(self._sealed_s, self._final_s)) <= 1.25
                    ):
                        # Trailing sigh/breath/filler after the last confirmed segment:
                        # Gemini completed the turn after audioStreamEnd with no pending draft.
                        self._sealed_byte = max(self._sealed_byte, self._bytes_sent)
                    if not continuous or (end_sent and self._sealed_locked()):
                        self._generation_complete = True
                        return

    async def _run_async(self, loop: asyncio.AbstractEventLoop) -> None:
        wake = asyncio.Event()
        with self._lock:
            self._async_wake = wake
            if self._cancelled:
                return

        ws = None
        cm = None
        active_key: Optional[str] = None
        last_exc: Optional[BaseException] = None

        for key in self._api_keys:
            with self._lock:
                if self._cancelled:
                    return
            try:
                ws, cm = await self._connect_and_setup(key)
                active_key = key
                if self._on_key_success is not None:
                    try:
                        self._on_key_success(key)
                    except Exception:
                        pass
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_exc = exc
                logger.warning("[STT-Live] Connect/setup failed (%s): %s", type(exc).__name__, _redact_ws_secret(exc))
                if self._on_key_failure is not None:
                    try:
                        self._on_key_failure(key, _redact_ws_secret(exc))
                    except Exception:
                        pass

        if ws is None or active_key is None:
            with self._lock:
                self._failed = True
                self._ready = False
            if last_exc is not None:
                logger.warning("[STT-Live] All live STT keys failed; falling back.")
            return

        try:
            with self._lock:
                if self._cancelled:
                    return
            send_task = asyncio.create_task(self._send_loop(ws, wake))
            recv_task = asyncio.create_task(self._recv_loop(ws, active_key))
            try:
                sent_audio = await send_task
                if sent_audio:
                    await recv_task
                else:
                    recv_task.cancel()
                    await asyncio.gather(recv_task, return_exceptions=True)
            except asyncio.CancelledError:
                send_task.cancel()
                recv_task.cancel()
                await asyncio.gather(send_task, recv_task, return_exceptions=True)
                raise
            except Exception as exc:
                if send_task.done() and not send_task.cancelled() and send_task.exception():
                    self._failure_reason = "send_failed"
                logger.warning("[STT-Live] Streaming error: %s", _redact_ws_secret(exc))
                if self._on_key_failure is not None:
                    try:
                        self._on_key_failure(active_key, _redact_ws_secret(exc))
                    except Exception:
                        pass
                with self._lock:
                    self._failed = True
                send_task.cancel()
                recv_task.cancel()
                await asyncio.gather(send_task, recv_task, return_exceptions=True)
        finally:
            with self._lock:
                self._ready = False
                # A verified stream end needn't wait for the socket close handshake.
                if (self._continuous and self._audio_stream_end_sent and self._generation_complete
                        and not self._failed and not self._cancelled):
                    self._done_event.set()
            await _close_ws_connection(ws, cm)


def _join_overlap(left: str, right: str) -> str:
    """Only called for the ~1.8 seconds replayed on a forced switch."""
    a, b = left.split(), right.split()
    for n in range(min(9, len(a), len(b)), 0, -1):
        tail = [_normalize_transcript_prefix(w) for w in a[-n:]]
        head = [_normalize_transcript_prefix(w) for w in b[:n]]
        if tail == head and any(head):
            return " ".join(a + b[n:])
        if (tail[:-1] == head[:-1] and len(tail[-1]) >= 3
                and head[-1].startswith(tail[-1])):
            return " ".join(a[:-1] + b[n-1:])
    # Handle 1-2 garbled cut-off words at the forced-rollover seam (e.g.
    # "... like the entire code's page" + "Like the entire codebase..."):
    norm_a = [_normalize_transcript_prefix(w) for w in a]
    norm_b = [_normalize_transcript_prefix(w) for w in b]
    for drop_a in (1, 2):
        if len(a) <= drop_a + 2:
            continue
        for k in range(min(8, len(a) - drop_a, len(b)), 2, -1):
            if norm_a[len(a) - drop_a - k : len(a) - drop_a] == norm_b[:k] and any(norm_b[:k]):
                return " ".join(a[: len(a) - drop_a - k] + b)
    for drop_b in (1, 2):
        if len(b) <= drop_b + 2:
            continue
        for k in range(min(8, len(a), len(b) - drop_b), 2, -1):
            if norm_a[len(a) - k :] == norm_b[drop_b : drop_b + k] and any(norm_a[len(a) - k :]):
                return " ".join(a + b[drop_b + k :])
    return " ".join(a + b)


class ContinuousLiveTranscriber:
    """Single capture-thread producer. Retire sockets off the microphone thread."""

    def __init__(
        self,
        factory: Callable[[], Optional[GeminiTranscribeLiveSession]],
        rate: int = 16000,
        *,
        max_recovery_reconnects: int = 2,
        rollover_cooldown_s: float = 5.0,
    ):
        self.factory = factory
        self.bps = rate * 2
        self.current = factory()
        self.next_session = None
        self.health = "healthy" if self.current else "Local audio"
        self.captured = self.window = self.overlap = 0
        self.tail = bytearray()
        self.pool = ThreadPoolExecutor(2, thread_name_prefix="dict-tail")
        self.pending: list[tuple[int, Future[LiveSessionResult]]] = []
        self.result: Optional[DictationResult] = None
        self.cancelled = False
        self._resolved = False
        self._retrying = False
        self._next_rollover_attempt_ts: float = 0.0
        self._rollover_cooldown_s: float = max(0.0, float(rollover_cooldown_s))
        self._recovery_reconnects: int = 0
        self._max_recovery_reconnects: int = max(0, int(max_recovery_reconnects))
        self.on_recovering: Optional[Callable[[], None]] = None

    def _safe_create_session(self) -> Optional[GeminiTranscribeLiveSession]:
        now = time.monotonic()
        if now < self._next_rollover_attempt_ts:
            return None
        sess = self.factory()
        if sess is None or getattr(sess, "failed", False):
            if sess is not None:
                try:
                    sess.cancel()
                except Exception:
                    pass
            self._next_rollover_attempt_ts = now + self._rollover_cooldown_s
            return None
        return sess

    def _has_failed_session(self) -> bool:
        for sess in (self.current, self.next_session):
            if sess is not None and getattr(sess, "failed", False):
                return True
        for _, fut in self.pending:
            if fut.done() and not fut.cancelled():
                try:
                    if fut.exception() is not None or not fut.result().verified:
                        return True
                except Exception:
                    return True
        return False

    def start_preconnect(self) -> None:
        if self.current:
            self.current.start_preconnect()

    def push_pcm(self, chunk: bytes) -> None:
        if self.cancelled or self._resolved:
            return
        self.captured += len(chunk)
        session = self.current
        if not session:
            return
        session.push_pcm(chunk)
        self.window += len(chunk)
        self.tail.extend(chunk)
        tail_cap = (int(self.bps * 1.8) // 2) * 2
        if tail_cap > 0:
            del self.tail[:-tail_cap]
        age = self.window / self.bps
        quiet_text, unsealed, pause = session.progress()
        # Long utterances may produce only revisions until audioStreamEnd.
        # Normal rollover bounds the wait for a final without aborting the stream.
        stalled = quiet_text >= 8
        if self._retrying and (session.is_ready or session._transport > 0 or session._events > 0):
            self._retrying = False
        if quiet_text >= 5:
            self.health = "Live stalled"
        elif self._retrying:
            self.health = "Retrying"
        else:
            self.health = "healthy"
        if age >= 25 and self.next_session is None and time.monotonic() >= self._next_rollover_attempt_ts:
            self.next_session = self._safe_create_session()
            if self.next_session:
                self.next_session.start_preconnect()
        natural = age >= 30 and pause >= .4
        # Ask for a final earlier on uninterrupted monologues. Keep the
        # overlap and verification path used for ordinary mid-word switches.
        long_draft = age >= 35 and unsealed >= 20
        if not (natural or long_draft or age >= 45 or stalled or session.failed):
            return
        is_recovery = bool(stalled or session.failed)
        failure = "speech_progress_stalled" if stalled and not session.failed else ""
        logger.info("[Dictation] rotate age=%.2fs unchanged=%.2fs unsealed=%.2fs pause=%.2fs failed=%s",
                    age, quiet_text, unsealed, pause, session.failed)
        self._retire(failure)
        self.current = self.next_session
        self.next_session = None
        if not self.current or self.current.failed:
            if self.current:
                self.current.cancel()
                self.current = None
            if is_recovery and self._recovery_reconnects >= self._max_recovery_reconnects:
                logger.warning(
                    "[Dictation] Recovery reconnect budget (%d) exhausted; continuing locally.",
                    self._max_recovery_reconnects,
                )
            else:
                if is_recovery:
                    self._recovery_reconnects += 1
                self.current = self._safe_create_session()
                if self.current:
                    self.start_preconnect()
        if not self.current:
            self._retrying = False
            self.health = "Local audio"
            self.window = self.overlap = 0
            self.tail.clear()
            return
        if is_recovery:
            self._retrying = True
            self.health = "Retrying"
        self.window = self.overlap = 0 if natural else len(self.tail)
        if self.overlap:
            self.current.push_pcm(bytes(self.tail))
        self.tail.clear()

    def _retire(self, failure: str = "") -> None:
        if self.current:
            self.pending.append((self.overlap, self.pool.submit(self.current.finish_result, failure=failure)))

    def cancel(self) -> None:
        self.cancelled = True
        for session in (self.current, self.next_session):
            if session:
                session.cancel()
        self.pool.shutdown(wait=False)

    def resolve(
        self,
        pcm: bytes,
        fallback: Callable[..., str],
        backend: str,
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> DictationResult:
        if self.cancelled:
            return DictationResult("", "", (), "cancelled", {
                "live_final_ms": None,
                "live_completed": False,
                "batch_started": False,
                "batch_parallel": False,
                "batch_start_offset_ms": None,
                "batch_duration_ms": None,
                "batch_finish_offset_ms": None,
                "hedge_delay_ms": 0.0,
                "hedge_cutover_ms": 0.0,
                "hedge_early_win": False,
                "resolve_total_ms": 0.0,
                "rollovers": max(0, len(self.pending) - 1),
                "winning_backend": "",
                "fallback_reason": "cancelled",
            })
        self._resolved = True
        if self.next_session:
            self.next_session.cancel()
        tail_session = None
        if self.current and self.pending and self.window == 0:
            self.current.cancel()
            self.current = None
        else:
            tail_session = self.current
            self._retire()

        hedge_cancel = cancel_event if cancel_event is not None else threading.Event()
        futures = [f for _, f in self.pending]
        hedge_future: Optional[Future[str]] = None
        hedge_done_ev = threading.Event()
        hedge_early_win = False
        try:
            hedge_delay_s = float(os.environ.get("GIDEON_STT_HEDGE_DELAY_S", "0.9"))
        except ValueError:
            hedge_delay_s = 0.9
        try:
            hedge_cutover_s = float(os.environ.get("GIDEON_STT_HEDGE_CUTOVER_S", "1.35"))
        except ValueError:
            hedge_cutover_s = 1.35

        clip_duration_s = (len(pcm) / float(self.bps)) if self.bps > 0 else 0.0
        allow_speculative_hedge = (
            bool(futures)
            and bool(pcm)
            and hedge_delay_s > 0.0
            and (clip_duration_s <= 30.0 or self._has_failed_session())
        )

        accepts_cancel = False
        try:
            sig = inspect.signature(fallback)
            accepts_cancel = (
                "cancel_event" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            )
        except (TypeError, ValueError):
            accepts_cancel = False

        t_resolve_perf = time.perf_counter()
        timing_lock = threading.Lock()
        timing_state: dict[str, Any] = {
            "live_final_ms": None,
            "live_completed": False,
            "batch_started": False,
            "batch_parallel": False,
            "batch_start_offset_ms": None,
            "batch_duration_ms": None,
            "batch_finish_offset_ms": None,
            "hedge_delay_ms": round(max(0.0, hedge_delay_s) * 1000.0, 1),
            "hedge_cutover_ms": round(max(0.0, hedge_cutover_s) * 1000.0, 1),
            "hedge_early_win": False,
            "resolve_total_ms": 0.0,
            "rollovers": max(0, len(self.pending) - 1),
            "winning_backend": "",
            "fallback_reason": "",
        }

        def _snapshot_timing(*, winning_backend: str, fallback_reason: str, early_win: bool) -> dict[str, Any]:
            with timing_lock:
                snap = dict(timing_state)
            snap["hedge_early_win"] = bool(early_win)
            snap["resolve_total_ms"] = round((time.perf_counter() - t_resolve_perf) * 1000.0, 1)
            snap["winning_backend"] = winning_backend
            snap["fallback_reason"] = fallback_reason
            return snap

        def _run_fallback_timed(parallel: bool, ev: threading.Event) -> str:
            if ev.is_set():
                return ""
            t_start = time.perf_counter()
            start_offset_ms = round((t_start - t_resolve_perf) * 1000.0, 1)
            with timing_lock:
                timing_state["batch_started"] = True
                timing_state["batch_parallel"] = bool(parallel)
                timing_state["batch_start_offset_ms"] = start_offset_ms
            try:
                if accepts_cancel:
                    return str(fallback(cancel_event=ev) or "")
                return str(fallback() or "")
            finally:
                t_end = time.perf_counter()
                with timing_lock:
                    timing_state["batch_duration_ms"] = round((t_end - t_start) * 1000.0, 1)
                    timing_state["batch_finish_offset_ms"] = round((t_end - t_resolve_perf) * 1000.0, 1)

        if allow_speculative_hedge:
            _done, not_done = wait_futures(futures, timeout=hedge_delay_s)
            if not not_done:
                with timing_lock:
                    timing_state["live_final_ms"] = round((time.perf_counter() - t_resolve_perf) * 1000.0, 1)
                    timing_state["live_completed"] = True
            else:
                # Start hedged batch fallback in parallel so a stalled Gemini tail
                # doesn't incur a full serial 3.5s timeout + fallback upload delay.
                hedge_future = Future()

                def _run_hedge() -> None:
                    try:
                        hedge_future.set_result(_run_fallback_timed(parallel=True, ev=hedge_cancel))
                    except BaseException as exc:
                        if not hedge_future.done():
                            hedge_future.set_exception(exc)
                    finally:
                        hedge_done_ev.set()

                threading.Thread(target=_run_hedge, name="dict-hedge", daemon=True).start()
                while not_done:
                    elapsed = time.perf_counter() - t_resolve_perf
                    if hedge_done_ev.is_set() and elapsed >= hedge_cutover_s:
                        try:
                            _cand = str(hedge_future.result() or "").strip()
                        except Exception:
                            _cand = ""
                        if _cand:
                            hedge_early_win = True
                            for sess in (tail_session, self.current, self.next_session):
                                if sess is not None:
                                    try:
                                        sess.cancel()
                                    except Exception:
                                        pass
                            break
                    step = 0.05
                    _d2, not_done = wait_futures(list(not_done), timeout=step)
                if not not_done and not hedge_early_win:
                    with timing_lock:
                        timing_state["live_final_ms"] = round((time.perf_counter() - t_resolve_perf) * 1000.0, 1)
                        timing_state["live_completed"] = True

        self.pool.shutdown(wait=not hedge_early_win)
        if not hedge_early_win and futures:
            with timing_lock:
                if timing_state["live_final_ms"] is None:
                    timing_state["live_final_ms"] = round((time.perf_counter() - t_resolve_perf) * 1000.0, 1)
                    timing_state["live_completed"] = True

        if hedge_early_win and hedge_future is not None:
            logger.warning(
                "[Dictation] rollovers=%d fallback=tail_timeout (hedged cutover at %.2fs)",
                max(0, len(self.pending) - 1),
                time.perf_counter() - t_resolve_perf,
            )
            if self.on_recovering:
                self.on_recovering()
            try:
                fb_text = str(hedge_future.result() or "")
            except Exception as exc:
                logger.warning("[Dictation] Hedged fallback raised unexpectedly: %s", exc)
                fb_text = ""
            timing = _snapshot_timing(winning_backend=backend, fallback_reason="tail_timeout", early_win=True)
            self.result = DictationResult(fb_text, backend, (), "tail_timeout", timing)
            return self.result

        sessions = tuple(f.result() for _, f in self.pending)
        text = reason = ""
        covered = 0
        for i, (result, (overlap, _)) in enumerate(zip(sessions, self.pending)):
            covered += result.captured_bytes - overlap
            words = len(result.text.split())
            sparse = result.active_s >= 8 and words < 1.2 * result.active_s
            logger.info("[Dictation] session=%d captured=%.2fs sent=%.2fs active=%.2fs events=%d rx=%d "
                        "sealed=%d overflow=%d overlap=%.2fs sparse=%s reason=%s",
                        i, result.captured_bytes/self.bps, result.sent_bytes/self.bps, result.active_s,
                        result.meaningful_events, result.transport_events, len(result.segments),
                        result.overflows, overlap/self.bps, sparse, result.reason)
            if not result.verified:
                reason = reason or result.reason
            elif (result.peak_draft_words - words >= 12 and words < .6 * result.peak_draft_words):
                # Sent bytes alone cannot prove that Gemini kept the whole draft.
                reason = reason or "truncated_final"
            elif result.active_s and is_hallucination(result.text):
                reason = reason or "incomplete_audio"
            text = _join_overlap(text, result.text) if overlap else (text + " " + result.text).strip()
        if not sessions:
            reason = "setup_failed"
        if covered != len(pcm) or self.captured != len(pcm) or is_hallucination(text):
            reason = reason or "incomplete_audio"
        if reason:
            logger.warning("[Dictation] rollovers=%d fallback=%s", max(0, len(sessions)-1), reason)
            if self.on_recovering:
                self.on_recovering()
            if hedge_future is not None:
                try:
                    fb_text = str(hedge_future.result() or "")
                except Exception as exc:
                    logger.warning("[Dictation] Hedged fallback failed: %s", exc)
                    fb_text = ""
            else:
                fb_text = _run_fallback_timed(parallel=False, ev=hedge_cancel)
            timing = _snapshot_timing(winning_backend=backend, fallback_reason=reason, early_win=False)
            self.result = DictationResult(fb_text, backend, sessions, reason, timing)
        else:
            # Live won cleanly: immediately cancel any in-flight hedge so it stops issuing further calls/chunks.
            hedge_cancel.set()
            timing = _snapshot_timing(winning_backend="gemini_transcribe_live", fallback_reason="", early_win=False)
            self.result = DictationResult(text, "gemini_transcribe_live", sessions, "", timing)
        return self.result


class WinSTT:
    """Stateless, zero-idle-RAM speech transcriber with live streaming support."""

    def __init__(self, backend: Optional[str] = None) -> None:
        self.backend = (backend or os.environ.get("GIDEON_STT_BACKEND") or "auto").strip().lower()
        self._http: Optional[httpx.Client] = None
        self._live_key_lock = threading.Lock()
        self._live_key_index = 0
        self._live_key_cooldowns: dict[str, float] = {}
        self._live_key_strikes: dict[str, int] = {}
        self._batch_key_lock = threading.Lock()
        self._batch_key_index = 0
        self._batch_key_cooldowns: dict[str, float] = {}
        self._batch_key_strikes: dict[str, int] = {}
        self._groq_cooldown_until: float = 0.0
        self._groq_strikes: int = 0
        self.last_backend: str = ""
        self.last_model: str = ""
        self.last_batch_result: Optional[BatchTranscriptionResult] = None
        self.last_dictation_timing: dict[str, Any] = {}

    def close(self) -> None:
        if self._http is not None:
            try:
                self._http.close()
            except Exception:
                pass
            self._http = None

    def _batch_candidates(self) -> list[str]:
        if self.backend == "whispercpp":
            return ["whispercpp"]
        if self.backend == "gemini_batch":
            return ["gemini_batch"]
        if self.backend == "groq":
            out = ["groq"]
            if _find_whisper_cli() is not None:
                out.append("whispercpp")
            return out
        # auto / live fallback chain: gemini-transcribe-1 -> groq -> whisper.cpp
        candidates: list[str] = []
        if select_live_stt_keys(_load_gemini_api_keys()):
            candidates.append("gemini_batch")
        if os.environ.get("GROQ_API_KEY", "").strip():
            candidates.append("groq")
        if _find_whisper_cli() is not None or not candidates:
            candidates.append("whispercpp")
        return candidates

    def _batch_backend(self) -> str:
        candidates = self._batch_candidates()
        return candidates[0] if candidates else "whispercpp"

    def active_backend(self) -> str:
        if self.backend == "live":
            return "live"
        if self.backend == "auto" and self.live_streaming_enabled():
            return "live"
        return self._batch_backend()

    def live_streaming_enabled(self) -> bool:
        if self.backend not in {"auto", "live"}:
            return False
        raw = os.environ.get("GIDEON_LIVE_STT_ENABLED", "").strip().lower()
        if raw in {"0", "false", "no", "off"}:
            return False
        return bool(select_live_stt_keys(_load_gemini_api_keys()))

    def _record_live_key_failure(self, key: str, reason: str = "") -> None:
        low = str(reason or "").lower()
        is_quota = any(tok in low for tok in ("429", "quota", "resource_exhausted", "rate limit"))
        with self._live_key_lock:
            if is_quota:
                strikes = self._live_key_strikes.get(key, 0) + 1
                self._live_key_strikes[key] = strikes
                cooldown = _BATCH_KEY_COOLDOWN_ESCALATION_S[
                    min(strikes - 1, len(_BATCH_KEY_COOLDOWN_ESCALATION_S) - 1)
                ]
            else:
                cooldown = _TRANSIENT_STT_COOLDOWN_S
            until = time.monotonic() + cooldown
            self._live_key_cooldowns[key] = max(self._live_key_cooldowns.get(key, 0.0), until)

    def _record_live_key_success(self, key: str) -> None:
        with self._live_key_lock:
            now = time.monotonic()
            if self._live_key_cooldowns.get(key, 0.0) <= now:
                self._live_key_cooldowns.pop(key, None)
                self._live_key_strikes.pop(key, None)

    def _record_batch_key_rate_limit(
        self,
        key: str,
        *,
        retry_after_s: Optional[float] = None,
        permanent: bool = False,
    ) -> float:
        with self._batch_key_lock:
            strikes = self._batch_key_strikes.get(key, 0) + 1
            self._batch_key_strikes[key] = strikes
            if permanent:
                cooldown = 3600.0
            elif retry_after_s is not None:
                cooldown = max(5.0, min(3600.0, float(retry_after_s)))
            else:
                cooldown = _BATCH_KEY_COOLDOWN_ESCALATION_S[
                    min(strikes - 1, len(_BATCH_KEY_COOLDOWN_ESCALATION_S) - 1)
                ]
            until = time.monotonic() + cooldown
            self._batch_key_cooldowns[key] = max(self._batch_key_cooldowns.get(key, 0.0), until)
            return cooldown

    def _record_batch_key_success(self, key: str) -> None:
        with self._batch_key_lock:
            now = time.monotonic()
            if self._batch_key_cooldowns.get(key, 0.0) <= now:
                self._batch_key_cooldowns.pop(key, None)
                self._batch_key_strikes.pop(key, None)

    def _next_batch_keys(self) -> tuple[str, ...]:
        pool = select_live_stt_keys(_load_gemini_api_keys())
        if not pool:
            return ()
        now = time.monotonic()
        with self._batch_key_lock:
            usable = [k for k in pool if self._batch_key_cooldowns.get(k, 0.0) <= now]
            if not usable:
                return ()
            start = self._batch_key_index % len(usable)
            rotated = tuple(usable[(start + i) % len(usable)] for i in range(len(usable)))
            self._batch_key_index = (start + 1) % len(usable)
            return rotated

    def _record_groq_rate_limit(self, retry_after_s: Optional[float] = None) -> float:
        with self._batch_key_lock:
            self._groq_strikes += 1
            if retry_after_s is not None:
                cooldown = max(5.0, min(3600.0, float(retry_after_s)))
            else:
                cooldown = _BATCH_KEY_COOLDOWN_ESCALATION_S[
                    min(self._groq_strikes - 1, len(_BATCH_KEY_COOLDOWN_ESCALATION_S) - 1)
                ]
            self._groq_cooldown_until = max(self._groq_cooldown_until, time.monotonic() + cooldown)
            return cooldown

    def _record_groq_success(self) -> None:
        with self._batch_key_lock:
            if self._groq_cooldown_until <= time.monotonic():
                self._groq_strikes = 0
                self._groq_cooldown_until = 0.0

    def _next_live_keys(self) -> tuple[str, ...]:
        pool = select_live_stt_keys(_load_gemini_api_keys())
        if not pool:
            return ()
        now = time.monotonic()
        with self._live_key_lock:
            usable = [k for k in pool if self._live_key_cooldowns.get(k, 0.0) <= now]
            if not usable:
                return ()
            start = self._live_key_index % len(usable)
            rotated = tuple(usable[(start + i) % len(usable)] for i in range(len(usable)))
            self._live_key_index = (start + 1) % len(usable)
            return rotated

    def create_live_session(
        self,
        on_interim: Optional[Callable[[str], None]] = None,
        sample_rate: int = 16000,
        *,
        continuous: bool = False,
    ) -> Optional[GeminiTranscribeLiveSession | ContinuousLiveTranscriber]:
        if continuous:
            return ContinuousLiveTranscriber(
                lambda: self._create_session(on_interim, sample_rate, True), sample_rate)
        return self._create_session(on_interim, sample_rate, False)

    def _create_session(self, on_interim, sample_rate, continuous):
        if not self.live_streaming_enabled():
            return None
        keys = self._next_live_keys()
        if not keys:
            logger.warning("[STT-Live] All live STT keys are cooling down; using fallback STT.")
            return None
        vocab = build_live_stt_vocabulary()
        return GeminiTranscribeLiveSession(
            api_keys=keys,
            vocabulary=vocab,
            on_interim=on_interim,
            sample_rate=sample_rate,
            on_key_failure=self._record_live_key_failure,
            on_key_success=self._record_live_key_success,
            continuous=continuous,
        )

    def _live_transcript_looks_truncated(
        self,
        live_session: GeminiTranscribeLiveSession,
        live_text: str,
        fallback_pcm: bytes,
        *,
        sample_rate: int,
        channels: int,
    ) -> bool:
        if not fallback_pcm:
            return False
        bytes_per_sec = max(1, int(sample_rate) * max(1, int(channels)) * 2)
        pcm_len = len(fallback_pcm) & ~1
        pcm_dur_s = pcm_len / float(bytes_per_sec)
        sent_bytes = int(live_session.bytes_sent or 0)
        if pcm_dur_s >= 2.0 and sent_bytes < max(0, pcm_len - int(bytes_per_sec * 1.5)):
            logger.warning(
                "[STT-Live] Sent audio shorter than captured buffer (%.2fs vs %.2fs); falling back",
                sent_bytes / float(bytes_per_sec),
                pcm_dur_s,
            )
            return True
        last_rx_bytes = int(getattr(live_session, "bytes_sent_at_last_rx", 0) or 0)
        if last_rx_bytes > 0 and (pcm_len - last_rx_bytes) > int(bytes_per_sec * 2.5):
            tail_speech_s = active_speech_seconds(
                fallback_pcm[last_rx_bytes:pcm_len],
                sample_rate=sample_rate,
                channels=channels,
            )
            if tail_speech_s >= 2.0:
                logger.warning(
                    "[STT-Live] %.2fs active speech after last live transcript update; falling back",
                    tail_speech_s,
                )
                return True
        if pcm_dur_s >= 8.0:
            active_s = active_speech_seconds(fallback_pcm[:pcm_len], sample_rate=sample_rate, channels=channels)
            word_count = len(live_text.split())
            if active_s >= 8.0 and word_count < 1.2 * active_s and not last_rx_bytes:
                logger.warning(
                    "[STT-Live] Suspiciously short transcript (%d words for %.2fs active speech); falling back",
                    word_count,
                    active_s,
                )
                return True
        return False

    def transcribe_with_live_fallback(
        self,
        live_session: Optional[GeminiTranscribeLiveSession | ContinuousLiveTranscriber],
        fallback_pcm: bytes,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> tuple[str, str]:
        if isinstance(live_session, ContinuousLiveTranscriber):
            cancel_ev = threading.Event()
            fallback_meta: dict[str, str] = {"backend": "", "model": ""}

            def _fallback_cb(*, cancel_event: Optional[threading.Event] = None) -> str:
                text = self.transcribe_pcm(
                    fallback_pcm,
                    sample_rate=sample_rate,
                    channels=channels,
                    cancel_event=cancel_event or cancel_ev,
                )
                fallback_meta["backend"] = self.last_backend
                fallback_meta["model"] = self.last_model
                return text

            result = live_session.resolve(
                fallback_pcm,
                _fallback_cb,
                self._batch_backend(),
                cancel_event=cancel_ev,
            )
            if result.backend == "gemini_transcribe_live":
                self.last_backend = "gemini_transcribe_live"
                self.last_model = GEMINI_TRANSCRIBE_LIVE_MODEL.removeprefix("models/")
                self.last_dictation_timing = dict(result.timing)
                return result.text, result.backend
            actual_backend = fallback_meta["backend"] or self.last_backend or result.backend
            actual_model = fallback_meta["model"] or self.last_model
            self.last_backend = actual_backend
            self.last_model = actual_model
            timing = dict(result.timing)
            if actual_backend:
                timing["winning_backend"] = actual_backend
            if actual_model:
                timing["winning_model"] = actual_model
            self.last_dictation_timing = timing
            return result.text, actual_backend
        t0 = time.perf_counter()
        live_final_ms: Optional[float] = None
        if live_session is not None:
            wait_s = 3.5 if getattr(live_session, "_continuous", False) else 2.5
            live_text = live_session.finish(timeout_s=wait_s)
            live_final_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if live_text and not is_hallucination(live_text):
                if not self._live_transcript_looks_truncated(
                    live_session,
                    live_text,
                    fallback_pcm,
                    sample_rate=sample_rate,
                    channels=channels,
                ):
                    self.last_backend = "gemini_transcribe_live"
                    self.last_model = GEMINI_TRANSCRIBE_LIVE_MODEL.removeprefix("models/")
                    self.last_dictation_timing = {
                        "live_final_ms": live_final_ms,
                        "live_completed": True,
                        "batch_started": False,
                        "batch_parallel": False,
                        "batch_start_offset_ms": None,
                        "batch_duration_ms": None,
                        "batch_finish_offset_ms": None,
                        "hedge_early_win": False,
                        "resolve_total_ms": live_final_ms,
                        "rollovers": 0,
                        "winning_backend": "gemini_transcribe_live",
                        "winning_model": self.last_model,
                        "fallback_reason": "",
                    }
                    return live_text.strip(), "gemini_transcribe_live"
        t_fb = time.perf_counter()
        self.last_backend = ""
        self.last_model = ""
        fallback_text = self.transcribe_pcm(fallback_pcm, sample_rate=sample_rate, channels=channels)
        t_end = time.perf_counter()
        fallback_backend = self.last_backend or self._batch_backend()
        fallback_model = self.last_model
        self.last_dictation_timing = {
            "live_final_ms": live_final_ms,
            "live_completed": live_session is not None,
            "batch_started": True,
            "batch_parallel": False,
            "batch_start_offset_ms": round((t_fb - t0) * 1000.0, 1),
            "batch_duration_ms": round((t_end - t_fb) * 1000.0, 1),
            "batch_finish_offset_ms": round((t_end - t0) * 1000.0, 1),
            "hedge_early_win": False,
            "resolve_total_ms": round((t_end - t0) * 1000.0, 1),
            "rollovers": 0,
            "winning_backend": fallback_backend,
            "winning_model": fallback_model,
            "fallback_reason": f"live_stt_fallback:{fallback_backend}" if live_session is not None else "",
        }
        return fallback_text, fallback_backend

    def transcribe_pcm(
        self,
        pcm_bytes: bytes,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> str:
        """Pre-filter pure silence, trim dead air padding, and transcribe PCM16 audio."""
        if cancel_event is not None and cancel_event.is_set():
            return ""
        if not pcm_bytes or len(pcm_bytes) < 4:
            return ""
        peak, rms = pcm16_peak_and_rms(pcm_bytes)
        if peak < SILENCE_PEAK_THRESHOLD or rms < SILENCE_RMS_THRESHOLD:
            logger.info("[STT] Dropped pure-silence clip before upload (peak=%.5f, rms=%.5f)", peak, rms)
            return ""
        trimmed = trim_pcm16_silence(pcm_bytes, sample_rate=sample_rate, channels=channels)
        bytes_per_sec = max(1, sample_rate * max(1, channels) * 2)
        raw_s = (len(pcm_bytes) & ~1) / bytes_per_sec
        trimmed_s = len(trimmed) / bytes_per_sec
        if (raw_s - trimmed_s) > 0.5:
            logger.info("[STT] Trimmed audio %.2fs -> %.2fs", raw_s, trimmed_s)
        chunks = split_pcm16_chunks(
            trimmed,
            sample_rate=sample_rate,
            channels=channels,
            max_chunk_s=120.0,
        )
        if len(chunks) <= 1:
            if cancel_event is not None and cancel_event.is_set():
                return ""
            wav_bytes = pcm16_to_wav_bytes(trimmed, sample_rate=sample_rate, channels=channels)
            return self._transcribe_wav_for_pcm(
                wav_bytes,
                cancel_event=cancel_event,
                deadline=deadline,
                clip_duration_s=trimmed_s,
            ) or ""

        logger.info("[STT] Chunking %.2fs audio into %d <=120s segments", trimmed_s, len(chunks))
        parts: list[str] = []
        for chunk in chunks:
            if cancel_event is not None and cancel_event.is_set():
                return ""
            if deadline is not None and time.monotonic() >= deadline:
                logger.warning("[STT] Deadline exceeded before chunk %d; refusing partial transcript", len(parts) + 1)
                return ""
            c_peak, c_rms = pcm16_peak_and_rms(chunk)
            if c_peak < SILENCE_PEAK_THRESHOLD or c_rms < SILENCE_RMS_THRESHOLD:
                continue
            c_dur_s = len(chunk) / float(bytes_per_sec)
            wav_bytes = pcm16_to_wav_bytes(chunk, sample_rate=sample_rate, channels=channels)
            seg = self._transcribe_wav_for_pcm(
                wav_bytes,
                cancel_event=cancel_event,
                deadline=deadline,
                clip_duration_s=c_dur_s,
            )
            if not seg:
                logger.error("[STT] Chunk %d failed, refusing partial transcript", len(parts) + 1)
                return ""
            parts.append(seg)
        return " ".join(parts).strip()

    def _transcribe_wav_for_pcm(
        self,
        wav_bytes: bytes,
        *,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
        clip_duration_s: float = 0.0,
    ) -> Optional[str]:
        """Call ``transcribe_wav_bytes`` while staying compatible with monkeypatched test doubles."""
        fn = self.transcribe_wav_bytes
        if getattr(fn, "__func__", None) is WinSTT.transcribe_wav_bytes:
            res = self._transcribe_wav_bytes_detailed(
                wav_bytes,
                cancel_event=cancel_event,
                deadline=deadline,
                clip_duration_s=clip_duration_s,
            )
            return res.text or None
        return fn(wav_bytes)

    def _transcribe_wav_bytes_detailed(
        self,
        wav_bytes: bytes,
        *,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
        clip_duration_s: float = 0.0,
    ) -> BatchTranscriptionResult:
        t0 = time.perf_counter()
        if cancel_event is not None and cancel_event.is_set():
            return BatchTranscriptionResult("", "", "", 0.0, "cancelled")
        if not wav_bytes or len(wav_bytes) < 1024:
            return BatchTranscriptionResult("", "", "", 0.0, "too_short")

        candidates = self._batch_candidates()
        last_reason = "no_provider"
        for idx, provider in enumerate(candidates):
            if cancel_event is not None and cancel_event.is_set():
                return BatchTranscriptionResult("", "", "", (time.perf_counter() - t0) * 1000.0, "cancelled")
            if deadline is not None and time.monotonic() >= deadline:
                return BatchTranscriptionResult("", "", "", (time.perf_counter() - t0) * 1000.0, "deadline_exceeded")

            raw_text: Optional[str] = None
            model_name = ""
            if provider == "gemini_batch":
                model_name = GEMINI_TRANSCRIBE_BATCH_MODEL
                raw_text = self._transcribe_gemini_batch_wav(
                    wav_bytes,
                    cancel_event=cancel_event,
                    deadline=deadline,
                    clip_duration_s=clip_duration_s,
                )
            elif provider == "groq":
                model_name = os.environ.get("GIDEON_GROQ_STT_MODEL", DEFAULT_GROQ_STT_MODEL).strip() or DEFAULT_GROQ_STT_MODEL
                raw_text = self._transcribe_groq(
                    wav_bytes,
                    cancel_event=cancel_event,
                    deadline=deadline,
                    clip_duration_s=clip_duration_s,
                )
            else:
                model_name = "whisper.cpp"
                raw_text = self._transcribe_whispercpp_bytes(wav_bytes)

            if cancel_event is not None and cancel_event.is_set():
                return BatchTranscriptionResult("", "", "", (time.perf_counter() - t0) * 1000.0, "cancelled")

            if raw_text and not is_hallucination(raw_text):
                cleaned = raw_text.strip()
                res = BatchTranscriptionResult(
                    text=cleaned,
                    backend=provider,
                    model=model_name,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                    reason="",
                )
                self.last_backend = provider
                self.last_model = model_name
                self.last_batch_result = res
                return res

            last_reason = "empty_or_hallucinated" if raw_text is not None else "provider_failed"
            if raw_text is not None:
                logger.info("[STT] Filtered %s transcript %r; trying fallback", provider, raw_text)
            elif idx + 1 < len(candidates):
                logger.warning("[STT] %s failed; falling back to %s", provider, candidates[idx + 1])

        res = BatchTranscriptionResult(
            text="",
            backend="",
            model="",
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
            reason=last_reason,
        )
        self.last_backend = ""
        self.last_model = ""
        self.last_batch_result = res
        return res

    def transcribe_wav_bytes(
        self,
        wav_bytes: bytes,
        *,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
        clip_duration_s: float = 0.0,
    ) -> Optional[str]:
        res = self._transcribe_wav_bytes_detailed(
            wav_bytes,
            cancel_event=cancel_event,
            deadline=deadline,
            clip_duration_s=clip_duration_s,
        )
        return res.text or None

    def transcribe_wav_file(self, wav_path: Path | str) -> Optional[str]:
        path = Path(wav_path)
        if not path.is_file():
            return None
        mode = self._batch_backend()
        if mode in {"gemini_batch", "groq"}:
            return self.transcribe_wav_bytes(path.read_bytes())
        text = self._run_whispercpp_file(path)
        if is_hallucination(text):
            logger.info("[STT] Filtered raw transcript: %r", text)
            return None
        self.last_backend = "whispercpp"
        self.last_model = "whisper.cpp"
        return text.strip() if text else None

    @staticmethod
    def _extract_gemini_transcription_text(data: Any) -> str:
        """Extract ``audioTranscription.text`` parts first, falling back to ``text`` parts."""
        if not isinstance(data, dict):
            return ""
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            return ""
        content = candidates[0].get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            return ""
        audio_parts: list[str] = []
        text_parts: list[str] = []
        for part in parts:
            if not isinstance(part, dict) or part.get("thought") is True:
                continue
            at = part.get("audioTranscription")
            if isinstance(at, dict) and isinstance(at.get("text"), str) and at["text"]:
                audio_parts.append(at["text"])
            elif isinstance(part.get("text"), str) and part["text"]:
                text_parts.append(part["text"])
        if audio_parts:
            return " ".join(p.strip() for p in audio_parts if p.strip()).strip()
        return " ".join(p.strip() for p in text_parts if p.strip()).strip()

    def _duration_timeout_s(self, clip_duration_s: float, deadline: Optional[float]) -> Optional[float]:
        base = max(8.0, min(30.0, float(clip_duration_s) * 0.6 + 8.0)) if clip_duration_s > 0 else 20.0
        if deadline is None:
            return base
        rem = deadline - time.monotonic()
        if rem <= 0.2:
            return None
        return min(base, rem)

    def _transcribe_gemini_batch(
        self,
        pcm: bytes,
        sample_rate: int = 16000,
        channels: int = 1,
        *,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> Optional[str]:
        if cancel_event is not None and cancel_event.is_set():
            return None
        if not pcm or len(pcm) < 4:
            return None
        bytes_per_sec = max(1, int(sample_rate) * max(1, int(channels)) * 2)
        clip_duration_s = (len(pcm) & ~1) / float(bytes_per_sec)
        wav_bytes = pcm16_to_wav_bytes(pcm, sample_rate=sample_rate, channels=channels)
        return self._transcribe_gemini_batch_wav(
            wav_bytes,
            cancel_event=cancel_event,
            deadline=deadline,
            clip_duration_s=clip_duration_s,
        )

    def _transcribe_gemini_batch_wav(
        self,
        wav_bytes: bytes,
        *,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
        clip_duration_s: float = 0.0,
    ) -> Optional[str]:
        if cancel_event is not None and cancel_event.is_set():
            return None
        keys = self._next_batch_keys()
        if not keys:
            return None
        url = GEMINI_GENERATE_URL_TEMPLATE.format(model=GEMINI_TRANSCRIBE_BATCH_MODEL)
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": "audio/wav",
                                "data": base64.b64encode(wav_bytes).decode("ascii"),
                            }
                        }
                    ]
                }
            ],
            "generationConfig": {"audioTranscriptionConfig": {"mode": "SMART"}},
        }
        if self._http is None or self._http.is_closed:
            self._http = httpx.Client(timeout=30.0)

        for key in keys:
            if cancel_event is not None and cancel_event.is_set():
                return None
            timeout_s = self._duration_timeout_s(clip_duration_s, deadline)
            if timeout_s is None:
                return None
            try:
                resp = self._http.post(
                    url,
                    headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                    json=payload,
                    timeout=timeout_s,
                )
            except Exception as exc:
                logger.warning("Gemini batch STT error: %s", _redact_ws_secret(exc))
                continue
            status = getattr(resp, "status_code", None)
            if status == 200:
                self._record_batch_key_success(key)
                try:
                    data = resp.json()
                except Exception as exc:
                    logger.warning("Gemini batch STT unreadable JSON: %s", exc)
                    continue
                extracted = self._extract_gemini_transcription_text(data)
                if is_hallucination(extracted):
                    logger.info("[STT] Filtered Gemini batch transcript: %r", extracted)
                    return None
                return extracted.strip()
            if status == 429:
                retry_after = _parse_retry_after_seconds(getattr(resp, "headers", None))
                cooldown = self._record_batch_key_rate_limit(key, retry_after_s=retry_after)
                logger.warning("Gemini batch STT HTTP 429; key cooling %.0fs", cooldown)
                continue
            if status in {401, 403}:
                cooldown = self._record_batch_key_rate_limit(key, permanent=True)
                logger.warning("Gemini batch STT HTTP %s; key cooling %.0fs", status, cooldown)
                continue
            logger.warning("Gemini batch STT HTTP %s", status)
            if isinstance(status, int) and 400 <= status < 500:
                return None
        return None

    def _transcribe_groq(
        self,
        wav_bytes: bytes,
        *,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
        clip_duration_s: float = 0.0,
    ) -> Optional[str]:
        if cancel_event is not None and cancel_event.is_set():
            return None
        key = os.environ.get("GROQ_API_KEY", "").strip()
        if not key:
            return None
        if self._groq_cooldown_until > time.monotonic():
            logger.warning("Groq STT is in rate-limit cooldown; skipping")
            return None
        timeout_s = self._duration_timeout_s(clip_duration_s, deadline)
        if timeout_s is None:
            return None
        if self._http is None or self._http.is_closed:
            self._http = httpx.Client(timeout=30.0)
        try:
            resp = self._http.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {key}"},
                data={
                    "model": os.environ.get("GIDEON_GROQ_STT_MODEL", DEFAULT_GROQ_STT_MODEL),
                    "language": "en",
                    "response_format": "json",
                    "prompt": ", ".join(build_live_stt_vocabulary(60))[:500],
                },
                files={"file": ("audio.wav", wav_bytes, "audio/wav")},
                timeout=timeout_s,
            )
            if resp.status_code == 200:
                self._record_groq_success()
                return str(resp.json().get("text") or "").strip()
            if resp.status_code == 429:
                retry_after = _parse_retry_after_seconds(getattr(resp, "headers", None))
                cooldown = self._record_groq_rate_limit(retry_after_s=retry_after)
                logger.warning("Groq STT HTTP 429; cooling down %.0fs", cooldown)
                return None
            logger.warning("Groq STT HTTP %s: %s", resp.status_code, resp.text[:150])
        except Exception as exc:
            logger.warning("Groq STT error: %s", exc)
        return None

    def _transcribe_whispercpp_bytes(self, wav_bytes: bytes) -> Optional[str]:
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tf.write(wav_bytes)
                tmp_path = Path(tf.name)
            return self._run_whispercpp_file(tmp_path)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _run_whispercpp_file(self, wav_path: Path) -> Optional[str]:
        cli = _find_whisper_cli()
        model = _find_whisper_model()
        if cli is None or model is None:
            logger.error("whisper.cpp binary or model missing under %s", WHISPER_DIR)
            return None
        threads = str(min(4, os.cpu_count() or 4))
        cmd = [
            str(cli),
            "-m", str(model),
            "-f", str(wav_path),
            "-l", "en",
            "-t", threads,
            "-nt",
            "--no-prints",
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30.0,
                creationflags=creationflags,
            )
        except Exception as exc:
            logger.error("whisper-cli failed: %s", exc)
            return None
        if proc.returncode != 0:
            logger.warning("whisper-cli exited %s: %s", proc.returncode, (proc.stderr or "")[:200])
            return None
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        return " ".join(lines).strip() or None
