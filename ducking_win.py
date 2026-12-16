"""Windows per-session audio ducking using pycaw on a dedicated COM thread."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import queue
import threading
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
    ) -> None:
        self.duck_level = DUCK_LEVEL if duck_level is None else max(0.0, min(1.0, float(duck_level)))
        ramp_enabled = os.environ.get("GIDEON_DUCK_RAMP", "1").strip().lower() not in {"0", "false", "no", "off"}
        self._duck_steps = max(1, int(duck_steps if duck_steps is not None else (3 if ramp_enabled else 1)))
        self._duck_duration_s = max(0.0, float(duck_duration_s if duck_duration_s is not None else (0.05 if ramp_enabled else 0.0)))
        self._restore_steps = max(1, int(restore_steps if restore_steps is not None else (5 if ramp_enabled else 1)))
        self._restore_duration_s = max(0.0, float(restore_duration_s if restore_duration_s is not None else (0.16 if ramp_enabled else 0.0)))
        self._own_pid = os.getpid()
        self._parent_pid = os.getppid()
        self._protected_pids = {p for p in (self._own_pid, self._parent_pid) if p and p > 0}
        self._state_path: Optional[Path] = Path(state_path) if state_path is not None else None
        self._queue: queue.Queue[Optional[str]] = queue.Queue(maxsize=32)
        self._lock = threading.Lock()
        self._is_ducked = False
        # (session_id, pid, proc_name, idx) -> (original_volume, target_ducked_volume)
        self._saved: dict[tuple[str, int, str, int], tuple[float, float]] = {}
        self._pending_unduck: set[tuple[str, float]] = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._worker, name="gideon-audio-duck", daemon=True)
        self._thread.start()

    @property
    def is_ducked(self) -> bool:
        with self._lock:
            return self._is_ducked

    def duck(self) -> None:
        if self._stop.is_set():
            return
        try:
            self._queue.put_nowait("duck")
        except queue.Full:
            pass

    def restore(self) -> None:
        if self._stop.is_set():
            return
        try:
            self._queue.put_nowait("restore")
        except queue.Full:
            pass

    def unduck_process(self, proc_name: str = "mpv.exe", min_vol: float = 0.12) -> None:
        """Ensure ``proc_name`` is not trapped at a stale ducked volume in Windows Mixer."""
        if self._stop.is_set():
            return
        with self._lock:
            self._pending_unduck.add((proc_name.strip().casefold(), float(min_vol)))
        try:
            self._queue.put_nowait("unduck")
        except queue.Full:
            pass

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        try:
            self._queue.put_nowait("restore")
        except queue.Full:
            pass
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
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
                cmd = self._queue.get()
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
                        ctl = se.GetSession(i)
                        if ctl is None:
                            continue
                        ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                        if ctl2 is not None:
                            raw_sessions.append(AudioSession(ctl2))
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
            proc = getattr(session, "Process", None)
            if not proc:
                continue
            pid = getattr(session, "ProcessId", None)
            if pid is None:
                try:
                    pid = proc.pid
                except Exception:
                    continue
            pid_int = int(pid)
            if pid_int in self._protected_pids:
                continue
            try:
                name = proc.name() or ""
            except Exception:
                name = ""
            if name.strip().casefold() in _PROTECTED_PROCESS_NAMES:
                continue
            vol = getattr(session, "SimpleAudioVolume", None)
            if vol is None:
                continue
            sid = str(
                getattr(session, "InstanceIdentifier", None)
                or getattr(session, "SessionInstanceIdentifier", None)
                or ""
            )
            yield (sid, pid_int, name, idx), vol

    def _rescue_own_session(self, min_vol: float = 0.25) -> int:
        rescued = 0
        try:
            for session in self._raw_sessions():
                proc = getattr(session, "Process", None)
                pid = getattr(session, "ProcessId", None)
                if pid is None and proc is not None:
                    try:
                        pid = proc.pid
                    except Exception:
                        continue
                if pid is None or int(pid) != self._own_pid:
                    continue
                vol = getattr(session, "SimpleAudioVolume", None)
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

    def _save_duck_state_file(self, saved: dict[tuple[str, int, str, int], tuple[float, float]]) -> None:
        if self._state_path is None:
            return
        try:
            by_proc: dict[str, float] = {}
            for (_sid, _pid, pname, _idx), (orig, _target) in saved.items():
                cf = pname.strip().casefold()
                if cf:
                    by_proc[cf] = max(by_proc.get(cf, 0.0), float(orig))
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"duck_level": self.duck_level, "procs": by_proc}), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except OSError:
            pass

    def _clear_duck_state_file(self) -> None:
        if self._state_path is None:
            return
        try:
            self._state_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _recover_stale_state_on_startup(self) -> None:
        self._rescue_own_session()
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            procs = data.get("procs") if isinstance(data, dict) else None
            prev_level = float(data.get("duck_level", self.duck_level)) if isinstance(data, dict) else self.duck_level
        except Exception:
            procs = None
            prev_level = self.duck_level
        if isinstance(procs, dict) and procs:
            thresh = max(0.12, prev_level + 0.03)
            restored = 0
            try:
                for key, vol in self._iter_sessions():
                    orig = procs.get(key[2].strip().casefold())
                    if orig is None:
                        continue
                    try:
                        cur = float(vol.GetMasterVolume())
                        target_vol = max(0.0, min(1.0, float(orig)))
                        if 0.0 < cur <= thresh and target_vol > cur:
                            vol.SetMasterVolume(target_vol, None)
                            restored += 1
                    except Exception:
                        continue
            except Exception:
                pass
            if restored:
                logger.info("[Duck] Recovered %d stale ducked session(s) from prior run", restored)
        self._clear_duck_state_file()

    def _do_duck(self) -> None:
        with self._lock:
            if self._is_ducked:
                return
            self._is_ducked = True

        saved: dict[tuple[str, int, str, int], tuple[float, float]] = {}
        entries: list[tuple[tuple[str, int, str, int], object, float, float]] = []
        try:
            stale_mpv_thresh = max(0.10, self.duck_level + 0.03)
            for key, vol in self._iter_sessions():
                try:
                    orig = float(vol.GetMasterVolume())
                    if orig <= 0.0:
                        continue
                    restore_orig = 1.0 if (key[2].casefold() == "mpv.exe" and orig <= stale_mpv_thresh) else orig
                    target = max(0.0, min(1.0, restore_orig * self.duck_level))
                    saved[key] = (restore_orig, target)
                    entries.append((key, vol, orig, target))
                except Exception as exc:
                    logger.debug("AudioDucker failed to inspect %s: %s", key, exc)
        except Exception as exc:
            logger.debug("AudioDucker duck scan failed: %s", exc)

        with self._lock:
            self._saved = saved
        self._save_duck_state_file(saved)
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
            logger.info("[Duck] Ducked %d audio session(s) -> %.0f%%", len(saved), self.duck_level * 100)

    def _do_restore(self) -> None:
        with self._lock:
            saved = dict(self._saved)
            self._saved.clear()
            self._is_ducked = False

        targets: list[tuple[tuple[str, int, str, int], object, float, float]] = []
        # Map by session instance id when non-empty, else queue per (pid, proc_name)
        by_sid = {k[0]: (k, v) for k, v in saved.items() if k[0]}
        by_proc: dict[tuple[int, str], list[tuple[tuple[str, int, str, int], tuple[float, float]]]] = {}
        by_name: dict[str, list[tuple[tuple[str, int, str, int], tuple[float, float]]]] = {}
        for k, v in saved.items():
            by_proc.setdefault((k[1], k[2]), []).append((k, v))
            by_name.setdefault(k[2].strip().casefold(), []).append((k, v))
        stale_mpv_thresh = max(0.12, self.duck_level + 0.03)
        try:
            for key, vol in self._iter_sessions():
                entry = by_sid.pop(key[0], None) if key[0] else None
                if entry is None:
                    proc_list = by_proc.get((key[1], key[2]))
                    if proc_list:
                        entry = proc_list.pop(0)
                if entry is None:
                    name_list = by_name.get(key[2].strip().casefold())
                    if name_list:
                        entry = name_list[0]
                if entry is not None:
                    saved_key, (orig, target) = entry
                    if saved_key[0] and saved_key[0] in by_sid:
                        by_sid.pop(saved_key[0], None)
                    try:
                        cur = float(vol.GetMasterVolume())
                        tol = max(0.05, target * 0.5)
                        if cur < orig and (abs(cur - target) < tol or (cur > 0.0 and cur <= self.duck_level + 0.03)):
                            targets.append((key, vol, cur, max(0.0, min(1.0, orig))))
                    except Exception as exc:
                        logger.debug("AudioDucker failed to inspect %s: %s", key, exc)
                elif key[2].casefold() == "mpv.exe":
                    # Rescue newly-spawned or stale-ducked mpv.exe sessions left <= ~12%
                    try:
                        cur = float(vol.GetMasterVolume())
                        if 0.0 < cur <= stale_mpv_thresh:
                            targets.append((key, vol, cur, 1.0))
                    except Exception as exc:
                        logger.debug("AudioDucker failed to inspect mpv %s: %s", key, exc)
        except Exception as exc:
            logger.debug("AudioDucker restore scan failed: %s", exc)

        self._clear_duck_state_file()
        self._rescue_own_session()

        if not targets:
            return

        steps = 1 if self._stop.is_set() or self._restore_duration_s <= 0.0 else self._restore_steps
        step_sleep = self._restore_duration_s / max(1, steps - 1) if steps > 1 else 0.0
        for step in range(1, steps + 1):
            t = step / steps
            # Smooth quadratic ease-in ramp (~160ms across 5 steps)
            ease = t * t
            for key, vol, cur, orig in targets:
                try:
                    val = max(0.0, min(1.0, cur + (orig - cur) * ease))
                    vol.SetMasterVolume(val, None)
                except Exception as exc:
                    logger.debug("AudioDucker failed to restore %s: %s", key, exc)
            if step < steps and step_sleep > 0.0:
                if self._stop.wait(step_sleep):
                    for key, vol, _cur, orig in targets:
                        try:
                            vol.SetMasterVolume(orig, None)
                        except Exception:
                            pass
                    break
        logger.info("[Duck] Restored %d audio session(s)", len(targets))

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
            logger.info("[Duck] Ducked %d mid-turn audio session(s) -> %.0f%%", len(newly_ducked), self.duck_level * 100)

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
