"""Gemini Decision 2 Tier-1 intent router for GIDEON Windows.

Uses ``gemini-decision-2`` first with ``gemini-decision-1`` as an API fallback
for redundancy. Missing keys, timeouts, or exhausted keys fall back cleanly to
``conversation`` without loading any local model.

Wire contract (no training or calibration involved)::

    POST https://generativelanguage.googleapis.com/v1beta/decisions
    x-goog-api-key: <key from GEMINI_API_KEY / GEMINI_API_KEYS>
    {"model": "gemini-decision-2", "input": <text or typed blocks>,
     "questions": {"intent": {"type": "choice", "instructions": "...",
                              "criteria": {<intent_id>: <description>, ...}}}}

Secrets are read from the environment only. Nothing is logged except status.
"""
from __future__ import annotations

import base64
from email.utils import parsedate_to_datetime
import json
import logging
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

import httpx

logger = logging.getLogger("gideon.decision_router")

DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DECISION_MODEL = "gemini-decision-2"
DECISION_FALLBACK_MODELS: Tuple[str, ...] = ("gemini-decision-1",)
DEFAULT_TIMEOUT_S = 2.0
SCHEMA_PATH = Path(__file__).resolve().parent / "intents_schema_win.json"
_INTENT_INSTRUCTIONS = "Pick the best intent for the voice command."

# Hot-reloadable key pool file (one key per line; ``#`` starts a comment).
DEFAULT_KEYS_FILE = Path.home() / ".config" / "gideon" / "gemini_keys.txt"

# Rate-limit backoff. 62s covers a rolling 1-minute TPM window plus margin.
DEFAULT_COOLDOWN_S = 62.0
RETRY_AFTER_MIN_S = 5.0
RETRY_AFTER_MAX_S = 3600.0
_COOLDOWN_ESCALATION_S = (62.0, 180.0, 600.0)
_MODEL_COOLDOWN_S = 90.0
_MODEL_NOT_FOUND_COOLDOWN_S = 3600.0
_MODEL_BAD_REQ_COOLDOWN_S = 300.0
_AUTH_ERROR_COOLDOWN_S = 300.0
_MAX_COMPACT_CRITERIA_CHARS = 55


class DecisionAPIError(RuntimeError):
    """Decision API request failed or returned an unusable payload."""


def gemini_keys_file_path() -> Optional[Path]:
    """Resolve the optional key-pool file, or ``None`` when disabled."""
    raw = os.environ.get("GIDEON_GEMINI_KEYS_FILE")
    if raw is not None:
        cleaned = raw.strip()
        if not cleaned:  # explicitly disabled
            return None
        return Path(cleaned).expanduser()
    return DEFAULT_KEYS_FILE


def _read_keys_file(path: Path) -> Tuple[str, ...]:
    """Parse one-key-per-line file; blank lines and ``#`` comments are ignored."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ()
    keys: list[str] = []
    for line in text.splitlines():
        # ``#`` may start a full-line comment or trail a key inline.
        candidate = line.split("#", 1)[0].strip()
        if candidate:
            keys.append(candidate)
    return tuple(keys)


def gemini_api_keys() -> Tuple[str, ...]:
    """Read API keys from the key file and the environment; preserve order.

    Sources are merged as key file -> ``GEMINI_API_KEY`` -> ``GEMINI_API_KEYS``
    with duplicates dropped so a key listed twice is only rotated once.
    """
    candidates: list[str] = []
    keys_file = gemini_keys_file_path()
    if keys_file is not None:
        candidates.extend(_read_keys_file(keys_file))
    single = os.environ.get("GEMINI_API_KEY", "")
    if single.strip():
        candidates.append(single.strip())
    for part in os.environ.get("GEMINI_API_KEYS", "").split(","):
        if part.strip():
            candidates.append(part.strip())
    seen: set[str] = set()
    unique: list[str] = []
    for key in candidates:
        if key not in seen:
            seen.add(key)
            unique.append(key)
    return tuple(unique)


def select_rest_gemini_keys(all_keys: Iterable[str]) -> Tuple[str, ...]:
    """Reserve Keys #1-#2 for REST pools when 3+ Gemini keys are configured."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in all_keys:
        key = str(raw or "").strip()
        if key and key not in seen:
            seen.add(key)
            cleaned.append(key)
    if len(cleaned) >= 3:
        return tuple(cleaned[:2])
    return tuple(cleaned)


def parse_retry_after_seconds(headers: Any) -> Optional[float]:
    """Parse numeric or HTTP-date ``Retry-After`` headers into seconds."""
    if headers is None:
        return None
    header: Any = None
    try:
        header = headers.get("Retry-After")
        if header is None or not str(header).strip():
            header = headers.get("retry-after")
    except Exception:
        return None
    if header is None:
        return None
    raw = str(header).strip()
    if not raw:
        return None
    try:
        val = float(raw)
        if math.isfinite(val):
            return val
    except (TypeError, ValueError):
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            delta = dt.timestamp() - time.time()
            if math.isfinite(delta):
                return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def compact_criteria_enabled() -> bool:
    """Resolve ``GIDEON_DECISION_COMPACT_CRITERIA`` (default: enabled)."""
    raw = os.environ.get("GIDEON_DECISION_COMPACT_CRITERIA")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _generic_compact(description: str) -> str:
    """Compact an intent description to a short telegraphic phrase."""
    text = re.sub(r"\([^)]*\)", " ", description)
    text = re.sub(r"^\s*pass-?through\s*:\s*", "", text, flags=re.I)
    text = text.split("->")[0]
    text = " ".join(text.split()).strip(" -;,")
    if len(text) > _MAX_COMPACT_CRITERIA_CHARS:
        text = text[: _MAX_COMPACT_CRITERIA_CHARS + 1].rsplit(" ", 1)[0].rstrip(" ,;-")
    return text or description.strip()[:_MAX_COMPACT_CRITERIA_CHARS]


def load_intent_criteria(
    schema_path: Path | str = SCHEMA_PATH, compact: Optional[bool] = None
) -> Dict[str, str]:
    """Load all intent descriptions from ``intents_schema_win.json``.

    ``compact`` (default from ``GIDEON_DECISION_COMPACT_CRITERIA``) shortens
    every description into a high-signal phrase, cutting the serialized
    ``questions`` payload roughly in half for extra TPM headroom.
    """
    if compact is None:
        compact = compact_criteria_enabled()
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    criteria: Dict[str, str] = {}
    for intent_id, meta in schema.items():
        if not isinstance(meta, dict):
            continue
        description = str(meta.get("description", "")).strip()
        key = str(intent_id)
        criteria[key] = _generic_compact(description) if compact else description
    return criteria


class GeminiDecisionDispatcher:
    """Decision 2 classifier with Decision 1 API fallback and safe conversation fallback."""

    def __init__(
        self,
        api_keys: Optional[Iterable[str]] = None,
        schema_path: Path | str = SCHEMA_PATH,
        timeout_s: Optional[float] = None,
        client: Optional[httpx.Client] = None,
        compact_criteria: Optional[bool] = None,
    ) -> None:
        # Explicit keys pin the pool; otherwise the keys file is hot-reloadable.
        self._explicit_keys = api_keys is not None
        self._keys_file: Optional[Path] = None if self._explicit_keys else gemini_keys_file_path()
        if api_keys is None:
            api_keys = select_rest_gemini_keys(gemini_api_keys())
        self.api_keys: Tuple[str, ...] = tuple(k.strip() for k in api_keys if k and k.strip())
        self._key_index = 0
        self._key_lock = threading.Lock()
        self._cooldown_until: Dict[str, float] = {}
        self._rate_limit_strikes: Dict[str, int] = {}
        self._model_key_cooldown_until: Dict[Tuple[str, str], float] = {}
        self._model_key_strikes: Dict[Tuple[str, str], int] = {}
        self._model_cooldown_until: Dict[str, float] = {}
        self._keys_file_sig = self._keys_file_signature()
        self.schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
        self.criteria = load_intent_criteria(schema_path, compact=compact_criteria)
        raw_timeout = os.environ.get("GIDEON_DECISION_TIMEOUT_S")
        self.timeout_s = float(timeout_s if timeout_s is not None else (raw_timeout or DEFAULT_TIMEOUT_S))
        self._client = client if client is not None else httpx.Client(
            timeout=httpx.Timeout(self.timeout_s),
            headers={"Content-Type": "application/json"},
        )
        self._owns_client = client is None
        self._last_prediction: Optional[Tuple[str, str, float, float]] = None
        self.last_model_used: Optional[str] = None
        self.preferred_model: str = "auto"
        self.fallback_count = 0

    def set_preferred_model(self, model: str) -> str:
        norm = str(model or "auto").strip().lower()
        if norm not in {"auto", "gemini-decision-2", "gemini-decision-1", "local-reflex"}:
            raise ValueError(f"Unsupported decision router model: {model!r}")
        self.preferred_model = norm
        return self.preferred_model

    def __repr__(self) -> str:  # never leak keys via logs/reprs
        return (
            f"GeminiDecisionDispatcher(keys={len(self.api_keys)}, "
            f"intents={len(self.criteria)}, timeout_s={self.timeout_s}, "
            f"fallbacks={self.fallback_count})"
        )

    def close(self) -> None:
        """Close the persistent keep-alive client (no-op for injected clients)."""
        if self._owns_client:
            self._client.close()

    # ------------------------------------------------------------------
    # Hot-reloadable key pool
    # ------------------------------------------------------------------
    def _keys_file_signature(self) -> Optional[Tuple[bool, int, int]]:
        """Cheap ``(exists, mtime_ns, size)`` stamp used to detect file edits."""
        path = self._keys_file
        if path is None:
            return None
        try:
            stat = path.stat()
        except OSError:
            return (False, 0, 0)
        return (True, stat.st_mtime_ns, stat.st_size)

    def _refresh_keys(self) -> None:
        """Reload the key pool when the keys file was created, edited or deleted."""
        path = self._keys_file
        if path is None:
            return
        if self._keys_file_signature() == self._keys_file_sig:
            return
        with self._key_lock:
            signature = self._keys_file_signature()
            if signature == self._keys_file_sig:
                return
            self._keys_file_sig = signature
            fresh = select_rest_gemini_keys(gemini_api_keys())
            self.api_keys = fresh
            live = set(fresh)
            # Preserve cooldowns/strikes for surviving keys, prune removed ones.
            for tracked in list(self._cooldown_until):
                if tracked not in live:
                    del self._cooldown_until[tracked]
            for tracked in list(self._rate_limit_strikes):
                if tracked not in live:
                    del self._rate_limit_strikes[tracked]
            for tracked_pair in list(self._model_key_cooldown_until):
                if tracked_pair[1] not in live:
                    del self._model_key_cooldown_until[tracked_pair]
            for tracked_pair in list(self._model_key_strikes):
                if tracked_pair[1] not in live:
                    del self._model_key_strikes[tracked_pair]
            self._key_index = self._key_index % len(fresh) if fresh else 0
        logger.info("Reloaded Gemini key pool from disk (%d key(s))", len(fresh))

    def key_pool_status(self) -> Dict[str, Any]:
        """Return aggregate pool health. Never exposes key material."""
        self._refresh_keys()
        with self._key_lock:
            now = time.monotonic()
            cooling = [
                key for key in self.api_keys if self._cooldown_until.get(key, 0.0) > now
            ]
            total = len(self.api_keys)
            next_recovery = min(
                (self._cooldown_until[key] - now for key in cooling), default=0.0
            )
        return {
            "total_keys": total,
            "available_keys": total - len(cooling),
            "cooling_down_keys": len(cooling),
            "next_recovery_s": round(max(next_recovery, 0.0), 3),
        }

    def _take_key(self, attempted: set[str], model: Optional[str] = None) -> Optional[str]:
        """Pick the next usable key, skipping cooled-down ones for this model."""
        with self._key_lock:
            keys = self.api_keys
            if not keys:
                return None
            now = time.monotonic()
            start = self._key_index % len(keys)
            check_legacy_key_cd = model is None or model == DECISION_MODEL
            for offset in range(len(keys)):
                index = (start + offset) % len(keys)
                key = keys[index]
                if key in attempted:
                    continue
                if check_legacy_key_cd and self._cooldown_until.get(key, 0.0) > now:
                    continue
                if model is not None and self._model_key_cooldown_until.get((model, key), 0.0) > now:
                    continue
                self._key_index = (index + 1) % len(keys)
                return key
        return None

    def _record_success(self, key: str, model: Optional[str] = None) -> None:
        with self._key_lock:
            now = time.monotonic()
            if model is None or model == DECISION_MODEL:
                self._rate_limit_strikes.pop(key, None)
                if self._cooldown_until.get(key, 0.0) <= now:
                    self._cooldown_until.pop(key, None)
            if model is not None:
                self._model_key_strikes.pop((model, key), None)
                if self._model_key_cooldown_until.get((model, key), 0.0) <= now:
                    self._model_key_cooldown_until.pop((model, key), None)

    def _record_rate_limit(self, key: str, response: Any, model: Optional[str] = None) -> float:
        """Cool ``key`` down for ``model``, honouring ``Retry-After`` and escalating streaks."""
        headers = getattr(response, "headers", None)
        retry_after = parse_retry_after_seconds(headers)
        with self._key_lock:
            is_primary = model is None or model == DECISION_MODEL
            if model is not None:
                pair = (model, key)
                strikes = self._model_key_strikes.get(pair, 0) + 1
                self._model_key_strikes[pair] = strikes
            else:
                strikes = self._rate_limit_strikes.get(key, 0) + 1
            if is_primary:
                self._rate_limit_strikes[key] = strikes
            if retry_after is not None:
                cooldown = min(max(retry_after, RETRY_AFTER_MIN_S), RETRY_AFTER_MAX_S)
            else:
                step = min(strikes - 1, len(_COOLDOWN_ESCALATION_S) - 1)
                cooldown = _COOLDOWN_ESCALATION_S[step]
            until = time.monotonic() + cooldown
            if model is not None:
                self._model_key_cooldown_until[(model, key)] = max(
                    self._model_key_cooldown_until.get((model, key), 0.0), until
                )
            if is_primary:
                self._cooldown_until[key] = max(self._cooldown_until.get(key, 0.0), until)
        return cooldown

    def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Post with key rotation and model fallback (Decision 2 -> Decision 1)."""
        self._refresh_keys()
        if not self.api_keys:
            raise DecisionAPIError("no Gemini API key configured")

        pref = str(getattr(self, "preferred_model", "auto") or "auto").strip().lower()
        if pref == "local-reflex":
            raise DecisionAPIError("Decision API disabled (local-reflex mode)")
        if pref in {"gemini-decision-2", "gemini-decision-1"}:
            primary = pref
            candidates = [pref]
        else:
            primary = str(payload.get("model") or DECISION_MODEL).strip() or DECISION_MODEL
            candidates = [primary, *(m for m in DECISION_FALLBACK_MODELS if m != primary)]
        now = time.monotonic()
        active_models = [m for m in candidates if self._model_cooldown_until.get(m, 0.0) <= now]
        if not active_models:
            raise DecisionAPIError("all Decision models are in cooldown")

        deadline = now + max(self.timeout_s * 1.5, 2.5)
        any_attempted = False
        last_error: Optional[BaseException] = None
        for model_idx, model in enumerate(active_models):
            if time.monotonic() >= deadline:
                last_error = DecisionAPIError("Decision routing deadline exceeded")
                break
            req_payload = payload if payload.get("model") == model else {**payload, "model": model}
            attempted: set[str] = set()
            saw_5xx = False
            model_switched = False
            while True:
                if time.monotonic() >= deadline:
                    last_error = DecisionAPIError("Decision routing deadline exceeded")
                    break
                key = self._take_key(attempted, model=model)
                if key is None:
                    break
                attempted.add(key)
                any_attempted = True
                try:
                    response = self._client.post(
                        DECISIONS_URL,
                        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                        json=req_payload,
                    )
                except Exception as exc:  # timeouts, DNS/connect failures, mocked errors
                    last_error = exc
                    logger.warning("Decision (%s) transport error (%s)", model, type(exc).__name__)
                    continue
                status = getattr(response, "status_code", None)
                if status == 200:
                    self._record_success(key, model=model)
                    try:
                        data = response.json()
                    except Exception as exc:
                        last_error = exc
                        logger.warning("Decision (%s) returned unreadable JSON: %s", model, exc)
                        continue
                    if not isinstance(data, dict):
                        last_error = DecisionAPIError(f"Decision ({model}) response is not an object")
                        continue
                    self.last_model_used = model
                    return data
                if status == 429:
                    cooldown = self._record_rate_limit(key, response, model=model)
                    last_error = DecisionAPIError(f"Decision ({model}) HTTP 429")
                    logger.warning("Decision (%s) HTTP 429; key cooling down %.0fs", model, cooldown)
                    continue
                if status in {401, 403}:
                    cooldown = _AUTH_ERROR_COOLDOWN_S
                    until = time.monotonic() + cooldown
                    with self._key_lock:
                        if model is not None:
                            self._model_key_cooldown_until[(model, key)] = max(
                                self._model_key_cooldown_until.get((model, key), 0.0), until
                            )
                        if model is None or model == DECISION_MODEL:
                            self._cooldown_until[key] = max(
                                self._cooldown_until.get(key, 0.0), until
                            )
                    last_error = DecisionAPIError(f"Decision ({model}) HTTP {status}")
                    logger.warning(
                        "Decision (%s) HTTP %s; cooling key %.0fs and rotating",
                        model,
                        status,
                        cooldown,
                    )
                    continue
                if isinstance(status, int) and 500 <= status < 600:
                    saw_5xx = True
                    last_error = DecisionAPIError(f"Decision ({model}) HTTP {status}")
                    logger.warning("Decision (%s) HTTP %s; rotating key", model, status)
                    continue
                last_error = DecisionAPIError(f"Decision ({model}) HTTP {status}")
                if model_idx + 1 < len(active_models) and status in {400, 404}:
                    cooldown = _MODEL_NOT_FOUND_COOLDOWN_S if status == 404 else _MODEL_BAD_REQ_COOLDOWN_S
                    self._model_cooldown_until[model] = time.monotonic() + cooldown
                    logger.warning(
                        "Decision (%s) HTTP %s; cooling model %.0fs and falling back to %s",
                        model,
                        status,
                        cooldown,
                        active_models[model_idx + 1],
                    )
                    model_switched = True
                    break
                raise last_error
            if not model_switched and saw_5xx and model_idx + 1 < len(active_models):
                self._model_cooldown_until[model] = time.monotonic() + _MODEL_COOLDOWN_S
                logger.warning(
                    "Decision (%s) exhausted keys on 5xx; falling back to %s",
                    model,
                    active_models[model_idx + 1],
                )
            elif not model_switched and model_idx + 1 < len(active_models):
                logger.warning(
                    "Decision (%s) exhausted keys; falling back to %s",
                    model,
                    active_models[model_idx + 1],
                )
        if not any_attempted:
            raise DecisionAPIError("all Gemini API keys are in cooldown")
        raise DecisionAPIError("all Gemini API keys failed") from last_error


    # ------------------------------------------------------------------
    # Classification and safe fallback
    # ------------------------------------------------------------------
    @staticmethod
    def _probability(value: Any) -> float:
        probability = float(value)
        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            raise DecisionAPIError("invalid probability")
        return probability

    @staticmethod
    def _as_probability_dict(raw: Any, labels: Any = None) -> Dict[str, float]:
        if isinstance(raw, dict):
            return {str(k): GeminiDecisionDispatcher._probability(v) for k, v in raw.items()}
        probs: Dict[str, float] = {}
        for index, value in enumerate([] if raw is None else raw):
            label = getattr(labels, "get", lambda _i, _d=None: None)(index)
            probs[str(label if label is not None else index)] = GeminiDecisionDispatcher._probability(value)
        return probs

    def _fallback_predict(self, text: str) -> Tuple[str, float, Dict[str, float]]:
        """Never load a local model; fail over to a safe conversation result."""
        self.fallback_count += 1
        logger.warning("Decision unavailable; falling back cleanly to 'conversation'.")
        return "conversation", 0.0, {"conversation": 1.0}

    @staticmethod
    def _choice_payload(text: str) -> Dict[str, Any]:
        return {
            "model": DECISION_MODEL,
            "input": text,
            "questions": {
                "intent": {
                    "type": "choice",
                    "instructions": _INTENT_INSTRUCTIONS,
                    "criteria": {},  # filled per instance from the intent schema
                }
            },
        }

    def predict(self, text: str) -> Tuple[str, float, Dict[str, float]]:
        """Return ``(intent_id, confidence, probabilities)``."""
        payload = self._choice_payload(text)
        payload["questions"]["intent"]["criteria"] = dict(self.criteria)
        try:
            data = self._post(payload)
            answer = data["answers"]["intent"]
            if answer.get("type") != "choice":
                raise DecisionAPIError(f"unexpected answer type: {answer.get('type')!r}")
            intent = str(answer["choice"])
            if intent not in self.criteria:
                raise DecisionAPIError("choice is not a configured intent")
            confidence = self._probability(answer.get("confidence", 0.0))
            probs = self._as_probability_dict(answer.get("probabilities") or {})
        except Exception as exc:
            logger.warning("Decision prediction failed (%s); using safe conversation fallback", exc)
            return self._fallback_predict(text)
        self._last_prediction = (text, intent, confidence, time.monotonic())
        return intent, confidence, probs

    def peek_cached_intent(self, text: str, max_age_s: float = 10.0) -> Optional[str]:
        """Return the last predicted intent when ``text`` matches and is fresh."""
        cached = self._last_prediction
        if not cached:
            return None
        cached_text, intent, _confidence, ts = cached
        if cached_text == text and (time.monotonic() - ts) <= max_age_s:
            return intent
        return None

    # ------------------------------------------------------------------
    # Browser step demonstration: one pass, text + image + three questions
    # ------------------------------------------------------------------
    def decide_browser_step(
        self,
        goal: str,
        dom_snippet: str,
        candidates: Dict[str, str],
        screenshot_png_bytes: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        """Choose an action and check modal/goal state in a single Decision 1 call.

        Returns a dict with ``candidate_action``, its confidence/probabilities,
        ``has_blocking_modal``, ``goal_complete`` and raw usage. Unlike intent
        prediction, this has no local model fallback, so API errors propagate.
        """
        if not candidates:
            raise ValueError("candidates must contain at least one action")
        blocks: list[Dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"Goal: {goal}\n\nDOM snippet:\n{dom_snippet}\n\n"
                    "Candidate actions (id: description):\n"
                    + json.dumps({k: str(v) for k, v in candidates.items()}, ensure_ascii=False)
                ),
            }
        ]
        if screenshot_png_bytes:
            blocks.append(
                {
                    "type": "image",
                    "data": base64.b64encode(bytes(screenshot_png_bytes)).decode("ascii"),
                    "mime_type": "image/png",
                }
            )
        payload = {
            "model": DECISION_MODEL,
            "input": blocks,
            "questions": {
                "candidate_action": {
                    "type": "choice",
                    "instructions": (
                        "Select the candidate action that best advances the goal "
                        "given the screenshot and DOM; avoid actions blocked by a modal."
                    ),
                    "criteria": {str(k): str(v) for k, v in candidates.items()},
                },
                "has_blocking_modal": {
                    "type": "noul",
                    "instructions": (
                        "Return the probability that a blocking modal dialog is "
                        "visible and prevents normal interaction with the page."
                    ),
                },
                "goal_complete": {
                    "type": "noul",
                    "instructions": (
                        "Return the probability that the stated goal is already "
                        "fully achieved in the screenshot and DOM."
                    ),
                },
            },
        }
        data = self._post(payload)
        answers = data.get("answers") or {}
        if not isinstance(answers, dict):
            raise DecisionAPIError("Decision 1 answers is not an object")

        def _noul(name: str) -> float:
            answer = answers.get(name) or {}
            if not isinstance(answer, dict):
                raise DecisionAPIError(f"invalid {name} answer")
            return self._probability(answer.get("noul", answer.get("confidence", 0.0)))

        choice = answers.get("candidate_action") or {}
        if not isinstance(choice, dict) or not choice.get("choice"):
            raise DecisionAPIError("Decision 1 returned no candidate_action choice")
        if str(choice["choice"]) not in {str(key) for key in candidates}:
            raise DecisionAPIError("Decision 1 choice is not a candidate action")
        return {
            "candidate_action": str(choice["choice"]),
            "confidence": self._probability(choice.get("confidence", 0.0)),
            "probabilities": self._as_probability_dict(choice.get("probabilities") or {}),
            "has_blocking_modal": _noul("has_blocking_modal"),
            "goal_complete": _noul("goal_complete"),
            "usage": data.get("usage") or {},
        }
