"""Windows Gemini Decision Tier-1 Intent Router.

Wraps ``decision_router.GeminiDecisionDispatcher`` against
``intents_schema_win.json`` and applies Windows-specific compact criteria and
local music library context. Missing keys or API failures fall back cleanly
to ``conversation``; no local model is ever loaded.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
from typing import Any, Dict, Optional, Tuple

from decision_router import DecisionAPIError, GeminiDecisionDispatcher
import music_win

logger = logging.getLogger("gideon.win.decision")

ROOT = Path(__file__).resolve().parent
WIN_SCHEMA_PATH = ROOT / "intents_schema_win.json"

_WAKE_PREFIX_RE = re.compile(r"^(?:hey\s+)?(?:gideon|jarvis)\s*[,:]?\s*", re.I)
_MUSIC_CUE_RE = re.compile(
    r"\b(?:plays?|playing|put(?:ting)?\s+on|queues?|queued|enqueue|shuffl(?:e|ing)|listen(?:ing)?|songs?|tracks?|albums?|artists?|music|playlists?|vibes?|moods?|genres?|mpv|loop(?:ing)?|repeat(?:ing)?|paus(?:e|ing)|skip(?:ping)?|what\s+song|who\s+sings|sings?|singing|bands?|jams?|tunes?|beats?|radio)\b",
    re.I,
)

_WIN_COMPACT_CRITERIA: Dict[str, str] = {
    "music_play_local": "Play local FLAC by mood, genre, artist, or track",
    "music_play_online": "Play new, obscure, non-local song or online vibe",
    "music_control": "Pause, resume, skip, stop, queue, now playing",
    "audio_control": "System volume %, up/down, mute speakers or mic",
    "launch_app": "Open or launch a Windows app or game",
    "agy_status": "Check Antigravity or coding agent status/progress (explicit agent mention only)",
    "ask_agy": "Ask Antigravity or delegate deep long-horizon task",
    "screen_context": "Inspect visible UI/window/error on screen right now (not background processes or mpv)",
    "web_search": "Live info, news, prices, game wiki, facts",
    "desktop_task": "Check local files/folders, run commands, PC stats, OS tasks",
    "conversation": "Casual chat, general Q&A, explanations (no PC files/tools)",
}


class WinDecisionRouter(GeminiDecisionDispatcher):
    """Decision 2 router for Windows Gideon with compact criteria."""

    def __init__(self, schema_path: Path | str = WIN_SCHEMA_PATH, timeout_s: Optional[float] = None) -> None:
        if timeout_s is None:
            raw_timeout = os.environ.get("GIDEON_DECISION_TIMEOUT_S", "").strip()
            try:
                parsed = float(raw_timeout) if raw_timeout else 2.5
                timeout_s = parsed if parsed > 0 else 2.5
            except ValueError:
                timeout_s = 2.5
        super().__init__(schema_path=schema_path, timeout_s=timeout_s, compact_criteria=True)
        self.criteria = {
            k: _WIN_COMPACT_CRITERIA.get(k, v)
            for k, v in self.criteria.items()
        }

    @staticmethod
    def _should_check_local_music(text: str) -> bool:
        raw = (text or "").strip()
        if not raw:
            return False
        cleaned = _WAKE_PREFIX_RE.sub("", raw).strip()
        cleaned = re.sub(r"[.!,\s]+$", "", cleaned).strip()
        if not cleaned:
            return False
        if _MUSIC_CUE_RE.search(cleaned):
            # Ignore system audio phrases like "turn volume up" unless explicit song/track/music cues
            if re.match(r"^(?:turn|set|raise|lower)\s+(?:the\s+)?(?:system\s+)?volume\b", cleaned, re.I):
                return False
            return True
        return False

    def library_context_for(self, text: str) -> Optional[str]:
        """Return a compact local music library hint for Decision 1 when relevant."""
        if not self._should_check_local_music(text):
            return None
        try:
            info = music_win.analyze_local_music_query(text, min_score=0.65, limit=3)
        except Exception:
            return None

        kind = info.get("kind")
        value = info.get("value")
        has_verb = bool(info.get("has_music_verb"))
        matches = info.get("matches") or []

        if kind in {"mood", "genre"} and has_verb and value:
            return f"[Local library: {kind}={value}]"
        if kind == "artist" and value:
            return f"[Local library: artist={value}]"

        strong = [m for m in matches if m.get("score", 0.0) >= 0.65]
        if strong and (has_verb or strong[0].get("score", 0.0) >= 0.82):
            labels = "; ".join(
                f"{m.get('artist', '')} - {m.get('title', '')} ({m.get('score', 0.0):.2f})".strip(" -")
                for m in strong[:3]
            )
            return f"[Local library matches: {labels}]"

        if has_verb and info.get("query") and not info.get("is_complex"):
            return "[Local library matches: none]"
        return None

    def _choice_payload(self, text: str) -> Dict[str, Any]:
        ctx = self.library_context_for(text)
        enriched = f"{text}\n{ctx}" if ctx else text
        return super()._choice_payload(enriched)

    def _fallback_predict(self, text: str) -> Tuple[str, float, Dict[str, float]]:
        """Fall back safely to conversation without loading any local model."""
        self.fallback_count += 1
        logger.warning("Decision router unavailable; falling back cleanly to 'conversation'.")
        return "conversation", 0.0, {"conversation": 1.0}

    def classify(self, text: str) -> Tuple[str, float, Dict[str, float]]:
        intent, conf, probs = self.predict(text)
        return intent, conf, probs
