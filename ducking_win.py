"""Windows per-session audio ducking using pycaw on a dedicated COM thread."""
from __future__ import annotations

import logging
import os
import queue
import threading
from typing import Optional

logger = logging.getLogger("gideon.win.ducking")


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
    ) -> None:
        self.duck_level = DUCK_LEVEL if duck_level is None else max(0.0, min(1.0, float(duck_level)))
        ramp_enabled = os.environ.get("GIDEON_DUCK_RAMP", "1").strip().lower() not in {"0", "false", "no", "off"}
        self._duck_steps = max(1, int(duck_steps if duck_steps is not None else (3 if ramp_enabled else 1)))
        self._duck_duration_s = max(0.0, float(duck_duration_s if duck_duration_s is not None else (0.05 if ramp_enabled else 0.0)))
        self._restore_steps = max(1, int(restore_steps if restore_steps is not None else (5 if ramp_enabled else 1)))
        self._restore_duration_s = max(0.0, float(restore_duration_s if restore_duration_s is not None else (0.16 if ramp_enabled else 0.0)))
        self._own_pid = os.getpid()
        self._queue: queue.Queue[Optional[str]] = queue.Queue(maxsize=32)
        self._lock = threading.Lock()
        self._is_ducked = False
        # (session_id, pid, proc_name, idx) -> (original_volume, target_ducked_volume)
        self._saved: dict[tuple[str, int, str, int], tuple[float, float]] = {}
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
            while True:
                cmd = self._queue.get()
                if cmd is None:
                    break
                # Coalesce rapid back-to-back requests to the latest state
                while not self._queue.empty():
                    try:
                        nxt = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        cmd = "restore_and_exit"
                        break
                    cmd = nxt

                if cmd == "duck":
                    self._do_duck()
                elif cmd == "restore":
                    self._do_restore()
                elif cmd == "restore_and_exit":
                    self._do_restore()
                    break
        finally:
            if com_inited:
                try:
                    import comtypes

                    comtypes.CoUninitialize()
                except Exception:
                    pass

    def _iter_sessions(self):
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
            if int(pid) == self._own_pid:
                continue
            try:
                name = proc.name() or ""
            except Exception:
                name = ""
            vol = getattr(session, "SimpleAudioVolume", None)
            if vol is None:
                continue
            sid = str(getattr(session, "SessionInstanceIdentifier", None) or "")
            yield (sid, int(pid), name, idx), vol

    def _do_duck(self) -> None:
        with self._lock:
            if self._is_ducked:
                return
            self._is_ducked = True

        saved: dict[tuple[str, int, str, int], tuple[float, float]] = {}
        entries: list[tuple[tuple[str, int, str, int], object, float, float]] = []
        try:
            for key, vol in self._iter_sessions():
                try:
                    orig = float(vol.GetMasterVolume())
                    if orig <= 0.0:
                        continue
                    target = max(0.0, min(1.0, orig * self.duck_level))
                    saved[key] = (orig, target)
                    entries.append((key, vol, orig, target))
                except Exception as exc:
                    logger.debug("AudioDucker failed to inspect %s: %s", key, exc)
        except Exception as exc:
            logger.debug("AudioDucker duck scan failed: %s", exc)

        with self._lock:
            self._saved = saved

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

        if not saved:
            return
        targets: list[tuple[tuple[str, int, str, int], object, float, float]] = []
        # Map by session instance id when non-empty, else (pid, proc_name)
        by_sid = {k[0]: (k, v) for k, v in saved.items() if k[0]}
        by_proc = {(k[1], k[2]): (k, v) for k, v in saved.items()}
        try:
            for key, vol in self._iter_sessions():
                entry = by_sid.get(key[0]) if key[0] else None
                if entry is None:
                    entry = by_proc.get((key[1], key[2]))
                if entry is None:
                    continue
                _, (orig, target) = entry
                try:
                    cur = float(vol.GetMasterVolume())
                    if abs(cur - target) < 0.03:
                        targets.append((key, vol, cur, max(0.0, min(1.0, orig))))
                except Exception as exc:
                    logger.debug("AudioDucker failed to inspect %s: %s", key, exc)
        except Exception as exc:
            logger.debug("AudioDucker restore scan failed: %s", exc)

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
