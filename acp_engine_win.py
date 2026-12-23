"""Antigravity ACP engine (``agy acp``) for GIDEON Windows.

This is the lean warm backend behind ``daemon.agy`` (engine id ``agy``). It
speaks the Agent Client Protocol over stdio to the Antigravity CLI, keeps one
session warm across follow-up turns, streams text to Fish Audio, and tears the
whole process down on shutdown or idle TTL so RAM returns to zero.

Lifecycle:
- Lazy start on the first routed turn (cold start ~3.4s for auth + session).
- Warm turns reuse the ACP session and shell out ~2k new input tokens with the
  system/tool context cached.
- ``shutdown()`` sends ``session/close``, closes stdin, and force-kills the
  process tree only if it does not exit cleanly. The engine can start again.
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import logging
import os
import re
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Optional, Sequence

from acp_transport_win import ACPEOF, ACPError, ACPTransport
from engines_win import (
    ROOT,
    _describe_codex_tool_item,
    _kill_proc_tree,
    _sanitized_agent_env,
    _truncate_hud_label,
    _tts_current_gen,
    _tts_queue_sentence,
    extract_tts_chunks,
    render_gideon_win_instructions,
    resolve_agy_bin,
)
from hud_status_win import HudActivity, activity_for_codex_item
from tts_win import clean_text_for_tts

logger = logging.getLogger("gideon.win.agy_acp")

LOCAL_APP_DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
DEFAULT_AGY_HOME = LOCAL_APP_DATA / "gideon-win" / "antigravity"
DEFAULT_AGY_APP_DATA_DIR = "antigravity-acp"
DEFAULT_AGY_WORKSPACE = LOCAL_APP_DATA / "gideon-win" / "agy_workspace"
DEFAULT_AGY_MODEL = "gemini-helium"
DEFAULT_AGY_EFFORT = "high"

ACP_PROTOCOL_VERSION = 1
MODEL_CONFIG_ID = "model"
THOUGHT_LEVEL_CONFIG_ID = "thought_level"
EFFORT_LEVELS = ("none", "low", "medium", "high", "xhigh", "max")
_QUOTA_ERROR_RE = re.compile(
    r"usage[\s_-]*limit|rate[\s_-]*limit|\b429\b|quota|credits|exhausted|"
    r"resource[\s_-]*exhausted|too many requests|subscription[\s_-]*required",
    re.IGNORECASE,
)
DEFAULT_CANCEL_SETTLE_TIMEOUT_S = 2.5

_MODEL_ALIASES = {
    "helium": "gemini-helium",
    "hydrogen": "gemini-4-hydrogen",
    "neon": "gemini-4-neon",
    "carbon": "gemini-4-carbon",
}


class AgyAcpError(RuntimeError):
    """Raised when Antigravity ACP cannot start or fails a turn."""

    def __init__(self, message: str, *, is_quota: bool = False) -> None:
        super().__init__(message)
        self.raw_message = message
        self.is_quota = bool(is_quota)


def _normalize_effort(raw: Any) -> str:
    level = str(raw or "").strip().lower().replace("_", "-")
    if level in {"extra", "extra-high", "extra high", "xhigh-high"}:
        return "xhigh"
    if level in {"none", "off", "disabled"}:
        return "none"
    if level == "max":
        return "max"
    return level if level in EFFORT_LEVELS else ""


def _split_model_effort(raw: str) -> tuple[str, Optional[str]]:
    text = str(raw or "").strip()
    low = text.lower()
    for lvl in ("xhigh", "medium", "high", "low", "max"):
        suffix = f"-{lvl}"
        if low.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)], lvl
    return text, None


def _pick_model_value(requested: str, values: list[str]) -> Optional[str]:
    if not values:
        return None
    req = str(requested or "").strip()
    low = req.lower()
    if not low:
        return None
    for value in values:
        if value.lower() == low:
            return value
    base, suffix = _split_model_effort(low)
    if suffix and base:
        for value in values:
            if value.lower() == base:
                return value
    alias = _MODEL_ALIASES.get(low) or _MODEL_ALIASES.get(base)
    if alias:
        for value in values:
            if value.lower() == alias:
                return value
    for value in values:
        vl = value.lower()
        if low in vl or vl in low or (base and (base in vl or vl in base)):
            return value
    return None


def _mime_type_for_image(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    return "image/png"


def _usage_int(data: dict[str, Any], *keys: str) -> int:
    for key in keys:
        if key in data and data[key] is not None:
            try:
                return max(0, int(data[key]))
            except (TypeError, ValueError):
                return 0
    return 0


def _normalize_usage(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out = {
        "input_tokens": _usage_int(raw, "inputTokens", "input_tokens"),
        "output_tokens": _usage_int(raw, "outputTokens", "output_tokens"),
        "thought_tokens": _usage_int(raw, "thoughtTokens", "thinking_tokens", "thought_tokens"),
        "cached_read_tokens": _usage_int(raw, "cachedReadTokens", "cache_read_tokens", "cached_read_tokens"),
        "cached_write_tokens": _usage_int(raw, "cachedWriteTokens", "cache_write_tokens", "cached_write_tokens"),
        "total_tokens": _usage_int(raw, "totalTokens", "total_tokens"),
    }
    return out


class WinAgyAcpEngine:
    """Lean warm Antigravity ACP engine for Windows Gideon."""

    name = "agy"

    def __init__(
        self,
        bus: Any,
        tts: Any,
        *,
        on_proc_change: Optional[Callable[[], Any]] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        agy_bin: str = "agy",
        home_dir: Optional[Path | str] = None,
        workspace_dir: Optional[Path | str] = None,
        app_data_dir: Optional[str] = None,
        preamble: Optional[str] = None,
        extra_args: Optional[Sequence[str]] = None,
        cancel_settle_timeout_s: float = DEFAULT_CANCEL_SETTLE_TIMEOUT_S,
    ) -> None:
        self.bus = bus
        self.tts = tts
        self._on_proc_change = on_proc_change
        self.agy_bin = agy_bin
        self.home_dir = Path(
            home_dir
            or os.environ.get("GIDEON_AGY_HOME", "").strip()
            or DEFAULT_AGY_HOME
        ).expanduser()
        self.workspace_dir = Path(
            workspace_dir
            or os.environ.get("GIDEON_AGY_WORKSPACE", "").strip()
            or DEFAULT_AGY_WORKSPACE
        ).expanduser()
        self.app_data_dir = (
            app_data_dir
            or os.environ.get("GIDEON_AGY_APP_DATA_DIR", "").strip()
            or DEFAULT_AGY_APP_DATA_DIR
        )
        self.extra_args = list(extra_args or ())

        raw_model = (
            model
            or os.environ.get("GIDEON_AGY_MODEL", "").strip()
            or DEFAULT_AGY_MODEL
        )
        base_model, model_effort = _split_model_effort(raw_model)
        self._requested_model = raw_model.strip() or DEFAULT_AGY_MODEL
        env_effort = os.environ.get("GIDEON_AGY_EFFORT", "").strip().lower()
        eff = (effort or env_effort or model_effort or DEFAULT_AGY_EFFORT).strip().lower()
        self.effort = _normalize_effort(eff) or DEFAULT_AGY_EFFORT
        self.model = base_model or DEFAULT_AGY_MODEL

        self.preamble = (
            preamble if preamble is not None else render_gideon_win_instructions()
        )
        self._auth_method = os.environ.get("GIDEON_AGY_AUTH_METHOD", "").strip()

        self._start_lock: Optional[asyncio.Lock] = None
        self._turn_lock: Optional[asyncio.Lock] = None
        self._transport: Optional[ACPTransport] = None
        self._session_id: Optional[str] = None
        self._agent_info: dict[str, Any] = {}
        self._agent_capabilities: dict[str, Any] = {}
        self._config_options: list[dict[str, Any]] = []
        self.modes: list[dict[str, str]] = []
        self.mode = (
            os.environ.get("GIDEON_AGY_MODE", "").strip().lower()
            or os.environ.get("GIDEON_AGY_EXECUTION_MODE", "").strip().lower()
        )
        self._requested_mode = self.mode
        self._conn_state = "stopped"
        self._closed = False
        self._cancel_settle_timeout = max(0.2, float(cancel_settle_timeout_s))

        self._turn_generation = 0
        self._starting_turn = False
        self._turn_in_flight = False
        self._turn_done_event: Optional[asyncio.Event] = None
        self._prompt_task: Optional[asyncio.Task[None]] = None
        self._pending_reset_task: Optional[asyncio.Task[None]] = None

        self._cancel_requested = False
        self._cancelled = False
        self._last_turn_cancelled = False
        self._last_turn_result: dict[str, Any] = {}
        self.last_call_meta: dict[str, Any] = {}
        self.last_start_meta: dict[str, Any] = {}

        self._reply = ""
        self._sentence_buf = ""
        self._speak_turn = True
        self._speech_gen: Optional[int] = None
        self._turn_error: Optional[str] = None
        self._turn_started_ts = 0.0
        self._first_token_ts: Optional[float] = None
        self._turn_usage: dict[str, int] = {}
        self._turn_context_used: Optional[int] = None
        self._turn_context_size: Optional[int] = None
        self._active_tool_label = ""
        self.last_tool_calls: list[str] = []

        self.last_used_ts = 0.0

    # --------------------------------------------------------------- surface

    @property
    def last_turn_cancelled(self) -> bool:
        return self._last_turn_cancelled

    @property
    def last_turn_result(self) -> dict[str, Any]:
        return dict(self._last_turn_result)

    @property
    def is_turn_active(self) -> bool:
        return bool(
            self._starting_turn
            or self._turn_in_flight
            or (self._turn_done_event is not None and not self._turn_done_event.is_set())
        )

    @property
    def pid(self) -> Optional[int]:
        transport = self._transport
        if transport is not None and not transport.is_closed:
            return transport.pid
        return None

    @property
    def is_running(self) -> bool:
        transport = self._transport
        return bool(
            transport is not None
            and not transport.is_closed
            and self._session_id
            and self._conn_state == "ready"
        )

    @property
    def is_warm(self) -> bool:
        return self.is_running

    # ------------------------------------------------------------ lifecycle

    def _build_argv(self) -> list[str]:
        argv = [
            resolve_agy_bin(self.agy_bin),
            "acp",
            "--app-data-dir",
            self.app_data_dir,
            "--gemini-dir",
            str(self.home_dir),
            "--disable-telemetry",
        ]
        if os.environ.get("GIDEON_AGY_DEFAULT_CUSTOMIZATIONS", "").strip() != "1":
            argv.append("--include-default-customizations=false")
        skip_perms = any(
            os.environ.get(key, "").strip().lower() in {"1", "true", "yes", "on"}
            for key in (
                "GIDEON_AGY_SKIP_PERMISSIONS",
                "GIDEON_AGY_ACP_SKIP_PERMISSIONS",
            )
        )
        if skip_perms:
            argv.append("--dangerously-skip-permissions")
        argv.extend(self.extra_args)
        return argv

    async def start(self) -> None:
        if self.is_running:
            return
        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self.is_running:
                return
            if self._transport is not None:
                old = self._transport
                self._transport = None
                self._session_id = None
                self._conn_state = "stopped"
                try:
                    await old.close(graceful=False)
                except Exception:
                    logger.debug("Antigravity ACP old transport cleanup failed", exc_info=True)
            self._closed = False
            await self._connect()

    async def _connect(self) -> None:
        self._conn_state = "starting"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        transport = ACPTransport(
            self._build_argv(),
            cwd=str(self.home_dir),
            env=_sanitized_agent_env(),
            log=logger,
            kill_tree_fn=_kill_proc_tree,
            creationflags=creationflags,
        )
        self._transport = transport
        transport.on_notification("session/update", self._on_session_update)
        transport.on_request("session/request_permission", self._on_permission_request)
        try:
            connect_t0 = time.monotonic()
            await transport.start()
            t_init = time.monotonic()
            init_result = await transport.request(
                "initialize",
                {
                    "protocolVersion": ACP_PROTOCOL_VERSION,
                    "clientInfo": {"name": "gideon-win", "version": "0.1.0"},
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                },
                timeout=30.0,
            )
            init_s = time.monotonic() - t_init
            version = init_result.get("protocolVersion")
            if version != ACP_PROTOCOL_VERSION:
                raise AgyAcpError(
                    f"Antigravity ACP protocol mismatch: agent={version!r}, expected={ACP_PROTOCOL_VERSION}"
                )
            self._agent_info = dict(init_result.get("agentInfo") or {})
            self._agent_capabilities = dict(init_result.get("agentCapabilities") or {})

            auth_methods = [
                str(m.get("id"))
                for m in (init_result.get("authMethods") or [])
                if isinstance(m, dict) and m.get("id")
            ]
            method = self._auth_method or (
                "oauth-personal" if "oauth-personal" in auth_methods else (auth_methods[0] if auth_methods else "")
            )
            auth_s = 0.0
            if method:
                t_auth = time.monotonic()
                try:
                    await transport.request(
                        "authenticate", {"methodId": method}, timeout=60.0
                    )
                except ACPError as exc:
                    raise AgyAcpError(
                        f"Antigravity ACP authentication failed ({exc.message}). "
                        "Run 'agy login' if needed."
                    ) from exc
                auth_s = time.monotonic() - t_auth

            session_params: dict[str, Any] = {
                "cwd": str(self.workspace_dir),
                "mcpServers": [],
            }
            if self.preamble.strip():
                session_params["_meta"] = {
                    "antigravity": {"systemPrompt": {"append": self.preamble}}
                }
            t_session = time.monotonic()
            session = await transport.request(
                "session/new", session_params, timeout=90.0
            )
            session_s = time.monotonic() - t_session
            session_id = session.get("sessionId")
            if not session_id:
                raise AgyAcpError("Antigravity ACP session/new returned no sessionId")
            self._session_id = str(session_id)
            self._config_options = [
                dict(o) for o in (session.get("configOptions") or []) if isinstance(o, dict)
            ]
            modes_payload = session.get("modes")
            if isinstance(modes_payload, dict):
                available = modes_payload.get("availableModes")
                if isinstance(available, list):
                    self.modes = [
                        {
                            "id": str(m.get("id") or "").strip(),
                            "name": str(m.get("name") or "").strip(),
                        }
                        for m in available
                        if isinstance(m, dict) and m.get("id")
                    ]
                current_mode = str(modes_payload.get("currentModeId") or "").strip().lower()
                if current_mode:
                    self.mode = current_mode
            option_mode = self._config_option_value("mode", category="mode")
            if option_mode:
                self.mode = str(option_mode).strip().lower()
            desired_effort = self.effort
            t_config = time.monotonic()
            await self._apply_model()
            await self._apply_effort(desired_effort)
            await self._apply_mode()
            config_s = time.monotonic() - t_config
            self._conn_state = "ready"
            self.last_used_ts = time.monotonic()
            self.last_start_meta = {
                "pid": self.pid,
                "version": str(self._agent_info.get("version") or "unknown"),
                "model": self.model,
                "effort": self.effort,
                "mode": self.mode or "default",
                "session_id": self._session_id,
                "auth_method": method or "none",
                "init_s": round(init_s, 3),
                "auth_s": round(auth_s, 3),
                "session_s": round(session_s, 3),
                "config_s": round(config_s, 3),
                "start_s": round(time.monotonic() - connect_t0, 3),
            }
            logger.info(
                "WinAgyAcpEngine started (version=%s, model=%s, effort=%s, pid=%s, session=%s, start=%.2fs auth=%.2fs)",
                self._agent_info.get("version") or "unknown",
                self.model,
                self.effort,
                self.pid,
                self._session_id,
                self.last_start_meta["start_s"],
                self.last_start_meta["auth_s"],
            )
            self._notify_proc_change()
        except BaseException as exc:
            self._conn_state = "stopped"
            self._session_id = None
            if self._transport is transport:
                self._transport = None
            try:
                await transport.close(graceful=False)
            except BaseException:
                logger.debug("Antigravity ACP transport cleanup failed", exc_info=True)
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, AgyAcpError):
                raise
            tail = ""
            try:
                if transport.stderr_tail:
                    tail = " | ".join(transport.stderr_tail[-3:])
            except Exception:
                pass
            detail = f": {exc}" if str(exc) else ""
            if tail:
                detail = f"{detail} [{_truncate_hud_label(tail, 160)}]"
            raise AgyAcpError(f"Antigravity ACP failed to start{detail}") from exc

    def _notify_proc_change(self) -> None:
        if self._on_proc_change is None:
            return
        try:
            self._on_proc_change()
        except Exception:
            pass

    def _session_capability(self, name: str) -> bool:
        caps = self._agent_capabilities.get("sessionCapabilities")
        if isinstance(caps, dict) and (name in caps or caps.get(name) is not None):
            return True
        if name == "load":
            return bool(self._agent_capabilities.get("loadSession"))
        return False

    # -------------------------------------------------------------- configs

    def _find_config_option(
        self, config_id: str, *, category: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        for option in self._config_options:
            if not isinstance(option, dict):
                continue
            if option.get("id") == config_id or option.get("configId") == config_id:
                return option
        if category:
            for option in self._config_options:
                if isinstance(option, dict) and option.get("category") == category:
                    return option
        return None

    @staticmethod
    def _advertised_values(option: dict[str, Any]) -> list[str]:
        values: list[str] = []
        for entry in option.get("options") or []:
            if isinstance(entry, dict) and entry.get("value") is not None:
                values.append(str(entry["value"]))
        return values

    def _config_option_value(
        self, config_id: str, *, category: Optional[str] = None
    ) -> Optional[str]:
        option = self._find_config_option(config_id, category=category)
        if option is None:
            return None
        value = option.get("currentValue")
        return str(value) if value is not None else None

    async def _set_config_option(self, config_id: str, value: str) -> Optional[str]:
        transport = self._transport
        session_id = self._session_id
        if transport is None or not session_id:
            return None
        result = await transport.request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
            timeout=15.0,
        )
        returned = result.get("configOptions")
        if isinstance(returned, list):
            self._config_options = [
                dict(o) for o in returned if isinstance(o, dict)
            ]
        return self._config_option_value(config_id) or value

    async def _apply_model(self) -> bool:
        option = self._find_config_option(MODEL_CONFIG_ID, category="model")
        if option is None:
            logger.debug("Antigravity ACP does not advertise a model config option")
            return False
        values = self._advertised_values(option)
        chosen = _pick_model_value(self._requested_model, values)
        if chosen is None:
            logger.warning(
                "Requested GIDEON_AGY_MODEL=%r not in advertised ACP models: %s",
                self._requested_model,
                values,
            )
            chosen = _pick_model_value(DEFAULT_AGY_MODEL, values)
        if chosen is None:
            current = self._config_option_value(MODEL_CONFIG_ID, category="model")
            if current:
                self.model = current
            return False
        current = self._config_option_value(MODEL_CONFIG_ID, category="model")
        if current == chosen:
            self.model = chosen
            logger.info("Antigravity ACP model already set to %s", chosen)
            return True
        try:
            confirmed = await self._set_config_option(MODEL_CONFIG_ID, chosen)
        except (ACPError, ACPEOF, asyncio.TimeoutError) as exc:
            logger.warning("Antigravity ACP model selection failed: %s", exc)
            if current:
                self.model = current
            return False
        self.model = confirmed or chosen
        logger.info("Antigravity ACP model -> %s", self.model)
        return True

    async def set_effort(self, new_effort: str) -> bool:
        level = _normalize_effort(new_effort)
        if not level:
            logger.warning("Unknown Antigravity effort level %r", new_effort)
            return False
        self.effort = level
        if not self.is_running:
            return True
        return await self._apply_effort(level)

    async def set_mode(self, new_mode: str) -> bool:
        mode = str(new_mode or "").strip().lower()
        if not mode:
            return False
        self._requested_mode = mode
        if not self.is_running:
            self.mode = mode
            return True
        return await self._apply_mode(mode)

    async def set_model(self, new_model: str) -> bool:
        raw = str(new_model or "").strip()
        if not raw:
            return False
        base_model, model_effort = _split_model_effort(raw)
        self._requested_model = raw
        self.model = base_model or DEFAULT_AGY_MODEL
        if model_effort:
            self.effort = _normalize_effort(model_effort) or self.effort
        if not self.is_running:
            return True
        ok = await self._apply_model()
        if model_effort:
            await self._apply_effort(self.effort)
        return ok

    async def _apply_mode(self, mode: Optional[str] = None) -> bool:
        target_mode = str(mode or self._requested_mode or "").strip().lower()
        if not target_mode:
            return True
        option = self._find_config_option("mode", category="mode")
        advertised = self._advertised_values(option) if option is not None else []
        mode_ids = [
            str(m.get("id") or "").strip().lower()
            for m in self.modes
            if m.get("id")
        ]
        allowed = [str(v).strip().lower() for v in advertised] or mode_ids
        if allowed and target_mode not in allowed:
            logger.warning(
                "Requested Antigravity mode %r not offered (available: %s)",
                target_mode,
                allowed,
            )
            return False
        current = str(self.mode or "").strip().lower()
        if current == target_mode:
            return True
        try:
            if option is not None:
                confirmed = await self._set_config_option("mode", target_mode)
                self.mode = str(confirmed or target_mode).strip().lower()
                logger.info("Antigravity ACP mode -> %s", self.mode)
                return True
            transport = self._transport
            if transport is not None and self._session_id and not transport.is_closed:
                result = await transport.request(
                    "session/set_mode",
                    {"sessionId": self._session_id, "modeId": target_mode},
                    timeout=10.0,
                )
                mode_id = ""
                if isinstance(result, dict):
                    mode_id = str(result.get("modeId") or result.get("currentModeId") or "").strip()
                self.mode = (mode_id or target_mode).lower()
                logger.info("Antigravity ACP mode -> %s", self.mode)
                return True
        except (ACPError, ACPEOF, asyncio.TimeoutError) as exc:
            logger.warning("Antigravity ACP mode selection failed: %s", exc)
            return False
        return False

    async def _apply_effort(self, effort: str) -> bool:
        level = _normalize_effort(effort) or str(effort or "").strip().lower()
        option = self._find_config_option(
            THOUGHT_LEVEL_CONFIG_ID, category="thought_level"
        )
        if option is None:
            logger.debug(
                "Antigravity ACP does not advertise a thought_level config option"
            )
            return False
        values = self._advertised_values(option)
        target = level if level in values else None
        if target is None and level == "max" and "xhigh" in values:
            target = "xhigh"
        if target is None:
            current = self._config_option_value(
                THOUGHT_LEVEL_CONFIG_ID, category="thought_level"
            )
            if current:
                self.effort = current
            logger.warning(
                "Requested Antigravity effort %r not offered (advertised: %s)",
                level,
                values,
            )
            return False
        current = self._config_option_value(
            THOUGHT_LEVEL_CONFIG_ID, category="thought_level"
        )
        if current == target:
            self.effort = target
            return True
        try:
            confirmed = await self._set_config_option(THOUGHT_LEVEL_CONFIG_ID, target)
        except (ACPError, ACPEOF, asyncio.TimeoutError) as exc:
            logger.warning("Antigravity ACP effort selection failed: %s", exc)
            if current:
                self.effort = current
            return False
        self.effort = confirmed or target
        logger.info("Antigravity ACP effort -> %s", self.effort)
        return True

    # ---------------------------------------------------------------- turns

    def _bus_set_thinking(
        self,
        *,
        detail: Optional[str] = None,
        activity: Optional[dict[str, Any]] = None,
    ) -> None:
        if self.bus is None:
            return
        kwargs: dict[str, Any] = {"engine": "agy", "model": self.model}
        if detail is not None:
            kwargs["detail"] = detail
        if activity is not None:
            kwargs["activity"] = activity
        try:
            self.bus.set_state("thinking", **kwargs)
            return
        except TypeError:
            if "activity" in kwargs:
                no_act = {k: v for k, v in kwargs.items() if k != "activity"}
                try:
                    self.bus.set_state("thinking", **no_act)
                    return
                except TypeError:
                    pass
            try:
                if detail is not None:
                    self.bus.set_state("thinking", detail)
                else:
                    self.bus.set_state("thinking")
            except TypeError:
                try:
                    self.bus.set_state("thinking")
                except TypeError:
                    pass

    def _start_prewarm(self, speak: bool) -> None:
        if not speak:
            return
        prewarm = getattr(self.tts, "prewarm_ws", None)
        if not callable(prewarm):
            return
        try:
            result = prewarm()
            if inspect.isawaitable(result):
                asyncio.create_task(result)
        except Exception:
            pass

    def _queue_sentence(self, sentence: str) -> None:
        cleaned = clean_text_for_tts(sentence)
        if cleaned and self._speak_turn:
            _tts_queue_sentence(self.tts, cleaned, self._speech_gen)

    def _flush_sentence_tail(self) -> None:
        if self._cancel_requested or self._cancelled:
            self._sentence_buf = ""
            return
        chunks, self._sentence_buf = extract_tts_chunks(self._sentence_buf, flush=True)
        for sentence in chunks:
            self._queue_sentence(sentence)

    def _speak_chunk(self, text: str) -> None:
        if self._cancel_requested or self._cancelled:
            return
        if not text:
            return
        self._sentence_buf += text
        self._reply += text
        chunks, self._sentence_buf = extract_tts_chunks(self._sentence_buf, flush=False)
        for sentence in chunks:
            self._queue_sentence(sentence)

    async def send_prompt(
        self,
        text: str,
        *,
        speak: bool = True,
        timeout_s: float = 90.0,
        image_paths: Optional[Sequence[str]] = None,
        effort: Optional[str] = None,
    ) -> str:
        if not str(text or "").strip() and not (image_paths or ()):
            return ""
        if self._turn_lock is None:
            self._turn_lock = asyncio.Lock()
        async with self._turn_lock:
            if self._pending_reset_task is not None and not self._pending_reset_task.done():
                try:
                    await asyncio.wait_for(self._pending_reset_task, timeout=3.0)
                except Exception:
                    pass
            if self.is_turn_active:
                await self.cancel_active_turn()
                event = self._turn_done_event
                if event is not None and not event.is_set():
                    try:
                        await asyncio.wait_for(event.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        await self.shutdown()

            self._cancel_requested = False
            self._cancelled = False
            self._last_turn_cancelled = False
            self._last_turn_result = {}
            self.last_call_meta = {}
            self._starting_turn = True
            self._turn_in_flight = True
            self._turn_generation += 1
            self._reply = ""
            self._sentence_buf = ""
            self._turn_error = None
            self._turn_usage = {}
            self._turn_context_used = None
            self._turn_context_size = None
            self._first_token_ts = None
            self._active_tool_label = ""
            self.last_tool_calls = []
            self._turn_done_event = asyncio.Event()
            self._speak_turn = bool(speak)
            self._speech_gen = _tts_current_gen(self.tts) if speak else None
            self._turn_started_ts = time.monotonic()
            self.last_used_ts = self._turn_started_ts
            self._start_prewarm(speak)

            try:
                if not self.is_running:
                    await self.start()
                if self._cancel_requested:
                    self._cancelled = True
                    self._last_turn_cancelled = True
                    return self._finish_cancelled_turn()
                if effort:
                    turn_effort = _normalize_effort(effort)
                    if turn_effort and turn_effort != self.effort:
                        await self._apply_effort(turn_effort)

                blocks: list[dict[str, Any]] = [
                    {"type": "text", "text": str(text or "")}
                ]
                for raw_path in image_paths or ():
                    if not raw_path:
                        continue
                    resolved = Path(raw_path)
                    if not resolved.is_file():
                        continue
                    blocks.append(
                        {
                            "type": "image",
                            "data": base64.b64encode(resolved.read_bytes()).decode("ascii"),
                            "mimeType": _mime_type_for_image(resolved),
                        }
                    )
                transport = self._transport
                session_id = self._session_id
                if transport is None or not session_id or transport.is_closed:
                    raise AgyAcpError("Antigravity ACP is not connected.")

                self._bus_set_thinking(
                    detail="",
                    activity=HudActivity(
                        operation_id="agy-turn",
                        mode="codex",
                        domain="reasoning",
                        action="thinking",
                        phase="running",
                    ).to_dict(),
                )
                assert self._turn_done_event is not None
                self._prompt_task = asyncio.create_task(
                    self._submit_prompt(transport, session_id, blocks),
                    name="agy-acp-prompt",
                )
                self._starting_turn = False
                try:
                    await asyncio.wait_for(
                        self._turn_done_event.wait(), timeout=timeout_s
                    )
                except asyncio.TimeoutError:
                    await self.cancel_active_turn()
                    logger.warning(
                        "[AgyACP] turn timed out (model=%s effort=%s timeout=%.1fs)",
                        self.model,
                        self.effort,
                        timeout_s,
                    )
                    raise TimeoutError(
                        f"Antigravity turn timed out after {timeout_s:.0f}s"
                    ) from None
                return self._complete_prompt()
            finally:
                self._starting_turn = False
                self._turn_in_flight = False
                self._active_tool_label = ""

    def _finish_cancelled_turn(self) -> str:
        now = time.monotonic()
        self._last_turn_result = {
            "status": "cancelled",
            "cancelled": True,
            "reply": "",
            "stop_reason": "cancelled",
        }
        self.last_call_meta = self._build_call_meta(
            cancelled=True, stop_reason="cancelled", now=now
        )
        self.last_used_ts = now
        return ""

    def _build_call_meta(
        self, *, cancelled: bool = False, stop_reason: Optional[str] = None, now: Optional[float] = None
    ) -> dict[str, Any]:
        now_ts = time.monotonic() if now is None else now
        first_token = (
            round(max(0.0, self._first_token_ts - self._turn_started_ts), 3)
            if self._first_token_ts is not None and self._turn_started_ts > 0.0
            else None
        )
        usage = dict(self._turn_usage)
        meta: dict[str, Any] = {
            "model": self.model,
            "effort": self.effort,
            "stop_reason": stop_reason,
            "cancelled": bool(cancelled),
            "first_token_s": first_token,
            "elapsed_s": round(
                max(0.0, now_ts - self._turn_started_ts), 3
            )
            if self._turn_started_ts > 0.0
            else None,
            "session_id": self._session_id,
            "context_used": self._turn_context_used,
            "context_size": self._turn_context_size,
            "error": self._turn_error,
            "usage": usage,
        }
        for key in (
            "input_tokens",
            "output_tokens",
            "thought_tokens",
            "cached_read_tokens",
            "cached_write_tokens",
            "total_tokens",
        ):
            if key in usage:
                meta[key] = usage[key]
        return meta

    async def _submit_prompt(
        self,
        transport: ACPTransport,
        session_id: str,
        blocks: list[dict[str, Any]],
    ) -> None:
        try:
            result = await transport.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": blocks},
                timeout=None,
            )
            self._on_prompt_terminal(result or {})
        except asyncio.CancelledError:
            raise
        except ACPEOF as exc:
            self._turn_error = f"Antigravity ACP connection closed: {exc}"
            self._conn_state = "recovering"
            self._notify_proc_change()
            self._settle_turn_event()
        except ACPError as exc:
            self._turn_error = f"Antigravity ACP rejected the request: {exc.message}"
            self._settle_turn_event()
        except Exception as exc:
            logger.exception("Antigravity ACP prompt crashed")
            self._turn_error = str(exc) or type(exc).__name__
            self._settle_turn_event()

    def _settle_turn_event(self) -> None:
        event = self._turn_done_event
        if event is not None and not event.is_set():
            event.set()

    def _on_prompt_terminal(self, result: dict[str, Any]) -> None:
        stop_reason = result.get("stopReason")
        if stop_reason == "cancelled" or self._cancel_requested:
            self._cancelled = True
            self._last_turn_cancelled = True
        usage = result.get("usage")
        if isinstance(usage, dict) and usage and not self._turn_usage:
            self._turn_usage = _normalize_usage(usage)
        self._last_turn_result["stop_reason"] = stop_reason
        self._active_tool_label = ""
        self._settle_turn_event()

    def _complete_prompt(self) -> str:
        if self._cancel_requested or self._cancelled:
            self._last_turn_cancelled = True
            self._reply = ""
            self._sentence_buf = ""
            now = time.monotonic()
            self._last_turn_result = {
                "status": "cancelled",
                "cancelled": True,
                "reply": "",
                "stop_reason": "cancelled",
            }
            self.last_call_meta = self._build_call_meta(
                cancelled=True, stop_reason="cancelled", now=now
            )
            self.last_used_ts = now
            return ""
        self._flush_sentence_tail()
        reply = self._reply.strip()
        now = time.monotonic()
        stop_reason = str(self._last_turn_result.get("stop_reason") or "")
        if self._turn_error and not reply:
            is_quota = bool(_QUOTA_ERROR_RE.search(self._turn_error or ""))
            self.last_call_meta = self._build_call_meta(
                cancelled=False, stop_reason=stop_reason, now=now
            )
            self.last_call_meta["is_quota"] = is_quota
            self._last_turn_result = {
                "status": "error",
                "cancelled": False,
                "stop_reason": stop_reason,
                "reply": "",
                "error": self._turn_error,
                "is_quota": is_quota,
            }
            self.last_used_ts = now
            raise AgyAcpError(self._turn_error, is_quota=is_quota)
        self.last_call_meta = self._build_call_meta(
            cancelled=False, stop_reason=stop_reason, now=now
        )
        self._last_turn_result = {
            "status": "completed",
            "cancelled": False,
            "stop_reason": stop_reason,
            "reply": reply,
            "error": self._turn_error,
        }
        self.last_used_ts = now
        logger.info(
            "[AgyACP] model=%s effort=%s stop=%s first_token=%s elapsed=%.2fs tokens=%s",
            self.model,
            self.effort,
            stop_reason or "unknown",
            self.last_call_meta.get("first_token_s"),
            self.last_call_meta.get("elapsed_s") or 0.0,
            self._turn_usage.get("total_tokens", 0),
        )
        return reply

    async def cancel_active_turn(self) -> dict[str, Any]:
        if not self.is_turn_active:
            return {"ok": True, "cancelled": False, "status": "idle"}
        self._cancel_requested = True
        self._cancelled = True
        self._last_turn_cancelled = True
        self._reply = ""
        self._sentence_buf = ""
        self._active_tool_label = ""
        transport = self._transport
        sent = False
        if transport is not None and not transport.is_closed and self._session_id:
            try:
                await transport.notify(
                    "session/cancel", {"sessionId": self._session_id}
                )
                sent = True
            except ACPEOF as exc:
                logger.debug("Antigravity ACP cancel write failed: %s", exc)
        event = self._turn_done_event
        if event is None or event.is_set():
            self._last_turn_result = {
                "status": "cancelled",
                "cancelled": True,
                "reply": "",
            }
            return {"ok": True, "cancelled": True, "status": "cancelled", "interrupt_sent": sent}
        try:
            await asyncio.wait_for(event.wait(), timeout=self._cancel_settle_timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "Antigravity ACP cancel not acknowledged within %.1fs; resetting transport",
                self._cancel_settle_timeout,
            )
            self._pending_reset_task = asyncio.create_task(
                self._hard_reset_after_cancel(), name="agy-acp-hard-reset"
            )
            self._last_turn_result = {
                "status": "cancelling",
                "cancelled": True,
                "reply": "",
                "pending_interrupt": True,
            }
            return {
                "ok": True,
                "cancelled": True,
                "status": "cancelling",
                "interrupt_sent": sent,
                "pending_interrupt": True,
            }
        self._last_turn_result = {"status": "cancelled", "cancelled": True, "reply": ""}
        return {
            "ok": True,
            "cancelled": True,
            "status": "cancelled",
            "interrupt_sent": sent,
        }

    async def _hard_reset_after_cancel(self) -> None:
        transport = self._transport
        self._transport = None
        self._session_id = None
        self._config_options = []
        self._conn_state = "stopped"
        if transport is not None:
            try:
                await transport.close(graceful=False)
            except Exception:
                logger.debug("Antigravity ACP forced reset failed", exc_info=True)
        self._notify_proc_change()

    async def interrupt(self) -> dict[str, Any]:
        return await self.cancel_active_turn()

    async def reset_session(self) -> None:
        await self.shutdown()

    async def shutdown(self) -> None:
        self._closed = True
        self._starting_turn = False
        self._cancel_requested = True
        self._cancelled = True
        self._turn_generation += 1
        tasks: list[asyncio.Task[Any]] = []
        pending_reset = self._pending_reset_task
        self._pending_reset_task = None
        if pending_reset is not None and not pending_reset.done() and pending_reset is not asyncio.current_task():
            pending_reset.cancel()
            tasks.append(pending_reset)
        prompt_task = self._prompt_task
        self._prompt_task = None
        if prompt_task is not None and not prompt_task.done() and prompt_task is not asyncio.current_task():
            prompt_task.cancel()
            tasks.append(prompt_task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._settle_turn_event()

        transport = self._transport
        session_id = self._session_id
        if transport is not None:
            if (
                session_id
                and self._session_capability("close")
                and not transport.is_closed
            ):
                try:
                    await transport.request(
                        "session/close", {"sessionId": session_id}, timeout=1.5
                    )
                except Exception as exc:
                    logger.debug("Antigravity ACP session/close failed: %s", exc)
            try:
                await transport.close(graceful=True)
            except Exception:
                logger.debug("Antigravity ACP transport close failed", exc_info=True)
        self._transport = None
        self._session_id = None
        self._config_options = []
        self._conn_state = "stopped"
        self._active_tool_label = ""
        self._sentence_buf = ""
        self._reply = ""
        self._turn_in_flight = False
        self._notify_proc_change()
        logger.info("WinAgyAcpEngine shut down cleanly (0 MB RAM).")

    # ---------------------------------------------------------- notifications

    async def _on_session_update(self, params: dict[str, Any]) -> None:
        session_id = params.get("sessionId")
        if session_id and self._session_id and session_id != self._session_id:
            logger.debug("ACP: dropping update for foreign session %s", session_id)
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            self._on_message_chunk(update)
        elif kind in ("tool_call", "tool_call_update"):
            self._on_tool_update(update)
        elif kind == "agent_thought_chunk":
            pass
        elif kind == "usage_update":
            self._on_usage_update(update)
        elif kind == "config_option_update":
            options = update.get("configOptions")
            if isinstance(options, list):
                self._config_options = [
                    dict(o) for o in options if isinstance(o, dict)
                ]
                current_model = self._config_option_value(
                    MODEL_CONFIG_ID, category="model"
                )
                if current_model:
                    self.model = current_model
                current_effort = self._config_option_value(
                    THOUGHT_LEVEL_CONFIG_ID, category="thought_level"
                )
                if current_effort:
                    self.effort = current_effort
                current_mode = self._config_option_value("mode", category="mode")
                if current_mode:
                    self.mode = str(current_mode).strip().lower()
        elif kind == "current_mode_update":
            current_mode = str(
                update.get("modeId") or update.get("currentModeId") or ""
            ).strip().lower()
            if current_mode:
                self.mode = current_mode
        elif kind in (
            "user_message_chunk",
            "plan",
            "available_commands_update",
            "session_info_update",
        ):
            logger.debug("ACP: ignoring %s update", kind)
        else:
            logger.debug("ACP: unknown sessionUpdate %r", kind)

    def _on_message_chunk(self, update: dict[str, Any]) -> None:
        if self._cancel_requested or self._cancelled:
            return
        if not self.is_turn_active:
            return
        content = update.get("content")
        text = ""
        if isinstance(content, list):
            text = "".join(
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") in {"text", None}
            )
        elif isinstance(content, dict) and content.get("type") in {"text", None}:
            text = str(content.get("text") or "")
        if not text:
            return
        if self._first_token_ts is None and text.strip():
            self._first_token_ts = time.monotonic()
        if self._active_tool_label:
            self._active_tool_label = ""
            self._bus_set_thinking(detail="")
        self._speak_chunk(text)

    def _on_usage_update(self, update: dict[str, Any]) -> None:
        meta = update.get("_meta")
        if isinstance(meta, dict):
            agy_meta = meta.get("antigravity")
            if isinstance(agy_meta, dict):
                raw_usage = agy_meta.get("turnUsage") or agy_meta.get("turn_usage")
                normalized = _normalize_usage(raw_usage)
                if normalized:
                    self._turn_usage = normalized
        used = update.get("used")
        size = update.get("size")
        if isinstance(used, (int, float)) and not isinstance(used, bool):
            self._turn_context_used = int(used)
        if isinstance(size, (int, float)) and not isinstance(size, bool):
            self._turn_context_size = int(size)

    def _describe_acp_tool(
        self, update: dict[str, Any], tool_id: str
    ) -> tuple[str, Optional[HudActivity]]:
        kind = str(update.get("kind") or "").strip().lower()
        title = " ".join(str(update.get("title") or "").split()).strip()
        raw = update.get("rawInput")
        if not isinstance(raw, dict):
            raw = {}
        op_id = tool_id or "acp-tool"
        cmd_raw = (
            raw.get("command")
            or raw.get("CommandLine")
            or raw.get("cmd")
            or raw.get("shellCommand")
        )
        if cmd_raw is not None:
            cmd_str = (
                " ".join(str(x) for x in cmd_raw if x is not None)
                if isinstance(cmd_raw, (list, tuple))
                else str(cmd_raw)
            )
            item = {"type": "commandExecution", "command": cmd_str}
            label = _describe_codex_tool_item(item) or _truncate_hud_label(
                f"Running {Path(cmd_str.split()[0]).name if cmd_str.split() else 'command'}..."
            )
            return label, activity_for_codex_item(item, operation_id=op_id)
        path_val = (
            raw.get("TargetFile")
            or raw.get("AbsolutePath")
            or raw.get("Path")
            or raw.get("path")
            or raw.get("file_path")
            or raw.get("filePath")
        )
        if not path_val:
            locations = update.get("locations")
            if isinstance(locations, list):
                for location in locations:
                    if isinstance(location, dict) and location.get("path"):
                        path_val = str(location.get("path"))
                        break
        query_val = raw.get("query") or raw.get("Query") or raw.get("searchTerm")
        if kind in {"edit", "delete", "move", "create", "apply_patch", "filechange"} or (
            path_val and kind not in {"read"}
        ):
            item = {"type": "fileChange"}
            label = (
                _truncate_hud_label(f"Updating {Path(str(path_val)).name}...")
                if path_val and Path(str(path_val)).name
                else "Updating files..."
            )
            return label, activity_for_codex_item(item, operation_id=op_id)
        if kind == "read" or path_val:
            name = Path(str(path_val)).name if path_val else ""
            if not name and title.lower().startswith("file "):
                name = title[5:].strip()
            label = (
                _truncate_hud_label(f"Reading {name}...")
                if name
                else "Reading files..."
            )
            return label, HudActivity(
                operation_id=op_id,
                mode="codex",
                domain="codex",
                action="read_files",
                phase="running",
            )
        if query_val or kind in {"fetch", "search"}:
            item = {"type": "webSearch", "query": str(query_val or "").strip()}
            label = _describe_codex_tool_item(item) or "Searching the web..."
            return label, activity_for_codex_item(item, operation_id=op_id)
        if kind in {"execute", "command", "shell"}:
            item = {"type": "commandExecution", "command": "run"}
            return "Running command...", activity_for_codex_item(item, operation_id=op_id)
        if title:
            item = {"type": "mcpToolCall", "tool": title}
            label = _describe_codex_tool_item(item) or _truncate_hud_label(title)
            return label, activity_for_codex_item(item, operation_id=op_id)
        item = {"type": "commandExecution", "command": "run"}
        return "Working...", activity_for_codex_item(item, operation_id=op_id)

    def _on_tool_update(self, update: dict[str, Any]) -> None:
        if self._cancel_requested or self._cancelled:
            return
        if not self.is_turn_active:
            return
        tool_id = update.get("toolCallId") or update.get("tool_call_id")
        if not tool_id:
            return
        raw_status = str(update.get("status") or "pending").strip().lower()
        running = raw_status in {"", "pending", "in_progress", "running"}
        if running:
            label, activity = self._describe_acp_tool(update, str(tool_id))
            changed = label != self._active_tool_label
            self._active_tool_label = label
            if label and label not in self.last_tool_calls:
                self.last_tool_calls.append(label)
            if changed:
                self._bus_set_thinking(
                    detail=label,
                    activity=activity.to_dict() if activity is not None else None,
                )
                logger.info("[AgyTool] %s", label)
        elif self._active_tool_label:
            self._active_tool_label = ""
            self._bus_set_thinking(detail="")

    # ------------------------------------------------------------ permissions

    async def _on_permission_request(self, params: dict[str, Any]) -> dict[str, Any]:
        if (
            self._closed
            or self._cancel_requested
            or self._cancelled
            or not self.is_turn_active
        ):
            return {"outcome": {"outcome": "cancelled"}}
        options = params.get("options") or []
        if not isinstance(options, list):
            options = []
        option_id = self._pick_allow_option(options)
        if option_id is None:
            logger.warning("Antigravity ACP permission request offered no allow option")
            return {"outcome": {"outcome": "cancelled"}}
        logger.info("Antigravity ACP permission -> allow (%s)", option_id)
        return {"outcome": {"outcome": "selected", "optionId": option_id}}

    @staticmethod
    def _pick_allow_option(options: list[Any]) -> Optional[str]:
        for preferred in ("allow_always", "allow_once"):
            for option in options:
                if isinstance(option, dict) and option.get("kind") == preferred:
                    option_id = option.get("optionId")
                    if option_id:
                        return str(option_id)
        for option in options:
            if isinstance(option, dict) and str(option.get("kind", "")).startswith("allow"):
                option_id = option.get("optionId")
                if option_id:
                    return str(option_id)
        return None
