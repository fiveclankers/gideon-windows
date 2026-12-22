"""Windows Fish Audio TTS player and non-repetitive ack clip player.

Streams Fish Audio WebSocket PCM (or HTTP WAV fallback) straight into a
WASAPI ``sounddevice.RawOutputStream`` without spawning ``pw-play`` or needing
``numpy``. Also manages pre-generated varied WAV acknowledgments under
``sounds/acks/<category>/``.
"""
from __future__ import annotations

import array
import asyncio
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import io
import logging
import math
import os
from pathlib import Path
import random
import re
import struct
import threading
import time
from typing import Any, Callable, Optional
import wave
import winsound

logger = logging.getLogger("gideon.win.tts")

ROOT = Path(__file__).resolve().parent
SOUNDS_DIR = ROOT / "sounds"
ACKS_DIR = SOUNDS_DIR / "acks"

FISH_TTS_URL = "https://api.fish.audio/v1/tts"
FISH_WS_URL = os.environ.get("GIDEON_FISH_WS_URL", "wss://api.fish.audio/v1/tts/live")
FISH_REF_ID = os.environ.get("FISH_REF_ID", "7e9fe06681074145b0227d3685b3b570")
FISH_MODEL = os.environ.get("FISH_MODEL", "s3-pro-free")
WARM_WS_TTL_S = 25.0
DEFAULT_TTS_GAIN = 0.8
MAX_TTS_GAIN = 1.5
_PLAYBACK_PREBUFFER_MS = 80
_PLAYBACK_BLOCK_MS = 20


def _resolve_tts_gain(raw: Optional[str] = None) -> float:
    """Parse GIDEON_TTS_GAIN as a finite float in [0.0, 1.5], falling back to 0.8."""
    if raw is None:
        raw = os.environ.get("GIDEON_TTS_GAIN", str(DEFAULT_TTS_GAIN))
    text = str(raw).strip()
    if not text:
        return DEFAULT_TTS_GAIN
    try:
        value = float(text)
    except (TypeError, ValueError):
        logger.warning("Invalid GIDEON_TTS_GAIN=%r; falling back to %.2f", raw, DEFAULT_TTS_GAIN)
        return DEFAULT_TTS_GAIN
    if not math.isfinite(value) or value < 0.0 or value > MAX_TTS_GAIN:
        logger.warning(
            "Out-of-range GIDEON_TTS_GAIN=%r (expected 0.0..%.2f); falling back to %.2f",
            raw,
            MAX_TTS_GAIN,
            DEFAULT_TTS_GAIN,
        )
        return DEFAULT_TTS_GAIN
    return value


def _pcm_bytes_for_ms(samplerate: int, channels: int, ms: int) -> int:
    """Return frame-aligned byte count for signed 16-bit PCM duration in milliseconds."""
    frame_bytes = max(2, int(channels) * 2)
    frames = max(1, (int(samplerate) * int(ms)) // 1000)
    return frames * frame_bytes


TTS_GAIN = _resolve_tts_gain()


def pcm16_rms(pcm: bytes) -> float:
    """Compute normalized RMS amplitude (0.0..1.0) for signed 16-bit LE PCM."""
    n = len(pcm) // 2
    if n <= 0:
        return 0.0
    arr = array.array("h")
    arr.frombytes(pcm[: n * 2])
    acc = sum(s * s for s in arr)
    return (acc / n) ** 0.5 / 32768.0


def audio_level_file_path() -> Path:
    """Return the binary audio-level feed path for the 60 FPS plasma HUD/Island."""
    env_path = os.environ.get("GIDEON_AUDIO_LEVEL_FILE", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
    return base / "gideon-win" / "audio_level.bin"


_AUDIO_K32: Any = None
_AUDIO_LEVEL_LOCK = threading.Lock()
_AUDIO_LEVEL_PATH: Optional[str] = None
_AUDIO_LEVEL_HANDLE: Optional[int] = None
_AUDIO_LEVEL_BUF = bytearray(16)
_AUDIO_LEVEL_CBUF = (ctypes.c_ubyte * 16).from_buffer(_AUDIO_LEVEL_BUF)
_AUDIO_LEVEL_WRITTEN = wintypes.DWORD(0)
_AUDIO_LEVEL_WRITTEN_PTR = ctypes.byref(_AUDIO_LEVEL_WRITTEN)
_GENERIC_READ_WRITE = 0x80000000 | 0x40000000
_FILE_SHARE_ALL = 0x01 | 0x02 | 0x04  # READ | WRITE | DELETE
_OPEN_ALWAYS = 4
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE = wintypes.HANDLE(-1).value


def _get_audio_k32() -> Any:
    global _AUDIO_K32
    if _AUDIO_K32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.SetFilePointerEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int64,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k32.SetFilePointerEx.restype = wintypes.BOOL
        k32.WriteFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        k32.WriteFile.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        _AUDIO_K32 = k32
    return _AUDIO_K32


def write_audio_level(level: float, *, path: Optional[Path] = None) -> None:
    """Write ``<dd`` (level 0..1, unix_ts) in-place to ``audio_level.bin`` (<0.02ms)."""
    global _AUDIO_LEVEL_PATH, _AUDIO_LEVEL_HANDLE
    target = Path(path) if path is not None else audio_level_file_path()
    target_str = str(target)
    clamped = max(0.0, min(1.0, float(level)))
    ts = time.time()

    with _AUDIO_LEVEL_LOCK:
        struct.pack_into("<dd", _AUDIO_LEVEL_BUF, 0, clamped, ts)
        if os.name != "nt":
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(target_str, os.O_RDWR | os.O_CREAT, 0o666)
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, _AUDIO_LEVEL_BUF)
                finally:
                    os.close(fd)
            except OSError:
                pass
            return

        k32 = _get_audio_k32()
        for attempt in range(2):
            handle = _AUDIO_LEVEL_HANDLE
            if handle is None or _AUDIO_LEVEL_PATH != target_str:
                if handle is not None:
                    try:
                        k32.CloseHandle(handle)
                    except Exception:
                        pass
                    _AUDIO_LEVEL_HANDLE = None
                    _AUDIO_LEVEL_PATH = None
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                except OSError:
                    return
                handle = k32.CreateFileW(
                    target_str,
                    _GENERIC_READ_WRITE,
                    _FILE_SHARE_ALL,
                    None,
                    _OPEN_ALWAYS,
                    _FILE_ATTRIBUTE_NORMAL,
                    None,
                )
                if not handle or handle == _INVALID_HANDLE:
                    return
                _AUDIO_LEVEL_HANDLE = handle
                _AUDIO_LEVEL_PATH = target_str

            if k32.SetFilePointerEx(handle, 0, None, 0) and k32.WriteFile(
                handle, _AUDIO_LEVEL_CBUF, 16, _AUDIO_LEVEL_WRITTEN_PTR, None
            ):
                return

            try:
                k32.CloseHandle(handle)
            except Exception:
                pass
            _AUDIO_LEVEL_HANDLE = None
            _AUDIO_LEVEL_PATH = None
            if attempt == 1:
                return


def apply_pcm16_gain(pcm: bytes, gain: float) -> bytes:
    """Apply linear gain to little-endian signed 16-bit PCM with smooth tanh soft-limiting."""
    if not pcm:
        return pcm
    even_len = len(pcm) & ~1
    if even_len == 0:
        return pcm
    arr = array.array("h")
    arr.frombytes(pcm[:even_len])
    for i, sample in enumerate(arr):
        x = sample * gain / 32768.0
        a = abs(x)
        if a > 0.80:
            a = 0.80 + 0.15 * math.tanh((a - 0.80) / 0.15)
        out = int(round(math.copysign(a, x) * 32768.0))
        if out > 32767:
            out = 32767
        elif out < -32768:
            out = -32768
        arr[i] = out
    return arr.tobytes()


_HUD_TAG_BEFORE_PUNCT_RE = re.compile(r"(?:\s*\[[A-Za-z][A-Za-z\s_-]{1,28}\](?!\())+(?=[.,!?;:])")
_HUD_STAGE_TAG_RE = re.compile(r"\[[A-Za-z][A-Za-z\s_-]{1,28}\](?!\()")


def clean_text_for_hud(text: str) -> str:
    """Strip Fish Audio inline stage/emotion tags and collapse whitespace for HUD display."""
    if not text:
        return ""
    cleaned = _HUD_TAG_BEFORE_PUNCT_RE.sub("", str(text))
    cleaned = _HUD_STAGE_TAG_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip()


def clean_text_for_tts(raw: str) -> Optional[str]:
    """Sanitize LLM output for Fish Audio neural TTS playback."""
    if not raw:
        return None
    text = re.sub(r"(?m)^\s*#{1,6}\s*(?:\d+[.:)\-]?\s*)?", "", raw)
    text = re.sub(r"(?m)^\s*[>→⇒]\s*", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://[^\s)]+?(?=[.,!?;:]?(?:\s|$))", "the linked website", text)
    text = re.sub(r"[A-Za-z]:\\(?:[^\\\s]+\\)+([^\s\\]+)", r"\1", text)
    text = re.sub(r"(?:~/|/)(?:[a-zA-Z0-9_.-]+/)+([a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*)/?(?=[.,!?;:]?(?:\s|$))", r"\1", text)
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"(?m)^\s*(?:\d{1,2}[.)]\s+|[-*•](?!\d)\s*)", "", text)
    text = text.replace("—", ", ").replace("–", ", ")
    text = " ".join(text.split()).strip()
    if not text or len(text) < 3 or re.match(r"^\d{1,2}[\.\)]?$", text):
        return None
    if not any(c.isalnum() for c in text):
        return None
    lower = text.lower()
    if lower.startswith(("let me check", "let me inspect", "let me search", "checking for", "running command")):
        return None
    return text


class AckPlayer:
    """Plays non-repeating pre-generated WAV acks and soft chimes via WASAPI."""

    def __init__(self, acks_dir: Path = ACKS_DIR, sounds_dir: Path = SOUNDS_DIR) -> None:
        self.acks_dir = acks_dir
        self.sounds_dir = sounds_dir
        self._last_pick: dict[str, Path] = {}
        self._bags: dict[str, list[Path]] = {}
        self._pick_lock = threading.Lock()
        self._gen_lock = threading.Lock()
        self._play_gen = 0
        self._is_playing = False
        self._active_stream: Optional[Any] = None

    @property
    def is_playing(self) -> bool:
        with self._gen_lock:
            return bool(self._is_playing or self._active_stream is not None)

    def _play_wav_path(
        self,
        path: Path,
        *,
        async_play: bool = True,
        on_finished: Optional[Callable[[], None]] = None,
    ) -> None:
        with self._gen_lock:
            self._play_gen += 1
            my_gen = self._play_gen
            self._is_playing = True
            old_stream = self._active_stream
        if old_stream is not None:
            try:
                old_stream.abort()
            except Exception:
                pass

        def _worker() -> None:
            try:
                import sounddevice as sd

                with wave.open(str(path), "rb") as wf:
                    sr = wf.getframerate() or 44100
                    ch = wf.getnchannels() or 1
                    pcm = wf.readframes(wf.getnframes())
                if not pcm:
                    return
                with self._gen_lock:
                    if my_gen != self._play_gen:
                        return
                out = sd.RawOutputStream(samplerate=sr, channels=ch, dtype="int16")
                with self._gen_lock:
                    if my_gen != self._play_gen:
                        out.close()
                        return
                    self._active_stream = out
                try:
                    out.start()
                    chunk_bytes = max(4096, sr * ch * 2 // 10)
                    for idx in range(0, len(pcm), chunk_bytes):
                        if my_gen != self._play_gen:
                            break
                        out.write(pcm[idx : idx + chunk_bytes])
                finally:
                    try:
                        out.stop()
                    except Exception:
                        pass
                    try:
                        out.close()
                    finally:
                        with self._gen_lock:
                            if self._active_stream is out:
                                self._active_stream = None
            except Exception as exc:
                logger.debug("sounddevice ack fallback (%s): %s", path.name, exc)
                if my_gen != self._play_gen:
                    return
                try:
                    winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_NODEFAULT)
                except Exception:
                    pass

        def _play() -> None:
            try:
                _worker()
            finally:
                with self._gen_lock:
                    if my_gen == self._play_gen:
                        self._is_playing = False
                if on_finished is not None:
                    on_finished()

        if async_play:
            threading.Thread(target=_play, name="gideon-ack-play", daemon=True).start()
        else:
            _play()

    def play_earcon(self, sound_name: str, *, async_play: bool = True) -> None:
        path = self.sounds_dir / sound_name
        if not path.is_file():
            return
        self._play_wav_path(path, async_play=async_play)

    def _list_clips(self, category: str) -> list[Path]:
        cat_dir = self.acks_dir / category
        if not cat_dir.is_dir():
            return []
        return sorted(p for p in cat_dir.glob("*.wav") if p.is_file() and p.stat().st_size > 1024)

    def has_clips(self, category: str) -> bool:
        return bool(self._list_clips(category))

    def pick_clip(self, category: str) -> Optional[Path]:
        clips = self._list_clips(category)
        if not clips:
            return None
        with self._pick_lock:
            valid = set(clips)
            bag = [c for c in self._bags.get(category, []) if c in valid]
            if not bag:
                bag = list(clips)
                random.shuffle(bag)
                last = self._last_pick.get(category)
                if len(bag) > 1 and last is not None and bag[-1] == last:
                    bag[-1], bag[0] = bag[0], bag[-1]
            chosen = bag.pop()
            self._bags[category] = bag
            self._last_pick[category] = chosen
            return chosen

    def play_ack(
        self,
        category: str,
        *,
        async_play: bool = True,
        on_finished: Optional[Callable[[], None]] = None,
    ) -> Optional[Path]:
        clip = self.pick_clip(category)
        if clip is None:
            if on_finished is not None:
                on_finished()
            return None
        self._play_wav_path(clip, async_play=async_play, on_finished=on_finished)
        return clip

    def stop(self) -> None:
        with self._gen_lock:
            self._play_gen += 1
            self._is_playing = False
            stream = self._active_stream
            self._active_stream = None
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                pass
        try:
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass


@dataclass
class _FishStream:
    text: str
    chunk_queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=48))
    task: Optional[asyncio.Task] = None
    fallback_wav: Optional[bytes] = None
    error: Optional[str] = None
    received_audio: bool = False
    created_ts: float = field(default_factory=time.monotonic)
    ws_reused: bool = False
    ttfa_s: Optional[float] = None
    speech_gen: Optional[int] = None


class _SpeechGen(int):
    """Integer generation token that also supports zero-arg ``current_gen()`` calls."""

    def __call__(self) -> int:
        return int(self)


class WinTTSPlayer:
    """Fish Audio neural speech player outputting straight to WASAPI via sounddevice."""

    def __init__(self, bus: Any, ack_player: Optional[AckPlayer] = None) -> None:
        self.bus = bus
        self.acks = ack_player or AckPlayer()
        self._is_speaking = False
        self._queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None
        self._current_synth_tasks: set[asyncio.Task] = set()
        self._http_client: Optional[Any] = None
        self._warm_ws: Optional[Any] = None
        self._warm_ws_ts: float = 0.0
        self._synth_slots = asyncio.Semaphore(2)
        self._closed = False
        self._cancel_playback = False
        self._state_lock = threading.Lock()
        self._stream_write_lock = threading.Lock()
        self._speech_gen: int = 0
        self._sentences_played: int = 0
        self._active_stream: Optional[Any] = None
        self._out_stream_sr: int = 0
        self._out_stream_ch: int = 0
        self.last_speech_finished_ts: float = 0.0

    @property
    def current_gen(self) -> int:
        with self._state_lock:
            return _SpeechGen(self._speech_gen)

    @property
    def sentences_played(self) -> int:
        with self._state_lock:
            return self._sentences_played

    def begin_speech_session(self) -> int:
        """Reset per-turn sentence playback counter and return the active speech generation."""
        with self._state_lock:
            self._sentences_played = 0
            self._cancel_playback = False
            return _SpeechGen(self._speech_gen)

    def is_busy(self) -> bool:
        """Return True while speaking, queued, synthesizing, or playing an ack clip."""
        return bool(
            self._is_speaking
            or not self._queue.empty()
            or self._current_synth_tasks
            or self.acks.is_playing
        )

    @staticmethod
    def _fish_ws_latency() -> str:
        return os.environ.get("GIDEON_FISH_WS_LATENCY", "low").strip() or "low"

    @staticmethod
    def _api_key() -> str:
        return os.environ.get("FISH_API_KEY", "").strip()

    def play_sound(self, sound_name: str) -> None:
        self.acks.play_earcon(sound_name, async_play=True)

    def play_ack(self, category: str, *, async_play: bool = True) -> Optional[Path]:
        return self.acks.play_ack(category, async_play=async_play)

    def start_worker(self) -> None:
        if self._closed:
            return
        if not self._worker_task or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._playback_loop())

    def queue_sentence(self, text: str, *, gen: Optional[int] = None) -> bool:
        if self._closed or not text or not str(text).strip():
            return False
        with self._state_lock:
            if gen is not None and gen != self._speech_gen:
                return False
            self._cancel_playback = False
            target_gen = self._speech_gen
        self.start_worker()
        if self._ws_enabled():
            stream = _FishStream(text=text, speech_gen=target_gen)
            task = asyncio.create_task(self._run_ws_stream(stream))
            stream.task = task
            self._current_synth_tasks.add(task)
            task.add_done_callback(lambda t: self._current_synth_tasks.discard(t))
            self._queue.put_nowait(stream)
        else:
            task = asyncio.create_task(self._queued_synthesis(text))
            self._current_synth_tasks.add(task)
            task.add_done_callback(lambda t: self._current_synth_tasks.discard(t))
            self._queue.put_nowait((text, task, target_gen))
        return True

    def speak(self, text: str) -> None:
        self.queue_sentence(text)

    async def wait_until_done(self, timeout_s: float = 60.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._queue.empty() and not self._is_speaking and not self._current_synth_tasks:
                return
            await asyncio.sleep(0.05)

    async def wait_until_done_detailed(self, timeout_s: float = 90.0) -> dict[str, Any]:
        with self._state_lock:
            start_gen = self._speech_gen
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            with self._state_lock:
                interrupted = self._cancel_playback or (self._speech_gen != start_gen)
                played = self._sentences_played
            if interrupted:
                return {
                    "ok": False,
                    "delivery": "interrupted",
                    "sentences_played": played,
                }
            if self._queue.empty() and not self._is_speaking and not self._current_synth_tasks:
                return {
                    "ok": True,
                    "delivery": "delivered",
                    "sentences_played": played,
                }
            if time.monotonic() >= deadline:
                return {
                    "ok": False,
                    "delivery": "timed_out",
                    "sentences_played": played,
                }
            await asyncio.sleep(0.02)

    def _ensure_output_stream(self, sd: Any, samplerate: int = 44100, channels: int = 1) -> Any:
        stream = self._active_stream
        if stream is not None:
            if self._out_stream_sr == samplerate and self._out_stream_ch == channels:
                return stream
            self._close_output_stream(abort=False)
        try:
            out_stream = sd.RawOutputStream(
                samplerate=samplerate,
                channels=channels,
                dtype="int16",
                blocksize=0,
                latency="high",
            )
        except TypeError:
            out_stream = sd.RawOutputStream(samplerate=samplerate, channels=channels, dtype="int16")
        out_stream.start()
        self._active_stream = out_stream
        self._out_stream_sr = samplerate
        self._out_stream_ch = channels
        return out_stream

    def _close_output_stream(self, *, abort: bool = False) -> None:
        stream = self._active_stream
        self._active_stream = None
        self._out_stream_sr = 0
        self._out_stream_ch = 0
        if stream is not None:
            try:
                if abort:
                    stream.abort()
                else:
                    stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def abort_active_speech(self) -> None:
        """Synchronously abort live Fish TTS playback without stopping an ack clip."""
        with self._state_lock:
            self._speech_gen += 1
            self._sentences_played = 0
            self._cancel_playback = True
        write_audio_level(0.0)
        stream = self._active_stream
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                pass
            if not self._is_speaking:
                self._close_output_stream(abort=True)

    async def interrupt(self, *, stop_acks: bool = True) -> None:
        was_speaking = self._is_speaking
        with self._state_lock:
            self._speech_gen += 1
            self._sentences_played = 0
            self._cancel_playback = True
        if stop_acks:
            self.acks.stop()
        self._close_output_stream(abort=True)
        for t in list(self._current_synth_tasks):
            t.cancel()
        if self._current_synth_tasks:
            await asyncio.gather(*list(self._current_synth_tasks), return_exceptions=True)
        self._current_synth_tasks.clear()
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if isinstance(item, _FishStream) and item.task and not item.task.done():
                item.task.cancel()
            elif isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], asyncio.Task) and not item[1].done():
                item[1].cancel()
            elif isinstance(item, asyncio.Task) and not item.done():
                item.cancel()
            self._queue.task_done()
        self._is_speaking = False
        write_audio_level(0.0)
        if was_speaking:
            self.last_speech_finished_ts = time.monotonic()
        self.bus.set_state("idle")

    async def close(self) -> None:
        self._closed = True
        await self.interrupt()
        if self._worker_task and self._worker_task is not asyncio.current_task():
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
        self._worker_task = None
        self._close_output_stream(abort=True)
        if self._warm_ws is not None:
            await self._close_ws_quiet(self._warm_ws)
            self._warm_ws = None
        if self._http_client is not None:
            try:
                await self._http_client.aclose()
            except Exception:
                pass
            self._http_client = None

    def _ws_enabled(self) -> bool:
        if not self._api_key():
            return False
        flag = os.environ.get("GIDEON_FISH_WS", "1").strip().lower()
        return flag not in {"0", "false", "no", "off"}

    def _get_http_client(self):
        import httpx
        if self._http_client is None or getattr(self._http_client, "is_closed", False):
            self._http_client = httpx.AsyncClient(timeout=20.0)
        return self._http_client

    async def synthesize(self, text: str) -> Optional[bytes]:
        api_key = self._api_key()
        if not api_key:
            logger.error("Fish TTS skipped: FISH_API_KEY is empty.")
            return None
        payload = {
            "text": text,
            "reference_id": FISH_REF_ID,
            "format": "wav",
            "sample_rate": 44100,
            "latency": "low",
            "prosody": {"speed": 1, "volume": 0, "normalize_loudness": False},
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "model": FISH_MODEL,
        }
        try:
            resp = await self._get_http_client().post(FISH_TTS_URL, headers=headers, json=payload)
            if resp.status_code == 200 and len(resp.content) > 500:
                return resp.content
            logger.error("Fish TTS failed (%s): %s", resp.status_code, resp.text[:150])
        except Exception as exc:
            logger.error("Fish TTS error: %s", exc)
        return None

    async def _queued_synthesis(self, text: str) -> Optional[bytes]:
        async with self._synth_slots:
            return await self.synthesize(text)

    @staticmethod
    def _ws_is_open(ws: Any) -> bool:
        return getattr(getattr(ws, "state", None), "name", "") == "OPEN"

    @staticmethod
    async def _close_ws_quiet(ws: Any) -> None:
        if ws is None:
            return
        try:
            await asyncio.wait_for(ws.close(), timeout=2.0)
        except Exception:
            pass

    def _take_warm_ws(self) -> Optional[Any]:
        ws = self._warm_ws
        self._warm_ws = None
        if ws is None:
            return None
        if (time.monotonic() - self._warm_ws_ts) > WARM_WS_TTL_S or not self._ws_is_open(ws):
            asyncio.create_task(self._close_ws_quiet(ws))
            return None
        return ws

    def _offer_warm_ws(self, ws: Any) -> None:
        if not self._ws_is_open(ws):
            asyncio.create_task(self._close_ws_quiet(ws))
            return
        old = self._warm_ws
        self._warm_ws = ws
        self._warm_ws_ts = time.monotonic()
        if old is not None and old is not ws:
            asyncio.create_task(self._close_ws_quiet(old))

    async def prewarm_ws(self) -> None:
        api_key = self._api_key()
        if not api_key or not self._ws_enabled() or self._warm_ws is not None:
            return
        cm = None
        try:
            import websockets
            cm = websockets.connect(
                FISH_WS_URL,
                additional_headers={"Authorization": f"Bearer {api_key}", "model": FISH_MODEL},
                open_timeout=8,
                close_timeout=2,
            )
            ws = await cm.__aenter__()
            if self._ws_is_open(ws):
                self._offer_warm_ws(ws)
                cm = None
        except Exception:
            pass
        finally:
            if cm is not None:
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:
                    pass

    async def _ws_session(self, ws: Any, stream: _FishStream, msgpack: Any, *, t_start: float) -> tuple[bool, bool]:
        start_req = {
            "text": "",
            "reference_id": FISH_REF_ID,
            "format": "pcm",
            "sample_rate": 44100,
            "latency": self._fish_ws_latency(),
            "temperature": 0.7,
            "top_p": 0.7,
            "chunk_length": 100,
            "normalize": True,
            "condition_on_previous_chunks": True,
            "prosody": {"speed": 1, "volume": 0, "normalize_loudness": False},
        }
        await ws.send(msgpack.packb({"event": "start", "request": start_req}, use_bin_type=True))
        await ws.send(msgpack.packb({"event": "text", "text": f"{stream.text} "}, use_bin_type=True))
        await ws.send(msgpack.packb({"event": "flush"}, use_bin_type=True))
        await ws.send(msgpack.packb({"event": "stop"}, use_bin_type=True))

        received_audio = False
        finished = False
        odd_byte = b""
        async for raw_msg in ws:
            if not isinstance(raw_msg, (bytes, bytearray)):
                continue
            msg = msgpack.unpackb(raw_msg, raw=False)
            if not isinstance(msg, dict):
                continue
            event = msg.get("event")
            if event == "audio":
                chunk = msg.get("audio")
                if not isinstance(chunk, (bytes, bytearray)) or not chunk:
                    continue
                combined = odd_byte + bytes(chunk)
                if len(combined) & 1:
                    odd_byte = combined[-1:]
                    combined = combined[:-1]
                else:
                    odd_byte = b""
                if combined:
                    if not received_audio:
                        stream.ttfa_s = time.monotonic() - t_start
                        logger.info(
                            "Fish WS audio ready: tts_ttfa_s=%.3f ws_reused=%s chars=%d",
                            stream.ttfa_s,
                            stream.ws_reused,
                            len(stream.text),
                        )
                    received_audio = True
                    stream.received_audio = True
                    await stream.chunk_queue.put(combined)
            elif event == "finish":
                reason = msg.get("reason")
                if reason in (None, "", "stop"):
                    finished = True
                else:
                    logger.warning("Fish WS finished with non-reusable reason=%r", reason)
                    finished = False
                    if not received_audio and not stream.error:
                        stream.error = f"finish:{reason}"
                break
            elif event == "error":
                stream.error = str(msg.get("message") or msg.get("error") or msg)
                break
        return finished, received_audio

    async def _run_ws_stream(self, stream: _FishStream) -> None:
        api_key = self._api_key()
        was_cancelled = False
        finished = False
        ws = None
        cm = None
        reused = False
        t_start = time.monotonic()
        try:
            import msgpack
            import websockets
            headers = {"Authorization": f"Bearer {api_key}", "model": FISH_MODEL}
            ws = self._take_warm_ws()
            if ws is not None:
                reused = True
            else:
                cm = websockets.connect(FISH_WS_URL, additional_headers=headers, open_timeout=8, close_timeout=2)
                ws = await cm.__aenter__()
            stream.ws_reused = reused
            try:
                finished, _ = await self._ws_session(ws, stream, msgpack, t_start=t_start)
            except asyncio.CancelledError:
                raise
            except Exception:
                if not reused or stream.received_audio:
                    raise
                await self._close_ws_quiet(ws)
                ws = None
                cm = websockets.connect(FISH_WS_URL, additional_headers=headers, open_timeout=8, close_timeout=2)
                ws = await cm.__aenter__()
                reused = False
                stream.ws_reused = False
                finished, _ = await self._ws_session(ws, stream, msgpack, t_start=t_start)
        except asyncio.CancelledError:
            was_cancelled = True
            raise
        except Exception as exc:
            stream.error = str(exc)
            logger.warning("Fish WS failed (%s); falling back to HTTP.", exc)
        finally:
            if not was_cancelled and finished and stream.error is None and ws is not None and self._ws_is_open(ws):
                self._offer_warm_ws(ws)
                cm = None
                ws = None
            if cm is not None:
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:
                    pass
            elif ws is not None:
                await self._close_ws_quiet(ws)
            if not was_cancelled and not stream.received_audio:
                stream.fallback_wav = await self.synthesize(stream.text)
            if was_cancelled:
                while not stream.chunk_queue.empty():
                    stream.chunk_queue.get_nowait()
            await stream.chunk_queue.put(None)

    def _bus_set_speaking(self, hud_line: str = "") -> None:
        if hud_line:
            try:
                self.bus.set_state("speaking", reply=hud_line)
                return
            except TypeError:
                pass
        self.bus.set_state("speaking")

    async def _playback_loop(self) -> None:
        try:
            while not self._closed:
                item = await self._queue.get()
                try:
                    if isinstance(item, _FishStream):
                        await self._play_ws_stream(item)
                    elif isinstance(item, tuple) and len(item) == 3:
                        sentence_text, task, target_gen = item
                        wav_bytes = await task
                        if wav_bytes:
                            await self._play_wav_bytes(
                                wav_bytes,
                                text=sentence_text,
                                speech_gen=target_gen,
                            )
                    elif isinstance(item, tuple) and len(item) == 2:
                        sentence_text, task = item
                        wav_bytes = await task
                        if wav_bytes:
                            await self._play_wav_bytes(wav_bytes, text=sentence_text)
                    elif isinstance(item, asyncio.Task):
                        wav_bytes = await item
                        if wav_bytes:
                            await self._play_wav_bytes(wav_bytes)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.error("TTS playback error: %s", exc)
                    self._close_output_stream(abort=True)
                finally:
                    self._queue.task_done()
                    if self._queue.empty() or self._cancel_playback:
                        self._close_output_stream(abort=self._cancel_playback)
                        self._is_speaking = False
                        write_audio_level(0.0)
                        self.bus.set_state("idle")
        finally:
            self._close_output_stream(abort=True)
            self._is_speaking = False
            write_audio_level(0.0)

    async def _play_ws_stream(self, stream: _FishStream) -> None:
        first_chunk = await stream.chunk_queue.get()
        if first_chunk is None:
            if stream.fallback_wav:
                await self._play_wav_bytes(
                    stream.fallback_wav,
                    text=stream.text,
                    speech_gen=stream.speech_gen,
                )
            return

        with self._state_lock:
            if self._cancel_playback or (
                stream.speech_gen is not None and stream.speech_gen != self._speech_gen
            ):
                return
            play_gen = self._speech_gen

        import sounddevice as sd

        samplerate = 44100
        channels = 1
        prebuffer_bytes = _pcm_bytes_for_ms(samplerate, channels, _PLAYBACK_PREBUFFER_MS)
        block_bytes = _pcm_bytes_for_ms(samplerate, channels, _PLAYBACK_BLOCK_MS)

        self.acks.stop()
        self._is_speaking = True
        self._bus_set_speaking(clean_text_for_hud(stream.text))
        loop = asyncio.get_running_loop()
        pending = bytearray(first_chunk)
        eos = False
        underflows = 0

        def _is_cancelled() -> bool:
            with self._state_lock:
                return self._cancel_playback or play_gen != self._speech_gen

        def _write_blocks(blocks: list[bytes]) -> int:
            local_underflows = 0
            with self._stream_write_lock:
                for block in blocks:
                    if _is_cancelled():
                        return local_underflows
                    processed = apply_pcm16_gain(block, TTS_GAIN)
                    write_audio_level(min(1.0, pcm16_rms(processed) / 0.12))
                    if out_stream.write(processed):
                        local_underflows += 1
            return local_underflows

        def _drain_blocks(*, flush_all: bool) -> list[bytes]:
            blocks: list[bytes] = []
            while len(pending) >= block_bytes:
                blocks.append(bytes(pending[:block_bytes]))
                del pending[:block_bytes]
            if flush_all and pending:
                even_len = len(pending) & ~1
                if even_len > 0:
                    blocks.append(bytes(pending[:even_len]))
                pending.clear()
            return blocks

        out_stream = None
        completed_normally = False
        try:
            # Prebuffer 80ms (or until EOS) before the first output write.
            while len(pending) < prebuffer_bytes and not eos:
                if _is_cancelled():
                    return
                chunk = await stream.chunk_queue.get()
                if chunk is None:
                    eos = True
                    break
                if chunk:
                    pending.extend(chunk)

            if _is_cancelled():
                return

            out_stream = self._ensure_output_stream(sd, samplerate=samplerate, channels=channels)

            if eos:
                tail_blocks = _drain_blocks(flush_all=True)
                if tail_blocks:
                    underflows += await loop.run_in_executor(None, _write_blocks, tail_blocks)
                completed_normally = not _is_cancelled()
            else:
                init_blocks = _drain_blocks(flush_all=False)
                if init_blocks:
                    underflows += await loop.run_in_executor(None, _write_blocks, init_blocks)
                while True:
                    chunk = await stream.chunk_queue.get()
                    if chunk is None:
                        tail_blocks = _drain_blocks(flush_all=True)
                        if tail_blocks and not _is_cancelled():
                            underflows += await loop.run_in_executor(None, _write_blocks, tail_blocks)
                        completed_normally = not _is_cancelled()
                        break
                    if _is_cancelled():
                        break
                    if chunk:
                        pending.extend(chunk)
                        ready_blocks = _drain_blocks(flush_all=False)
                        if ready_blocks:
                            underflows += await loop.run_in_executor(None, _write_blocks, ready_blocks)

            if underflows > 0:
                logger.warning(
                    "Fish WS playback reported %d PortAudio underflow(s) (chars=%d)",
                    underflows,
                    len(stream.text),
                )

            if completed_normally:
                with self._state_lock:
                    if not self._cancel_playback and play_gen == self._speech_gen:
                        self._sentences_played += 1
        except Exception:
            self._close_output_stream(abort=True)
            raise
        finally:
            write_audio_level(0.0)
            self.last_speech_finished_ts = time.monotonic()
            self._is_speaking = False
            if self._worker_task is None or self._worker_task.done():
                self._close_output_stream(abort=self._cancel_playback)
                if self._queue.empty():
                    self.bus.set_state("idle")

    async def _play_wav_bytes(
        self,
        wav_bytes: bytes,
        *,
        text: str = "",
        speech_gen: Optional[int] = None,
    ) -> None:
        with self._state_lock:
            if self._cancel_playback or (
                speech_gen is not None and speech_gen != self._speech_gen
            ):
                return
            play_gen = self._speech_gen

        import sounddevice as sd

        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            sampwidth = wf.getsampwidth()
            if sampwidth != 2:
                logger.warning("Skipping WAV playback: unsupported sample width %s (expected 2)", sampwidth)
                return
            sr = wf.getframerate() or 44100
            ch = wf.getnchannels() or 1
            pcm = wf.readframes(wf.getnframes())
        frame_bytes = max(2, ch * 2)
        aligned_len = (len(pcm) // frame_bytes) * frame_bytes
        if aligned_len <= 0:
            return
        pcm = apply_pcm16_gain(pcm[:aligned_len], TTS_GAIN)

        self.acks.stop()
        self._is_speaking = True
        self._bus_set_speaking(clean_text_for_hud(text))
        loop = asyncio.get_running_loop()
        out_stream = self._ensure_output_stream(sd, samplerate=sr, channels=ch)
        block_size = _pcm_bytes_for_ms(sr, ch, _PLAYBACK_BLOCK_MS)

        def _play_sync() -> tuple[bool, int]:
            local_underflows = 0
            with self._stream_write_lock:
                for idx in range(0, len(pcm), block_size):
                    with self._state_lock:
                        if self._cancel_playback or play_gen != self._speech_gen:
                            return False, local_underflows
                    chunk = pcm[idx : idx + block_size]
                    write_audio_level(min(1.0, pcm16_rms(chunk) / 0.12))
                    if out_stream.write(chunk):
                        local_underflows += 1
            with self._state_lock:
                return (not self._cancel_playback and play_gen == self._speech_gen), local_underflows

        try:
            finished, underflows = await loop.run_in_executor(None, _play_sync)
            if underflows > 0:
                logger.warning(
                    "Fish WAV playback reported %d PortAudio underflow(s) (chars=%d)",
                    underflows,
                    len(text),
                )
            if finished and len(pcm) > 0:
                with self._state_lock:
                    if not self._cancel_playback and play_gen == self._speech_gen:
                        self._sentences_played += 1
        except Exception:
            self._close_output_stream(abort=True)
            raise
        finally:
            write_audio_level(0.0)
            self.last_speech_finished_ts = time.monotonic()
            self._is_speaking = False
            if self._worker_task is None or self._worker_task.done():
                self._close_output_stream(abort=self._cancel_playback)
                if self._queue.empty():
                    self.bus.set_state("idle")


WinFishTTS = WinTTSPlayer
