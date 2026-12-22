"""Ultra-lean Tier-0 Reflex Router for Windows Gideon.

Deliberately restricted to exact, zero-ambiguity high-frequency literals
(dismissal, bare "play something" local FLAC playback, and short transport/mute
commands). All natural/varied phrasings ("ask antigravity...", "is antigravity
done?", mood/vibe music, app launches, screenshots) intentionally bypass Tier-0
and flow to Gemini Decision 1.
"""
from __future__ import annotations

import re
from typing import Any, Optional

_TRAIL_PUNCT_RE = re.compile(r"[.!?,\s]+$")
_WAKE_PREFIX_RE = re.compile(r"^(?:hey\s+)?(?:gideon|jarvis|jori)\s*[,:]?\s*", re.I)
# Speech recognition can prepend Gideon's listening cue to the command.
_SHUFFLE_ACK_PREFIX_RE = re.compile(r"^(?:yes|ready|yeah(?:\s*,\s*go)?)(?:\s*[?!.,:]+\s*|\s+)", re.I)
_SHUFFLE_POLITE_PREFIX_RE = re.compile(
    r"^(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+|just\s+|go\s+ahead\s+and\s+)*",
    re.I,
)
_SHUFFLE_TRAIL_MOD_RE = re.compile(
    r"(?:\s+(?:locally|on\s+local|on\s+shuffle|from\s+(?:my\s+|the\s+)?(?:local\s+)?library|please|for\s+me|right\s+now|now))+$",
    re.I,
)
_LOCAL_SHUFFLE_CORE_RE = re.compile(
    r"^(?:"
    r"shuffle(?:\s+(?:(?:some|any|a|the|my|all)\s+)*(?:(?:random|local)\s+)*(?:music|songs?|tracks?|tunes|library|everything))?"
    r"|(?:play|put\s+on|throw\s+on|spin)\s+(?:me\s+|us\s+)?(?:(?:some|any|a|the|my|all)\s+)*(?:(?:random|local)\s+)*(?:music|something|anything|whatever|songs?|tracks?|tunes|library|from\s+(?:my\s+|the\s+)?(?:local\s+)?library)"
    r"|put\s+(?:me\s+|us\s+)?(?:(?:some|any|a|the|my|all)\s+)*(?:(?:random|local)\s+)*(?:music|something|anything|whatever|songs?|tracks?|tunes)\s+on"
    r")$",
    re.I,
)

_DISMISSAL_LITERALS = frozenset({
    "bye",
    "bye bye",
    "bye-bye",
    "byebye",
    "goodbye",
    "goodbye gideon",
    "bye gideon",
    "bye jarvis",
    "goodbye jarvis",
})

_LOCAL_PLAY_LITERALS = frozenset({
    "play something",
    "play some music",
    "put on some music",
    "put on something",
    "put something on",
    "put some music on",
    "play music",
    "play something locally",
    "play local music",
    "play my music",
    "play a song",
    "play a random song",
    "play a track",
    "play a random track",
    "play random music",
    "play anything",
    "play whatever",
    "shuffle",
    "shuffle music",
    "shuffle my library",
    "shuffle local music",
    "shuffle library",
})

_TRANSPORT_LITERALS: dict[str, dict[str, str]] = {
    "pause": {"intent": "music_control", "action": "pause", "summary": "paused music"},
    "pause music": {"intent": "music_control", "action": "pause", "summary": "paused music"},
    "resume": {"intent": "music_control", "action": "resume", "summary": "resumed music"},
    "resume music": {"intent": "music_control", "action": "resume", "summary": "resumed music"},
    "skip": {"intent": "music_control", "action": "next", "summary": "next track"},
    "next track": {"intent": "music_control", "action": "next", "summary": "next track"},
    "next song": {"intent": "music_control", "action": "next", "summary": "next track"},
    "previous track": {"intent": "music_control", "action": "previous", "summary": "previous track"},
    "previous song": {"intent": "music_control", "action": "previous", "summary": "previous track"},
    "stop music": {"intent": "music_control", "action": "stop", "summary": "stopped music"},
    "mute": {"intent": "audio_control", "action": "mute", "summary": "muted audio"},
    "unmute": {"intent": "audio_control", "action": "unmute", "summary": "unmuted audio"},
}

_POLITE_TRAIL_RE = re.compile(r"\s+(?:please|for\s+me|now)$", re.I)
_VOL_UP_RE = re.compile(
    r"^(?:turn\s+(?:the\s+)?(?:system\s+)?volume\s+up|turn\s+up\s+(?:the\s+)?(?:system\s+)?volume|raise\s+(?:the\s+)?(?:system\s+)?volume|increase\s+(?:the\s+)?(?:system\s+)?volume|volume\s+up)(?:\s+by\s+(\d{1,3})\s*(?:%|percent)?)?$",
    re.I,
)
_VOL_DOWN_RE = re.compile(
    r"^(?:turn\s+(?:the\s+)?(?:system\s+)?volume\s+down|turn\s+down\s+(?:the\s+)?(?:system\s+)?volume|lower\s+(?:the\s+)?(?:system\s+)?volume|decrease\s+(?:the\s+)?(?:system\s+)?volume|volume\s+down)(?:\s+by\s+(\d{1,3})\s*(?:%|percent)?)?$",
    re.I,
)
_VOL_SET_RE = re.compile(
    r"^(?:set\s+(?:the\s+)?(?:system\s+)?volume\s+(?:to\s+)?|volume\s+(?:to\s+)?)(\d{1,3})\s*(?:%|percent)?$",
    re.I,
)
_MIC_MUTE_RE = re.compile(r"^(?:mute\s+(?:the\s+|my\s+)?(?:mic|microphone)|(?:mic|microphone)\s+mute)$", re.I)
_MIC_UNMUTE_RE = re.compile(r"^(?:unmute\s+(?:the\s+|my\s+)?(?:mic|microphone)|(?:mic|microphone)\s+unmute)$", re.I)
_AUDIO_MUTE_RE = re.compile(r"^mute(?:\s+(?:the\s+)?(?:system\s+)?(?:audio|sound|speakers|volume))?$", re.I)
_AUDIO_UNMUTE_RE = re.compile(r"^unmute(?:\s+(?:the\s+)?(?:system\s+)?(?:audio|sound|speakers|volume))?$", re.I)

_LOOP_TRACK_RE = re.compile(
    r"^(?:(?:turn\s+on|enable)\s+(?:track\s+|song\s+)?(?:loop|repeat)|turn\s+(?:loop|repeat)\s+on|(?:loop|repeat)\s+(?:this\s+|the\s+|current\s+)?(?:song|track))$",
    re.I,
)
_LOOP_PLAYLIST_RE = re.compile(
    r"^(?:(?:loop|repeat)\s+(?:this\s+|the\s+)?(?:playlist|queue|all))$",
    re.I,
)
_LOOP_OFF_RE = re.compile(
    r"^(?:stop\s+(?:looping|repeating)|(?:turn\s+off|disable)\s+(?:loop|repeat|looping|repeating)|turn\s+(?:loop|repeat)\s+off|(?:loop|repeat)\s+off|unloop)$",
    re.I,
)

_MEDIA_PAUSE_RE = re.compile(
    r"^(?:please\s+)?pause(?:\s+(?:the\s+)?(?:music|playback|song|track|audio))?$",
    re.I,
)
_MEDIA_RESUME_RE = re.compile(
    r"^(?:please\s+)?(?:(?:resume|unpause)(?:\s+(?:the\s+)?(?:music|playback|song|track|audio))?|continue\s+(?:the\s+)?(?:music|playback|song|track)|keep\s+playing(?:\s+(?:the\s+)?(?:music|song|track))?)$",
    re.I,
)
_MEDIA_TOGGLE_RE = re.compile(
    r"^(?:please\s+)?(?:toggle(?:\s+(?:the\s+)?(?:music|playback|pause|play\s*[/-]?\s*pause))?|play\s*[/-]?\s*pause(?:\s+(?:the\s+)?(?:music|playback))?)$",
    re.I,
)
_MEDIA_STOP_RE = re.compile(
    r"^(?:please\s+)?(?:stop\s+(?:the\s+)?(?:music|playback|playing(?:\s+music)?|song|track|audio|mpv)|turn\s+off\s+(?:the\s+)?(?:music|playback|audio|player)|turn\s+(?:the\s+)?(?:music|playback|audio|player)\s+off|shut\s+off\s+(?:the\s+)?(?:music|playback|audio|player)|music\s+off)$",
    re.I,
)
_MEDIA_NEXT_RE = re.compile(
    r"^(?:please\s+)?(?:skip(?:\s+(?:this|the))?(?:\s+(?:song|track|one))?|next\s+(?:song|track)|play\s+(?:the\s+)?next\s+(?:song|track))$",
    re.I,
)
_MEDIA_PREV_RE = re.compile(
    r"^(?:please\s+)?(?:prev(?:ious)?\s+(?:song|track)|play\s+(?:the\s+)?(?:previous|last)\s+(?:song|track)|(?:go\s+)?back\s+(?:a\s+)?(?:song|track))$",
    re.I,
)


def normalize_literal(text: str) -> str:
    cleaned = _TRAIL_PUNCT_RE.sub("", (text or "").strip())
    cleaned = _WAKE_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _TRAIL_PUNCT_RE.sub("", cleaned).strip()
    return " ".join(cleaned.lower().split())


def is_dismissal(text: str) -> bool:
    return normalize_literal(text) in _DISMISSAL_LITERALS


def parse_fast_local_shuffle(text: str) -> Optional[dict[str, Any]]:
    """Deterministically match generic local-library shuffle requests without false positives."""
    norm = normalize_literal(text)
    if not norm:
        return None
    cleaned = normalize_literal(_SHUFFLE_ACK_PREFIX_RE.sub("", norm, count=1))
    if not cleaned:
        return None
    cleaned = _SHUFFLE_POLITE_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _SHUFFLE_TRAIL_MOD_RE.sub("", cleaned).strip()
    if not cleaned:
        return None
    if cleaned in _LOCAL_PLAY_LITERALS or _LOCAL_SHUFFLE_CORE_RE.match(cleaned):
        return {"intent": "music_play_local_shuffle", "summary": "playing local library"}
    return None


def parse_tier0(text: str) -> Optional[dict[str, Any]]:
    """Return a Tier-0 action dict ONLY for exact whitelisted commands."""
    norm = normalize_literal(text)
    if not norm:
        return None
    if norm in _DISMISSAL_LITERALS:
        return {"intent": "dismiss", "summary": "dismissed"}
    shuffle_match = parse_fast_local_shuffle(text)
    if shuffle_match is not None:
        return shuffle_match
    if norm in _TRANSPORT_LITERALS:
        return dict(_TRANSPORT_LITERALS[norm])
    return None


def parse_fast_audio_control(text: str) -> Optional[dict[str, Any]]:
    """Deterministically parse explicit system volume or mic/audio mute commands."""
    norm = _POLITE_TRAIL_RE.sub("", normalize_literal(text)).strip()
    if not norm:
        return None
    if _MIC_MUTE_RE.match(norm):
        return {"action": "mic_mute", "value": None}
    if _MIC_UNMUTE_RE.match(norm):
        return {"action": "mic_unmute", "value": None}
    if _AUDIO_MUTE_RE.match(norm):
        return {"action": "mute", "value": None}
    if _AUDIO_UNMUTE_RE.match(norm):
        return {"action": "unmute", "value": None}
    m_up = _VOL_UP_RE.match(norm)
    if m_up:
        val = int(m_up.group(1)) if m_up.group(1) else None
        return {"action": "volume_up", "value": val}
    m_dn = _VOL_DOWN_RE.match(norm)
    if m_dn:
        val = int(m_dn.group(1)) if m_dn.group(1) else None
        return {"action": "volume_down", "value": val}
    m_set = _VOL_SET_RE.match(norm)
    if m_set:
        pct = max(0, min(100, int(m_set.group(1))))
        return {"action": "volume_set", "value": pct}
    return None


def parse_fast_loop_control(text: str) -> Optional[dict[str, Any]]:
    """Deterministically parse explicit track/playlist loop and repeat-off phrases."""
    norm = _POLITE_TRAIL_RE.sub("", normalize_literal(text)).strip()
    if not norm:
        return None
    if _LOOP_OFF_RE.match(norm):
        return {"action": "loop_off", "enabled": False}
    if _LOOP_PLAYLIST_RE.match(norm):
        return {"action": "loop_playlist", "enabled": True}
    if _LOOP_TRACK_RE.match(norm):
        return {"action": "loop_track", "enabled": True}
    return None


def parse_fast_media_control(text: str) -> Optional[dict[str, Any]]:
    """Deterministically parse crisp imperative media transport commands."""
    norm = _POLITE_TRAIL_RE.sub("", normalize_literal(text)).strip()
    if not norm:
        return None
    if _MEDIA_PAUSE_RE.match(norm):
        return {"action": "pause"}
    if _MEDIA_RESUME_RE.match(norm):
        return {"action": "resume"}
    if _MEDIA_TOGGLE_RE.match(norm):
        return {"action": "toggle"}
    if _MEDIA_STOP_RE.match(norm):
        return {"action": "stop"}
    if _MEDIA_NEXT_RE.match(norm):
        return {"action": "next"}
    if _MEDIA_PREV_RE.match(norm):
        return {"action": "previous"}
    return None
