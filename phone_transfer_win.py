#!/usr/bin/env python3
"""Headless PC-to-phone file transfer via NectarLink for GIDEON Windows.

Three layers:
1. File resolution (``resolve_file_for_phone``): smart shortcuts for latest
   screenshot / new screenshot / latest download / recent PDF + Everything IPC
   search, strict non-empty / non-partial filtering, and ambiguity reporting.
2. Capture retention / staging: protects active transfer captures from
   ``win_tools.take_screenshot`` rotation and stages volatile captures into an
   isolated staging file until the transfer reaches a terminal state.
3. Transport & async job manager (``PhoneTransferManager``): single clean
   NectarLink ``files.send`` + ``transfers.list`` backend with ``tx_*`` job IDs,
   truthful ``sending`` -> ``sent`` | ``failed`` transitions, duplicate-send
   protection, and zero auto-retries on denial or uncertain completion.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Callable, Optional
import uuid

import local_files_win
import win_tools

LOCAL_APP_DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
TRANSFER_STAGING_DIR = LOCAL_APP_DATA / "gideon-win" / "transfer_staging"

PARTIAL_DOWNLOAD_SUFFIXES = frozenset(
    {
        ".tmp",
        ".crdownload",
        ".part",
        ".partial",
        ".download",
        ".opdownload",
        ".!ut",
        ".bc!",
    }
)

_IGNORED_FILENAMES = frozenset({"desktop.ini", "thumbs.db", ".ds_store"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
_MEDIA_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic"})
_VIDEO_EXTS = frozenset({".mp4", ".mkv", ".mov", ".webm", ".avi"})
_ARCHIVE_EXTS = frozenset({".zip", ".7z", ".rar", ".tar", ".gz"})
_AUDIO_EXTS = frozenset({".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus"})
_DOC_EXTS = frozenset({".pdf", ".docx", ".doc", ".txt", ".md", ".xlsx", ".pptx", ".csv"})

_NECTARLINK_DENY_CODES = frozenset({"CONFIRM_DENIED", "SCOPE_DENIED", "READ_ONLY", "AGENT_ACCESS_OFF"})
_DONE_STATES = frozenset({"done", "completed", "complete", "succeeded", "success", "finished"})
_FAIL_STATES = frozenset({"failed", "fail", "error", "cancelled", "canceled", "rejected", "denied", "aborted", "timed_out"})

DEFAULT_POLL_TIMEOUT_S = 120.0
DEDUPE_COOLDOWN_S = 15.0
MAX_RECENT_JOBS = 100

_PROTECTED_LOCK = threading.Lock()
_PROTECTED_COUNTS: dict[str, int] = {}

_NEW_SCREENSHOT_RE = re.compile(
    r"\b(?:take|grab|capture|snap)\s+(?:a\s+|an\s+|new\s+|fresh\s+)?screen\s*shot\b"
    r"|\b(?:new|fresh)\s+screen\s*shot\b"
    r"|\bcurrent\s+screen\b",
    re.IGNORECASE,
)
_LATEST_SCREENSHOT_RE = re.compile(
    r"^(?:the\s+|my\s+)?(?:(?:latest|last|recent|newest|most\s+recent|that)\s+)?(?:screen\s*shot|screen\s*snip|snip|screen\s*capture)$"
    r"|\b(?:latest|last|recent|newest|most\s+recent|that)\s+(?:screen\s*shot|screen\s*snip|snip)\b",
    re.IGNORECASE,
)
_LATEST_DOWNLOAD_RE = re.compile(
    r"\b(?:latest|last|newest|most\s+recent|recent)\s+"
    r"(?:download(?:ed)?(?:\s+(?:file|item))?|file|pdf|document|doc|image|photo|picture|video|zip|archive|apk|mp3|audio)\b"
    r"|\b(?:file|pdf|document|doc|image|photo|picture|video|zip|archive|apk|mp3|audio)\s+(?:that\s+)?(?:i\s+)?just\s+downloaded\b"
    r"|\b(?:what\s+i\s+)?just\s+downloaded\b",
    re.IGNORECASE,
)
_LATEST_MODIFIER_RE = re.compile(r"\b(?:latest|last|newest|most\s+recent|recent)\b", re.IGNORECASE)


def _norm_path_key(path: Path | str) -> str:
    try:
        return os.path.normcase(str(Path(path).resolve(strict=False)))
    except Exception:
        return os.path.normcase(os.path.abspath(str(path)))


def protect_capture_path(path: Path | str) -> None:
    key = _norm_path_key(path)
    with _PROTECTED_LOCK:
        _PROTECTED_COUNTS[key] = _PROTECTED_COUNTS.get(key, 0) + 1


def unprotect_capture_path(path: Path | str) -> None:
    key = _norm_path_key(path)
    with _PROTECTED_LOCK:
        cur = _PROTECTED_COUNTS.get(key, 0)
        if cur <= 1:
            _PROTECTED_COUNTS.pop(key, None)
        else:
            _PROTECTED_COUNTS[key] = cur - 1


def is_capture_path_protected(path: Path | str) -> bool:
    key = _norm_path_key(path)
    with _PROTECTED_LOCK:
        return _PROTECTED_COUNTS.get(key, 0) > 0


if hasattr(win_tools, "register_capture_protect_checker"):
    win_tools.register_capture_protect_checker(is_capture_path_protected)


def _default_screenshot_dirs() -> list[Path]:
    home = Path.home()
    candidates = [
        home / "Pictures" / "Screenshots",
        home / "OneDrive" / "Pictures" / "Screenshots",
        win_tools.CAPTURES_DIR,
    ]
    seen: set[str] = set()
    out: list[Path] = []
    for d in candidates:
        k = _norm_path_key(d)
        if k not in seen:
            seen.add(k)
            out.append(d)
    return out


def _default_downloads_dir() -> Path:
    return Path.home() / "Downloads"


def _is_in_captures_dir(path: Path) -> bool:
    try:
        cap_key = _norm_path_key(win_tools.CAPTURES_DIR)
        parent_key = _norm_path_key(path.parent)
        return parent_key == cap_key
    except Exception:
        return False


def _is_ignored_search_path(path: Path) -> bool:
    if local_files_win.is_denied_sensitive_path(path):
        return True
    parts_cf = [p.casefold() for p in path.parts]
    if "nectarlink" in parts_cf:
        return True
    if _norm_path_key(path.parent) == _norm_path_key(TRANSFER_STAGING_DIR):
        return True
    noisy = {".git", "node_modules", "__pycache__", ".venv", "venv"}
    return any(p in noisy for p in parts_cf)


def validate_transfer_file(path: Path) -> tuple[bool, str]:
    """Validate that *path* is an existing, non-empty, completed local file."""
    return local_files_win.validate_local_file(path)


def _file_meta(path: Path) -> dict[str, Any]:
    st = path.stat()
    mtime = float(st.st_mtime)
    return {
        "filename": path.name,
        "path": str(path),
        "size_bytes": int(st.st_size),
        "modified_ts": mtime,
        "modified_iso": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(timespec="seconds"),
        "parent_name": path.parent.name,
    }


def _scan_dir_files(
    directory: Path,
    *,
    allowed_exts: Optional[frozenset[str]] = None,
) -> list[tuple[Path, float, int]]:
    if not directory.is_dir():
        return []
    found: list[tuple[Path, float, int]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    p = Path(entry.path)
                    if allowed_exts is not None and p.suffix.lower() not in allowed_exts:
                        continue
                    ok, _ = validate_transfer_file(p)
                    if not ok:
                        continue
                    st = entry.stat(follow_symlinks=False)
                    found.append((p, float(st.st_mtime), int(st.st_size)))
                except OSError:
                    continue
    except OSError:
        return []
    found.sort(key=lambda item: item[1], reverse=True)
    return found


def _exts_from_query(text: str) -> Optional[frozenset[str]]:
    low = (text or "").lower()
    if re.search(r"\bpdf\b", low):
        return frozenset({".pdf"})
    if re.search(r"\b(?:image|photo|picture|png|jpg|jpeg)\b", low):
        return _MEDIA_IMAGE_EXTS
    if re.search(r"\b(?:video|mp4|mkv|mov)\b", low):
        return _VIDEO_EXTS
    if re.search(r"\b(?:zip|archive|rar|7z)\b", low):
        return _ARCHIVE_EXTS
    if re.search(r"\bapk\b", low):
        return frozenset({".apk"})
    if re.search(r"\b(?:mp3|audio|flac|wav|song|recording)\b", low):
        return _AUDIO_EXTS
    if re.search(r"\b(?:document|doc|docx)\b", low):
        return _DOC_EXTS
    return None


def _clean_search_query(raw: str) -> str:
    cleaned = str(raw or "").strip().strip('"').strip("'")
    cleaned = re.sub(
        r"^(?:the\s+|my\s+|a\s+)?(?:file|document|pdf|image|photo|video|archive)\s+(?:named|called)\s+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"^(?:the\s+|my\s+)", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _looks_like_explicit_path(raw: str) -> bool:
    s = raw.strip().strip('"').strip("'")
    if not s:
        return False
    if re.match(r"^[A-Za-z]:[\\/]", s):
        return True
    if s.startswith(("\\\\", "~/", "~\\")):
        return True
    return ("\\" in s or "/" in s) and not s.startswith(("http://", "https://"))


def _rank_match_tier(path: Path, query: str) -> int:
    q_cf = query.casefold().strip()
    name_cf = path.name.casefold()
    stem_cf = path.stem.casefold()
    if name_cf == q_cf:
        return 3
    if stem_cf == q_cf:
        return 2
    tokens = [tok for tok in re.split(r"[\s_\-.]+", q_cf) if tok]
    if tokens and all(tok in name_cf for tok in tokens):
        return 1
    return 0


def _snapshot_context_for_ordinals(
    source_ctx: Optional[local_files_win.SessionObjectContext] = None,
) -> local_files_win.SessionObjectContext:
    """Create an isolated snapshot of pinned displayed/session file state for ordinal validation."""
    src = source_ctx if source_ctx is not None else local_files_win.get_session_context()
    snap = local_files_win.SessionObjectContext()
    with src._lock:
        snap.displayed_file_results = [dict(r) for r in src.displayed_file_results]
        snap.displayed_list_id = src.displayed_list_id
        snap.displayed_list_meta = dict(src.displayed_list_meta) if src.displayed_list_meta else None
        snap.displayed_expires_at = src.displayed_expires_at
        snap.last_file_results = [dict(r) for r in src.last_file_results]
        snap.last_file_results_meta = dict(src.last_file_results_meta) if src.last_file_results_meta else None
        snap.last_selected_file = dict(src.last_selected_file) if src.last_selected_file else None
        snap.last_opened_file = dict(src.last_opened_file) if src.last_opened_file else None
        snap.last_sent_file = dict(src.last_sent_file) if src.last_sent_file else None
        snap.last_pulled_file = dict(src.last_pulled_file) if src.last_pulled_file else None
    return snap


def resolve_file_for_phone(
    query: str = "",
    *,
    kind: str = "auto",
    limit: int = 5,
    screenshot_dirs: Optional[list[Path]] = None,
    downloads_dir: Optional[Path] = None,
    allow_fresh_capture: bool = True,
) -> dict[str, Any]:
    """Resolve a user file query or smart shortcut to a validated local file."""
    q_raw = str(query or "").strip().strip('"').strip("'")
    kind_norm = str(kind or "auto").strip().lower()
    if kind_norm not in {"auto", "screenshot", "new_screenshot", "download", "file", "path"}:
        kind_norm = "auto"

    if not q_raw and kind_norm == "auto":
        return {"ok": False, "status": "invalid", "error": "Missing file name or query to send."}

    # 1. Fresh screenshot request
    if kind_norm == "new_screenshot" or (kind_norm == "auto" and q_raw and _NEW_SCREENSHOT_RE.search(q_raw)):
        if not allow_fresh_capture:
            return {
                "ok": False,
                "status": "fresh_capture_disabled",
                "error": (
                    "Fresh screenshot capture is disabled for this request. "
                    "Ask explicitly to take a new screenshot, or specify an existing saved screenshot."
                ),
            }
        shot = win_tools.take_screenshot()
        if not shot.get("ok"):
            return {
                "ok": False,
                "status": "error",
                "error": str(shot.get("error") or "Failed to capture a new screenshot."),
            }
        shot_path = Path(str(shot["path"]))
        ok, err = validate_transfer_file(shot_path)
        if not ok:
            return {"ok": False, "status": "error", "error": err}
        local_files_win.get_session_context().record_selected_file(shot_path, source="new_screenshot")
        meta = _file_meta(shot_path)
        return {
            "ok": True,
            "status": "resolved",
            "resolution": "new_screenshot",
            "volatile_capture": True,
            **meta,
        }

    # 2. Explicit filesystem path
    if kind_norm == "path" or _looks_like_explicit_path(q_raw):
        explicit = Path(q_raw).expanduser()
        extra_roots = [
            p
            for p in (downloads_dir, *(screenshot_dirs or ()))
            if p is not None
        ]
        allowed, deny_err = local_files_win.is_allowed_user_file_path(explicit, extra_roots=extra_roots)
        if not allowed:
            return {"ok": False, "status": "access_denied", "error": deny_err}
        if explicit.exists():
            ok, err = validate_transfer_file(explicit)
            if not ok:
                return {"ok": False, "status": "invalid", "error": err}
            resolved_path = explicit.resolve()
            local_files_win.get_session_context().record_selected_file(resolved_path, source="explicit_path")
            meta = _file_meta(resolved_path)
            return {
                "ok": True,
                "status": "resolved",
                "resolution": "explicit_path",
                "volatile_capture": _is_in_captures_dir(explicit),
                **meta,
            }
        return {"ok": False, "status": "not_found", "error": f"File not found at '{q_raw}'."}

    # 3. Latest screenshot shortcut
    if kind_norm == "screenshot" or (kind_norm == "auto" and q_raw and _LATEST_SCREENSHOT_RE.search(q_raw)):
        dirs = screenshot_dirs if screenshot_dirs is not None else _default_screenshot_dirs()
        candidates: list[tuple[Path, float, int]] = []
        for sdir in dirs:
            candidates.extend(_scan_dir_files(sdir, allowed_exts=_IMAGE_EXTS))
        candidates.sort(key=lambda item: item[1], reverse=True)
        if candidates:
            best = candidates[0][0]
            local_files_win.get_session_context().record_selected_file(best, source="latest_screenshot")
            meta = _file_meta(best)
            return {
                "ok": True,
                "status": "resolved",
                "resolution": "latest_screenshot",
                "volatile_capture": _is_in_captures_dir(best),
                **meta,
            }
        ev_res = win_tools.everything_search("screenshot ext:png;jpg;jpeg", limit=8, sort="date_modified_desc")
        if ev_res.get("ok"):
            for item in ev_res.get("results") or []:
                p = Path(str(item.get("path") or ""))
                if _is_ignored_search_path(p):
                    continue
                ok, _ = validate_transfer_file(p)
                if ok:
                    local_files_win.get_session_context().record_selected_file(p, source="latest_screenshot")
                    meta = _file_meta(p)
                    return {
                        "ok": True,
                        "status": "resolved",
                        "resolution": "latest_screenshot",
                        "volatile_capture": _is_in_captures_dir(p),
                        **meta,
                    }
        return {"ok": False, "status": "not_found", "error": "No recent screenshot found."}

    # 4. Delegate download-scoped and general/pronoun queries to shared local_files_win resolver
    #    (Never drop a business/supplier query like "latest SRJ quotation" to grab an unrelated PDF.)
    dl_dir = downloads_dir if downloads_dir is not None else local_files_win.get_known_folder("downloads")
    effective_folder = "downloads" if kind_norm == "download" else ""
    effective_query = q_raw if q_raw else ("latest download" if kind_norm == "download" else "")

    resolved = local_files_win.resolve_local_file(
        effective_query,
        folder=effective_folder,
        limit=limit,
        allow_ambiguous=True,
        downloads_dir=dl_dir,
        screenshot_dirs=screenshot_dirs if screenshot_dirs is not None else _default_screenshot_dirs(),
    )
    if not resolved.get("ok"):
        out_err: dict[str, Any] = {
            "ok": False,
            "status": str(resolved.get("status") or "not_found"),
            "error": str(resolved.get("error") or f"No matching non-empty file found for '{q_raw}'."),
        }
        if resolved.get("candidates"):
            out_err["candidates"] = resolved["candidates"]
        return out_err

    best_path = Path(str(resolved["path"]))
    meta = _file_meta(best_path)
    return {
        "ok": True,
        "status": "resolved",
        "resolution": str(resolved.get("resolution") or "search_match"),
        "volatile_capture": _is_in_captures_dir(best_path),
        **meta,
    }


def _sanitize_untrusted_label(text: Any, max_len: int = 80) -> str:
    cleaned = " ".join(str(text or "").split())
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", cleaned)
    return cleaned[:max_len].strip()


def resolve_nectarlink_phone(device: Optional[str] = None) -> dict[str, Any]:
    """Find the target paired online phone in NectarLink without retrying denials."""
    res = win_tools.nectarlink_do("devices.list", None)
    if not res.get("ok"):
        out: dict[str, Any] = {
            "ok": False,
            "error": str(res.get("error") or "Could not query NectarLink devices."),
        }
        if res.get("error_code"):
            out["error_code"] = res["error_code"]
        return out

    result_obj = res.get("result")
    devices = result_obj.get("devices") if isinstance(result_obj, dict) else []
    if not isinstance(devices, list) or not devices:
        return {"ok": False, "error": "No paired devices found in NectarLink."}

    target_hint = str(device or "").strip()
    picked: Optional[dict[str, Any]] = None
    if target_hint:
        hint_cf = target_hint.casefold()
        for dev in devices:
            if not isinstance(dev, dict):
                continue
            did = str(dev.get("id") or "")
            dname = str(dev.get("name") or "")
            if did == target_hint or hint_cf in dname.casefold():
                picked = dev
                break
        if picked is None:
            return {"ok": False, "error": f"No paired NectarLink device matching '{target_hint}'."}
    else:
        phones = [d for d in devices if isinstance(d, dict) and str(d.get("kind") or "").lower() == "phone"]
        online_phones = [d for d in phones if d.get("online") is True]
        picked = online_phones[0] if online_phones else (phones[0] if phones else None)
        if picked is None:
            return {"ok": False, "error": "No paired phone found in NectarLink."}

    dev_id = str(picked.get("id") or "").strip()
    dev_name = _sanitize_untrusted_label(picked.get("name") or "your phone") or "your phone"
    if picked.get("online") is False:
        return {"ok": False, "error": f"{dev_name} is offline in NectarLink."}
    if not dev_id:
        return {"ok": False, "error": "NectarLink returned a device without an ID."}
    return {"ok": True, "device_id": dev_id, "device_name": dev_name}


class PhoneTransferManager:
    """Manages non-blocking NectarLink phone file transfers and job state."""

    def __init__(
        self,
        *,
        staging_dir: Path = TRANSFER_STAGING_DIR,
        poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
        dedupe_cooldown_s: float = DEDUPE_COOLDOWN_S,
    ) -> None:
        self.staging_dir = Path(staging_dir)
        self.poll_timeout_s = max(1.0, float(poll_timeout_s))
        self.dedupe_cooldown_s = max(0.0, float(dedupe_cooldown_s))
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._job_order: list[str] = []

    def _record_job(self, job: dict[str, Any]) -> None:
        with self._lock:
            jid = job["job_id"]
            self._jobs[jid] = dict(job)
            if jid not in self._job_order:
                self._job_order.append(jid)
            while len(self._job_order) > MAX_RECENT_JOBS:
                oldest = self._job_order.pop(0)
                if self._jobs.get(oldest, {}).get("status") != "sending":
                    self._jobs.pop(oldest, None)

    def _update_job(self, job_id: str, **updates: Any) -> Optional[dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            job.update(updates)
            return dict(job)

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(str(job_id or "").strip())
            return dict(job) if job is not None else None

    def list_jobs(self, *, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            ids = self._job_order[-max(1, int(limit)) :]
            return [dict(self._jobs[jid]) for jid in reversed(ids) if jid in self._jobs]

    def _find_duplicate_job(self, canonical_path: str, device_id: str) -> Optional[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            for jid in reversed(self._job_order):
                job = self._jobs.get(jid)
                if not job:
                    continue
                if job.get("canonical_path") != canonical_path or job.get("device_id") != device_id:
                    continue
                status = job.get("status")
                if status == "sending":
                    return dict(job)
                if status == "sent" and (now - float(job.get("completed_mono") or 0.0)) < self.dedupe_cooldown_s:
                    return dict(job)
        return None

    def _stage_file_if_volatile(self, src_path: Path, job_id: str, *, volatile: bool) -> tuple[Path, Optional[Path]]:
        if not (volatile or _is_in_captures_dir(src_path)):
            return src_path, None
        protect_capture_path(src_path)
        try:
            self.staging_dir.mkdir(parents=True, exist_ok=True)
            staged = self.staging_dir / f"{job_id}_{src_path.name}"
            shutil.copy2(src_path, staged)
            return staged, staged
        finally:
            unprotect_capture_path(src_path)

    @staticmethod
    def _cleanup_staged(staged_path: Optional[Path]) -> None:
        if staged_path is None:
            return
        try:
            staged_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _poll_transfer_worker(
        self,
        job_id: str,
        transfer_id: str,
        *,
        staged_path: Optional[Path],
        on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        deadline = time.monotonic() + self.poll_timeout_s
        delays = (0.35, 0.5, 0.75, 1.0, 1.5, 2.0)
        step = 0
        seen_active = False
        missing_count = 0
        final_job: Optional[dict[str, Any]] = None

        try:
            while time.monotonic() < deadline:
                time.sleep(delays[min(step, len(delays) - 1)])
                step += 1

                res = win_tools.nectarlink_do("transfers.list", None)
                if not res.get("ok"):
                    code = str(res.get("error_code") or "").strip()
                    err = str(res.get("error") or "Failed to query NectarLink transfer status.")
                    if code in _NECTARLINK_DENY_CODES:
                        final_job = self._update_job(
                            job_id,
                            status="failed",
                            error=err,
                            error_code=code,
                            completed_mono=time.monotonic(),
                        )
                        return
                    # Non-policy transient query issue: continue until timeout unless persistent
                    continue

                result_obj = res.get("result")
                transfers = result_obj.get("transfers") if isinstance(result_obj, dict) else []
                match = None
                if isinstance(transfers, list):
                    for item in transfers:
                        if isinstance(item, dict) and str(item.get("id") or "") == transfer_id:
                            match = item
                            break

                if match is None:
                    missing_count += 1
                    if seen_active or missing_count >= 4:
                        final_job = self._update_job(
                            job_id,
                            status="failed",
                            error="Transfer disappeared from NectarLink before reporting completion.",
                            completed_mono=time.monotonic(),
                        )
                        return
                    continue

                seen_active = True
                state = str(match.get("state") or match.get("status") or "").strip().lower()
                bytes_done = int(match.get("bytes_done") or 0)
                bytes_total = int(match.get("bytes_total") or 0)

                if state in _DONE_STATES:
                    if bytes_total > 0 and bytes_done < bytes_total:
                        final_job = self._update_job(
                            job_id,
                            status="failed",
                            error=f"Transfer ended incomplete ({bytes_done}/{bytes_total} bytes).",
                            bytes_done=bytes_done,
                            bytes_total=bytes_total,
                            completed_mono=time.monotonic(),
                        )
                        return
                    final_job = self._update_job(
                        job_id,
                        status="sent",
                        bytes_done=bytes_done,
                        bytes_total=bytes_total,
                        completed_mono=time.monotonic(),
                    )
                    return

                if state in _FAIL_STATES:
                    err = _sanitize_untrusted_label(match.get("error") or f"Transfer {state} on NectarLink.", 200)
                    final_job = self._update_job(
                        job_id,
                        status="failed",
                        error=err,
                        bytes_done=bytes_done,
                        bytes_total=bytes_total,
                        completed_mono=time.monotonic(),
                    )
                    return

                self._update_job(job_id, bytes_done=bytes_done, bytes_total=bytes_total, nectarlink_state=state)

            final_job = self._update_job(
                job_id,
                status="failed",
                error="Timed out waiting for NectarLink transfer completion.",
                completed_mono=time.monotonic(),
            )
        finally:
            self._cleanup_staged(staged_path)
            if final_job is None:
                final_job = self.get_job(job_id)
            if final_job is not None and on_complete is not None:
                try:
                    on_complete(final_job)
                except Exception:
                    pass

    def send_file(
        self,
        query: str = "",
        *,
        kind: str = "auto",
        device: Optional[str] = None,
        force: bool = False,
        screenshot_dirs: Optional[list[Path]] = None,
        downloads_dir: Optional[Path] = None,
        on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
        background: bool = True,
        allow_fresh_capture: bool = True,
    ) -> dict[str, Any]:
        """Resolve a file and send it to the paired phone via NectarLink."""
        resolved = resolve_file_for_phone(
            query,
            kind=kind,
            screenshot_dirs=screenshot_dirs,
            downloads_dir=downloads_dir,
            allow_fresh_capture=allow_fresh_capture,
        )
        if not resolved.get("ok"):
            out: dict[str, Any] = {
                "ok": False,
                "status": str(resolved.get("status") or "failed"),
                "error": str(resolved.get("error") or "Could not resolve file to send."),
            }
            if resolved.get("candidates"):
                out["candidates"] = resolved["candidates"]
            return out

        src_path = Path(str(resolved["path"]))
        extra_roots = [
            p
            for p in (downloads_dir, *(screenshot_dirs or ()))
            if p is not None
        ]
        allowed, deny_err = local_files_win.is_allowed_user_file_path(src_path, extra_roots=extra_roots)
        if not allowed:
            return {
                "ok": False,
                "status": "access_denied",
                "filename": src_path.name,
                "path": str(src_path),
                "error": deny_err,
            }
        canonical_path = _norm_path_key(src_path)

        dev = resolve_nectarlink_phone(device=device)
        if not dev.get("ok"):
            out = {
                "ok": False,
                "status": "failed",
                "filename": src_path.name,
                "path": str(src_path),
                "error": str(dev.get("error") or "Phone is unavailable in NectarLink."),
            }
            if dev.get("error_code"):
                out["error_code"] = dev["error_code"]
            return out

        device_id = str(dev["device_id"])
        device_name = str(dev["device_name"])

        if not force:
            dup = self._find_duplicate_job(canonical_path, device_id)
            if dup is not None:
                return {
                    "ok": True,
                    "status": str(dup["status"]),
                    "deduplicated": True,
                    "job_id": dup["job_id"],
                    "transfer_id": dup.get("transfer_id", ""),
                    "filename": dup["filename"],
                    "path": dup["path"],
                    "size_bytes": dup["size_bytes"],
                    "device_id": device_id,
                    "device_name": device_name,
                }

        job_id = f"tx_{uuid.uuid4().hex[:12]}"
        staged_path: Optional[Path] = None
        try:
            send_path, staged_path = self._stage_file_if_volatile(
                src_path,
                job_id,
                volatile=bool(resolved.get("volatile_capture")),
            )
        except Exception as exc:
            return {
                "ok": False,
                "status": "failed",
                "job_id": job_id,
                "filename": src_path.name,
                "path": str(src_path),
                "error": f"Failed to prepare file for transfer: {exc}",
            }

        send_res = win_tools.nectarlink_do(
            "files.send",
            {"device": device_id, "paths": [str(send_path)]},
        )
        if not send_res.get("ok"):
            self._cleanup_staged(staged_path)
            err = str(send_res.get("error") or "NectarLink failed to start transfer.")
            code = str(send_res.get("error_code") or "").strip()
            fail_job = {
                "job_id": job_id,
                "status": "failed",
                "filename": src_path.name,
                "path": str(src_path),
                "canonical_path": canonical_path,
                "size_bytes": int(resolved["size_bytes"]),
                "device_id": device_id,
                "device_name": device_name,
                "error": err,
                "error_code": code,
                "started_mono": time.monotonic(),
                "completed_mono": time.monotonic(),
            }
            self._record_job(fail_job)
            out = {
                "ok": False,
                "status": "failed",
                "job_id": job_id,
                "filename": src_path.name,
                "path": str(src_path),
                "device_name": device_name,
                "error": err,
            }
            if code:
                out["error_code"] = code
            return out

        result_obj = send_res.get("result")
        transfer_id = str(result_obj.get("transfer_id") or "").strip() if isinstance(result_obj, dict) else ""
        if not transfer_id:
            self._cleanup_staged(staged_path)
            err = "NectarLink files.send did not return a transfer_id."
            fail_job = {
                "job_id": job_id,
                "status": "failed",
                "filename": src_path.name,
                "path": str(src_path),
                "canonical_path": canonical_path,
                "size_bytes": int(resolved["size_bytes"]),
                "device_id": device_id,
                "device_name": device_name,
                "error": err,
                "started_mono": time.monotonic(),
                "completed_mono": time.monotonic(),
            }
            self._record_job(fail_job)
            return {
                "ok": False,
                "status": "failed",
                "job_id": job_id,
                "filename": src_path.name,
                "path": str(src_path),
                "device_name": device_name,
                "error": err,
            }

        job = {
            "job_id": job_id,
            "transfer_id": transfer_id,
            "status": "sending",
            "filename": src_path.name,
            "path": str(src_path),
            "canonical_path": canonical_path,
            "size_bytes": int(resolved["size_bytes"]),
            "device_id": device_id,
            "device_name": device_name,
            "resolution": resolved.get("resolution"),
            "started_mono": time.monotonic(),
            "completed_mono": None,
            "bytes_done": 0,
            "bytes_total": int(resolved["size_bytes"]),
            "error": None,
        }
        self._record_job(job)
        if src_path.exists():
            local_files_win.get_session_context().record_sent_file(src_path, source="phone_transfer")

        if background:
            worker = threading.Thread(
                target=self._poll_transfer_worker,
                args=(job_id, transfer_id),
                kwargs={"staged_path": staged_path, "on_complete": on_complete},
                name=f"phone-tx-{job_id}",
                daemon=True,
            )
            worker.start()
        else:
            self._poll_transfer_worker(
                job_id,
                transfer_id,
                staged_path=staged_path,
                on_complete=on_complete,
            )
            finished = self.get_job(job_id) or job
            return {
                "ok": finished["status"] == "sent",
                "status": finished["status"],
                "job_id": job_id,
                "transfer_id": transfer_id,
                "filename": src_path.name,
                "path": str(src_path),
                "size_bytes": int(resolved["size_bytes"]),
                "device_id": device_id,
                "device_name": device_name,
                **({"error": finished["error"]} if finished.get("error") else {}),
                **({"error_code": finished["error_code"]} if finished.get("error_code") else {}),
            }

        return {
            "ok": True,
            "status": "sending",
            "job_id": job_id,
            "transfer_id": transfer_id,
            "filename": src_path.name,
            "path": str(src_path),
            "size_bytes": int(resolved["size_bytes"]),
            "device_id": device_id,
            "device_name": device_name,
        }

    def send_files_to_phone(
        self,
        queries_or_paths: str | list[str | Path] | tuple[str | Path, ...],
        *,
        device: Optional[str] = None,
        force: bool = False,
        screenshot_dirs: Optional[list[Path]] = None,
        downloads_dir: Optional[Path] = None,
        on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
        background: bool = True,
        allow_fresh_capture: bool = False,
        ctx: Optional[local_files_win.SessionObjectContext] = None,
        strict_unchanged: bool = True,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Send one or multiple files to the paired phone with per-item outcomes.

        Accepts either a natural multi-ordinal expression (e.g. ``"the first two"``,
        ``"rows 1 and 2"``) resolved strictly against the pinned displayed list, or
        an explicit sequence of file paths / queries. Never substitutes another file
        when a reference is missing, modified, or expired, and never auto-retries
        on ``CONFIRM_DENIED`` or other denial codes.
        """
        list_id = ""
        targets: list[dict[str, Any]] = []

        if isinstance(queries_or_paths, (str, Path)):
            raw_q = str(queries_or_paths).strip()
            if not raw_q:
                msg = "Missing file names or selection to send."
                return {
                    "ok": False,
                    "status": "failed",
                    "sent_count": 0,
                    "sending_count": 0,
                    "failed_count": 0,
                    "total_count": 0,
                    "items": [],
                    "error": msg,
                    "spoken": msg,
                }
            if isinstance(queries_or_paths, str) and not _looks_like_explicit_path(raw_q):
                multi = local_files_win.resolve_file_references_multi(
                    raw_q,
                    ctx=ctx,
                    strict_unchanged=strict_unchanged,
                    now_ts=now_ts,
                )
                multi_status = str(multi.get("status") or "")
                list_id = str(multi.get("list_id") or "")
                if multi_status != "not_a_reference":
                    if not multi.get("ok") and not multi.get("resolved"):
                        err_msg = str(multi.get("error") or "Could not resolve selected files.")
                        out_status = multi_status
                        if multi_status == "modified_since_selected":
                            out_status = "needs_confirmation"
                        out_err: dict[str, Any] = {
                            "ok": False,
                            "status": out_status,
                            "sent_count": 0,
                            "sending_count": 0,
                            "failed_count": len(multi.get("errors") or []),
                            "total_count": int(multi.get("requested_count") or 0),
                            "list_id": list_id,
                            "items": list(multi.get("items") or []),
                            "error": err_msg,
                            "spoken": err_msg,
                        }
                        if multi.get("needs_refresh"):
                            out_err["needs_refresh"] = True
                        if multi.get("needs_confirmation"):
                            out_err["needs_confirmation"] = True
                        return out_err
                    for item in multi.get("items") or []:
                        if item.get("ok"):
                            targets.append(
                                {
                                    "index": int(item.get("index") or len(targets) + 1),
                                    "query": str(item["path"]),
                                    "kind": "path",
                                    "filename": str(item.get("filename") or Path(str(item["path"])).name),
                                    "path": str(item["path"]),
                                    "pre_failed": None,
                                }
                            )
                        else:
                            targets.append(
                                {
                                    "index": int(item.get("index") or len(targets) + 1),
                                    "query": str(item.get("path") or ""),
                                    "kind": "path",
                                    "filename": str(item.get("filename") or f"row {item.get('index', len(targets) + 1)}"),
                                    "path": str(item.get("path") or ""),
                                    "pre_failed": dict(item),
                                }
                            )
                else:
                    targets.append(
                        {
                            "index": 1,
                            "query": raw_q,
                            "kind": "auto",
                            "filename": raw_q,
                            "path": "",
                            "pre_failed": None,
                        }
                    )
            else:
                p = Path(raw_q)
                targets.append(
                    {
                        "index": 1,
                        "query": raw_q,
                        "kind": "path",
                        "filename": p.name or raw_q,
                        "path": raw_q,
                        "pre_failed": None,
                    }
                )
        else:
            seq = list(queries_or_paths)
            if not seq:
                msg = "No files were specified to send."
                return {
                    "ok": False,
                    "status": "failed",
                    "sent_count": 0,
                    "sending_count": 0,
                    "failed_count": 0,
                    "total_count": 0,
                    "items": [],
                    "error": msg,
                    "spoken": msg,
                }
            snap_ctx = _snapshot_context_for_ordinals(ctx)
            for idx, entry in enumerate(seq, start=1):
                raw_entry = str(entry).strip()
                is_path = isinstance(entry, Path) or _looks_like_explicit_path(raw_entry)
                if is_path:
                    fname = Path(raw_entry).name or raw_entry
                    targets.append(
                        {
                            "index": idx,
                            "query": raw_entry,
                            "kind": "path",
                            "filename": fname,
                            "path": raw_entry,
                            "pre_failed": None,
                        }
                    )
                    continue

                if not raw_entry:
                    targets.append(
                        {
                            "index": idx,
                            "query": "",
                            "kind": "auto",
                            "filename": f"row {idx}",
                            "path": "",
                            "pre_failed": {
                                "filename": f"row {idx}",
                                "path": "",
                                "status": "invalid",
                                "error": "Missing file name or selection to send.",
                            },
                        }
                    )
                    continue

                multi = local_files_win.resolve_file_references_multi(
                    raw_entry,
                    ctx=snap_ctx,
                    strict_unchanged=strict_unchanged,
                    now_ts=now_ts,
                )
                multi_status = str(multi.get("status") or "")
                if multi_status != "not_a_reference":
                    list_id = list_id or str(multi.get("list_id") or "")
                    if multi_status == "list_expired":
                        err_msg = str(multi.get("error") or "That file list has expired.")
                        return {
                            "ok": False,
                            "status": "list_expired",
                            "sent_count": 0,
                            "sending_count": 0,
                            "failed_count": len(seq),
                            "total_count": len(seq),
                            "list_id": list_id,
                            "items": list(multi.get("items") or []),
                            "needs_refresh": True,
                            "error": err_msg,
                            "spoken": err_msg,
                        }
                    multi_items = list(multi.get("items") or [])
                    if not multi_items:
                        targets.append(
                            {
                                "index": idx,
                                "query": raw_entry,
                                "kind": "path",
                                "filename": raw_entry,
                                "path": "",
                                "pre_failed": {
                                    "filename": raw_entry,
                                    "path": "",
                                    "status": multi_status or "not_found",
                                    "error": str(multi.get("error") or "Could not resolve selected file."),
                                    "needs_confirmation": bool(multi.get("needs_confirmation")),
                                },
                            }
                        )
                        continue
                    for item in multi_items:
                        item_idx = int(item.get("index") or len(targets) + 1)
                        if item.get("ok"):
                            targets.append(
                                {
                                    "index": item_idx,
                                    "query": str(item["path"]),
                                    "kind": "path",
                                    "filename": str(item.get("filename") or Path(str(item["path"])).name),
                                    "path": str(item["path"]),
                                    "pre_failed": None,
                                }
                            )
                        else:
                            targets.append(
                                {
                                    "index": item_idx,
                                    "query": str(item.get("path") or ""),
                                    "kind": "path",
                                    "filename": str(item.get("filename") or f"row {item_idx}"),
                                    "path": str(item.get("path") or ""),
                                    "pre_failed": dict(item),
                                }
                            )
                    continue

                if local_files_win.is_session_reference_query(raw_entry):
                    ref = local_files_win.resolve_file_reference(
                        raw_entry,
                        ctx=snap_ctx,
                        strict_unchanged=strict_unchanged,
                        now_ts=now_ts,
                    )
                    ref_status = str(ref.get("status") or "")
                    list_id = list_id or str(ref.get("list_id") or "")
                    if ref_status == "list_expired":
                        err_msg = str(ref.get("error") or "That file list has expired.")
                        return {
                            "ok": False,
                            "status": "list_expired",
                            "sent_count": 0,
                            "sending_count": 0,
                            "failed_count": len(seq),
                            "total_count": len(seq),
                            "list_id": list_id,
                            "items": [dict(ref)],
                            "needs_refresh": True,
                            "error": err_msg,
                            "spoken": err_msg,
                        }
                    ref_idx = int(ref.get("index") or idx)
                    if ref.get("ok"):
                        targets.append(
                            {
                                "index": ref_idx,
                                "query": str(ref["path"]),
                                "kind": "path",
                                "filename": str(ref.get("filename") or Path(str(ref["path"])).name),
                                "path": str(ref["path"]),
                                "pre_failed": None,
                            }
                        )
                    else:
                        targets.append(
                            {
                                "index": ref_idx,
                                "query": str(ref.get("path") or ""),
                                "kind": "path",
                                "filename": str(ref.get("filename") or raw_entry),
                                "path": str(ref.get("path") or ""),
                                "pre_failed": dict(ref),
                            }
                        )
                    continue

                targets.append(
                    {
                        "index": idx,
                        "query": raw_entry,
                        "kind": "auto",
                        "filename": raw_entry,
                        "path": "",
                        "pre_failed": None,
                    }
                )

        outcomes: list[dict[str, Any]] = []
        for target in targets:
            idx = int(target["index"])
            pre_fail = target["pre_failed"]
            if pre_fail is not None:
                fname = str(pre_fail.get("filename") or target["filename"])
                fpath = str(pre_fail.get("path") or target["path"])
                ferr = str(pre_fail.get("error") or "File is unavailable.")
                fstatus = str(pre_fail.get("status") or "failed")
                outcomes.append(
                    {
                        "index": idx,
                        "filename": fname,
                        "path": fpath,
                        "ok": False,
                        "status": fstatus,
                        "error": ferr,
                        "error_code": "",
                        "job_id": "",
                        "transfer_id": "",
                        "needs_confirmation": bool(pre_fail.get("needs_confirmation")),
                        "spoken": f"Could not send {fname}: {ferr}",
                    }
                )
                continue

            if target["kind"] == "path" and target["path"]:
                p_check = Path(target["path"])
                valid, v_err = validate_transfer_file(p_check)
                if not valid:
                    outcomes.append(
                        {
                            "index": idx,
                            "filename": p_check.name or target["filename"],
                            "path": str(p_check),
                            "ok": False,
                            "status": "missing_reference" if not p_check.exists() else "invalid",
                            "error": v_err,
                            "error_code": "",
                            "job_id": "",
                            "transfer_id": "",
                            "spoken": f"Could not send {p_check.name or target['filename']}: {v_err}",
                        }
                    )
                    continue

            # Send single file through standard NectarLink path (zero auto-retry on denial)
            res = self.send_file(
                target["query"],
                kind=target["kind"],
                device=device,
                force=force,
                screenshot_dirs=screenshot_dirs,
                downloads_dir=downloads_dir,
                on_complete=on_complete,
                background=background,
                allow_fresh_capture=allow_fresh_capture,
            )
            fname = str(res.get("filename") or target["filename"])
            fpath = str(res.get("path") or target["path"])
            item_status = str(res.get("status") or ("sent" if res.get("ok") else "failed"))
            item_ok = bool(res.get("ok"))
            item_err = str(res.get("error") or "")
            item_code = str(res.get("error_code") or "")
            dev_name = str(res.get("device_name") or "your phone")

            if item_status == "sent":
                item_spoken = f"Sent {fname} to {dev_name}."
            elif item_status == "sending":
                item_spoken = f"Sending {fname} to {dev_name}."
            elif item_code in _NECTARLINK_DENY_CODES:
                reason = item_err or "transfer denied"
                item_spoken = f"{fname} was not sent ({reason})."
            else:
                reason = item_err or item_status
                item_spoken = f"Failed to send {fname} ({reason})."

            outcomes.append(
                {
                    "index": idx,
                    "filename": fname,
                    "path": fpath,
                    "ok": item_ok,
                    "status": item_status,
                    "error": item_err,
                    "error_code": item_code,
                    "job_id": str(res.get("job_id") or ""),
                    "transfer_id": str(res.get("transfer_id") or ""),
                    "device_name": dev_name if item_ok else str(res.get("device_name") or ""),
                    "spoken": item_spoken,
                }
            )

        sent_count = sum(1 for it in outcomes if it["status"] == "sent")
        sending_count = sum(1 for it in outcomes if it["status"] == "sending")
        failed_count = sum(1 for it in outcomes if not it["ok"])
        ok_count = sent_count + sending_count
        any_denied = any(it.get("error_code") in _NECTARLINK_DENY_CODES for it in outcomes)
        all_needs_confirm = bool(outcomes) and all(it.get("needs_confirmation") for it in outcomes)

        if ok_count > 0 and failed_count > 0:
            agg_status = "partial"
            agg_ok = False
        elif sent_count > 0 and failed_count == 0 and sending_count == 0:
            agg_status = "sent"
            agg_ok = True
        elif sending_count > 0 and failed_count == 0:
            agg_status = "sending"
            agg_ok = True
        elif all_needs_confirm:
            agg_status = "needs_confirmation"
            agg_ok = False
        else:
            agg_status = "failed"
            agg_ok = False

        if len(outcomes) == 1:
            spoken = outcomes[0]["spoken"]
        elif agg_status == "sent":
            names = ", ".join(it["filename"] for it in outcomes)
            spoken = f"Sent {len(outcomes)} files to {outcomes[0].get('device_name') or 'your phone'}: {names}."
        elif agg_status == "sending":
            names = ", ".join(it["filename"] for it in outcomes)
            spoken = f"Sending {len(outcomes)} files to {outcomes[0].get('device_name') or 'your phone'}: {names}."
        elif agg_status == "partial":
            parts: list[str] = []
            for it in outcomes:
                if it["status"] == "sent":
                    parts.append(f"sent {it['filename']}")
                elif it["status"] == "sending":
                    parts.append(f"started sending {it['filename']}")
                else:
                    detail = it["error"] or it["error_code"] or it["status"]
                    parts.append(f"did not send {it['filename']} ({detail})")
            spoken = "Partial transfer: " + "; ".join(parts) + "."
        else:
            parts = [f"{it['filename']} ({it['error'] or it['error_code'] or it['status']})" for it in outcomes]
            spoken = "Could not send files: " + "; ".join(parts) + "."

        first_err = next((it["error"] for it in outcomes if it.get("error")), "")
        result_out: dict[str, Any] = {
            "ok": agg_ok,
            "status": agg_status,
            "sent_count": sent_count,
            "sending_count": sending_count,
            "failed_count": failed_count,
            "total_count": len(outcomes),
            "list_id": list_id,
            "items": outcomes,
            "spoken": spoken,
        }
        if any_denied:
            result_out["approval_denied"] = True
        if all_needs_confirm:
            result_out["needs_confirmation"] = True
        if first_err and not agg_ok:
            result_out["error"] = first_err
        return result_out


_DEFAULT_MANAGER = PhoneTransferManager()


def send_file_to_phone(
    query: str = "",
    *,
    kind: str = "auto",
    device: Optional[str] = None,
    force: bool = False,
    on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
    background: bool = True,
    allow_fresh_capture: bool = True,
) -> dict[str, Any]:
    """Send a resolved local file to the user's phone via NectarLink."""
    return _DEFAULT_MANAGER.send_file(
        query,
        kind=kind,
        device=device,
        force=force,
        on_complete=on_complete,
        background=background,
        allow_fresh_capture=allow_fresh_capture,
    )


def send_files_to_phone(
    queries_or_paths: str | list[str | Path] | tuple[str | Path, ...],
    *,
    device: Optional[str] = None,
    force: bool = False,
    on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
    background: bool = True,
    allow_fresh_capture: bool = False,
    ctx: Optional[local_files_win.SessionObjectContext] = None,
    strict_unchanged: bool = True,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Send one or multiple resolved files to the user's phone via NectarLink."""
    return _DEFAULT_MANAGER.send_files_to_phone(
        queries_or_paths,
        device=device,
        force=force,
        on_complete=on_complete,
        background=background,
        allow_fresh_capture=allow_fresh_capture,
        ctx=ctx,
        strict_unchanged=strict_unchanged,
        now_ts=now_ts,
    )


def get_transfer_status(job_id: Optional[str] = None) -> dict[str, Any]:
    """Inspect one or recent phone file transfer jobs."""
    if job_id:
        job = _DEFAULT_MANAGER.get_job(job_id)
        if job is None:
            return {"ok": False, "error": f"Unknown transfer job '{job_id}'."}
        return {"ok": True, "job": job}
    return {"ok": True, "jobs": _DEFAULT_MANAGER.list_jobs(limit=10)}
