"""Shared semantic HUD status registry, domain palette, and 7-level precedence resolver.

Consumed by the Windows daemon (``gideon_win.py``), Gemini Live engine
(``live_engine_win.py``), Codex/Hydrogen engines (``engines_win.py``), and
Dynamic Island HUD renderer (``hud_win.py``).

Tool handlers supply structured :class:`HudActivity` facts; this registry is the
single source of truth for primary wording, domain accent color, glyph kind,
motion primitive, and deterministic render precedence.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
import re
from typing import Any, Mapping, Optional


DOMAIN_ACCENTS: dict[str, str] = {
    "idle": "#94A3B8",
    "jori_listening": "#38BDF8",
    "jori_speaking": "#34D399",
    "warm_gideon": "#FB923C",
    "dictation": "#9B72CF",
    "reasoning": "#FBBF24",
    "pc_files": "#60A5FA",
    "phone_files": "#2DD4BF",
    "phone_to_pc": "#22D3EE",
    "pc_to_phone": "#A78BFA",
    "phone_notifications": "#5EEAD4",
    "phone_ring": "#67E8F9",
    "phone_contacts": "#2DD4BF",
    "whatsapp": "#4ADE80",
    "web": "#818CF8",
    "music": "#F472B6",
    "media_controls": "#F9A8D4",
    "windows_apps": "#93C5FD",
    "screen": "#C4B5FD",
    "clipboard": "#7DD3FC",
    "system_audio": "#F0ABFC",
    "codex": "#D8B4FE",
    "confirmation": "#F59E0B",
    "destructive": "#F97316",
    "recovery": "#FBBF24",
    "success": "#34D399",
    "error": "#FB7185",
}

_TOOL_DOMAINS: frozenset[str] = frozenset({
    "pc_files",
    "phone_files",
    "phone_to_pc",
    "pc_to_phone",
    "phone_notifications",
    "phone_ring",
    "phone_contacts",
    "whatsapp",
    "web",
    "music",
    "media_controls",
    "windows_apps",
    "screen",
    "clipboard",
    "system_audio",
    "codex",
    "destructive",
})

_ERROR_HEALTHS: frozenset[str] = frozenset({"error", "fatal", "mic_stalled", "offline"})
_RECOVERY_HEALTHS: frozenset[str] = frozenset({"retrying", "stalled", "live_stalled", "degraded"})
_DICTATION_ERROR_DETAILS: frozenset[str] = frozenset({"mic stalled", "copy failed", "audio failed", "needs attention"})
_DICTATION_RECOVERY_DETAILS: frozenset[str] = frozenset({"live stalled", "retrying", "local audio", "recovering", "audio saved"})


def format_capture_elapsed(elapsed_s: float) -> str:
    """Format elapsed capture duration as ``M:SS`` once at least 1s has passed."""
    total = int(max(0.0, float(elapsed_s or 0.0)))
    if total < 1:
        return ""
    mins, secs = divmod(total, 60)
    return f"{mins}:{secs:02d}"


def _clean_str(value: Any, *, max_len: int = 120) -> str:
    txt = " ".join(str(value or "").split()).strip()
    if max_len > 0 and len(txt) > max_len:
        return txt[: max_len - 3].rstrip() + "..."
    return txt


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _safe_target_name(raw: Any, *, max_len: int = 24) -> str:
    """Extract a safe, concise display target (e.g. ``invoice.pdf`` or ``Spotify``)."""
    txt = " ".join(str(raw or "").split()).strip()
    if not txt or "@" in txt or "\n" in txt or "\r" in txt:
        return ""
    if "/" in txt or "\\" in txt:
        txt = Path(txt).name or txt.replace("\\", "/").rsplit("/", 1)[-1]
    txt = txt.strip(" \"'`")
    if not txt or len(txt) > max_len:
        return ""
    if re.search(r"[<>|*?]", txt):
        return ""
    return txt


def _safe_app_name(raw: Any, *, max_len: int = 22) -> str:
    txt = " ".join(str(raw or "").split()).strip(" \"'`")
    if not txt or "\n" in txt or "\r" in txt:
        return ""
    for prefix in ("open ", "launch ", "focus ", "switch to ", "go to "):
        if txt.lower().startswith(prefix):
            txt = txt[len(prefix) :].strip()
            break
    if not txt or len(txt) > max_len:
        return ""
    return txt


@dataclass(frozen=True)
class HudActivity:
    """Structured semantic facts describing the active GIDEON HUD operation."""

    operation_id: str = ""
    mode: str = ""
    domain: str = ""
    action: str = ""
    phase: str = ""
    target: str = ""
    source: str = ""
    destination: str = ""
    current: int = 0
    total: int = 0
    locked: bool = False
    health: str = "healthy"

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a clean JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["HudActivity"]:
        """Deserialize from a dict/mapping; returns ``None`` if absent or invalid."""
        if raw is None or not isinstance(raw, Mapping):
            return None
        if not any(
            raw.get(k)
            for k in (
                "operation_id",
                "mode",
                "domain",
                "action",
                "phase",
                "target",
                "source",
                "destination",
                "current",
                "total",
                "locked",
            )
        ) and str(raw.get("health") or "healthy").strip().lower() in ("", "healthy"):
            return None
        return cls(
            operation_id=_clean_str(raw.get("operation_id"), max_len=80),
            mode=_clean_str(raw.get("mode"), max_len=32).lower(),
            domain=_clean_str(raw.get("domain"), max_len=32).lower(),
            action=_clean_str(raw.get("action"), max_len=40).lower(),
            phase=_clean_str(raw.get("phase"), max_len=32).lower(),
            target=_clean_str(raw.get("target"), max_len=48),
            source=_clean_str(raw.get("source"), max_len=32).lower(),
            destination=_clean_str(raw.get("destination"), max_len=32).lower(),
            current=_safe_int(raw.get("current"), 0),
            total=_safe_int(raw.get("total"), 0),
            locked=bool(raw.get("locked", False)),
            health=_clean_str(raw.get("health") or "healthy", max_len=32).lower() or "healthy",
        )


def activity_to_dict(activity: Optional[HudActivity]) -> Optional[dict[str, Any]]:
    return activity.to_dict() if activity is not None else None


def activity_from_dict(raw: Any) -> Optional[HudActivity]:
    return HudActivity.from_dict(raw)


@dataclass(frozen=True)
class HudResolvedStatus:
    """Resolved presentation tuple produced by the shared semantic registry."""

    primary_label: str
    accent_hex: str
    glyph_kind: str
    motion_kind: str
    precedence: int


def _transfer_progress_label(base: str, current: int, total: int) -> str:
    if total > 1 and current > 0:
        return f"{base} · {min(current, total)}/{total}"
    if total > 1:
        return f"{base} · 0/{total}"
    return base


def _resolve_tool_status(act: HudActivity, *, detail: str = "", engine: str = "") -> HudResolvedStatus:
    domain = act.domain
    action = act.action
    phase = act.phase
    target = act.target

    if domain == "pc_files":
        if action == "reveal":
            label = f"Showing {target}" if target else "Showing in Explorer"
        elif action == "open_folder":
            label = f"Opening {target}" if target else "Opening folder"
        elif action == "open_file":
            label = f"Opening {target}" if target else "Opening file"
        elif target:
            label = f"PC · {target}"
        elif action in {"results", "found"}:
            label = "PC results"
        else:
            label = "Searching PC"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["pc_files"], "search", "scan", 4)

    if domain == "phone_files":
        if action == "list" and target:
            label = f"Phone · {target}"
        elif target:
            label = f"Phone · {target}"
        else:
            label = "Searching phone"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["phone_files"], "phone", "scan", 4)

    if domain == "phone_to_pc":
        if phase == "verifying" or action == "verify":
            label = "Verifying transfer"
        elif phase == "success":
            label = "Downloaded"
        else:
            label = _transfer_progress_label("Phone → PC", act.current, act.total)
        accent = DOMAIN_ACCENTS["success"] if phase == "success" else DOMAIN_ACCENTS["phone_to_pc"]
        motion = "success" if phase == "success" else "transfer_in"
        return HudResolvedStatus(label, accent, "arrow_in", motion, 7 if phase == "success" else 4)

    if domain == "pc_to_phone":
        if phase == "verifying" or action == "verify":
            label = "Verifying transfer"
        elif phase == "success":
            label = "Sent"
        else:
            label = _transfer_progress_label("PC → Phone", act.current, act.total)
        accent = DOMAIN_ACCENTS["success"] if phase == "success" else DOMAIN_ACCENTS["pc_to_phone"]
        motion = "success" if phase == "success" else "transfer_out"
        return HudResolvedStatus(label, accent, "arrow_out", motion, 7 if phase == "success" else 4)

    if domain == "phone_notifications":
        return HudResolvedStatus("Reading phone alerts", DOMAIN_ACCENTS["phone_notifications"], "bell", "scan", 4)

    if domain == "phone_ring":
        label = "Stopping phone ring" if action == "stop" else "Ringing phone"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["phone_ring"], "phone", "listening", 4)

    if domain == "phone_contacts":
        return HudResolvedStatus("Searching contacts", DOMAIN_ACCENTS["phone_contacts"], "search", "scan", 4)

    if domain == "destructive":
        if phase == "success" or action == "recycled":
            return HudResolvedStatus("Moved to Bin", DOMAIN_ACCENTS["destructive"], "trash", "success", 4)
        return HudResolvedStatus("PC → Recycle Bin", DOMAIN_ACCENTS["destructive"], "trash", "transfer_out", 4)

    if domain == "whatsapp":
        if action == "resolve_contact":
            label = "Finding contact"
        elif action == "summarize":
            return HudResolvedStatus("Reading WhatsApp", DOMAIN_ACCENTS["whatsapp"], "whatsapp", "scan", 4)
        elif action == "list_docs":
            return HudResolvedStatus("WhatsApp · Docs", DOMAIN_ACCENTS["whatsapp"], "whatsapp", "scan", 4)
        elif action == "pulled_doc":
            return HudResolvedStatus("Downloaded", DOMAIN_ACCENTS["success"], "arrow_in", "success", 7)
        elif action == "pull_doc":
            return HudResolvedStatus("WhatsApp → PC", DOMAIN_ACCENTS["whatsapp"], "arrow_in", "transfer_in", 4)
        elif action == "deleted":
            return HudResolvedStatus("Message deleted", DOMAIN_ACCENTS["whatsapp"], "check", "success", 7)
        elif action == "delete":
            return HudResolvedStatus("Delete for everyone", DOMAIN_ACCENTS["whatsapp"], "trash", "transfer_out", 4)
        elif act.total > 1:
            label = _transfer_progress_label("WhatsApp", act.current, act.total)
        elif action == "send_document" or target.upper() == "PDF":
            label = "WhatsApp · PDF"
        elif action == "sent" or phase == "success":
            return HudResolvedStatus("WhatsApp sent", DOMAIN_ACCENTS["whatsapp"], "check", "success", 7)
        elif action == "cancel" or phase == "cancelled":
            return HudResolvedStatus("Send cancelled", DOMAIN_ACCENTS["whatsapp"], "whatsapp", "silence", 7)
        elif action == "send" and phase == "running":
            label = "Sending WhatsApp"
        else:
            label = "Preparing WhatsApp"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["whatsapp"], "whatsapp", "transfer_out", 4)

    if domain == "web":
        if action == "read_sources":
            label = "Reading sources"
        elif action == "read_page":
            label = "Reading webpage"
        else:
            label = "Searching web"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["web"], "globe", "scan", 4)

    if domain == "music":
        if action == "search_library":
            label = "Searching library"
        elif action == "search_online":
            label = "Searching music online"
        elif action == "play_local":
            label = "Playing local music"
        elif action == "stream":
            label = "Streaming music"
        elif action == "queue":
            label = "Adding to queue"
        else:
            label = "Playing music"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["music"], "music", "music", 4)

    if domain == "media_controls":
        media_labels = {
            "pause": "Pausing",
            "resume": "Resuming",
            "next": "Next track",
            "previous": "Previous track",
            "stop": "Stopping music",
            "loop": "Updating loop",
        }
        label = media_labels.get(action, "Updating playback")
        return HudResolvedStatus(label, DOMAIN_ACCENTS["media_controls"], "media", "music", 4)

    if domain == "windows_apps":
        if action == "focus":
            label = f"Focusing {target}" if target else "Focusing window"
        elif action == "switch":
            label = f"Switching to {target}" if target else "Switching window"
        elif action == "minimize":
            label = "Minimizing window"
        elif action == "maximize":
            label = "Maximizing window"
        elif action == "restore":
            label = "Restoring window"
        elif action == "close":
            label = "Closing window"
        elif action == "list":
            label = "Listing windows"
        elif action == "bookmark":
            label = f"Bookmark · {target}" if target else "Updating bookmarks"
        else:
            label = f"Opening {target}" if target else "Opening app"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["windows_apps"], "window", "scan", 4)

    if domain == "screen":
        label = "Reading screen" if action == "read" else "Capturing screen"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["screen"], "screen", "scan", 4)

    if domain == "clipboard":
        clip_labels = {
            "read": "Reading clipboard",
            "copy": "Copying text",
            "paste": "Pasting text",
            "list_snippets": "Listing snippets",
            "save_snippet": "Saving snippet",
            "remove_snippet": "Removing snippet",
        }
        label = clip_labels.get(action, "Updating clipboard")
        return HudResolvedStatus(label, DOMAIN_ACCENTS["clipboard"], "clipboard", "silence", 4)

    if domain == "system_audio":
        if action == "mute":
            label = "Muting speakers"
        elif action == "unmute":
            label = "Unmuting speakers"
        elif action == "set" and target:
            val_txt = target if target.endswith("%") else f"{target}%"
            label = f"Volume · {val_txt}"
        else:
            label = "Adjusting volume"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["system_audio"], "audio", "music", 4)

    if domain == "codex":
        agent_short = "Antigravity" if str(engine or "").strip().lower() == "agy" else "Codex"
        if action == "cancelled" or phase == "cancelled":
            return HudResolvedStatus(f"{agent_short} cancelled", DOMAIN_ACCENTS["codex"], "codex", "silence", 7)
        codex_labels = {
            "handoff": f"Asking {agent_short}",
            "status": f"Checking {agent_short}",
            "cancelling": f"Cancelling {agent_short}",
            "read_files": "Reading files",
            "update_files": "Updating files",
            "run_command": "Running command",
            "run_tests": "Running tests",
            "use_tool": f"Using {target}" if target else "Running tool",
        }
        label = codex_labels.get(action, detail or f"Asking {agent_short}")
        motion = "scan" if action in {"read_files", "status"} else "reasoning"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["codex"], "codex", motion, 4)

    return HudResolvedStatus(detail or "Working", DOMAIN_ACCENTS["reasoning"], "plasma", "reasoning", 4)


def resolve_activity_status(
    activity: HudActivity,
    *,
    state: str = "",
    detail: str = "",
    transcript: str = "",
    reply: str = "",
    engine: str = "",
) -> HudResolvedStatus:
    """Resolve a :class:`HudActivity` via the deterministic 7-level precedence table.

    Precedence levels:
      1. Capture failure or fatal execution error
      2. Confirmation or permission required
      3. Recovery and retry
      4. Active tool operation
      5. Dictation lifecycle
      6. Engine-specific listening, thinking, or speaking
      7. Completion and idle
    """
    state_lc = str(state or "").strip().lower()
    detail_lc = str(detail or "").strip().lower()
    engine_lc = str(engine or "").strip().lower()

    # 1. Capture failure or fatal execution error
    if (
        state_lc == "error"
        or activity.phase == "error"
        or activity.domain == "error"
        or activity.health in _ERROR_HEALTHS
        or detail_lc in _DICTATION_ERROR_DETAILS
    ):
        if activity.action == "phone_offline" or activity.health == "offline":
            label = "Phone offline"
        elif activity.action == "send_failed":
            label = "Send failed"
        elif activity.domain == "whatsapp" or activity.action == "whatsapp_failed":
            label = "WhatsApp failed"
        elif activity.health == "mic_stalled" or activity.action == "mic_stalled" or detail_lc == "mic stalled":
            label = "Mic stalled"
        elif activity.action == "copy_failed" or detail_lc == "copy failed":
            label = "Copy failed"
        elif activity.action == "audio_failed" or detail_lc == "audio failed":
            label = "Audio failed"
        elif activity.action == "needs_attention" or detail_lc == "needs attention":
            label = "Needs attention"
        else:
            label = activity.target or detail or reply or "Voice pipeline error"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["error"], "error", "error", 1)

    # 2. Confirmation or permission required
    if (
        activity.phase == "confirm"
        or activity.domain == "confirmation"
        or activity.action in {"await_confirm", "approve_on_phone"}
    ):
        if activity.action == "approve_on_phone":
            label = "Approve on phone"
        elif activity.domain == "whatsapp" or activity.action == "await_confirm":
            label = "Confirm WhatsApp send"
        elif activity.target:
            label = f"Confirm {activity.target}"
        else:
            label = "Confirm action"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["confirmation"], "confirm", "approval", 2)

    # 3. Recovery and retry
    is_active_healthy_dictation = (
        activity.domain == "dictation"
        and activity.action == "recording"
        and activity.health not in _ERROR_HEALTHS
    )
    if not is_active_healthy_dictation and (
        activity.phase in {"recovering", "retrying"}
        or activity.domain == "recovery"
        or activity.health in _RECOVERY_HEALTHS
        or detail_lc in _DICTATION_RECOVERY_DETAILS
    ):
        if activity.health == "live_stalled" or activity.action == "live_stalled" or detail_lc == "live stalled":
            label = "Live stalled"
        elif activity.action == "retrying" or activity.phase == "retrying" or activity.health == "retrying" or detail_lc == "retrying":
            label = "Retrying"
        elif activity.action == "local_audio" or detail_lc == "local audio":
            label = "Local audio"
        elif activity.action == "audio_saved" or detail_lc == "audio saved":
            label = "Audio saved"
        else:
            label = "Recovering"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["recovery"], "warn", "retry", 3)

    # 4. Active tool operation (and domain-pinned completions like Moved to Bin / Send cancelled)
    if activity.domain in _TOOL_DOMAINS and (
        activity.phase not in {"success", "completed", "cancelled"}
        or activity.domain in {"destructive", "whatsapp"}
        or (activity.domain == "codex" and activity.phase == "cancelled")
    ):
        return _resolve_tool_status(activity, detail=detail, engine=engine_lc)

    # 5. Dictation lifecycle
    if state_lc == "transcribing" or activity.domain == "dictation" or activity.mode == "dictation":
        if (
            activity.action == "cleaning_up"
            or detail_lc in {"cleaning up", "cleaning up (cloud)", "cleaning up · cloud", "cleaning up (local)"}
            or detail_lc.startswith("cleaning up")
        ):
            is_cloud = activity.target.strip().lower() == "cloud" or "cloud" in detail_lc
            label = "Cleaning up · Cloud" if is_cloud else "Cleaning up"
            return HudResolvedStatus(label, DOMAIN_ACCENTS["dictation"], "spark", "indeterminate", 5)
        if activity.action == "transcribing_audio" or detail_lc == "transcribing recorded audio":
            return HudResolvedStatus("Transcribing recorded audio", DOMAIN_ACCENTS["dictation"], "mic", "silence", 5)
        if activity.action in {"stopping", "finalizing", "finalizing_live"} or activity.phase == "finalizing" or detail_lc in {"finalizing", "finalizing live"}:
            return HudResolvedStatus("Finalizing Live", DOMAIN_ACCENTS["dictation"], "mic", "silence", 5)
        if activity.action == "pasting" or detail_lc in {"stopping", "pasting..."}:
            return HudResolvedStatus("Pasting...", DOMAIN_ACCENTS["dictation"], "mic", "silence", 5)
        if activity.action == "pasted" or detail_lc == "pasted":
            return HudResolvedStatus("Pasted", DOMAIN_ACCENTS["dictation"], "check", "silence", 5)
        if activity.action == "copied" or detail_lc == "copied":
            return HudResolvedStatus("Copied", DOMAIN_ACCENTS["dictation"], "clipboard", "silence", 5)
        if activity.action == "recording" and activity.domain == "dictation":
            glyph = "lock" if activity.locked else "mic"
            label = "Recording"
            return HudResolvedStatus(label, DOMAIN_ACCENTS["dictation"], glyph, "dictation", 5)
        glyph = "lock" if activity.locked else "mic"
        return HudResolvedStatus("", DOMAIN_ACCENTS["dictation"], glyph, "dictation", 5)

    # 6. Engine-specific listening, thinking, or speaking
    is_warm_gideon = (
        activity.mode == "warm_gideon"
        or activity.domain == "warm_gideon"
        or engine_lc in {"codex", "hydrogen", "warm_gideon", "gideon", "agy"}
    )
    if activity.domain == "warm_gideon" or (is_warm_gideon and state_lc in {"listening", "speaking"}):
        if activity.action == "handoff":
            return HudResolvedStatus("Asking Gideon", DOMAIN_ACCENTS["warm_gideon"], "plasma", "reasoning", 6)
        if state_lc == "speaking" or activity.action == "speaking":
            label = " ".join(str(reply or detail or "Gideon speaking").split())
            return HudResolvedStatus(label, DOMAIN_ACCENTS["warm_gideon"], "plasma", "listening", 6)
        clean_tr = " ".join(str(transcript or "").split())
        glyph = "lock" if activity.locked else "plasma"
        motion = "locked_listening" if activity.locked else "listening"
        return HudResolvedStatus(clean_tr or "Listening", DOMAIN_ACCENTS["warm_gideon"], glyph, motion, 6)

    if state_lc == "listening" or activity.domain == "jori_listening" or (activity.mode == "jori" and activity.action == "listening"):
        clean_tr = " ".join(str(transcript or "").split())
        glyph = "lock" if activity.locked else "plasma"
        motion = "locked_listening" if activity.locked else "listening"
        return HudResolvedStatus(clean_tr or "Listening", DOMAIN_ACCENTS["jori_listening"], glyph, motion, 6)

    if state_lc == "speaking" or activity.domain == "jori_speaking" or (activity.mode == "jori" and activity.action == "speaking"):
        label = " ".join(str(reply or detail or "Speaking").split())
        return HudResolvedStatus(label, DOMAIN_ACCENTS["jori_speaking"], "plasma", "listening", 6)

    if activity.domain == "reasoning" or (state_lc == "thinking" and activity.phase not in {"success", "completed"}):
        if activity.action == "switch_mode":
            return HudResolvedStatus("Updating voice mode", DOMAIN_ACCENTS["reasoning"], "plasma", "reasoning", 6)
        generic_thinking = {"thinking", "thinking...", "ptt", "hot-mic", "hot mic"}
        if detail and detail_lc not in generic_thinking and activity.action != "thinking":
            label = detail
        else:
            label = "Thinking"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["reasoning"], "plasma", "reasoning", 6)

    # 7. Completion and idle
    if activity.phase in {"success", "completed"}:
        label = activity.target or detail or reply or "Done"
        return HudResolvedStatus(label, DOMAIN_ACCENTS["success"], "check", "success", 7)

    return HudResolvedStatus(reply or detail or "Ready", DOMAIN_ACCENTS["idle"], "plasma", "silence", 7)


def activity_for_live_tool(
    tool_name: str,
    args: Optional[Mapping[str, Any]] = None,
    *,
    phase: str = "running",
    operation_id: str = "",
    result: Optional[Mapping[str, Any]] = None,
) -> HudActivity:
    """Build a structured :class:`HudActivity` for any Gemini Live / reflex tool call."""
    name = str(tool_name or "").strip()
    payload = dict(args or {})
    res = dict(result or {})
    op_id = str(operation_id or "")
    status = str(res.get("status") or "").strip().lower()
    err_str = str(res.get("error") or "").strip().lower()

    if status in {"approval_required", "needs_approval"}:
        return HudActivity(operation_id=op_id, mode="jori", domain="confirmation", action="approve_on_phone", phase="confirm")

    if res and (res.get("ok") is False or status in {"error", "failed", "not_linked", "timeout"}):
        if "offline" in err_str or "unreachable" in err_str or "nectar" in err_str or status == "offline":
            return HudActivity(operation_id=op_id, mode="jori", domain="error", action="phone_offline", phase="error", health="offline")
        if name in {
            "prepare_whatsapp_send",
            "send_whatsapp_document",
            "confirm_whatsapp_send",
            "cancel_whatsapp_send",
            "delete_whatsapp_message",
            "whatsapp_inbox",
        }:
            return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="whatsapp_failed", phase="error", health="error")
        if name in {"send_file_to_phone", "pull_from_phone"}:
            return HudActivity(operation_id=op_id, mode="jori", domain="error", action="send_failed", phase="error", health="error")
        if name == "dictate_text" and res.get("action") == "error":
            return HudActivity(operation_id=op_id, mode="jori", domain="error", action="copy_failed", phase="error", health="error")

    if name == "search_files":
        target = _safe_target_name(payload.get("query"))
        return HudActivity(operation_id=op_id, mode="jori", domain="pc_files", action="search", phase=phase, target=target, source="pc")

    if name == "open_local_file":
        if res and res.get("ok") is False and res.get("blocked"):
            return HudActivity(
                operation_id=op_id,
                mode="jori",
                domain="error",
                action="blocked",
                phase="error",
                target="Blocked executable",
                health="error",
            )
        raw_act = str(payload.get("action") or "open").strip().lower()
        res_act = str(res.get("action") or "").strip().lower()
        if res_act == "reveal_file" or raw_act in {"reveal", "show", "show_in_folder", "locate", "explorer"}:
            act = "reveal"
            target = _safe_target_name(res.get("filename") or payload.get("query"))
        elif res_act == "open_folder" or raw_act in {"folder", "open_folder", "dir", "directory"}:
            act = "open_folder"
            raw_folder = res.get("folder") or payload.get("folder") or payload.get("query") or "Downloads"
            target = _safe_target_name(str(raw_folder).title())
        else:
            act = "open_file"
            target = _safe_target_name(res.get("filename") or payload.get("query"))
        return HudActivity(operation_id=op_id, mode="jori", domain="pc_files", action=act, phase=phase, target=target, source="pc")

    if name == "list_phone_files":
        folder = str(payload.get("folder") or "").strip().lower()
        kind = str(payload.get("kind") or "").strip().lower()
        if "download" in folder:
            target = "Downloads"
        elif "photo" in folder or "dcim" in folder or "camera" in folder or kind == "photo":
            target = "Photos"
        else:
            target = _safe_target_name(folder) if folder else ""
        action = "list" if target else "search"
        return HudActivity(operation_id=op_id, mode="jori", domain="phone_files", action=action, phase=phase, target=target, source="phone")

    if name == "pull_from_phone":
        cur = _safe_int(res.get("current") or payload.get("current"), 0)
        tot = _safe_int(res.get("total") or payload.get("total"), 0)
        eff_phase = "success" if (res.get("ok") is True and status == "pulled") else phase
        return HudActivity(
            operation_id=op_id,
            mode="jori",
            domain="phone_to_pc",
            action="pull",
            phase=eff_phase,
            target=_safe_target_name(res.get("filename") or payload.get("query") or payload.get("file")),
            source="phone",
            destination="pc",
            current=cur,
            total=tot,
        )

    if name == "send_file_to_phone":
        cur = _safe_int(res.get("current") or payload.get("current"), 0)
        tot = _safe_int(res.get("total") or payload.get("total"), 0)
        eff_phase = "success" if status == "sent" else phase
        return HudActivity(
            operation_id=op_id,
            mode="jori",
            domain="pc_to_phone",
            action="send",
            phase=eff_phase,
            target=_safe_target_name(res.get("filename") or payload.get("query") or payload.get("path") or payload.get("file")),
            source="pc",
            destination="phone",
            current=cur,
            total=tot,
        )

    if name == "trash_local_file":
        if status == "trashed" or phase == "success":
            return HudActivity(operation_id=op_id, mode="jori", domain="destructive", action="recycled", phase="success", source="pc", destination="recycle_bin")
        return HudActivity(operation_id=op_id, mode="jori", domain="destructive", action="recycle", phase=phase, source="pc", destination="recycle_bin")

    if name in {"prepare_whatsapp_send", "send_whatsapp_document"}:
        if status == "needs_confirmation":
            return HudActivity(operation_id=op_id, mode="jori", domain="confirmation", action="await_confirm", phase="confirm")
        if status == "sent" or (res.get("ok") is True and phase == "success"):
            return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="sent", phase="success")
        raw_files = payload.get("file_queries") or payload.get("files")
        if not isinstance(raw_files, (list, tuple)) and isinstance(payload.get("file_query"), (list, tuple)):
            raw_files = payload.get("file_query")
        batch_len = len([x for x in raw_files if str(x or "").strip()]) if isinstance(raw_files, (list, tuple)) else 0
        total = _safe_int(res.get("total") or res.get("count") or payload.get("total") or batch_len, 0)
        raw_cur = res.get("current") if res.get("current") is not None else payload.get("current")
        current = _safe_int(raw_cur, total if total > 1 else 0)
        if total > 1:
            return HudActivity(
                operation_id=op_id,
                mode="jori",
                domain="whatsapp",
                action="send",
                phase=phase,
                current=current,
                total=total,
            )
        file_q = str(payload.get("file_query") or payload.get("file") or "").strip().lower()
        if not file_q and batch_len == 1 and isinstance(raw_files, (list, tuple)):
            file_q = str(raw_files[0] or "").strip().lower()
        kind_q = str(payload.get("kind") or "").strip().lower()
        is_pdf = kind_q == "pdf" or file_q.endswith(".pdf") or " pdf" in f" {file_q}"
        if is_pdf:
            return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="send_document", phase=phase, target="PDF")
        default_act = "send" if name == "send_whatsapp_document" else "prepare"
        return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action=default_act, phase=phase)

    if name == "delete_whatsapp_message":
        if status == "deleted" or (res.get("ok") is True and phase == "success"):
            return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="deleted", phase="success")
        return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="delete", phase=phase)

    if name == "whatsapp_inbox":
        inb_act = str(payload.get("action") or "summarize").strip().lower()
        if inb_act == "pull_doc":
            if res.get("ok") is True and status == "pulled":
                return HudActivity(
                    operation_id=op_id,
                    mode="jori",
                    domain="whatsapp",
                    action="pulled_doc",
                    phase="success",
                    target=_safe_target_name(res.get("filename") or payload.get("query")),
                    source="phone",
                    destination="pc",
                )
            return HudActivity(
                operation_id=op_id,
                mode="jori",
                domain="whatsapp",
                action="pull_doc",
                phase=phase,
                target=_safe_target_name(payload.get("query")),
                source="phone",
                destination="pc",
            )
        if inb_act == "list_docs":
            return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="list_docs", phase=phase, source="phone")
        return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="summarize", phase=phase, source="phone")

    if name == "confirm_whatsapp_send":
        if status == "sent" or (res.get("ok") is True and phase == "success"):
            return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="sent", phase="success")
        return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="send", phase=phase)

    if name == "cancel_whatsapp_send":
        return HudActivity(operation_id=op_id, mode="jori", domain="whatsapp", action="cancel", phase="cancelled")

    if name == "check_notifications":
        return HudActivity(operation_id=op_id, mode="jori", domain="phone_notifications", action="read", phase=phase, source="phone")

    if name == "ring_phone":
        stop = bool(payload.get("stop", False))
        return HudActivity(operation_id=op_id, mode="jori", domain="phone_ring", action="stop" if stop else "ring", phase=phase, destination="phone")

    if name == "search_phone_contacts":
        return HudActivity(operation_id=op_id, mode="jori", domain="phone_contacts", action="search", phase=phase, source="phone")

    if name == "web_search":
        return HudActivity(operation_id=op_id, mode="jori", domain="web", action="search", phase=phase)

    if name == "capture_screen":
        return HudActivity(operation_id=op_id, mode="jori", domain="screen", action="capture", phase=phase)

    if name == "launch_app":
        app = _safe_app_name(payload.get("app") or payload.get("name") or payload.get("query"))
        return HudActivity(operation_id=op_id, mode="jori", domain="windows_apps", action="launch", phase=phase, target=app)

    if name == "manage_bookmark":
        bm_name = _safe_app_name(payload.get("name"))
        return HudActivity(operation_id=op_id, mode="jori", domain="windows_apps", action="bookmark", phase=phase, target=bm_name)

    if name == "window_control":
        raw_act = str(payload.get("action") or "").strip().lower()
        compact_act = re.sub(r"[\s_-]+", "", raw_act)
        if compact_act in {"unmaximize", "unmaximise"}:
            win_act = "restore"
        elif raw_act == "min":
            win_act = "minimize"
        elif raw_act == "max":
            win_act = "maximize"
        elif raw_act in {"minimize", "maximize", "restore", "close", "switch", "list", "focus"}:
            win_act = raw_act
        else:
            win_act = "switch"
        target = _safe_app_name(payload.get("target"))
        return HudActivity(operation_id=op_id, mode="jori", domain="windows_apps", action=win_act, phase=phase, target=target)

    if name == "play_music":
        mode_arg = str(payload.get("mode") or "auto").strip().lower()
        append = bool(payload.get("append", False))
        if append or mode_arg == "queue":
            action = "queue"
        elif mode_arg == "online":
            action = "stream"
        elif mode_arg in {"local", "shuffle", "artist", "mood", "genre", "playlist"}:
            action = "play_local"
        else:
            action = "search_library"
        return HudActivity(operation_id=op_id, mode="jori", domain="music", action=action, phase=phase)

    if name == "control_media":
        raw_act = str(payload.get("action") or "").strip().lower()
        act_map = {
            "pause": "pause",
            "resume": "resume",
            "next": "next",
            "previous": "previous",
            "prev": "previous",
            "stop": "stop",
            "quit_mpv": "stop",
            "loop": "loop",
        }
        return HudActivity(operation_id=op_id, mode="jori", domain="media_controls", action=act_map.get(raw_act, "update"), phase=phase)

    if name == "set_volume":
        raw_act = str(payload.get("action") or "").strip().lower()
        val = payload.get("value")
        if raw_act == "mute":
            return HudActivity(operation_id=op_id, mode="jori", domain="system_audio", action="mute", phase=phase)
        if raw_act == "unmute":
            return HudActivity(operation_id=op_id, mode="jori", domain="system_audio", action="unmute", phase=phase)
        if raw_act == "set" and val is not None:
            return HudActivity(operation_id=op_id, mode="jori", domain="system_audio", action="set", phase=phase, target=str(val))
        return HudActivity(operation_id=op_id, mode="jori", domain="system_audio", action="adjust", phase=phase)

    if name == "ask_codex":
        return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="handoff", phase=phase)

    if name in {"manage_codex", "cancel_codex", "codex_status"}:
        raw_act = (
            "cancel"
            if name == "cancel_codex"
            else ("status" if name == "codex_status" else str(payload.get("action") or "status").strip().lower())
        )
        if raw_act in {"cancel", "stop", "abort", "hold"}:
            if phase == "success" or res.get("cancelled"):
                return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="cancelled", phase="cancelled")
            return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="cancelling", phase=phase)
        return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="status", phase=phase)

    if name == "ask_gideon":
        return HudActivity(operation_id=op_id, mode="warm_gideon", domain="warm_gideon", action="handoff", phase=phase)

    if name == "switch_voice_or_mode":
        return HudActivity(operation_id=op_id, mode="jori", domain="reasoning", action="switch_mode", phase=phase)

    if name == "dictate_text":
        raw_paste = payload.get("paste")
        paste = True if raw_paste is None else (
            raw_paste.strip().lower() not in {"false", "0", "no", "off", ""}
            if isinstance(raw_paste, str)
            else bool(raw_paste)
        )
        return HudActivity(operation_id=op_id, mode="jori", domain="clipboard", action="paste" if paste else "copy", phase=phase)

    if name == "manage_snippet":
        snip_act = str(payload.get("action") or "list").strip().lower()
        act_map = {"list": "list_snippets", "add": "save_snippet", "remove": "remove_snippet"}
        return HudActivity(operation_id=op_id, mode="jori", domain="clipboard", action=act_map.get(snip_act, "list_snippets"), phase=phase)

    return HudActivity(operation_id=op_id, mode="jori", domain="reasoning", action="thinking", phase=phase)


def activity_for_codex_item(item: Mapping[str, Any], *, operation_id: str = "") -> Optional[HudActivity]:
    """Map a non-message Codex ``item/started`` payload to a structured :class:`HudActivity`."""
    if not isinstance(item, Mapping):
        return None
    raw_type = str(item.get("type") or "").strip()
    norm_type = raw_type.lower().replace("_", "")
    if norm_type in {"agentmessage", "usermessage", "reasoning", "plan", "enteredreviewmode", "exitedreviewmode"}:
        return None

    op_id = str(operation_id or item.get("id") or "")
    raw_args = item.get("arguments") if item.get("arguments") is not None else item.get("input")
    args_obj: Optional[dict[str, Any]] = raw_args if isinstance(raw_args, dict) else None
    cmd_raw = item.get("command") or item.get("cmd")
    if cmd_raw is None and args_obj is not None:
        cmd_raw = args_obj.get("command") or args_obj.get("cmd")

    if cmd_raw:
        cmd_str = " ".join(str(x) for x in cmd_raw if x is not None) if isinstance(cmd_raw, (list, tuple)) else str(cmd_raw)
        cmd_low = cmd_str.lower()
        if "music_win.py" in cmd_low:
            if re.search(r"\b(?:online|enqueue)\b", cmd_low):
                return HudActivity(operation_id=op_id, mode="codex", domain="music", action="search_online", phase="running")
            if re.search(r"\b(?:find|play|tastes)\b", cmd_low):
                return HudActivity(operation_id=op_id, mode="codex", domain="music", action="search_library", phase="running")
            if re.search(r"\b(?:pause|resume|next|previous|stop)\b", cmd_low):
                act = re.search(r"\b(pause|resume|next|previous|stop)\b", cmd_low).group(1)  # type: ignore[union-attr]
                return HudActivity(operation_id=op_id, mode="codex", domain="media_controls", action=act, phase="running")
            return HudActivity(operation_id=op_id, mode="codex", domain="media_controls", action="update", phase="running")
        if "win_tools.py" in cmd_low:
            if "everything" in cmd_low:
                return HudActivity(operation_id=op_id, mode="codex", domain="pc_files", action="search", phase="running", source="pc")
            if "notifications" in cmd_low:
                return HudActivity(operation_id=op_id, mode="codex", domain="phone_notifications", action="read", phase="running", source="phone")
            if "ring-phone" in cmd_low or "ring_phone" in cmd_low:
                return HudActivity(operation_id=op_id, mode="codex", domain="phone_ring", action="ring", phase="running", destination="phone")
            if "screenshot" in cmd_low:
                return HudActivity(operation_id=op_id, mode="codex", domain="screen", action="capture", phase="running")
            if "launch" in cmd_low:
                return HudActivity(operation_id=op_id, mode="codex", domain="windows_apps", action="launch", phase="running")
            if "audio" in cmd_low:
                return HudActivity(operation_id=op_id, mode="codex", domain="system_audio", action="adjust", phase="running")
        if re.search(r"\b(?:pytest|unittest|test_)\b", cmd_low):
            return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="run_tests", phase="running")
        if re.search(r"\b(?:rg|grep|fd|find|cat|head|tail|get-content|select-string|dir|ls)\b", cmd_low):
            return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="read_files", phase="running")
        return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="run_command", phase="running")

    if norm_type == "websearch":
        return HudActivity(operation_id=op_id, mode="codex", domain="web", action="search", phase="running")
    if norm_type in {"filechange", "applypatch"}:
        return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="update_files", phase="running")
    if norm_type == "mcptoolcall":
        tool_name = str(item.get("tool") or item.get("name") or "").strip().rsplit("/", 1)[-1]
        if any(tok in tool_name.lower() for tok in ("browser", "navigate", "page", "fetch", "web")):
            return HudActivity(operation_id=op_id, mode="codex", domain="web", action="read_page", phase="running")
        return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="use_tool", phase="running", target=_safe_target_name(tool_name))

    return HudActivity(operation_id=op_id, mode="codex", domain="codex", action="run_command", phase="running")


def should_preserve_recording_ownership(
    *,
    current_recording_active: bool,
    current_recording_id: str,
    current_state: str,
    incoming_recording_active: bool,
    incoming_recording_id: str,
    incoming_state: str,
    incoming_activity: Optional[HudActivity],
) -> bool:
    """Return True when an active recording must keep HUD ownership against a late callback."""
    if not (current_recording_active and current_state in {"listening", "transcribing"} and current_recording_id):
        return False
    if incoming_recording_active:
        return False
    if incoming_recording_id and incoming_recording_id == current_recording_id:
        return False
    if incoming_state == "idle" and not incoming_recording_id and incoming_activity is None:
        return False
    if incoming_activity is not None and incoming_activity.operation_id:
        return incoming_activity.operation_id != current_recording_id
    if incoming_recording_id and incoming_recording_id != current_recording_id:
        return True
    if incoming_state in {"thinking", "speaking", "error"} or incoming_activity is not None:
        return True
    return False
