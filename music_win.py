#!/usr/bin/env python3
"""Windows music controller for the tagged lossless library + YouTube Music.

`C:\\Users\\cat\\Music\\.music-meta\\tracks.json` is treated as authoritative and
read-only; Linux paths like ``/home/cat/Music/...`` are transparently mapped to
the local Windows ``Music`` folder at read time without mutating the index.
Playback is delegated to one detached headless ``mpv`` daemon controlled over
Windows Named Pipe JSON IPC (``\\\\.\\pipe\\gideon-mpv``).
"""
from __future__ import annotations

import argparse
from collections import Counter
import ctypes
from ctypes import wintypes
import difflib
import json
import os
from pathlib import Path
import random
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
from typing import Any
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent
MUSIC_DIR = Path(os.environ.get("GIDEON_MUSIC_DIR", str(Path.home() / "Music"))).expanduser()
INDEX_PATH = MUSIC_DIR / ".music-meta" / "tracks.json"
PLAYLISTS_DIR = MUSIC_DIR / ".music-meta" / "playlists"
RUNTIME_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "gideon-win" / "music"
MPV_PIPE_NAME = r"\\.\pipe\gideon-mpv"
QUEUE_FILE = RUNTIME_DIR / "music-queue.m3u"
MPV_LOG = RUNTIME_DIR / "music-mpv.log"
MPV_PID_FILE = RUNTIME_DIR / "music-mpv.pid"
MPV_SMTC_SCRIPT = ROOT / "scripts" / "mpv_smtc_metadata.lua"
_ONLINE_CACHE_DIR = RUNTIME_DIR / "online-cache"
_PLAYBACK_GEN_PATH = RUNTIME_DIR / "music-mpv.gen"
DEFAULT_LIMIT = 50
DEFAULT_SHUFFLE_LIMIT = 75
MPV_VOLUME = int(os.environ.get("GIDEON_MPV_VOLUME", "100"))
_DEFAULT_RESCAN_TTL_S = 60.0
_ONLINE_FALLBACK_MAX_DURATION_S = 900.0
_ONLINE_FALLBACK_MAX_BYTES = 45 * 1024 * 1024
_ONLINE_STREAM_CLIENT_PROFILES: tuple[list[str] | None, ...] = (
    ["android"],
    ["ios", "tv"],
    None,
)

GENRE_LABELS = {
    "rock": "Rock",
    "alternative": "Alternative",
    "pop": "Pop",
    "hip-hop": "Hip-Hop",
    "rnb-soul": "R&B/Soul",
    "electronic": "Electronic",
    "jazz": "Jazz",
    "funk-disco": "Funk/Disco",
    "folk-acoustic": "Folk/Acoustic",
    "blues": "Blues",
    "metal": "Metal",
    "soundtrack": "Soundtrack",
    "world": "World",
    "ambient-chill": "Ambient/Chill",
}
GENRE_ALIASES = {label.casefold(): slug for slug, label in GENRE_LABELS.items()}

MOODS = [
    "chill",
    "focus",
    "energetic",
    "uplifting",
    "late-night",
    "nostalgic",
    "romantic",
    "melancholy",
]

_AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".opus", ".ogg", ".wav"}


class MusicError(Exception):
    """A user-facing error, with the process exit code to use."""

    def __init__(self, message: str, code: int = 1, *, reason: str = ""):
        super().__init__(message)
        self.message = message
        self.code = code
        self.reason = reason


def is_catalog_miss_error(exc: Exception) -> bool:
    """Return True only when *exc* is a MusicError caused by a local catalog miss."""
    return isinstance(exc, MusicError) and exc.reason == "catalog_miss"


def _safe_print(text: str = "", *, file=None) -> None:
    stream = sys.stdout if file is None else file
    try:
        print(text, file=stream)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "utf-8"
        safe = str(text).encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, file=stream)


class MusicArgumentParser(argparse.ArgumentParser):
    """argparse that emits a JSON error when --json was requested."""

    def __init__(self, *args, _json_parent=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._json_requested = False
        self._json_parent = _json_parent

    def parse_known_args(self, args=None, namespace=None):
        raw_args = sys.argv[1:] if args is None else [str(a) for a in args]
        self._json_requested = bool(getattr(namespace, "json", False)) or ("--json" in raw_args)
        return super().parse_known_args(args, namespace)

    def _print_message(self, message, file=None):
        if not message:
            return
        stream = sys.stderr if file is None else file
        try:
            stream.write(message)
        except UnicodeEncodeError:
            enc = getattr(stream, "encoding", None) or "utf-8"
            stream.write(message.encode(enc, errors="replace").decode(enc, errors="replace"))

    def error(self, message: str) -> None:
        parent_json = bool(getattr(self._json_parent, "_json_requested", False))
        if self._json_requested or parent_json or "--json" in sys.argv[1:]:
            as_json({"ok": False, "error": message})
            raise SystemExit(1)
        super().error(message)


def as_json(value) -> None:
    # ASCII JSON preserves the full metadata through Windows legacy code pages.
    print(json.dumps(value, separators=(",", ":"), default=str), flush=True)


def number(value):
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return value
    return int(f) if f.is_integer() else round(f, 2)


def format_time(seconds) -> str:
    if seconds is None:
        return "--:--"
    total = max(0, int(round(float(seconds))))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def resolve_track_path(raw_path: str | None) -> str:
    """Translate Linux Music paths (``/home/cat/Music/...``) to Windows paths."""
    if not raw_path:
        return ""
    text = str(raw_path).strip()
    if text.startswith(("http://", "https://")):
        return text
    if text.startswith("file://"):
        from urllib.parse import unquote, urlparse
        text = unquote(urlparse(text).path)

    normalized_fwd = text.replace("\\", "/")
    m = re.match(r"^/home/[^/]+/Music/(.*)$", normalized_fwd, re.IGNORECASE)
    if m:
        rel = m.group(1).lstrip("/")
        candidate = MUSIC_DIR / Path(rel)
        return os.path.normpath(str(candidate))
    if normalized_fwd.lower().startswith("/music/"):
        rel = normalized_fwd[len("/music/"):].lstrip("/")
        return os.path.normpath(str(MUSIC_DIR / Path(rel)))
    return os.path.normpath(text)


def path_key(path: str | None) -> str:
    resolved = resolve_track_path(path)
    if not resolved:
        return ""
    if resolved.startswith(("http://", "https://")):
        return resolved
    return os.path.normcase(os.path.normpath(resolved))


def _build_disk_track(p: Path) -> dict:
    artist = p.parent.parent.name if p.parent.parent != MUSIC_DIR else p.parent.name
    if artist in ("Lossless", MUSIC_DIR.name):
        artist = ""
    title = re.sub(r"^\d+\s+", "", p.stem).strip() or p.stem
    album = p.parent.name if p.parent != MUSIC_DIR else ""
    raw_genres: list[str] = []
    length_sec = None

    try:
        import mutagen

        mf = mutagen.File(str(p), easy=True)
        if mf is not None:
            tags = getattr(mf, "tags", None) or mf
            if hasattr(tags, "get"):
                def _first(key: str) -> str:
                    val = tags.get(key)
                    if isinstance(val, (list, tuple)) and val:
                        return str(val[0]).strip()
                    return str(val).strip() if val else ""

                t_artist = _first("artist") or _first("albumartist")
                t_title = _first("title")
                t_album = _first("album")
                t_genre = _first("genre")
                if t_artist:
                    artist = t_artist
                if t_title:
                    title = t_title
                if t_album:
                    album = t_album
                if t_genre:
                    raw_genres = [t_genre]
            info = getattr(mf, "info", None)
            if info is not None and getattr(info, "length", None):
                length_sec = round(float(info.length), 2)
    except Exception:
        pass

    return {
        "id": None,
        "artist": artist,
        "title": title,
        "album": album,
        "canonical_genre": None,
        "moods": [],
        "raw_genres": raw_genres,
        "path": os.path.normpath(str(p)),
        "length_sec": length_sec,
        "source": "disk-scan",
    }


_LIB_CACHE_LOCK = threading.Lock()
_FALLBACK_SCAN_CACHE: dict[str, Any] = {
    "key": None,
    "checked_at": 0.0,
    "dir_sig": None,
    "tracks": None,
}


def _rescan_ttl_s() -> float:
    raw = os.environ.get("GIDEON_MUSIC_RESCAN_TTL_S", "").strip()
    if not raw:
        return _DEFAULT_RESCAN_TTL_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return _DEFAULT_RESCAN_TTL_S


def _iter_audio_files_fast(root: Path) -> list[Path]:
    found: list[Path] = []
    stack = [str(root)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name = entry.name
                    if name == ".music-meta":
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            _, ext = os.path.splitext(name)
                            if ext.casefold() in _AUDIO_EXTS:
                                found.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    found.sort()
    return found


def _scan_music_dir_fallback(
    exclude_keys: set[str] | None = None,
    *,
    force_refresh: bool = False,
) -> list[dict]:
    if not MUSIC_DIR.is_dir():
        return []
    seen = exclude_keys or set()
    cache_key = (str(MUSIC_DIR), frozenset(seen))
    now = time.monotonic()
    ttl = _rescan_ttl_s()
    with _LIB_CACHE_LOCK:
        if (
            not force_refresh
            and _FALLBACK_SCAN_CACHE["key"] == cache_key
            and _FALLBACK_SCAN_CACHE["tracks"] is not None
            and (now - _FALLBACK_SCAN_CACHE["checked_at"]) < ttl
        ):
            return list(_FALLBACK_SCAN_CACHE["tracks"])

    tracks: list[dict] = []
    for p in _iter_audio_files_fast(MUSIC_DIR):
        if seen and path_key(str(p)) in seen:
            continue
        tracks.append(_build_disk_track(p))

    with _LIB_CACHE_LOCK:
        _FALLBACK_SCAN_CACHE["key"] = cache_key
        _FALLBACK_SCAN_CACHE["checked_at"] = time.monotonic()
        _FALLBACK_SCAN_CACHE["tracks"] = tracks
    return list(tracks)


_LIB_CACHE: dict[str, Any] = {
    "idx_sig": None,
    "dir_sig": None,
    "dir_checked_at": 0.0,
    "data": None,
    "tracks": None,
    "find_rows": None,
    "find_index": None,
}


def _dir_tree_signature(root: Path) -> tuple:
    if not root.is_dir():
        return (str(root), False, ())
    dirs: list[tuple[str, int]] = []
    stack = [str(root)]
    while stack:
        cur = stack.pop()
        try:
            st = os.stat(cur)
            dirs.append((cur, st.st_mtime_ns))
            with os.scandir(cur) as it:
                for entry in it:
                    if entry.name == ".music-meta":
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        except OSError:
            continue
    dirs.sort()
    return (str(root), True, tuple(dirs))


def _index_signature() -> tuple:
    try:
        st = INDEX_PATH.stat()
        if stat.S_ISREG(st.st_mode):
            return (str(INDEX_PATH), str(MUSIC_DIR), True, st.st_mtime_ns, st.st_size)
    except OSError:
        pass
    return (str(INDEX_PATH), str(MUSIC_DIR), False, 0, 0)


def _library_signature() -> tuple:
    return (_index_signature(), _dir_tree_signature(MUSIC_DIR))


def _token_trigrams(text: str) -> set[str]:
    grams: set[str] = set()
    if len(text) >= 3:
        for i in range(len(text) - 2):
            grams.add(text[i : i + 3])
    return grams


def _build_find_rows(tracks: list[dict]) -> list[tuple]:
    rows: list[tuple] = []
    for track in tracks:
        artist = track.get("artist") or ""
        title = track.get("title") or ""
        album = track.get("album") or ""
        raw_genres = " ".join(str(g) for g in (track.get("raw_genres") or []))
        fields = tuple(
            fld
            for fld in (
                _norm_find_text(f"{artist} {title}"),
                _norm_find_text(f"{title} {artist}"),
                _norm_find_text(title),
                _norm_find_text(artist),
                _norm_find_text(album),
                _norm_find_text(f"{title} {artist} {album}"),
            )
            if fld
        )
        c_tokens = _norm_find_text(f"{artist} {title} {album} {raw_genres}").split()
        rows.append((track, fields, c_tokens))
    return rows


def _build_find_index(rows: list[tuple]) -> dict[str, Any]:
    token_index: dict[str, set[int]] = {}
    trigram_index: dict[str, set[int]] = {}
    c_token_sets: list[frozenset[str]] = []
    field_sets: list[frozenset[str]] = []

    for idx, (_, fields, c_tokens) in enumerate(rows):
        tset = frozenset(c_tokens)
        c_token_sets.append(tset)
        field_sets.append(frozenset(fields))

        all_toks = set(c_tokens)
        for fld in fields:
            all_toks.update(fld.split())
        for tok in all_toks:
            bucket = token_index.get(tok)
            if bucket is None:
                token_index[tok] = {idx}
            else:
                bucket.add(idx)
            for tri in _token_trigrams(tok):
                tbucket = trigram_index.get(tri)
                if tbucket is None:
                    trigram_index[tri] = {idx}
                else:
                    tbucket.add(idx)

    return {
        "token_index": token_index,
        "trigram_index": trigram_index,
        "vocab_tokens": tuple(sorted(token_index.keys())),
        "c_token_sets": c_token_sets,
        "field_sets": field_sets,
    }


def load_library(*, force_refresh: bool = False) -> tuple[dict, list[dict]]:
    idx_sig = _index_signature()
    now = time.monotonic()
    ttl = _rescan_ttl_s()

    with _LIB_CACHE_LOCK:
        if (
            not force_refresh
            and _LIB_CACHE["idx_sig"] == idx_sig
            and _LIB_CACHE["tracks"] is not None
        ):
            if (now - _LIB_CACHE["dir_checked_at"]) < ttl:
                return _LIB_CACHE["data"], list(_LIB_CACHE["tracks"])

    dir_sig = _dir_tree_signature(MUSIC_DIR)
    if not force_refresh:
        with _LIB_CACHE_LOCK:
            if (
                _LIB_CACHE["idx_sig"] == idx_sig
                and _LIB_CACHE["dir_sig"] == dir_sig
                and _LIB_CACHE["tracks"] is not None
            ):
                _LIB_CACHE["dir_checked_at"] = time.monotonic()
                return _LIB_CACHE["data"], list(_LIB_CACHE["tracks"])

    if INDEX_PATH.is_file():
        try:
            data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MusicError(f"Could not read index {INDEX_PATH}: {exc}", reason="library_error")
        if not isinstance(data, dict) or not isinstance(data.get("tracks"), list):
            raise MusicError(f"Malformed index: {INDEX_PATH}", reason="library_error")
        tracks: list[dict] = []
        existing_keys: set[str] = set()
        for item in data["tracks"]:
            if not isinstance(item, dict) or not item.get("path"):
                continue
            copy = dict(item)
            copy["path"] = resolve_track_path(item["path"])
            tracks.append(copy)
            k = path_key(copy["path"])
            if k:
                existing_keys.add(k)
        tracks.extend(_scan_music_dir_fallback(exclude_keys=existing_keys, force_refresh=force_refresh))
    else:
        scanned = _scan_music_dir_fallback(force_refresh=force_refresh)
        if not scanned:
            raise MusicError(f"Index not found ({INDEX_PATH}) and no audio files in {MUSIC_DIR}", reason="library_error")
        data, tracks = {"genres": [], "moods": MOODS, "tracks": scanned}, scanned

    find_rows = _build_find_rows(tracks)
    find_index = _build_find_index(find_rows)
    with _LIB_CACHE_LOCK:
        _LIB_CACHE["idx_sig"] = idx_sig
        _LIB_CACHE["dir_sig"] = dir_sig
        _LIB_CACHE["dir_checked_at"] = time.monotonic()
        _LIB_CACHE["data"] = data
        _LIB_CACHE["tracks"] = tracks
        _LIB_CACHE["find_rows"] = find_rows
        _LIB_CACHE["find_index"] = find_index
    return data, list(tracks)


def path_map(tracks: list[dict]) -> dict[str, dict]:
    return {path_key(t["path"]): t for t in tracks if t.get("path")}


def track_summary(track: dict) -> dict:
    genre = track.get("canonical_genre")
    return {
        "id": track.get("id"),
        "artist": track.get("artist") or "",
        "title": track.get("title") or Path(track.get("path", "")).stem,
        "album": track.get("album") or "",
        "genre": genre,
        "genre_label": GENRE_LABELS.get(genre, genre),
        "moods": list(track.get("moods") or []),
        "path": track.get("path"),
        "duration": number(track.get("length_sec")),
    }


def resolve_mood(value: str) -> str:
    key = value.strip().casefold().replace("_", "-").replace(" ", "-")
    if key in MOODS:
        return key
    raise MusicError(f"Unknown mood {value!r}. Valid moods: {', '.join(MOODS)}", code=2, reason="catalog_miss")


def resolve_genre(value: str) -> str:
    raw = value.strip()
    if raw.casefold() in GENRE_ALIASES:
        return GENRE_ALIASES[raw.casefold()]
    key = raw.casefold().replace("_", "-").replace(" ", "-")
    if key in GENRE_LABELS:
        return key
    valid = ", ".join(f"{slug} ({label})" for slug, label in GENRE_LABELS.items())
    raise MusicError(f"Unknown genre {value!r}. Valid genres: {valid}", code=2, reason="catalog_miss")


def _listify(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _matches(text: str | None, query: str) -> bool:
    return bool(text) and query.casefold() in str(text).casefold()


def track_matches(
    track: dict,
    moods: list[str],
    genres: list[str],
    artists: list[str],
    albums: list[str],
    searches: list[str],
) -> bool:
    track_moods = set(track.get("moods") or [])
    if moods and not track_moods.intersection(moods):
        return False
    if genres and track.get("canonical_genre") not in genres:
        return False
    if artists and not any(_matches(track.get("artist"), q) for q in artists):
        return False
    if albums and not any(_matches(track.get("album"), q) for q in albums):
        return False
    if searches:
        haystacks = (track.get("title"), track.get("artist"), track.get("album"))
        if not any(_matches(haystack, query) for query in searches for haystack in haystacks):
            return False
    return True


# ---------------------------------------------------------------------------
# Windows Named Pipe JSON IPC for mpv
# ---------------------------------------------------------------------------

_UNSET = object()

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
_ERROR_PIPE_BUSY = 231
_ERROR_BROKEN_PIPE = 109
_ERROR_ACCESS_DENIED = 5

_kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
]
_kernel32.CreateFileW.restype = wintypes.HANDLE
_kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
_kernel32.WaitNamedPipeW.restype = wintypes.BOOL
_kernel32.WriteFile.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
]
_kernel32.WriteFile.restype = wintypes.BOOL
_kernel32.ReadFile.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
]
_kernel32.ReadFile.restype = wintypes.BOOL
_kernel32.PeekNamedPipe.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
]
_kernel32.PeekNamedPipe.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


class MPVClient:
    """Synchronous Win32 Named Pipe client for mpv's ``--input-ipc-server``."""

    def __init__(self, pipe_name: str = MPV_PIPE_NAME, timeout: float = 1.0):
        self.pipe_name = pipe_name
        self.timeout = timeout
        self.handle = None
        self.buf = b""
        self.request_id = 0
        self.last_error = 0

    def connect(self) -> bool:
        if self.handle is not None:
            return True
        self.last_error = 0
        deadline = time.monotonic() + min(self.timeout, 0.5)
        while True:
            h = _kernel32.CreateFileW(
                self.pipe_name,
                _GENERIC_READ | _GENERIC_WRITE,
                0,
                None,
                _OPEN_EXISTING,
                0,
                None,
            )
            if h != _INVALID_HANDLE_VALUE:
                self.handle = h
                self.buf = b""
                self.last_error = 0
                return True
            err = ctypes.get_last_error()
            self.last_error = err
            if err == _ERROR_PIPE_BUSY and time.monotonic() < deadline:
                _kernel32.WaitNamedPipeW(self.pipe_name, 100)
                continue
            return False

    def close(self) -> None:
        if self.handle is not None:
            try:
                _kernel32.CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None
        self.buf = b""

    def _read_chunk(self, remaining_s: float) -> bytes:
        deadline = time.monotonic() + max(0.02, remaining_s)
        avail = wintypes.DWORD(0)
        while True:
            if self.handle is None:
                raise MusicError("mpv is not running", reason="playback_error")
            ok = _kernel32.PeekNamedPipe(self.handle, None, 0, None, ctypes.byref(avail), None)
            if not ok:
                err = ctypes.get_last_error()
                self.close()
                raise MusicError(f"mpv IPC pipe closed ({err})", reason="playback_error")
            if avail.value > 0:
                to_read = min(65536, avail.value)
                buf = ctypes.create_string_buffer(to_read)
                read_n = wintypes.DWORD(0)
                if not _kernel32.ReadFile(self.handle, buf, to_read, ctypes.byref(read_n), None):
                    err = ctypes.get_last_error()
                    self.close()
                    raise MusicError(f"mpv IPC read error ({err})", reason="playback_error")
                if read_n.value == 0:
                    self.close()
                    raise MusicError("mpv IPC connection closed", reason="playback_error")
                return buf.raw[: read_n.value]
            if time.monotonic() >= deadline:
                raise MusicError("mpv IPC timed out", reason="playback_error")
            time.sleep(0.01)

    def _recv_response(self, rid: int):
        deadline = time.monotonic() + self.timeout
        while True:
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    continue
                if message.get("request_id") != rid:
                    continue
                if message.get("error") != "success":
                    raise MusicError(f"mpv: {message.get('error')}", reason="playback_error")
                return message.get("data")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MusicError("mpv IPC timed out", reason="playback_error")
            self.buf += self._read_chunk(remaining)

    def command(self, command: str, *args):
        if self.handle is None and not self.connect():
            raise MusicError("mpv is not running", reason="playback_error")
        self.request_id += 1
        rid = self.request_id
        raw = (json.dumps({"command": [command, *args], "request_id": rid}, ensure_ascii=False) + "\n").encode("utf-8")
        written = wintypes.DWORD(0)
        ok = _kernel32.WriteFile(self.handle, raw, len(raw), ctypes.byref(written), None)
        if not ok or written.value != len(raw):
            err = ctypes.get_last_error()
            self.close()
            raise MusicError(f"mpv IPC write error ({err})", reason="playback_error")
        return self._recv_response(rid)

    def get(self, name: str, default=_UNSET):
        try:
            return self.command("get_property", name)
        except MusicError:
            if default is not _UNSET:
                return default
            raise

    def set(self, name: str, value):
        return self.command("set_property", name, value)


def find_mpv_bin() -> str | None:
    env_bin = os.environ.get("GIDEON_MPV_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for candidate in (
        ROOT / "bin" / "mpv" / "mpv.exe",
        ROOT / "bin" / "mpv" / "mpv.com",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "mpv.exe",
        Path(os.environ.get("USERPROFILE", "")) / "scoop" / "shims" / "mpv.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("mpv")


def mpv_is_available() -> bool:
    client = MPVClient(timeout=0.35)
    try:
        return client.connect()
    finally:
        client.close()


def _kill_orphan_bundled_mpv() -> None:
    """Terminate any orphaned bundled mpv.exe/mpv.com processes inside bin/mpv."""
    bundled_dir = str((ROOT / "bin" / "mpv").resolve()).casefold()
    try:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
    except Exception:
        return

    psapi.EnumProcesses.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    psapi.EnumProcesses.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL

    pids = (wintypes.DWORD * 2048)()
    bytes_ret = wintypes.DWORD(0)
    if not psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(bytes_ret)):
        return
    count = bytes_ret.value // ctypes.sizeof(wintypes.DWORD)
    access = 0x1000 | 0x0001  # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE
    for i in range(count):
        pid = int(pids[i])
        if pid <= 4:
            continue
        hproc = _kernel32.OpenProcess(access, False, pid)
        if not hproc:
            continue
        try:
            buf = ctypes.create_unicode_buffer(520)
            sz = wintypes.DWORD(len(buf))
            if _kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(sz)):
                img = str(Path(buf.value).resolve()).casefold()
                name = Path(img).name
                if img.startswith(bundled_dir) and name in ("mpv.exe", "mpv.com"):
                    _kernel32.TerminateProcess(hproc, 1)
        except Exception:
            pass
        finally:
            _kernel32.CloseHandle(hproc)


def _build_mpv_launch_command(mpv_bin: str) -> list[str]:
    rg_preamp = os.environ.get("GIDEON_MPV_RG_PREAMP", "6").strip() or "6"
    rg_fallback = os.environ.get("GIDEON_MPV_RG_FALLBACK", "0").strip() or "0"
    command = [
        mpv_bin,
        "--idle=yes",
        "--no-video",
        # Skip hidden/system Folder.jpg & AlbumArtSmall.jpg sidecars so win32-smtc
        # extracts embedded FLAC cover art via Windows Shell instead of failing 0x80070005.
        "--cover-art-auto=no",
        "--force-window=no",
        "--no-terminal",
        "--ytdl=yes",
        "--replaygain=track",
        f"--replaygain-preamp={rg_preamp}",
        "--replaygain-clip=no",
        f"--replaygain-fallback={rg_fallback}",
        "--volume-max=150",
        f"--input-ipc-server={MPV_PIPE_NAME}",
        f"--volume={MPV_VOLUME}",
    ]
    if MPV_SMTC_SCRIPT.is_file():
        command.append(f"--script={MPV_SMTC_SCRIPT}")
    return command


def _sync_dynamic_island_lyrics_best_effort(
    tracks: list[dict],
    *,
    active_track: dict | None = None,
    background_rest: bool = False,
    sync_active: bool = True,
) -> None:
    """Populate Dynamic Island's disk lyrics cache for the active track immediately.

    Remaining tracks are synced on a daemon thread only when ``background_rest=True``
    (in-process daemon calls) so short-lived CLI commands never block 150-1500ms
    scanning dozens of FLACs before returning JSON.
    """
    if not tracks:
        return
    try:
        import lyrics_sync_win

        cache_dir = lyrics_sync_win.resolve_cache_dir()
        if not cache_dir.is_dir() and not cache_dir.parent.is_dir():
            return
        first = active_track or tracks[0]
        if sync_active:
            lyrics_sync_win.sync_tracks_lyrics([first], cache_dir=cache_dir, force=False, purge_deezer=False)
        if background_rest and len(tracks) > 1:
            first_key = path_key(first.get("path"))
            rest = [t for t in tracks if t is not first and path_key(t.get("path")) != first_key]
            if rest:
                def _bg_sync() -> None:
                    try:
                        lyrics_sync_win.sync_tracks_lyrics(
                            rest,
                            cache_dir=cache_dir,
                            force=False,
                            purge_deezer=False,
                        )
                    except Exception:
                        pass

                threading.Thread(
                    target=_bg_sync,
                    daemon=True,
                    name="gideon-lyrics-sync",
                ).start()
    except Exception:
        pass


def ensure_mpv() -> None:
    probe = MPVClient(timeout=0.35)
    try:
        if probe.connect():
            return
        if probe.last_error == _ERROR_ACCESS_DENIED:
            raise MusicError(
                "mpv is already running elevated on IPC pipe; control it from an elevated process or close elevated mpv",
                reason="playback_error",
            )
    finally:
        probe.close()
    mpv_bin = find_mpv_bin()
    if not mpv_bin:
        raise MusicError("mpv binary not found (install portable mpv into bin/mpv/ or PATH)", reason="playback_error")

    _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    _kernel32.ReleaseMutex.restype = wintypes.BOOL

    hmutex = _kernel32.CreateMutexW(None, False, r"Local\GideonMpvLaunch")
    acquired = False
    if hmutex:
        wait_rc = _kernel32.WaitForSingleObject(hmutex, 5000)
        acquired = wait_rc in (0x00000000, 0x00000080)  # WAIT_OBJECT_0 | WAIT_ABANDONED

    try:
        if mpv_is_available():
            return
        _kill_orphan_bundled_mpv()

        MPV_LOG.parent.mkdir(parents=True, exist_ok=True)
        command = _build_mpv_launch_command(mpv_bin)
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
        try:
            with MPV_LOG.open("ab", buffering=0) as log:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                    close_fds=True,
                )
        except OSError as exc:
            raise MusicError(f"Could not start mpv: {exc}", reason="playback_error")

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if mpv_is_available():
                try:
                    MPV_PID_FILE.write_text(str(process.pid), encoding="utf-8")
                except OSError:
                    pass
                return
            if process.poll() is not None:
                break
            time.sleep(0.05)

        tail = ""
        try:
            tail = MPV_LOG.read_text(encoding="utf-8", errors="replace")[-800:].strip()
        except OSError:
            pass
        detail = f": {tail}" if tail else ""
        raise MusicError(f"mpv did not start within 3 seconds{detail}", reason="playback_error")
    finally:
        if hmutex:
            if acquired:
                try:
                    _kernel32.ReleaseMutex(hmutex)
                except Exception:
                    pass
            _kernel32.CloseHandle(hmutex)


def mpv_client(start: bool = True) -> MPVClient:
    if start:
        ensure_mpv()
    client = MPVClient(timeout=1.2)
    if not client.connect():
        raise MusicError("mpv is not running", reason="playback_error")
    return client


def mpv_has_active_media() -> bool:
    """Return True if mpv is connected and currently has loaded/playing media."""
    client = MPVClient(timeout=0.25)
    try:
        if not client.connect():
            return False
        idle = bool(client.get("idle-active", True))
        return not idle
    except Exception:
        return False
    finally:
        client.close()


def mpv_media_key_action(action: str) -> bool:
    """Dispatch a hardware media-key action directly to running mpv IPC."""
    cmd_map = {
        "play_pause": ("cycle", "pause"),
        "next": ("playlist-next", "weak"),
        "previous": ("playlist-prev", "weak"),
        "stop": ("stop",),
    }
    args = cmd_map.get(action)
    if not args:
        return False
    client = MPVClient(timeout=0.45)
    try:
        if not client.connect():
            return False
        client.command(*args)
        return True
    except Exception:
        return False
    finally:
        client.close()


def quit_mpv() -> bool:
    """Ask any running gideon-mpv instance to quit cleanly over Named Pipe IPC."""
    client = MPVClient(timeout=0.5)
    try:
        if not client.connect():
            return False
        client.command("quit")
        try:
            MPV_PID_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        return True
    except Exception:
        return False
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Selection & playlists
# ---------------------------------------------------------------------------

def playlist_files() -> list[Path]:
    if not PLAYLISTS_DIR.is_dir():
        return []
    files = [
        p for p in PLAYLISTS_DIR.iterdir()
        if p.is_file() and p.suffix.casefold() in {".json", ".m3u", ".m3u8"}
    ]
    return sorted(files, key=lambda p: p.name.casefold())


def playlist_names() -> list[str]:
    names: list[str] = []
    for path in playlist_files():
        name = path.stem
        if path.suffix.casefold() == ".json":
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("name"):
                    name = str(data["name"])
            except (OSError, json.JSONDecodeError):
                pass
        if name not in names:
            names.append(name)
    return names


def _find_playlist(name: str) -> Path:
    wanted = name.strip()
    if not wanted or "/" in wanted or "\\" in wanted or wanted in {".", ".."}:
        raise MusicError(f"Invalid playlist name: {name!r}", code=2, reason="invalid_argument")
    files = playlist_files()
    matches: list[Path] = []
    for path in files:
        aliases = {path.name.casefold(), path.stem.casefold()}
        if path.suffix.casefold() == ".json":
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("name"):
                    aliases.add(str(data["name"]).casefold())
            except (OSError, json.JSONDecodeError):
                pass
        if wanted.casefold() in aliases:
            matches.append(path)
    if not matches:
        available = ", ".join(playlist_names()) or "(none)"
        raise MusicError(f"Playlist {name!r} not found. Available playlists: {available}", code=2, reason="catalog_miss")
    if len(matches) > 1:
        raise MusicError(f"Playlist name {name!r} is ambiguous", code=2, reason="ambiguous")
    return matches[0]


def _pseudo_track(path: str) -> dict:
    stem = Path(path).stem
    if " - " in stem:
        artist, title = stem.split(" - ", 1)
    else:
        artist, title = "", stem
    return {
        "id": None,
        "artist": artist,
        "title": title,
        "album": "",
        "canonical_genre": None,
        "moods": [],
        "path": path,
        "length_sec": None,
        "source": "playlist",
    }


def _playlist_tracks(paths: list[str], by_path: dict[str, dict]) -> list[dict]:
    selected: list[dict] = []
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            continue
        path = resolve_track_path(raw.strip())
        if not os.path.isabs(path):
            path = str((PLAYLISTS_DIR / path).resolve())
        if not os.path.exists(path):
            raise MusicError(f"Playlist references missing file: {path}", code=2, reason="file_missing")
        selected.append(by_path.get(path_key(path)) or _pseudo_track(path))
    return selected


def load_playlist(name: str, by_path: dict[str, dict]) -> dict:
    file = _find_playlist(name)
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        raise MusicError(f"Could not read playlist {file}: {exc}", reason="library_error")

    if file.suffix.casefold() in {".m3u", ".m3u8"}:
        paths = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
        return {
            "name": file.stem,
            "file": file,
            "tracks": _playlist_tracks(paths, by_path),
            "moods": [],
            "genres": [],
            "artists": [],
            "limit": None,
        }

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MusicError(f"Invalid JSON playlist {file}: {exc}", code=2, reason="library_error")
    if not isinstance(data, dict):
        raise MusicError(f"Invalid JSON playlist {file}: expected an object", code=2, reason="library_error")

    mood_values = [resolve_mood(str(v)) for v in _listify(data.get("moods"))]
    genre_values = [resolve_genre(str(v)) for v in _listify(data.get("genres"))]
    artist_values = [str(v) for v in _listify(data.get("artists")) if str(v).strip()]
    track_values = [v for v in _listify(data.get("tracks")) if isinstance(v, str)]
    limit = data.get("limit")
    if limit is not None:
        limit = int(limit)
    return {
        "name": str(data.get("name") or file.stem),
        "file": file,
        "tracks": _playlist_tracks(track_values, by_path) if track_values else None,
        "moods": mood_values,
        "genres": genre_values,
        "artists": artist_values,
        "limit": limit,
    }


def _find_track(tracks: list[dict], query: str) -> dict:
    needle = query.strip().casefold()
    if not needle:
        raise MusicError("--track needs a non-empty search string", code=2, reason="invalid_argument")
    scored = []
    for position, track in enumerate(tracks):
        artist = track.get("artist") or ""
        title = track.get("title") or ""
        combined = f"{artist} - {title}"
        combined_em = f"{artist} — {title}"
        exact = combined.casefold() == needle or combined_em.casefold() == needle
        found = needle in combined.casefold() or needle in combined_em.casefold() or needle in title.casefold()
        if found:
            scored.append((0 if exact else 1, position, track))
    if not scored:
        raise MusicError(f"No track matched --track {query!r}", code=2, reason="catalog_miss")
    scored.sort(key=lambda item: (item[0], item[1]))
    return scored[0][2]


def _norm_find_text(value: str | None) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", (value or "").casefold())
    return " ".join(cleaned.split())


def _phonetic_key(value: str | None) -> str:
    """Normalize common STT phonetic confusions for local fuzzy music matching."""
    text = _norm_find_text(value)
    if not text:
        return ""
    text = text.replace("ph", "f").replace("sh", "s").replace("ck", "k").replace("qu", "k")
    text = re.sub(r"([a-z])\1+", r"\1", text)
    text = re.sub(r"(?<=[a-z])h(?=[aeiou]|$)", "", text)
    return text


def _fuzzy_pair_score(query: str | None, candidate: str | None) -> float:
    """Return normalized + compact + phonetic similarity in [0.0, 1.0]."""
    a = _norm_find_text(query)
    b = _norm_find_text(candidate)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    r1 = difflib.SequenceMatcher(None, a, b).ratio()
    a_comp = a.replace(" ", "")
    b_comp = b.replace(" ", "")
    r2 = difflib.SequenceMatcher(None, a_comp, b_comp).ratio()
    pa = _phonetic_key(a).replace(" ", "")
    pb = _phonetic_key(b).replace(" ", "")
    r3 = 0.92 * difflib.SequenceMatcher(None, pa, pb).ratio() if (pa and pb) else 0.0
    r4 = 0.0
    if len(pa) >= 6 and len(pb) >= 6 and pa[:2] == pb[:2]:
        sa = pa[0] + re.sub(r"[aeiouy]", "", pa[1:])
        sb = pb[0] + re.sub(r"[aeiouy]", "", pb[1:])
        if len(sa) >= 3 and len(sb) >= 3:
            r4 = 0.88 * difflib.SequenceMatcher(None, sa, sb).ratio()
    return max(r1, r2, r3, r4)


def _artist_match_score(query_artist: str | None, cand_artist: str | None) -> float:
    """Score artist similarity, allowing single-word STT mishearings like Kenshiko -> Kensuke."""
    q_norm = _norm_find_text(query_artist)
    c_norm = _norm_find_text(cand_artist)
    if not q_norm or not c_norm:
        return 0.0
    best = _fuzzy_pair_score(q_norm, c_norm)
    q_words = q_norm.split()
    if len(q_words) == 1 and len(q_words[0]) >= 4:
        for tok in c_norm.split():
            if len(tok) >= 4:
                best = max(best, 0.96 * _fuzzy_pair_score(q_words[0], tok))
    return best


def find_tracks(query: str, limit: int = 8) -> list[dict]:
    """Fuzzy-search local library tracks, tolerant of STT misspellings."""
    q = _norm_find_text(query)
    if not q:
        return []
    _, tracks = load_library()
    if not tracks:
        return []

    with _LIB_CACHE_LOCK:
        cached_tracks = _LIB_CACHE.get("tracks")
        cached_rows = _LIB_CACHE.get("find_rows")
        cached_index = _LIB_CACHE.get("find_index")
    if (
        cached_rows is not None
        and cached_index is not None
        and cached_tracks is not None
        and len(cached_tracks) == len(tracks)
        and (tracks[0] is cached_tracks[0] and tracks[-1] is cached_tracks[-1])
    ):
        rows = cached_rows
        fidx = cached_index
    else:
        rows = _build_find_rows(tracks)
        fidx = _build_find_index(rows)

    token_index: dict[str, set[int]] = fidx["token_index"]
    trigram_index: dict[str, set[int]] = fidx["trigram_index"]
    vocab_tokens: tuple[str, ...] = fidx["vocab_tokens"]
    c_token_sets: list[frozenset[str]] = fidx["c_token_sets"]
    field_sets: list[frozenset[str]] = fidx["field_sets"]

    q_words = q.split()
    q_tokens = [tok for tok in q_words if len(tok) >= 2]
    max_limit = max(1, limit)
    max_candidates = max(32, max_limit * 5)

    cand_scores: Counter[int] = Counter()
    for tok in q_words:
        postings = token_index.get(tok)
        if postings:
            weight = max(2, 20 // (1 + len(postings) // 4))
            for idx in postings:
                cand_scores[idx] += weight
        if len(tok) >= 3:
            for vtok in vocab_tokens:
                if vtok != tok and (tok in vtok or vtok in tok):
                    vpost = token_index.get(vtok)
                    if vpost and len(vpost) <= 80:
                        for idx in vpost:
                            cand_scores[idx] += 3

    gram_sources = [tok for tok in q_words if len(tok) >= 3]
    if not gram_sources and len(q) >= 3:
        gram_sources = [q]
    for src in gram_sources:
        for tri in _token_trigrams(src):
            tpost = trigram_index.get(tri)
            if tpost and len(tpost) <= 120:
                for idx in tpost:
                    cand_scores[idx] += 1

    if cand_scores:
        candidate_indices = [idx for idx, _ in cand_scores.most_common(max_candidates)]
    elif len(q_words) <= 6:
        candidate_indices = list(range(len(rows)))
    else:
        return []

    field_sm = difflib.SequenceMatcher(None, "", q)
    q_comp = q.replace(" ", "")
    q_phon = _phonetic_key(q).replace(" ", "")
    comp_sm = difflib.SequenceMatcher(None, "", q_comp)
    phon_sm = difflib.SequenceMatcher(None, "", q_phon)
    tok_matchers = [(qt, max(1, int(len(qt) * 0.35)), difflib.SequenceMatcher(None, "", qt)) for qt in q_tokens]
    scored: list[tuple[float, float, dict]] = []
    for idx in candidate_indices:
        track, fields, c_tokens = rows[idx]
        if q in field_sets[idx]:
            best_ratio = 1.0
        else:
            best_ratio = 0.0
            for fld in fields:
                field_sm.set_seq1(fld)
                if field_sm.real_quick_ratio() > best_ratio and field_sm.quick_ratio() > best_ratio:
                    ratio = field_sm.ratio()
                    if ratio > best_ratio:
                        best_ratio = ratio
                if best_ratio < 0.85:
                    fld_comp = fld.replace(" ", "")
                    comp_sm.set_seq1(fld_comp)
                    if comp_sm.real_quick_ratio() > best_ratio and comp_sm.quick_ratio() > best_ratio:
                        best_ratio = max(best_ratio, comp_sm.ratio())
                    fld_phon = _phonetic_key(fld).replace(" ", "")
                    if q_phon and fld_phon:
                        phon_sm.set_seq1(fld_phon)
                        if 0.92 * phon_sm.real_quick_ratio() > best_ratio and 0.92 * phon_sm.quick_ratio() > best_ratio:
                            best_ratio = max(best_ratio, 0.92 * phon_sm.ratio())

        if tok_matchers and c_tokens:
            tset = c_token_sets[idx]
            hits = 0.0
            for qt, max_diff, tsm in tok_matchers:
                if qt in tset or any(qt in ct for ct in c_tokens):
                    hits += 1.0
                    continue
                qt_len = len(qt)
                best_tok = 0.0
                for ct in c_tokens:
                    if abs(qt_len - len(ct)) <= max_diff:
                        tsm.set_seq1(ct)
                        if tsm.quick_ratio() >= 0.8 and tsm.ratio() >= 0.8:
                            best_tok = 1.0
                            break
                        if qt_len >= 4 and len(ct) >= 4:
                            f_tok = _fuzzy_pair_score(qt, ct)
                            if f_tok >= 0.75:
                                best_tok = max(best_tok, 0.85 * f_tok)
                hits += best_tok
            token_score = hits / len(tok_matchers)
        else:
            token_score = 0.0

        score = 0.5 * best_ratio + 0.5 * token_score
        scored.append((score, best_ratio, track))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [dict(track_summary(t), score=round(sc, 3)) for sc, _, t in scored[:max_limit]]


_WAKE_PREFIX_RE = re.compile(r"^(?:hey\s+)?(?:gideon|jarvis|jori)\s*[,:]?\s*", re.I)
_POLITE_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:can|could|would|will)\s+you\s+(?:please\s+)?"
    r"|please\s+"
    r"|i\s+(?:want|would\s+like|'d\s+like)\s+(?:you\s+)?to\s+"
    r"|i\s+(?:wanna|want\s+to)\s+"
    r")",
    re.I,
)
_MUSIC_VERB_RE = re.compile(
    r"^(?:(?:go\s+ahead\s+and|just)\s+)?"
    r"(?:play|put\s+on|listen\s+to|spin|throw\s+on|start)"
    r"(?:\s+(?:the\s+(?:song|track|album)|some(?:thing)?|a\s+(?:song|track)))?"
    r"(?:\s+called|\s+named|\s+titled)?\s*",
    re.I,
)
_TRAILING_FILLER_RE = re.compile(
    r"\s+(?:please|for\s+me|right\s+now|now|on\s+local|locally)$",
    re.I,
)
_QUESTION_START_RE = re.compile(
    r"^(?:what|which|who|where|when|why|how|do|does|did|is|are|have|has|tell|list|show|analyze|suggest|recommend)\b",
    re.I,
)
_COMPLEX_MUSIC_RE = re.compile(
    r"\b(?:queue|enqueue|add\s+to\s+queue|up\s+next|next\s+up|tracks|songs|playlist|mix|vibe)\b",
    re.I,
)


def analyze_local_music_query(text: str, *, min_score: float = 0.72, limit: int = 5) -> dict:
    """Parse a natural music request and check local mood, genre, artist, or track matches."""
    raw = (text or "").strip()
    cleaned = _WAKE_PREFIX_RE.sub("", raw).strip()
    cleaned = _POLITE_PREFIX_RE.sub("", cleaned).strip()
    cleaned_no_punct = re.sub(r"[.!?,\s]+$", "", cleaned).strip()

    is_question = bool(_QUESTION_START_RE.match(cleaned_no_punct))
    verb_match = _MUSIC_VERB_RE.match(cleaned_no_punct)
    has_music_verb = bool(verb_match)
    if "?" in raw and not has_music_verb:
        is_question = True
    is_complex = bool(_COMPLEX_MUSIC_RE.search(cleaned_no_punct))

    query = cleaned_no_punct[verb_match.end() :].strip() if verb_match else cleaned_no_punct
    query = _TRAILING_FILLER_RE.sub("", query).strip(" \"'")
    if query.lower().startswith("by "):
        artist_only = query[3:].strip()
        query = artist_only
        explicit_by_artist = True
    else:
        explicit_by_artist = False

    result: dict = {
        "has_music_verb": has_music_verb,
        "is_question": is_question,
        "is_complex": is_complex,
        "query": query,
        "kind": None,
        "value": None,
        "track": None,
        "matches": [],
    }
    if not query:
        return result

    # Strip trailing generic nouns ("chill music" -> "chill") for mood/genre checks
    facet_raw = re.sub(r"\s+(?:music|vibes?|songs?|tracks?|tunes?|stuff)$", "", query, flags=re.I).strip()
    facet_slug = facet_raw.casefold().replace("_", "-").replace(" ", "-")
    if facet_slug in MOODS:
        result["kind"] = "mood"
        result["value"] = facet_slug
        return result
    if facet_raw.casefold() in GENRE_ALIASES or facet_slug in GENRE_LABELS:
        genre_slug = GENRE_ALIASES.get(facet_raw.casefold(), facet_slug)
        result["kind"] = "genre"
        result["value"] = genre_slug
        return result

    search_query = query
    title_part = ""
    artist_part = ""
    if " by " in query.casefold():
        parts = re.split(r"\s+by\s+", query, maxsplit=1, flags=re.I)
        if len(parts) == 2:
            raw_title_part, raw_artist_part = parts[0].strip(), parts[1].strip()
            if raw_title_part.casefold() in {"", "something", "some", "anything", "a song", "a track"}:
                search_query = raw_artist_part
                explicit_by_artist = True
            else:
                title_part = raw_title_part
                artist_part = raw_artist_part
                search_query = f"{title_part} {artist_part}".strip()

    matches = find_tracks(search_query, limit=max(limit, 8))
    if title_part and artist_part:
        seen_paths = {path_key(m.get("path")) for m in matches if m.get("path")}
        for extra in find_tracks(artist_part, limit=5):
            ep = path_key(extra.get("path"))
            if ep and ep not in seen_paths:
                seen_paths.add(ep)
                matches.append(extra)
    matches = matches[: max(limit, 8)] if (title_part and artist_part) else matches[:limit]
    result["matches"] = matches[:limit]
    if not matches:
        return result

    if title_part and artist_part:
        best_split_score = -1.0
        best_split_track: dict | None = None
        for cand in matches:
            t_sc = _fuzzy_pair_score(title_part, cand.get("title"))
            a_sc = _artist_match_score(artist_part, cand.get("artist"))
            if t_sc >= 0.55 and a_sc >= 0.55:
                comb_sc = 0.5 * t_sc + 0.5 * a_sc
                if comb_sc > best_split_score:
                    best_split_score = comb_sc
                    best_split_track = cand
        if best_split_track is not None and best_split_score >= min_score:
            scored_top = dict(best_split_track)
            scored_top["score"] = round(best_split_score, 3)
            rest = [m for m in matches if path_key(m.get("path")) != path_key(scored_top.get("path"))]
            result["matches"] = [scored_top, *rest][:limit]
            result["kind"] = "track"
            result["value"] = f"{scored_top.get('artist', '')} - {scored_top.get('title', '')}".strip(" -")
            result["track"] = scored_top
            return result

    top = matches[0]
    norm_q = _norm_find_text(search_query)
    norm_artist = _norm_find_text(top.get("artist"))
    norm_title = _norm_find_text(top.get("title"))

    artist_ratio = _artist_match_score(norm_q, norm_artist) if norm_artist else 0.0
    title_ratio = _fuzzy_pair_score(norm_q, norm_title) if norm_title else 0.0

    if explicit_by_artist or (artist_ratio >= 0.85 and title_ratio < 0.80):
        if not explicit_by_artist or artist_ratio >= 0.72:
            result["kind"] = "artist"
            result["value"] = top.get("artist") or search_query
            result["track"] = top
    elif top.get("score", 0.0) >= min_score:
        result["kind"] = "track"
        result["value"] = f"{top.get('artist', '')} - {top.get('title', '')}".strip(" -")
        result["track"] = top

    return result


def match_local_music_request(text: str, *, min_score: float = 0.72) -> dict | None:
    """Return a high-confidence local playback target, or ``None`` to fall back."""
    info = analyze_local_music_query(text, min_score=min_score, limit=5)
    if info["is_question"] or info["is_complex"]:
        return None
    if info["kind"] is None:
        return None
    return info


_EXACT_GENERIC_MUSIC_QUERIES = frozenset({
    "",
    "music",
    "some music",
    "play music",
    "play something",
    "play some music",
    "put on some music",
    "put on something",
    "put something on",
    "put some music on",
    "play a song",
    "play a track",
    "play a random song",
    "play a random track",
    "play some songs",
    "play some tracks",
    "play some tunes",
    "play tunes",
    "play whatever",
    "play me something",
    "something",
    "something locally",
    "something to listen to",
    "something good",
    "anything",
    "anything locally",
    "anything good",
    "whatever",
    "local",
    "local music",
    "local songs",
    "local tracks",
    "my music",
    "my songs",
    "my tracks",
    "my library",
    "all songs",
    "all tracks",
    "a song",
    "a track",
    "song",
    "songs",
    "track",
    "tracks",
    "tunes",
    "some songs",
    "some tracks",
    "some tunes",
    "a random song",
    "a random track",
    "random",
    "random music",
    "random song",
    "random track",
    "random songs",
    "random tracks",
    "random tunes",
    "shuffle",
    "shuffle music",
    "shuffle my library",
    "shuffle local music",
    "shuffle library",
    "shuffle all",
    "shuffle everything",
})

_GENERIC_PLAY_UTTERANCES = _EXACT_GENERIC_MUSIC_QUERIES | frozenset({
    "play something locally",
    "play local music",
    "play some local music",
    "play local songs",
    "play local tracks",
    "play my music",
    "play my songs",
    "play my tracks",
    "play my library",
    "play all songs",
    "play all tracks",
    "play anything",
    "play anything locally",
    "play random music",
    "play random song",
    "play random track",
    "put on local music",
    "put on some local music",
    "put on my music",
    "put on anything",
    "shuffle songs",
    "shuffle tracks",
    "shuffle the library",
    "shuffle all songs",
    "shuffle all tracks",
    "shuffle my songs",
    "shuffle my tracks",
})

_INVENTED_GENERIC_MUSIC_QUERIES: dict[str, tuple[str, ...]] = {
    "popular music": ("popular",),
    "popular songs": ("popular",),
    "popular tracks": ("popular",),
    "good music": ("good",),
    "good songs": ("good",),
    "top hits": ("top", "hits"),
    "top songs": ("top",),
    "top tracks": ("top",),
    "trending music": ("trending",),
    "trending songs": ("trending",),
    "trending hits": ("trending", "hits"),
    "nice music": ("nice",),
    "nice songs": ("nice",),
    "favorite music": ("favorite", "favorites", "favourite", "favourites"),
    "favorite songs": ("favorite", "favorites", "favourite", "favourites"),
    "favorites": ("favorite", "favorites", "favourite", "favourites"),
    "favourites": ("favorite", "favorites", "favourite", "favourites"),
}


def _normalize_generic_text(text: str) -> str:
    cleaned = re.sub(r"[.!?,\s]+$", "", (text or "").strip())
    return " ".join(cleaned.lower().split())


def _is_generic_play_utterance(user_utterance: str) -> bool:
    raw = (user_utterance or "").strip()
    if not raw:
        return True
    import reflex_win

    tier0 = reflex_win.parse_tier0(raw)
    if isinstance(tier0, dict) and tier0.get("intent") == "music_play_local_shuffle":
        return True
    if reflex_win.parse_fast_local_shuffle(raw) is not None:
        return True

    cleaned = _WAKE_PREFIX_RE.sub("", raw).strip()
    cleaned = _POLITE_PREFIX_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"^(?:yes|ready|yeah(?:\s*,\s*go)?)(?:\s*[?!.,:]+\s*|\s+)", "", cleaned, flags=re.I).strip()
    cleaned = re.sub(r"[.!?,\s]+$", "", cleaned).strip()
    cleaned = re.sub(r"(?:\s+(?:please|for\s+me|right\s+now|now|on\s+shuffle))+$", "", cleaned, flags=re.I).strip()
    norm = _normalize_generic_text(cleaned)
    if norm in _GENERIC_PLAY_UTTERANCES or norm in reflex_win._LOCAL_PLAY_LITERALS:
        return True
    stripped_local = re.sub(r"\s+(?:on\s+local|locally)$", "", norm).strip()
    return stripped_local in _GENERIC_PLAY_UTTERANCES or stripped_local in reflex_win._LOCAL_PLAY_LITERALS


def normalize_play_music_request(
    query: str,
    mode: str = "auto",
    *,
    user_utterance: str = "",
) -> tuple[str, str]:
    """Normalize generic or hallucinated ``play_music`` parameters into local shuffle."""
    norm_mode = (mode or "auto").strip().lower()
    raw_query = (query or "").strip()
    if norm_mode == "shuffle":
        return ("shuffle", "")

    import reflex_win

    norm_query = _normalize_generic_text(raw_query)
    if norm_mode == "online":
        invented_tokens = _INVENTED_GENERIC_MUSIC_QUERIES.get(norm_query)
        if invented_tokens is not None and user_utterance.strip():
            utt_lower = user_utterance.lower()
            explicit_in_utterance = any(
                re.search(rf"\b{re.escape(tok)}\b", utt_lower) for tok in invented_tokens
            )
            if not explicit_in_utterance and _is_generic_play_utterance(user_utterance):
                return ("shuffle", "")
        return (norm_mode, raw_query)

    if norm_mode not in {"auto", "local"}:
        return (norm_mode, raw_query)

    if (
        norm_query in _EXACT_GENERIC_MUSIC_QUERIES
        or norm_query in reflex_win._LOCAL_PLAY_LITERALS
        or reflex_win.parse_fast_local_shuffle(raw_query) is not None
    ):
        return ("shuffle", "")

    invented_tokens = _INVENTED_GENERIC_MUSIC_QUERIES.get(norm_query)
    if invented_tokens is not None:
        if norm_mode == "local":
            return ("shuffle", "")
        utt_lower = (user_utterance or "").lower()
        explicit_in_utterance = any(
            re.search(rf"\b{re.escape(tok)}\b", utt_lower) for tok in invented_tokens
        )
        if not explicit_in_utterance and _is_generic_play_utterance(user_utterance):
            return ("shuffle", "")

    return (norm_mode, raw_query)


def select_tracks(args) -> tuple[list[dict], dict]:
    data, tracks = load_library()
    by_path = path_map(tracks)

    raw_paths = getattr(args, "path", None)
    if raw_paths:
        resolved = [resolve_track_path(p) for p in raw_paths if p and str(p).strip()]
        if not resolved:
            raise MusicError("--path requires a non-empty file path", code=2, reason="invalid_argument")
        selected: list[dict] = []
        for p in resolved:
            if not os.path.exists(p):
                raise MusicError(f"Track file not found: {p}", code=2, reason="file_missing")
            selected.append(by_path.get(path_key(p)) or _pseudo_track(p))
        return selected, {"data": data, "playlist": None, "shuffle": False, "limit": len(selected)}

    arg_track = getattr(args, "track", None)
    arg_playlist = getattr(args, "playlist", None)
    if arg_track and arg_playlist:
        raise MusicError("Use --track or --playlist, not both", code=2, reason="invalid_argument")

    playlist = None
    candidates = list(tracks)
    if arg_playlist:
        playlist = load_playlist(arg_playlist, by_path)
        if playlist["tracks"] is not None:
            candidates = list(playlist["tracks"])

    moods = [resolve_mood(v) for value in (getattr(args, "mood", None) or []) for v in str(value).split(",") if v.strip()]
    genres = [resolve_genre(v) for value in (getattr(args, "genre", None) or []) for v in str(value).split(",") if v.strip()]
    artists = [str(v).strip() for v in (getattr(args, "artist", None) or []) if str(v).strip()]
    albums = [str(v).strip() for v in (getattr(args, "album", None) or []) if str(v).strip()]
    searches = [str(v).strip() for v in (getattr(args, "search", None) or []) if str(v).strip()]

    if playlist:
        moods.extend(playlist["moods"])
        genres.extend(playlist["genres"])
        artists.extend(playlist["artists"])

    moods = list(dict.fromkeys(moods))
    genres = list(dict.fromkeys(genres))
    artists = list(dict.fromkeys(artists))
    albums = list(dict.fromkeys(albums))
    searches = list(dict.fromkeys(searches))

    candidates = [t for t in candidates if track_matches(t, moods, genres, artists, albums, searches)]
    if arg_track:
        candidates = [_find_track(candidates, arg_track)]
    if not candidates:
        raise MusicError("No tracks matched the selection", code=2, reason="catalog_miss")

    arg_shuffle = getattr(args, "shuffle", None)
    shuffle = not (arg_playlist or arg_track) if arg_shuffle is None else bool(arg_shuffle)
    arg_limit = getattr(args, "limit", None)
    if arg_limit is not None:
        limit = arg_limit
    elif playlist and playlist.get("limit") is not None:
        limit = playlist["limit"]
    elif shuffle and not any((arg_track, moods, genres, artists, albums, searches)):
        limit = DEFAULT_SHUFFLE_LIMIT
    else:
        limit = DEFAULT_LIMIT

    if arg_track:
        limit = 1
        shuffle = False

    if shuffle:
        random.shuffle(candidates)
    selected = candidates if limit == 0 else candidates[:limit]
    return selected, {"data": data, "playlist": playlist, "shuffle": shuffle, "limit": limit}


def write_queue(tracks: list[dict]) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    lines = ["#EXTM3U"]
    for track in tracks:
        path = track.get("path")
        if not path or "\n" in path or "\r" in path:
            raise MusicError("Refusing to queue a track with an invalid path", reason="playback_error")
        lines.append(path)
    temp = RUNTIME_DIR / f".music-queue.{os.getpid()}.m3u"
    try:
        temp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(temp, QUEUE_FILE)
    except OSError as exc:
        temp.unlink(missing_ok=True)
        raise MusicError(f"Could not write queue file {QUEUE_FILE}: {exc}", reason="playback_error")


def selection_payload(selected: list[dict], meta: dict, dry_run: bool) -> dict:
    return {
        "ok": True,
        "dry_run": dry_run,
        "count": len(selected),
        "shuffle": meta["shuffle"],
        "limit": meta["limit"],
        "playlist": meta["playlist"]["name"] if meta.get("playlist") else None,
        "tracks": [track_summary(t) for t in selected],
        "paths": [t["path"] for t in selected],
    }


def describe_selection(selected: list[dict], meta: dict, dry_run: bool) -> str:
    prefix = "Would play" if dry_run else "Playing"
    details = []
    if meta.get("playlist"):
        details.append(f"playlist {meta['playlist']['name']}")
    details.append("shuffle on" if meta["shuffle"] else "shuffle off")
    names = [f"{t.get('artist', '')} - {t.get('title', '')}" for t in selected[:3]]
    more = f"; +{len(selected) - 3} more" if len(selected) > 3 else ""
    return f"{prefix} {len(selected)} track{'' if len(selected) == 1 else 's'} ({', '.join(details)}): " + "; ".join(names) + more


# ---------------------------------------------------------------------------
# Status & queue
# ---------------------------------------------------------------------------

def _metadata_dict(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    return {str(key).casefold(): value for key, value in raw.items()}


def _is_online_cache_path(path: str | None) -> bool:
    if not path:
        return False
    try:
        return Path(path).resolve().parent == _ONLINE_CACHE_DIR.resolve()
    except OSError:
        return False


def _split_display_title(raw: str | None) -> tuple[str | None, str | None]:
    text = (raw or "").strip()
    if not text:
        return None, None
    for sep in (" — ", " - "):
        if sep in text:
            artist, title = text.split(sep, 1)
            return artist.strip() or None, title.strip() or text
    return None, text


def get_status() -> dict:
    client = MPVClient(timeout=0.6)
    if not client.connect():
        err = client.last_error
        client.close()
        if err == _ERROR_ACCESS_DENIED:
            return {
                "ok": True,
                "mpv": True,
                "playing": None,
                "elevated": True,
                "error": "mpv IPC access denied (mpv is running elevated)",
            }
        return {"ok": True, "mpv": False, "playing": False}

    try:
        idle = bool(client.get("idle-active", True))
        path = client.get("path", None) or None
        pause = bool(client.get("pause", False)) if path else False
        playlist_pos = client.get("playlist-pos", -1)
        playlist_count = client.get("playlist-count", 0) or 0
        position = client.get("time-pos", None) if path else None
        duration = client.get("duration", None) if path else None
        volume = client.get("volume", None)
        metadata = _metadata_dict(client.get("metadata", {}))
        media_title = client.get("media-title", None) if path else None
    except MusicError:
        client.close()
        return {"ok": True, "mpv": False, "playing": False}
    finally:
        client.close()

    by_path: dict[str, dict] = {}
    try:
        _, tracks = load_library()
        by_path = path_map(tracks)
    except MusicError:
        pass
    indexed = by_path.get(path_key(path)) if path else None

    artist = indexed.get("artist") if indexed else None
    title = indexed.get("title") if indexed else None
    album = indexed.get("album") if indexed else None
    genre = indexed.get("canonical_genre") if indexed else None
    moods = list(indexed.get("moods") or []) if indexed else []

    is_remote = bool(path and path.startswith(("http://", "https://")))
    is_online_src = is_remote or _is_online_cache_path(path)
    if not artist:
        artist = metadata.get("artist") or metadata.get("album_artist") or ""
    if not title:
        title = metadata.get("title") or ("" if is_online_src else (Path(path).stem if path else ""))
    if (not title or (not artist and is_online_src)) and media_title:
        parsed_artist, parsed_title = _split_display_title(str(media_title))
        if not artist and parsed_artist:
            artist = parsed_artist
        if (not title or title == "videoplayback") and parsed_title:
            title = parsed_title
    if not title and path and not is_online_src:
        title = Path(path).stem
    if not album:
        album = metadata.get("album") or ""
    if not genre:
        genre = metadata.get("genre") or ""

    if duration is None and indexed:
        duration = indexed.get("length_sec")

    queue_index = int(playlist_pos) + 1 if isinstance(playlist_pos, (int, float)) and playlist_pos >= 0 else None
    queue_count = int(playlist_count or 0)
    playing = bool(path) and not idle and not pause
    paused = bool(path) and not idle and pause

    return {
        "ok": True,
        "mpv": True,
        "playing": playing,
        "paused": paused,
        "path": path,
        "artist": artist or None,
        "title": title or None,
        "album": album or None,
        "genre": genre or None,
        "genre_label": GENRE_LABELS.get(genre, genre) if genre else None,
        "moods": moods,
        "position": number(position),
        "duration": number(duration),
        "volume": number(volume),
        "queue_index": queue_index,
        "queue_count": queue_count,
    }


def status_line(status: dict) -> str:
    if not status.get("mpv"):
        return "mpv not running"
    if status.get("elevated") and not status.get("path"):
        return "mpv is running elevated (IPC access denied from non-elevated shell)"
    if not status.get("path"):
        return "Stopped (mpv idle)"
    state = "Paused" if status.get("paused") else "Playing"
    artist = status.get("artist") or "Unknown artist"
    title = status.get("title") or Path(status.get("path", "")).stem
    index = status.get("queue_index")
    count = status.get("queue_count")
    place = f" [{index}/{count}]" if index and count else ""
    return f"{state}: {artist} - {title}{place} ({format_time(status.get('position'))} / {format_time(status.get('duration'))})"


def get_queue() -> list[dict]:
    client = MPVClient(timeout=0.5)
    if not client.connect():
        client.close()
        return []
    try:
        entries = client.get("playlist", [])
    except MusicError:
        entries = []
    finally:
        client.close()

    by_path: dict[str, dict] = {}
    try:
        _, tracks = load_library()
        by_path = path_map(tracks)
    except MusicError:
        pass

    result = []
    for index, entry in enumerate(entries if isinstance(entries, list) else []):
        filename = ""
        if isinstance(entry, dict):
            filename = entry.get("filename") or entry.get("url") or ""
        elif isinstance(entry, str):
            filename = entry
        track = by_path.get(path_key(filename))
        if track is None:
            entry_title = entry.get("title") if isinstance(entry, dict) else None
            if entry_title and (filename.startswith(("http://", "https://")) or _is_online_cache_path(filename)):
                p_artist, p_title = _split_display_title(str(entry_title))
                track = {"artist": p_artist or "", "title": p_title or str(entry_title)}
            else:
                track = _pseudo_track(filename)
        result.append({
            "index": index + 1,
            "path": filename,
            "artist": track.get("artist") or "",
            "title": track.get("title") or "",
        })
    return result


# ---------------------------------------------------------------------------
# Online search & streaming helpers (YouTube Music + yt-dlp fallback)
# ---------------------------------------------------------------------------

_YTM_SEARCH_URL = "https://music.youtube.com/youtubei/v1/search?prettyPrint=false"
_YTM_SONGS_PARAMS = "EgWKAQIIAWoKEAMQBBAJEAoQBQ=="
_YTM_CLIENT = {"clientName": "WEB_REMIX", "clientVersion": "1.20261101.01.00"}
_ONLINE_UNFILTERED_HINTS = frozenset({
    "live", "remix", "cover", "edit", "mix", "session", "version", "ost",
    "instrumental", "slowed", "reverb", "nightcore", "bootleg", "hour",
    "concert", "acoustic", "mashup", "radio", "podcast", "talk",
})


def _read_playback_gen() -> int:
    try:
        return int(_PLAYBACK_GEN_PATH.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _bump_playback_gen() -> int:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    next_gen = max(int(time.time_ns()), _read_playback_gen() + 1)
    tmp = RUNTIME_DIR / f".music-mpv.gen.{os.getpid()}"
    try:
        tmp.write_text(str(next_gen), encoding="utf-8")
        os.replace(tmp, _PLAYBACK_GEN_PATH)
    except OSError:
        pass
    return next_gen


def _ytm_parse_items(data: dict) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()

    def walk(obj) -> None:
        if isinstance(obj, dict):
            renderer = obj.get("musicResponsiveListItemRenderer")
            if isinstance(renderer, dict):
                vid = (renderer.get("playlistItemData") or {}).get("videoId")
                if not vid:
                    vid = (
                        (renderer.get("overlay") or {})
                        .get("musicItemThumbnailOverlayRenderer", {})
                        .get("content", {})
                        .get("musicPlayButtonRenderer", {})
                        .get("playNavigationEndpoint", {})
                        .get("watchEndpoint", {})
                        .get("videoId")
                    )
                if isinstance(vid, str) and len(vid) == 11 and vid not in seen:
                    cols = []
                    for col in renderer.get("flexColumns", []):
                        runs = ((col.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}).get("runs") or []
                        cols.append("".join(str(x.get("text", "")) for x in runs))
                    title = cols[0].strip() if cols else ""
                    artist = ""
                    if len(cols) > 1 and cols[1]:
                        parts = [p.strip() for p in cols[1].split("•") if p.strip()]
                        if parts and parts[0].casefold() in {"song", "video", "single", "ep", "album"}:
                            parts = parts[1:]
                        if parts:
                            artist = parts[0]
                    seen.add(vid)
                    items.append({
                        "id": vid,
                        "watch_url": f"https://www.youtube.com/watch?v={vid}",
                        "title": title,
                        "artist": artist,
                    })
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for entry in obj:
                walk(entry)

    walk(data)
    return items


_YTM_HTTP_LOCK = threading.Lock()
_YTM_HTTP_CLIENT: Any = None


def _get_ytm_http_client():
    global _YTM_HTTP_CLIENT
    if _YTM_HTTP_CLIENT is not None:
        return _YTM_HTTP_CLIENT
    with _YTM_HTTP_LOCK:
        if _YTM_HTTP_CLIENT is not None:
            return _YTM_HTTP_CLIENT
        try:
            import httpx

            _YTM_HTTP_CLIENT = httpx.Client(
                timeout=6.0,
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
                follow_redirects=True,
            )
        except Exception:
            _YTM_HTTP_CLIENT = False
        return _YTM_HTTP_CLIENT


def _ytm_post_search(query: str, params: str | None) -> list[dict]:
    payload: dict = {"context": {"client": _YTM_CLIENT}, "query": query}
    if params:
        payload["params"] = params
    http_client = _get_ytm_http_client()
    if http_client:
        try:
            resp = http_client.post(_YTM_SEARCH_URL, json=payload)
            resp.raise_for_status()
            return _ytm_parse_items(resp.json())
        except Exception:
            return []

    req = urllib.request.Request(
        _YTM_SEARCH_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=6.0) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return _ytm_parse_items(data)
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
        return []


def _online_search(query: str, count: int = 1) -> list[dict]:
    words = {w.strip(".,!?()[]{}\"'").casefold() for w in query.split()}
    prefer_songs = not bool(words.intersection(_ONLINE_UNFILTERED_HINTS))
    items: list[dict] = []
    if prefer_songs:
        items = _ytm_post_search(query, _YTM_SONGS_PARAMS)
    if not items:
        items = _ytm_post_search(query, None)
    if items:
        return items[:count]

    try:
        import yt_dlp
    except ImportError as exc:
        raise MusicError(f"yt_dlp not available for online search: {exc}")

    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "noplaylist": True,
        "socket_timeout": 8,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{max(1, count)}:{query}", download=False)
    entries = (info.get("entries") or []) if isinstance(info, dict) else []
    results = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        vid = entry.get("id")
        watch_url = entry.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else "")
        if not watch_url:
            continue
        results.append({
            "id": vid or "",
            "watch_url": watch_url if watch_url.startswith("http") else f"https://www.youtube.com/watch?v={watch_url}",
            "title": str(entry.get("title") or "").strip(),
            "artist": str(entry.get("uploader") or entry.get("channel") or "").strip(),
        })
    if not results:
        raise MusicError(f"No online results found for {query!r}", code=2)
    return results[:count]


def _format_display_title(artist: str, title: str, watch_url: str) -> str:
    if artist and title:
        if artist.casefold() in title.casefold():
            return title
        return f"{artist} — {title}"
    return title or artist or watch_url


def _extract_online_stream(item: dict, *, client_list: list[str] | None = None) -> dict:
    try:
        import yt_dlp
    except ImportError as exc:
        raise MusicError(f"yt_dlp not available for online extraction: {exc}")

    opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        "noplaylist": True,
        "socket_timeout": 8,
    }
    if client_list is not None:
        opts["extractor_args"] = {"youtube": {"player_client": client_list}}

    watch_url = item["watch_url"]
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(watch_url, download=False)
    if isinstance(info, dict) and "entries" in info:
        entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
        if not entries:
            raise MusicError(f"No playable stream extracted for {watch_url}")
        info = entries[0]
    stream_url = (info or {}).get("url")
    if not isinstance(stream_url, str) or not stream_url:
        raise MusicError(f"No direct audio URL returned for {watch_url}")

    artist = item.get("artist") or str(info.get("artist") or info.get("uploader") or "").strip()
    title = item.get("title") or str(info.get("title") or "").strip()
    return {
        "id": item.get("id") or str(info.get("id") or ""),
        "watch_url": watch_url,
        "stream_url": stream_url,
        "artist": artist or None,
        "title": title or None,
        "display": _format_display_title(artist, title, watch_url),
        "duration": info.get("duration"),
    }


def _cleanup_online_cache(max_age_s: float = 3600.0) -> None:
    if not _ONLINE_CACHE_DIR.exists():
        return
    now = time.time()
    for p in _ONLINE_CACHE_DIR.iterdir():
        try:
            if p.is_file() and (now - p.stat().st_mtime) > max_age_s:
                p.unlink()
        except OSError:
            pass


def _build_online_loadfile_options(track_info: dict) -> dict[str, str]:
    display = str(
        track_info.get("display")
        or track_info.get("title")
        or track_info.get("watch_url")
        or ""
    ).strip()
    artist = str(track_info.get("artist") or "").strip()
    title = str(track_info.get("title") or "").strip()
    if not artist and title:
        split_a, split_t = _split_display_title(title)
        if split_a and split_t:
            artist, title = split_a, split_t
    opts: dict[str, str] = {"force-media-title": title or display}
    script_opts: list[str] = []
    if artist:
        script_opts.append(f"gideon_online_artist_hex={artist.encode('utf-8').hex()}")
    if title:
        script_opts.append(f"gideon_online_title_hex={title.encode('utf-8').hex()}")
    if script_opts:
        opts["script-opts"] = ",".join(script_opts)
    return opts


def _apply_online_metadata_ipc(client: MPVClient, track_info: dict) -> None:
    """Best-effort IPC fallback to ensure mpv SMTC has artist & title immediately."""
    artist = str(track_info.get("artist") or "").strip()
    title = str(track_info.get("title") or "").strip()
    if not artist and title:
        split_a, split_t = _split_display_title(title)
        if split_a and split_t:
            artist, title = split_a, split_t
    artist_set = True
    if artist:
        try:
            if (client.get("metadata/by-key/artist", "") or "").strip() != artist:
                client.set("metadata/by-key/artist", artist)
        except MusicError:
            artist_set = False
    if title:
        try:
            if (client.get("metadata/by-key/title", "") or "").strip() != title:
                client.set("metadata/by-key/title", title)
        except MusicError:
            pass
        desired_media = title if artist_set else (f"{artist} — {title}" if artist else title)
        try:
            if (client.get("media-title", "") or "").strip() != desired_media:
                client.set("file-local-options/force-media-title", desired_media)
        except MusicError:
            pass


def _extract_online_stream_with_fallbacks(item: dict) -> dict:
    last_err: Exception | None = None
    for client_list in _ONLINE_STREAM_CLIENT_PROFILES:
        try:
            return _extract_online_stream(item, client_list=client_list)
        except Exception as exc:
            last_err = exc
    if isinstance(last_err, MusicError):
        raise last_err
    raise MusicError(f"Online stream extraction failed: {last_err}")


def _unwrap_ytdlp_info(info: Any) -> dict:
    if isinstance(info, dict) and "entries" in info:
        entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
        if not entries:
            return {}
        return entries[0]
    return info if isinstance(info, dict) else {}


def _check_fallback_limits(info: dict, watch_url: str) -> None:
    duration = info.get("duration")
    if duration is not None:
        try:
            dur_s = float(duration)
            if dur_s > _ONLINE_FALLBACK_MAX_DURATION_S:
                raise MusicError(
                    f"Skipping full-file download for {watch_url}: duration {int(dur_s)}s exceeds {int(_ONLINE_FALLBACK_MAX_DURATION_S)}s limit"
                )
        except (TypeError, ValueError):
            pass

    filesize = info.get("filesize") or info.get("filesize_approx")
    if filesize is not None:
        try:
            size_b = int(filesize)
            if size_b > _ONLINE_FALLBACK_MAX_BYTES:
                mb = size_b / (1024 * 1024)
                max_mb = _ONLINE_FALLBACK_MAX_BYTES / (1024 * 1024)
                raise MusicError(
                    f"Skipping full-file download for {watch_url}: size {mb:.1f} MB exceeds {max_mb:.0f} MB limit"
                )
        except (TypeError, ValueError):
            pass


def _download_fallback_audio(item: dict) -> dict:
    item_dur = item.get("duration")
    if item_dur is not None:
        _check_fallback_limits({"duration": item_dur}, item.get("watch_url", ""))

    try:
        import yt_dlp
    except ImportError as exc:
        raise MusicError(f"yt_dlp not available for fallback stream: {exc}")

    _ONLINE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_online_cache()
    vid = re.sub(r"[^A-Za-z0-9_-]", "", item.get("id") or "") or f"track_{int(time.time())}"
    out_tpl = str(_ONLINE_CACHE_DIR / f"{vid}.%(ext)s")
    opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        "noplaylist": True,
        "outtmpl": out_tpl,
        "overwrites": True,
        "socket_timeout": 10,
        "max_filesize": _ONLINE_FALLBACK_MAX_BYTES,
    }
    watch_url = item["watch_url"]
    with yt_dlp.YoutubeDL(opts) as ydl:
        probe = _unwrap_ytdlp_info(ydl.extract_info(watch_url, download=False))
        _check_fallback_limits(probe, watch_url)
        info = _unwrap_ytdlp_info(ydl.extract_info(watch_url, download=True))
        file_path = ydl.prepare_filename(info) if info else ""
    if not file_path or not Path(file_path).exists():
        matches = sorted(_ONLINE_CACHE_DIR.glob(f"{vid}.*"))
        if not matches:
            raise MusicError(f"Fallback download produced no file for {watch_url}")
        file_path = str(matches[0])

    artist = item.get("artist") or str((info or {}).get("artist") or (info or {}).get("uploader") or "").strip()
    title = item.get("title") or str((info or {}).get("title") or "").strip()
    return {
        "id": vid,
        "watch_url": watch_url,
        "stream_url": file_path,
        "artist": artist or None,
        "title": title or None,
        "display": _format_display_title(artist, title, watch_url),
        "duration": (info or {}).get("duration"),
    }


def _verify_mpv_online_playback(
    client: MPVClient,
    target_path: str,
    timeout_s: float = 4.0,
    *,
    append: bool = False,
    expected_gen: int | None = None,
) -> str:
    deadline = time.monotonic() + timeout_s
    saw_loading = False
    while time.monotonic() < deadline:
        if expected_gen is not None and _read_playback_gen() != expected_gen:
            return "superseded"
        idle = bool(client.get("idle-active", True))
        cur_path = client.get("path", None)
        if append and not idle and cur_path and cur_path != target_path:
            playlist = client.get("playlist", []) or []
            if any(isinstance(e, dict) and e.get("filename") == target_path for e in playlist):
                return "ok"
        paused = bool(client.get("pause", False)) if cur_path else False
        time_pos = client.get("time-pos", None)
        cache_dur = client.get("demuxer-cache-duration", None)
        if not idle and cur_path == target_path:
            saw_loading = True
            if not paused and (
                (isinstance(time_pos, (int, float)) and time_pos > 0.03)
                or (isinstance(cache_dur, (int, float)) and cache_dur > 0.25)
            ):
                return "ok"
        elif saw_loading and idle:
            return "failed"
        time.sleep(0.06)
    return "failed"


def _load_and_verify_online(item: dict, *, append: bool = False, expected_gen: int | None = None) -> dict:
    last_err: Exception | None = None
    superseded = False
    tried_urls: set[str] = set()

    def _is_superseded() -> bool:
        return expected_gen is not None and _read_playback_gen() != expected_gen

    client = mpv_client()
    try:
        for client_list in _ONLINE_STREAM_CLIENT_PROFILES:
            if _is_superseded():
                superseded = True
                raise MusicError("Playback stopped or superseded")
            try:
                extracted = _extract_online_stream(item, client_list=client_list)
                if _is_superseded():
                    superseded = True
                    raise MusicError("Playback stopped or superseded")
                stream_url = extracted["stream_url"]
                if stream_url in tried_urls:
                    continue
                tried_urls.add(stream_url)
                was_idle = bool(client.get("idle-active", True))
                mode = "append-play" if append else "replace"
                client.command("loadfile", stream_url, mode, -1, _build_online_loadfile_options(extracted))
                if not append or was_idle:
                    client.set("pause", False)
                status = _verify_mpv_online_playback(client, stream_url, timeout_s=4.0, append=append, expected_gen=expected_gen)
                if status == "ok":
                    if not append or was_idle:
                        _apply_online_metadata_ipc(client, extracted)
                    return extracted
                if status == "superseded":
                    superseded = True
                    raise MusicError("Playback stopped or superseded")
            except Exception as exc:
                last_err = exc
                if superseded or _is_superseded():
                    superseded = True
                    raise MusicError("Playback stopped or superseded")

        if superseded or _is_superseded():
            raise MusicError("Playback stopped or superseded")

        try:
            downloaded = _download_fallback_audio(item)
            if _is_superseded():
                raise MusicError("Playback stopped or superseded")
            was_idle = bool(client.get("idle-active", True))
            mode = "append-play" if append else "replace"
            client.command("loadfile", downloaded["stream_url"], mode, -1, _build_online_loadfile_options(downloaded))
            if not append or was_idle:
                client.set("pause", False)
            status = _verify_mpv_online_playback(client, downloaded["stream_url"], timeout_s=2.5, append=append, expected_gen=expected_gen)
            if status == "ok":
                if not append or was_idle:
                    _apply_online_metadata_ipc(client, downloaded)
                return downloaded
            if status == "superseded":
                raise MusicError("Playback stopped or superseded")
        except Exception as exc:
            last_err = exc
    finally:
        client.close()

    detail = f": {last_err}" if last_err else ""
    raise MusicError(f"Could not start online stream for {item.get('title') or item['watch_url']}{detail}")


def _play_online(queries: list[str], *, count: int = 1, append: bool = False) -> tuple[dict, int]:
    cleaned = [q.strip() for q in queries if q and q.strip()]
    if not cleaned:
        raise MusicError("online needs at least one search query", code=2)

    expected_gen = _read_playback_gen() if append else _bump_playback_gen()
    candidates: list[dict] = []
    if len(cleaned) == 1:
        candidates = _online_search(cleaned[0], count=max(1, min(count, 8)))
    else:
        for q in cleaned[:6]:
            if _read_playback_gen() != expected_gen:
                raise MusicError("Playback stopped or superseded")
            candidates.extend(_online_search(q, count=1)[:1])

    if not candidates:
        raise MusicError(f"No online results matched {cleaned[0]!r}", code=2)

    first_started: dict | None = None
    remaining: list[dict] = []
    last_error: MusicError | None = None
    for idx, cand in enumerate(candidates):
        if _read_playback_gen() != expected_gen:
            raise MusicError("Playback stopped or superseded")
        try:
            first_started = _load_and_verify_online(cand, append=append, expected_gen=expected_gen)
            remaining = candidates[idx + 1 :]
            break
        except MusicError as exc:
            last_error = exc
            if "superseded" in exc.message:
                break
    if first_started is None:
        raise last_error or MusicError("Online playback failed")

    if remaining and _read_playback_gen() == expected_gen:
        try:
            payload_bytes = json.dumps({"gen": expected_gen, "items": remaining}).encode("utf-8")
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            )
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "_append-online"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
            )
            if proc.stdin is not None:
                proc.stdin.write(payload_bytes)
                proc.stdin.close()
        except (OSError, ValueError, TypeError):
            pass

    return first_started, 1 + len(remaining)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_online(args) -> int:
    append = bool(getattr(args, "append", False) or getattr(args, "queue", False))
    started, total_count = _play_online(args.queries, count=args.count, append=append)
    payload = {
        "ok": True,
        "source": "online",
        "playing": True,
        "title": started.get("title"),
        "artist": started.get("artist"),
        "display": started.get("display"),
        "duration": number(started.get("duration")),
        "watch_url": started.get("watch_url"),
        "queued_count": total_count,
    }
    if args.json:
        as_json(payload)
    else:
        extra = f" (+{total_count - 1} queued)" if total_count > 1 else ""
        _safe_print(f"Playing online: {started['display']}{extra}")
    return 0


def cmd__append_online(args) -> int:
    raw = getattr(args, "items_json", None)
    if raw is None:
        if hasattr(sys.stdin, "buffer"):
            raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        else:
            raw = sys.stdin.read()
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return 1
    expected_gen = parsed.get("gen") if isinstance(parsed, dict) else None
    items = parsed.get("items") if isinstance(parsed, dict) else parsed
    if not isinstance(items, list):
        return 1
    for item in items:
        if expected_gen is not None and _read_playback_gen() != expected_gen:
            break
        if not isinstance(item, dict) or not item.get("watch_url"):
            continue
        try:
            extracted = _extract_online_stream_with_fallbacks(item)
        except Exception:
            if expected_gen is not None and _read_playback_gen() != expected_gen:
                break
            try:
                extracted = _download_fallback_audio(item)
            except Exception:
                continue
        if expected_gen is not None and _read_playback_gen() != expected_gen:
            break
        client = MPVClient(timeout=0.8)
        if not client.connect():
            client.close()
            break
        try:
            if (expected_gen is not None and _read_playback_gen() != expected_gen) or bool(client.get("idle-active", True)):
                break
            client.command("loadfile", extracted["stream_url"], "append-play", -1, _build_online_loadfile_options(extracted))
        except MusicError:
            pass
        finally:
            client.close()
    return 0


def _online_query_from_play_args(args) -> str:
    parts: list[str] = []
    if getattr(args, "track", None):
        parts.append(str(args.track).strip())
    for attr in ("search", "artist", "album", "genre", "mood"):
        for val in getattr(args, attr, None) or []:
            parts.append(str(val).strip())
    return " ".join(p for p in parts if p)


def _opt_arg_list(value) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else None
    items = [str(v).strip() for v in value if v is not None and str(v).strip()]
    return items or None


def _execute_play(args, *, background_lyrics: bool = False) -> tuple[dict, str]:
    append = bool(getattr(args, "append", False))
    try:
        selected, meta = select_tracks(args)
        if not getattr(args, "dry_run", False):
            selected = [t for t in selected if Path(str(t.get("path") or "")).is_file()]
            if not selected:
                raise MusicError("No playable local files found on disk", code=2, reason="file_missing")
    except MusicError as exc:
        if getattr(args, "online", False) and not getattr(args, "dry_run", False) and exc.code == 2:
            fallback_query = _online_query_from_play_args(args)
            if fallback_query:
                limit = args.limit if args.limit and args.limit > 0 else (1 if getattr(args, "track", None) or getattr(args, "search", None) else 3)
                started, total_count = _play_online([fallback_query], count=limit, append=append)
                payload = {
                    "ok": True,
                    "source": "online",
                    "playing": True,
                    "title": started.get("title"),
                    "artist": started.get("artist"),
                    "display": started.get("display"),
                    "duration": number(started.get("duration")),
                    "watch_url": started.get("watch_url"),
                    "queued_count": total_count,
                }
                extra = f" (+{total_count - 1} queued)" if total_count > 1 else ""
                return payload, f"Playing online: {started['display']}{extra}"
        raise

    payload = selection_payload(selected, meta, dry_run=bool(getattr(args, "dry_run", False)))
    if getattr(args, "dry_run", False):
        return payload, describe_selection(selected, meta, True)

    if not append:
        _bump_playback_gen()
    client = mpv_client()
    started_track = None
    active_path = None
    idle_active = True
    pre_synced_key = None
    try:
        if selected:
            # Populate the active local track's DIWLC 1 cache before loadlist/playback
            # so Dynamic Island does not race ahead to SMTC/LRCLIB on first play.
            _sync_dynamic_island_lyrics_best_effort(
                [selected[0]],
                active_track=selected[0],
                background_rest=False,
            )
            pre_synced_key = path_key(selected[0].get("path"))
        if append:
            for t in selected:
                client.command("loadfile", t["path"], "append-play")
            client.set("pause", False)
            queue_count = int(client.get("playlist-count", 0) or 0)
            active_path = client.get("path", None)
            idle_active = bool(client.get("idle-active", True))
        else:
            write_queue(selected)
            client.command("loadlist", str(QUEUE_FILE), "replace")
            client.set("pause", False)
            selected_by_path = path_map(selected)
            deadline = time.monotonic() + 2.5
            queue_count = 0
            while time.monotonic() < deadline:
                queue_count = int(client.get("playlist-count", 0) or 0)
                active_path = client.get("path", None)
                candidate = selected_by_path.get(path_key(active_path))
                if (
                    queue_count == len(selected)
                    and candidate
                    and not client.get("pause", True)
                    and client.get("time-pos", None) is not None
                ):
                    started_track = candidate
                    break
                time.sleep(0.05)
            if not started_track:
                raise MusicError("mpv did not start the requested queue", code=2, reason="playback_error")
            payload["active_track"] = track_summary(started_track)
    finally:
        client.close()

    if queue_count == 0:
        raise MusicError("mpv did not load the queue", reason="playback_error")
    if append and (not active_path or idle_active):
        raise MusicError("mpv loaded the queue but could not start playback", code=2, reason="playback_error")
    active = started_track or selected[0]
    already_synced = bool(pre_synced_key) and path_key(active.get("path")) == pre_synced_key
    if (background_lyrics and len(selected) > 1) or not already_synced:
        _sync_dynamic_island_lyrics_best_effort(
            selected,
            active_track=active,
            background_rest=background_lyrics,
            sync_active=not already_synced,
        )
    payload["queue_count"] = queue_count
    return payload, describe_selection(selected, meta, False)


def play_local_inprocess(
    *,
    path=None,
    search=None,
    artist=None,
    genre=None,
    mood=None,
    playlist=None,
    shuffle: bool = False,
    limit: int | None = None,
    append: bool = False,
) -> dict:
    """Select and play local tracks in-process without spawning a CLI subprocess."""
    effective_limit = (DEFAULT_SHUFFLE_LIMIT if shuffle else DEFAULT_LIMIT) if limit is None else limit
    ns = argparse.Namespace(
        path=_opt_arg_list(path),
        search=_opt_arg_list(search),
        artist=_opt_arg_list(artist),
        genre=_opt_arg_list(genre),
        mood=_opt_arg_list(mood),
        playlist=playlist,
        track=None,
        album=None,
        shuffle=shuffle,
        limit=effective_limit,
        dry_run=False,
        online=False,
        append=append,
    )
    payload, _ = _execute_play(ns, background_lyrics=True)
    return payload


def cmd_play(args) -> int:
    payload, human_text = _execute_play(args, background_lyrics=False)
    if args.json:
        as_json(payload)
    else:
        _safe_print(human_text)
    return 0


def cmd_enqueue(args) -> int:
    queries = [q.strip() for q in args.queries if q and q.strip()]
    if not queries:
        raise MusicError("enqueue needs at least one query", code=2)
    if args.online:
        started, total_count = _play_online(queries, count=1, append=True)
        payload = {"ok": True, "action": "enqueue", "source": "online", "queued_count": total_count, "display": started.get("display")}
        if args.json:
            as_json(payload)
        else:
            _safe_print(f"Queued online: {started.get('display')}")
        return 0

    _, tracks = load_library()
    matched: list[dict] = []
    for q in queries:
        hits = [t for t in tracks if track_matches(t, [], [], [], [], [q]) and Path(str(t.get("path") or "")).is_file()]
        if hits:
            matched.append(hits[0])
    if not matched:
        started, total_count = _play_online(queries, count=1, append=True)
        payload = {"ok": True, "action": "enqueue", "source": "online", "queued_count": total_count, "display": started.get("display")}
        if args.json:
            as_json(payload)
        else:
            _safe_print(f"Queued online: {started.get('display')}")
        return 0

    client = mpv_client()
    try:
        for t in matched:
            client.command("loadfile", t["path"], "append-play")
        client.set("pause", False)
        qcount = int(client.get("playlist-count", 0) or 0)
    finally:
        client.close()
    _sync_dynamic_island_lyrics_best_effort(matched)
    payload = {"ok": True, "action": "enqueue", "source": "local", "queued_count": len(matched), "queue_count": qcount, "tracks": [track_summary(t) for t in matched]}
    if args.json:
        as_json(payload)
    else:
        print(f"Queued {len(matched)} track(s)")
    return 0


def _require_playing(client: MPVClient) -> str:
    path = client.get("path", None)
    if not path:
        raise MusicError("Nothing is playing", code=2)
    return path


def cmd_pause(args) -> int:
    client = mpv_client()
    try:
        _require_playing(client)
        client.set("pause", True)
    finally:
        client.close()
    if args.json:
        as_json({"ok": True, "action": "pause", "paused": True})
    else:
        print("Paused")
    return 0


def cmd_resume(args) -> int:
    client = mpv_client()
    try:
        _require_playing(client)
        client.set("pause", False)
    finally:
        client.close()
    if args.json:
        as_json({"ok": True, "action": "resume", "paused": False})
    else:
        print("Resumed")
    return 0


def cmd_toggle(args) -> int:
    client = mpv_client()
    try:
        _require_playing(client)
        paused = bool(client.get("pause", False))
        client.set("pause", not paused)
        new_state = not paused
    finally:
        client.close()
    if args.json:
        as_json({"ok": True, "action": "toggle", "paused": new_state})
    else:
        print("Paused" if new_state else "Resumed")
    return 0


def _skip(direction: str) -> None:
    client = mpv_client()
    try:
        count = int(client.get("playlist-count", 0) or 0)
        if count == 0:
            raise MusicError("The queue is empty", code=2)
        client.command("playlist-next" if direction == "next" else "playlist-prev")
    finally:
        client.close()


def cmd_next(args) -> int:
    _skip("next")
    if args.json:
        as_json({"ok": True, "action": "next"})
    else:
        print("Skipped to next track")
    return 0


def cmd_previous(args) -> int:
    _skip("previous")
    if args.json:
        as_json({"ok": True, "action": "previous"})
    else:
        print("Skipped to previous track")
    return 0


def cmd_stop(args) -> int:
    _bump_playback_gen()
    _cleanup_online_cache()
    client = mpv_client(start=False)
    if not client.connect():
        if args.json:
            as_json({"ok": True, "action": "stop", "playing": False, "paused": False, "queue_count": 0})
        else:
            print("Already stopped")
        return 0
    try:
        client.command("stop")
        try:
            client.command("playlist-clear")
        except MusicError:
            pass
        try:
            client.set("pause", False)
        except MusicError:
            pass
    finally:
        client.close()
    if args.json:
        as_json({"ok": True, "action": "stop", "playing": False, "paused": False, "queue_count": 0})
    else:
        print("Stopped; queue cleared")
    return 0


def _is_mpv_loop_enabled(value) -> bool:
    if value is True:
        return True
    if value in (None, False, "", 0, "0"):
        return False
    text = str(value).strip().casefold()
    if text in {"inf", "force", "yes", "true"}:
        return True
    if text in {"no", "false", "off"}:
        return False
    try:
        return float(text) > 0
    except ValueError:
        return False


def _normalize_loop_mode(mode: str | None) -> str:
    raw = (mode or "toggle").strip().casefold()
    aliases = {
        "track": "track",
        "one": "track",
        "single": "track",
        "song": "track",
        "file": "track",
        "playlist": "playlist",
        "queue": "playlist",
        "all": "playlist",
        "off": "off",
        "none": "off",
        "disable": "off",
        "disabled": "off",
        "false": "off",
        "toggle": "toggle",
    }
    normalized = aliases.get(raw)
    if normalized is None:
        raise MusicError(f"Unknown loop mode {mode!r}. Expected track, playlist, off, or toggle", code=2)
    return normalized


def control_loop_inprocess(mode: str = "toggle") -> dict:
    """Control mpv's loop-file and loop-playlist properties in-process."""
    target = _normalize_loop_mode(mode)
    client = mpv_client()
    try:
        if target == "toggle":
            cur_file = _is_mpv_loop_enabled(client.get("loop-file", "no"))
            cur_playlist = _is_mpv_loop_enabled(client.get("loop-playlist", "no"))
            target = "off" if (cur_file or cur_playlist) else "track"

        if target == "track":
            client.set("loop-file", "inf")
            client.set("loop-playlist", "no")
            loop_file, loop_playlist = True, False
            reply = "Looping the current track."
        elif target == "playlist":
            client.set("loop-file", "no")
            client.set("loop-playlist", "inf")
            loop_file, loop_playlist = False, True
            reply = "Looping the current playlist."
        else:
            client.set("loop-file", "no")
            client.set("loop-playlist", "no")
            loop_file, loop_playlist = False, False
            reply = "Looping turned off."
    finally:
        client.close()

    return {
        "ok": True,
        "action": "loop",
        "mode": target,
        "loop_file": loop_file,
        "loop_playlist": loop_playlist,
        "reply": reply,
    }


def cmd_loop(args) -> int:
    payload = control_loop_inprocess(getattr(args, "mode", "toggle"))
    if args.json:
        as_json(payload)
    else:
        _safe_print(payload["reply"])
    return 0


def cmd_shuffle(args) -> int:
    client = mpv_client()
    try:
        count = int(client.get("playlist-count", 0) or 0)
        if count == 0:
            raise MusicError("The queue is empty", code=2)
        client.command("playlist-shuffle")
    finally:
        client.close()
    if args.json:
        as_json({"ok": True, "action": "shuffle", "queue_count": count})
    else:
        print(f"Shuffled {count} queued track{'' if count == 1 else 's'}")
    return 0


_VOLUME_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")


def cmd_volume(args) -> int:
    client = mpv_client()
    try:
        current = float(client.get("volume", MPV_VOLUME) or MPV_VOLUME)
        if args.value is None:
            new_volume = current
        else:
            delta = args.value.strip()
            if not _VOLUME_RE.match(delta):
                raise MusicError(f"Invalid volume: {args.value!r}", code=2)
            amount = float(delta)
            new_volume = max(0.0, min(100.0, (current + amount) if delta[0] in "+-" else amount))
            client.set("volume", new_volume)
    finally:
        client.close()
    shown = number(new_volume)
    if args.json:
        as_json({"ok": True, "volume": shown})
    else:
        print(f"Volume: {shown}%")
    return 0


def cmd_seek(args) -> int:
    client = mpv_client()
    try:
        _require_playing(client)
        current = client.get("time-pos", None)
        duration = client.get("duration", None)
        if args.value is None:
            position = current
        else:
            raw = args.value.strip()
            if not _VOLUME_RE.match(raw):
                raise MusicError(f"Invalid seek amount: {args.value!r}", code=2)
            client.command("seek", float(raw), "relative" if raw[0] in "+-" else "absolute")
            position = client.get("time-pos", None)
    finally:
        client.close()
    if args.json:
        as_json({"ok": True, "position": number(position), "duration": number(duration), "position_text": format_time(position), "duration_text": format_time(duration)})
    else:
        print(f"{format_time(position)} / {format_time(duration)}")
    return 0


def cmd_status(args) -> int:
    status = get_status()
    if args.json:
        as_json(status)
    else:
        _safe_print(status_line(status))
    return 0


def cmd_now(args) -> int:
    status = get_status()
    if status.get("mpv") and (status.get("artist") or status.get("title")):
        artist = status.get("artist") or "Unknown artist"
        title = status.get("title") or ""
        text = f"{artist} — {title}" if title else artist
    else:
        text = "Nothing playing"
    if args.json:
        payload = dict(status)
        payload["now"] = text
        as_json(payload)
    else:
        _safe_print(text)
    return 0


def cmd_queue(args) -> int:
    queue = get_queue()
    if args.json:
        as_json(queue)
    elif not queue:
        _safe_print("Queue is empty")
    else:
        for item in queue:
            _safe_print(f"{item['index']}. {item['artist']} - {item['title']}")
    return 0


def cmd_genres(args) -> int:
    _, tracks = load_library()
    counts = Counter(t.get("canonical_genre") for t in tracks if t.get("canonical_genre"))
    items = [{"slug": slug, "label": GENRE_LABELS.get(slug, slug), "count": int(cnt)} for slug, cnt in counts.most_common()]
    if args.json:
        as_json({"ok": True, "genres": items, "total": len(tracks)})
    else:
        _safe_print("Genres: " + ", ".join(f"{i['label']} ({i['count']})" for i in items))
    return 0


def cmd_moods(args) -> int:
    _, tracks = load_library()
    counts = Counter(m for t in tracks for m in (t.get("moods") or []))
    if args.json:
        as_json({"ok": True, "moods": MOODS, "counts": {m: int(counts.get(m, 0)) for m in MOODS}, "total": len(tracks)})
    else:
        _safe_print("Moods: " + ", ".join(f"{m} ({counts.get(m, 0)})" for m in MOODS))
    return 0


def cmd_playlists(args) -> int:
    names = playlist_names()
    if args.json:
        as_json({"ok": True, "playlists": names})
    else:
        _safe_print("Playlists: " + (", ".join(names) if names else "(none)"))
    return 0


def cmd_find(args) -> int:
    matches = find_tracks(args.query, limit=args.limit)
    if args.json:
        as_json({"ok": True, "query": args.query, "matches": matches})
    elif not matches:
        _safe_print("No matching tracks")
    else:
        for m in matches:
            _safe_print(f"{m['score']:.3f}  {m['artist']} - {m['title']}  ({m['album']})")
    return 0


def cmd_sync_lyrics(args) -> int:
    import lyrics_sync_win

    _, tracks = load_library()
    result = lyrics_sync_win.sync_tracks_lyrics(
        tracks,
        cache_dir=getattr(args, "cache_dir", None),
        force=bool(getattr(args, "force", False)),
        purge_deezer=True,
    )
    if args.json:
        as_json(result)
    else:
        _safe_print(
            f"Synced local lyrics for Dynamic Island: {result['written']} written "
            f"({result['synced_written']} synced, {result['plain_written']} plain), "
            f"{result['up_to_date']} up-to-date, {result['no_lyrics']} without lyrics, "
            f"{result['purged_deezer']} poisoned Deezer entries removed."
        )
    return 0


def cmd_tastes(args) -> int:
    """Summarize the local FLAC library's top genres, moods, and artists."""
    _, tracks = load_library()
    genres = Counter(t.get("canonical_genre") for t in tracks if t.get("canonical_genre"))
    moods = Counter(m for t in tracks for m in (t.get("moods") or []))
    artists = Counter(t.get("artist") for t in tracks if t.get("artist"))
    payload = {
        "ok": True,
        "total_tracks": len(tracks),
        "top_genres": [{"genre": g, "label": GENRE_LABELS.get(g, g), "count": c} for g, c in genres.most_common(8)],
        "top_moods": [{"mood": m, "count": c} for m, c in moods.most_common(8)],
        "top_artists": [{"artist": a, "count": c} for a, c in artists.most_common(15)],
    }
    if args.json:
        as_json(payload)
    else:
        _safe_print(f"Library: {len(tracks)} tracks")
        _safe_print("Top genres: " + ", ".join(f"{x['label']} ({x['count']})" for x in payload["top_genres"]))
        _safe_print("Top moods: " + ", ".join(f"{x['mood']} ({x['count']})" for x in payload["top_moods"]))
        _safe_print("Top artists: " + ", ".join(f"{x['artist']} ({x['count']})" for x in payload["top_artists"][:10]))
    return 0


def _non_negative_int(value: str) -> int:
    result = int(value)
    if result < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return result


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON")

    parser = MusicArgumentParser(prog="music_win", description="Windows FLAC + YouTube Music controller via mpv Named Pipe IPC.")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    sub = parser.add_subparsers(
        dest="command",
        metavar="COMMAND",
        parser_class=lambda *a, **kw: MusicArgumentParser(*a, _json_parent=parser, **kw),
    )

    play = sub.add_parser("play", parents=[common], help="select and play local tracks")
    play.add_argument("--mood", action="append")
    play.add_argument("--genre", action="append")
    play.add_argument("--artist", action="append")
    play.add_argument("--album", action="append")
    play.add_argument("--search", action="append")
    play.add_argument("--playlist")
    play.add_argument("--track")
    play.add_argument("--path", action="append", default=None)
    play.add_argument("--limit", type=_non_negative_int, default=None)
    shuffle = play.add_mutually_exclusive_group()
    shuffle.add_argument("--shuffle", dest="shuffle", action="store_true", default=None)
    shuffle.add_argument("--no-shuffle", dest="shuffle", action="store_false")
    play.add_argument("--dry-run", action="store_true")
    play.add_argument("--online", action="store_true")
    play.add_argument("--append", action="store_true")

    find_p = sub.add_parser("find", parents=[common], help="fuzzy search the local music library")
    find_p.add_argument("query")
    find_p.add_argument("--limit", type=int, default=8)

    online = sub.add_parser("online", parents=[common], help="play or queue tracks from YouTube Music")
    online.add_argument("queries", nargs="+")
    online.add_argument("--count", type=int, default=1)
    online.add_argument("--append", action="store_true")
    online.add_argument("--queue", action="store_true")

    enqueue = sub.add_parser("enqueue", parents=[common], help="append matching local or online tracks to queue")
    enqueue.add_argument("queries", nargs="+")
    enqueue.add_argument("--online", action="store_true")

    internal_append = sub.add_parser("_append-online", parents=[common])
    internal_append.add_argument("items_json", nargs="?")

    for name in ("pause", "resume", "toggle", "next", "previous", "stop", "clear", "shuffle", "status", "now", "queue", "genres", "moods", "playlists", "tastes"):
        sub.add_parser(name, parents=[common])

    vol = sub.add_parser("volume", parents=[common])
    vol.add_argument("value", nargs="?")
    seek = sub.add_parser("seek", parents=[common])
    seek.add_argument("value", nargs="?")
    loop_p = sub.add_parser("loop", aliases=["repeat"], parents=[common], help="loop track, playlist, off, or toggle")
    loop_p.add_argument("mode", nargs="?", default="toggle")
    sync_lyr = sub.add_parser("sync-lyrics", parents=[common], help="sync embedded/local lyrics to Dynamic Island cache")
    sync_lyr.add_argument("--force", action="store_true")
    sync_lyr.add_argument("--cache-dir", default=None)

    return parser


def _log_unexpected_exception(exc: Exception, argv_list: list[str]) -> Path | None:
    log_path = RUNTIME_DIR / "music-win.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        tb = traceback.format_exc()
        entry = f"[{timestamp}] argv={argv_list!r} error={type(exc).__name__}: {exc}\n{tb}\n"
        with log_path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(entry)
        return log_path
    except OSError:
        return None


def main(argv=None) -> int:
    raw_argv = sys.argv[1:] if argv is None else [str(a) for a in argv]
    json_mode = "--json" in raw_argv
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        json_mode = bool(getattr(args, "json", False)) or json_mode
        args.json = json_mode
        if args.command is None:
            parser.print_help()
            return 0
        handlers = {
            "play": cmd_play,
            "find": cmd_find,
            "online": cmd_online,
            "enqueue": cmd_enqueue,
            "_append-online": cmd__append_online,
            "pause": cmd_pause,
            "resume": cmd_resume,
            "toggle": cmd_toggle,
            "next": cmd_next,
            "previous": cmd_previous,
            "stop": cmd_stop,
            "clear": cmd_stop,
            "shuffle": cmd_shuffle,
            "loop": cmd_loop,
            "repeat": cmd_loop,
            "status": cmd_status,
            "now": cmd_now,
            "queue": cmd_queue,
            "genres": cmd_genres,
            "moods": cmd_moods,
            "playlists": cmd_playlists,
            "tastes": cmd_tastes,
            "volume": cmd_volume,
            "seek": cmd_seek,
            "sync-lyrics": cmd_sync_lyrics,
        }
        return handlers[args.command](args) or 0
    except MusicError as exc:
        if json_mode:
            as_json({"ok": False, "error": exc.message})
        else:
            _safe_print(f"music_win: {exc.message}", file=sys.stderr)
        return exc.code
    except Exception as exc:
        _log_unexpected_exception(exc, raw_argv)
        msg = "The music command could not finish."
        if json_mode:
            as_json({"ok": False, "error": msg})
        else:
            _safe_print(f"music_win: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
