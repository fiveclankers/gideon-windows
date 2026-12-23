import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TEST_LOG_DIR = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.setdefault("GIDEON_LOG_DIR", _TEST_LOG_DIR.name)
os.environ.setdefault("GIDEON_NO_ENV_FILE", "1")
os.environ.setdefault("GIDEON_ANSWER_VIEW_PATH", str(Path(_TEST_LOG_DIR.name) / "answer_view.json"))

import music_win
import reflex_win
import stt_win
import tts_win
import win_tools


class TestReflexWin(unittest.TestCase):
    def test_exact_tier0_hits(self):
        self.assertEqual(reflex_win.parse_tier0("bye bye")["intent"], "dismiss")
        self.assertEqual(reflex_win.parse_tier0("Bye-bye!")["intent"], "dismiss")
        self.assertEqual(reflex_win.parse_tier0("Hey Gideon, play something")["intent"], "music_play_local_shuffle")
        self.assertEqual(reflex_win.parse_tier0("play something")["intent"], "music_play_local_shuffle")
        self.assertEqual(reflex_win.parse_tier0("pause")["action"], "pause")
        self.assertEqual(reflex_win.parse_tier0("skip")["action"], "next")
        self.assertEqual(reflex_win.parse_tier0("mute")["action"], "mute")

    def test_varied_natural_phrases_bypass_tier0(self):
        bypass_cases = [
            "ask antigravity to check my disk space",
            "hey gideon can you ask antigravity about this bug",
            "is antigravity done yet?",
            "how much longer on that task?",
            "what is antigravity up to?",
            "play something moody and late night",
            "play arctic monkeys",
            "queue up three tracks for a chill evening",
            "open steam",
            "launch obsidian",
            "look at my screen and help me fix this",
            "turn the volume down a little bit",
        ]
        for phrase in bypass_cases:
            with self.subTest(phrase=phrase):
                self.assertIsNone(reflex_win.parse_tier0(phrase))


class TestMusicWin(unittest.TestCase):
    def test_linux_path_mapping_resolves_to_windows_flac(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            music_dir = Path(tmpdir) / "Music"
            target = music_dir / "Lossless" / "Arctic Monkeys" / "Favourite Worst Nightmare" / "12 505.flac"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"fLaC")
            with patch.object(music_win, "MUSIC_DIR", music_dir):
                mapped = music_win.resolve_track_path(
                    "/home/cat/Music/Lossless/Arctic Monkeys/Favourite Worst Nightmare/12 505.flac"
                )
            self.assertTrue(mapped.endswith(r"Arctic Monkeys\Favourite Worst Nightmare\12 505.flac"))
            self.assertTrue(Path(mapped).is_file())

    def test_library_loads_and_filters(self):
        _, tracks = music_win.load_library()
        self.assertGreaterEqual(len(tracks), 300)
        mood_hits = [t for t in tracks if music_win.track_matches(t, ["chill"], [], [], [], [])]
        self.assertGreater(len(mood_hits), 10)
        genre_hits = [t for t in tracks if music_win.track_matches(t, [], ["alternative"], [], [], [])]
        self.assertGreater(len(genre_hits), 5)

    def test_tastes_command(self):
        rc = music_win.main(["tastes", "--json"])
        self.assertEqual(rc, 0)

    def test_load_library_merges_unindexed_disk_flacs(self):
        _, tracks = music_win.load_library()
        self.assertTrue(any("09 in the pool" in (t.get("path") or "").lower() for t in tracks))

    def test_find_tracks_fuzzy_ranks_expected_hits(self):
        hits_kensuke = music_win.find_tracks("kensuke ushiho in the pool")
        self.assertTrue(hits_kensuke)
        self.assertIn("09 in the pool", (hits_kensuke[0].get("path") or "").lower())

        hits_elvis = music_win.find_tracks("elvis presley")
        self.assertTrue(hits_elvis)
        self.assertIn("elvis", (hits_elvis[0].get("artist") or "").lower())

    def test_find_mpv_bin_prefers_mpv_exe(self):
        mpv_bin = music_win.find_mpv_bin()
        self.assertIsNotNone(mpv_bin)
        self.assertTrue(mpv_bin.lower().endswith("mpv.exe"))


class TestWinTools(unittest.TestCase):
    def test_agy_status(self):
        res = win_tools.get_agy_status()
        self.assertTrue(res.get("ok"))
        self.assertIn("state", res)
        self.assertIn("spoken_summary", res)
        self.assertIsInstance(res.get("recent_activity"), list)

    def test_launch_dry_run(self):
        res = win_tools.launch_app("open obsidian", dry_run=True)
        self.assertTrue(res.get("ok"))
        self.assertIn("obsidian", res.get("target", "").lower())

    def test_screenshot_creates_valid_png(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            caps_dir = Path(tmpdir) / "captures"
            with patch.object(win_tools, "CAPTURES_DIR", caps_dir):
                res = win_tools.take_screenshot()
                if not res.get("ok") and "Screen capture unavailable" in str(res.get("error", "")):
                    self.skipTest(f"Interactive desktop GDI capture unavailable in this session: {res.get('error')}")
                self.assertTrue(res.get("ok"), msg=res)
                p = Path(res["path"])
                self.assertEqual(p.parent.resolve(), caps_dir.resolve())
                self.assertTrue(p.is_file())
                self.assertGreater(p.stat().st_size, 5000)
                self.assertEqual(p.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


class TestAckClipsAndTTSClean(unittest.TestCase):
    def test_listen_cue_signals_completion_after_output_drains(self):
        from threading import Event

        finished = Event()
        player = tts_win.AckPlayer()
        output = MagicMock()
        output.stop.side_effect = lambda: self.assertFalse(finished.is_set())
        output.close.side_effect = lambda: self.assertFalse(finished.is_set())
        with patch("sounddevice.RawOutputStream", return_value=output):
            clip = player.play_ack("listen_start", async_play=False, on_finished=finished.set)
        self.assertIsNotNone(clip)
        output.write.assert_called()
        output.close.assert_called_once()
        self.assertTrue(finished.is_set())

    def test_ack_player_rotates_without_immediate_repeat(self):
        player = tts_win.AckPlayer()
        expected = {
            "listen_start": 30,
            "listen_followup": 20,
            "ask_agy": 15,
            "check_agy": 10,
            "bye_bye": 10,
            "music_play": 15,
        }
        for cat, min_count in expected.items():
            cat_dir = tts_win.ACKS_DIR / cat
            wavs = list(cat_dir.glob("*.wav"))
            self.assertGreaterEqual(len(wavs), min_count, f"Missing clips in {cat_dir}")
            first = player.pick_clip(cat)
            second = player.pick_clip(cat)
            self.assertNotEqual(first, second)
        self.assertTrue((tts_win.SOUNDS_DIR / "empty_soft.wav").is_file())
        self.assertTrue((tts_win.SOUNDS_DIR / "heard_soft.wav").is_file())
        self.assertTrue((tts_win.SOUNDS_DIR / "listen_soft.wav").is_file())

    def test_ack_player_shuffle_bag_exhausts_before_repeat(self):
        player = tts_win.AckPlayer()
        total = len(list((tts_win.ACKS_DIR / "listen_followup").glob("*.wav")))
        self.assertGreaterEqual(total, 20)
        first_cycle = [player.pick_clip("listen_followup") for _ in range(total)]
        self.assertEqual(len(set(first_cycle)), total)
        next_clip = player.pick_clip("listen_followup")
        self.assertNotEqual(next_clip, first_cycle[-1])

    def test_listen_cue_category_is_context_driven(self):
        import asyncio
        import gideon_win

        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        self.assertEqual(daemon.followup_cue_window_s, 240.0)
        # Cold start before any turn -> listen_start
        self.assertEqual(daemon.listen_cue_category(now=1000.0), "listen_start")
        # Interrupting Gideon mid-speech -> listen_followup
        self.assertEqual(daemon.listen_cue_category(now=1000.0, interrupting=True), "listen_followup")
        # Within 4-minute window after a completed turn -> listen_followup
        daemon._last_turn_completed_ts = 1000.0
        self.assertEqual(daemon.listen_cue_category(now=1025.0), "listen_followup")
        self.assertEqual(daemon.listen_cue_category(now=1240.0), "listen_followup")
        # Past 4-minute window -> back to cold listen_start
        self.assertEqual(daemon.listen_cue_category(now=1240.1), "listen_start")
        # Dismiss resets back to cold listen_start immediately
        daemon._last_turn_completed_ts = 1200.0
        asyncio.run(daemon.handle_dismiss(play_clip=False))
        self.assertEqual(daemon.listen_cue_category(now=1205.0), "listen_start")

    def test_audio_ducker_lifecycle_safe(self):
        from ducking_win import AudioDucker

        ducker = AudioDucker(duck_level=0.15)
        try:
            with patch.object(AudioDucker, "_raw_sessions", return_value=[]):
                ducker.duck()
                ducker.restore()
            self.assertFalse(ducker.is_ducked)
        finally:
            ducker.close()

    def test_pcm16_gain_boosts_and_clamps_cleanly(self):
        import asyncio
        import struct

        # Linear below knee (0.80 FS = 26214), smooth monotonic tanh soft-limit above knee, ceiling 0.95 FS (31130)
        ceiling = int(round(0.95 * 32768.0))
        quiet = struct.pack("<2h", 1000, -1000)
        self.assertEqual(struct.unpack("<2h", tts_win.apply_pcm16_gain(quiet, 0.8)), (800, -800))

        # Unity gain still protects peaks above 0.80 FS without hard clipping to 32767
        unity_hot = struct.pack("<3h", 26214, 30000, 32767)
        unity_out = struct.unpack("<3h", tts_win.apply_pcm16_gain(unity_hot, 1.0))
        self.assertEqual(unity_out[0], 26214)
        self.assertGreater(unity_out[1], unity_out[0])
        self.assertGreater(unity_out[2], unity_out[1])
        self.assertLessEqual(unity_out[2], ceiling)
        self.assertLess(unity_out[2], 32767)

        # Negative and positive overdrive stay strictly symmetric and under 0.95 ceiling
        over = struct.pack("<4h", 20000, 32767, -20000, -32767)
        over_out = struct.unpack("<4h", tts_win.apply_pcm16_gain(over, 2.5))
        self.assertGreater(over_out[1], over_out[0])
        self.assertLessEqual(over_out[1], ceiling)
        self.assertEqual(over_out[2], -over_out[0])
        self.assertEqual(over_out[3], -over_out[1])

        # _resolve_tts_gain defaults to 0.8 and rejects invalid/NaN/inf/out-of-range values
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIDEON_TTS_GAIN", None)
            self.assertAlmostEqual(tts_win._resolve_tts_gain(), 0.8)
        for valid in ("0", "0.0", "0.8", "1.0", "1.5"):
            self.assertAlmostEqual(tts_win._resolve_tts_gain(valid), float(valid))
        for bad in ("abc", "nan", "inf", "-inf", "-0.1", "1.51", "2.6"):
            self.assertAlmostEqual(tts_win._resolve_tts_gain(bad), 0.8)

        # _play_ws_stream prebuffers 80ms (7056 bytes) and writes steady 20ms (1764 byte) blocks
        written: list[bytes] = []

        class _FakeOutStream:
            def start(self) -> None:
                pass

            def write(self, data: bytes) -> bool:
                written.append(bytes(data))
                return False

            def stop(self) -> None:
                pass

            def close(self) -> None:
                pass

            def abort(self) -> None:
                pass

        fake_sd = MagicMock()
        fake_sd.RawOutputStream.return_value = _FakeOutStream()
        bus = MagicMock()
        player = tts_win.WinTTSPlayer(bus)
        stream = tts_win._FishStream(text="Hello world", speech_gen=player.current_gen)

        async def _run_prebuffer_test() -> None:
            # 100ms of audio in 20ms chunks + trailing 500-byte fragment + EOS
            block = b"\x10\x00" * 882  # 1764 bytes = 20ms @ 44.1kHz mono int16
            play_task = asyncio.create_task(player._play_ws_stream(stream))
            await stream.chunk_queue.put(block)
            await stream.chunk_queue.put(block)
            await stream.chunk_queue.put(block)
            await asyncio.sleep(0.02)
            # Only 60ms (5292 bytes) received -> must NOT have written yet
            self.assertEqual(len(written), 0)
            await stream.chunk_queue.put(block)  # 80ms -> triggers flush of 4 x 1764
            await stream.chunk_queue.put(block)  # +20ms
            await stream.chunk_queue.put(b"\x10\x00" * 250)  # 500-byte tail
            await stream.chunk_queue.put(None)
            await play_task

        with patch.dict(sys.modules, {"sounddevice": fake_sd}):
            asyncio.run(_run_prebuffer_test())
        self.assertEqual([len(b) for b in written], [1764, 1764, 1764, 1764, 1764, 500])
        # Verify stream requested blocksize=0 and latency="high"
        fake_sd.RawOutputStream.assert_called_once_with(
            samplerate=44100,
            channels=1,
            dtype="int16",
            blocksize=0,
            latency="high",
        )

    def test_mpv_default_volume_100(self):
        self.assertGreaterEqual(music_win.MPV_VOLUME, 100)

    def test_hallucination_filter(self):
        self.assertTrue(stt_win.is_hallucination("[BLANK_AUDIO]"))
        self.assertTrue(stt_win.is_hallucination("Thank you."))
        self.assertFalse(stt_win.is_hallucination("Is Antigravity done yet?"))


class TestWindowsAgentsHotkeyAndGroq(unittest.TestCase):
    def test_listen_cue_blocks_ptt_and_quick_tap_audio(self):
        from threading import Event

        import gideon_win

        command = b"\x00\x40" * 1280
        cue_audio = b"\x00\x50" * 1280
        silence = b"\x00\x00" * 1280
        for tap in (False, True):
            with self.subTest(quick_tap=tap), patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
                capture = gideon_win.WinAudioCapture()
                cue_done = Event()
                capture.begin_ptt(listen_cue_done=cue_done)
                if tap:
                    capture.cancel_ptt()
                    capture.set_hot_mic(True)
                stream = MagicMock()
                stream.__enter__.return_value = stream

                def record():
                    yield cue_audio
                    cue_done.set()
                    yield cue_audio  # This read began while the cue was still active.
                    yield command
                    yield command
                    yield command
                    yield command
                    if tap:
                        for _ in range(14):
                            yield silence
                    capture._stop.set()
                    yield silence

                blocks = record()
                stream.read.side_effect = lambda _: (next(blocks), False)
                with patch("sounddevice.RawInputStream", return_value=stream):
                    capture._run()
                if tap:
                    recorded = capture.get_utterance(timeout_s=0)
                    self.assertEqual(recorded, command * 4 + silence * 14)
                else:
                    self.assertEqual(capture._ptt_frames[:4], [command] * 4)
                    self.assertNotIn(cue_audio, capture._ptt_frames)

    def test_sync_win_agents_md_clean_no_linux_rules(self):
        import tempfile
        import engines_win

        with tempfile.TemporaryDirectory() as tmp:
            out = engines_win.sync_win_agents_md(Path(tmp))
            self.assertTrue(out.is_file())
            txt = out.read_text(encoding="utf-8")
            self.assertIn("music_win.py", txt)
            self.assertIn("win_tools.py", txt)
            self.assertNotIn("{{PY_EXE}}", txt)
            self.assertNotIn("graphify", txt.lower())
            self.assertNotIn("hyprctl", txt.lower())

    def test_codex_ignores_commentary_phase_and_speaks_final_answer(self):
        import asyncio
        import engines_win

        class _Bus:
            def set_state(self, *a, **kw): pass

        class _TTS:
            def __init__(self):
                self.spoken = []
            def queue_sentence(self, s):
                self.spoken.append(s)

        tts = _TTS()
        eng = engines_win.WinCodexEngine(_Bus(), tts)

        async def _drive():
            await eng._on_notification("item/started", {"item": {"id": "c1", "type": "agentMessage", "phase": "commentary"}})
            await eng._on_notification("item/agentMessage/delta", {"itemId": "c1", "delta": "I will try 'in the pool' locally."})
            await eng._on_notification("item/completed", {"item": {"id": "c1", "type": "agentMessage", "phase": "commentary", "text": "I will try 'in the pool' locally."}})
            await eng._on_notification("item/started", {"item": {"id": "f1", "type": "agentMessage", "phase": "final_answer"}})
            await eng._on_notification("item/agentMessage/delta", {"itemId": "f1", "delta": "Playing in the pool by Kensuke Ushio."})
            await eng._on_notification("item/completed", {"item": {"id": "f1", "type": "agentMessage", "phase": "final_answer", "text": "Playing in the pool by Kensuke Ushio."}})

        asyncio.run(_drive())
        self.assertEqual(tts.spoken, ["Playing in the pool by Kensuke Ushio."])
        self.assertEqual(eng._reply, "Playing in the pool by Kensuke Ushio.")

    def test_resolve_codex_bin_prefers_native_exe(self):
        import engines_win

        resolved = engines_win.resolve_codex_bin()
        self.assertTrue(resolved.lower().endswith("codex.exe"))

    def test_win32_alt_space_hook_installs_and_stops(self):
        import gideon_win

        real_windll = gideon_win.ctypes.WinDLL
        quit_evt = threading.Event()
        fake_user32 = MagicMock()
        fake_user32.SetWindowsHookExW.return_value = 987654
        fake_user32.UnhookWindowsHookEx.return_value = 1

        def _fake_get_msg(_msg_ptr, _hwnd, _min, _max):
            quit_evt.wait(timeout=2.0)
            return 0

        def _fake_post_quit(_tid, _msg, _wp, _lp):
            quit_evt.set()
            return 1

        fake_user32.GetMessageW.side_effect = _fake_get_msg
        fake_user32.PostThreadMessageW.side_effect = _fake_post_quit

        def _fake_windll(name, *args, **kwargs):
            if str(name).lower().startswith("user32"):
                return fake_user32
            return real_windll(name, *args, **kwargs)

        with patch.object(gideon_win.ctypes, "WinDLL", side_effect=_fake_windll):
            listener = gideon_win.WinHotkeyListener("alt+space", lambda: None, lambda _held: None)
            listener.start()
            try:
                fake_user32.SetWindowsHookExW.assert_called_once()
                self.assertEqual(listener._hook_handle, 987654)
            finally:
                listener.stop()
        fake_user32.UnhookWindowsHookEx.assert_called_once_with(987654)
        self.assertIsNone(listener._hook_handle)

    def test_groq_stt_active_when_env_loaded(self):
        import inspect

        with (
            patch.object(stt_win, "_load_gemini_api_keys", return_value=()),
            patch.dict("os.environ", {"GROQ_API_KEY": "gsk_test_fake_key"}, clear=False),
        ):
            stt = stt_win.WinSTT()
            self.assertEqual(stt.active_backend(), "groq")
        self.assertEqual(stt_win.DEFAULT_GROQ_STT_MODEL, "whisper-large-v3")
        src = inspect.getsource(stt_win.WinSTT._transcribe_groq)
        self.assertIn("DEFAULT_GROQ_STT_MODEL", src)
        self.assertNotIn("whisper-large-v3-turbo", src)


class TestLatencyAndRoutingOptimizations(unittest.TestCase):
    def test_music_library_cache_refreshes_on_index_mtime_change(self):
        import os
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta_dir = root / ".music-meta"
            meta_dir.mkdir()
            index_path = meta_dir / "tracks.json"
            song1 = root / "ArtistA" / "AlbumA" / "01 First Song.flac"
            song1.parent.mkdir(parents=True)
            song1.write_bytes(b"fLaC")
            index_path.write_text(
                json.dumps({"tracks": [{"artist": "ArtistA", "title": "First Song", "album": "AlbumA", "path": str(song1)}]}),
                encoding="utf-8",
            )

            orig_music_dir = music_win.MUSIC_DIR
            orig_index_path = music_win.INDEX_PATH
            try:
                music_win.MUSIC_DIR = root
                music_win.INDEX_PATH = index_path
                _, tracks_v1 = music_win.load_library()
                self.assertEqual([t["title"] for t in tracks_v1], ["First Song"])

                # Update tracks.json with new mtime + new track
                time.sleep(0.02)
                song2 = root / "ArtistB" / "AlbumB" / "02 Second Song.flac"
                song2.parent.mkdir(parents=True)
                song2.write_bytes(b"fLaC")
                index_path.write_text(
                    json.dumps({
                        "tracks": [
                            {"artist": "ArtistA", "title": "First Song", "album": "AlbumA", "path": str(song1)},
                            {"artist": "ArtistB", "title": "Second Song", "album": "AlbumB", "path": str(song2)},
                        ]
                    }),
                    encoding="utf-8",
                )
                now_ns = time.time_ns() + 1_000_000_000
                os.utime(index_path, ns=(now_ns, now_ns))

                _, tracks_v2 = music_win.load_library()
                titles = {t["title"] for t in tracks_v2}
                self.assertEqual(titles, {"First Song", "Second Song"})
            finally:
                music_win.MUSIC_DIR = orig_music_dir
                music_win.INDEX_PATH = orig_index_path

    def test_win_decision_router_injects_local_music_context_without_bloating_non_music(self):
        from unittest.mock import MagicMock
        import decision_win

        fake_client = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {}
        resp.json.return_value = {
            "answers": {
                "intent": {
                    "type": "choice",
                    "choice": "music_play_local",
                    "confidence": 0.98,
                    "probabilities": {"music_play_local": 0.98},
                }
            }
        }
        fake_client.post.return_value = resp

        router = decision_win.WinDecisionRouter()
        router.api_keys = ("test-key",)
        router._keys_file = None
        router._client = fake_client

        intent, conf, _ = router.classify("Play in the pool.")
        self.assertEqual(intent, "music_play_local")
        self.assertEqual(conf, 0.98)
        sent_input = fake_client.post.call_args.kwargs["json"]["input"]
        self.assertIn("Play in the pool.", sent_input)
        self.assertIn("Kensuke Ushio - in the pool", sent_input)

        # Non-music utterances stay compact without local library injection
        resp.json.return_value = {
            "answers": {
                "intent": {
                    "type": "choice",
                    "choice": "launch_app",
                    "confidence": 0.97,
                    "probabilities": {"launch_app": 0.97},
                }
            }
        }
        router.classify("Open Steam")
        non_music_input = fake_client.post.call_args.kwargs["json"]["input"]
        self.assertEqual(non_music_input, "Open Steam")

    def test_music_play_local_fast_offline_path_skips_codex_and_fallback_uses_default_effort(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        import gideon_win

        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.codex.send_prompt = AsyncMock(return_value="Codex fallback reply.")
        daemon._run_music = AsyncMock(return_value={"ok": True, "queue_count": 1})

        # 1. Local track hit plays directly without waking Codex
        daemon.decision.classify = MagicMock(return_value=("music_play_local", 0.99, {}))
        res_local = asyncio.run(daemon.handle_utterance("Play in the pool."))
        self.assertEqual(res_local["intent"], "music_play_local")
        self.assertNotIn("engine", res_local)
        daemon.codex.send_prompt.assert_not_awaited()
        call_args = daemon._run_music.await_args.args
        self.assertEqual(call_args[:2], ("play", "--path"))
        self.assertIn("09 in the pool.flac", call_args[2].lower())

        # 2. Local mood hit plays --mood directly without waking Codex
        daemon._run_music.reset_mock()
        res_mood = asyncio.run(daemon.handle_utterance("Play something chill."))
        self.assertEqual(res_mood["intent"], "music_play_local")
        daemon.codex.send_prompt.assert_not_awaited()
        self.assertEqual(daemon._run_music.await_args.args, ("play", "--mood", "chill"))

        # 3. Missing local track falls through to Codex inheriting default effort (no medium/high override)
        daemon._run_music.reset_mock()
        daemon.decision.classify = MagicMock(return_value=("music_play_online", 0.95, {}))
        res_online = asyncio.run(daemon.handle_utterance("Play Taylor Swift Cruel Summer"))
        self.assertEqual(res_online["engine"], "codex")
        daemon.codex.send_prompt.assert_awaited_once()
        prompt_sent = daemon.codex.send_prompt.await_args.args[0]
        kwargs_sent = daemon.codex.send_prompt.await_args.kwargs
        self.assertIsNone(kwargs_sent.get("effort"))
        self.assertLess(
            prompt_sent.lower().index("music_win.py find"),
            prompt_sent.lower().index("web search"),
        )

    def test_codex_defaults_terra_low_env_override_and_no_routing_effort_override(self):
        import asyncio
        import os
        import tempfile
        from unittest.mock import AsyncMock, MagicMock, patch
        import engines_win
        import gideon_win

        self.assertEqual(engines_win.DEFAULT_CODEX_MODEL, "gpt-6.1-terra")
        self.assertEqual(engines_win.DEFAULT_CODEX_EFFORT, "low")

        class _Bus:
            def set_state(self, *a, **kw): pass

        class _TTS:
            async def prewarm_ws(self): pass

        eng = engines_win.WinCodexEngine(_Bus(), _TTS())
        self.assertEqual(eng.model, "gpt-6.1-terra")
        self.assertEqual(eng.effort, "low")

        # Invalid effort falls back to "low", and explicit env overrides are respected
        eng_bad = engines_win.WinCodexEngine(_Bus(), _TTS(), effort="invalid-level")
        self.assertEqual(eng_bad.effort, "low")
        with patch.dict(os.environ, {"GIDEON_CODEX_MODEL": "gpt-6-luna", "GIDEON_CODEX_EFFORT": "high"}):
            eng_env = engines_win.WinCodexEngine(_Bus(), _TTS())
            self.assertEqual(eng_env.model, "gpt-6-luna")
            self.assertEqual(eng_env.effort, "high")

        with tempfile.TemporaryDirectory() as tmpdir:
            home_dir = engines_win.ensure_win_codex_home(Path(tmpdir))
            cfg_txt = (home_dir / "config.toml").read_text(encoding="utf-8")
            self.assertIn('model = "gpt-6.1-terra"', cfg_txt)
            self.assertIn('model_reasoning_effort = "low"', cfg_txt)

        captured_payloads = []

        async def _fake_request(method, params=None, *, timeout=25.0):
            captured_payloads.append((method, dict(params or {})))
            if method == "turn/start":
                eng._turn_done_event.set()
                return {"turn": {"id": "t1"}}
            return {}

        eng._transport = MagicMock()
        eng._transport.is_alive = True
        eng._transport.proc = MagicMock()
        eng._transport.request = _fake_request
        eng._thread_id = "thr-1"

        asyncio.run(eng.send_prompt("Hello there", speak=False))
        asyncio.run(eng.send_prompt("Look at my screen", speak=False, effort="high"))
        self.assertEqual(captured_payloads[0][1]["effort"], "low")
        self.assertEqual(captured_payloads[1][1]["effort"], "high")

        # Verify screen_context, desktop_task, web_search, conversation all inherit self.codex.effort (effort=None)
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.codex.send_prompt = AsyncMock(return_value="Looks good.")
        for intent, phrase in (
            ("screen_context", "What error is on my screen?"),
            ("desktop_task", "Check my downloads folder"),
            ("web_search", "Current weather in Tokyo"),
            ("conversation", "Why is the sky blue?"),
        ):
            daemon.codex.send_prompt.reset_mock()
            daemon.decision.classify = MagicMock(return_value=(intent, 0.99, {}))
            with patch.object(win_tools, "take_screenshot", return_value={"ok": True, "path": "C:\\fake\\shot.png"}):
                asyncio.run(daemon.handle_utterance(phrase))
            daemon.codex.send_prompt.assert_awaited_once()
            self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"), msg=intent)

    def test_codex_permanently_warm_idle_ttl_zero_and_nonblocking_utterance_poll(self):
        import asyncio
        import inspect
        import time
        from unittest.mock import AsyncMock, MagicMock
        import gideon_win

        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        self.assertEqual(daemon.codex_idle_ttl_s, 0.0)
        daemon.codex._transport = MagicMock()
        daemon.codex._transport.is_alive = True
        daemon.codex._thread_id = "thr-warm"
        daemon.codex.last_used_ts = time.monotonic() - 86400.0
        daemon.codex.shutdown = AsyncMock()

        asyncio.run(daemon.idle_reaper_tick())
        daemon.codex.shutdown.assert_not_awaited()

        # Positive TTL still reaps idle Codex
        daemon.codex_idle_ttl_s = 10.0
        asyncio.run(daemon.idle_reaper_tick())
        daemon.codex.shutdown.assert_awaited_once()

        # Dismiss still shuts down Codex even when idle TTL is 0
        daemon.codex_idle_ttl_s = 0.0
        daemon.codex.shutdown.reset_mock()
        daemon.agy.shutdown = AsyncMock()
        asyncio.run(daemon.handle_dismiss(play_clip=False))
        daemon.codex.shutdown.assert_awaited_once()

        # Non-blocking get_utterance(timeout_s=0.0) returns immediately and run_daemon pre-warms Codex
        with patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
            cap = gideon_win.WinAudioCapture()
        t0 = time.monotonic()
        self.assertIsNone(cap.get_utterance(timeout_s=0.0))
        self.assertLess(time.monotonic() - t0, 0.05)
        cap._enqueue_utterance(b"\x01\x02" * 100)
        self.assertEqual(cap.get_utterance(timeout_s=0.0), b"\x01\x02" * 100)

        src = inspect.getsource(gideon_win.run_daemon)
        self.assertIn("capture.get_utterance(timeout_s=0.0)", src)
        self.assertIn("_prewarm_codex", src)

    def test_screen_context_mpv_and_process_checks_bypass_screenshot(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        import gideon_win

        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.codex.send_prompt = AsyncMock(return_value="Discord is closed.")
        daemon.decision.classify = MagicMock(return_value=("screen_context", 0.96, {}))

        # 1. "Is MPV closed as well?" when mpv is not running -> never takes screenshot, never wakes Codex
        with (
            patch.object(win_tools, "take_screenshot", side_effect=AssertionError("must not take screenshot")),
            patch.object(music_win, "get_status", return_value={"ok": True, "mpv": False, "playing": False}),
            patch.object(gideon_win, "_has_mpv_process", return_value=False),
        ):
            res_closed = asyncio.run(daemon.handle_utterance("Is MPV closed as well?"))
        self.assertEqual(res_closed["reply"], "mpv isn't running right now.")
        daemon.codex.send_prompt.assert_not_awaited()

        # 2. "Is mpv still running?" when mpv is playing -> truthful active reply, never screenshot
        with (
            patch.object(win_tools, "take_screenshot", side_effect=AssertionError("must not take screenshot")),
            patch.object(
                music_win,
                "get_status",
                return_value={"ok": True, "mpv": True, "playing": True, "paused": False, "artist": "Arctic Monkeys", "title": "505"},
            ),
        ):
            res_open = asyncio.run(daemon.handle_utterance("Is mpv still running?"))
        self.assertIn("mpv is still running", res_open["reply"])
        self.assertIn("505", res_open["reply"])
        daemon.codex.send_prompt.assert_not_awaited()

        # A successful native process check needs neither a screenshot nor Codex.
        with (
            patch.object(win_tools, "take_screenshot", side_effect=AssertionError("must not take screenshot")),
            patch.object(win_tools, "window_control", return_value={"ok": True, "action": "check", "running": False}) as check,
        ):
            res_proc = asyncio.run(daemon.handle_utterance("Is Discord still running?"))
        check.assert_called_once_with("check", "Discord")
        self.assertEqual(res_proc["intent"], "window_control")
        daemon.codex.send_prompt.assert_not_awaited()

    def test_direct_music_control_inprocess_handlers(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        import gideon_win

        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.codex.send_prompt = AsyncMock(return_value="Codex handled complex music.")
        daemon.decision.classify = MagicMock(return_value=("music_control", 0.98, {}))

        fake_client = MagicMock()
        fake_client.connect.return_value = True
        fake_client.get.side_effect = lambda prop, default=None: {
            "path": r"C:\Music\505.flac",
            "playlist-count": 3,
        }.get(prop, default)

        # 1. "Turn music off." -> stops directly in-process, speaks "Music is off.", no Codex
        with (
            patch.object(music_win, "MPVClient", return_value=fake_client),
            patch.object(music_win, "_bump_playback_gen"),
            patch.object(music_win, "_cleanup_online_cache"),
        ):
            res_off = asyncio.run(daemon.handle_utterance("Turn music off."))
        self.assertEqual(res_off["reply"], "Music is off.")
        fake_client.command.assert_any_call("stop")
        daemon.codex.send_prompt.assert_not_awaited()

        # 2. "Close mpv" -> calls quit_mpv directly in-process, speaks "Music is off.", no Codex
        with (
            patch.object(music_win, "quit_mpv", return_value=True) as mock_quit,
            patch.object(gideon_win, "_has_mpv_process", return_value=False),
            patch.object(music_win, "_bump_playback_gen"),
            patch.object(music_win, "_cleanup_online_cache"),
        ):
            res_quit = asyncio.run(daemon.handle_utterance("Close mpv"))
        mock_quit.assert_called_once()
        self.assertEqual(res_quit["reply"], "Music is off.")
        daemon.codex.send_prompt.assert_not_awaited()

        # 3. Pause / resume / next / previous / now playing -> direct Decision-1 in-process without Codex
        for phrase, expected_reply in (
            ("pause the music", "Paused."),
            ("resume the music", "Resumed."),
            ("skip this song", "Skipped to the next track."),
            ("go back a track", "Going back to the previous track."),
        ):
            fake_client.reset_mock()
            with patch.object(music_win, "MPVClient", return_value=fake_client):
                res_ctl = asyncio.run(daemon.handle_utterance(phrase))
            self.assertEqual(res_ctl["reply"], expected_reply, msg=phrase)
            daemon.codex.send_prompt.assert_not_awaited()

        with patch.object(
            music_win,
            "get_status",
            return_value={"ok": True, "mpv": True, "playing": True, "artist": "Arctic Monkeys", "title": "505"},
        ):
            res_now = asyncio.run(daemon.handle_utterance("What song is playing?"))
        self.assertEqual(res_now["reply"], "505 by Arctic Monkeys.")
        daemon.codex.send_prompt.assert_not_awaited()

        # 4. Ambiguous/complex music_control falls through to Codex without effort override
        res_complex = asyncio.run(daemon.handle_utterance("Turn down the music a little bit"))
        self.assertEqual(res_complex["engine"], "codex")
        daemon.codex.send_prompt.assert_awaited_once()
        self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))

    def test_premature_unduck_fix_respects_synth_tasks_and_refreshes_now(self):
        import inspect
        import queue
        import threading
        from unittest.mock import MagicMock
        import gideon_win

        class _Capture:
            def __init__(self):
                self._ptt_active = threading.Event()

        class _Acks:
            _active_stream = None

        class _TTS:
            def __init__(self):
                self._is_speaking = False
                self._queue = queue.Queue()
                self._current_synth_tasks = set()

        class _Daemon:
            def __init__(self):
                self.tts = _TTS()
                self.acks = _Acks()

        cap = _Capture()
        d = _Daemon()
        ducker = MagicMock()
        ducker.is_ducked = True

        # Pending Fish TTS synthesis task keeps daemon non-idle so ducker stays ducked
        d.tts._current_synth_tasks.add(object())
        self.assertFalse(gideon_win.is_idle_for_duck_restore(cap, d, turn_active=False))
        since = gideon_win.update_duck_restore(
            ducker,
            is_idle=gideon_win.is_idle_for_duck_restore(cap, d, turn_active=False),
            duck_idle_since=10.0,
            now=12.0,
        )
        self.assertIsNone(since)
        ducker.restore.assert_not_called()

        # Once synth tasks clear, restore waits for >= 0.7s from fresh timestamp
        d.tts._current_synth_tasks.clear()
        idle = gideon_win.is_idle_for_duck_restore(cap, d, turn_active=False)
        self.assertTrue(idle)
        since = gideon_win.update_duck_restore(ducker, is_idle=idle, duck_idle_since=None, now=12.0)
        self.assertEqual(since, 12.0)
        ducker.restore.assert_not_called()

        since = gideon_win.update_duck_restore(ducker, is_idle=idle, duck_idle_since=since, now=12.75)
        self.assertIsNone(since)
        ducker.restore.assert_called_once()

        # Verify run_daemon refreshes `now = time.monotonic()` in finally block after handle_utterance
        src = inspect.getsource(gideon_win.run_daemon)
        self.assertIn("turn_active = False\n                    now = time.monotonic()", src)


class TestHydrogenEngineAndRouting(unittest.TestCase):
    def _make_fake_client(self, responder):
        class _FakeStreamResp:
            def __init__(self, status_code=200, lines=None, body=b"", headers=None):
                self.status_code = status_code
                self._lines = lines or []
                self._body = body
                self.headers = headers or {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aread(self):
                return self._body

            async def aiter_lines(self):
                for line in self._lines:
                    yield line

        class _FakeAsyncClient:
            def __init__(self):
                self.calls = []

            def stream(self, method, url, headers=None, json=None, timeout=None):
                self.calls.append({"method": method, "url": url, "headers": headers or {}, "json": json or {}})
                status_code, lines, body, resp_headers = responder(len(self.calls) - 1, headers or {}, json or {})
                return _FakeStreamResp(status_code=status_code, lines=lines, body=body, headers=resp_headers)

        return _FakeAsyncClient()

    def test_strict_two_key_cap_and_round_robin(self):
        import asyncio
        import json
        from unittest.mock import MagicMock
        import engines_win

        class _Bus:
            def set_state(self, *a, **kw): pass

        class _TTS:
            def __init__(self):
                self.queued = []
            async def prewarm_ws(self): pass
            def queue_sentence(self, s):
                self.queued.append(s)

        def _ok_resp(idx, headers, payload):
            chunk = json.dumps({"candidates": [{"content": {"parts": [{"text": f"Answer {idx}."}]}}]})
            return 200, [f"data: {chunk}", "data: [DONE]"], b"", {}

        client = self._make_fake_client(_ok_resp)
        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            api_keys=("key-1", "key-2", "key-3", "key-4"),
            max_keys=2,
            client=client,
        )
        self.assertEqual(eng.api_keys, ("key-1", "key-2"))

        asyncio.run(eng.send_prompt("Turn one?", speak=False))
        asyncio.run(eng.send_prompt("Turn two?", speak=False))
        asyncio.run(eng.send_prompt("Turn three?", speak=False))

        used_keys = [c["headers"]["x-goog-api-key"] for c in client.calls]
        self.assertEqual(used_keys, ["key-1", "key-2", "key-1"])

    def test_sse_filters_thought_parts_and_keeps_multiturn_history(self):
        import asyncio
        import json
        import engines_win

        class _Bus:
            def set_state(self, *a, **kw): pass

        class _TTS:
            def __init__(self):
                self.queued = []
            async def prewarm_ws(self): pass
            def queue_sentence(self, s):
                self.queued.append(s)

        tts = _TTS()

        def _resp(idx, headers, payload):
            if idx == 0:
                c1 = json.dumps({"candidates": [{"content": {"parts": [{"text": "Internal thinking...", "thought": True}]}}]})
                c2 = json.dumps({"candidates": [{"content": {"parts": [{"text": "First sentence. Second sentence."}]}}]})
                return 200, [f"data: {c1}", f"data: {c2}", "data: [DONE]"], b"", {}
            c3 = json.dumps({"candidates": [{"content": {"parts": [{"text": "Follow up answer."}]}}]})
            return 200, [f"data: {c3}", "data: [DONE]"], b"", {}

        client = self._make_fake_client(_resp)
        eng = engines_win.WinGeminiAPIEngine(_Bus(), tts, api_keys=("k1", "k2"), client=client)

        r1 = asyncio.run(eng.send_prompt("Hi Gideon", speak=True))
        self.assertEqual(r1, "First sentence. Second sentence.")
        self.assertEqual(tts.queued, ["First sentence.", "Second sentence."])
        self.assertNotIn("Internal thinking", r1)

        r2 = asyncio.run(eng.send_prompt("Tell me more", speak=False))
        self.assertEqual(r2, "Follow up answer.")
        second_contents = client.calls[1]["json"]["contents"]
        self.assertEqual(len(second_contents), 3)
        self.assertEqual(second_contents[0]["parts"][0]["text"], "Hi Gideon")
        self.assertEqual(second_contents[1]["parts"][0]["text"], "First sentence. Second sentence.")
        self.assertEqual(second_contents[2]["parts"][0]["text"], "Tell me more")

    def test_429_failover_and_codex_fallback(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        import json
        import engines_win
        import gideon_win

        # 1. Key 1 hits 429 -> seamlessly fails over to Key 2
        def _failover_once(idx, headers, payload):
            if idx == 0:
                return 429, [], b'{"error":{"message":"Quota exceeded per day"}}', {}
            c = json.dumps({"candidates": [{"content": {"parts": [{"text": "Recovered on key two."}]}}]})
            return 200, [f"data: {c}", "data: [DONE]"], b"", {}

        class _Bus:
            def set_state(self, *a, **kw): pass

        class _TTS:
            async def prewarm_ws(self): pass
            def queue_sentence(self, s): pass

        client_one_429 = self._make_fake_client(_failover_once)
        eng = engines_win.WinGeminiAPIEngine(_Bus(), _TTS(), api_keys=("k1", "k2"), client=client_one_429)
        out = asyncio.run(eng.send_prompt("Test failover", speak=False))
        self.assertEqual(out, "Recovered on key two.")
        self.assertEqual([c["headers"]["x-goog-api-key"] for c in client_one_429.calls], ["k1", "k2"])

        # 2. Both keys hit 429 -> WinGeminiAPIEngine raises HydrogenUnavailableError -> _dispatch_to_hydrogen falls back to Codex
        def _all_429(idx, headers, payload):
            return 429, [], b'{"error":{"message":"Quota exceeded"}}', {}

        client_all_429 = self._make_fake_client(_all_429)
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.hydrogen = engines_win.WinGeminiAPIEngine(
            daemon.bus, daemon.tts, api_keys=("k1", "k2"), client=client_all_429
        )
        daemon.codex.send_prompt = AsyncMock(return_value="Codex took over.")
        engine, reply = asyncio.run(daemon._dispatch_to_hydrogen("Explain gravity simply"))
        self.assertEqual(engine, "codex")
        self.assertEqual(reply, "Codex took over.")
        daemon.codex.send_prompt.assert_awaited_once()
        self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))

        # 3. Active voice routing goes straight to Codex without calling Hydrogen
        daemon.codex.send_prompt.reset_mock()
        daemon.hydrogen.send_prompt = AsyncMock(side_effect=AssertionError("Hydrogen must not be called"))
        daemon.decision.classify = MagicMock(return_value=("conversation", 0.95, {}))
        res = asyncio.run(daemon.handle_utterance("Explain gravity simply"))
        self.assertEqual(res["engine"], "codex")
        self.assertEqual(res["reply"], "Codex took over.")
        daemon.codex.send_prompt.assert_awaited_once()

    def test_routing_codex_primary_no_hydrogen_and_hot_mic_continuity(self):
        import asyncio
        import tempfile
        from unittest.mock import AsyncMock, MagicMock, patch
        import decision_win
        import gideon_win
        import win_tools

        router = decision_win.WinDecisionRouter()
        self.assertIn("desktop_task", router.criteria)

        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.hot_mic_enabled = True
        daemon.hydrogen.send_prompt = AsyncMock(side_effect=AssertionError("Hydrogen must not be called"))
        daemon.codex.send_prompt = AsyncMock(return_value="Codex reply.")
        daemon.codex._transport = MagicMock()
        daemon.codex._transport.is_alive = True
        daemon.codex._thread_id = "thr-1"

        # 1. conversation -> Codex directly (never Hydrogen, no effort override)
        daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))
        r_conv = asyncio.run(daemon.handle_utterance("Why is the sky blue?"))
        self.assertEqual(r_conv["engine"], "codex")
        daemon.codex.send_prompt.assert_awaited_once()
        self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))
        daemon.hydrogen.send_prompt.assert_not_awaited()

        # 2. web_search -> Codex directly (never Hydrogen, no effort override)
        daemon.codex.send_prompt.reset_mock()
        daemon.decision.classify = MagicMock(return_value=("web_search", 0.99, {}))
        r_web = asyncio.run(daemon.handle_utterance("What is the latest Nvidia stock price?"))
        self.assertEqual(r_web["engine"], "codex")
        daemon.codex.send_prompt.assert_awaited_once()
        self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))
        daemon.hydrogen.send_prompt.assert_not_awaited()

        # 3. screen_context -> Codex directly with screenshot image_paths and default effort
        with tempfile.TemporaryDirectory() as tmpdir:
            shot_file = Path(tmpdir) / "shot.png"
            shot_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            daemon.codex.send_prompt.reset_mock()
            daemon.decision.classify = MagicMock(return_value=("screen_context", 0.99, {}))
            with patch.object(win_tools, "take_screenshot", return_value={"ok": True, "path": str(shot_file)}):
                r_scr = asyncio.run(daemon.handle_utterance("What error is on my screen?"))
            self.assertEqual(r_scr["engine"], "codex")
            self.assertEqual(daemon.codex.send_prompt.await_args.kwargs["image_paths"], [str(shot_file)])
            self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))
            daemon.hydrogen.send_prompt.assert_not_awaited()

        # 4. desktop_task -> Codex directly, never Hydrogen
        daemon.codex.send_prompt.reset_mock()
        daemon.decision.classify = MagicMock(return_value=("desktop_task", 0.99, {}))
        r_desk = asyncio.run(daemon.handle_utterance("Tell me what is in my downloads folder"))
        self.assertEqual(r_desk["engine"], "codex")
        daemon.codex.send_prompt.assert_awaited_once()
        self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))
        daemon.hydrogen.send_prompt.assert_not_awaited()

        # 5. Hot-mic follow-up right after an agentic Codex turn stays on Codex even if classified as conversation
        daemon.codex.send_prompt.reset_mock()
        daemon.decision.classify = MagicMock(return_value=("conversation", 0.90, {}))
        r_follow = asyncio.run(daemon.handle_utterance("Tell me more about the second point"))
        self.assertEqual(r_follow["engine"], "codex")
        self.assertEqual(r_follow["handled_by"], "hot_mic_codex")
        daemon.codex.send_prompt.assert_awaited_once()
        self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))
        daemon.hydrogen.send_prompt.assert_not_awaited()

        # 6. Defensive local-PC regex catches misclassified conversation turns
        daemon._last_engine = "codex"
        daemon._last_codex_was_agentic = False
        daemon.codex.send_prompt.reset_mock()
        daemon.decision.classify = MagicMock(return_value=("conversation", 0.70, {}))
        r_guard = asyncio.run(daemon.handle_utterance("Go to my downloads folder and tell me what I just downloaded"))
        self.assertEqual(r_guard["engine"], "codex")
        daemon.codex.send_prompt.assert_awaited_once()
        self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))
        daemon.hydrogen.send_prompt.assert_not_awaited()

        # 7. agy_status detail stays on Codex
        daemon.codex.send_prompt.reset_mock()
        daemon.decision.classify = MagicMock(return_value=("agy_status", 0.99, {}))
        with patch.object(
            win_tools,
            "get_agy_status",
            return_value={
                "ok": True,
                "state": "running",
                "elapsed_s": 5,
                "last_tool": "edit_file",
                "user_task": "Fixing router",
                "spoken_summary": "Antigravity is running.",
                "recent_activity": ["Edited gideon_win.py"],
            },
        ):
            r_agy = asyncio.run(daemon.handle_utterance("What is Antigravity doing right now?"))
        self.assertEqual(r_agy["engine"], "codex")
        daemon.codex.send_prompt.assert_awaited_once()
        daemon.hydrogen.send_prompt.assert_not_awaited()

        # 8. handle_dismiss clears Hydrogen history and shuts down Codex/Agy
        daemon.hydrogen._history = [{"role": "user", "parts": [{"text": "hi"}]}]
        daemon.codex.shutdown = AsyncMock()
        daemon.agy.shutdown = AsyncMock()
        asyncio.run(daemon.handle_dismiss(play_clip=False))
        self.assertEqual(daemon.hydrogen._history, [])
        daemon.codex.shutdown.assert_awaited_once()


class TestWinHotkeyListener(unittest.TestCase):
    def test_parse_keyboard_spec_variants(self):
        import gideon_win

        self.assertEqual(gideon_win._parse_keyboard_spec("alt+space"), ({"alt"}, 0x20))
        self.assertEqual(gideon_win._parse_keyboard_spec("ctrl+alt+space"), ({"ctrl", "alt"}, 0x20))
        self.assertEqual(gideon_win._parse_keyboard_spec("ralt"), (set(), 0xA5))
        self.assertEqual(gideon_win._parse_keyboard_spec("right_alt"), (set(), 0xA5))
        self.assertEqual(gideon_win._parse_keyboard_spec("rctrl"), (set(), 0xA3))
        self.assertEqual(gideon_win._parse_keyboard_spec("lalt+space"), ({"lalt"}, 0x20))
        self.assertEqual(gideon_win._parse_keyboard_spec("alt"), ({"alt"}, 0x20))

    def test_ralt_solo_swallows_right_alt_and_leaves_left_alt_space_alone(self):
        import gideon_win

        listener = gideon_win.WinHotkeyListener("ralt", lambda: None, lambda _h: None)

        # Left Alt + Space passes through untouched for Flux Launcher
        self.assertIsNone(listener._handle_key_event(0xA4, True, False, flags=0x20))
        self.assertIsNone(listener._handle_key_event(0x20, True, False, flags=0x20))
        self.assertIsNone(listener._handle_key_event(0x20, False, True, flags=0x20))
        self.assertIsNone(listener._handle_key_event(0xA4, False, True, flags=0x00))
        self.assertTrue(listener._cb_queue.empty())

        # Right Alt down, repeat, up: single press/release, all swallowed
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)

        ev1 = listener._cb_queue.get_nowait()
        ev2 = listener._cb_queue.get_nowait()
        self.assertEqual(ev1, ("press", None))
        self.assertEqual(ev2[0], "release")
        self.assertTrue(listener._cb_queue.empty())

    def test_lalt_modifier_ignores_right_alt(self):
        import gideon_win

        listener = gideon_win.WinHotkeyListener("lalt+space", lambda: None, lambda _h: None)

        # Even if _LLKHF_ALTDOWN is set, Right Alt (0xA5) does not satisfy lalt
        self.assertIsNone(listener._handle_key_event(0xA5, True, False, flags=0x21))
        self.assertIsNone(listener._handle_key_event(0x20, True, False, flags=0x20))
        self.assertIsNone(listener._handle_key_event(0x20, False, True, flags=0x00))
        self.assertIsNone(listener._handle_key_event(0xA5, False, True, flags=0x81))
        self.assertTrue(listener._cb_queue.empty())

        # Left Alt (0xA4) + Space triggers and swallows Space down/up
        self.assertIsNone(listener._handle_key_event(0xA4, True, False, flags=0x20))
        self.assertEqual(listener._handle_key_event(0x20, True, False, flags=0x20), 1)
        self.assertIsNone(listener._handle_key_event(0xA4, False, True, flags=0x00))
        self.assertEqual(listener._handle_key_event(0x20, False, True, flags=0x00), 1)
        self.assertEqual(listener._cb_queue.get_nowait(), ("press", None))
        self.assertEqual(listener._cb_queue.get_nowait()[0], "release")


if __name__ == "__main__":
    unittest.main(verbosity=2)
