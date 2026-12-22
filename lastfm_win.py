#!/usr/bin/env python3
"""Opt-in Last.fm scrobbler and desktop auth helper for Gideon's mpv player.

Watches Gideon's dedicated mpv Named Pipe (``\\\\.\\pipe\\gideon-mpv``) from
background threads wholly outside the voice/playback critical path. Makes zero
outbound calls unless explicitly opted in with credentials.

Implements the official Last.fm API 2.0 Desktop Auth and Scrobbling specs:
- https://www.last.fm/api/desktopauth
- https://www.last.fm/api/scrobbling
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import getpass
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
from typing import Any, Callable, Mapping, Optional
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

import music_win

logger = logging.getLogger("gideon.win.lastfm")

LASTFM_API_URL = "https://ws.audioscrobbler.com/2.0/"
LASTFM_AUTH_URL = "https://www.last.fm/api/auth/"
DEFAULT_ENV_FILE = Path.home() / ".config" / "gideon" / "gideon.env"

MIN_SCROBBLE_DURATION_S = 30.0
MAX_SCROBBLE_LISTEN_S = 240.0  # 4 minutes
DEFAULT_POLL_INTERVAL_S = 1.0
DEFAULT_HTTP_TIMEOUT_S = 5.0
MAX_NETWORK_ATTEMPTS = 2
MAX_QUEUE_SIZE = 64

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_RETRYABLE_LASTFM_ERRORS = frozenset({2, 11, 16, 29})
_AUTH_FATAL_LASTFM_ERRORS = frozenset({4, 9, 10, 13, 26})

_INVALID_ARTISTS = frozenset({"unknown", "unknown artist", "various", "[unknown]", "none", "n/a"})
_INVALID_TITLES = frozenset({"videoplayback", "unknown", "unknown title", "[unknown]", "none", "n/a"})
_SECRET_QUERY_RE = re.compile(r"(?i)\b(api_key|api_sig|sk|token)=([^&\s]+)")


def _redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    cleaned = _SECRET_QUERY_RE.sub(r"\1=[REDACTED]", str(text or ""))
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def default_session_path() -> Path:
    override = os.environ.get("GIDEON_LASTFM_SESSION_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "gideon-win" / "lastfm_session.json"


def load_env_file(path: Path = DEFAULT_ENV_FILE) -> None:
    """Load key=value pairs from gideon.env without overriding os.environ."""
    if not path.is_file():
        return
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.lstrip("\ufeff").strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def read_session_file(path: Optional[Path] = None) -> dict[str, Any]:
    target = path or default_session_path()
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}


def write_session_file(data: Mapping[str, Any], path: Optional[Path] = None) -> Path:
    target = path or default_session_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    payload = json.dumps(dict(data), indent=2, ensure_ascii=False) + "\n"
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return target


def clear_session_file(path: Optional[Path] = None) -> bool:
    target = path or default_session_path()
    if not target.exists():
        return False
    target.unlink(missing_ok=True)
    return True


@dataclass(frozen=True)
class LastFmConfig:
    enabled: bool
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    session_key: str = field(repr=False)
    username: str = ""
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    now_playing: bool = True
    session_path: Path = field(default_factory=default_session_path)

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret and self.session_key)

    @property
    def is_ready(self) -> bool:
        return self.enabled and self.has_credentials


def resolve_config(
    *,
    env: Optional[Mapping[str, str]] = None,
    session_path: Optional[Path] = None,
    load_default_env: bool = False,
) -> LastFmConfig:
    """Resolve opt-in flag and credentials from env + session store."""
    if load_default_env and env is None:
        load_env_file()
    source_env = env if env is not None else os.environ
    resolved_session_path = session_path or default_session_path()
    session_data = read_session_file(resolved_session_path)

    raw_enabled = str(source_env.get("GIDEON_LASTFM_ENABLED", "")).strip().casefold()
    stored_enabled = session_data.get("enabled")
    if raw_enabled in _FALSY or (stored_enabled is False and raw_enabled not in _TRUTHY):
        enabled = False
    else:
        enabled = raw_enabled in _TRUTHY or stored_enabled is True

    api_key = str(source_env.get("GIDEON_LASTFM_API_KEY", "")).strip()
    api_secret = str(source_env.get("GIDEON_LASTFM_API_SECRET", "")).strip()
    session_key = (
        str(source_env.get("GIDEON_LASTFM_SESSION_KEY", "")).strip()
        or _clean_text(session_data.get("session_key"))
    )
    username = str(session_data.get("username", "")).strip()

    raw_poll = str(source_env.get("GIDEON_LASTFM_POLL_INTERVAL_S", "")).strip()
    try:
        poll_interval_s = float(raw_poll) if raw_poll else DEFAULT_POLL_INTERVAL_S
    except ValueError:
        poll_interval_s = DEFAULT_POLL_INTERVAL_S
    poll_interval_s = max(0.25, poll_interval_s) if math.isfinite(poll_interval_s) else DEFAULT_POLL_INTERVAL_S

    raw_np = str(source_env.get("GIDEON_LASTFM_NOW_PLAYING", "1")).strip().casefold()
    now_playing = raw_np not in _FALSY

    return LastFmConfig(
        enabled=enabled,
        api_key=api_key,
        api_secret=api_secret,
        session_key=session_key,
        username=username,
        poll_interval_s=poll_interval_s,
        now_playing=now_playing,
        session_path=resolved_session_path,
    )


# ---------------------------------------------------------------------------
# Last.fm API 2.0 Client
# ---------------------------------------------------------------------------

class LastFmError(Exception):
    """Sanitized Last.fm API or transport failure."""

    def __init__(
        self,
        message: str,
        *,
        code: Optional[int] = None,
        retryable: bool = False,
        auth_fatal: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.auth_fatal = auth_fatal


def sign_params(params: Mapping[str, Any], api_secret: str) -> str:
    """Compute Last.fm ``api_sig`` MD5 digest per official API 2.0 spec."""
    parts = [
        f"{k}{v}"
        for k, v in sorted(
            ((str(k), str(v)) for k, v in params.items() if k not in {"format", "callback", "api_sig"}),
            key=lambda item: item[0],
        )
    ]
    raw = "".join(parts) + api_secret
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _default_http_transport(
    url: str,
    http_method: str,
    form_params: Mapping[str, str],
    timeout_s: float,
) -> tuple[int, str]:
    if not url.startswith("https://"):
        raise LastFmError("Refusing non-HTTPS Last.fm endpoint")
    encoded = urllib.parse.urlencode(form_params, encoding="utf-8")
    headers = {
        "User-Agent": "GideonWindows/1.0",
        "Accept": "application/json",
    }
    if http_method == "GET":
        target = f"{url}?{encoded}"
        req = urllib.request.Request(target, headers=headers, method="GET")
    else:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"
        req = urllib.request.Request(url, data=encoded.encode("utf-8"), headers=headers, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8", "replace")
            return int(status), body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        return int(exc.code), body


HttpTransport = Callable[[str, str, Mapping[str, str], float], tuple[int, str]]


class LastFmClient:
    """HTTPS-only, bounded-retry Last.fm API 2.0 client."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        session_key: str = "",
        *,
        api_url: str = LASTFM_API_URL,
        timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
        max_attempts: int = MAX_NETWORK_ATTEMPTS,
        transport: Optional[HttpTransport] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        if not api_url.startswith("https://"):
            raise ValueError("Last.fm API URL must use HTTPS")
        self.api_key = api_key
        self.api_secret = api_secret
        self.session_key = session_key
        self.api_url = api_url
        self.timeout_s = timeout_s
        self.max_attempts = max(1, int(max_attempts))
        self._transport = transport or _default_http_transport
        self._stop_event = stop_event

    def _secrets(self) -> tuple[str, ...]:
        return (self.api_key, self.api_secret, self.session_key)

    def _wait_retry(self, seconds: float) -> bool:
        if self._stop_event is not None:
            return not self._stop_event.wait(seconds)
        time.sleep(seconds)
        return True

    def call(
        self,
        method: str,
        params: Optional[Mapping[str, Any]] = None,
        *,
        http_method: str = "POST",
        include_session: bool = True,
        retry: bool = True,
    ) -> dict[str, Any]:
        if not self.api_key or not self.api_secret:
            raise LastFmError("Last.fm API key and secret are required", auth_fatal=True)
        signed_params: dict[str, str] = {
            "method": method,
            "api_key": self.api_key,
        }
        if include_session:
            if not self.session_key:
                raise LastFmError("Last.fm session key is required", auth_fatal=True)
            signed_params["sk"] = self.session_key
        if params:
            for k, v in params.items():
                if v is not None:
                    signed_params[str(k)] = str(v)

        signed_params["api_sig"] = sign_params(signed_params, self.api_secret)
        payload = dict(signed_params)
        payload["format"] = "json"

        last_err: Optional[LastFmError] = None
        attempts = self.max_attempts if retry else 1
        for attempt in range(1, attempts + 1):
            if self._stop_event is not None and self._stop_event.is_set():
                raise LastFmError("Cancelled during shutdown")
            try:
                status, raw_body = self._transport(self.api_url, http_method, payload, self.timeout_s)
            except (OSError, urllib.error.URLError, TimeoutError) as exc:
                msg = _redact_secrets(str(exc), self._secrets())
                last_err = LastFmError(f"Last.fm network error ({type(exc).__name__}): {msg}", retryable=True)
            except LastFmError as exc:
                last_err = exc
            else:
                parsed: Optional[dict[str, Any]] = None
                try:
                    decoded = json.loads(raw_body)
                    if isinstance(decoded, dict):
                        parsed = decoded
                except json.JSONDecodeError:
                    parsed = None

                if parsed and "error" in parsed:
                    try:
                        code = int(parsed["error"])
                    except (TypeError, ValueError):
                        code = None
                    err_msg = _redact_secrets(str(parsed.get("message") or "Last.fm API error"), self._secrets())
                    retryable = (code in _RETRYABLE_LASTFM_ERRORS) or (status >= 500) or (status == 429)
                    auth_fatal = code in _AUTH_FATAL_LASTFM_ERRORS
                    last_err = LastFmError(
                        f"Last.fm API error {code}: {err_msg}",
                        code=code,
                        retryable=retryable,
                        auth_fatal=auth_fatal,
                    )
                elif status >= 400:
                    retryable = status >= 500 or status == 429
                    last_err = LastFmError(f"Last.fm HTTP {status}", retryable=retryable)
                elif parsed is None:
                    last_err = LastFmError("Malformed JSON response from Last.fm", retryable=False)
                else:
                    return parsed

            if not last_err.retryable or attempt >= attempts:
                raise last_err
            if not self._wait_retry(min(1.5 * attempt, 2.0)):
                raise LastFmError("Cancelled during retry wait")

        assert last_err is not None
        raise last_err

    def get_token(self) -> str:
        data = self.call("auth.getToken", http_method="GET", include_session=False)
        token = str(data.get("token") or "").strip()
        if not token:
            raise LastFmError("Last.fm auth.getToken returned no token")
        return token

    def build_auth_url(self, token: str) -> str:
        qs = urllib.parse.urlencode({"api_key": self.api_key, "token": token})
        return f"{LASTFM_AUTH_URL}?{qs}"

    def get_session(self, token: str) -> dict[str, Any]:
        data = self.call("auth.getSession", {"token": token}, http_method="GET", include_session=False)
        session = data.get("session")
        if not isinstance(session, dict) or not session.get("key"):
            raise LastFmError("Last.fm auth.getSession returned no session key")
        return {
            "username": str(session.get("name") or "").strip(),
            "session_key": str(session["key"]).strip(),
            "subscriber": int(session.get("subscriber") or 0),
        }

    def update_now_playing(self, track: "TrackInfo") -> dict[str, Any]:
        params: dict[str, Any] = {
            "artist": track.artist,
            "track": track.title,
        }
        if track.album:
            params["album"] = track.album
        if track.duration and track.duration > 0:
            params["duration"] = int(round(track.duration))
        return self.call("track.updateNowPlaying", params, retry=False)

    def scrobble(self, track: "TrackInfo", timestamp: int) -> dict[str, Any]:
        params: dict[str, Any] = {
            "artist[0]": track.artist,
            "track[0]": track.title,
            "timestamp[0]": int(timestamp),
        }
        if track.album:
            params["album[0]"] = track.album
        if track.duration and track.duration > 0:
            params["duration[0]"] = int(round(track.duration))
        return self.call("track.scrobble", params, http_method="POST", include_session=True)


# ---------------------------------------------------------------------------
# Metadata Resolution (Local + Online, without per-poll library scans)
# ---------------------------------------------------------------------------

def _clean_text(val: Any) -> str:
    return str(val).strip() if val is not None else ""


def _valid_duration(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0.0 else None


def is_real_artist_title(artist: str, title: str, *, path: Optional[str] = None, is_online: bool = False) -> bool:
    a = artist.strip()
    t = title.strip()
    if not a or not t:
        return False
    if a.casefold() in _INVALID_ARTISTS or t.casefold() in _INVALID_TITLES:
        return False
    if a.startswith(("http://", "https://")) or t.startswith(("http://", "https://")):
        return False
    if is_online and path:
        try:
            stem = Path(path).stem
            if stem and t == stem and a == stem:
                return False
        except Exception:
            pass
    return True


@dataclass(frozen=True)
class TrackInfo:
    path: str
    artist: str
    title: str
    album: str = ""
    duration: Optional[float] = None
    is_online: bool = False

    def is_valid(self) -> bool:
        return is_real_artist_title(self.artist, self.title, path=self.path, is_online=self.is_online)


class TrackMetadataResolver:
    """Resolves local and online mpv track metadata without directory scans."""

    def __init__(
        self,
        *,
        index_path: Optional[Path] = None,
        online_cache_dir: Optional[Path] = None,
    ) -> None:
        self.index_path = index_path
        self.online_cache_dir = online_cache_dir
        self._index_sig: Optional[tuple[str, bool, int, int]] = None
        self._by_path: dict[str, dict[str, Any]] = {}
        self._cached_key: Optional[tuple[str, str]] = None
        self._cached_info: Optional[TrackInfo] = None

    def _effective_index_path(self) -> Path:
        return self.index_path if self.index_path is not None else music_win.INDEX_PATH

    def _effective_cache_dir(self) -> Path:
        return self.online_cache_dir if self.online_cache_dir is not None else music_win._ONLINE_CACHE_DIR

    def _is_online_source(self, path: str) -> bool:
        if path.startswith(("http://", "https://")):
            return True
        try:
            return Path(path).resolve().parent == self._effective_cache_dir().resolve()
        except OSError:
            return False

    def _get_indexed_by_path(self) -> dict[str, dict[str, Any]]:
        idx_path = self._effective_index_path()
        try:
            st = idx_path.stat()
            sig = (str(idx_path), True, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = (str(idx_path), False, 0, 0)

        if self._index_sig == sig:
            return self._by_path

        by_path: dict[str, dict[str, Any]] = {}
        if sig[1]:
            try:
                data = json.loads(idx_path.read_text(encoding="utf-8"))
                raw_tracks = data.get("tracks") if isinstance(data, dict) else None
                if isinstance(raw_tracks, list):
                    for item in raw_tracks:
                        if not isinstance(item, dict) or not item.get("path"):
                            continue
                        resolved = music_win.resolve_track_path(item["path"])
                        key = music_win.path_key(resolved)
                        if key:
                            by_path[key] = item
            except (OSError, json.JSONDecodeError):
                pass
        self._index_sig = sig
        self._by_path = by_path
        return by_path

    def resolve(
        self,
        path: str,
        *,
        metadata: Optional[Mapping[str, Any]] = None,
        media_title: Optional[str] = None,
        mpv_duration: Any = None,
    ) -> TrackInfo:
        media_key = _clean_text(media_title)
        cache_key = (path, media_key)
        live_dur = _valid_duration(mpv_duration)

        if self._cached_key == cache_key and self._cached_info is not None and self._cached_info.is_valid():
            cached = self._cached_info
            if live_dur is not None and live_dur != cached.duration:
                cached = TrackInfo(
                    path=cached.path,
                    artist=cached.artist,
                    title=cached.title,
                    album=cached.album,
                    duration=live_dur,
                    is_online=cached.is_online,
                )
                self._cached_info = cached
            return cached

        norm_meta = music_win._metadata_dict(metadata or {})
        is_online = self._is_online_source(path)

        if is_online:
            info = self._resolve_online(path, norm_meta, media_key, live_dur)
        else:
            info = self._resolve_local(path, norm_meta, media_key, live_dur)

        self._cached_key = cache_key
        self._cached_info = info
        return info

    def _resolve_online(
        self,
        path: str,
        norm_meta: Mapping[str, Any],
        media_title: str,
        live_dur: Optional[float],
    ) -> TrackInfo:
        meta_artist = _clean_text(norm_meta.get("artist") or norm_meta.get("album_artist"))
        meta_title = _clean_text(norm_meta.get("title"))
        if meta_title.casefold() == "videoplayback" or meta_title.startswith(("http://", "https://")):
            meta_title = ""
        album = _clean_text(norm_meta.get("album"))

        parsed_artist, parsed_title = music_win._split_display_title(media_title)
        if parsed_title and (parsed_title.casefold() == "videoplayback" or parsed_title.startswith(("http://", "https://"))):
            parsed_title = None

        if parsed_artist and parsed_title:
            artist = parsed_artist
            title = parsed_title
        else:
            artist = parsed_artist or meta_artist
            title = meta_title or (parsed_title or "")

        return TrackInfo(
            path=path,
            artist=artist,
            title=title,
            album=album,
            duration=live_dur,
            is_online=True,
        )

    def _resolve_local(
        self,
        path: str,
        norm_meta: Mapping[str, Any],
        media_title: str,
        live_dur: Optional[float],
    ) -> TrackInfo:
        by_path = self._get_indexed_by_path()
        indexed = by_path.get(music_win.path_key(path))

        artist = _clean_text(indexed.get("artist")) if indexed else ""
        title = _clean_text(indexed.get("title")) if indexed else ""
        album = _clean_text(indexed.get("album")) if indexed else ""
        duration = live_dur if live_dur is not None else (_valid_duration(indexed.get("length_sec")) if indexed else None)

        if not artist:
            artist = _clean_text(norm_meta.get("artist") or norm_meta.get("album_artist"))
        if not title:
            title = _clean_text(norm_meta.get("title"))
        if not album:
            album = _clean_text(norm_meta.get("album"))

        if (not artist or not title) and path:
            p = Path(path)
            if p.is_file():
                disk_meta = music_win._build_disk_track(p)
                if not artist:
                    artist = _clean_text(disk_meta.get("artist"))
                if not title:
                    title = _clean_text(disk_meta.get("title"))
                if not album:
                    album = _clean_text(disk_meta.get("album"))
                if duration is None:
                    duration = _valid_duration(disk_meta.get("length_sec"))

        if (not artist or not title) and media_title:
            parsed_artist, parsed_title = music_win._split_display_title(media_title)
            if not artist and parsed_artist:
                artist = parsed_artist
            if not title and parsed_title:
                title = parsed_title

        return TrackInfo(
            path=path,
            artist=artist,
            title=title,
            album=album,
            duration=duration,
            is_online=False,
        )


# ---------------------------------------------------------------------------
# Scrobble State Machine & mpv Pipe Polling
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PlaybackSample:
    connected: bool
    idle: bool = True
    path: Optional[str] = None
    pause: bool = False
    position: Optional[float] = None
    duration: Optional[float] = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    media_title: Optional[str] = None
    entry_id: Optional[int] = None
    seeking: bool = False


@dataclass
class _ActivePlay:
    path: str
    entry_id: Optional[int]
    track: Optional[TrackInfo]
    started_utc: int
    last_mono: float
    last_pos: Optional[float]
    was_paused: bool
    listened_s: float = 0.0
    now_playing_sent: bool = False
    scrobbled: bool = False


@dataclass(frozen=True)
class ScrobbleAction:
    kind: str  # "now_playing" | "scrobble"
    track: TrackInfo
    timestamp: Optional[int] = None


def scrobble_threshold_s(duration: float) -> float:
    return min(duration / 2.0, MAX_SCROBBLE_LISTEN_S)


class ScrobbleTracker:
    """Pure state machine tracking actual listening time per track play."""

    def __init__(
        self,
        resolver: Optional[TrackMetadataResolver] = None,
        *,
        send_now_playing: bool = True,
        seek_tolerance_s: float = 0.75,
        max_tick_s: float = 5.0,
    ) -> None:
        self.resolver = resolver or TrackMetadataResolver()
        self.send_now_playing = send_now_playing
        self.seek_tolerance_s = seek_tolerance_s
        self.max_tick_s = max_tick_s
        self._current: Optional[_ActivePlay] = None

    @property
    def current_listened_s(self) -> float:
        return self._current.listened_s if self._current else 0.0

    @property
    def current_path(self) -> Optional[str]:
        return self._current.path if self._current else None

    def _start_new(self, sample: PlaybackSample, now_mono: float, now_utc: int) -> list[ScrobbleAction]:
        assert sample.path is not None
        track = self.resolver.resolve(
            sample.path,
            metadata=sample.metadata,
            media_title=sample.media_title,
            mpv_duration=sample.duration,
        )
        self._current = _ActivePlay(
            path=sample.path,
            entry_id=sample.entry_id,
            track=track,
            started_utc=now_utc,
            last_mono=now_mono,
            last_pos=sample.position,
            was_paused=sample.pause,
        )
        return self._emit_eligible_actions()

    def _emit_eligible_actions(self) -> list[ScrobbleAction]:
        cur = self._current
        if cur is None or cur.track is None:
            return []
        track = cur.track
        if not track.is_valid() or track.duration is None or track.duration <= MIN_SCROBBLE_DURATION_S:
            return []

        actions: list[ScrobbleAction] = []
        if self.send_now_playing and not cur.now_playing_sent and not cur.was_paused:
            cur.now_playing_sent = True
            actions.append(ScrobbleAction(kind="now_playing", track=track))

        threshold = scrobble_threshold_s(track.duration)
        if not cur.scrobbled and cur.listened_s >= threshold:
            cur.scrobbled = True
            actions.append(ScrobbleAction(kind="scrobble", track=track, timestamp=cur.started_utc))
        return actions

    def process_sample(
        self,
        sample: PlaybackSample,
        *,
        now_mono: Optional[float] = None,
        now_utc: Optional[int] = None,
    ) -> list[ScrobbleAction]:
        mono = time.monotonic() if now_mono is None else float(now_mono)
        utc = int(time.time()) if now_utc is None else int(now_utc)

        if not sample.connected:
            if self._current is not None:
                self._current.last_pos = None
            return []

        if sample.idle or not sample.path:
            self._current = None
            return []

        if (
            self._current is None
            or self._current.path != sample.path
            or (
                sample.entry_id is not None
                and self._current.entry_id is not None
                and self._current.entry_id != sample.entry_id
            )
        ):
            return self._start_new(sample, mono, utc)

        cur = self._current
        if sample.entry_id is not None:
            cur.entry_id = sample.entry_id
        # Refresh metadata if earlier frame lacked title/artist/duration (common during stream startup)
        if cur.track is None or not cur.track.is_valid() or cur.track.duration is None or sample.media_title:
            cur.track = self.resolver.resolve(
                sample.path,
                metadata=sample.metadata,
                media_title=sample.media_title,
                mpv_duration=sample.duration,
            )

        dur = cur.track.duration if cur.track else _valid_duration(sample.duration)

        # Detect repeat/loop restart of the exact same file/URL from near end back to start
        if (
            dur is not None
            and dur > MIN_SCROBBLE_DURATION_S
            and not sample.seeking
            and cur.last_pos is not None
            and sample.position is not None
            and cur.last_pos >= max(15.0, dur - 10.0)
            and sample.position <= 5.0
        ):
            return self._start_new(sample, mono, utc)

        if sample.pause:
            cur.was_paused = True
            cur.last_mono = mono
            cur.last_pos = sample.position
            return []

        if cur.was_paused:
            # Transition from paused -> playing: do not count paused interval
            cur.was_paused = False
            cur.last_mono = mono
            cur.last_pos = sample.position
            return self._emit_eligible_actions()

        delta_wall = max(0.0, mono - cur.last_mono)
        if (
            not sample.seeking
            and cur.last_pos is not None
            and sample.position is not None
            and delta_wall <= self.max_tick_s
        ):
            delta_pos = sample.position - cur.last_pos
            if 0.0 < delta_pos <= (delta_wall + self.seek_tolerance_s):
                cur.listened_s += min(delta_pos, delta_wall)

        cur.last_mono = mono
        cur.last_pos = sample.position
        return self._emit_eligible_actions()


def poll_mpv_sample(
    pipe_name: str = music_win.MPV_PIPE_NAME,
    *,
    last_path: Optional[str] = None,
    has_resolved_meta: bool = False,
) -> PlaybackSample:
    """Query Gideon's mpv Named Pipe once with a short timeout and close immediately."""
    client = music_win.MPVClient(pipe_name=pipe_name, timeout=0.35)
    try:
        if not client.connect():
            return PlaybackSample(connected=False)
        idle = bool(client.get("idle-active", True))
        if idle:
            return PlaybackSample(connected=True, idle=True)
        path = client.get("path", None) or None
        if not path:
            return PlaybackSample(connected=True, idle=True)
        pause = bool(client.get("pause", False))
        seeking = bool(client.get("seeking", False))
        playlist_pos = client.get("playlist-playing-pos", -1)
        entry_id = client.get(f"playlist/{playlist_pos}/id", None) if playlist_pos >= 0 else None
        position = client.get("time-pos", None)
        duration = client.get("duration", None)
        need_meta = (path != last_path) or not has_resolved_meta
        metadata = client.get("metadata", {}) if need_meta else {}
        media_title = client.get("media-title", None) if need_meta else None
        return PlaybackSample(
            connected=True,
            idle=False,
            path=str(path),
            pause=pause,
            position=float(position) if isinstance(position, (int, float)) else None,
            duration=_valid_duration(duration),
            metadata=metadata if isinstance(metadata, dict) else {},
            media_title=str(media_title) if media_title is not None else None,
            entry_id=entry_id,
            seeking=seeking,
        )
    except (music_win.MusicError, OSError, ValueError, TypeError):
        return PlaybackSample(connected=False)
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Background Daemon Scrobbler Service
# ---------------------------------------------------------------------------

class LastFmScrobbler:
    """Background Last.fm scrobbler attached to Gideon's mpv Named Pipe."""

    def __init__(
        self,
        config: LastFmConfig,
        *,
        stop_event: Optional[threading.Event] = None,
        pipe_name: str = music_win.MPV_PIPE_NAME,
        client: Optional[LastFmClient] = None,
        sampler: Optional[Callable[[Optional[str], bool], PlaybackSample]] = None,
        resolver: Optional[TrackMetadataResolver] = None,
    ) -> None:
        self.config = config
        self._external_stop = stop_event
        self._stop_event = threading.Event()
        self.pipe_name = pipe_name
        self._client = client or LastFmClient(
            config.api_key,
            config.api_secret,
            config.session_key,
            stop_event=self._stop_event,
        )
        self._sampler = sampler or (lambda lp, resolved: poll_mpv_sample(self.pipe_name, last_path=lp, has_resolved_meta=resolved))
        self.tracker = ScrobbleTracker(
            resolver=resolver,
            send_now_playing=config.now_playing,
        )
        self._queue: queue.Queue[Optional[ScrobbleAction]] = queue.Queue(maxsize=MAX_QUEUE_SIZE)
        self._poll_thread: Optional[threading.Thread] = None
        self._sender_thread: Optional[threading.Thread] = None
        self._auth_disabled = False

    def _should_stop(self) -> bool:
        return self._stop_event.is_set() or (self._external_stop is not None and self._external_stop.is_set())

    def _wait_interval(self, seconds: float) -> bool:
        """Sleep up to ``seconds``; return True if stopped."""
        if self._external_stop is None:
            return self._stop_event.wait(seconds)
        deadline = time.monotonic() + seconds
        while not self._should_stop():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._stop_event.wait(min(remaining, 0.25))
        return True

    def start(self) -> None:
        if not self.config.is_ready:
            return
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._stop_event.clear()
        self._auth_disabled = False
        self._sender_thread = threading.Thread(
            target=self._run_sender,
            name="gideon-lastfm-sender",
            daemon=True,
        )
        self._poll_thread = threading.Thread(
            target=self._run_poller,
            name="gideon-lastfm-poll",
            daemon=True,
        )
        self._sender_thread.start()
        self._poll_thread.start()
        logger.info("Last.fm scrobbler started (pipe=%s).", self.pipe_name)

    def stop(self, timeout_s: float = 2.0) -> None:
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=timeout_s)
        if self._sender_thread and self._sender_thread.is_alive():
            self._sender_thread.join(timeout=timeout_s)

    def _enqueue_action(self, action: ScrobbleAction) -> None:
        if self._auth_disabled or not self.config.is_ready:
            return
        try:
            self._queue.put_nowait(action)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(action)
            except queue.Full:
                pass

    def _run_poller(self) -> None:
        while not self._should_stop():
            try:
                cur = self.tracker._current
                last_path = cur.path if cur else None
                has_resolved = bool(cur and cur.track and cur.track.is_valid() and cur.track.duration is not None)
                sample = self._sampler(last_path, has_resolved)
                actions = self.tracker.process_sample(sample)
                for action in actions:
                    self._enqueue_action(action)
            except Exception as exc:
                logger.debug("Last.fm poll iteration error: %s", exc)
            if self._wait_interval(self.config.poll_interval_s):
                break

    def _dispatch_action(self, action: ScrobbleAction) -> None:
        if self._auth_disabled or not self.config.is_ready:
            return
        try:
            if action.kind == "now_playing":
                self._client.update_now_playing(action.track)
                logger.debug("Last.fm now playing: %s - %s", action.track.artist, action.track.title)
            elif action.kind == "scrobble":
                ts = action.timestamp if action.timestamp is not None else int(time.time())
                resp = self._client.scrobble(action.track, ts)
                scrobbles = resp.get("scrobbles") if isinstance(resp, dict) else None
                attr = scrobbles.get("@attr") if isinstance(scrobbles, dict) else None
                if isinstance(attr, dict) and int(attr.get("ignored", 0) or 0) > 0:
                    logger.warning(
                        "Last.fm ignored scrobble for %s - %s",
                        action.track.artist,
                        action.track.title,
                    )
                else:
                    logger.info("Last.fm scrobbled: %s - %s", action.track.artist, action.track.title)
        except LastFmError as exc:
            if exc.auth_fatal:
                self._auth_disabled = True
                logger.warning("Last.fm authentication rejected (%s); pausing submissions until restart.", exc)
            else:
                logger.warning("Last.fm %s failed safely: %s", action.kind, exc)
        except Exception as exc:
            logger.warning("Last.fm unexpected %s error: %s", action.kind, _redact_secrets(str(exc), self._client._secrets()))

    def _run_sender(self) -> None:
        while not self._should_stop():
            try:
                item = self._queue.get(timeout=0.35)
            except queue.Empty:
                continue
            if item is None:
                break
            self._dispatch_action(item)


def start_scrobbler(
    stop_event: Optional[threading.Event] = None,
    *,
    poll_interval_s: Optional[float] = None,
) -> Optional[LastFmScrobbler]:
    """Start Last.fm scrobbling only when explicitly opted in with credentials."""
    config = resolve_config(load_default_env=True)
    if not config.is_ready:
        return None
    if poll_interval_s is not None:
        config = LastFmConfig(
            enabled=config.enabled,
            api_key=config.api_key,
            api_secret=config.api_secret,
            session_key=config.session_key,
            username=config.username,
            poll_interval_s=max(0.25, float(poll_interval_s)),
            now_playing=config.now_playing,
            session_path=config.session_path,
        )
    scrobbler = LastFmScrobbler(config, stop_event=stop_event)
    scrobbler.start()
    return scrobbler


# ---------------------------------------------------------------------------
# Opt-in & Desktop Auth CLI
# ---------------------------------------------------------------------------

def cmd_status(args) -> int:
    cfg = resolve_config(load_default_env=True)
    payload = {
        "ok": True,
        "enabled": cfg.enabled,
        "ready": cfg.is_ready,
        "has_api_key": bool(cfg.api_key),
        "has_api_secret": bool(cfg.api_secret),
        "has_session_key": bool(cfg.session_key),
        "username": cfg.username or None,
        "session_file": str(cfg.session_path),
        "poll_interval_s": cfg.poll_interval_s,
        "now_playing": cfg.now_playing,
        "mpv_running": music_win.mpv_is_available(),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"Last.fm enabled: {cfg.enabled} (ready={cfg.is_ready})")
        print(f"Account: {cfg.username or '(not linked)'}")
        print(f"Credentials present: api_key={bool(cfg.api_key)}, api_secret={bool(cfg.api_secret)}, session_key={bool(cfg.session_key)}")
        print(f"Session file: {cfg.session_path}")
        print(f"mpv pipe active: {payload['mpv_running']}")
    return 0


def cmd_enable(args) -> int:
    session = read_session_file()
    session["enabled"] = True
    path = write_session_file(session)
    cfg = resolve_config(load_default_env=True)
    payload = {"ok": True, "enabled": cfg.enabled, "ready": cfg.is_ready, "session_file": str(path)}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"Last.fm scrobbling enabled (ready={cfg.is_ready}).")
        if not cfg.has_credentials:
            print("Note: run `lastfm_win.py auth` or configure API key/secret/session key before scrobbling will start.")
    return 0


def cmd_disable(args) -> int:
    session = read_session_file()
    session["enabled"] = False
    path = write_session_file(session)
    payload = {"ok": True, "enabled": False, "session_file": str(path)}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print("Last.fm scrobbling disabled.")
    return 0


def cmd_logout(args) -> int:
    removed = clear_session_file()
    payload = {"ok": True, "cleared": removed, "session_file": str(default_session_path())}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print("Cleared stored Last.fm session." if removed else "No stored Last.fm session file found.")
    return 0


def cmd_auth(args) -> int:
    load_env_file()
    api_key = (args.api_key or os.environ.get("GIDEON_LASTFM_API_KEY", "")).strip()
    api_secret = (args.api_secret or os.environ.get("GIDEON_LASTFM_API_SECRET", "")).strip()

    if not api_key and sys.stdin.isatty():
        api_key = input("Last.fm API Key: ").strip()
    if not api_secret and sys.stdin.isatty():
        api_secret = getpass.getpass("Last.fm API Secret: ").strip()

    if not api_key or not api_secret:
        print(
            "Missing GIDEON_LASTFM_API_KEY or GIDEON_LASTFM_API_SECRET. "
            "Set them in ~/.config/gideon/gideon.env or pass --api-key / --api-secret.",
            file=sys.stderr,
        )
        return 2

    client = LastFmClient(api_key, api_secret)
    try:
        token = (args.token or "").strip()
        if not token:
            token = client.get_token()
            auth_url = client.build_auth_url(token)
            print("Authorize Gideon on Last.fm:")
            print(f"  {auth_url}")
            if not args.no_browser:
                try:
                    webbrowser.open(auth_url)
                except Exception:
                    pass
            if args.token_only:
                print("Approve access in your browser, then re-run with --token <returned-token>.")
                return 0
            if not sys.stdin.isatty():
                print("Non-interactive terminal: re-run with --token after approving in browser.", file=sys.stderr)
                return 2
            input("Press Enter here after clicking 'Yes, allow access' in Last.fm... ")

        session = client.get_session(token)
    except LastFmError as exc:
        print(f"Last.fm authorization failed: {exc}", file=sys.stderr)
        return 1

    saved = write_session_file({
        "enabled": True,
        "username": session["username"],
        "session_key": session["session_key"],
        "subscriber": session["subscriber"],
        "updated_utc": int(time.time()),
    })
    print(f"Authorized Last.fm account '{session['username'] or 'user'}' and enabled scrobbling.")
    print(f"Session stored at: {saved}")
    if not os.environ.get("GIDEON_LASTFM_API_KEY") or not os.environ.get("GIDEON_LASTFM_API_SECRET"):
        print("Reminder: add GIDEON_LASTFM_API_KEY and GIDEON_LASTFM_API_SECRET to ~/.config/gideon/gideon.env for daemon startup.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lastfm_win", description="Opt-in Last.fm scrobbler & auth helper for Gideon Windows.")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    for name in ("status", "enable", "disable", "logout"):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true")

    auth = sub.add_parser("auth", help="Authorize a Last.fm account via official desktop auth flow")
    auth.add_argument("--api-key", help="Last.fm API key (or set GIDEON_LASTFM_API_KEY)")
    auth.add_argument("--api-secret", help="Last.fm shared secret (or set GIDEON_LASTFM_API_SECRET)")
    auth.add_argument("--token", help="Authorized token from a prior step")
    auth.add_argument("--token-only", action="store_true", help="Fetch token and print auth URL without waiting")
    auth.add_argument("--no-browser", action="store_true", help="Do not auto-open the authorization URL")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    handlers = {
        "status": cmd_status,
        "enable": cmd_enable,
        "disable": cmd_disable,
        "logout": cmd_logout,
        "auth": cmd_auth,
    }
    return handlers[args.command](args) or 0


if __name__ == "__main__":
    raise SystemExit(main())
