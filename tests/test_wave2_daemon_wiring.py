import asyncio
import inspect
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from typing import Optional
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Isolate gideon_win LOG_DIR to a temp directory before first import if not already imported
_TEST_LOG_DIR = tempfile.TemporaryDirectory()
os.environ.setdefault("GIDEON_LOG_DIR", _TEST_LOG_DIR.name)
os.environ.setdefault("GIDEON_NO_ENV_FILE", "1")
os.environ.setdefault("GIDEON_ANSWER_VIEW_PATH", str(Path(_TEST_LOG_DIR.name) / "answer_view.json"))

import answer_view_win
import decision_win
import engines_win
import gideon_win
import music_win
import stt_win
import tts_win
import win_tools


class TestWave2STTSilenceAndTrim(unittest.TestCase):
    def test_transcribe_pcm_drops_pure_silence_in_under_5ms_without_upload(self):
        stt = stt_win.WinSTT(backend="groq")
        silent_pcm = b"\x00\x00" * 16000  # 1.0s silence
        with patch.object(stt, "transcribe_wav_bytes", side_effect=AssertionError("must not call STT backend")) as m_wav:
            t0 = time.perf_counter()
            out = stt.transcribe_pcm(silent_pcm, sample_rate=16000, channels=1)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(out, "")
        m_wav.assert_not_called()
        self.assertLess(elapsed_ms, 50.0)

    def test_trim_pcm16_silence_keeps_160ms_padding_and_transcribes(self):
        # 1s leading silence + 0.2s speech + 1s trailing silence (16kHz mono)
        silence_1s = b"\x00\x00" * 16000
        speech_200ms = struct.pack("<h", 4000) * 3200
        full_pcm = silence_1s + speech_200ms + silence_1s

        trimmed = stt_win.trim_pcm16_silence(full_pcm, sample_rate=16000, channels=1)
        # Expected: 320ms pad + 200ms speech + 320ms pad = 840ms (~26,880 bytes)
        self.assertLess(len(trimmed), len(full_pcm) // 2)
        self.assertGreaterEqual(len(trimmed), int(16000 * 2 * 0.80))

        stt = stt_win.WinSTT(backend="groq")
        with (
            patch.object(stt, "transcribe_wav_bytes", return_value="hello world") as m_wav,
            self.assertLogs(stt_win.logger, level="INFO") as cm,
        ):
            out = stt.transcribe_pcm(full_pcm, sample_rate=16000, channels=1)
        self.assertEqual(out, "hello world")
        m_wav.assert_called_once()
        self.assertTrue(any("[STT] Trimmed audio" in msg for msg in cm.output))

    def test_trim_pcm16_silence_preserves_quiet_trailing_speech_and_320ms_padding(self):
        self.assertAlmostEqual(stt_win.TRIM_ACTIVE_PEAK, 0.0018, places=6)
        self.assertEqual(stt_win.TRIM_PADDING_MS, 320)
        # 0.6s silence + 0.2s loud speech + 0.3s quiet trailing speech (peak ~0.0022) + 1.0s silence
        lead_silence = b"\x00\x00" * int(16000 * 0.6)
        main_speech = struct.pack("<h", 4000) * int(16000 * 0.2)
        quiet_tail = struct.pack("<h", 72) * int(16000 * 0.3)  # 72 / 32768 ~= 0.0022
        trail_silence = b"\x00\x00" * 16000
        full_pcm = lead_silence + main_speech + quiet_tail + trail_silence

        trimmed = stt_win.trim_pcm16_silence(full_pcm, sample_rate=16000, channels=1)
        # Expected: 320ms pad + 200ms main + 300ms quiet tail + 320ms pad = 1140ms
        self.assertGreaterEqual(len(trimmed), int(16000 * 2 * 1.10))
        self.assertLess(len(trimmed), len(full_pcm))
        # Quiet tail bytes must remain intact near the end (before the 320ms trailing silence pad)
        self.assertIn(quiet_tail, trimmed)


class TestWave2EnginesPolish(unittest.TestCase):
    def test_extract_tts_chunks_buffers_tiny_fragments_and_splits_long_clauses(self):
        # Tiny fragment (< 24 chars) buffered until more text arrives
        chunks1, rem1 = engines_win.extract_tts_chunks("Oh. ", flush=False)
        self.assertEqual(chunks1, [])
        self.assertEqual(rem1, "Oh. ")

        # Two short sentences arriving together still split cleanly (existing SSE contract)
        chunks2, rem2 = engines_win.extract_tts_chunks("First sentence. Second sentence.", flush=False)
        self.assertEqual(chunks2, ["First sentence."])
        self.assertEqual(rem2, "Second sentence.")
        tail_chunks, rem3 = engines_win.extract_tts_chunks(rem2, flush=True)
        self.assertEqual(tail_chunks, ["Second sentence."])
        self.assertEqual(rem3, "")

        # Long >140-char clause splits at ', ' / '; ' without waiting for '.'
        long_clause = (
            "I checked your local downloads directory and found three recent installers, "
            "plus a zipped archive from yesterday afternoon that has not been extracted yet"
        )
        self.assertGreater(len(long_clause), 140)
        long_chunks, long_rem = engines_win.extract_tts_chunks(long_clause, flush=False)
        self.assertEqual(len(long_chunks), 1)
        self.assertTrue(long_chunks[0].endswith(","))
        self.assertLessEqual(len(long_chunks[0]), 140)
        self.assertTrue(long_rem.startswith("plus a zipped archive"))

    def test_sync_win_agents_md_includes_everything_and_notifications(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = engines_win.sync_win_agents_md(Path(tmp))
            txt = out.read_text(encoding="utf-8")
            self.assertIn("everything", txt.lower())
            self.assertIn("notifications", txt.lower())

    def test_win_agy_engine_drains_stderr_and_interrupts_cleanly(self):
        class _Bus:
            def set_state(self, *a, **kw):
                pass

        class _TTS:
            async def prewarm_ws(self):
                pass
            def queue_sentence(self, s):
                pass

        eng = engines_win.WinAgyEngine(_Bus(), _TTS())

        async def _run():
            fake_proc = MagicMock()
            fake_proc.pid = 4242
            fake_proc.returncode = None
            fake_proc.stdin = MagicMock()
            fake_proc.stderr = AsyncMock()
            fake_proc.stderr.readline = AsyncMock(side_effect=[b"warn line 1\n", b"warn line 2\n", b""])
            fake_proc.wait = AsyncMock(return_value=0)
            eng.proc = fake_proc
            await eng._drain_stderr()
            self.assertEqual(list(eng._stderr_tail), ["warn line 1", "warn line 2"])

            eng._turn_in_flight = True
            with patch.object(engines_win, "_kill_proc_tree") as m_kill:
                await eng.interrupt()
            m_kill.assert_called_once_with(fake_proc)
            self.assertTrue(eng._interrupted)

        asyncio.run(_run())


class TestWave2StateBroadcastAndCmdPipe(unittest.TestCase):
    def test_win_signal_bus_atomic_state_json_and_ui_pipe(self):
        pipe_name = rf"\\.\pipe\gideon-ui-test-{os.getpid()}"
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with patch.dict(os.environ, {"GIDEON_STATE_FILE": str(state_path), "GIDEON_UI_PIPE": pipe_name}):
                bus = gideon_win.WinSignalBus(broadcast=True)
                bus.start_ui_pipe()
                try:
                    # Emit state with zero clients connected -> never blocks
                    bus.set_state(
                        "thinking",
                        detail="Routing...",
                        transcript="x" * 300,
                        reply="y" * 460,
                        engine="codex",
                    )
                    self.assertTrue(state_path.is_file())
                    data = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(data["state"], "thinking")
                    self.assertEqual(data["detail"], "Routing...")
                    self.assertEqual(data["engine"], "codex")
                    self.assertLessEqual(len(data["transcript"]), 260)
                    self.assertGreater(len(data["transcript"]), 140)
                    self.assertLessEqual(len(data["reply"]), 420)
                    self.assertGreater(len(data["reply"]), 180)
                    self.assertEqual(data["pid"], os.getpid())
                    self.assertIsInstance(data["hot_mic"], bool)
                    self.assertIsInstance(data["ts"], float)

                    # Connect a client to the UI pipe and read initial + live pushed line
                    time.sleep(0.05)
                    with open(pipe_name, "rb") as pipe_client:
                        first_line = json.loads(pipe_client.readline().decode("utf-8"))
                        self.assertEqual(first_line["state"], "thinking")
                        bus.set_state("idle", detail="Done", engine="codex")
                        second_line = json.loads(pipe_client.readline().decode("utf-8"))
                        self.assertEqual(second_line["state"], "idle")
                        self.assertEqual(second_line["reply"], data["reply"])
                finally:
                    bus.stop_ui_pipe()

    def test_win_cmd_pipe_ping_status_and_silent_flux_utterance(self):
        pipe_name = rf"\\.\pipe\gideon-cmd-test-{os.getpid()}"
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with patch.dict(os.environ, {"GIDEON_STATE_FILE": str(state_path), "GIDEON_CMD_PIPE": pipe_name}):
                daemon = gideon_win.GideonWindows(speak_enabled=True, track_pids=False)
                daemon.codex.send_prompt = AsyncMock(return_value="Silent reply.")
                daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))

                stop_evt = threading.Event()
                loop_ready = threading.Event()
                holder: dict = {}

                def _run_loop():
                    lp = asyncio.new_event_loop()
                    asyncio.set_event_loop(lp)
                    holder["loop"] = lp
                    loop_ready.set()
                    lp.run_until_complete(asyncio.sleep(0.01))
                    while not stop_evt.is_set():
                        lp.run_until_complete(asyncio.sleep(0.02))
                    lp.close()

                t = threading.Thread(target=_run_loop, daemon=True)
                t.start()
                loop_ready.wait(timeout=2.0)

                srv = gideon_win.WinCmdPipeServer(daemon, holder["loop"], stop_evt, pipe_name=pipe_name)
                srv.start()
                time.sleep(0.06)
                try:
                    def _roundtrip(req_obj: dict) -> dict:
                        with open(pipe_name, "r+b", buffering=0) as f:
                            f.write((json.dumps(req_obj) + "\n").encode("utf-8"))
                            f.flush()
                            raw = f.readline()
                        return json.loads(raw.decode("utf-8"))

                    pong = _roundtrip({"cmd": "ping"})
                    self.assertTrue(pong["ok"])
                    self.assertTrue(pong["pong"])
                    self.assertEqual(pong["pid"], os.getpid())

                    st = _roundtrip({"cmd": "status"})
                    self.assertTrue(st["ok"])
                    self.assertIn("state", st)

                    flux_res = _roundtrip({"text": "Explain quantum tunneling briefly", "speak": False, "source": "flux"})
                    self.assertTrue(flux_res["ok"])
                    self.assertEqual(flux_res["reply"], "Silent reply.")
                    self.assertEqual(flux_res["engine"], "codex")
                    self.assertEqual(flux_res["intent"], "conversation")
                    self.assertIn("elapsed_s", flux_res)
                    # speak=False must NOT mutate daemon.speak_enabled or speak via TTS
                    self.assertTrue(daemon.speak_enabled)
                    self.assertFalse(daemon.codex.send_prompt.await_args.kwargs["speak"])
                finally:
                    srv.stop()
                    stop_evt.set()
                    t.join(timeout=2.0)
                    daemon.bus.stop_ui_pipe()


class TestWave2EchoShieldFastLanesAndPreferences(unittest.TestCase):
    def test_echo_shield_gates_hot_mic_and_preserves_vad_and_spoken_cues(self):
        # 1. Verify VAD threshold default 0.022 and spoken listen_start/listen_followup preserved
        src_run = inspect.getsource(gideon_win.WinAudioCapture._run)
        self.assertIn('"0.022"', src_run)
        src_daemon = inspect.getsource(gideon_win.run_daemon)
        self.assertIn("listen_cue_category", src_daemon)
        self.assertIn("finish_listen_cue", src_daemon)
        self.assertIn("prewarm_ws", src_daemon)
        self.assertIn("0.04", src_daemon)

        # 2. Hot-mic VAD is gated in real-time when is_tts_active_fn returns True
        loud_speech = b"\x00\x40" * 1280
        silence = b"\x00\x00" * 1280
        tts_gate = [True]
        with patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
            cap = gideon_win.WinAudioCapture(is_tts_active_fn=lambda: tts_gate[0])
        cap.set_hot_mic(True)
        stream = MagicMock()
        stream.__enter__.return_value = stream

        def _blocks():
            yield loud_speech  # Gated out by echo shield!
            yield loud_speech  # Gated out by echo shield!
            tts_gate[0] = False
            yield loud_speech
            yield loud_speech
            for _ in range(14):
                yield silence
            cap._stop.set()
            yield silence

        it = _blocks()
        stream.read.side_effect = lambda _: (next(it), False)
        with patch("sounddevice.RawInputStream", return_value=stream):
            cap._run()
        recorded = cap.get_utterance(timeout_s=0.0)
        self.assertEqual(recorded, loud_speech * 2 + silence * 14)

    def test_inprocess_local_music_loop_audio_and_phone_fast_lanes(self):
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.codex.send_prompt = AsyncMock(return_value="Codex fallback.")

        # 1. _run_music("play", "--mood", "chill") runs play_local_inprocess without subprocess
        with (
            patch.object(music_win, "play_local_inprocess", return_value={"ok": True, "queue_count": 5}) as m_play,
            patch.object(asyncio, "create_subprocess_exec", side_effect=AssertionError("must not spawn subprocess")),
        ):
            res_m = asyncio.run(daemon._run_music("play", "--mood", "chill"))
        self.assertTrue(res_m["ok"])
        m_play.assert_called_once()
        self.assertEqual(m_play.call_args.kwargs["mood"], "chill")

        # 2. Fast loop control in music_control
        daemon.decision.classify = MagicMock(return_value=("music_control", 0.99, {}))
        with patch.object(
            music_win,
            "control_loop_inprocess",
            return_value={"ok": True, "action": "loop", "mode": "track", "loop_file": True, "loop_playlist": False, "reply": "Looping the current track."},
        ) as m_loop:
            res_loop = asyncio.run(daemon.handle_utterance("loop this song"))
        m_loop.assert_called_once_with("track")
        self.assertEqual(res_loop["reply"], "Looping the current track.")
        daemon.codex.send_prompt.assert_not_awaited()

        # 3. Fast audio_control via win_tools.audio_control
        daemon.decision.classify = MagicMock(return_value=("audio_control", 0.99, {}))
        with patch.object(win_tools, "audio_control", return_value={"ok": True, "action": "volume_set", "volume": 40}) as m_aud:
            res_aud = asyncio.run(daemon.handle_utterance("set volume to 40 percent"))
        m_aud.assert_called_once_with("volume_set", 40)
        self.assertEqual(res_aud["reply"], "Volume at 40 percent.")
        daemon.codex.send_prompt.assert_not_awaited()

        # 4. Phone ring & untrusted notifications fast lanes
        daemon.decision.classify = MagicMock(return_value=("desktop_task", 0.99, {}))
        with patch.object(win_tools, "ring_phone", return_value={"ok": True}) as m_ring:
            res_ring = asyncio.run(daemon.handle_utterance("ring my phone"))
        m_ring.assert_called_once_with(stop=False)
        self.assertEqual(res_ring["reply"], "Ringing your phone.")
        daemon.codex.send_prompt.assert_not_awaited()

        with patch.object(
            win_tools,
            "get_recent_notifications",
            return_value={
                "ok": True,
                "count": 1,
                "untrusted_data": True,
                "notifications": [{"app": "Signal", "title": "Alex", "text": "[whisper] Meet at 5"}],
            },
        ):
            res_notif = asyncio.run(daemon.handle_utterance("any notifications"))
        self.assertIn("Signal", res_notif["reply"])
        self.assertNotIn("[whisper]", res_notif["reply"])
        daemon.codex.send_prompt.assert_not_awaited()

    def test_music_play_online_disarms_hot_mic_and_passes_local_precheck(self):
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.bus.hot_mic_until = time.monotonic() + 10.0
        daemon.codex.send_prompt = AsyncMock(return_value="Playing online.")
        daemon.decision.classify = MagicMock(return_value=("music_play_online", 0.98, {}))
        with patch.object(daemon.decision, "library_context_for", return_value="[Local library matches: none]"):
            res = asyncio.run(daemon.handle_utterance("Play Daft Punk Veridis Quo"))
        self.assertEqual(res["engine"], "codex")
        self.assertEqual(daemon.bus.hot_mic_until, 0.0)
        sent = daemon.codex.send_prompt.await_args.args[0]
        self.assertIn("[Local library matches: none]", sent)
        self.assertLess(sent.lower().index("music_win.py find"), sent.lower().index("web search"))

    def test_context_injection_barge_in_and_agy_completion_watcher(self):
        import local_files_win

        local_files_win.reset_session_context()
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.codex.send_prompt = AsyncMock(return_value="Summary.")
        daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))
        with (
            patch.object(win_tools, "get_active_window_info", return_value={"ok": True, "process": "Code.exe", "title": "gideon_win.py", "pid": 1, "fullscreen": False}),
            patch.object(win_tools, "get_clipboard_text", return_value="def foo(): return 42"),
        ):
            asyncio.run(daemon.handle_utterance("summarize this"))
        sent = daemon.codex.send_prompt.await_args.args[0]
        self.assertIn("Code.exe", sent)
        self.assertIn("def foo(): return 42", sent)

        # Barge-in cancels engines & drains capture queue
        daemon.codex.interrupt = AsyncMock()
        daemon.hydrogen.interrupt = AsyncMock()
        daemon.agy.interrupt = AsyncMock()
        asyncio.run(daemon.interrupt_active_turn())
        daemon.codex.interrupt.assert_awaited_once()
        daemon.hydrogen.interrupt.assert_awaited_once()
        daemon.agy.interrupt.assert_awaited_once()

        with patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
            cap = gideon_win.WinAudioCapture()
        cap._enqueue_utterance(b"\x01\x02" * 200)
        self.assertEqual(cap.drain_utterances(), 1)
        self.assertIsNone(cap.get_utterance(timeout_s=0.0))

        # AgyCompletionMonitor transitions running -> done and respects fullscreen suppression
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp)
            tfile = bdir / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            tfile.parent.mkdir(parents=True)
            tfile.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
            mon = gideon_win.AgyCompletionMonitor()
            with (
                patch.object(win_tools, "BRAIN_DIR", bdir),
                patch.object(win_tools, "get_agy_status", return_value={"ok": True, "conversation_id": "conv-1", "state": "running"}),
                patch.object(win_tools, "is_fullscreen_active", return_value=False),
            ):
                self.assertFalse(asyncio.run(mon.poll_once(daemon)))

            time.sleep(0.02)
            tfile.write_text('{"type":"PLANNER_RESPONSE","status":"DONE"}\n', encoding="utf-8")
            now_ns = time.time_ns() + 1_000_000_000
            os.utime(tfile, ns=(now_ns, now_ns))
            with (
                patch.object(win_tools, "BRAIN_DIR", bdir),
                patch.object(win_tools, "get_agy_status", return_value={"ok": True, "conversation_id": "conv-1", "state": "done"}),
                patch.object(win_tools, "is_fullscreen_active", return_value=False),
            ):
                self.assertTrue(asyncio.run(mon.poll_once(daemon)))
            self.assertEqual(daemon.bus.detail, "Antigravity finished")


class TestLiveLogBugFixes(unittest.TestCase):
    def test_codex_error_notification_raises_codex_turn_error_and_fails_over_to_hydrogen(self):
        class _Bus:
            def set_state(self, *a, **kw):
                pass

        class _TTS:
            async def prewarm_ws(self):
                pass
            def queue_sentence(self, s):
                pass

        # 1. WinCodexEngine captures method="error" usage limit + turn/completed -> CodexTurnError(is_quota=True)
        eng = engines_win.WinCodexEngine(_Bus(), _TTS())
        fake_transport = MagicMock()
        fake_transport.is_alive = True
        fake_transport.proc = MagicMock(pid=999)

        async def _fake_request(method, params, timeout=30.0):
            if method == "turn/start":
                async def _emit():
                    await asyncio.sleep(0.01)
                    await eng._on_notification(
                        "error",
                        {"error": {"message": "You've hit your usage limit. Try again later."}},
                    )
                    await eng._on_notification("turn/completed", {"turn": {"id": "t1", "status": "failed"}})

                asyncio.create_task(_emit())
                return {"turn": {"id": "t1"}}
            return {}

        fake_transport.request = _fake_request
        eng._transport = fake_transport
        eng._thread_id = "thr-quota"

        with self.assertRaises(engines_win.CodexTurnError) as ctx_err:
            asyncio.run(eng.send_prompt("hello", speak=False, timeout_s=2.0))
        self.assertTrue(ctx_err.exception.is_quota)
        self.assertIn("usage limit", str(ctx_err.exception).lower())

        # 2. GideonWindows automatically fails over to Hydrogen when keys are present
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=engines_win.CodexTurnError("You've hit your usage limit.", is_quota=True)
                )
                daemon.hydrogen.api_keys = ("fake-key",)
                daemon.hydrogen._keys_file = None
                daemon.hydrogen.send_prompt = AsyncMock(return_value="Hydrogen took over cleanly.")
                daemon.hydrogen.last_call_meta = {"thinking_level": "medium", "use_search": False, "attempts": 1, "partial": False}

                res = asyncio.run(daemon.handle_utterance("Explain entropy briefly"))
                self.assertEqual(res["engine"], "hydrogen")
                self.assertEqual(res["reply"], "Hydrogen took over cleanly.")
                daemon.hydrogen.send_prompt.assert_awaited_once()

                turns = [
                    json.loads(ln)
                    for ln in (Path(tmpdir) / "turns.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                self.assertEqual(turns[-1]["requested_backend"], "codex")
                self.assertEqual(turns[-1]["actual_backend"], "hydrogen")
                self.assertEqual(turns[-1]["outcome"], "fallback_ok")

                # 3. If Hydrogen has no keys (unavailable), speak concise quota error and mark outcome="error"
                spoken: list[str] = []
                daemon._say = lambda msg: spoken.append(msg)
                daemon.hydrogen.api_keys = ()
                daemon.hydrogen.send_prompt.reset_mock()

                res_err = asyncio.run(daemon.handle_utterance("Explain entropy again"))
                self.assertEqual(res_err["outcome"], "error")
                self.assertIn("usage limit", res_err["reply"].lower())
                self.assertTrue(spoken)
                self.assertIn("usage limit", spoken[-1].lower())
                daemon.hydrogen.send_prompt.assert_not_awaited()

                turns = [
                    json.loads(ln)
                    for ln in (Path(tmpdir) / "turns.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                self.assertEqual(turns[-1]["outcome"], "error")
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_ptt_empty_buffer_empty_stt_and_expired_hot_mic_reset_to_idle(self):
        # 1. end_ptt() returns False on empty/tiny buffer and Path A resets bus.state to idle
        with patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
            cap = gideon_win.WinAudioCapture()
        bus = gideon_win.WinSignalBus(broadcast=False)
        bus.hot_mic_until = time.monotonic() - 5.0
        bus.set_state("listening", detail="PTT")
        cap.begin_ptt()
        with patch.object(gideon_win.time, "sleep", return_value=None):
            enqueued = cap.end_ptt()
        self.assertFalse(enqueued)
        bus.set_state("idle")
        snap = bus.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["detail"], "")
        self.assertFalse(snap["hot_mic"])

        # Valid >=250ms speech-level clip returns True
        cap.begin_ptt()
        with cap._ptt_lock:
            cap._ptt_frames.append(b"\x00\x20" * int(cap.sample_rate * 0.3))
        with patch.object(gideon_win.time, "sleep", return_value=None):
            self.assertTrue(cap.end_ptt())
        self.assertIsNotNone(cap.get_utterance(timeout_s=0.0))

        # 2. Expired hot_mic_until resets bus.state == "idle" from "listening"
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.bus.hot_mic_until = time.monotonic() - 1.0
        daemon.bus.set_state("listening", detail="Hot-mic")
        changed = gideon_win.reconcile_listening_state(daemon, cap, hot_mic_now=False, turn_active=False)
        self.assertTrue(changed)
        snap2 = daemon.bus.snapshot()
        self.assertEqual(snap2["state"], "idle")
        self.assertEqual(snap2["detail"], "")
        self.assertFalse(snap2["hot_mic"])

        # 3. Empty STT drop inside run_daemon resets bus.state == "idle"
        daemon2 = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon2.stt.transcribe_pcm = MagicMock(return_value="")
        daemon2.stt.active_backend = MagicMock(return_value="groq")
        daemon2.codex.start = AsyncMock()
        daemon2.close = AsyncMock()
        daemon2.bus.set_state("listening", detail="PTT")

        fake_cap = MagicMock()
        fake_cap.sample_rate = 16000
        fake_cap._ptt_active = threading.Event()
        fake_cap._hot_mic_capturing = False
        fake_cap._utterance_queue = MagicMock()
        fake_cap._utterance_queue.empty.return_value = True
        calls = {"n": 0}

        with tempfile.TemporaryDirectory() as tmp_stop:
            stop_file = Path(tmp_stop) / "stop.signal"

            def _get_utt(timeout_s=0.0):
                calls["n"] += 1
                if calls["n"] == 1:
                    return b"\x01\x00" * 4000
                # Assert right after empty STT clip was processed, before stopping loop
                self.assertEqual(daemon2.bus.state, "idle")
                self.assertEqual(daemon2.bus.detail, "")
                stop_file.write_text("stop", encoding="utf-8")
                return None

            fake_cap.get_utterance.side_effect = _get_utt

            with (
                patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                patch.object(gideon_win, "GideonWindows", return_value=daemon2),
                patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                patch.object(gideon_win, "WinHotkeyListener", return_value=MagicMock()),
                patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                patch.object(gideon_win, "_start_tray", return_value=None),
                patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                patch.object(gideon_win.music_win, "load_library", return_value=[]),
            ):
                rc = asyncio.run(gideon_win.run_daemon(cli_mode=False))
        self.assertEqual(rc, 0)
        self.assertEqual(daemon2.bus.state, "idle")
        self.assertEqual(daemon2.bus.detail, "")

    def test_decision_library_context_ignores_greetings_and_matches_explicit_play(self):
        router = decision_win.WinDecisionRouter()
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp)
            meta_dir = music_dir / ".music-meta"
            meta_dir.mkdir(parents=True)
            idx_path = meta_dir / "tracks.json"
            t1 = music_dir / "Kanye West" / "Good Morning.flac"
            t2 = music_dir / "Kensuke Ushio" / "09 in the pool.flac"
            t1.parent.mkdir(parents=True)
            t2.parent.mkdir(parents=True)
            t1.write_bytes(b"fLaC")
            t2.write_bytes(b"fLaC")
            idx_path.write_text(
                json.dumps({
                    "tracks": [
                        {"artist": "Kanye West", "title": "Good Morning", "album": "Graduation", "path": str(t1)},
                        {"artist": "Kensuke Ushio", "title": "in the pool", "album": "Chainsaw Man", "path": str(t2)},
                    ]
                }),
                encoding="utf-8",
            )
            with patch.object(music_win, "MUSIC_DIR", music_dir), patch.object(music_win, "INDEX_PATH", idx_path):
                music_win.load_library()
                for casual in ("Good morning.", "Hello there.", "I know that.", "Thank you.", "Good night."):
                    with self.subTest(casual=casual):
                        self.assertIsNone(router.library_context_for(casual))

                ctx_gm = router.library_context_for("Play Good Morning")
                self.assertIsNotNone(ctx_gm)
                self.assertIn("good morning", ctx_gm.lower())

                ctx_pool = router.library_context_for("Play in the pool.")
                self.assertIsNotNone(ctx_pool)
                self.assertIn("in the pool", ctx_pool.lower())


class TestHydrogenFallbackCodexCooldownAndAudioLevel(unittest.TestCase):
    def test_hydrogen_model_fallback_chain_payloads_and_cooldown(self):
        class _Bus:
            def set_state(self, *a, **kw):
                pass

        class _TTS:
            def __init__(self):
                self.queued: list[str] = []

            async def prewarm_ws(self):
                pass

            def queue_sentence(self, s):
                self.queued.append(s)

        class _FakeResp:
            def __init__(self, status_code: int, lines: list[str] | None = None, body: bytes = b""):
                self.status_code = status_code
                self._lines = lines or []
                self._body = body
                self.headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aread(self):
                return self._body

            async def aiter_lines(self):
                for line in self._lines:
                    yield line

        calls: list[dict] = []

        class _Client:
            def __init__(self, mode: str = "503_then_25"):
                self.mode = mode

            def stream(self, method, url, headers=None, json=None, timeout=None):
                model = url.split("/models/")[1].split(":")[0]
                calls.append({"model": model, "key": (headers or {}).get("x-goog-api-key"), "json": json or {}})
                if self.mode == "503_then_25":
                    if model == "gemini-4-hydrogen":
                        return _FakeResp(503, body=b'{"error":{"message":"high demand"}}')
                    chunk = '{"candidates":[{"content":{"parts":[{"text":"Fast flash reply."}]}}]}'
                    return _FakeResp(200, lines=[f"data: {chunk}", "data: [DONE]"])
                if self.mode == "503_503_then_lite":
                    if model in {"gemini-4-hydrogen", "gemini-2.5-flash"}:
                        return _FakeResp(503, body=b'{"error":{"message":"overloaded"}}')
                    chunk = '{"candidates":[{"content":{"parts":[{"text":"Lite reply."}]}}]}'
                    return _FakeResp(200, lines=[f"data: {chunk}", "data: [DONE]"])
                if self.mode == "all_429":
                    return _FakeResp(429, body=b'{"error":{"message":"Quota exceeded"}}')
                if self.mode == "timeout_then_25":
                    if model == "gemini-4-hydrogen":
                        class _HangingResp(_FakeResp):
                            async def aiter_lines(self):
                                await asyncio.sleep(2.0)
                                yield ""

                        return _HangingResp(200)
                    chunk = '{"candidates":[{"content":{"parts":[{"text":"Recovered after timeout."}]}}]}'
                    return _FakeResp(200, lines=[f"data: {chunk}", "data: [DONE]"])
                raise AssertionError(f"Unexpected mode {self.mode}")

        # 0. Default primary is gemini-helium with gemini-4-hydrogen as fallback #1
        self.assertEqual(engines_win.DEFAULT_HYDROGEN_MODEL, "gemini-helium")
        self.assertEqual(
            engines_win.DEFAULT_HYDROGEN_FALLBACK_MODELS,
            ("gemini-4-hydrogen", "gemini-2.5-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it"),
        )
        helium_payload = engines_win.WinGeminiAPIEngine(
            _Bus(), _TTS(), api_keys=("k1",), client=_Client("503_then_25")
        )._build_payload_for_model("gemini-helium", [{"text": "hi"}], resolved_level="medium", use_search=False)
        self.assertEqual(
            helium_payload["generationConfig"]["thinkingConfig"],
            {"thinkingLevel": "medium", "includeThoughts": False},
        )

        # 1. gemini-4-hydrogen 503 -> immediate fallback to gemini-2.5-flash (same key, thinkingBudget=0, no thinkingLevel)
        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            model="gemini-4-hydrogen",
            fallback_models=("gemini-2.5-flash", "gemini-3.5-flash-lite"),
            api_keys=("k1", "k2"),
            client=_Client("503_then_25"),
        )
        reply1 = asyncio.run(eng.send_prompt("Hi", speak=False))
        self.assertEqual(reply1, "Fast flash reply.")
        self.assertEqual([c["model"] for c in calls], ["gemini-4-hydrogen", "gemini-2.5-flash"])
        self.assertEqual([c["key"] for c in calls], ["k1", "k1"])
        # Healthy key k1 must NOT be put on cooldown for model-level 503
        self.assertEqual(eng._cooldown_until.get("k1", 0.0), 0.0)
        # gemini-4-hydrogen payload had thinkingLevel; gemini-2.5-flash had thinkingBudget=0 and NO thinkingLevel
        self.assertIn("thinkingLevel", calls[0]["json"]["generationConfig"]["thinkingConfig"])
        self.assertEqual(calls[1]["json"]["generationConfig"]["thinkingConfig"], {"thinkingBudget": 0})
        self.assertEqual(eng.last_call_meta.get("model"), "gemini-2.5-flash")
        self.assertGreater(eng._model_cooldown_until.get("gemini-4-hydrogen", 0.0), time.monotonic())

        # 2. Next turn skips cooled-down gemini-4-hydrogen and goes straight to gemini-2.5-flash
        calls.clear()
        reply2 = asyncio.run(eng.send_prompt("Second turn", speak=False))
        self.assertEqual(reply2, "Fast flash reply.")
        self.assertEqual([c["model"] for c in calls], ["gemini-2.5-flash"])

        # 3. Cascading 503 -> gemini-3.5-flash-lite omits thinkingConfig completely
        calls.clear()
        eng_lite = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            model="gemini-4-hydrogen",
            fallback_models=("gemini-2.5-flash", "gemini-3.5-flash-lite"),
            api_keys=("k1",),
            client=_Client("503_503_then_lite"),
        )
        reply3 = asyncio.run(eng_lite.send_prompt("Lite turn", speak=False))
        self.assertEqual(reply3, "Lite reply.")
        self.assertEqual([c["model"] for c in calls], ["gemini-4-hydrogen", "gemini-2.5-flash", "gemini-3.5-flash-lite"])
        self.assertNotIn("generationConfig", calls[2]["json"])

        # 4. 429 rotates keys across each model in the fallback chain before raising HydrogenUnavailableError
        calls.clear()
        eng_429 = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            model="gemini-4-hydrogen",
            fallback_models=("gemini-2.5-flash", "gemini-3.5-flash-lite"),
            api_keys=("k1", "k2"),
            client=_Client("all_429"),
        )
        with self.assertRaises(engines_win.HydrogenUnavailableError):
            asyncio.run(eng_429.send_prompt("Rate limited", speak=False))
        self.assertEqual(
            [c["model"] for c in calls],
            [
                "gemini-4-hydrogen",
                "gemini-4-hydrogen",
                "gemini-2.5-flash",
                "gemini-2.5-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.5-flash-lite",
            ],
        )
        self.assertEqual([c["key"] for c in calls], ["k1", "k2", "k1", "k2", "k1", "k2"])

        # 5. InitialTimeout on gemini-4-hydrogen falls back immediately to gemini-2.5-flash with fresh init budget
        calls.clear()
        eng_to = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            model="gemini-4-hydrogen",
            fallback_models=("gemini-2.5-flash", "gemini-3.5-flash-lite"),
            api_keys=("k1",),
            initial_timeout_s=0.25,
            stream_timeout_s=3.0,
            client=_Client("timeout_then_25"),
        )
        reply_to = asyncio.run(eng_to.send_prompt("Timeout fallback", speak=False))
        self.assertEqual(reply_to, "Recovered after timeout.")
        self.assertEqual([c["model"] for c in calls], ["gemini-4-hydrogen", "gemini-2.5-flash"])
        self.assertEqual(eng_to.last_call_meta.get("model"), "gemini-2.5-flash")
        self.assertGreater(eng_to._model_cooldown_until.get("gemini-4-hydrogen", 0.0), time.monotonic())

    def test_codex_quota_cooldown_skips_codex_for_conversation_and_keeps_desktop_task(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.hydrogen.api_keys = ("fake-key",)
                daemon.hydrogen._keys_file = None
                daemon.hydrogen.send_prompt = AsyncMock(return_value="Hydrogen fast answer.")
                daemon.hydrogen.last_call_meta = {"thinking_level": "medium", "use_search": False, "attempts": 1, "partial": False}

                # Turn 1: Codex hits quota -> records _codex_quota_until and fails over to Hydrogen
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=engines_win.CodexTurnError("You've hit your usage limit.", is_quota=True)
                )
                daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))
                r1 = asyncio.run(daemon.handle_utterance("What is an eclipse?"))
                self.assertEqual(r1["engine"], "hydrogen")
                self.assertEqual(daemon.codex.send_prompt.await_count, 1)
                self.assertGreater(daemon._codex_quota_until, time.monotonic() + 100.0)

                # Turn 2: Subsequent conversation turn skips Codex completely and routes straight to Hydrogen
                daemon.codex.send_prompt.reset_mock()
                daemon.hydrogen.send_prompt.reset_mock()
                r2 = asyncio.run(daemon.handle_utterance("Why is the sky blue?"))
                self.assertEqual(r2["engine"], "hydrogen")
                self.assertEqual(r2["reply"], "Hydrogen fast answer.")
                daemon.codex.send_prompt.assert_not_awaited()
                daemon.hydrogen.send_prompt.assert_awaited_once()

                # Turn 3: During Codex quota cooldown, desktop_task also honors cooldown instead of hammering Codex
                daemon.codex.send_prompt = AsyncMock(return_value="Checked files.")
                daemon.hydrogen.send_prompt.reset_mock()
                daemon.decision.classify = MagicMock(return_value=("desktop_task", 0.99, {}))
                r3 = asyncio.run(daemon.handle_utterance("List my downloads folder"))
                self.assertEqual(r3["engine"], "codex")
                daemon.codex.send_prompt.assert_not_awaited()
                self.assertIn("usage limit", r3["reply"].lower())
                daemon.hydrogen.send_prompt.assert_not_awaited()
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_write_audio_level_binary_format_clamping_and_env_override(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            direct_path = Path(tmpdir) / "audio_level.bin"
            t_before = time.time()
            tts_win.write_audio_level(1.75, path=direct_path)
            raw = direct_path.read_bytes()
            self.assertEqual(len(raw), 16)
            lvl, ts = struct.unpack("<dd", raw)
            self.assertEqual(lvl, 1.0)
            self.assertGreaterEqual(ts, t_before - 1.0)

            tts_win.write_audio_level(-0.5, path=direct_path)
            lvl_low, _ = struct.unpack("<dd", direct_path.read_bytes())
            self.assertEqual(lvl_low, 0.0)

            env_path = Path(tmpdir) / "env_audio.bin"
            with patch.dict(os.environ, {"GIDEON_AUDIO_LEVEL_FILE": str(env_path)}):
                gideon_win.write_audio_level(0.42)
            lvl_env, _ = struct.unpack("<dd", env_path.read_bytes())
            self.assertAlmostEqual(lvl_env, 0.42, places=6)


class TestLiveModelAndCodexToolVisibility(unittest.TestCase):
    def test_describe_codex_tool_item_mappings_and_length_cap(self):
        cases = [
            ({"type": "commandExecution", "command": r'powershell.exe -NoProfile -Command "& \'C:\app\.venv\Scripts\python.exe\' C:\app\music_win.py online \"veridis quo\" --json"'}, "Finding music..."),
            ({"type": "commandExecution", "command": r"python C:\app\music_win.py find kanye"}, "Checking music library..."),
            ({"type": "commandExecution", "command": r"python C:\app\music_win.py status --json"}, "Controlling playback..."),
            ({"type": "commandExecution", "command": r"python C:\app\win_tools.py everything invoice.pdf --json"}, "Searching files..."),
            ({"type": "commandExecution", "command": r"python C:\app\win_tools.py notifications --json"}, "Checking notifications..."),
            ({"type": "commandExecution", "command": r"python C:\app\win_tools.py ring-phone"}, "Ringing phone..."),
            ({"type": "commandExecution", "command": r"python C:\app\win_tools.py screenshot"}, "Looking at screen..."),
            ({"type": "commandExecution", "command": r"python C:\app\win_tools.py agy-status"}, "Checking Antigravity..."),
            ({"type": "commandExecution", "command": r"python C:\app\win_tools.py launch Spotify"}, "Launching app..."),
            ({"type": "commandExecution", "command": r"python C:\app\win_tools.py audio volume_up"}, "Adjusting audio..."),
            ({"type": "webSearch"}, "Searching the web..."),
            ({"type": "webSearch", "query": "weather in Tokyo right now"}, "Searching: weather in Tokyo right now"),
            ({"type": "mcpToolCall", "tool": "playwright_navigate"}, "Using playwright_navigate..."),
            ({"type": "fileChange"}, "Updating files..."),
            ({"type": "commandExecution", "command": r'"C:\Program Files\Git\bin\git.exe" status --short'}, "Running git..."),
            ({"type": "localShellCall", "command": ["C:\\Windows\\System32\\curl.exe", "-s", "https://example.com"]}, "Running curl..."),
            ({"type": "execCommand", "command": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe -Command Get-Date"}, "Running powershell..."),
        ]
        for item, expected in cases:
            with self.subTest(item=item):
                got = engines_win._describe_codex_tool_item(item)
                self.assertEqual(got, expected)
                self.assertLessEqual(len(got), 44)

        long_search = engines_win._describe_codex_tool_item(
            {"type": "webSearch", "query": "extremely detailed explanation of relativistic quantum electrodynamics"}
        )
        self.assertIsNotNone(long_search)
        self.assertTrue(long_search.startswith("Searching: "))
        self.assertLessEqual(len(long_search), 44)

        self.assertIsNone(engines_win._describe_codex_tool_item({"type": "agentMessage", "text": "hello"}))
        self.assertIsNone(engines_win._describe_codex_tool_item({"type": "reasoning"}))

    def test_codex_on_notification_emits_tool_detail_and_clears_on_reply_delta(self):
        bus_calls: list[tuple[str, str, str, str]] = []

        class _Bus:
            def set_state(self, state, detail="", *, transcript=None, reply=None, engine=None, model=None):
                bus_calls.append((state, detail, str(engine or ""), str(model or "")))

        class _TTS:
            async def prewarm_ws(self):
                pass
            def queue_sentence(self, s):
                pass

        eng = engines_win.WinCodexEngine(_Bus(), _TTS(), model="gpt-6.1-terra")

        async def _run():
            await eng._on_notification(
                "item/started",
                {"item": {"id": "c1", "type": "commandExecution", "command": r"python win_tools.py everything report.pdf"}},
            )
            await eng._on_notification(
                "item/started",
                {"item": {"id": "m_comm", "type": "agentMessage", "phase": "commentary"}},
            )
            await eng._on_notification(
                "item/agentMessage/delta",
                {"itemId": "m_comm", "delta": "Checking now..."},
            )
            await eng._on_notification(
                "item/started",
                {"item": {"id": "m_final", "type": "agentMessage", "phase": "final_answer"}},
            )
            await eng._on_notification(
                "item/agentMessage/delta",
                {"itemId": "m_final", "delta": "Found your report."},
            )

        asyncio.run(_run())
        self.assertEqual(
            bus_calls,
            [
                ("thinking", "Searching files...", "codex", "gpt-6.1-terra"),
                ("thinking", "", "codex", "gpt-6.1-terra"),
            ],
        )

        # Minimal single-arg stub bus also works safely without TypeError
        minimal_states: list[str] = []

        class _MinimalBus:
            def set_state(self, state):
                minimal_states.append(state)

        eng_min = engines_win.WinCodexEngine(_MinimalBus(), _TTS(), model="gpt-6.1-terra")
        asyncio.run(
            eng_min._on_notification(
                "item/started",
                {"item": {"id": "c2", "type": "webSearch", "query": "test"}},
            )
        )
        self.assertEqual(minimal_states, ["thinking"])

    def test_hydrogen_failover_updates_bus_with_exact_model_name(self):
        bus_events: list[tuple[str, str, str]] = []

        class _Bus:
            def set_state(self, state, detail="", *, transcript=None, reply=None, engine=None, model=None):
                bus_events.append((state, str(engine or ""), str(model or "")))

        class _TTS:
            async def prewarm_ws(self):
                pass
            def queue_sentence(self, s):
                pass

        class _FakeResp:
            def __init__(self, status_code: int, lines: list[str] | None = None, body: bytes = b""):
                self.status_code = status_code
                self._lines = lines or []
                self._body = body
                self.headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aread(self):
                return self._body

            async def aiter_lines(self):
                for line in self._lines:
                    yield line

        class _Client:
            def stream(self, method, url, headers=None, json=None, timeout=None):
                model = url.split("/models/")[1].split(":")[0]
                if model in {"gemini-4-hydrogen", "gemini-2.5-flash"}:
                    return _FakeResp(503, body=b'{"error":{"message":"overloaded"}}')
                chunk = '{"candidates":[{"content":{"parts":[{"text":"Served by lite."}]}}]}'
                return _FakeResp(200, lines=[f"data: {chunk}", "data: [DONE]"])

        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            model="gemini-4-hydrogen",
            fallback_models=("gemini-2.5-flash", "gemini-3.5-flash-lite"),
            api_keys=("k1",),
            client=_Client(),
        )
        reply = asyncio.run(eng.send_prompt("Hello", speak=False))
        self.assertEqual(reply, "Served by lite.")
        self.assertEqual(
            bus_events,
            [
                ("thinking", "hydrogen", "gemini-4-hydrogen"),
                ("thinking", "hydrogen", "gemini-2.5-flash"),
                ("thinking", "hydrogen", "gemini-3.5-flash-lite"),
            ],
        )

    def test_win_signal_bus_snapshot_includes_model_and_daemon_logs_model(self):
        bus = gideon_win.WinSignalBus(broadcast=False)
        self.assertIn("model", bus.snapshot())
        self.assertEqual(bus.snapshot()["model"], "")

        bus.set_state("thinking", detail="Thinking", engine="hydrogen", model="gemini-2.5-flash")
        snap = bus.snapshot()
        self.assertEqual(snap["engine"], "hydrogen")
        self.assertEqual(snap["model"], "gemini-2.5-flash")

        bus.set_state("idle", engine="local_music", model="")
        self.assertEqual(bus.snapshot()["model"], "")

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=engines_win.CodexTurnError("quota", is_quota=True)
                )
                daemon.hydrogen.api_keys = ("fake-key",)
                daemon.hydrogen._keys_file = None
                daemon.hydrogen.send_prompt = AsyncMock(return_value="Flash reply.")
                daemon.hydrogen.last_call_meta = {
                    "model": "gemini-2.5-flash",
                    "thinking_level": "medium",
                    "use_search": False,
                    "attempts": 2,
                    "partial": False,
                }
                with self.assertLogs(gideon_win.logger, level="INFO") as cm:
                    res = asyncio.run(daemon.handle_utterance("Hi there"))
                self.assertEqual(res["engine"], "hydrogen")
                self.assertEqual(daemon.bus.snapshot()["model"], "gemini-2.5-flash")
                self.assertTrue(any("model=gemini-2.5-flash" in msg for msg in cm.output if "[Turn]" in msg))
            finally:
                gideon_win.LOG_DIR = orig_log_dir


class TestLiveSentenceSyncAndHudCleanText(unittest.TestCase):
    def test_clean_text_for_hud_strips_fish_tags_without_mangling_prose(self):
        self.assertEqual(
            tts_win.clean_text_for_hud("[smug] Well, [chuckle] that went smoothly [teasing]."),
            "Well, that went smoothly.",
        )
        self.assertEqual(
            tts_win.clean_text_for_hud(
                "[snicker] Sure, [sarcastic] let me [groan] fix [excited] that [deadpan] now [scoff] [pause]."
            ),
            "Sure, let me fix that now.",
        )
        self.assertEqual(
            tts_win.clean_text_for_hud("[warm laugh]  Wait [pause],  what happened?"),
            "Wait, what happened?",
        )
        prose = "Normal prose with numbers [0] and [12] stays intact."
        self.assertEqual(tts_win.clean_text_for_hud(prose), prose)
        self.assertEqual(tts_win.clean_text_for_hud("   [chuckle]  "), "")

    def test_tts_player_emits_live_sentence_speaking_updates_and_1arg_fallback(self):
        import io
        import wave

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(44100)
            wf.writeframes(b"\x00\x00" * 441)
        wav_bytes = buf.getvalue()

        # 1. Full bus receives clean per-sentence speaking updates on both WS and HTTP paths
        events: list[tuple[str, Optional[str]]] = []

        class _RichBus:
            def set_state(self, state, detail="", *, reply=None, **kw):
                events.append((state, reply))

        fake_sd_stream = MagicMock()
        player = tts_win.WinTTSPlayer(_RichBus())

        async def _run_rich():
            with patch("sounddevice.RawOutputStream", return_value=fake_sd_stream):
                s1 = tts_win._FishStream(text="[smug] First live sentence.")
                s1.chunk_queue.put_nowait(b"\x01\x00" * 100)
                s1.chunk_queue.put_nowait(None)
                await player._play_ws_stream(s1)

                await player._play_wav_bytes(wav_bytes, text="[chuckle] Second live sentence.")
            await player.close()

        asyncio.run(_run_rich())
        self.assertIn(("speaking", "First live sentence."), events)
        self.assertIn(("speaking", "Second live sentence."), events)

        # 2. HTTP queue_sentence path also threads sentence text through to _play_wav_bytes
        http_events: list[tuple[str, Optional[str]]] = []

        class _HttpBus:
            def set_state(self, state, detail="", *, reply=None, **kw):
                http_events.append((state, reply))

        http_player = tts_win.WinTTSPlayer(_HttpBus())

        async def _run_http_queued():
            with (
                patch("sounddevice.RawOutputStream", return_value=fake_sd_stream),
                patch.dict(os.environ, {"FISH_API_KEY": ""}, clear=False),
                patch.object(http_player, "synthesize", side_effect=[wav_bytes, wav_bytes]),
            ):
                http_player.queue_sentence("[teasing] Sentence one.")
                http_player.queue_sentence("[deadpan] Sentence two.")
                await http_player.wait_until_done(timeout_s=5.0)
                await asyncio.sleep(0.02)
            await http_player.close()

        asyncio.run(_run_http_queued())
        self.assertEqual(
            http_events,
            [
                ("speaking", "Sentence one."),
                ("speaking", "Sentence two."),
                ("idle", None),
                ("idle", None),
            ],
        )

        # 3. Minimal 1-arg stub bus gracefully falls back without TypeError
        min_states: list[str] = []

        class _MinimalBus:
            def set_state(self, state):
                min_states.append(state)

        min_player = tts_win.WinTTSPlayer(_MinimalBus())

        async def _run_min():
            with patch("sounddevice.RawOutputStream", return_value=fake_sd_stream):
                await min_player._play_wav_bytes(wav_bytes, text="[chuckle] Fallback test.")
            await min_player.close()

        asyncio.run(_run_min())
        self.assertIn("speaking", min_states)

    def test_win_signal_bus_420_cap_strips_tags_and_preserves_live_tts_sentence(self):
        bus = gideon_win.WinSignalBus(broadcast=False)
        long_clean = "A" * 350
        bus.set_state("idle", reply=f"[smug] {long_clean} [chuckle]")
        snap = bus.snapshot()
        self.assertEqual(snap["reply"], long_clean)
        self.assertEqual(len(snap["reply"]), 350)

        over_cap = "B" * 460
        bus.set_state("idle", reply=over_cap)
        self.assertEqual(len(bus.snapshot()["reply"]), 420)

        # While TTS is busy, _finish_turn_bus and _dispatch_to_codex must NOT overwrite live sentence
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=True, track_pids=False)
                daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))
                raw_full = "[smug] First sentence here. Second sentence here. Third sentence here."

                async def _fake_codex(prompt, **kwargs):
                    daemon.bus.set_state("speaking", reply="[smug] First sentence here.")
                    return raw_full

                daemon.codex.send_prompt = AsyncMock(side_effect=_fake_codex)
                daemon.tts.is_busy = MagicMock(return_value=True)

                res = asyncio.run(daemon.handle_utterance("Say three things"))
                self.assertEqual(res["reply"], raw_full)
                # Live sentence preserved instead of being clobbered by full multi-sentence blob
                self.assertEqual(daemon.bus.reply, "First sentence here.")
                self.assertEqual(daemon.bus.state, "speaking")

                # turns.jsonl retains raw reply with tags
                turns_file = Path(tmpdir) / "turns.jsonl"
                records = [json.loads(ln) for ln in turns_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(records[-1]["reply"], raw_full)
            finally:
                gideon_win.LOG_DIR = orig_log_dir


class TestPersonaAndConversationBackendToggle(unittest.TestCase):
    def test_persona_anti_disclaimer_directives_present_in_codex_and_doc(self):
        eng = engines_win.WinCodexEngine(MagicMock(), MagicMock())
        low_pre = eng.preamble.lower()
        self.assertIn("prose", low_pre)
        self.assertIn("check the terms", low_pre)
        self.assertIn("it may vary", low_pre)
        self.assertIn("boilerplate", low_pre)

        doc_path = ROOT / "GIDEON_WIN.md"
        doc_txt = doc_path.read_text(encoding="utf-8").lower()
        self.assertIn("no robotic disclaimers", doc_txt)
        self.assertIn("check the offer terms", doc_txt)
        self.assertIn("results may vary", doc_txt)

    def test_conversation_backend_toggle_hydrogen_vs_default_codex(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)

                # 1. Default ("codex") keeps conversation on Codex primary
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("GIDEON_CONVERSATION_BACKEND", None)
                    daemon_def = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                    daemon_def.hydrogen.api_keys = ("fake-key",)
                    daemon_def.hydrogen._keys_file = None
                    daemon_def.hydrogen.send_prompt = AsyncMock(side_effect=AssertionError("Hydrogen must not run by default"))
                    daemon_def.codex.send_prompt = AsyncMock(return_value="Codex default answer.")
                    daemon_def.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))

                    r_def = asyncio.run(daemon_def.handle_utterance("Why is the sky blue?"))
                    self.assertEqual(r_def["engine"], "codex")
                    daemon_def.codex.send_prompt.assert_awaited_once()
                    daemon_def.hydrogen.send_prompt.assert_not_awaited()

                # 2. GIDEON_CONVERSATION_BACKEND=hydrogen routes conversation, web_search, screen_context to Hydrogen,
                #    while desktop_task & music_play_online stay on Codex
                with patch.dict(os.environ, {"GIDEON_CONVERSATION_BACKEND": "hydrogen"}, clear=False):
                    daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                    daemon.hydrogen.api_keys = ("fake-key",)
                    daemon.hydrogen._keys_file = None
                    daemon.hydrogen.last_call_meta = {"model": "gemini-2.5-flash", "thinking_level": "medium"}
                    daemon.hydrogen.send_prompt = AsyncMock(return_value="Hydrogen fast reply.")
                    daemon.codex.send_prompt = AsyncMock(return_value="Codex tool reply.")

                    # 2a. conversation -> Hydrogen
                    daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))
                    r_conv = asyncio.run(daemon.handle_utterance("Should I add a two rupee item for cashback?"))
                    self.assertEqual(r_conv["engine"], "hydrogen")
                    self.assertEqual(r_conv["reply"], "Hydrogen fast reply.")
                    daemon.hydrogen.send_prompt.assert_awaited_once()
                    daemon.codex.send_prompt.assert_not_awaited()

                    # 2b. web_search -> Codex directly (Gemini google_search grounding is 429'd unless explicitly opted in)
                    daemon.hydrogen.send_prompt.reset_mock()
                    daemon.codex.send_prompt.reset_mock()
                    daemon.decision.classify = MagicMock(return_value=("web_search", 0.99, {}))
                    r_web = asyncio.run(daemon.handle_utterance("Latest Tokyo weather"))
                    self.assertEqual(r_web["engine"], "codex")
                    daemon.codex.send_prompt.assert_awaited_once()
                    daemon.hydrogen.send_prompt.assert_not_awaited()

                    # 2c. screen_context -> Codex with inline screenshot image_paths & full tool access
                    shot_file = Path(tmpdir) / "shot.png"
                    shot_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
                    daemon.hydrogen.send_prompt.reset_mock()
                    daemon.codex.send_prompt.reset_mock()
                    daemon.decision.classify = MagicMock(return_value=("screen_context", 0.99, {}))
                    with patch.object(win_tools, "take_screenshot", return_value={"ok": True, "path": str(shot_file)}):
                        r_scr = asyncio.run(daemon.handle_utterance("What is on my screen?"))
                    self.assertEqual(r_scr["engine"], "codex")
                    self.assertEqual(daemon.codex.send_prompt.await_args.kwargs.get("image_paths"), [str(shot_file)])
                    daemon.hydrogen.send_prompt.assert_not_awaited()

                    # 2d. desktop_task -> still Codex (never Hydrogen)
                    daemon.hydrogen.send_prompt.reset_mock()
                    daemon.codex.send_prompt.reset_mock()
                    daemon.decision.classify = MagicMock(return_value=("desktop_task", 0.99, {}))
                    r_desk = asyncio.run(daemon.handle_utterance("Check my downloads folder"))
                    self.assertEqual(r_desk["engine"], "codex")
                    daemon.codex.send_prompt.assert_awaited_once()
                    daemon.hydrogen.send_prompt.assert_not_awaited()

                    # 2e. music_play_online -> still Codex (never Hydrogen)
                    daemon.codex.send_prompt.reset_mock()
                    daemon.decision.classify = MagicMock(return_value=("music_play_online", 0.99, {}))
                    with patch.object(daemon.decision, "library_context_for", return_value="[Local library matches: none]"):
                        r_mus = asyncio.run(daemon.handle_utterance("Play something obscure from YouTube"))
                    self.assertEqual(r_mus["engine"], "codex")
                    daemon.codex.send_prompt.assert_awaited_once()
                    daemon.hydrogen.send_prompt.assert_not_awaited()

                    # 2f. HydrogenUnavailableError on conversation falls back cleanly to Codex
                    daemon.codex.send_prompt.reset_mock()
                    daemon.hydrogen.send_prompt = AsyncMock(side_effect=engines_win.HydrogenUnavailableError("503 down"))
                    daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))
                    r_fb = asyncio.run(daemon.handle_utterance("Fallback check"))
                    self.assertEqual(r_fb["engine"], "codex")
                    self.assertEqual(r_fb["reply"], "Codex tool reply.")
                    daemon.codex.send_prompt.assert_awaited_once()
            finally:
                gideon_win.LOG_DIR = orig_log_dir


if __name__ == "__main__":
    unittest.main(verbosity=2)
