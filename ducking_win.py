"""Windows per-session audio ducking using pycaw on a dedicated COM thread."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import queue
import threading
import time
from typing import Optional

logger = logging.getLogger("gideon.win.ducking")

_PROTECTED_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "pythonw.exe",
        "bluecaster-core.exe",
        "bluecaster.exe",
        "windhawk-mod.exe",
        "windhawk.exe",
        "audiodg.exe",
    }
)


def _extract_proc_name_from_sid(sid: str) -> str:
    """Extract executable basename (e.g. ``ego.exe``) from a WASAPI InstanceIdentifier."""
    if not sid:
        return ""
    parts = sid.split("|")
    if len(parts) < 2:
        return ""
    exe_part = parts[1].split("%b", 1)[0].strip()
    if not exe_part or exe_part == "#":
        return ""
    base = exe_part.rsplit("\\", 1)[-1].rsplit("/", 1)[-1].strip()
    return base if base.lower().endswith(".exe") else ""


def _parse_duck_level() -> float:
    try:
        val = float(os.environ.get("GIDEON_DUCK_LEVEL", "0.05"))
    except ValueError:
        val = 0.05
    return max(0.0, min(1.0, val))


DUCK_LEVEL = _parse_duck_level()


class AudioDucker:
    """Ducks other Windows audio sessions while Gideon listens/speaks and restores cleanly."""

    def __init__(
        self,
        duck_level: Optional[float] = None,
        *,
        duck_steps: Optional[int] = None,
        duck_duration_s: Optional[float] = None,
        restore_steps: Optional[int] = None,
        restore_duration_s: Optional[float] = None,
        state_path: Optional[Path] = None,
        pending_poll_s: float = 1.5,
        pending_ttl_s: float = 1800.0,
    ) -> None:
        self.duck_level = DUCK_LEVEL if duck_level is None else max(0.0, min(1.0, float(duck_level)))
        ramp_enabled = os.environ.get("GIDEON_DUCK_RAMP", "1").strip().lower() not in {"0", "false", "no", "off"}
        self._duck_steps = max(1, int(duck_steps if duck_steps is not None else (3 if ramp_enabled else 1)))
        self._duck_duration_s = max(0.0, float(duck_duration_s if duck_duration_s is not None else (0.05 if ramp_enabled else 0.0)))
        self._restore_steps = max(1, int(restore_steps if restore_steps is not None else (5 if ramp_enabled else 1)))
        self._restore_duration_s = max(0.0, float(restore_duration_s if restore_duration_s is not None else (0.16 if ramp_enabled else 0.0)))
        self._pending_poll_s = max(0.05, float(pending_poll_s))
        self._pending_ttl_s = max(1.0, float(pending_ttl_s))
        self._own_pid = os.getpid()
        self._parent_pid = os.getppid()
        self._protected_pids = {p for p in (self._own_pid, self._parent_pid) if p and p > 0}
        self._state_path: Optional[Path] = Path(state_path) if state_path is not None else None
        self._queue: queue.Queue[Optional[str]] = queue.Queue()
        self._lock = threading.Lock()
        self._is_ducked = False
        # (session_id, pid, proc_name, idx) -> (original_volume, target_ducked_volume)
        self._saved: dict[tuple[str, int, str, int], tuple[float, float]] = {}
        # proc_name_cf -> (original_volume, target_ducked_volume, deadline_monotonic)
        # Tracks ducked apps whose WASAPI session expired/vanished or failed COM restore so
        # they are restored immediately when they reappear instead of staying stuck at 5%.
        self._pending_restore: dict[str, tuple[float, float, float]] = {}
        self._pending_unduck: set[tuple[str, float]] = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._worker, name="gideon-audio-duck", daemon=True)
        self._thread.start()

    @property
    def is_ducked(self) -> bool:
        with self._lock:
            return self._is_ducked

    def _has_pending_restore(self) -> bool:
        with self._lock:
            return bool(self._pending_restore)

    def duck(self) -> None:
        if self._stop.is_set():
            return
        self._queue.put("duck")

    def restore(self) -> None:
        if self._stop.is_set():
            return
        self._queue.put("restore")

    def unduck_process(self, proc_name: str = "mpv.exe", min_vol: float = 0.12) -> None:
        """Ensure ``proc_name`` is not trapped at a stale ducked volume in Windows Mixer."""
        if self._stop.is_set():
            return
        with self._lock:
            self._pending_unduck.add((proc_name.strip().casefold(), float(min_vol)))
        self._queue.put("unduck")

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        self._queue.put("restore")
        self._queue.put(None)
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _worker(self) -> None:
        com_inited = False
        try:
            import comtypes

            comtypes.CoInitialize()
            com_inited = True
        except Exception as exc:
            logger.debug("AudioDucker CoInitialize skipped: %s", exc)

        try:
            self._recover_stale_state_on_startup()
            while True:
                timeout = self._pending_poll_s if (not self.is_ducked and self._has_pending_restore()) else None
                try:
                    cmd = self._queue.get(timeout=timeout)
                except queue.Empty:
                    if not self.is_ducked:
                        self._do_pending_restore_sweep()
                    continue
                if cmd is None:
                    break
                # Coalesce rapid back-to-back duck/restore requests while preserving unduck requests
                unduck_requested = cmd == "unduck"
                while not self._queue.empty():
                    try:
                        nxt = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        cmd = "restore_and_exit"
                        break
                    if nxt == "unduck":
                        unduck_requested = True
                    else:
                        cmd = nxt

                if cmd == "duck":
                    self._do_duck()
                elif cmd == "restore":
                    self._do_restore()
                    self._do_unduck_pending()
                elif cmd == "unduck":
                    if self.is_ducked:
                        self._duck_newly_spawned_pending()
                    else:
                        self._do_unduck_pending()
                elif cmd == "restore_and_exit":
                    self._do_restore()
                    self._do_unduck_pending()
                    break
                if unduck_requested and cmd not in {"restore", "unduck", "restore_and_exit"}:
                    if self.is_ducked:
                        self._duck_newly_spawned_pending()
                    else:
                        self._do_unduck_pending()
        finally:
            if com_inited:
                try:
                    import comtypes

                    comtypes.CoUninitialize()
                except Exception:
                    pass

    def _raw_sessions(self):
        import comtypes
        from pycaw.pycaw import AudioSession, AudioUtilities, IAudioSessionControl2, IAudioSessionManager2

        raw_sessions = []
        try:
            enum = AudioUtilities.GetDeviceEnumerator()
            # eRender = 0, DEVICE_STATE_ACTIVE = 1
            col = enum.EnumAudioEndpoints(0, 1)
            dev_count = col.GetCount()
            for dev_idx in range(dev_count):
                try:
                    dev = col.Item(dev_idx)
                    iface = dev.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None)
                    mgr = iface.QueryInterface(IAudioSessionManager2)
                    se = mgr.GetSessionEnumerator()
                    for i in range(se.GetCount()):
                        try:
                            ctl = se.GetSession(i)
                            if ctl is None:
                                continue
                            ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                            if ctl2 is not None:
                                raw_sessions.append(AudioSession(ctl2))
                        except Exception:
                            continue
                except Exception:
                    continue
        except Exception:
            raw_sessions = []

        if not raw_sessions:
            raw_sessions = AudioUtilities.GetAllSessions()
        return raw_sessions

    def _iter_sessions(self):
        raw_sessions = self._raw_sessions()
        for idx, session in enumerate(raw_sessions):
            # Isolate every session property read so a single AccessDenied / COMError
            # on an unrelated elevated or expired session NEVER aborts the full scan.
            try:
                sid = str(
                    getattr(session, "InstanceIdentifier", None)
                    or getattr(session, "SessionInstanceIdentifier", None)
                    or ""
                )
            except Exception:
                sid = ""

            pid_int = 0
            try:
                pid = getattr(session, "ProcessId", None)
                if pid is not None:
                    pid_int = int(pid)
            except Exception:
                pid_int = 0

            proc = None
            try:
                proc = getattr(session, "Process", None)
            except Exception:
                proc = None

            if pid_int == 0 and proc is not None:
                try:
                    pid_int = int(proc.pid)
                except Exception:
                    pid_int = 0

            name = ""
            if proc is not None:
                try:
                    name = proc.name() or ""
                except Exception:
                    name = ""
            if not name and sid:
                name = _extract_proc_name_from_sid(sid)

            # Skip Windows System Sounds (pid=0 with no process/exe) and protected processes
            if pid_int == 0 and not name:
                continue
            if pid_int in self._protected_pids:
                continue
            if name.strip().casefold() in _PROTECTED_PROCESS_NAMES:
                continue

            try:
                vol = getattr(session, "SimpleAudioVolume", None)
            except Exception:
                vol = None
            if vol is None:
                continue

            yield (sid, pid_int, name, idx), vol

    def _rescue_own_session(self, min_vol: float = 0.25) -> int:
        rescued = 0
        try:
            for session in self._raw_sessions():
                try:
                    proc = getattr(session, "Process", None)
                except Exception:
                    proc = None
                try:
                    pid = getattr(session, "ProcessId", None)
                except Exception:
                    pid = None
                if pid is None and proc is not None:
                    try:
                        pid = proc.pid
                    except Exception:
                        continue
                if pid is None or int(pid) != self._own_pid:
                    continue
                try:
                    vol = getattr(session, "SimpleAudioVolume", None)
                except Exception:
                    vol = None
                if vol is None:
                    continue
                try:
                    cur = float(vol.GetMasterVolume())
                    if 0.0 < cur <= min_vol:
                        vol.SetMasterVolume(1.0, None)
                        rescued += 1
                except Exception:
                    continue
        except Exception:
            pass
        if rescued:
            logger.info("[Duck] Rescued GIDEON own audio session(s) -> 100%%")
        return rescued

    def _persist_state_file(
        self,
        saved: Optional[dict[tuple[str, int, str, int], tuple[float, float]]] = None,
        pending: Optional[dict[str, tuple[float, float, float]]] = None,
    ) -> None:
        if self._state_path is None:
            return
        by_proc: dict[str, float] = {}
        if pending:
            for cf, (orig, _target, _deadline) in pending.items():
                if cf:
                    by_proc[cf] = max(by_proc.get(cf, 0.0), float(orig))
        if saved:
            for (_sid, _pid, pname, _idx), (orig, _target) in saved.items():
                cf = pname.strip().casefold()
                if cf:
                    by_proc[cf] = max(by_proc.get(cf, 0.0), float(orig))
        if not by_proc:
            self._clear_duck_state_file()
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"duck_level": self.duck_level, "procs": by_proc}), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except OSError:
            pass

    def _save_duck_state_file(self, saved: dict[tuple[str, int, str, int], tuple[float, float]]) -> None:
        with self._lock:
            pending_snap = dict(self._pending_restore)
        self._persist_state_file(saved=saved, pending=pending_snap)

    def _clear_duck_state_file(self) -> None:
        if self._state_path is None:
            return
        try:
            self._state_path.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _format_proc_names(names: list[str]) -> str:
        seen: list[str] = []
        for n in names:
            label = (n or "").strip() or "unknown"
            if label not in seen:
                seen.append(label)
        return ", ".join(seen)

    def _is_still_ducked_volume(self, cur: float, orig: float, target: float) -> bool:
        """Return True if ``cur`` still appears to be at/near the ducked level rather than user-adjusted."""
        if cur >= orig - 0.01:
            return False
        tol = max(0.08, target * 0.6)
        if abs(cur - target) <= tol:
            return True
        if 0.0 <= cur <= max(self.duck_level + 0.05, target + 0.06):
            return True
        return False

    def _recover_stale_state_on_startup(self) -> None:
        self._rescue_own_session()
        procs: dict[str, float] = {}
        prev_level = self.duck_level
        if self._state_path is not None and self._state_path.is_file():
            try:
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                raw_procs = data.get("procs") if isinstance(data, dict) else None
                prev_level = float(data.get("duck_level", self.duck_level)) if isinstance(data, dict) else self.duck_level
                if isinstance(raw_procs, dict):
                    for k, v in raw_procs.items():
                        cf = str(k).strip().casefold()
                        if cf:
                            procs[cf] = max(0.0, min(1.0, float(v)))
            except Exception:
                procs = {}
        with self._lock:
            for cf, (orig, _target, _deadline) in self._pending_restore.items():
                procs[cf] = max(procs.get(cf, 0.0), float(orig))

        if not procs:
            self._clear_duck_state_file()
            return

        thresh = max(0.12, prev_level + 0.05)
        restored = 0
        resolved: set[str] = set()
        try:
            for key, vol in self._iter_sessions():
                cf = key[2].strip().casefold()
                orig = procs.get(cf)
                if orig is None:
                    continue
                try:
                    cur = float(vol.GetMasterVolume())
                    target_vol = max(0.0, min(1.0, float(orig)))
                    if 0.0 <= cur <= thresh and target_vol > cur:
                        vol.SetMasterVolume(target_vol, None)
                        restored += 1
                    resolved.add(cf)
                except Exception:
                    continue
        except Exception as exc:
            logger.warning("[Duck] Startup recovery scan failed: %s", exc)

        now = time.monotonic()
        remaining: dict[str, tuple[float, float, float]] = {}
        for cf, orig in procs.items():
            if cf not in resolved and orig > thresh:
                remaining[cf] = (orig, max(0.0, min(1.0, orig * prev_level)), now + self._pending_ttl_s)

        with self._lock:
            self._pending_restore = remaining
        self._persist_state_file(pending=remaining)

        if restored:
            logger.info("[Duck] Recovered %d stale ducked session(s) from prior run", restored)
        if remaining:
            logger.info(
                "[Duck] Armed deferred startup recovery for %d absent app(s) [%s]",
                len(remaining),
                self._format_proc_names(list(remaining.keys())),
            )

    def _do_duck(self) -> None:
        with self._lock:
            if self._is_ducked:
                return
            self._is_ducked = True
            pending_snap = dict(self._pending_restore)

        saved: dict[tuple[str, int, str, int], tuple[float, float]] = {}
        entries: list[tuple[tuple[str, int, str, int], object, float, float]] = []
        consumed_pending: set[str] = set()
        try:
            stale_mpv_thresh = max(0.10, self.duck_level + 0.03)
            for key, vol in self._iter_sessions():
                try:
                    orig = float(vol.GetMasterVolume())
                    if orig <= 0.0:
                        continue
                    cf = key[2].strip().casefold()
                    pending_entry = pending_snap.get(cf)
                    if pending_entry is not None:
                        p_orig, p_target, _p_deadline = pending_entry
                        if self._is_still_ducked_volume(orig, p_orig, p_target):
                            restore_orig = p_orig
                        else:
                            restore_orig = orig
                        consumed_pending.add(cf)
                    elif cf == "mpv.exe" and orig <= stale_mpv_thresh:
                        restore_orig = 1.0
                    else:
                        restore_orig = orig
                    target = max(0.0, min(1.0, restore_orig * self.duck_level))
                    saved[key] = (restore_orig, target)
                    entries.append((key, vol, orig, target))
                except Exception as exc:
                    logger.debug("AudioDucker failed to inspect %s: %s", key, exc)
        except Exception as exc:
            logger.warning("[Duck] Duck scan failed: %s", exc)

        with self._lock:
            self._saved = saved
            for cf in consumed_pending:
                self._pending_restore.pop(cf, None)
            remaining_pending = dict(self._pending_restore)
        self._persist_state_file(saved=saved, pending=remaining_pending)
        self._rescue_own_session()

        if entries:
            steps = 1 if self._stop.is_set() or self._duck_duration_s <= 0.0 else self._duck_steps
            step_sleep = self._duck_duration_s / max(1, steps - 1) if steps > 1 else 0.0
            for step in range(1, steps + 1):
                t = step / steps
                # Quick ease-out curve for snappy ducking
                ease = 1.0 - (1.0 - t) ** 2
                for key, vol, orig, target in entries:
                    try:
                        val = max(0.0, min(1.0, orig + (target - orig) * ease))
                        vol.SetMasterVolume(val, None)
                    except Exception as exc:
                        logger.debug("AudioDucker failed to duck %s: %s", key, exc)
                if step < steps and step_sleep > 0.0:
                    if self._stop.wait(step_sleep):
                        for key, vol, _orig, target in entries:
                            try:
                                vol.SetMasterVolume(target, None)
                            except Exception:
                                pass
                        break
            proc_summary = self._format_proc_names([k[2] for k in saved])
            logger.info("[Duck] Ducked %d audio session(s) [%s] -> %.0f%%", len(saved), proc_summary, self.duck_level * 100)

    def _do_restore(self) -> None:
        with self._lock:
            saved = dict(self._saved)
            self._saved.clear()
            self._is_ducked = False
            pending_existing = dict(self._pending_restore)

        # Build clean, index-tracked lookup structures so multi-session apps and duplicate SIDs match cleanly
        saved_items: list[tuple[tuple[str, int, str, int], float, float]] = [
            (k, float(v[0]), float(v[1])) for k, v in saved.items()
        ]
        matched_indices: set[int] = set()
        resolved_procs: set[str] = set()
        failed_procs: dict[str, tuple[float, float]] = {}

        # Max saved (orig, target) per process name for fallback / newly spawned sibling sessions
        saved_by_proc_max: dict[str, tuple[float, float]] = {}
        for k, orig, target in saved_items:
            cf = k[2].strip().casefold()
            if cf:
                prev = saved_by_proc_max.get(cf)
                if prev is None or orig > prev[0]:
                    saved_by_proc_max[cf] = (orig, target)

        def _match_saved(key: tuple[str, int, str, int]) -> Optional[tuple[float, float]]:
            sid, pid_int, pname, _idx = key
            cf = pname.strip().casefold()
            # 1. Exact SessionInstanceIdentifier match
            if sid:
                for i, (sk, orig, target) in enumerate(saved_items):
                    if i not in matched_indices and sk[0] and sk[0] == sid:
                        matched_indices.add(i)
                        return orig, target
            # 2. Exact (pid, proc_name) match
            for i, (sk, orig, target) in enumerate(saved_items):
                if i not in matched_indices and sk[1] == pid_int and sk[2].strip().casefold() == cf:
                    matched_indices.add(i)
                    return orig, target
            # 3. Unmatched entry with same process name
            if cf:
                for i, (sk, orig, target) in enumerate(saved_items):
                    if i not in matched_indices and sk[2].strip().casefold() == cf:
                        matched_indices.add(i)
                        return orig, target
                # 4. Sibling/recreated session of a process we ducked this turn
                if cf in saved_by_proc_max:
                    return saved_by_proc_max[cf]
                # 5. Previously deferred unrestored process that reappeared
                p_entry = pending_existing.get(cf)
                if p_entry is not None:
                    return p_entry[0], p_entry[1]
            return None

        targets: list[tuple[tuple[str, int, str, int], object, float, float, float]] = []
        stale_mpv_thresh = max(0.12, self.duck_level + 0.03)
        scan_error: Optional[Exception] = None
        try:
            for key, vol in self._iter_sessions():
                cf = key[2].strip().casefold()
                matched = _match_saved(key)
                if matched is not None:
                    orig, target = matched
                    try:
                        cur = float(vol.GetMasterVolume())
                        if self._is_still_ducked_volume(cur, orig, target):
                            targets.append((key, vol, cur, max(0.0, min(1.0, orig)), target))
                        else:
                            # Already restored or manually adjusted upward by user
                            if cf:
                                resolved_procs.add(cf)
                    except Exception as exc:
                        logger.warning("[Duck] Failed to inspect %s during restore: %s", key[2], exc)
                        if cf:
                            failed_procs[cf] = (orig, target)
                elif cf == "mpv.exe":
                    # Rescue newly-spawned or stale-ducked mpv.exe sessions left <= ~12%
                    try:
                        cur = float(vol.GetMasterVolume())
                        if 0.0 < cur <= stale_mpv_thresh:
                            targets.append((key, vol, cur, 1.0, self.duck_level))
                    except Exception as exc:
                        logger.debug("AudioDucker failed to inspect mpv %s: %s", key, exc)
        except Exception as exc:
            scan_error = exc
            logger.warning("[Duck] Restore scan failed: %s", exc)

        restored_procs: set[str] = set()
        if targets:
            steps = 1 if self._stop.is_set() or self._restore_duration_s <= 0.0 else self._restore_steps
            step_sleep = self._restore_duration_s / max(1, steps - 1) if steps > 1 else 0.0
            for step in range(1, steps + 1):
                t = step / steps
                # Smooth quadratic ease-in ramp (~160ms across 5 steps)
                ease = t * t
                for key, vol, cur, orig, _target in targets:
                    try:
                        val = max(0.0, min(1.0, cur + (orig - cur) * ease))
                        vol.SetMasterVolume(val, None)
                    except Exception as exc:
                        logger.debug("AudioDucker failed to restore %s (step %d): %s", key, step, exc)
                if step < steps and step_sleep > 0.0:
                    if self._stop.wait(step_sleep):
                        for key, vol, _cur, orig, _target in targets:
                            try:
                                vol.SetMasterVolume(orig, None)
                            except Exception:
                                pass
                        break

            # Verify final volume stuck on every target; retry once directly if a COM write failed
            for key, vol, _cur, orig, target in targets:
                cf = key[2].strip().casefold()
                verified = False
                try:
                    final_cur = float(vol.GetMasterVolume())
                    if final_cur >= orig - 0.03:
                        verified = True
                    else:
                        vol.SetMasterVolume(orig, None)
                        final_cur = float(vol.GetMasterVolume())
                        verified = final_cur >= orig - 0.03
                except Exception as exc:
                    logger.warning("[Duck] Final restore verify/retry failed for %s: %s", key[2], exc)
                if verified:
                    if cf:
                        restored_procs.add(cf)
                        resolved_procs.add(cf)
                elif cf:
                    failed_procs[cf] = (orig, target)

            proc_summary = self._format_proc_names([k[2] for k, *_ in targets])
            logger.info("[Duck] Restored %d audio session(s) [%s]", len(targets), proc_summary)

        # Keep any saved process that disappeared during the turn or failed COM restore in _pending_restore
        now = time.monotonic()
        missed_procs: dict[str, tuple[float, float]] = {}
        for cf, (orig, target) in saved_by_proc_max.items():
            if cf in failed_procs:
                missed_procs[cf] = failed_procs[cf]
            elif cf not in resolved_procs:
                missed_procs[cf] = (orig, target)

        with self._lock:
            # Prune resolved/expired pending entries and merge any newly missed ones
            for cf in resolved_procs:
                self._pending_restore.pop(cf, None)
            expired = [cf for cf, (_o, _t, dl) in self._pending_restore.items() if now >= dl]
            for cf in expired:
                self._pending_restore.pop(cf, None)
            for cf, (orig, target) in missed_procs.items():
                self._pending_restore[cf] = (orig, target, now + self._pending_ttl_s)
            pending_snap = dict(self._pending_restore)

        self._persist_state_file(pending=pending_snap)
        self._rescue_own_session()

        if missed_procs:
            reason = f"scan error: {scan_error}" if scan_error is not None else "session absent or failed verify"
            logger.warning(
                "[Duck] Restore deferred for %d app(s) [%s] (%s); watching for reappear",
                len(missed_procs),
                self._format_proc_names(list(missed_procs.keys())),
                reason,
            )

    def _do_pending_restore_sweep(self) -> None:
        """Restore any previously ducked app whose WASAPI session vanished and later reappeared at ~5%."""
        now = time.monotonic()
        with self._lock:
            if self._is_ducked or not self._pending_restore:
                return
            expired = [cf for cf, (_o, _t, dl) in self._pending_restore.items() if now >= dl]
            for cf in expired:
                self._pending_restore.pop(cf, None)
            pending = dict(self._pending_restore)

        if not pending:
            self._persist_state_file(pending={})
            return

        restored_names: list[str] = []
        resolved: set[str] = set()
        try:
            for key, vol in self._iter_sessions():
                cf = key[2].strip().casefold()
                entry = pending.get(cf)
                if entry is None:
                    continue
                orig, target, _dl = entry
                try:
                    cur = float(vol.GetMasterVolume())
                    if self._is_still_ducked_volume(cur, orig, target):
                        vol.SetMasterVolume(max(0.0, min(1.0, orig)), None)
                        after = float(vol.GetMasterVolume())
                        if after >= orig - 0.03:
                            restored_names.append(key[2])
                            resolved.add(cf)
                    else:
                        # User already manually restored / adjusted it
                        resolved.add(cf)
                except Exception as exc:
                    logger.debug("AudioDucker deferred restore inspect failed for %s: %s", key, exc)
        except Exception as exc:
            logger.debug("AudioDucker deferred restore sweep failed: %s", exc)

        if resolved or expired:
            with self._lock:
                for cf in resolved:
                    self._pending_restore.pop(cf, None)
                pending_snap = dict(self._pending_restore)
            self._persist_state_file(pending=pending_snap)

        if restored_names:
            logger.info(
                "[Duck] Deferred-restored %d audio session(s) [%s]",
                len(restored_names),
                self._format_proc_names(restored_names),
            )

    def _duck_newly_spawned_pending(self) -> None:
        """Duck newly-spawned pending processes (e.g. mpv.exe) while a voice turn is still ducked."""
        with self._lock:
            if not self._is_ducked:
                return
            pending_names = {pname for pname, _ in self._pending_unduck}
            known_sids = {k[0] for k in self._saved if k[0]}
            known_procs = {(k[1], k[2].strip().casefold()) for k in self._saved}
        if not pending_names:
            return
        newly_ducked: dict[tuple[str, int, str, int], tuple[float, float]] = {}
        try:
            for key, vol in self._iter_sessions():
                pname_cf = key[2].strip().casefold()
                if pname_cf not in pending_names:
                    continue
                if (key[0] and key[0] in known_sids) or ((key[1], pname_cf) in known_procs):
                    continue
                try:
                    cur = float(vol.GetMasterVolume())
                    if cur <= self.duck_level + 0.03:
                        continue
                    target = max(0.0, min(1.0, cur * self.duck_level))
                    vol.SetMasterVolume(target, None)
                    newly_ducked[key] = (cur, target)
                except Exception as exc:
                    logger.debug("AudioDucker mid-turn duck failed for %s: %s", key, exc)
        except Exception as exc:
            logger.debug("AudioDucker mid-turn scan failed: %s", exc)
        if newly_ducked:
            with self._lock:
                self._saved.update(newly_ducked)
                snapshot = dict(self._saved)
            self._save_duck_state_file(snapshot)
            logger.info(
                "[Duck] Ducked %d mid-turn audio session(s) [%s] -> %.0f%%",
                len(newly_ducked),
                self._format_proc_names([k[2] for k in newly_ducked]),
                self.duck_level * 100,
            )

    def _do_unduck_pending(self) -> None:
        with self._lock:
            pending = list(self._pending_unduck)
            self._pending_unduck.clear()
        if not pending or self.is_ducked:
            return
        thresholds: dict[str, float] = {}
        for pname, mvol in pending:
            thresholds[pname] = max(thresholds.get(pname, 0.0), mvol)
        restored = 0
        try:
            for key, vol in self._iter_sessions():
                thresh = thresholds.get(key[2].casefold())
                if thresh is None:
                    continue
                try:
                    cur = float(vol.GetMasterVolume())
                    if 0.0 < cur <= thresh:
                        vol.SetMasterVolume(1.0, None)
                        restored += 1
                except Exception as exc:
                    logger.debug("AudioDucker unduck_process failed for %s: %s", key, exc)
        except Exception as exc:
            logger.debug("AudioDucker unduck scan failed: %s", exc)
        if restored:
            logger.info("[Duck] Un-ducked %d stale audio session(s) -> 100%%", restored)
