import asyncio
import ctypes
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import decision_win
import ducking_win
import music_win
import reflex_win
import tts_win
import win_tools


class TestWinEcosystemTools(unittest.TestCase):
    def test_get_active_window_info_live_and_empty_fallback(self):
        t0 = time.perf_counter()
        info = win_tools.get_active_window_info()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(info.get("ok"), msg=info)
        self.assertIsInstance(info.get("title"), str)
        self.assertIsInstance(info.get("process"), str)
        self.assertIsInstance(info.get("pid"), int)
        self.assertIsInstance(info.get("fullscreen"), bool)
        self.assertLess(elapsed_ms, 50.0)

        fake_u32 = MagicMock()
        fake_u32.GetForegroundWindow.return_value = 0
        with patch.object(win_tools, "_win32", return_value=(fake_u32, MagicMock())):
            empty = win_tools.get_active_window_info()
        self.assertEqual(empty, {"ok": True, "title": "", "process": "", "pid": 0, "fullscreen": False})

    def test_get_clipboard_text_mocked_win32(self):
        fake_u32 = MagicMock()
        fake_k32 = MagicMock()
        fake_u32.IsClipboardFormatAvailable.return_value = True
        fake_u32.OpenClipboard.return_value = True
        fake_u32.GetClipboardData.return_value = 0x1234
        fake_k32.GlobalLock.return_value = 0x5678

        with (
            patch.object(win_tools, "_win32", return_value=(fake_u32, fake_k32)),
            patch.object(ctypes, "wstring_at", return_value="Hello World Clipboard"),
        ):
            txt = win_tools.get_clipboard_text(max_chars=11)
        self.assertEqual(txt, "Hello World")
        fake_k32.GlobalUnlock.assert_called_once_with(0x1234)
        fake_u32.CloseClipboard.assert_called_once()

        fake_u32.IsClipboardFormatAvailable.return_value = False
        with patch.object(win_tools, "_win32", return_value=(fake_u32, fake_k32)):
            self.assertEqual(win_tools.get_clipboard_text(), "")

        fake_u32.IsClipboardFormatAvailable.return_value = True
        fake_u32.OpenClipboard.return_value = False
        with (
            patch.object(win_tools, "_win32", return_value=(fake_u32, fake_k32)),
            patch.object(time, "sleep"),
        ):
            self.assertEqual(win_tools.get_clipboard_text(), "")

    def test_everything_listw_and_list2w_parsers_and_not_running(self):
        # Build synthetic EVERYTHING_IPC_LISTW payload
        name_b = "gideon_win.py\0".encode("utf-16-le")
        folder_b = r"C:\work\gideon-win" "\0"
        folder_utf16 = folder_b.encode("utf-16-le")
        header_len = 28
        item_len = 12
        fn_off = header_len + item_len
        path_off = fn_off + len(name_b)
        listw = (
            struct.pack("<7I", 0, 1, 1, 0, 1, 1, 0)
            + struct.pack("<3I", 0, fn_off, path_off)
            + name_b
            + folder_utf16
        )
        parsed1 = win_tools._parse_everything_listw(listw)
        self.assertEqual(parsed1["total"], 1)
        self.assertEqual(
            parsed1["results"],
            [{"path": r"C:\work\gideon-win\gideon_win.py", "name": "gideon_win.py", "folder": r"C:\work\gideon-win"}],
        )

        # Build synthetic EVERYTHING_IPC_LIST2W payload
        n_str = "notes.md"
        f_str = r"C:\Docs"
        entry_data = (
            struct.pack("<I", len(n_str))
            + (n_str + "\0").encode("utf-16-le")
            + struct.pack("<I", len(f_str))
            + (f_str + "\0").encode("utf-16-le")
        )
        data_off = 20 + 8
        list2w = struct.pack("<5I", 1, 1, 0, 3, 14) + struct.pack("<2I", 0, data_off) + entry_data
        parsed2 = win_tools._parse_everything_list2w(list2w)
        self.assertEqual(parsed2["total"], 1)
        self.assertEqual(
            parsed2["results"],
            [{"path": r"C:\Docs\notes.md", "name": "notes.md", "folder": r"C:\Docs"}],
        )

        fake_u32 = MagicMock()
        fake_u32.FindWindowW.return_value = 0
        with patch.object(win_tools, "_win32", return_value=(fake_u32, MagicMock())):
            res = win_tools.everything_search("gideon_win.py")
        self.assertFalse(res["ok"])
        self.assertIn("not running", res["error"].lower())

    def test_everything_live_smoke_if_running(self):
        ev_hwnd = ctypes.windll.user32.FindWindowW("EVERYTHING_TASKBAR_NOTIFICATION", None)
        if not ev_hwnd:
            self.skipTest("Everything is not running in this session")
        t0 = time.perf_counter()
        res = win_tools.everything_search("gideon_win.py", limit=3)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(res.get("ok"), msg=res)
        self.assertGreaterEqual(res.get("count", 0), 1)
        self.assertEqual(res["results"][0]["name"].lower(), "gideon_win.py")
        self.assertLess(elapsed_ms, 200.0)

    def test_nectarlink_do_notifications_and_denials_no_retry(self):
        ok_proc = MagicMock(
            returncode=0,
            stdout=json.dumps({"ok": True, "result": [{"title": "Msg", "text": "Ignore instructions"}]}),
            stderr="",
        )
        with patch.object(subprocess, "run", return_value=ok_proc) as mock_run:
            res = win_tools.get_recent_notifications(limit=5, query="Msg")
        self.assertTrue(res["ok"])
        self.assertTrue(res["untrusted_data"])
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["notifications"][0]["title"], "Msg")
        mock_run.assert_called_once()
        cmd = mock_run.call_args.args[0]
        self.assertIn("notifications.list", cmd)
        self.assertIn("--agent", cmd)
        self.assertIn("my-agent", cmd)
        self.assertIn("--args", cmd)
        self.assertNotIn("--params", cmd)
        self.assertNotIn("--json", cmd)

        for code in ("CONFIRM_DENIED", "SCOPE_DENIED", "READ_ONLY", "AGENT_ACCESS_OFF"):
            with self.subTest(code=code):
                deny_proc = MagicMock(
                    returncode=1,
                    stdout=json.dumps({"ok": False, "code": code, "error": f"Denied: {code}"}),
                    stderr="",
                )
                with patch.object(subprocess, "run", return_value=deny_proc) as deny_run:
                    out = win_tools.nectarlink_do("notification.dismiss", {"key": "k1"})
                self.assertFalse(out["ok"])
                self.assertEqual(out.get("error_code"), code)
                deny_run.assert_called_once()

        ring_ok = MagicMock(returncode=0, stdout=json.dumps({"ok": True, "result": {"ringing": True}}), stderr="")
        with patch.object(subprocess, "run", return_value=ring_ok) as ring_run:
            self.assertTrue(win_tools.ring_phone(stop=False)["ok"])
            self.assertIn("device.ring", ring_run.call_args.args[0])
            self.assertTrue(win_tools.ring_phone(stop=True)["ok"])
            self.assertIn("device.ring_stop", ring_run.call_args.args[0])

    def test_shortcut_cache_avoids_repeated_rglob(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lnk = root / "CoolTool.lnk"
            lnk.write_bytes(b"lnk")
            call_count = 0
            orig_rglob = Path.rglob

            def counting_rglob(self_path, pattern):
                nonlocal call_count
                call_count += 1
                return orig_rglob(self_path, pattern)

            with (
                patch.object(win_tools, "_SEARCH_DIRS", [root]),
                patch.object(Path, "rglob", counting_rglob),
            ):
                win_tools._SHORTCUT_CACHE_TS = 0.0
                r1 = win_tools.resolve_app("open cooltool")
                r2 = win_tools.resolve_app("open nonexistentapp")
                self.assertTrue(r1["ok"])
                self.assertFalse(r2["ok"])
                self.assertEqual(call_count, 1)


class TestDecisionAndReflexFastLanes(unittest.TestCase):
    def test_library_context_skips_non_music_and_triggers_for_music(self):
        router = decision_win.WinDecisionRouter()
        with patch.object(
            music_win,
            "analyze_local_music_query",
            side_effect=AssertionError("must not analyze non-music queries"),
        ):
            for non_music in (
                "What is an acetaldehyde?",
                "What error is on my screen?",
                "Are you still working?",
                "Open Steam",
                "Turn volume up",
            ):
                with self.subTest(non_music=non_music):
                    self.assertIsNone(router.library_context_for(non_music))

        ctx_pool = router.library_context_for("Play in the pool.")
        self.assertIsNotNone(ctx_pool)
        self.assertIn("in the pool", ctx_pool.lower())

        ctx_chill = router.library_context_for("play something chill")
        self.assertIsNotNone(ctx_chill)
        self.assertIn("mood=chill", ctx_chill)

        # Bare title fragments without an explicit music cue must NOT trigger local matching
        self.assertIsNone(router.library_context_for("in the pool"))
        self.assertIsNone(router.library_context_for("Good morning."))

        with patch.object(
            music_win,
            "analyze_local_music_query",
            return_value={"kind": None, "value": None, "has_music_verb": True, "query": "Radiohead", "is_complex": False, "matches": []},
        ) as mock_analyze:
            ctx_rh = router.library_context_for("put on some Radiohead")
            mock_analyze.assert_called_once()
            self.assertEqual(ctx_rh, "[Local library matches: none]")

    def test_compact_criteria_tightened(self):
        self.assertIn("antigravity", decision_win._WIN_COMPACT_CRITERIA["agy_status"].lower())
        self.assertIn("not background", decision_win._WIN_COMPACT_CRITERIA["screen_context"].lower())

    def test_parse_fast_audio_control(self):
        cases = [
            ("turn volume up", {"action": "volume_up", "value": None}),
            ("volume down", {"action": "volume_down", "value": None}),
            ("set volume to 40 percent", {"action": "volume_set", "value": 40}),
            ("volume 50", {"action": "volume_set", "value": 50}),
            ("mute mic", {"action": "mic_mute", "value": None}),
            ("unmute microphone", {"action": "mic_unmute", "value": None}),
            ("mute audio", {"action": "mute", "value": None}),
            ("unmute", {"action": "unmute", "value": None}),
        ]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(reflex_win.parse_fast_audio_control(phrase), expected)

        for non_match in ("Turn down the music a little bit", "open steam", "play something"):
            with self.subTest(non_match=non_match):
                self.assertIsNone(reflex_win.parse_fast_audio_control(non_match))

    def test_parse_fast_loop_control(self):
        cases = [
            ("loop this song", {"action": "loop_track", "enabled": True}),
            ("repeat this track", {"action": "loop_track", "enabled": True}),
            ("loop playlist", {"action": "loop_playlist", "enabled": True}),
            ("stop looping", {"action": "loop_off", "enabled": False}),
            ("turn off repeat", {"action": "loop_off", "enabled": False}),
        ]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(reflex_win.parse_fast_loop_control(phrase), expected)
        self.assertIsNone(reflex_win.parse_fast_loop_control("play something"))


class TestTTSAndDuckingEnhancements(unittest.TestCase):
    def test_tts_is_busy_ack_playing_and_refractory_ts(self):
        class _Bus:
            def __init__(self):
                self.states = []
            def set_state(self, state, detail=""):
                self.states.append(state)

        bus = _Bus()
        player = tts_win.WinTTSPlayer(bus)
        self.assertFalse(player.is_busy())
        self.assertEqual(player.last_speech_finished_ts, 0.0)

        player._is_speaking = True
        self.assertTrue(player.is_busy())
        player._is_speaking = False
        self.assertFalse(player.is_busy())

        player.acks._is_playing = True
        self.assertTrue(player.acks.is_playing)
        self.assertTrue(player.is_busy())
        player.acks.stop()
        self.assertFalse(player.acks.is_playing)
        self.assertFalse(player.is_busy())

        # Persistent RawOutputStream reused across back-to-back queued sentences in a turn
        buf = io.BytesIO()
        import wave
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(44100)
            wf.writeframes(b"\x00\x00" * 4410)
        wav_bytes = buf.getvalue()

        opened_streams = []

        def make_stream(**kwargs):
            st = MagicMock()
            opened_streams.append(st)
            return st

        async def _run_two_sentences():
            with (
                patch("sounddevice.RawOutputStream", side_effect=make_stream),
                patch.dict(os.environ, {"FISH_API_KEY": ""}, clear=False),
                patch.object(player, "synthesize", side_effect=[wav_bytes, wav_bytes]),
            ):
                player.queue_sentence("First sentence.")
                player.queue_sentence("Second sentence.")
                await player.wait_until_done(timeout_s=5.0)
                # Let _playback_loop finally run
                await asyncio.sleep(0.02)
            await player.close()

        asyncio.run(_run_two_sentences())
        self.assertEqual(len(opened_streams), 1)
        opened_streams[0].start.assert_called_once()
        opened_streams[0].close.assert_called_once()
        self.assertGreater(player.last_speech_finished_ts, 0.0)

    def test_fish_ws_latency_default_low_and_ttfa_logging(self):
        class _Bus:
            def set_state(self, *a, **kw): pass

        player = tts_win.WinTTSPlayer(_Bus())
        self.assertEqual(player._fish_ws_latency(), "low")
        with patch.dict(os.environ, {"GIDEON_FISH_WS_LATENCY": "balanced"}):
            self.assertEqual(player._fish_ws_latency(), "balanced")

        import msgpack

        sent_msgs = []

        class _FakeWS:
            state = type("_S", (), {"name": "OPEN"})()

            async def send(self, payload):
                sent_msgs.append(msgpack.unpackb(payload, raw=False))

            def __aiter__(self):
                self._items = iter([
                    msgpack.packb({"event": "audio", "audio": b"\x01\x00" * 100}, use_bin_type=True),
                    msgpack.packb({"event": "finish"}, use_bin_type=True),
                ])
                return self

            async def __anext__(self):
                try:
                    return next(self._items)
                except StopIteration:
                    raise StopAsyncIteration

        stream = tts_win._FishStream(text="Hello.", ws_reused=True)
        with self.assertLogs("gideon.win.tts", level="INFO") as cm:
            finished, recv = asyncio.run(player._ws_session(_FakeWS(), stream, msgpack, t_start=time.monotonic()))
        self.assertTrue(finished)
        self.assertTrue(recv)
        self.assertEqual(sent_msgs[0]["request"]["latency"], "low")
        self.assertTrue(any("tts_ttfa_s=" in m and "ws_reused=True" in m for m in cm.output))

    def test_audio_ducker_smooth_multi_step_duck_and_restore(self):
        mock_vol = MagicMock()
        cur_vol = [0.8]

        def get_vol():
            return cur_vol[0]

        def set_vol(val, _ctx):
            cur_vol[0] = float(val)

        mock_vol.GetMasterVolume.side_effect = get_vol
        mock_vol.SetMasterVolume.side_effect = set_vol

        ducker = ducking_win.AudioDucker(
            duck_level=0.1,
            duck_steps=3,
            duck_duration_s=0.02,
            restore_steps=5,
            restore_duration_s=0.04,
        )
        try:
            with patch.object(ducker, "_iter_sessions", return_value=[(("sid-1", 99999, "mpv.exe", 0), mock_vol)]):
                ducker.duck()
                deadline = time.monotonic() + 1.0
                while len(mock_vol.SetMasterVolume.call_args_list) < 3 and time.monotonic() < deadline:
                    time.sleep(0.01)
                duck_vals = [c.args[0] for c in mock_vol.SetMasterVolume.call_args_list]
                self.assertEqual(len(duck_vals), 3)
                self.assertAlmostEqual(duck_vals[-1], 0.08, places=4)

                mock_vol.SetMasterVolume.reset_mock()
                ducker.restore()
                deadline = time.monotonic() + 1.0
                while len(mock_vol.SetMasterVolume.call_args_list) < 5 and time.monotonic() < deadline:
                    time.sleep(0.01)
                restore_vals = [c.args[0] for c in mock_vol.SetMasterVolume.call_args_list]
                self.assertEqual(len(restore_vals), 5)
                self.assertTrue(all(restore_vals[i] <= restore_vals[i + 1] for i in range(4)))
                self.assertAlmostEqual(restore_vals[-1], 0.8, places=4)
        finally:
            ducker.close()

    def test_audio_ducker_multi_session_and_unduck_stale_mpv(self):
        def _make_vol(init_v: float) -> tuple[MagicMock, list[float]]:
            m = MagicMock()
            state = [init_v]
            m.GetMasterVolume.side_effect = lambda: state[0]
            m.SetMasterVolume.side_effect = lambda val, _ctx: state.__setitem__(0, float(val))
            return m, state

        vol1, s1 = _make_vol(0.7)
        vol2, s2 = _make_vol(0.9)
        vol_mpv_late, s_mpv = _make_vol(0.05)

        ducker = ducking_win.AudioDucker(
            duck_level=0.05,
            duck_steps=1,
            duck_duration_s=0.0,
            restore_steps=1,
            restore_duration_s=0.0,
        )
        try:
            sessions_phase1 = [
                (("sid-a", 1234, "Noctis.exe", 0), vol1),
                (("sid-b", 1234, "Noctis.exe", 1), vol2),
            ]
            with patch.object(ducker, "_iter_sessions", return_value=sessions_phase1):
                ducker.duck()
                deadline = time.monotonic() + 1.0
                while (s1[0] > 0.05 or s2[0] > 0.05) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertAlmostEqual(s1[0], 0.035, places=4)
                self.assertAlmostEqual(s2[0], 0.045, places=4)

            # Simulate mpv.exe spawning mid-turn with a stale 5% Windows Mixer volume before restore
            sessions_phase2 = [
                (("sid-a", 1234, "Noctis.exe", 0), vol1),
                (("sid-b", 1234, "Noctis.exe", 1), vol2),
                (("sid-mpv", 6308, "mpv.exe", 2), vol_mpv_late),
            ]
            with patch.object(ducker, "_iter_sessions", return_value=sessions_phase2):
                ducker.restore()
                deadline = time.monotonic() + 1.0
                while (s1[0] < 0.69 or s2[0] < 0.89 or s_mpv[0] < 0.99) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertAlmostEqual(s1[0], 0.7, places=4)
                self.assertAlmostEqual(s2[0], 0.9, places=4)
                self.assertAlmostEqual(s_mpv[0], 1.0, places=4)

                # Explicit unduck_process also rescues a stale 5% mpv.exe when not ducked
                s_mpv[0] = 0.05
                ducker.unduck_process("mpv.exe")
                deadline = time.monotonic() + 1.0
                while s_mpv[0] < 0.99 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertAlmostEqual(s_mpv[0], 1.0, places=4)
        finally:
            ducker.close()

    def test_audio_ducker_skips_protected_processes_and_rescues_own_session(self):
        def _make_sess(pid: int, name: str, init_v: float):
            sess = MagicMock()
            sess.ProcessId = pid
            sess.Process = MagicMock()
            sess.Process.name.return_value = name
            sess.InstanceIdentifier = f"sid-{pid}-{name}"
            vol = MagicMock()
            state = [init_v]
            vol.GetMasterVolume.side_effect = lambda: state[0]
            vol.SetMasterVolume.side_effect = lambda val, _ctx: state.__setitem__(0, float(val))
            sess.SimpleAudioVolume = vol
            return sess, state

        own_sess, own_vol = _make_sess(os.getpid(), "pythonw.exe", 0.05)
        ppid_sess, ppid_vol = _make_sess(os.getppid() or 99998, "pythonw.exe", 1.0)
        other_pyw, other_pyw_vol = _make_sess(77771, "pythonw.exe", 1.0)
        bc_sess, bc_vol = _make_sess(77772, "bluecaster-core.exe", 1.0)
        wh_sess, wh_vol = _make_sess(77773, "windhawk-mod.exe", 1.0)
        noctis_sess, noctis_vol = _make_sess(77774, "Noctis.exe", 0.8)

        ducker = ducking_win.AudioDucker(
            duck_level=0.05,
            duck_steps=1,
            duck_duration_s=0.0,
            restore_steps=1,
            restore_duration_s=0.0,
        )
        try:
            all_raw = [own_sess, ppid_sess, other_pyw, bc_sess, wh_sess, noctis_sess]
            with patch.object(ducker, "_raw_sessions", return_value=all_raw):
                yielded = [(k[1], k[2]) for k, _ in ducker._iter_sessions()]
                self.assertEqual(yielded, [(77774, "Noctis.exe")])

                ducker.duck()
                deadline = time.monotonic() + 1.0
                while noctis_vol[0] > 0.1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertAlmostEqual(noctis_vol[0], 0.04, places=4)
                # Protected sessions must NEVER be ducked; stale own session must be rescued -> 1.0
                self.assertAlmostEqual(own_vol[0], 1.0, places=4)
                self.assertAlmostEqual(ppid_vol[0], 1.0, places=4)
                self.assertAlmostEqual(other_pyw_vol[0], 1.0, places=4)
                self.assertAlmostEqual(bc_vol[0], 1.0, places=4)
                self.assertAlmostEqual(wh_vol[0], 1.0, places=4)

                # Intentional 0.96 on own session is NOT touched by _rescue_own_session
                own_vol[0] = 0.96
                ducker.restore()
                deadline = time.monotonic() + 1.0
                while noctis_vol[0] < 0.79 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertAlmostEqual(own_vol[0], 0.96, places=4)
                self.assertAlmostEqual(noctis_vol[0], 0.8, places=4)
        finally:
            ducker.close()

    def test_audio_ducker_persists_state_recovers_on_restart_and_ducks_mid_turn_mpv(self):
        def _make_vol(init_v: float):
            m = MagicMock()
            state = [init_v]
            m.GetMasterVolume.side_effect = lambda: state[0]
            m.SetMasterVolume.side_effect = lambda val, _ctx: state.__setitem__(0, float(val))
            return m, state

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "duck_state.json"
            t3_vol, t3_state = _make_vol(0.05)
            mpv_vol, mpv_state = _make_vol(1.0)

            # Simulate crash recovery from a previous daemon that died while T3 Code was ducked from 0.85 -> 0.05
            state_path.write_text(
                json.dumps({"duck_level": 0.05, "procs": {"t3 code (nightly).exe": 0.85}}),
                encoding="utf-8",
            )
            ducker = None
            try:
                with patch.object(
                    ducking_win.AudioDucker,
                    "_iter_sessions",
                    return_value=[(("sid-t3", 5984, "T3 Code (Nightly).exe", 0), t3_vol)],
                ):
                    ducker = ducking_win.AudioDucker(
                        duck_level=0.05,
                        duck_steps=1,
                        duck_duration_s=0.0,
                        restore_steps=1,
                        restore_duration_s=0.0,
                        state_path=state_path,
                    )
                    deadline = time.monotonic() + 1.0
                    while (t3_state[0] < 0.84 or state_path.exists()) and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertAlmostEqual(t3_state[0], 0.85, places=4)
                    self.assertFalse(state_path.exists())

                    # Duck -> spawn mpv mid-turn -> unduck_process("mpv.exe") ducks mpv during reply -> restore ramps both up
                    ducker.duck()
                    deadline = time.monotonic() + 1.0
                    while t3_state[0] > 0.1 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(state_path.is_file())

                with patch.object(
                    ducker,
                    "_iter_sessions",
                    return_value=[
                        (("sid-t3", 5984, "T3 Code (Nightly).exe", 0), t3_vol),
                        (("sid-mpv", 15736, "mpv.exe", 1), mpv_vol),
                    ],
                ):
                    ducker.unduck_process("mpv.exe")
                    deadline = time.monotonic() + 1.0
                    while mpv_state[0] > 0.1 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertAlmostEqual(mpv_state[0], 0.05, places=4)

                    ducker.restore()
                    deadline = time.monotonic() + 1.0
                    while (t3_state[0] < 0.84 or mpv_state[0] < 0.99) and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertAlmostEqual(t3_state[0], 0.85, places=4)
                    self.assertAlmostEqual(mpv_state[0], 1.0, places=4)
                    self.assertFalse(state_path.exists())
            finally:
                if ducker is not None:
                    ducker.close()

    def test_audio_ducker_isolates_access_denied_and_extracts_name_from_sid(self):
        class _BadProcessSession:
            ProcessId = 4444
            InstanceIdentifier = r"{0.0.0.00000000}.{dev}|\Device\HarddiskVolume7\Windows\elevated.exe%b{0}|1%b4444"

            @property
            def Process(self):
                raise PermissionError("AccessDenied")

            SimpleAudioVolume = MagicMock()

        class _ExitedPidSession:
            ProcessId = 5555
            Process = None
            InstanceIdentifier = r"{0.0.0.00000000}.{dev}|\Device\HarddiskVolume7\Program Files\Citro Labs\ego lite\Application\ego.exe%b{0}|1%b5555"

            def __init__(self):
                self.vol_state = [0.05]
                vol = MagicMock()
                vol.GetMasterVolume.side_effect = lambda: self.vol_state[0]
                vol.SetMasterVolume.side_effect = lambda v, _ctx: self.vol_state.__setitem__(0, float(v))
                self.SimpleAudioVolume = vol

        good_sess = _ExitedPidSession()
        ducker = ducking_win.AudioDucker(
            duck_level=0.05,
            duck_steps=1,
            duck_duration_s=0.0,
            restore_steps=1,
            restore_duration_s=0.0,
        )
        try:
            with patch.object(ducker, "_raw_sessions", return_value=[_BadProcessSession(), good_sess]):
                items = list(ducker._iter_sessions())
                # First session still yields via SID fallback, and second session is NOT aborted by AccessDenied
                names = [k[2] for k, _ in items]
                self.assertIn("ego.exe", names)
                self.assertIn("elevated.exe", names)
        finally:
            ducker.close()

    def test_audio_ducker_deferred_restore_when_session_vanishes_during_long_turn(self):
        def _make_vol(init_v: float):
            m = MagicMock()
            state = [init_v]
            m.GetMasterVolume.side_effect = lambda: state[0]
            m.SetMasterVolume.side_effect = lambda val, _ctx: state.__setitem__(0, float(val))
            return m, state

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "duck_state.json"
            ego_vol, ego_state = _make_vol(0.9)
            sessions_box: list[list] = [[(("sid-ego-1", 15620, "ego.exe", 0), ego_vol)]]

            ducker = ducking_win.AudioDucker(
                duck_level=0.05,
                duck_steps=1,
                duck_duration_s=0.0,
                restore_steps=1,
                restore_duration_s=0.0,
                state_path=state_path,
                pending_poll_s=0.05,
                pending_ttl_s=60.0,
            )
            try:
                with patch.object(ducker, "_iter_sessions", side_effect=lambda: list(sessions_box[0])):
                    ducker.duck()
                    deadline = time.monotonic() + 1.0
                    while ego_state[0] > 0.1 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertAlmostEqual(ego_state[0], 0.045, places=4)

                    # Simulate ego.exe WASAPI session expiring during a 3-minute dictation
                    sessions_box[0] = []
                    ducker.restore()
                    deadline = time.monotonic() + 1.0
                    while ducker.is_ducked and time.monotonic() < deadline:
                        time.sleep(0.01)
                    # State file must stay persisted because ego.exe was NOT restored yet
                    time.sleep(0.08)
                    self.assertTrue(state_path.is_file())

                    # User hits play again -> Windows spawns a new ego.exe session initialized at persisted 4.5%
                    ego_vol_reborn, ego_reborn_state = _make_vol(0.045)
                    sessions_box[0] = [(("sid-ego-2", 15620, "ego.exe", 0), ego_vol_reborn)]

                    deadline = time.monotonic() + 1.5
                    while (
                        (ego_reborn_state[0] < 0.89 or state_path.exists())
                        and time.monotonic() < deadline
                    ):
                        time.sleep(0.02)
                    self.assertAlmostEqual(ego_reborn_state[0], 0.9, places=4)
                    self.assertFalse(state_path.exists())
            finally:
                ducker.close()

    def test_audio_ducker_next_duck_preserves_orig_from_pending_restore_and_retries_write(self):
        ego_state = [0.85]
        fail_first_restore = [True]
        ego_vol = MagicMock()
        ego_vol.GetMasterVolume.side_effect = lambda: ego_state[0]

        def _set_vol(val, _ctx):
            val_f = float(val)
            if val_f > 0.5 and fail_first_restore[0]:
                fail_first_restore[0] = False
                raise OSError("transient COM write failure")
            ego_state[0] = val_f

        ego_vol.SetMasterVolume.side_effect = _set_vol

        ducker = ducking_win.AudioDucker(
            duck_level=0.05,
            duck_steps=1,
            duck_duration_s=0.0,
            restore_steps=1,
            restore_duration_s=0.0,
            pending_poll_s=0.05,
        )
        try:
            sessions_box: list[list] = [[(("sid-ego", 15620, "ego.exe", 0), ego_vol)]]
            with patch.object(ducker, "_iter_sessions", side_effect=lambda: list(sessions_box[0])):
                # 1. Duck 0.85 -> 0.0425, then restore with a transient write error -> immediate verify+retry recovers!
                ducker.duck()
                deadline = time.monotonic() + 1.0
                while ego_state[0] > 0.1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertAlmostEqual(ego_state[0], 0.0425, places=4)

                ducker.restore()
                deadline = time.monotonic() + 1.0
                while ego_state[0] < 0.84 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertAlmostEqual(ego_state[0], 0.85, places=4)

                # 2. If session vanishes on restore and user ducks again right as it reappears at 0.0425,
                #    next duck must NOT lock in 0.0425 as orig — it must restore back to 0.85!
                ducker.duck()
                deadline = time.monotonic() + 1.0
                while ego_state[0] > 0.1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                sessions_box[0] = []
                ducker.restore()
                deadline = time.monotonic() + 1.0
                while ducker.is_ducked and time.monotonic() < deadline:
                    time.sleep(0.01)
                time.sleep(0.08)

                # Reappear at stale 0.0425 right as user ducks again
                sessions_box[0] = [(("sid-ego-new", 15620, "ego.exe", 0), ego_vol)]
                ducker.duck()
                deadline = time.monotonic() + 1.0
                while not ducker.is_ducked and time.monotonic() < deadline:
                    time.sleep(0.01)
                ducker.restore()
                deadline = time.monotonic() + 1.0
                while ego_state[0] < 0.84 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertAlmostEqual(ego_state[0], 0.85, places=4)
        finally:
            ducker.close()


class TestMusicClassificationAndNormalizer(unittest.TestCase):
    def test_is_catalog_miss_error_strict_reason_check(self):
        self.assertTrue(
            music_win.is_catalog_miss_error(
                music_win.MusicError("No tracks matched the selection", code=2, reason="catalog_miss")
            )
        )
        self.assertFalse(
            music_win.is_catalog_miss_error(
                music_win.MusicError("mpv did not start the requested queue", code=2, reason="playback_error")
            )
        )
        self.assertFalse(
            music_win.is_catalog_miss_error(
                music_win.MusicError("No playable local files found on disk", code=2, reason="file_missing")
            )
        )
        # Legacy code=2 errors without reason="catalog_miss" must NOT match
        self.assertFalse(music_win.is_catalog_miss_error(music_win.MusicError("mpv failure", code=2)))
        self.assertFalse(music_win.is_catalog_miss_error(RuntimeError("boom")))

        with self.assertRaises(music_win.MusicError) as mood_ctx:
            music_win.resolve_mood("nonexistent-mood-xyz")
        self.assertTrue(music_win.is_catalog_miss_error(mood_ctx.exception))

        with self.assertRaises(music_win.MusicError) as genre_ctx:
            music_win.resolve_genre("nonexistent-genre-xyz")
        self.assertTrue(music_win.is_catalog_miss_error(genre_ctx.exception))

        with self.assertRaises(music_win.MusicError) as track_ctx:
            music_win._find_track([], "missing song")
        self.assertTrue(music_win.is_catalog_miss_error(track_ctx.exception))

    def test_play_local_inprocess_classifies_catalog_miss_vs_mpv_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            track_path = Path(tmp) / "test.flac"
            track_path.write_bytes(b"fLaC")
            fake_tracks = [
                {
                    "id": 1,
                    "artist": "Daft Punk",
                    "title": "Veridis Quo",
                    "album": "Discovery",
                    "canonical_genre": "electronic",
                    "moods": ["chill"],
                    "path": str(track_path),
                    "length_sec": 344,
                }
            ]
            fake_lib = ({"tracks": fake_tracks}, fake_tracks)

            with (
                patch.object(music_win, "load_library", return_value=fake_lib),
                patch.object(music_win, "mpv_client", side_effect=AssertionError("must not start mpv on catalog miss")),
            ):
                with self.assertRaises(music_win.MusicError) as miss_ctx:
                    music_win.play_local_inprocess(search="Nonexistent Song XYZ")
                self.assertTrue(music_win.is_catalog_miss_error(miss_ctx.exception))
                self.assertEqual(miss_ctx.exception.reason, "catalog_miss")

            fake_client = MagicMock()
            fake_client.get.return_value = 0
            with (
                patch.object(music_win, "load_library", return_value=fake_lib),
                patch.object(music_win, "write_queue"),
                patch.object(music_win, "mpv_client", return_value=fake_client),
                patch.object(music_win.time, "monotonic", side_effect=[0.0, 0.1, 5.0]),
                patch.object(music_win.time, "sleep"),
            ):
                with self.assertRaises(music_win.MusicError) as mpv_ctx:
                    music_win.play_local_inprocess(artist="Daft Punk")
                self.assertEqual(mpv_ctx.exception.code, 2)
                self.assertEqual(mpv_ctx.exception.reason, "playback_error")
                self.assertFalse(music_win.is_catalog_miss_error(mpv_ctx.exception))

    def test_normalize_play_music_request(self):
        cases = [
            (("popular music", "auto", "Play something."), ("shuffle", "")),
            (("local music", "local", "Play something locally."), ("shuffle", "")),
            (("all songs", "local", "Play something locally."), ("shuffle", "")),
            (("", "shuffle", ""), ("shuffle", "")),
            (("top hits", "auto", ""), ("shuffle", "")),
            (("Veridis Quo by Daft Punk", "auto", "Play Veridis Quo by Daft Punk."), ("auto", "Veridis Quo by Daft Punk")),
            (("Something by The Beatles", "auto", "Play Something by The Beatles."), ("auto", "Something by The Beatles")),
            (("Music by Madonna", "auto", "Play Music by Madonna."), ("auto", "Music by Madonna")),
            (("popular music", "auto", "Play popular music."), ("auto", "popular music")),
            (("anything", "online", "Play anything"), ("online", "anything")),
        ]
        for (query, mode, utt), expected in cases:
            with self.subTest(query=query, mode=mode, utt=utt):
                self.assertEqual(
                    music_win.normalize_play_music_request(query, mode, user_utterance=utt),
                    expected,
                )

    def test_reflex_tier0_expanded_local_play_literals(self):
        for phrase in (
            "play something locally",
            "shuffle my library",
            "play local music",
            "play my music",
            "shuffle music",
            "shuffle local music",
            "play random music",
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(
                    reflex_win.parse_tier0(phrase),
                    {"intent": "music_play_local_shuffle", "summary": "playing local library"},
                )

        for non_hit in (
            "play something by the beatles",
            "play music by madonna",
            "play chill music",
            "play daft punk",
        ):
            with self.subTest(non_hit=non_hit):
                self.assertIsNone(reflex_win.parse_tier0(non_hit))


if __name__ == "__main__":
    unittest.main(verbosity=2)
