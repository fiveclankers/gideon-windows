#!/usr/bin/env python3
"""Sync embedded audio lyrics and .lrc sidecars into Windhawk Dynamic Island's cache.

Windhawk's Dynamic Island for Windows reads track metadata from Windows SMTC
(which has no lyrics or file-path field) and looks up lyrics first in its disk
cache (``DIWLC 1`` ``.lrc`` files keyed by 64-bit FNV-1a hashes of normalized
``artist|title`` and ``artist|title|album|durationSec``) before querying LRCLIB.

By populating that cache directly from the user's embedded FLAC/audio tags and
``.lrc`` sidecars, local playback immediately gets the user's curated lyrics
(including stripping enhanced-LRC inline ``<mm:ss.xx>`` word timestamps cleanly
into Dynamic Island's line-synced format) with zero network latency.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Iterable

DEFAULT_DYNAMIC_ISLAND_LYRICS_DIR = Path(
    r"C:\ProgramData\Windhawk\Engine\ModsWritable\mod-storage\dynamic-island-for-windows\lyrics"
)
DEFAULT_WINDHAWK_MODS_SOURCE_DIR = Path(r"C:\ProgramData\Windhawk\ModsSource")
DYNAMIC_ISLAND_MOD_SOURCE_FILENAME = "dynamic-island-for-windows.wh.cpp"
DYNAMIC_ISLAND_MOD_REG_PATH = r"SOFTWARE\Windhawk\Engine\Mods\dynamic-island-for-windows"
CACHE_REFRESH_AFTER_SEC = 30 * 24 * 3600  # refresh well ahead of Dynamic Island's 90-day TTL
GIDEON_SOURCE_TAG = "gideon-local"

_LRC_TS_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_LRC_OFFSET_RE = re.compile(r"^\[offset\s*:\s*([+-]?\d+)\s*\]$", re.IGNORECASE)
_LRC_META_LINE_RE = re.compile(
    r"^\[(?:ar|ti|al|au|by|re|ve|length|copyright|id|la|tool|offset)\s*:[^\]]*\]$",
    re.IGNORECASE,
)
_INLINE_WORD_TS_RE = re.compile(r"<\d{1,3}:\d{2}(?:[.:]\d{1,3})?>")


@dataclass(frozen=True)
class LyricsKeys:
    duration_sec: int
    loose: str
    full: str
    loose_hash: int
    full_hash: int

    @property
    def filename(self) -> str:
        return f"{self.loose_hash:016x}-{self.full_hash:016x}.lrc"


@dataclass(frozen=True)
class ParsedLyrics:
    synced: bool
    has_word_sync: bool
    lines: tuple[tuple[int, str], ...]
    source_kind: str  # "embedded" or "sidecar"

    @property
    def non_empty_count(self) -> int:
        return sum(1 for _, text in self.lines if text.strip())

    def rank(self) -> tuple[int, int, int, int]:
        # Prefer synced lyrics first; within the same sync tier prefer an explicit
        # adjacent .lrc sidecar over embedded tags so curated local sidecars win.
        return (
            1 if self.synced else 0,
            1 if self.source_kind == "sidecar" else 0,
            1 if self.has_word_sync else 0,
            self.non_empty_count,
        )


def resolve_cache_dir(cache_dir: Path | str | None = None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir)
    env_dir = os.environ.get("GIDEON_DYNAMIC_ISLAND_LYRICS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return DEFAULT_DYNAMIC_ISLAND_LYRICS_DIR


def normalize_part(text: str | None) -> str:
    """Match Dynamic Island's LyricsCache::NormalizePart exactly."""
    out: list[str] = []
    pending_space = False
    for ch in str(text or ""):
        if ch.isspace() or ch == "|":
            pending_space = bool(out)
            continue
        if pending_space:
            out.append(" ")
            pending_space = False
        out.append(ch.lower())
    return "".join(out)


def fnv1a_64(text: str) -> int:
    """64-bit FNV-1a over UTF-8 bytes, matching LyricsCache::Fnv1a64."""
    h = 14695981039346656037
    for b in text.encode("utf-8"):
        h ^= b
        h = (h * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return h


def build_keys(
    title: str,
    artist: str,
    album: str = "",
    duration_sec: float | int | None = None,
) -> LyricsKeys:
    dur = 0
    if duration_sec is not None:
        try:
            d = float(duration_sec)
            if math.isfinite(d) and d > 0:
                dur = int(d + 0.5)
        except (TypeError, ValueError):
            dur = 0
    loose = f"{normalize_part(artist)}|{normalize_part(title)}"
    full = f"{loose}|{normalize_part(album)}|{dur}"
    return LyricsKeys(
        duration_sec=dur,
        loose=loose,
        full=full,
        loose_hash=fnv1a_64(loose),
        full_hash=fnv1a_64(full),
    )


def _single_line(text: str) -> str:
    return text.replace("\r", "").replace("\n", " ")


def _clean_lyric_text(raw: str) -> str:
    cleaned = _INLINE_WORD_TS_RE.sub("", raw)
    cleaned = cleaned.replace("\x00", "").replace("\r", "").replace("\n", " ").replace("\t", " ")
    cleaned = re.sub(r"[ ]{2,}", " ", cleaned).strip()
    return cleaned


def _parse_ts_ms(minutes_s: str, seconds_s: str, frac_s: str | None) -> int:
    mins = int(minutes_s)
    secs = int(seconds_s)
    if not frac_s:
        ms = 0
    elif len(frac_s) == 1:
        ms = int(frac_s) * 100
    elif len(frac_s) == 2:
        ms = int(frac_s) * 10
    else:
        ms = int(frac_s[:3])
    return mins * 60000 + secs * 1000 + ms


def parse_lyrics_text(raw_text: str | None, *, source_kind: str = "embedded") -> ParsedLyrics | None:
    if not raw_text:
        return None
    text = str(raw_text).lstrip("\ufeff").replace("\x00", "")
    if not text.strip():
        return None

    has_word_sync = bool(_INLINE_WORD_TS_RE.search(text))
    offset_ms = 0
    raw_synced_entries: list[tuple[int, int, str]] = []
    plain_lines: list[tuple[int, str]] = []

    for seq, raw_line in enumerate(text.splitlines()):
        stripped = raw_line.strip()
        if not stripped:
            continue
        off_match = _LRC_OFFSET_RE.match(stripped)
        if off_match:
            try:
                offset_ms = int(off_match.group(1))
            except ValueError:
                pass
            continue
        if _LRC_META_LINE_RE.match(stripped):
            continue

        matches = list(_LRC_TS_RE.finditer(stripped))
        if matches and matches[0].start() == 0:
            # Consume consecutive leading [mm:ss.xx] tags on this line.
            end_pos = 0
            ts_list: list[int] = []
            for m in matches:
                if m.start() != end_pos:
                    break
                ts_list.append(_parse_ts_ms(m.group(1), m.group(2), m.group(3)))
                end_pos = m.end()
            if ts_list:
                body = _clean_lyric_text(stripped[end_pos:])
                for ts in ts_list:
                    raw_synced_entries.append((ts, seq, body))
                continue

        cleaned_plain = _clean_lyric_text(stripped)
        if cleaned_plain:
            plain_lines.append((-1, cleaned_plain))

    if raw_synced_entries:
        # Apply global [offset:+/-ms] after scanning the whole file so an offset tag
        # placed at the bottom shifts every timestamp consistently. Standard LRC:
        # positive offset moves lyrics earlier (ts - offset), negative moves later (ts + |offset|).
        synced_entries = [(max(0, ts - offset_ms), seq, body) for ts, seq, body in raw_synced_entries]
        synced_entries.sort(key=lambda item: (item[0], item[1]))
        # Drop leading empty instrumental markers at t=0 and collapse consecutive empty lines.
        normalized: list[tuple[int, str]] = []
        for ts, _, body in synced_entries:
            if not body:
                if not normalized or not normalized[-1][1]:
                    continue
            normalized.append((ts, body))
        if any(body for _, body in normalized):
            return ParsedLyrics(
                synced=True,
                has_word_sync=has_word_sync,
                lines=tuple(normalized),
                source_kind=source_kind,
            )

    if plain_lines:
        return ParsedLyrics(
            synced=False,
            has_word_sync=False,
            lines=tuple(plain_lines),
            source_kind=source_kind,
        )
    return None


def _tag_first_str(tags: Any, *keys: str) -> str:
    if not tags or not hasattr(tags, "items"):
        return ""
    lowered: dict[str, Any] = {}
    for k, v in tags.items():
        kl = str(k).casefold()
        if kl not in lowered:
            lowered[kl] = v
    for wanted in keys:
        val = lowered.get(wanted.casefold())
        if val is None:
            continue
        if isinstance(val, (list, tuple)):
            for item in val:
                s = _tag_value_to_str(item)
                if s:
                    return s
        else:
            s = _tag_value_to_str(val)
            if s:
                return s
    return ""


def _tag_value_to_str(val: Any) -> str:
    if val is None:
        return ""
    if hasattr(val, "text"):
        inner = getattr(val, "text")
        if isinstance(inner, (list, tuple)):
            return "\n".join(_tag_value_to_str(x) for x in inner if x is not None).strip()
        return _tag_value_to_str(inner)
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", errors="replace").replace("\x00", "").strip()
    return str(val).replace("\x00", "").strip()


def _format_lrc_timestamp(ms: int) -> str:
    total_ms = max(0, int(ms))
    mins, rem = divmod(total_ms, 60000)
    secs, frac_ms = divmod(rem, 1000)
    if frac_ms % 10 == 0:
        return f"[{mins:02d}:{secs:02d}.{frac_ms // 10:02d}]"
    return f"[{mins:02d}:{secs:02d}.{frac_ms:03d}]"


def _extract_sylt_frame_lrc(frame: Any) -> str:
    """Convert a mutagen ID3 SYLT frame (format==2 milliseconds) into LRC text."""
    if frame is None or getattr(frame, "format", None) != 2:
        return ""
    entries = getattr(frame, "text", None)
    if not isinstance(entries, (list, tuple)):
        return ""
    lrc_lines: list[str] = []
    for entry in entries:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        raw_text, raw_ts = entry[0], entry[1]
        if isinstance(raw_ts, bool):
            continue
        try:
            ts_val = float(raw_ts)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(ts_val) or ts_val < 0:
            continue
        if isinstance(raw_text, (bytes, bytearray)):
            text = bytes(raw_text).decode("utf-8", errors="replace")
        else:
            text = str(raw_text) if raw_text is not None else ""
        cleaned = _single_line(text.replace("\x00", "")).strip()
        if not cleaned:
            continue
        lrc_lines.append(f"{_format_lrc_timestamp(int(round(ts_val)))} {cleaned}")
    return "\n".join(lrc_lines)


def _extract_embedded_lyrics_candidates(mf: Any) -> list[str]:
    tags = getattr(mf, "tags", None)
    if not tags or not hasattr(tags, "items"):
        return []

    out: list[str] = []
    seen: set[str] = set()

    def _add_text(txt: str) -> None:
        if txt and txt not in seen:
            seen.add(txt)
            out.append(txt)

    def _add_val(val: Any) -> None:
        if val is None:
            return
        if isinstance(val, (list, tuple)):
            for item in val:
                _add_val(item)
            return
        _add_text(_tag_value_to_str(val))

    def _add_sylt(val: Any) -> None:
        if val is None:
            return
        if isinstance(val, (list, tuple)):
            for item in val:
                _add_sylt(item)
            return
        _add_text(_extract_sylt_frame_lrc(val))

    lowered: dict[str, list[Any]] = {}
    for k, v in tags.items():
        lowered.setdefault(str(k).casefold(), []).append(v)

    for wanted in ("lyrics", "syncedlyrics", "unsyncedlyrics", "©lyr"):
        for v in lowered.get(wanted, ()):
            _add_val(v)

    # ID3 USLT/SYLT frames (e.g. MP3 files) and variant lyrics tags.
    for k, v in tags.items():
        kl = str(k).casefold()
        if kl.startswith("sylt"):
            _add_sylt(v)
        elif kl.startswith(("uslt", "lyrics")):
            _add_val(v)
    return out


def _extract_embedded_lyrics(mf: Any) -> str:
    candidates = _extract_embedded_lyrics_candidates(mf)
    return candidates[0] if candidates else ""


def _read_sidecar_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _find_sidecar_lrc(audio_path: Path) -> Path | None:
    for candidate in (audio_path.with_suffix(".lrc"), Path(f"{audio_path}.lrc")):
        if candidate.is_file():
            return candidate
    return None


def extract_track_lyrics_and_meta(
    audio_path: Path | str,
    fallback_meta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], ParsedLyrics | None, float]:
    """Read SMTC-matching metadata and best local lyrics from an audio file + sidecar."""
    p = Path(audio_path)
    fb = fallback_meta or {}
    title = str(fb.get("title") or "").strip()
    artist = str(fb.get("artist") or "").strip()
    album = str(fb.get("album") or "").strip()
    duration = fb.get("length_sec") or fb.get("duration")

    latest_mtime = 0.0
    try:
        latest_mtime = max(latest_mtime, p.stat().st_mtime)
    except OSError:
        pass

    embedded_candidates: list[str] = []
    try:
        import mutagen

        mf = mutagen.File(str(p))
        if mf is not None:
            tags = getattr(mf, "tags", None)
            # Prefer the file's actual tags because mpv's win32-smtc publishes those directly.
            t_title = _tag_first_str(tags, "title", "tit2", "©nam")
            t_artist = _tag_first_str(tags, "artist", "tpe1", "©art")
            t_album = _tag_first_str(tags, "album", "talb", "©alb")
            if t_title:
                title = t_title
            if t_artist:
                artist = t_artist
            if t_album:
                album = t_album
            info = getattr(mf, "info", None)
            if info is not None and getattr(info, "length", None):
                duration = float(info.length)
            embedded_candidates = _extract_embedded_lyrics_candidates(mf)
    except Exception:
        pass

    if not title:
        title = re.sub(r"^\d+[\s.\-_]+", "", p.stem).strip() or p.stem

    candidates: list[ParsedLyrics] = []
    for emb_raw in embedded_candidates:
        parsed_emb = parse_lyrics_text(emb_raw, source_kind="embedded")
        if parsed_emb is not None:
            candidates.append(parsed_emb)

    sidecar = _find_sidecar_lrc(p)
    if sidecar is not None:
        try:
            latest_mtime = max(latest_mtime, sidecar.stat().st_mtime)
            sc_raw = _read_sidecar_text(sidecar)
            parsed_sc = parse_lyrics_text(sc_raw, source_kind="sidecar")
            if parsed_sc is not None:
                candidates.append(parsed_sc)
        except OSError:
            pass

    best = max(candidates, key=lambda c: c.rank()) if candidates else None
    meta = {
        "title": title,
        "artist": artist,
        "album": album,
        "duration": duration,
        "path": str(p),
    }
    return meta, best, latest_mtime


def serialize_diwlc_entry(
    keys: LyricsKeys,
    lyrics: ParsedLyrics,
    *,
    title: str,
    artist: str,
    saved_at: int | None = None,
) -> str:
    """Serialize a DIWLC 1 cache file matching Dynamic Island's SerializeEntry."""
    ts = int(time.time()) if saved_at is None else int(saved_at)
    lines = [
        "DIWLC 1",
        f"saved={ts}",
        "status=found",
        f"synced={'1' if lyrics.synced else '0'}",
        f"dur={keys.duration_sec}",
        f"lkey={keys.loose}",
        f"fkey={keys.full}",
        f"title={_single_line(title)}",
        f"artist={_single_line(artist)}",
        f"source={GIDEON_SOURCE_TAG}",
        f"source_kind={lyrics.source_kind}",
        "---",
    ]
    for time_ms, text in lyrics.lines:
        clean = _single_line(text)
        if lyrics.synced:
            lines.append(f"{int(time_ms)}\t{clean}")
        else:
            lines.append(clean)
    return "\n".join(lines) + "\n"


def _read_existing_header(path: Path) -> dict[str, str] | None:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline().rstrip("\r\n")
            if first != "DIWLC 1":
                return None
            hdr: dict[str, str] = {}
            for _ in range(20):
                line = fh.readline()
                if not line:
                    return None
                s = line.rstrip("\r\n")
                if s == "---":
                    return hdr
                if "=" in s:
                    k, v = s.split("=", 1)
                    hdr[k] = v
    except OSError:
        return None
    return None


_ATOMIC_WRITE_LOCK = threading.Lock()


def _atomic_write_utf8_lf(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
    encoded = content.encode("utf-8")
    try:
        with _ATOMIC_WRITE_LOCK:
            tmp.write_bytes(encoded)
            for attempt in range(4):
                try:
                    os.replace(tmp, target)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.015 * (attempt + 1))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def purge_deezer_cache_entries(cache_dir: Path | str | None = None) -> int:
    """Delete poisoned Dynamic Island cache entries created when mpv reported title='Deezer'."""
    directory = resolve_cache_dir(cache_dir)
    if not directory.is_dir():
        return 0
    removed = 0
    for p in directory.glob("*.lrc"):
        hdr = _read_existing_header(p)
        if not hdr:
            continue
        lkey = hdr.get("lkey", "")
        title = hdr.get("title", "").strip().casefold()
        if lkey.endswith("|deezer") or title == "deezer":
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def sync_track_lyrics(
    audio_path: Path | str,
    *,
    fallback_meta: dict[str, Any] | None = None,
    cache_dir: Path | str | None = None,
    force: bool = False,
    now_unix: int | None = None,
) -> dict[str, Any]:
    """Sync one local audio track's best lyrics into Dynamic Island's disk cache."""
    p = Path(audio_path)
    if not p.is_file():
        return {"status": "missing_file", "path": str(p)}

    directory = resolve_cache_dir(cache_dir)
    meta, lyrics, src_mtime = extract_track_lyrics_and_meta(p, fallback_meta=fallback_meta)
    if lyrics is None:
        return {"status": "no_lyrics", "path": str(p), "title": meta["title"], "artist": meta["artist"]}
    if not meta["title"]:
        return {"status": "missing_title", "path": str(p)}

    keys = build_keys(meta["title"], meta["artist"], meta["album"], meta["duration"])
    target = directory / keys.filename
    now = int(time.time()) if now_unix is None else int(now_unix)

    if not force and target.is_file():
        hdr = _read_existing_header(target)
        if (
            hdr
            and hdr.get("fkey") == keys.full
            and hdr.get("source") == GIDEON_SOURCE_TAG
            and hdr.get("synced") == ("1" if lyrics.synced else "0")
            and hdr.get("source_kind", lyrics.source_kind) == lyrics.source_kind
        ):
            try:
                saved = int(hdr.get("saved", "0"))
                target_mtime = target.stat().st_mtime
                if (now - saved) < CACHE_REFRESH_AFTER_SEC and target_mtime >= src_mtime:
                    return {
                        "status": "up_to_date",
                        "path": str(p),
                        "cache_file": str(target),
                        "synced": lyrics.synced,
                        "source_kind": lyrics.source_kind,
                    }
            except (ValueError, OSError):
                pass

    # Remove stale cache entries for the same artist|title with a different album/duration hash
    # so Dynamic Island's exact or loose lookup always picks our fresh local lyrics.
    if directory.is_dir():
        prefix = f"{keys.loose_hash:016x}-"
        for existing in directory.glob(f"{prefix}*.lrc"):
            if existing.name == target.name:
                continue
            ehdr = _read_existing_header(existing)
            if ehdr and ehdr.get("lkey") == keys.loose:
                try:
                    existing.unlink()
                except OSError:
                    pass

    payload = serialize_diwlc_entry(
        keys,
        lyrics,
        title=meta["title"],
        artist=meta["artist"],
        saved_at=now,
    )
    _atomic_write_utf8_lf(target, payload)
    return {
        "status": "written",
        "path": str(p),
        "cache_file": str(target),
        "synced": lyrics.synced,
        "has_word_sync": lyrics.has_word_sync,
        "source_kind": lyrics.source_kind,
        "line_count": len(lyrics.lines),
    }


def sync_tracks_lyrics(
    tracks: Iterable[dict[str, Any] | Path | str],
    *,
    cache_dir: Path | str | None = None,
    force: bool = False,
    purge_deezer: bool = True,
) -> dict[str, Any]:
    """Sync a batch of local tracks into Dynamic Island's disk lyrics cache."""
    directory = resolve_cache_dir(cache_dir)
    purged = purge_deezer_cache_entries(directory) if purge_deezer else 0

    counts = {
        "written": 0,
        "up_to_date": 0,
        "no_lyrics": 0,
        "synced_written": 0,
        "plain_written": 0,
        "errors": 0,
        "purged_deezer": purged,
    }
    now = int(time.time())
    for item in tracks:
        if isinstance(item, dict):
            raw_path = item.get("path")
            fb = item
        else:
            raw_path = item
            fb = None
        if not raw_path:
            continue
        path_str = str(raw_path)
        if path_str.startswith(("http://", "https://")):
            continue
        try:
            res = sync_track_lyrics(
                path_str,
                fallback_meta=fb,
                cache_dir=directory,
                force=force,
                now_unix=now,
            )
        except Exception:
            counts["errors"] += 1
            continue
        st = res.get("status")
        if st == "written":
            counts["written"] += 1
            if res.get("synced"):
                counts["synced_written"] += 1
            else:
                counts["plain_written"] += 1
        elif st == "up_to_date":
            counts["up_to_date"] += 1
        elif st == "no_lyrics":
            counts["no_lyrics"] += 1
        else:
            counts["errors"] += 1

    return {
        "ok": True,
        "cache_dir": str(directory),
        **counts,
    }


def _read_dynamic_island_mod_registry() -> tuple[bool | None, str | None]:
    """Read-only probe of Windhawk's Dynamic Island registry key.

    Returns ``(enabled, version)`` where ``enabled`` is ``True`` when the
    ``Disabled`` DWORD is 0, ``False`` when non-zero, and ``None`` when the
    key/value is unavailable or inaccessible.
    """
    if os.name != "nt":
        return None, None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            DYNAMIC_ISLAND_MOD_REG_PATH,
            0,
            winreg.KEY_READ,
        ) as key:
            enabled: bool | None = None
            version: str | None = None
            try:
                disabled_val, _ = winreg.QueryValueEx(key, "Disabled")
                if isinstance(disabled_val, int):
                    enabled = (disabled_val == 0)
            except OSError:
                enabled = None
            try:
                ver_val, _ = winreg.QueryValueEx(key, "Version")
                if ver_val is not None:
                    ver_s = str(ver_val).strip()
                    if ver_s:
                        version = ver_s
            except OSError:
                version = None
            return enabled, version
    except OSError:
        return None, None


def probe_dynamic_island_lyrics_status(
    cache_dir: Path | str | None = None,
    mods_source_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only diagnostic distinguishing a fresh lyrics cache from a visible island.

    Never modifies Windhawk files, settings, or registry keys.
    """
    directory = resolve_cache_dir(cache_dir)
    source_dir = Path(mods_source_dir) if mods_source_dir is not None else DEFAULT_WINDHAWK_MODS_SOURCE_DIR

    cache_dir_exists = directory.is_dir()
    cached_file_count = 0
    latest_cache_mtime: float | None = None
    if cache_dir_exists:
        try:
            for entry in directory.glob("*.lrc"):
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if not entry.is_file():
                    continue
                cached_file_count += 1
                if latest_cache_mtime is None or st.st_mtime > latest_cache_mtime:
                    latest_cache_mtime = st.st_mtime
        except OSError:
            pass

    mod_source_path = source_dir / DYNAMIC_ISLAND_MOD_SOURCE_FILENAME
    community_mod_installed = mod_source_path.is_file()

    if community_mod_installed:
        community_mod_enabled, community_mod_version = _read_dynamic_island_mod_registry()
    else:
        community_mod_enabled, community_mod_version = None, None

    if not community_mod_installed:
        status = "mod_missing"
        note = (
            "Community dynamic-island-for-windows mod source is not installed; "
            "a fresh lyrics cache alone does not prove a visible island."
        )
    elif community_mod_enabled is False:
        status = "mod_disabled"
        note = (
            "Community dynamic-island-for-windows mod is installed but disabled; "
            "a fresh lyrics cache alone does not prove a visible island."
        )
    elif community_mod_enabled is True:
        status = "mod_enabled"
        note = (
            "Community dynamic-island-for-windows mod is enabled in Windhawk registry, "
            "but a fresh lyrics cache alone does not verify live on-screen visibility or legibility."
        )
    else:
        status = "cache_only_unknown_visibility"
        note = (
            "Community dynamic-island-for-windows mod source is present, but enabled status is unknown; "
            "a fresh lyrics cache alone does not prove a visible island."
        )

    return {
        "status": status,
        "cache_dir": str(directory),
        "cache_dir_exists": cache_dir_exists,
        "cached_file_count": cached_file_count,
        "latest_cache_mtime": latest_cache_mtime,
        "mods_source_dir": str(source_dir),
        "community_mod_installed": community_mod_installed,
        "community_mod_enabled": community_mod_enabled,
        "community_mod_version": community_mod_version,
        "visibility_confirmed": False,
        "note": note,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lyrics_sync_win",
        description="Sync local audio embedded lyrics and .lrc sidecars into Dynamic Island's cache.",
    )
    parser.add_argument("--force", action="store_true", help="overwrite existing cache files")
    parser.add_argument("--cache-dir", default=None, help="override Dynamic Island lyrics cache directory")
    parser.add_argument("--mods-source-dir", default=None, help="override Windhawk ModsSource directory for --probe")
    parser.add_argument("--probe", action="store_true", help="report read-only Dynamic Island cache and mod status")
    parser.add_argument("--json", action="store_true", help="emit JSON output")
    args = parser.parse_args(argv)

    if args.probe:
        probe = probe_dynamic_island_lyrics_status(
            cache_dir=args.cache_dir,
            mods_source_dir=args.mods_source_dir,
        )
        if args.json:
            print(json.dumps(probe, separators=(",", ":")))
        else:
            print(
                f"Dynamic Island lyrics probe [{probe['status']}]: "
                f"{probe['cached_file_count']} cached .lrc files in {probe['cache_dir']} "
                f"(mod installed={probe['community_mod_installed']}, enabled={probe['community_mod_enabled']}). "
                f"{probe['note']}"
            )
        return 0

    import music_win

    _, tracks = music_win.load_library()
    result = sync_tracks_lyrics(tracks, cache_dir=args.cache_dir, force=args.force, purge_deezer=True)
    if args.json:
        print(json.dumps(result, separators=(",", ":")))
    else:
        print(
            f"Dynamic Island lyrics sync: {result['written']} written "
            f"({result['synced_written']} synced, {result['plain_written']} plain), "
            f"{result['up_to_date']} up-to-date, {result['no_lyrics']} without lyrics, "
            f"{result['purged_deezer']} poisoned Deezer entries removed -> {result['cache_dir']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
