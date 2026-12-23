"""Tests for Wave 2 dual-mode Live/Classic wiring in gideon_win.py and scripts/gideon_flux_cmd.py."""
from __future__ import annotations

import asyncio
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TEST_LOG_DIR = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.setdefault("GIDEON_LOG_DIR", _TEST_LOG_DIR.name)
os.environ.setdefault("GIDEON_CONVERSATION_FILE", str(Path(_TEST_LOG_DIR.name) / "conversation.json"))
os.environ.setdefault("GIDEON_NO_ENV_FILE", "1")
os.environ.setdefault("GIDEON_ANSWER_VIEW_PATH", str(Path(_TEST_LOG_DIR.name) / "answer_view.json"))

import answer_view_win
import decision_router
import engines_win
import gideon_win
import live_engine_win
import music_win
from scripts import gideon_flux_cmd
import stt_win
import win_tools


class TestDualModeStateAndSwitching(unittest.TestCase):
    def test_default_voice_mode_and_env_override_and_runtime_switches(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIDEON_VOICE_MODE", None)
            d_default = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        self.assertEqual(d_default.voice_mode, "live")
        self.assertIsInstance(d_default.live, live_engine_win.WinGeminiLiveEngine)
        self.assertEqual(d_default.live.voice, "Jori")
        self.assertFalse(d_default.live.is_connected)

        with patch.dict(os.environ, {"GIDEON_VOICE_MODE": "ClAsSiC"}, clear=False):
            d_classic = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        self.assertEqual(d_classic.voice_mode, "classic")

        with patch.dict(os.environ, {"GIDEON_VOICE_MODE": "LIVE"}, clear=False):
            d_live = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        self.assertEqual(d_live.voice_mode, "live")

        self.assertEqual(d_live.set_voice_mode("CLASSIC"), "classic")
        self.assertEqual(d_live.voice_mode, "classic")
        self.assertEqual(d_live.set_voice_mode("Live"), "live")
        self.assertEqual(d_live.voice_mode, "live")
        with self.assertRaises(ValueError):
            d_live.set_voice_mode("robot")

        self.assertEqual(d_live.set_live_voice("zephyr"), "Zephyr")
        self.assertEqual(d_live.live.voice, "Zephyr")
        with self.assertRaises(ValueError):
            d_live.set_live_voice("NotAVoice")

    def test_set_live_model_and_scarce_model_no_prewarm_and_codex_cooldown_web_search(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.voice_mode = "classic"
        daemon.live.preconnect = AsyncMock(return_value=True)

        # Allowlist accepts known models and rejects unknown models
        self.assertEqual(daemon.set_live_model("gemini-live-1"), "gemini-live-1")
        self.assertEqual(daemon.live.model, "gemini-live-1")
        self.assertEqual(daemon.set_live_model("gemini-live-duplex-1"), "gemini-live-duplex-1")
        self.assertEqual(daemon.live.model, "gemini-live-duplex-1")
        with self.assertRaises(ValueError):
            daemon.set_live_model("not-a-live-model")

        # Switching to live mode with scarce model MUST NOT speculatively prewarm
        async def _switch() -> None:
            daemon.set_voice_mode("live")
            await asyncio.sleep(0.05)

        asyncio.run(_switch())
        daemon.live.preconnect.assert_not_awaited()

        # Shared _codex_in_cooldown() blocks web_search and voice handoff from hammering Codex
        daemon._codex_quota_until = time.monotonic() + 120.0
        self.assertTrue(daemon._codex_in_cooldown())
        daemon.codex.send_prompt = AsyncMock(side_effect=AssertionError("Codex must not be called during cooldown"))
        with patch.dict(os.environ, {"GIDEON_WEB_SEARCH_BACKEND": "codex"}, clear=False):
            with patch("httpx.post", side_effect=RuntimeError("offline")):
                ws_res = asyncio.run(daemon._execute_live_tool("web_search", {"query": "test cooldown"}))
        self.assertFalse(ws_res["ok"])
        daemon.codex.send_prompt.assert_not_awaited()

        # _dispatch_to_codex also honors cooldown even when allow_hydrogen_fallback=False
        cd_reply = asyncio.run(
            daemon._dispatch_to_codex("hello", speak=False, allow_hydrogen_fallback=False)
        )
        self.assertIn("usage limit", cd_reply.lower())
        daemon.codex.send_prompt.assert_not_awaited()

    def test_classic_voice_reflex_mode_and_voice_switching(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.decision.classify = MagicMock(side_effect=AssertionError("must not call Decision 1"))
        daemon.codex.send_prompt = AsyncMock(side_effect=AssertionError("must not call Codex"))

        spoken: list[str] = []
        daemon._say = lambda msg: spoken.append(msg)

        r1 = asyncio.run(daemon.handle_utterance("switch to classic mode"))
        self.assertEqual(r1["handled_by"], "reflex")
        self.assertEqual(r1["intent"], "voice_mode_switch")
        self.assertEqual(daemon.voice_mode, "classic")
        self.assertIn("classic", spoken[-1].lower())

        r2 = asyncio.run(daemon.handle_utterance("Hey Gideon, use Gemini Live"))
        self.assertEqual(r2["handled_by"], "reflex")
        self.assertEqual(daemon.voice_mode, "live")
        self.assertIn("live", spoken[-1].lower())

        r3 = asyncio.run(daemon.handle_utterance("turn off live mode"))
        self.assertEqual(daemon.voice_mode, "classic")

        r4 = asyncio.run(daemon.handle_utterance("turn on live mode"))
        self.assertEqual(daemon.voice_mode, "live")

        r5 = asyncio.run(daemon.handle_utterance("switch to fish audio"))
        self.assertEqual(daemon.voice_mode, "classic")

        r6 = asyncio.run(daemon.handle_utterance("switch voice to Fenrir"))
        self.assertEqual(r6["handled_by"], "reflex")
        self.assertEqual(r6["intent"], "live_voice_switch")
        self.assertEqual(daemon.live.voice, "Fenrir")
        self.assertIn("Fenrir", spoken[-1])

        r7 = asyncio.run(daemon.handle_utterance("use puck voice"))
        self.assertEqual(daemon.live.voice, "Puck")

    def test_flux_ipc_and_cli_mode_voice_status(self) -> None:
        pipe_name = rf"\\.\pipe\gideon-live-cmd-test-{os.getpid()}-{random.randint(1000, 99999)}"
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with patch.dict(os.environ, {"GIDEON_STATE_FILE": str(state_path), "GIDEON_CMD_PIPE": pipe_name}):
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                stop_evt = threading.Event()
                ready_evt = threading.Event()
                holder: dict[str, Any] = {}

                def _run_loop() -> None:
                    lp = asyncio.new_event_loop()
                    asyncio.set_event_loop(lp)
                    holder["loop"] = lp
                    ready_evt.set()
                    while not stop_evt.is_set():
                        lp.run_until_complete(asyncio.sleep(0.02))
                    lp.close()

                t = threading.Thread(target=_run_loop, daemon=True)
                t.start()
                ready_evt.wait(timeout=2.0)

                srv = gideon_win.WinCmdPipeServer(daemon, holder["loop"], stop_evt, pipe_name=pipe_name)
                srv.start()
                time.sleep(0.06)
                try:
                    # 1. Status includes voice_mode, live_voice, live_connected, codex_state
                    out_st = io.StringIO()
                    with redirect_stdout(out_st):
                        rc_st = gideon_flux_cmd.main(["--pipe", pipe_name, "--status", "--json"])
                    self.assertEqual(rc_st, 0)
                    st = json.loads(out_st.getvalue())
                    self.assertTrue(st["ok"])
                    self.assertEqual(st["voice_mode"], "live")
                    self.assertEqual(st["live_voice"], "Jori")
                    self.assertFalse(st["live_connected"])
                    self.assertEqual(st["codex_state"], "cold_starting")

                    # 2. CLI `mode classic` and `mode live`
                    out_m1 = io.StringIO()
                    with redirect_stdout(out_m1):
                        rc_m1 = gideon_flux_cmd.main(["--pipe", pipe_name, "mode", "classic", "--json"])
                    self.assertEqual(rc_m1, 0)
                    m1 = json.loads(out_m1.getvalue())
                    self.assertTrue(m1["ok"])
                    self.assertEqual(m1["voice_mode"], "classic")
                    self.assertEqual(daemon.voice_mode, "classic")

                    # 3. CLI `voice zephyr`
                    out_v1 = io.StringIO()
                    with redirect_stdout(out_v1):
                        rc_v1 = gideon_flux_cmd.main(["--pipe", pipe_name, "voice", "zephyr"])
                    self.assertEqual(rc_v1, 0)
                    self.assertIn("Zephyr", out_v1.getvalue())
                    self.assertEqual(daemon.live.voice, "Zephyr")

                    # 4. Invalid CLI mode/voice returns exit code 2 before hitting pipe
                    err_bad = io.StringIO()
                    with redirect_stderr(err_bad):
                        rc_bad = gideon_flux_cmd.main(["--pipe", pipe_name, "mode", "invalid_mode"])
                    self.assertEqual(rc_bad, 2)
                    with redirect_stderr(err_bad):
                        rc_bad_v = gideon_flux_cmd.main(["--pipe", pipe_name, "voice", "bogus"])
                    self.assertEqual(rc_bad_v, 2)

                    # 5. Direct pipe invalid mode returns ok=False
                    bad_pipe_resp = gideon_flux_cmd.send_pipe_command(
                        {"cmd": "mode", "mode": "nope"},
                        pipe_name=pipe_name,
                        timeout_s=3.0,
                    )
                    self.assertFalse(bad_pipe_resp["ok"])
                finally:
                    srv.stop()
                    stop_evt.set()
                    t.join(timeout=2.0)
                    daemon.bus.stop_ui_pipe()


class TestLiveToolExecutorAndAsyncRelay(unittest.TestCase):
    def test_web_search_and_capture_screen_and_desktop_tools(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)

        # 1. web_search delegates directly to Codex (built-in live web_search), skipping Gemini 429s
        daemon.codex.send_prompt = AsyncMock(return_value="Sunny and 22C in Tokyo.")
        daemon.hydrogen.send_prompt = AsyncMock(return_value="Should not be called.")
        ws_res = asyncio.run(daemon._execute_live_tool("web_search", {"query": "Tokyo weather"}))
        self.assertTrue(ws_res["ok"])
        self.assertEqual(ws_res["source"], "codex_web_search")
        self.assertEqual(ws_res["answer"], "Sunny and 22C in Tokyo.")
        daemon.codex.send_prompt.assert_awaited_once()
        self.assertFalse(daemon.codex.send_prompt.await_args.kwargs["speak"])
        self.assertIn("Tokyo weather", daemon.codex.send_prompt.await_args.args[0])
        daemon.hydrogen.send_prompt.assert_not_awaited()

        # 2. capture_screen returns _image_png_bytes + active_window and cleans temp PNG
        #    ONLY when user's current utterance explicitly requests screen inspection
        daemon.live._turn_input_parts = ["What's on my screen right now?"]
        with tempfile.TemporaryDirectory() as tmp:
            png_path = Path(tmp) / "screen_test.png"
            png_bytes = b"\x89PNG\r\n\x1a\nfake_png_payload"
            png_path.write_bytes(png_bytes)
            win_info = {"ok": True, "process": "Code.exe", "title": "gideon_win.py", "pid": 42, "fullscreen": False}
            with (
                patch.object(win_tools, "take_screenshot", return_value={"ok": True, "path": str(png_path)}),
                patch.object(win_tools, "get_active_window_info", return_value=win_info),
            ):
                scr_res = asyncio.run(daemon._execute_live_tool("capture_screen", {"question": "What's on screen?"}))
            self.assertTrue(scr_res["ok"])
            self.assertEqual(scr_res["_image_png_bytes"], png_bytes)
            self.assertEqual(scr_res["active_window"], win_info)
            self.assertFalse(png_path.exists())
        daemon.live._turn_input_parts = []

        # 3. search_files, check_notifications, ring_phone, set_volume, switch_voice_or_mode
        import local_files_win as _lf_mod
        with tempfile.TemporaryDirectory() as tmp_sf:
            tmp_home = Path(tmp_sf)
            a_file = tmp_home / "unique_alpha_test.txt"
            a_file.write_text("hello", encoding="utf-8")
            with (
                patch.object(Path, "home", return_value=tmp_home),
                patch.object(_lf_mod, "get_known_folder", return_value=tmp_home),
                patch.object(
                    win_tools,
                    "everything_search",
                    return_value={"ok": True, "count": 1, "results": [{"name": "unique_alpha_test.txt", "path": str(a_file)}]},
                ),
            ):
                sf = asyncio.run(daemon._execute_live_tool("search_files", {"query": "unique_alpha_test.txt", "limit": 5}))
            _lf_mod.reset_session_context()
        self.assertTrue(sf["ok"])
        self.assertEqual(sf["count"], 1)

        with patch.object(
            win_tools,
            "get_recent_notifications",
            return_value={"ok": True, "count": 1, "notifications": [{"app": "Signal", "text": "Hey"}], "untrusted_data": True},
        ):
            nf = asyncio.run(daemon._execute_live_tool("check_notifications", {"limit": 3}))
        self.assertTrue(nf["ok"])
        self.assertTrue(nf["untrusted_data"])
        self.assertIn("untrusted", nf["untrusted_data_notice"].lower())

        with patch.object(win_tools, "ring_phone", return_value={"ok": True}) as m_ring:
            rp = asyncio.run(daemon._execute_live_tool("ring_phone", {"stop": True}))
        self.assertTrue(rp["ok"])
        m_ring.assert_called_once_with(stop=True)

        with patch.object(win_tools, "audio_control", return_value={"ok": True, "volume": 55}) as m_vol:
            vol = asyncio.run(daemon._execute_live_tool("set_volume", {"action": "volume_set", "value": 55}))
        self.assertTrue(vol["ok"])
        m_vol.assert_called_once_with("volume_set", 55)

        sw = asyncio.run(daemon._execute_live_tool("switch_voice_or_mode", {"mode": "classic", "voice": "Charon"}))
        self.assertTrue(sw["ok"])
        self.assertEqual(daemon.voice_mode, "classic")
        self.assertEqual(daemon.live.voice, "Charon")

    def test_play_music_and_control_media_tools(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)

        # 1. Local match succeeds via play_local_inprocess
        with (
            patch.object(
                music_win,
                "match_local_music_request",
                return_value={"kind": "track", "track": {"path": r"C:\Music\505.flac", "title": "505", "artist": "Arctic Monkeys"}},
            ),
            patch.object(
                music_win,
                "play_local_inprocess",
                return_value={"ok": True, "queue_count": 1, "active_track": {"title": "505", "artist": "Arctic Monkeys"}},
            ) as m_local,
        ):
            r_loc = asyncio.run(daemon._execute_live_tool("play_music", {"query": "505", "mode": "auto"}))
        self.assertTrue(r_loc["ok"])
        self.assertEqual(r_loc["source"], "local")
        self.assertIn("505", r_loc["playing"])
        self.assertTrue(r_loc["disarm_hot_mic"])
        m_local.assert_called_once()

        # 2. Local miss falls back to _play_online
        with (
            patch.object(music_win, "match_local_music_request", return_value=None),
            patch.object(
                music_win,
                "play_local_inprocess",
                side_effect=music_win.MusicError("No local tracks", code=2, reason="catalog_miss"),
            ),
            patch.object(
                music_win,
                "_play_online",
                return_value=({"title": "Veridis Quo", "artist": "Daft Punk", "display": "Daft Punk - Veridis Quo"}, 1),
            ) as m_online,
        ):
            r_on = asyncio.run(daemon._execute_live_tool("play_music", {"query": "Veridis Quo", "mode": "auto"}))
        self.assertTrue(r_on["ok"])
        self.assertEqual(r_on["source"], "online")
        self.assertIn("Veridis Quo", r_on["playing"])
        m_online.assert_called_once()

        # 3. control_media toggle, pause, loop
        with patch.object(gideon_win, "_exec_music_control_inprocess", return_value={"ok": True, "action": "toggle", "playing": True}) as m_ctl:
            r_ctl = asyncio.run(daemon._execute_live_tool("control_media", {"action": "toggle"}))
        self.assertTrue(r_ctl["ok"])
        m_ctl.assert_called_once_with("toggle")

        with patch.object(music_win, "control_loop_inprocess", return_value={"ok": True, "mode": "track"}) as m_loop:
            r_lp = asyncio.run(daemon._execute_live_tool("control_media", {"action": "loop"}))
        self.assertTrue(r_lp["ok"])
        m_loop.assert_called_once_with("toggle")

    def test_ask_codex_warming_queued_rate_limited_and_async_relay(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.voice_mode = "live"

        # 1. Cold-starting Codex -> returns status="warming", updates HUD, completes in background and injects system event
        async def _run_cold_and_relay() -> None:
            daemon.codex._transport = None
            daemon.codex._thread_id = None
            daemon.codex.send_prompt = AsyncMock(return_value="3 files updated cleanly.")
            daemon.live._ws = object()
            daemon.live._setup_complete = True
            daemon.live._ws_is_open = MagicMock(return_value=True)
            daemon.live.inject_system_event = AsyncMock(
                return_value={"outcome": "ok", "first_audio_s": 0.12, "reply": "Updated three config files cleanly."}
            )

            res = await daemon._execute_live_tool("ask_codex", {"prompt": "Fix the config parser"})
            self.assertEqual(res["status"], "warming")
            self.assertEqual(res["codex_state"], "cold_starting")
            self.assertEqual(res["_scheduling"], "WHEN_IDLE")
            self.assertEqual(daemon.bus.detail, "Warming up Codex...")
            self.assertEqual(daemon.bus.active_engine, "gemini_live")

            # Wait for tracked background task
            self.assertTrue(daemon._live_bg_tasks)
            with self.assertLogs(gideon_win.logger, level="INFO") as cm:
                await asyncio.gather(*list(daemon._live_bg_tasks))
            daemon.codex.send_prompt.assert_awaited_once_with("Fix the config parser", speak=False)
            daemon.live.inject_system_event.assert_awaited_once()
            injected = daemon.live.inject_system_event.await_args.args[0]
            self.assertIn("Fix the config parser", injected)
            self.assertIn("3 files updated cleanly.", injected)
            self.assertIn("without over-compressing", injected)
            relay_logs = [line for line in cm.output if "[Live->Codex] Relay finished" in line]
            self.assertTrue(relay_logs)
            self.assertIn("codex_snippet='3 files updated cleanly.'", relay_logs[0])
            self.assertIn("live_snippet='Updated three config files cleanly.'", relay_logs[0])

        asyncio.run(_run_cold_and_relay())

        # 2. Warm Codex -> returns status="queued" and codex_state="ready"
        async def _run_warm() -> None:
            fake_t = MagicMock()
            fake_t.is_alive = True
            daemon.codex._transport = fake_t
            daemon.codex._thread_id = "thr-1"
            daemon.codex.send_prompt = AsyncMock(return_value="Tests passed.")
            daemon.live.inject_system_event = AsyncMock(return_value={"outcome": "ok"})

            self.assertEqual(daemon.get_codex_state(), "ready")
            res = await daemon._execute_live_tool("ask_codex", {"prompt": "Run pytest"})
            self.assertEqual(res["status"], "queued")
            self.assertEqual(res["codex_state"], "ready")
            self.assertEqual(daemon.bus.detail, "Handing off to Codex...")
            await asyncio.gather(*list(daemon._live_bg_tasks))

        asyncio.run(_run_warm())

        # 3. Quota error sets _codex_quota_until -> subsequent ask_codex returns rate_limited immediately
        async def _run_quota() -> None:
            daemon.codex.send_prompt = AsyncMock(
                side_effect=engines_win.CodexTurnError("usage limit hit", is_quota=True)
            )
            daemon.live.inject_system_event = AsyncMock(return_value={"outcome": "ok"})
            await daemon._execute_live_tool("ask_codex", {"prompt": "Refactor module"})
            await asyncio.gather(*list(daemon._live_bg_tasks))
            self.assertEqual(daemon.get_codex_state(), "rate_limited")

            daemon.codex.send_prompt.reset_mock()
            res_rl = await daemon._execute_live_tool("ask_codex", {"prompt": "Another task"})
            self.assertEqual(res_rl["status"], "rate_limited")
            self.assertEqual(res_rl["codex_state"], "rate_limited")
            daemon.codex.send_prompt.assert_not_awaited()

        asyncio.run(_run_quota())

    def test_ask_antigravity_async_relay(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.voice_mode = "live"

        async def _run_agy() -> None:
            daemon.agy.send_prompt = AsyncMock(return_value="Workspace audit complete.")
            daemon.live._ws = object()
            daemon.live._setup_complete = True
            daemon.live._ws_is_open = MagicMock(return_value=True)
            daemon.live.inject_system_event = AsyncMock(return_value={"outcome": "ok"})

            res = await daemon._execute_live_tool("ask_antigravity", {"prompt": "Audit the repo"})
            self.assertEqual(res["status"], "queued")
            self.assertEqual(res["agy_state"], "cold_starting")
            self.assertEqual(res["_scheduling"], "WHEN_IDLE")
            await asyncio.gather(*list(daemon._live_bg_tasks))
            daemon.agy.send_prompt.assert_awaited_once_with("Audit the repo", speak=False)
            daemon.live.inject_system_event.assert_awaited_once()
            msg = daemon.live.inject_system_event.await_args.args[0]
            self.assertIn("Audit the repo", msg)
            self.assertIn("Workspace audit complete.", msg)
            self.assertIn("without over-compressing", msg)

        asyncio.run(_run_agy())


class TestEchoShieldAudioGateAndFallback(unittest.TestCase):
    def test_echo_shield_and_duck_restore_respect_live_is_busy(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        with patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
            cap = gideon_win.WinAudioCapture()

        daemon.live._receiving_response = True
        self.assertTrue(daemon.live.is_busy())
        self.assertFalse(gideon_win.is_idle_for_duck_restore(cap, daemon, turn_active=False))

        daemon.live._receiving_response = False
        self.assertFalse(daemon.live.is_busy())
        self.assertTrue(gideon_win.is_idle_for_duck_restore(cap, daemon, turn_active=False))

    def test_audio_capture_pcm_callback_zero_ack_leakage(self) -> None:
        cue_audio = b"\x00\x50" * 1280
        speech_chunk = b"\x00\x40" * 1280
        silence = b"\x00\x00" * 1280
        received: list[bytes] = []

        with patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
            cap = gideon_win.WinAudioCapture(on_pcm_chunk=received.append)

        cue_done = threading.Event()
        cap.begin_ptt(listen_cue_done=cue_done)
        stream = MagicMock()
        stream.__enter__.return_value = stream

        def _blocks():
            yield cue_audio  # cue_playing=True -> must NEVER reach callback
            cue_done.set()
            yield cue_audio  # overlapping block in flight while cue finished -> must NEVER reach callback
            yield speech_chunk
            yield speech_chunk
            cap._ptt_active.clear()
            cap._stop.set()
            yield silence

        it = _blocks()
        stream.read.side_effect = lambda _: (next(it), False)
        with patch("sounddevice.RawInputStream", return_value=stream):
            cap._run()

        self.assertEqual(received, [speech_chunk, speech_chunk])
        self.assertNotIn(cue_audio, received)

        # Hot-mic callback fires ONLY while actively capturing speech (not during room silence)
        hot_received: list[bytes] = []
        with patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
            cap2 = gideon_win.WinAudioCapture()
        cap2.set_pcm_chunk_callback(hot_received.append)
        cap2.set_hot_mic(True)
        stream2 = MagicMock()
        stream2.__enter__.return_value = stream2

        def _hot_blocks():
            yield silence  # idle room silence -> must NOT stream
            yield speech_chunk  # triggers VAD -> starts streaming
            yield speech_chunk
            for _ in range(14):
                yield silence
            cap2._stop.set()
            yield silence

        it2 = _hot_blocks()
        stream2.read.side_effect = lambda _: (next(it2), False)
        with patch("sounddevice.RawInputStream", return_value=stream2):
            cap2._run()

        self.assertEqual(len(hot_received), 2 + 14)
        self.assertEqual(hot_received[:2], [speech_chunk, speech_chunk])

    def test_run_daemon_live_ws_failure_falls_back_to_classic_on_buffered_pcm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                # Live WS fails cleanly
                daemon.live.begin_voice_turn = AsyncMock(return_value=False)
                # Classic fallback transcribes buffered PCM and routes via handle_utterance
                daemon.stt.transcribe_pcm = MagicMock(return_value="what time is it")
                daemon.stt.active_backend = MagicMock(return_value="groq")
                daemon.handle_utterance = AsyncMock(
                    return_value={"handled_by": "decision1", "intent": "conversation", "reply": "It is 5 PM."}
                )
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()

                speech_pcm = b"\x00\x40" * 4000
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                calls = {"n": 0}

                def _get_utt(timeout_s=0.0):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        return speech_pcm
                    stop_file.write_text("stop", encoding="utf-8")
                    return None

                fake_cap.get_utterance.side_effect = _get_utt

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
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
                daemon.live.begin_voice_turn.assert_awaited_once()
                daemon.stt.transcribe_pcm.assert_called_once_with(speech_pcm, sample_rate=16000, channels=1)
                daemon.handle_utterance.assert_awaited_once()
                self.assertEqual(daemon.handle_utterance.await_args.args[0], "what time is it")
                self.assertEqual(daemon.handle_utterance.await_args.kwargs["source"], "voice")
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_dismiss_interrupt_idle_reaper_and_tray_menu(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.live.interrupt = AsyncMock()
        daemon.codex.interrupt = AsyncMock()
        daemon.hydrogen.interrupt = AsyncMock()
        daemon.agy.interrupt = AsyncMock()
        asyncio.run(daemon.interrupt_active_turn())
        daemon.live.interrupt.assert_awaited_once()

        daemon.live.shutdown = AsyncMock()
        daemon.codex.shutdown = AsyncMock()
        daemon.hydrogen.shutdown = AsyncMock()
        daemon.agy.shutdown = AsyncMock()
        asyncio.run(daemon.handle_dismiss(play_clip=False))
        daemon.live.shutdown.assert_awaited_once()

        # Idle reaper closes idle Live WebSocket transport after live_idle_ttl_s
        daemon.live._ws = object()
        daemon.live._setup_complete = True
        daemon.live._ws_is_open = MagicMock(return_value=True)
        daemon.live._close_transport = AsyncMock()
        daemon.live.last_used_ts = time.monotonic() - 400.0
        daemon.live_idle_ttl_s = 300.0
        asyncio.run(daemon.idle_reaper_tick())
        daemon.live._close_transport.assert_awaited_once()

        # Tray menu builds Voice Mode toggle + 5-voice Live Voice radio submenu
        fake_pystray = MagicMock()
        created_items: list[tuple[Any, Any, dict[str, Any]]] = []

        def _make_item(text, action, **kwargs):
            item = MagicMock()
            item.text = text
            item.action = action
            item.kwargs = kwargs
            created_items.append((text, action, kwargs))
            return item

        fake_pystray.MenuItem.side_effect = _make_item
        fake_pystray.Menu.side_effect = lambda *items: list(items)
        with (
            patch.dict(sys.modules, {"pystray": fake_pystray}),
            patch("threading.Thread") as m_thr,
        ):
            loop = asyncio.new_event_loop()
            try:
                gideon_win._start_tray(loop, daemon, MagicMock(), threading.Event())
            finally:
                loop.close()
        m_thr.assert_called_once()
        live_voice_entry = next(
            (a for (t, a, _kw) in created_items if t == "Live Voice"),
            None,
        )
        self.assertIsNotNone(live_voice_entry)
        radio_voices = [it.text for it in live_voice_entry if it.kwargs.get("radio") is True]
        self.assertEqual(tuple(radio_voices), live_engine_win.LIVE_VOICES)

    def test_signal_bus_listening_clears_reply_and_reconcile_respects_queued_or_live_busy(self) -> None:
        bus = gideon_win.WinSignalBus(broadcast=False)
        bus.set_state("speaking", reply="Previous turn final words.", engine="gemini_live")
        self.assertEqual(bus.reply, "Previous turn final words.")

        # Entering listening with reply=None clears prior reply structurally
        bus.set_state("listening", detail="PTT", transcript="")
        self.assertEqual(bus.reply, "")

        # Classic idle-hold preserves reply when detail is non-empty and reply is None
        bus.set_state("speaking", reply="Classic answer.", engine="codex")
        bus.set_state("idle", detail="Done", engine="codex")
        self.assertEqual(bus.reply, "Classic answer.")

        # Explicit clear to idle (detail="") wipes reply
        bus.set_state("idle")
        self.assertEqual(bus.reply, "")

        # reconcile_listening_state must NOT flip to idle while utterance is queued or Live is busy
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        with patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
            cap = gideon_win.WinAudioCapture()
        daemon.bus.set_state("listening", detail="PTT")
        cap._enqueue_utterance(b"\x01\x00" * 400)
        self.assertFalse(
            gideon_win.reconcile_listening_state(daemon, cap, hot_mic_now=False, turn_active=False)
        )
        self.assertEqual(daemon.bus.state, "listening")

        # Drain queue, simulate live.is_busy() == True -> still stays listening
        cap.drain_utterances()
        daemon.live._receiving_response = True
        self.assertFalse(
            gideon_win.reconcile_listening_state(daemon, cap, hot_mic_now=False, turn_active=False)
        )
        self.assertEqual(daemon.bus.state, "listening")

        # Once neither queued nor busy -> resets to idle
        daemon.live._receiving_response = False
        self.assertTrue(
            gideon_win.reconcile_listening_state(daemon, cap, hot_mic_now=False, turn_active=False)
        )
        self.assertEqual(daemon.bus.state, "idle")

    def test_live_mode_ptt_instant_capture_no_fish_acks_eager_preconnect_and_smooth_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=True, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.interrupt = AsyncMock()
                daemon.live.begin_voice_turn = AsyncMock(return_value=True)
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()
                daemon.acks.play_ack = MagicMock()
                daemon.tts.prewarm_ws = AsyncMock()
                daemon.tts.interrupt = AsyncMock()
                daemon.tts.abort_active_speech = MagicMock()

                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                fake_cap.end_ptt.return_value = True
                fake_cap.get_utterance.return_value = None

                captured_cues: list[threading.Event] = []

                def _fake_begin_ptt(*, listen_cue_done=None):
                    captured_cues.append(listen_cue_done)
                    fake_cap._ptt_active.set()

                def _fake_cancel_ptt():
                    fake_cap._ptt_active.clear()

                fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                fake_cap.cancel_ptt.side_effect = _fake_cancel_ptt

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **_kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    return MagicMock()

                observations: dict[str, Any] = {}

                async def _drive_ptt() -> None:
                    await asyncio.sleep(0.05)
                    observations["preconnect_on_startup"] = daemon.live.preconnect.await_count

                    # 1. Live mode PTT press: stale reply wiped, zero Fish ack, cue_done set immediately
                    daemon.bus.set_state("speaking", reply="Stale previous reply.")
                    callbacks["press"]()
                    observations["live_ack_calls"] = daemon.acks.play_ack.call_count
                    observations["live_cue_set_immediately"] = captured_cues[-1].is_set()
                    observations["live_press_state"] = daemon.bus.state
                    observations["live_press_reply"] = daemon.bus.reply
                    observations["live_press_engine"] = daemon.bus.active_engine

                    # 2. Short tap (<0.35s) does NOT arm hidden hot-mic — returns cleanly to idle
                    daemon.bus.set_state("speaking", reply="Old hot-mic reply.")
                    callbacks["release"](0.20)
                    observations["quick_tap_state"] = daemon.bus.state
                    observations["quick_tap_hot_mic"] = daemon.bus.hot_mic_until
                    observations["quick_tap_reply"] = daemon.bus.reply

                    # 3. Live mode normal PTT release transitions smoothly to thinking (no idle dip)
                    callbacks["press"]()
                    fake_cap._ptt_active.clear()
                    callbacks["release"](0.60)
                    observations["live_release_state"] = daemon.bus.state
                    observations["live_release_reply"] = daemon.bus.reply
                    observations["live_release_engine"] = daemon.bus.active_engine

                    # 4. Switch to classic -> press plays Fish Audio ack and gates mic behind cue_done
                    daemon.set_voice_mode("classic")
                    callbacks["press"]()
                    observations["classic_ack_calls"] = daemon.acks.play_ack.call_count
                    observations["classic_cue_set_immediately"] = captured_cues[-1].is_set()

                    # 5. Switching back to live while loop runs triggers eager preconnect
                    pre_before = daemon.live.preconnect.await_count
                    daemon.set_voice_mode("live")
                    await asyncio.sleep(0.03)
                    observations["preconnect_on_switch"] = daemon.live.preconnect.await_count - pre_before

                    stop_file.write_text("stop", encoding="utf-8")

                orig_sleep = asyncio.sleep

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive_ptt())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                self.assertGreaterEqual(observations["preconnect_on_startup"], 1)
                self.assertEqual(observations["live_ack_calls"], 0)
                self.assertTrue(observations["live_cue_set_immediately"])
                self.assertEqual(observations["live_press_state"], "listening")
                self.assertEqual(observations["live_press_reply"], "")
                self.assertEqual(observations["live_press_engine"], "gemini_live")

                self.assertEqual(observations["quick_tap_state"], "idle")
                self.assertEqual(observations["quick_tap_hot_mic"], 0.0)

                self.assertEqual(observations["live_release_state"], "thinking")
                self.assertEqual(observations["live_release_reply"], "")
                self.assertEqual(observations["live_release_engine"], "gemini_live")

                self.assertEqual(observations["classic_ack_calls"], 1)
                self.assertFalse(observations["classic_cue_set_immediately"])
                self.assertGreaterEqual(observations["preconnect_on_switch"], 1)
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_play_music_fuzzy_artist_fallback_and_unduck_call(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        mock_ducker = MagicMock()
        daemon._ducker = mock_ducker
        with (
            patch.object(
                music_win,
                "play_local_inprocess",
                side_effect=[
                    music_win.MusicError("No tracks matched", code=2),
                    {"ok": True, "queue_count": 1, "active_track": {"title": "in the pool", "artist": "Kensuke Ushio"}},
                ],
            ) as m_play,
            patch.object(
                music_win,
                "match_local_music_request",
                return_value={"kind": "artist", "value": "Kensuke Ushio"},
            ) as m_match,
        ):
            res = asyncio.run(daemon._execute_live_tool("play_music", {"query": "Kenshiko", "mode": "artist"}))
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "local")
        self.assertIn("in the pool", res["playing"])
        m_match.assert_called_once_with("by Kenshiko")
        self.assertEqual(m_play.call_count, 2)
        mock_ducker.unduck_process.assert_called_once_with("mpv.exe")

    def test_ptt_release_during_preconnect_recovers_with_buffered_pcm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"

                async def _slow_preconnect() -> bool:
                    await asyncio.sleep(0.08)
                    daemon.live._ws = object()
                    daemon.live._setup_complete = True
                    daemon.live._ws_is_open = MagicMock(return_value=True)
                    return True

                daemon.live.preconnect = AsyncMock(side_effect=_slow_preconnect)
                daemon.live.interrupt = AsyncMock()
                daemon.live.begin_voice_turn = AsyncMock(return_value=True)
                daemon.live.push_pcm_chunk = AsyncMock()
                daemon.live.finish_voice_turn = AsyncMock(
                    return_value={"outcome": "ok", "reply": "Got it.", "transcript": "Hello", "elapsed_s": 0.4}
                )
                daemon.stt.transcribe_pcm = MagicMock(side_effect=AssertionError("Must not fall back to Classic STT"))
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()

                speech_pcm = b"\x00\x40" * 3200
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                utt_holder: list[bytes] = []

                def _fake_begin_ptt(*, listen_cue_done=None):
                    fake_cap._ptt_active.set()

                def _fake_end_ptt():
                    fake_cap._ptt_active.clear()
                    utt_holder.append(speech_pcm)
                    return True

                def _get_utt(timeout_s=0.0):
                    if utt_holder:
                        return utt_holder.pop(0)
                    return None

                fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.get_utterance.side_effect = _get_utt

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **_kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    return MagicMock()

                async def _drive() -> None:
                    await asyncio.sleep(0.02)
                    callbacks["press"]()
                    # Release while preconnect is still awaiting 0.08s
                    await asyncio.sleep(0.02)
                    callbacks["release"](0.50)
                    await asyncio.sleep(0.15)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                daemon.live.begin_voice_turn.assert_awaited_once()
                self.assertGreaterEqual(daemon.live.push_pcm_chunk.await_count, 1)
                daemon.live.finish_voice_turn.assert_awaited_once()
            finally:
                gideon_win.LOG_DIR = orig_log_dir


class TestLiveReflexSafetyNet(unittest.TestCase):
    def test_live_zero_tool_pause_hallucination_executes_safety_net(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=True, track_pids=False)
                daemon._say = MagicMock()
                summary = {
                    "outcome": "ok",
                    "transcript": "Pause the music.",
                    "reply": "Music is paused.",
                    "tool_calls": [],
                    "first_audio_s": 0.25,
                    "elapsed_s": 0.55,
                }
                with (
                    patch.object(
                        gideon_win,
                        "_exec_music_control_inprocess",
                        return_value={"ok": True, "action": "pause", "paused": True, "playing": False, "reply": "Paused."},
                    ) as m_ctrl,
                    self.assertLogs(gideon_win.logger, level="INFO") as logs,
                ):
                    completion = asyncio.run(daemon.handle_live_voice_turn(summary))

                m_ctrl.assert_called_once_with("pause")
                daemon._say.assert_not_called()
                self.assertTrue(completion["refresh_mpv"])
                self.assertEqual(completion["record"]["execution_status"], "reflex_safety_net:pause:ok=True")
                self.assertTrue(
                    any("[Live] Reflex safety-net executed pause after 0-tool Live turn" in msg for msg in logs.output)
                )
                turns_lines = (Path(tmpdir) / "turns.jsonl").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(turns_lines), 1)
                logged = json.loads(turns_lines[0])
                self.assertEqual(logged["execution_status"], "reflex_safety_net:pause:ok=True")
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_live_zero_tool_volume_and_resume_safety_net(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon._say = MagicMock()
                daemon._disarm_hot_mic = MagicMock()

                vol_summary = {
                    "outcome": "ok",
                    "transcript": "Set volume to 35 percent.",
                    "reply": "Volume set to 35.",
                    "tool_calls": [],
                    "first_audio_s": 0.2,
                    "elapsed_s": 0.4,
                }
                with patch.object(win_tools, "audio_control", return_value={"ok": True, "volume": 35}) as m_audio:
                    vol_comp = asyncio.run(daemon.handle_live_voice_turn(vol_summary))
                m_audio.assert_called_once_with("volume_set", 35)
                daemon._say.assert_not_called()
                self.assertEqual(vol_comp["record"]["execution_status"], "reflex_safety_net:volume_set:ok=True")

                res_summary = {
                    "outcome": "ok",
                    "transcript": "Resume the music",
                    "reply": "Resumed.",
                    "tool_calls": [],
                    "first_audio_s": 0.2,
                    "elapsed_s": 0.4,
                }
                with patch.object(
                    gideon_win,
                    "_exec_music_control_inprocess",
                    return_value={"ok": True, "action": "resume", "paused": False, "playing": True, "reply": "Resumed."},
                ) as m_ctrl:
                    res_comp = asyncio.run(daemon.handle_live_voice_turn(res_summary))
                m_ctrl.assert_called_once_with("resume")
                daemon._disarm_hot_mic.assert_called_once()
                self.assertEqual(res_comp["record"]["execution_status"], "reflex_safety_net:resume:ok=True")
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_live_safety_net_does_not_double_execute_when_tool_already_called(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                summary = {
                    "outcome": "ok",
                    "transcript": "Pause the music.",
                    "reply": "Paused.",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "name": "control_media",
                            "args": {"action": "pause"},
                            "result": {"ok": True, "paused": True},
                        }
                    ],
                    "first_audio_s": 0.2,
                    "elapsed_s": 0.5,
                }
                with patch.object(gideon_win, "_exec_music_control_inprocess") as m_ctrl:
                    completion = asyncio.run(daemon.handle_live_voice_turn(summary))
                m_ctrl.assert_not_called()
                self.assertIsNone(completion["safety_net"])
                self.assertEqual(completion["record"]["execution_status"], "tools=control_media")
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_live_safety_net_ignores_conversational_questions_and_interrupted_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                non_commands = [
                    ("ok", "I love pausing to listen to music"),
                    ("ok", "Can you pause the music when I leave?"),
                    ("ok", "Did you pause the music?"),
                    ("ok", "What song is playing?"),
                    ("ok", "Hold on, let me think"),
                    ("interrupted", "Pause the music."),
                ]
                with (
                    patch.object(gideon_win, "_exec_music_control_inprocess") as m_ctrl,
                    patch.object(win_tools, "audio_control") as m_audio,
                    patch.object(music_win, "control_loop_inprocess") as m_loop,
                ):
                    for outcome, transcript in non_commands:
                        with self.subTest(outcome=outcome, transcript=transcript):
                            comp = asyncio.run(
                                daemon.handle_live_voice_turn(
                                    {
                                        "outcome": outcome,
                                        "transcript": transcript,
                                        "reply": "Sure.",
                                        "tool_calls": [],
                                        "elapsed_s": 0.3,
                                    }
                                )
                            )
                            self.assertIsNone(comp["safety_net"])
                m_ctrl.assert_not_called()
                m_audio.assert_not_called()
                m_loop.assert_not_called()
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_run_daemon_live_zero_tool_pause_executes_safety_net_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.begin_voice_turn = AsyncMock(return_value=True)
                daemon.live.push_pcm_chunk = AsyncMock()
                daemon.live.finish_voice_turn = AsyncMock(
                    return_value={
                        "outcome": "ok",
                        "transcript": "Pause the music.",
                        "reply": "Music is paused.",
                        "tool_calls": [],
                        "first_audio_s": 0.2,
                        "elapsed_s": 0.4,
                    }
                )
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()

                speech_pcm = b"\x00\x40" * 4000
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                calls = {"n": 0}

                def _get_utt(timeout_s=0.0):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        return speech_pcm
                    stop_file.write_text("stop", encoding="utf-8")
                    return None

                fake_cap.get_utterance.side_effect = _get_utt

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", return_value=MagicMock()),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False) as m_mpv_active,
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                    patch.object(
                        gideon_win,
                        "_exec_music_control_inprocess",
                        return_value={"ok": True, "action": "pause", "paused": True, "playing": False, "reply": "Paused."},
                    ) as m_ctrl,
                ):
                    rc = asyncio.run(gideon_win.run_daemon(cli_mode=False))

                self.assertEqual(rc, 0)
                m_ctrl.assert_called_once_with("pause")
                self.assertGreaterEqual(m_mpv_active.call_count, 2)
            finally:
                gideon_win.LOG_DIR = orig_log_dir


class TestDictationClipboardAndChord(unittest.TestCase):
    def test_copy_to_clipboard_and_paste_text_win32_mocked_and_empty_guard(self) -> None:
        import ctypes

        # Empty-text guard
        empty_copy = win_tools.copy_to_clipboard("")
        self.assertFalse(empty_copy["ok"])
        self.assertEqual(empty_copy["chars"], 0)
        empty_paste = win_tools.paste_text("")
        self.assertFalse(empty_paste["ok"])
        self.assertEqual(empty_paste["chars"], 0)

        fake_u32 = MagicMock()
        fake_k32 = MagicMock()
        # Simulate momentary clipboard lock on 1st OpenClipboard attempt, then success
        fake_u32.OpenClipboard.side_effect = [0, 1]
        fake_u32.EmptyClipboard.return_value = 1
        fake_k32.GlobalAlloc.return_value = 0x1111
        fake_k32.GlobalLock.return_value = 0x2222
        fake_u32.SetClipboardData.return_value = 0x1111
        # Simulate RAlt (0xA5) and RShift (0xA1) still reported held -> must be released before Ctrl+V
        fake_u32.GetAsyncKeyState.side_effect = lambda vk: 0x8000 if vk in (0xA5, 0xA1) else 0
        # 2 modifier keyups + 4 Ctrl+V events = 6 events
        fake_u32.SendInput.return_value = 6

        with (
            patch.object(win_tools, "_win32", return_value=(fake_u32, fake_k32)),
            patch.object(ctypes, "memmove") as m_memmove,
            patch.object(time, "sleep") as m_sleep,
        ):
            res = win_tools.paste_text("Hello dictation!", settle_s=0.04)

        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "pasted")
        self.assertTrue(res["copied"])
        self.assertTrue(res["pasted"])
        self.assertEqual(res["chars"], len("Hello dictation!"))
        self.assertEqual(res["text"], "Hello dictation!")
        self.assertEqual(fake_u32.OpenClipboard.call_count, 2)
        fake_u32.EmptyClipboard.assert_called_once()
        fake_u32.SetClipboardData.assert_called_once_with(win_tools._CF_UNICODETEXT, 0x1111)
        fake_k32.GlobalFree.assert_not_called()
        fake_u32.CloseClipboard.assert_called_once()
        m_memmove.assert_called_once()
        self.assertGreaterEqual(m_sleep.call_count, 2)
        fake_u32.SendInput.assert_called_once()
        self.assertEqual(fake_u32.SendInput.call_args.args[0], 6)

        # trailing_space=True appends a single space when missing, and avoids doubling whitespace
        fake_u32.OpenClipboard.side_effect = None
        fake_u32.OpenClipboard.return_value = 1
        fake_u32.SendInput.return_value = 6
        with (
            patch.object(win_tools, "_win32", return_value=(fake_u32, fake_k32)),
            patch.object(ctypes, "memmove"),
            patch.object(time, "sleep"),
        ):
            ts_added = win_tools.paste_text("First sentence.", settle_s=0.0, trailing_space=True)
            ts_kept = win_tools.paste_text("Already spaced ", settle_s=0.0, trailing_space=True)
            ts_nl = win_tools.paste_text("Line break\n", settle_s=0.0, trailing_space=True)
        self.assertTrue(ts_added["ok"])
        self.assertEqual(ts_added["text"], "First sentence. ")
        self.assertEqual(ts_added["chars"], len("First sentence. "))
        self.assertEqual(ts_kept["text"], "Already spaced ")
        self.assertEqual(ts_nl["text"], "Line break\n")

        # SendInput failure still reports copied=True cleanly
        fake_u32.OpenClipboard.side_effect = None
        fake_u32.OpenClipboard.return_value = 1
        fake_u32.GetAsyncKeyState.side_effect = None
        fake_u32.GetAsyncKeyState.return_value = 0
        fake_u32.SendInput.return_value = 0
        with (
            patch.object(win_tools, "_win32", return_value=(fake_u32, fake_k32)),
            patch.object(ctypes, "memmove"),
            patch.object(time, "sleep"),
        ):
            fail_res = win_tools.paste_text("Fallback clip", settle_s=0.0)
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["action"], "copied")
        self.assertTrue(fail_res["copied"])
        self.assertFalse(fail_res["pasted"])

    def test_execute_live_tool_dictate_text_paste_and_copy(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        with (
            patch.object(
                win_tools,
                "paste_text",
                return_value={"ok": True, "action": "pasted", "chars": 11, "text": "hello world"},
            ) as m_paste,
            patch.object(
                win_tools,
                "copy_to_clipboard",
                return_value={"ok": True, "action": "copied", "chars": 11, "text": "hello world"},
            ) as m_copy,
        ):
            r_paste = asyncio.run(daemon._execute_live_tool("dictate_text", {"text": "  hello world  ", "paste": True}))
            r_default = asyncio.run(daemon._execute_live_tool("dictate_text", {"text": "hello world"}))
            r_copy = asyncio.run(daemon._execute_live_tool("dictate_text", {"text": "hello world", "paste": False}))
            r_empty = asyncio.run(daemon._execute_live_tool("dictate_text", {"text": "   "}))

        self.assertEqual(r_paste, {"ok": True, "action": "pasted", "chars": 11, "text": "hello world"})
        self.assertEqual(r_default, {"ok": True, "action": "pasted", "chars": 11, "text": "hello world"})
        self.assertEqual(r_copy, {"ok": True, "action": "copied", "chars": 11, "text": "hello world"})
        self.assertFalse(r_empty["ok"])
        self.assertEqual(m_paste.call_count, 2)
        m_copy.assert_called_once_with("hello world")

    def test_hotkey_listener_ralt_rshift_chord_both_orderings_and_ralt_ptt(self) -> None:
        # 1. Standard spec (alt+space): RAlt then RShift activates dictation; releasing either stops it
        listener = gideon_win.WinHotkeyListener(
            "alt+space",
            lambda: None,
            lambda _h: None,
            on_dictation_press=lambda: None,
            on_dictation_release=lambda _h: None,
        )
        # RAlt down (first key passes through), then RShift down (swallowed, triggers dictation_press)
        self.assertIsNone(listener._handle_key_event(0xA5, True, False, flags=0x21))
        self.assertEqual(listener._handle_key_event(0xA1, True, False, flags=0x20), 1)
        # Repeat while held is swallowed
        self.assertEqual(listener._handle_key_event(0xA1, True, False, flags=0x20), 1)
        # Release RAlt first (was not swallowed -> passes through so Alt never sticks), then release RShift (swallowed)
        self.assertIsNone(listener._handle_key_event(0xA5, False, True, flags=0x81))
        self.assertEqual(listener._handle_key_event(0xA1, False, True, flags=0x80), 1)

        ev1 = listener._cb_queue.get_nowait()
        ev2 = listener._cb_queue.get_nowait()
        self.assertEqual(ev1, ("dictation_press", None))
        self.assertEqual(ev2[0], "dictation_release")
        self.assertTrue(listener._cb_queue.empty())

        # 2. Reverse order (RShift then RAlt) even with solo `ralt` PTT spec must trigger dictation, not normal PTT
        listener2 = gideon_win.WinHotkeyListener(
            "ralt",
            lambda: None,
            lambda _h: None,
            on_dictation_press=lambda: None,
            on_dictation_release=lambda _h: None,
        )
        self.assertIsNone(listener2._handle_key_event(0xA1, True, False, flags=0x00))
        self.assertEqual(listener2._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener2._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertIsNone(listener2._handle_key_event(0xA1, False, True, flags=0x80))

        self.assertEqual(listener2._cb_queue.get_nowait(), ("dictation_press", None))
        self.assertEqual(listener2._cb_queue.get_nowait()[0], "dictation_release")
        self.assertTrue(listener2._cb_queue.empty())

    def test_run_daemon_dictation_ptt_live_stt_and_groq_fallback_never_calls_live_or_codex(self) -> None:
        for use_live_stt in (True, False):
            with self.subTest(use_live_stt=use_live_stt), tempfile.TemporaryDirectory() as tmpdir:
                orig_log_dir = gideon_win.LOG_DIR
                stop_file = Path(tmpdir) / "stop.signal"
                try:
                    gideon_win.LOG_DIR = Path(tmpdir)
                    daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                    daemon.voice_mode = "live"
                    daemon.live.preconnect = AsyncMock(return_value=True)
                    daemon.live.begin_voice_turn = AsyncMock(
                        side_effect=AssertionError("Dictation must NEVER call daemon.live.begin_voice_turn")
                    )
                    daemon.live.finish_voice_turn = AsyncMock(
                        side_effect=AssertionError("Dictation must NEVER call daemon.live.finish_voice_turn")
                    )
                    daemon.live.interrupt = AsyncMock()
                    daemon.live.abort_audio_now = MagicMock()
                    daemon.codex.start = AsyncMock()
                    daemon.codex.send_prompt = AsyncMock(
                        side_effect=AssertionError("Dictation must NEVER call daemon.codex.send_prompt")
                    )
                    daemon.tts.abort_active_speech = MagicMock()
                    daemon.tts.interrupt = AsyncMock()
                    daemon.acks.play_ack = MagicMock(
                        side_effect=AssertionError("Dictation must NEVER play Fish Audio ack")
                    )
                    daemon.close = AsyncMock()

                    fake_live_stt_sess = MagicMock()
                    daemon.stt.live_streaming_enabled = MagicMock(return_value=use_live_stt)
                    daemon.stt.create_live_session = MagicMock(return_value=fake_live_stt_sess if use_live_stt else None)
                    expected_text = (
                        "Ship the dictation chord cleanly."
                        if use_live_stt
                        else "Fallback Groq Whisper transcript."
                    )
                    daemon.stt.transcribe_with_live_fallback = MagicMock(
                        return_value=(expected_text, "gemini_transcribe_live")
                    )
                    daemon.stt.active_backend = MagicMock(return_value="groq")
                    daemon.stt.transcribe_pcm = MagicMock(return_value=expected_text)

                    speech_pcm = b"\x00\x40" * 4000
                    fake_cap = MagicMock()
                    fake_cap.sample_rate = 16000
                    fake_cap.block_frames = 1280
                    fake_cap._ptt_active = threading.Event()
                    fake_cap._hot_mic_capturing = False
                    fake_cap._utterance_queue = MagicMock()
                    fake_cap._utterance_queue.empty.return_value = True
                    utt_holder: list[bytes] = []

                    def _fake_begin_ptt(*, listen_cue_done=None):
                        fake_cap._ptt_active.set()

                    def _fake_end_ptt():
                        fake_cap._ptt_active.clear()
                        utt_holder.append(speech_pcm)
                        return True

                    fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                    fake_cap.end_ptt.side_effect = _fake_end_ptt
                    fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                    callbacks: dict[str, Any] = {}

                    def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                        callbacks["press"] = on_press
                        callbacks["release"] = on_release
                        callbacks["dict_press"] = kw["on_dictation_press"]
                        callbacks["dict_release"] = kw["on_dictation_release"]
                        return MagicMock()

                    hud_states: list[tuple[str, str, str, str]] = []
                    orig_set_state = daemon.bus.set_state

                    def _spy_set_state(state, detail="", **kw):
                        hud_states.append((state, detail, str(kw.get("reply") or ""), str(kw.get("transcript") or "")))
                        return orig_set_state(state, detail, **kw)

                    daemon.bus.set_state = _spy_set_state

                    async def _drive() -> None:
                        await asyncio.sleep(0.03)
                        callbacks["dict_press"]()
                        if use_live_stt:
                            on_interim_cb = daemon.stt.create_live_session.call_args.kwargs.get("on_interim")
                            if callable(on_interim_cb):
                                on_interim_cb("Ship the dictation")
                        await asyncio.sleep(0.02)
                        callbacks["dict_release"](0.55)
                        await asyncio.sleep(0.22)
                        stop_file.write_text("stop", encoding="utf-8")

                    async def _run_all() -> int:
                        driver = asyncio.create_task(_drive())
                        rc = await gideon_win.run_daemon(cli_mode=False)
                        await driver
                        return rc

                    with (
                        patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                        patch.object(gideon_win, "GideonWindows", return_value=daemon),
                        patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                        patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                        patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                        patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                        patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                        patch.object(gideon_win, "_start_tray", return_value=None),
                        patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                        patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                        patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                        patch.object(gideon_win.music_win, "load_library", return_value=[]),
                        patch.object(
                            win_tools,
                            "paste_text",
                            return_value={
                                "ok": True,
                                "action": "pasted",
                                "chars": len(expected_text) + 1,
                                "text": expected_text + " ",
                            },
                        ) as m_paste,
                    ):
                        rc = asyncio.run(_run_all())

                    self.assertEqual(rc, 0)
                    daemon.tts.abort_active_speech.assert_called()
                    daemon.live.abort_audio_now.assert_called()
                    m_paste.assert_called_once()
                    self.assertEqual(m_paste.call_args.args, (expected_text,))
                    self.assertTrue(m_paste.call_args.kwargs.get("trailing_space"))
                    self.assertIn("expected_hwnd", m_paste.call_args.kwargs)
                    daemon.live.begin_voice_turn.assert_not_awaited()
                    daemon.live.finish_voice_turn.assert_not_awaited()
                    daemon.codex.send_prompt.assert_not_awaited()
                    daemon.acks.play_ack.assert_not_called()

                    if use_live_stt:
                        daemon.stt.create_live_session.assert_called_once()
                        self.assertTrue(daemon.stt.create_live_session.call_args.kwargs.get("continuous"))
                        daemon.stt.transcribe_with_live_fallback.assert_called_once()
                        self.assertIn(("transcribing", "Transcribing", "", "Ship the dictation"), hud_states)
                    else:
                        daemon.stt.transcribe_pcm.assert_called_once()

                    self.assertIn(("transcribing", "Transcribing", "", ""), hud_states)
                    expected_stop_detail = "Finalizing" if use_live_stt else "Transcribing recorded audio"
                    self.assertIn(("transcribing", expected_stop_detail, "", ""), hud_states)
                    self.assertIn(("transcribing", "Pasted", "", ""), hud_states)
                    self.assertFalse(any(st == "listening" for (st, _d, _r, _t) in hud_states))
                    self.assertFalse(any(st == "thinking" for (st, _d, _r, _t) in hud_states))
                    self.assertEqual(daemon.bus.state, "transcribing")
                    self.assertEqual(daemon.bus.detail, "Pasted")
                    self.assertEqual(daemon.bus.active_engine, "dictation")
                    self.assertEqual(daemon.bus.reply, "")

                    turns_lines = (Path(tmpdir) / "turns.jsonl").read_text(encoding="utf-8").splitlines()
                    self.assertEqual(len(turns_lines), 1)
                    logged = json.loads(turns_lines[0])
                    self.assertEqual(logged["handled_by"], "dictation")
                    self.assertEqual(logged["intent"], "dictation")
                    self.assertEqual(logged["transcript"], expected_text)
                    self.assertEqual(
                        logged["actual_backend"],
                        "gemini_transcribe_live" if use_live_stt else "groq",
                    )
                finally:
                    gideon_win.LOG_DIR = orig_log_dir

    def test_audio_capture_ptt_no_20s_cutoff_and_transcribing_reconcile(self) -> None:
        # PTT capture must allow >= 300s (no 20s hot-mic cutoff!)
        speech_chunk = b"\x00\x30" * 1280  # 80ms @ 16kHz mono PCM16
        total_blocks = 3800  # 304.0 seconds
        with patch.object(gideon_win, "resolve_input_device", return_value=(1, "test mic")):
            cap = gideon_win.WinAudioCapture()

        cue_done = threading.Event()
        cue_done.set()
        cap.begin_ptt(listen_cue_done=cue_done)
        stream = MagicMock()
        stream.__enter__.return_value = stream
        seen = {"n": 0}

        def _read(_frames):
            seen["n"] += 1
            if seen["n"] >= total_blocks:
                cap._stop.set()
            return speech_chunk, False

        stream.read.side_effect = _read
        with (
            patch("sounddevice.RawInputStream", return_value=stream),
            patch.object(gideon_win, "write_audio_level"),
        ):
            cap._run()

        with cap._ptt_lock:
            captured = b"".join(cap._ptt_frames)
        self.assertEqual(len(captured), total_blocks * len(speech_chunk))
        self.assertGreaterEqual(len(captured) / float(cap.sample_rate * 2), 300.0)

        # reconcile_listening_state also recovers orphaned 'transcribing' state once inactive
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.bus.set_state("transcribing", detail="Transcribing")
        cap._ptt_active.clear()
        self.assertTrue(
            gideon_win.reconcile_listening_state(daemon, cap, hot_mic_now=False, turn_active=False)
        )
        self.assertEqual(daemon.bus.state, "idle")

    def test_ralt_then_rshift_press_order_cancels_live_preconnect_without_stray_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"

                async def _slow_preconnect() -> bool:
                    await asyncio.sleep(0.08)
                    return True

                daemon.live.preconnect = AsyncMock(side_effect=_slow_preconnect)
                daemon.live.begin_voice_turn = AsyncMock(return_value=True)
                daemon.live.finish_voice_turn = AsyncMock(
                    side_effect=AssertionError("Must never start a Live voice turn when transitioning to dictation")
                )
                daemon.live.interrupt = AsyncMock()
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()
                daemon.stt.live_streaming_enabled = MagicMock(return_value=True)
                daemon.stt.create_live_session = MagicMock(return_value=MagicMock())
                daemon.stt.transcribe_with_live_fallback = MagicMock(
                    return_value=("Clean dictation after ralt transition.", "gemini_transcribe_live")
                )

                speech_pcm = b"\x00\x40" * 4000
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                utt_holder: list[bytes] = []

                def _fake_begin_ptt(*, listen_cue_done=None):
                    fake_cap._ptt_active.set()

                def _fake_end_ptt():
                    fake_cap._ptt_active.clear()
                    utt_holder.append(speech_pcm)
                    return True

                fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    callbacks["dict_press"] = kw["on_dictation_press"]
                    callbacks["dict_release"] = kw["on_dictation_release"]
                    return MagicMock()

                observed_states: list[tuple[str, str]] = []
                orig_set_state = daemon.bus.set_state

                def _spy(state, detail="", **kw):
                    observed_states.append((state, detail))
                    return orig_set_state(state, detail, **kw)

                daemon.bus.set_state = _spy

                async def _drive() -> None:
                    await asyncio.sleep(0.02)
                    # Simulate RAlt pressed 30ms before RShift
                    callbacks["press"]()
                    await asyncio.sleep(0.03)
                    callbacks["dict_press"]()
                    # Wait past slow preconnect window: state must remain 'transcribing', NEVER revert to 'listening'
                    await asyncio.sleep(0.10)
                    observed_states.append(("check_during_hold", daemon.bus.state))
                    callbacks["dict_release"](0.60)
                    await asyncio.sleep(0.20)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                    patch.object(
                        win_tools,
                        "paste_text",
                        return_value={"ok": True, "action": "pasted", "chars": 40, "text": "Clean dictation after ralt transition. "},
                    ) as m_paste,
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                daemon.live.begin_voice_turn.assert_not_awaited()
                daemon.live.finish_voice_turn.assert_not_awaited()
                self.assertIn(("check_during_hold", "transcribing"), observed_states)
                # Once dict_press transitioned to 'transcribing', 'listening' must never reappear
                idx_trans = observed_states.index(("transcribing", "Transcribing"))
                after_trans = [st for (st, _d) in observed_states[idx_trans:]]
                self.assertNotIn("listening", after_trans)
                m_paste.assert_called_once()
                self.assertEqual(m_paste.call_args.args, ("Clean dictation after ralt transition.",))
                self.assertTrue(m_paste.call_args.kwargs.get("trailing_space"))
                self.assertIn("expected_hwnd", m_paste.call_args.kwargs)
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_hotkey_listener_double_tap_ralt_hands_free_lock_and_escape(self) -> None:
        listener = gideon_win.WinHotkeyListener(
            "ralt",
            lambda: None,
            lambda _h: None,
            on_dictation_press=lambda: None,
            on_dictation_release=lambda _h: None,
            on_ptt_lock=lambda: None,
            on_lock_cancel=lambda _m: None,
        )
        # Tap 1: press & quick release
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertFalse(listener.ptt_locked)

        # Tap 2 within 0.40s -> locks hands-free PTT; releasing RAlt keeps it active
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertTrue(listener.ptt_locked)
        # Auto-repeat while held on tap 2 must not unlock
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertTrue(listener.ptt_locked)
        # Release tap 2 -> stays locked!
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertTrue(listener.ptt_locked)
        self.assertTrue(listener._active)

        events = []
        while not listener._cb_queue.empty():
            events.append(listener._cb_queue.get_nowait())
        self.assertEqual(events[0], ("press", None))
        self.assertEqual(events[1][0], "release")
        self.assertEqual(events[2], ("press", None))
        self.assertEqual(events[3], ("ptt_lock", None))
        self.assertEqual(len(events), 4)

        # Tap 3: single RAlt tap exits hands-free lock & dispatches release with held >= 0.5s
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertFalse(listener.ptt_locked)
        self.assertFalse(listener._active)

        end_ev = listener._cb_queue.get_nowait()
        self.assertEqual(end_ev[0], "release")
        self.assertGreaterEqual(end_ev[1], 0.5)
        self.assertTrue(listener._cb_queue.empty())

        # Re-lock and cancel via Esc
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertTrue(listener.ptt_locked)
        while not listener._cb_queue.empty():
            listener._cb_queue.get_nowait()

        self.assertEqual(listener._handle_key_event(0x1B, True, False, flags=0x00), 1)
        self.assertEqual(listener._handle_key_event(0x1B, False, True, flags=0x80), 1)
        self.assertFalse(listener.ptt_locked)
        self.assertFalse(listener._active)
        self.assertEqual(listener._cb_queue.get_nowait(), ("lock_cancel", "ptt"))
        self.assertTrue(listener._cb_queue.empty())

    def test_hotkey_listener_double_tap_dictation_chord_and_rshift_while_ralt_held(self) -> None:
        # 1. Double-tap RAlt + RShift -> hands-free dictation lock -> single RAlt tap ends & dispatches release
        listener = gideon_win.WinHotkeyListener(
            "ralt",
            lambda: None,
            lambda _h: None,
            on_dictation_press=lambda: None,
            on_dictation_release=lambda _h: None,
            on_dictation_lock=lambda: None,
            on_lock_cancel=lambda _m: None,
        )
        # Tap 1: RAlt + RShift down & up
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertEqual(listener._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertFalse(listener.dictation_locked)

        # Tap 2: RAlt + RShift down within 0.45s -> locks!
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertTrue(listener.dictation_locked)
        # Release both keys -> stays locked!
        self.assertEqual(listener._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertTrue(listener.dictation_locked)
        self.assertTrue(listener._dictation_active)

        evs = []
        while not listener._cb_queue.empty():
            evs.append(listener._cb_queue.get_nowait())
        self.assertIn(("dictation_lock", None), evs)
        self.assertEqual(evs[-1], ("dictation_lock", None))

        # Single RAlt tap ends hands-free dictation lock & dispatches dictation_release (>= 0.5s)
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertFalse(listener.dictation_locked)
        self.assertFalse(listener._dictation_active)
        rel_ev = listener._cb_queue.get_nowait()
        self.assertEqual(rel_ev[0], "dictation_release")
        self.assertGreaterEqual(rel_ev[1], 0.5)
        self.assertTrue(listener._cb_queue.empty())

        # 2. Hold RAlt, double-tap RShift -> hands-free dictation lock -> release all -> RAlt+RShift tap ends
        listener2 = gideon_win.WinHotkeyListener(
            "ralt",
            lambda: None,
            lambda _h: None,
            on_dictation_press=lambda: None,
            on_dictation_release=lambda _h: None,
            on_dictation_lock=lambda: None,
            on_lock_cancel=lambda _m: None,
        )
        # Hold RAlt, tap RShift #1
        self.assertEqual(listener2._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener2._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertEqual(listener2._handle_key_event(0xA1, False, True, flags=0x80), 1)
        # RAlt auto-repeat while RAlt stays held between RShift taps must NOT trigger stray PTT press
        self.assertEqual(listener2._handle_key_event(0xA5, True, False, flags=0x21), 1)
        # Tap RShift #2 while RAlt is still held -> locks dictation!
        self.assertEqual(listener2._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertTrue(listener2.dictation_locked)
        # Release RShift & RAlt -> stays locked!
        self.assertEqual(listener2._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertEqual(listener2._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertTrue(listener2.dictation_locked)

        evs2 = []
        while not listener2._cb_queue.empty():
            evs2.append(listener2._cb_queue.get_nowait())
        self.assertEqual(
            [e[0] for e in evs2],
            ["press", "dictation_press", "dictation_release", "dictation_press", "dictation_lock"],
        )

        # Single tap RAlt + RShift ends dictation lock
        self.assertEqual(listener2._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener2._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertEqual(listener2._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertEqual(listener2._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertFalse(listener2.dictation_locked)
        end_ev2 = listener2._cb_queue.get_nowait()
        self.assertEqual(end_ev2[0], "dictation_release")
        self.assertGreaterEqual(end_ev2[1], 0.5)
        self.assertTrue(listener2._cb_queue.empty())

        # 3. Esc exits dictation lock cleanly
        self.assertEqual(listener2._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener2._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertEqual(listener2._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertEqual(listener2._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertEqual(listener2._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener2._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertEqual(listener2._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertEqual(listener2._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertTrue(listener2.dictation_locked)
        while not listener2._cb_queue.empty():
            listener2._cb_queue.get_nowait()

        self.assertEqual(listener2._handle_key_event(0x1B, True, False, flags=0x00), 1)
        self.assertEqual(listener2._handle_key_event(0x1B, False, True, flags=0x80), 1)
        self.assertFalse(listener2.dictation_locked)
        self.assertEqual(listener2._cb_queue.get_nowait(), ("lock_cancel", "dictation"))

    def test_run_daemon_double_tap_locks_cancel_first_tap_hot_mic_and_empty_dictation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.begin_voice_turn = AsyncMock(return_value=True)
                daemon.live.finish_voice_turn = AsyncMock(
                    return_value={"outcome": "ok", "reply": "Locked voice worked.", "transcript": "Hello locked."}
                )
                daemon.live.interrupt = AsyncMock()
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()
                daemon.stt.live_streaming_enabled = MagicMock(return_value=True)
                daemon.stt.create_live_session = MagicMock(return_value=MagicMock())
                daemon.stt.transcribe_with_live_fallback = MagicMock(
                    return_value=("Locked dictation worked.", "gemini_transcribe_live")
                )

                speech_pcm = b"\x00\x40" * 4000
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                utt_holder: list[bytes] = []

                def _fake_begin_ptt(*, listen_cue_done=None):
                    fake_cap._ptt_active.set()

                def _fake_end_ptt():
                    fake_cap._ptt_active.clear()
                    utt_holder.append(speech_pcm)
                    return True

                fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    callbacks["ptt_lock"] = kw["on_ptt_lock"]
                    callbacks["dict_press"] = kw["on_dictation_press"]
                    callbacks["dict_release"] = kw["on_dictation_release"]
                    callbacks["dict_lock"] = kw["on_dictation_lock"]
                    callbacks["lock_cancel"] = kw["on_lock_cancel"]
                    return MagicMock()

                observed_details: list[tuple[str, str]] = []
                orig_set_state = daemon.bus.set_state

                def _spy(state, detail="", **kw):
                    observed_details.append((state, detail))
                    return orig_set_state(state, detail, **kw)

                daemon.bus.set_state = _spy

                async def _drive() -> None:
                    await asyncio.sleep(0.03)
                    # 1. Double-tap PTT: tap 1 short release stays idle (no hot-mic), tap 2 locks hands-free
                    callbacks["press"]()
                    callbacks["release"](0.10)
                    self.assertEqual(daemon.bus.hot_mic_until, 0.0)
                    callbacks["press"]()
                    callbacks["ptt_lock"]()
                    self.assertEqual(daemon.bus.hot_mic_until, 0.0)
                    self.assertEqual(daemon.bus.detail, "PTT (Locked)")
                    await asyncio.sleep(0.05)
                    # Release locked PTT after speaking
                    callbacks["release"](0.55)
                    await asyncio.sleep(0.15)

                    # 2. Double-tap Dictation: tap 1 (<0.35s) must NOT call end_ptt/paste; tap 2 locks!
                    callbacks["dict_press"]()
                    callbacks["dict_release"](0.10)
                    self.assertEqual(fake_cap.end_ptt.call_count, 1)  # Only from PTT above!
                    callbacks["dict_press"]()
                    callbacks["dict_lock"]()
                    self.assertEqual(daemon.bus.state, "transcribing")
                    self.assertEqual(daemon.bus.detail, "Transcribing (Locked)")
                    await asyncio.sleep(0.05)
                    callbacks["dict_release"](0.55)
                    await asyncio.sleep(0.20)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                    patch.object(
                        win_tools,
                        "paste_text",
                        return_value={"ok": True, "action": "pasted", "chars": 25, "text": "Locked dictation worked. "},
                    ) as m_paste,
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                self.assertIn(("listening", "PTT (Locked)"), observed_details)
                self.assertIn(("transcribing", "Transcribing (Locked)"), observed_details)
                daemon.live.finish_voice_turn.assert_awaited_once()
                m_paste.assert_called_once()
                self.assertEqual(m_paste.call_args.args, ("Locked dictation worked.",))
                self.assertTrue(m_paste.call_args.kwargs.get("trailing_space"))
                self.assertIn("expected_hwnd", m_paste.call_args.kwargs)
            finally:
                gideon_win.LOG_DIR = orig_log_dir


class TestAskGideonAndWarmFollowup(unittest.TestCase):
    def test_ask_gideon_empty_args_reads_prior_jori_turn_streams_codex_and_sets_warm_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            conv_path = Path(tmpdir) / "conversation.json"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(
                    speak_enabled=False,
                    track_pids=False,
                    conversation_path=conv_path,
                )
                daemon.voice_mode = "live"
                daemon.live.enter_delegated_silence = MagicMock()

                # Seed a prior Jori turn in shared conversation ledger
                asyncio.run(
                    daemon.handle_live_voice_turn(
                        {
                            "outcome": "ok",
                            "transcript": "Compare BGE and E5 embeddings.",
                            "reply": "They are both embedding models.",
                            "tool_calls": [],
                            "elapsed_s": 0.4,
                        }
                    )
                )

                # Stub TTS exposing current_gen / wait_until_done_detailed / sentences_played
                class _StubTTS:
                    def __init__(self) -> None:
                        self._gen = 7
                        self.sentences_played = 2

                    def current_gen(self) -> int:
                        return self._gen

                    async def wait_until_done_detailed(self, timeout_s: float = 60.0) -> dict[str, Any]:
                        return {"delivery": "delivered", "played_through_sentence": 2, "gen": self._gen}

                    def is_busy(self) -> bool:
                        return False

                daemon.tts = _StubTTS()
                daemon.hydrogen.api_keys = ("test-key",)
                daemon.hydrogen.send_prompt = AsyncMock(
                    return_value="Gideon here. BGE uses RetroMAE pretraining with contrastive fine-tuning, while E5 trains on weakly supervised CCPairs."
                )
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=AssertionError("Ask Gideon must prefer Helium/Hydrogen when keys exist, not silently punt to Codex")
                )

                res = asyncio.run(daemon._execute_live_tool("ask_gideon", {}))

                self.assertTrue(res["ok"])
                self.assertTrue(res["_spoken_directly"])
                self.assertEqual(res["_scheduling"], "SILENT")
                self.assertEqual(res["delivery"], "delivered")
                self.assertEqual(res["turn_id"], 1)
                daemon.live.enter_delegated_silence.assert_called_once()
                daemon.hydrogen.send_prompt.assert_awaited_once()
                daemon.codex.send_prompt.assert_not_awaited()
                self.assertTrue(daemon.hydrogen.send_prompt.await_args.kwargs["speak"])
                h_ctx_prefix = str(daemon.hydrogen.send_prompt.await_args.kwargs.get("context_prefix") or "")
                h_body = str(daemon.hydrogen.send_prompt.await_args.args[0])
                combined_prompt = f"{h_ctx_prefix}\n{h_body}"
                self.assertIn("Compare BGE and E5 embeddings.", combined_prompt)
                self.assertIn("They are both embedding models.", combined_prompt)
                self.assertIn("You are Gideon joining an ongoing conversation", combined_prompt)

                # Verify conversation.json recorded Gideon's response on Turn 1
                saved = json.loads(conv_path.read_text(encoding="utf-8"))
                self.assertEqual(len(saved["turns"]), 1)
                speakers = [r["speaker"] for r in saved["turns"][0]["responses"]]
                self.assertEqual(speakers, ["jori", "gideon"])
                gideon_resp = saved["turns"][0]["responses"][1]
                self.assertEqual(gideon_resp["engine"], "hydrogen")
                self.assertEqual(gideon_resp["delivery"], "delivered")
                self.assertEqual(gideon_resp["played_through_sentence"], 2)

                # Warm window active for ~45s
                self.assertTrue(daemon.is_gideon_warm())
                self.assertGreater(daemon._gideon_warm_until, time.monotonic() + 30.0)
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_deterministic_ask_gideon_safety_net_on_zero_tool_live_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            conv_path = Path(tmpdir) / "conversation.json"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(
                    speak_enabled=False,
                    track_pids=False,
                    conversation_path=conv_path,
                )
                daemon.voice_mode = "live"
                daemon.live.abort_audio_now = MagicMock()
                daemon.tts.wait_until_done = AsyncMock()
                daemon.hydrogen.api_keys = ("test-key",)
                daemon.hydrogen.send_prompt = AsyncMock(
                    return_value="Gideon here. Embedding models map text into dense vectors for cosine retrieval."
                )
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=AssertionError("Ask Gideon safety-net must hit Helium/Hydrogen, not Codex")
                )

                # 1. Seed prior Jori turn
                asyncio.run(
                    daemon.handle_live_voice_turn(
                        {
                            "outcome": "ok",
                            "transcript": "Explain embedding models.",
                            "reply": "They turn text into numbers.",
                            "tool_calls": [],
                            "elapsed_s": 0.3,
                        }
                    )
                )

                # 2. Live returns 0 tool calls on "Ask Gideon." -> safety net triggers run_gideon_handoff
                comp = asyncio.run(
                    daemon.handle_live_voice_turn(
                        {
                            "outcome": "ok",
                            "transcript": "Ask Gideon.",
                            "reply": "Sure.",
                            "tool_calls": [],
                            "elapsed_s": 0.25,
                        }
                    )
                )
                self.assertIsNotNone(comp["safety_net"])
                self.assertEqual(comp["safety_net"]["kind"], "ask_gideon")
                self.assertTrue(comp["safety_net"]["ok"])
                daemon.hydrogen.send_prompt.assert_awaited_once()
                daemon.codex.send_prompt.assert_not_awaited()
                self.assertTrue(daemon.hydrogen.send_prompt.await_args.kwargs["speak"])
                self.assertTrue(daemon.is_gideon_warm())

                # 3. Conversational mention ("Did you ask Gideon yesterday?") must NOT trigger safety net
                daemon.hydrogen.send_prompt.reset_mock()
                comp_non = asyncio.run(
                    daemon.handle_live_voice_turn(
                        {
                            "outcome": "ok",
                            "transcript": "Did you ask Gideon yesterday?",
                            "reply": "No, that wasn't me.",
                            "tool_calls": [],
                            "elapsed_s": 0.2,
                        }
                    )
                )
                self.assertIsNone(comp_non["safety_net"])
                daemon.hydrogen.send_prompt.assert_not_awaited()
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_warm_45s_followup_routes_to_gideon_preserves_on_media_reflex_and_exits_on_ask_jori(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            conv_path = Path(tmpdir) / "conversation.json"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(
                    speak_enabled=False,
                    track_pids=False,
                    conversation_path=conv_path,
                )
                daemon.voice_mode = "live"
                daemon._gideon_warm_until = time.monotonic() + 45.0
                daemon._gideon_warm_backend = "hydrogen"

                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.begin_voice_turn = AsyncMock(
                    side_effect=AssertionError("Warm Gideon follow-up must NEVER call Live begin_voice_turn")
                )
                daemon.live.finish_voice_turn = AsyncMock(
                    side_effect=AssertionError("Warm Gideon follow-up must NEVER call Live finish_voice_turn")
                )
                daemon.live.interrupt = AsyncMock()
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.hydrogen.api_keys = ("test-key",)
                daemon.hydrogen.send_prompt = AsyncMock(return_value="The other bit is asymmetric query/passage prefixes.")
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=AssertionError("Warm Gideon follow-up must use Helium/Hydrogen when keys exist")
                )
                daemon.tts.wait_until_done = AsyncMock()
                daemon.tts.interrupt = AsyncMock()
                daemon.tts.abort_active_speech = MagicMock()
                daemon.close = AsyncMock()

                transcripts = iter(["No, the other bit", "Pause the music", "Ask Jori"])
                daemon.stt.live_streaming_enabled = MagicMock(return_value=True)
                daemon.stt.create_live_session = MagicMock(side_effect=lambda **_kw: MagicMock())
                daemon.stt.transcribe_with_live_fallback = MagicMock(
                    side_effect=lambda *_a, **_kw: (next(transcripts), "gemini_transcribe_live")
                )

                speech_pcm = b"\x00\x40" * 3200
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                utt_holder: list[bytes] = []

                def _fake_begin_ptt(*, listen_cue_done=None):
                    fake_cap._ptt_active.set()

                def _fake_end_ptt():
                    fake_cap._ptt_active.clear()
                    utt_holder.append(speech_pcm)
                    return True

                fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **_kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    return MagicMock()

                observations: dict[str, Any] = {}

                async def _drive() -> None:
                    await asyncio.sleep(0.03)
                    # Turn 1 (warm): "No, the other bit" -> routes to warm Gideon and renews warm window
                    warm_before = daemon._gideon_warm_until
                    await asyncio.sleep(0.02)
                    callbacks["press"]()
                    callbacks["release"](0.55)
                    await asyncio.sleep(0.15)
                    observations["warm_after_turn1"] = daemon.is_gideon_warm()
                    observations["warm_renewed"] = daemon._gideon_warm_until >= warm_before

                    # Turn 2 (warm): "Pause the music" -> crisp reflex executes & preserves warm window
                    callbacks["press"]()
                    callbacks["release"](0.55)
                    await asyncio.sleep(0.15)
                    observations["warm_after_pause"] = daemon.is_gideon_warm()

                    # Turn 3 (warm): "Ask Jori" -> clears _gideon_warm_until
                    callbacks["press"]()
                    callbacks["release"](0.55)
                    await asyncio.sleep(0.15)
                    observations["warm_after_ask_jori"] = daemon.is_gideon_warm()
                    observations["warm_until_final"] = daemon._gideon_warm_until

                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                    patch.object(
                        gideon_win,
                        "_exec_music_control_inprocess",
                        return_value={"ok": True, "action": "pause", "paused": True, "playing": False, "reply": "Paused."},
                    ) as m_ctrl,
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                daemon.live.begin_voice_turn.assert_not_awaited()
                daemon.live.finish_voice_turn.assert_not_awaited()
                daemon.hydrogen.send_prompt.assert_awaited_once()
                self.assertIn("No, the other bit", daemon.hydrogen.send_prompt.await_args.args[0])
                m_ctrl.assert_called_once_with("pause")
                self.assertTrue(observations["warm_after_turn1"])
                self.assertTrue(observations["warm_renewed"])
                self.assertTrue(observations["warm_after_pause"])
                self.assertFalse(observations["warm_after_ask_jori"])
                self.assertEqual(observations["warm_until_final"], 0.0)
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_web_search_stateless_and_context_prefix_do_not_pollute_hydrogen_history(self) -> None:
        sent_payloads: list[dict[str, Any]] = []

        class _OkSSEResp:
            status_code = 200
            headers = {}

            def __init__(self, reply_text: str) -> None:
                self._reply = reply_text

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aiter_lines(self):
                chunk = json.dumps({"candidates": [{"content": {"parts": [{"text": self._reply}]}}]})
                yield f"data: {chunk}"

        class _Client:
            def __init__(self) -> None:
                self._replies = iter(["First answer.", "Tokyo is 22C."])

            def stream(self, method, url, headers=None, json=None, timeout=None):
                sent_payloads.append(json)
                return _OkSSEResp(next(self._replies))

        class _StubTTS:
            def __init__(self) -> None:
                self._gen = 4
                self.queued: list[tuple[str, int]] = []

            def current_gen(self) -> int:
                return self._gen

            async def prewarm_ws(self) -> None:
                pass

            def queue_sentence(self, text: str, gen: int = 0) -> None:
                self.queued.append((text, gen))

        tts = _StubTTS()
        eng = engines_win.WinGeminiAPIEngine(
            MagicMock(),
            tts,
            api_keys=("key-1",),
            client=_Client(),
        )

        # 1. Context prefix is prepended to API payload, while _history stores ONLY raw text
        r1 = asyncio.run(
            eng.send_prompt(
                "Explain RetroMAE.",
                speak=True,
                context_prefix="<<<CONVERSATION_MEMORY>>>\nUser: Earlier Jori turn",
            )
        )
        self.assertEqual(r1, "First answer.")
        self.assertEqual(tts.queued, [("First answer.", 4)])
        p1_text = sent_payloads[0]["contents"][-1]["parts"][0]["text"]
        self.assertIn("CONVERSATION_MEMORY", p1_text)
        self.assertIn("Explain RetroMAE.", p1_text)
        self.assertEqual(len(eng._history), 2)
        self.assertEqual(eng._history[0]["parts"][0]["text"], "Explain RetroMAE.")

        # 2. Stateless web_search neither reads nor appends to eng._history
        r2 = asyncio.run(
            eng.send_prompt(
                "Search Tokyo weather",
                speak=False,
                use_search=True,
                stateless=True,
            )
        )
        self.assertEqual(r2, "Tokyo is 22C.")
        self.assertEqual(len(sent_payloads[1]["contents"]), 1)
        self.assertEqual(sent_payloads[1]["contents"][0]["parts"][0]["text"], "Search Tokyo weather")
        self.assertEqual(len(eng._history), 2)

    def test_explicit_reset_commands_context_topic_and_forget(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            conv_path = Path(tmpdir) / "conversation.json"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(
                    speak_enabled=False,
                    track_pids=False,
                    conversation_path=conv_path,
                )
                daemon.live.resumption_handle = "handle-abc"
                daemon.live._resumption_key = "k1"
                daemon.live._reconnect_required = False
                daemon._gideon_warm_until = time.monotonic() + 45.0
                daemon.conversation.record_exchange("Hi", "Hello", source="ptt", speaker="jori", engine="gemini_live")
                old_topic = daemon.conversation.topic_id

                # 1. "reset context" clears resumption_handle & marks reconnect
                r_ctx = asyncio.run(daemon.handle_utterance("reset context"))
                self.assertEqual(r_ctx["intent"], "reset_context")
                self.assertIsNone(daemon.live.resumption_handle)
                self.assertTrue(daemon.live._reconnect_required)

                # 2. "new topic" rotates topic_id
                r_top = asyncio.run(daemon.handle_utterance("new topic"))
                self.assertEqual(r_top["intent"], "new_topic")
                self.assertNotEqual(daemon.conversation.topic_id, old_topic)

                # 3. "forget conversation" wipes turns and clears _gideon_warm_until
                r_fgt = asyncio.run(daemon.handle_utterance("forget conversation"))
                self.assertEqual(r_fgt["intent"], "forget_conversation")
                self.assertFalse(daemon.is_gideon_warm())
                self.assertEqual(daemon._gideon_warm_until, 0.0)
                self.assertEqual(daemon.conversation.get_recent_context()["turns"], [])
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_hotkey_listener_dictation_lock_instant_stop_while_holding_ralt_and_reverse_order(self) -> None:
        # 1. Hold RAlt while double-tapping RShift to lock, keep RAlt held, then press RShift again ->
        #    IMMEDIATELY stops on RShift key-down without waiting for key-up and without starting a new turn.
        listener = gideon_win.WinHotkeyListener(
            "ralt",
            lambda: None,
            lambda _h: None,
            on_dictation_press=lambda: None,
            on_dictation_release=lambda _h: None,
            on_dictation_lock=lambda: None,
        )
        # Hold RAlt, tap RShift #1, tap RShift #2 -> locks; release RShift while RAlt stays held
        self.assertEqual(listener._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertEqual(listener._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertEqual(listener._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertTrue(listener.dictation_locked)
        self.assertEqual(listener._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertTrue(listener.dictation_locked)
        while not listener._cb_queue.empty():
            listener._cb_queue.get_nowait()

        # Press RShift while RAlt is still held -> immediate unlock & dictation_release BEFORE key-up!
        self.assertEqual(listener._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertFalse(listener.dictation_locked)
        self.assertFalse(listener._dictation_active)
        ev_imm = listener._cb_queue.get_nowait()
        self.assertEqual(ev_imm[0], "dictation_release")
        self.assertGreaterEqual(ev_imm[1], 0.5)
        self.assertTrue(listener._cb_queue.empty())

        # Holding/auto-repeating RShift, then releasing RShift and RAlt must all swallow cleanly with zero new turns
        self.assertEqual(listener._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertEqual(listener._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertEqual(listener._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertTrue(listener._cb_queue.empty())

        # 2. Release both after locking, then hold RAlt down -> press RShift down (alt+space spec) ->
        #    RAlt down stops immediately AND RShift down/up + RAlt up do NOT start a new turn.
        listener2 = gideon_win.WinHotkeyListener(
            "alt+space",
            lambda: None,
            lambda _h: None,
            on_dictation_press=lambda: None,
            on_dictation_release=lambda _h: None,
            on_dictation_lock=lambda: None,
        )
        for is_down, vk, fl in (
            (True, 0xA5, 0x21), (True, 0xA1, 0x20), (False, 0xA1, 0x80), (False, 0xA5, 0x81),
            (True, 0xA5, 0x21), (True, 0xA1, 0x20), (False, 0xA1, 0x80), (False, 0xA5, 0x81),
        ):
            listener2._handle_key_event(vk, is_down, not is_down, flags=fl)
        self.assertTrue(listener2.dictation_locked)
        while not listener2._cb_queue.empty():
            listener2._cb_queue.get_nowait()

        self.assertEqual(listener2._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertFalse(listener2.dictation_locked)
        self.assertEqual(listener2._cb_queue.get_nowait()[0], "dictation_release")
        self.assertEqual(listener2._handle_key_event(0xA1, True, False, flags=0x20), 1)
        self.assertEqual(listener2._handle_key_event(0xA1, False, True, flags=0x80), 1)
        self.assertEqual(listener2._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertTrue(listener2._cb_queue.empty())

        # 3. Single RShift alone stays locked; RShift down then RAlt down stops immediately on RAlt down cleanly
        listener2._dictation_locked = True
        listener2._dictation_active = True
        listener2._dictation_press_ts = time.monotonic() - 1.0
        self.assertIsNone(listener2._handle_key_event(0xA1, True, False, flags=0x00))
        self.assertTrue(listener2.dictation_locked)
        self.assertIsNone(listener2._handle_key_event(0xA1, False, True, flags=0x80))
        self.assertTrue(listener2.dictation_locked)
        self.assertTrue(listener2._cb_queue.empty())

        self.assertIsNone(listener2._handle_key_event(0xA1, True, False, flags=0x00))
        self.assertEqual(listener2._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertFalse(listener2.dictation_locked)
        self.assertEqual(listener2._cb_queue.get_nowait()[0], "dictation_release")
        self.assertIsNone(listener2._handle_key_event(0xA1, False, True, flags=0x80))
        self.assertEqual(listener2._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertTrue(listener2._cb_queue.empty())

    def test_run_daemon_dictation_release_emits_finalizing_and_pasted_without_thinking_flash(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.interrupt = AsyncMock()
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()
                daemon.stt.live_streaming_enabled = MagicMock(return_value=True)
                daemon.stt.create_live_session = MagicMock(return_value=MagicMock())
                daemon.stt.transcribe_with_live_fallback = MagicMock(
                    return_value=("Immediate stop test.", "gemini_transcribe_live")
                )

                speech_pcm = b"\x00\x40" * 4000
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                utt_holder: list[bytes] = []

                events_order: list[str] = []

                def _fake_begin_ptt(*, listen_cue_done=None):
                    fake_cap._ptt_active.set()

                def _fake_end_ptt():
                    events_order.append("end_ptt")
                    fake_cap._ptt_active.clear()
                    utt_holder.append(speech_pcm)
                    return True

                fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["dict_press"] = kw["on_dictation_press"]
                    callbacks["dict_release"] = kw["on_dictation_release"]
                    callbacks["dict_lock"] = kw["on_dictation_lock"]
                    return MagicMock()

                bus_trace: list[tuple[str, str, str]] = []
                orig_set_state = daemon.bus.set_state

                def _spy_set_state(state, detail="", **kw):
                    res = orig_set_state(state, detail, **kw)
                    bus_trace.append((daemon.bus.state, daemon.bus.detail, daemon.bus.active_engine))
                    if state == "transcribing" and detail == "Finalizing":
                        events_order.append("finalizing")
                    return res

                daemon.bus.set_state = _spy_set_state

                async def _drive() -> None:
                    await asyncio.sleep(0.03)
                    callbacks["dict_press"]()
                    callbacks["dict_lock"]()
                    await asyncio.sleep(0.02)
                    callbacks["dict_release"](0.60)
                    await asyncio.sleep(0.20)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                    patch.object(
                        win_tools,
                        "paste_text",
                        return_value={"ok": True, "action": "pasted", "chars": 21, "text": "Immediate stop test. "},
                    ),
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                self.assertEqual(events_order, ["finalizing", "end_ptt"])
                self.assertIn(("transcribing", "Finalizing", "dictation"), bus_trace)
                self.assertIn(("transcribing", "Pasted", "dictation"), bus_trace)
                self.assertFalse(any(st == "thinking" for (st, _d, _e) in bus_trace))
                self.assertEqual(daemon.bus.state, "transcribing")
                self.assertEqual(daemon.bus.detail, "Pasted")
                # reconcile_listening_state must preserve Pasted completion state (not stomp it!)
                self.assertFalse(
                    gideon_win.reconcile_listening_state(daemon, fake_cap, hot_mic_now=False, turn_active=False)
                )
                self.assertEqual(daemon.bus.state, "transcribing")
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_warm_gideon_listening_and_speaking_hud_engine_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon._gideon_warm_until = time.monotonic() + 45.0
                daemon._gideon_warm_backend = "codex"
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.interrupt = AsyncMock()
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.codex.send_prompt = AsyncMock(return_value="Warm Gideon answer.")
                daemon.hydrogen.api_keys = ("test-key",)
                daemon.hydrogen.send_prompt = AsyncMock(return_value="Warm Gideon answer.")
                daemon.tts.speak = AsyncMock()
                daemon.tts.speak_text = AsyncMock()
                daemon.tts.enqueue = MagicMock()
                daemon.tts.wait_until_done = AsyncMock()
                daemon.tts.interrupt = AsyncMock()
                daemon.tts.abort_active_speech = MagicMock()
                daemon.close = AsyncMock()

                daemon.stt.live_streaming_enabled = MagicMock(return_value=True)
                daemon.stt.create_live_session = MagicMock(return_value=MagicMock())
                daemon.stt.transcribe_with_live_fallback = MagicMock(
                    return_value=("Explain the cache invariant.", "gemini_transcribe_live")
                )

                speech_pcm = b"\x00\x40" * 3200
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                utt_holder: list[bytes] = []

                def _fake_begin_ptt(*, listen_cue_done=None):
                    fake_cap._ptt_active.set()

                def _fake_end_ptt():
                    fake_cap._ptt_active.clear()
                    utt_holder.append(speech_pcm)
                    return True

                fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    callbacks["ptt_lock"] = kw["on_ptt_lock"]
                    return MagicMock()

                bus_trace: list[tuple[str, str, str]] = []
                orig_set_state = daemon.bus.set_state

                def _spy(state, detail="", **kw):
                    res = orig_set_state(state, detail, **kw)
                    bus_trace.append((daemon.bus.state, daemon.bus.detail, daemon.bus.active_engine))
                    return res

                daemon.bus.set_state = _spy

                async def _drive() -> None:
                    await asyncio.sleep(0.03)
                    callbacks["press"]()
                    on_interim_cb = daemon.stt.create_live_session.call_args.kwargs.get("on_interim")
                    if callable(on_interim_cb):
                        on_interim_cb("Explain the cache")
                    callbacks["ptt_lock"]()
                    await asyncio.sleep(0.02)
                    callbacks["release"](0.55)
                    await asyncio.sleep(0.15)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                self.assertIn(("listening", "Gideon", "warm_gideon"), bus_trace)
                self.assertIn(("listening", "Gideon (Locked)", "warm_gideon"), bus_trace)
                self.assertIn(("thinking", "Asking Gideon...", "hydrogen"), bus_trace)
                # Every listening event during warm Gideon turn must carry warm_gideon + Gideon detail
                listening_events = [(d, e) for (st, d, e) in bus_trace if st == "listening"]
                self.assertTrue(listening_events)
                for det, eng in listening_events:
                    self.assertEqual(eng, "warm_gideon")
                    self.assertIn("gideon", det.lower())
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_silent_ptt_hold_rejected_in_end_ptt_without_enqueue(self) -> None:
        """Regression for 04:16 silent PTT hold getting stuck in thinking."""
        import struct

        cap = gideon_win.WinAudioCapture(sample_rate=16000)
        cap.begin_ptt()
        # 1.5s of realistic silent mic noise floor (~0.0002 RMS, below 0.0008 threshold)
        silent_pcm = struct.pack("<h", 6) * (16000 * 3 // 2)
        with cap._ptt_lock:
            cap._ptt_frames = [silent_pcm]
        self.assertFalse(cap.end_ptt())
        self.assertTrue(cap._utterance_queue.empty())

        # Real speech clip (~0.0043 RMS) must pass cleanly and enqueue
        cap.begin_ptt()
        speech_pcm = struct.pack("<h", 140) * 16000
        with cap._ptt_lock:
            cap._ptt_frames = [speech_pcm]
        self.assertTrue(cap.end_ptt())
        self.assertFalse(cap._utterance_queue.empty())


class TestPhase2LiveStabilityAndPolicy(unittest.TestCase):
    def test_double_tap_190ms_short_tap_plus_lock_commits_once_without_stale_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live._ws = object()
                daemon.live._setup_complete = True
                daemon.live._ws_is_open = MagicMock(return_value=True)
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.begin_voice_turn = AsyncMock(return_value=True)
                daemon.live.push_pcm_chunk = AsyncMock(return_value=True)
                daemon.live.finish_voice_turn = AsyncMock(
                    return_value={"outcome": "ok", "reply": "Done.", "transcript": "Hello locked."}
                )
                daemon.live.interrupt = AsyncMock(return_value=True)
                daemon.live.cancel_voice_turn = AsyncMock(return_value=True)
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()

                speech_pcm = b"\x00\x40" * 4000
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                utt_holder: list[bytes] = []

                def _fake_begin_ptt(*, listen_cue_done=None):
                    fake_cap._ptt_active.set()

                def _fake_end_ptt():
                    fake_cap._ptt_active.clear()
                    utt_holder.append(speech_pcm)
                    return True

                def _fake_cancel_ptt():
                    fake_cap._ptt_active.clear()

                fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.cancel_ptt.side_effect = _fake_cancel_ptt
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    callbacks["ptt_lock"] = kw["on_ptt_lock"]
                    return MagicMock()

                async def _drive() -> None:
                    await asyncio.sleep(0.02)
                    # Tap 1: 190ms short tap -> cancelled locally, zero Live interrupt/cancel
                    callbacks["press"]()
                    await asyncio.sleep(0.19)
                    callbacks["release"](0.19)
                    # 18ms later -> Tap 2 + hands-free lock
                    await asyncio.sleep(0.018)
                    callbacks["press"]()
                    callbacks["ptt_lock"]()
                    await asyncio.sleep(0.06)
                    callbacks["release"](0.60)
                    await asyncio.sleep(0.15)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                daemon.live.begin_voice_turn.assert_awaited_once()
                daemon.live.interrupt.assert_not_awaited()
                daemon.live.cancel_voice_turn.assert_not_awaited()
                daemon.live.finish_voice_turn.assert_awaited_once()
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_ordered_per_turn_pcm_sender_and_120ms_tail_for_live_and_dictation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live._ws = object()
                daemon.live._setup_complete = True
                daemon.live._ws_is_open = MagicMock(return_value=True)
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.begin_voice_turn = AsyncMock(return_value=True)
                daemon.live.interrupt = AsyncMock(return_value=True)
                daemon.live.cancel_voice_turn = AsyncMock(return_value=True)
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()

                events_log: list[tuple[str, bytes | None]] = []

                async def _push_pcm(chunk: bytes, *, turn_epoch=None) -> bool:
                    # Slight async yield to verify single-consumer FIFO order
                    await asyncio.sleep(0.002)
                    events_log.append(("push", chunk))
                    return True

                async def _finish_turn(*, timeout_s=35.0, turn_epoch=None) -> dict[str, Any]:
                    events_log.append(("finish", None))
                    return {"outcome": "ok", "reply": "Ordered.", "transcript": "Test ordered"}

                daemon.live.push_pcm_chunk = AsyncMock(side_effect=_push_pcm)
                daemon.live.finish_voice_turn = AsyncMock(side_effect=_finish_turn)

                dict_stt_session = MagicMock()
                dict_chunks_received: list[bytes] = []
                dict_stt_session.push_pcm.side_effect = lambda raw: dict_chunks_received.append(raw)
                daemon.stt.live_streaming_enabled = MagicMock(return_value=True)
                daemon.stt.create_live_session = MagicMock(return_value=dict_stt_session)
                daemon.stt.transcribe_with_live_fallback = MagicMock(
                    return_value=("Tail dictation ok.", "gemini_transcribe_live")
                )

                c1 = b"\x00\x20" * 1280
                c2 = b"\x00\x30" * 1280
                c3 = b"\x00\x40" * 1280
                c4_tail = b"\x00\x50" * 1280
                dict_tail = b"\x00\x60" * 1280
                speech_pcm = c1 + c2 + c3 + c4_tail

                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                pcb_holder: list[Optional[Callable[[bytes], None]]] = [None]
                utt_holder: list[bytes] = []
                mode_tag = ["live"]

                def _set_cb(cb):
                    pcb_holder[0] = cb

                def _emit(chunk: bytes):
                    cb = pcb_holder[0]
                    if cb is not None:
                        cb(chunk)

                def _fake_begin_ptt(*, listen_cue_done=None):
                    fake_cap._ptt_active.set()

                def _fake_end_ptt():
                    # Simulate the 120ms tail arriving inside end_ptt() BEFORE _ptt_active clears
                    if mode_tag[0] == "live":
                        _emit(c4_tail)
                    else:
                        _emit(dict_tail)
                    fake_cap._ptt_active.clear()
                    utt_holder.append(speech_pcm)
                    return True

                fake_cap.set_pcm_chunk_callback.side_effect = _set_cb
                fake_cap.begin_ptt.side_effect = _fake_begin_ptt
                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    callbacks["ptt_lock"] = kw["on_ptt_lock"]
                    callbacks["dict_press"] = kw["on_dictation_press"]
                    callbacks["dict_release"] = kw["on_dictation_release"]
                    callbacks["dict_lock"] = kw["on_dictation_lock"]
                    return MagicMock()

                async def _drive() -> None:
                    await asyncio.sleep(0.02)
                    mode_tag[0] = "live"
                    callbacks["press"]()
                    # Pre-buffer chunks before commit
                    _emit(c1)
                    _emit(c2)
                    callbacks["ptt_lock"]()
                    await asyncio.sleep(0.04)
                    # Live streaming chunk after commit
                    _emit(c3)
                    callbacks["release"](0.50)
                    await asyncio.sleep(0.15)

                    mode_tag[0] = "dict"
                    callbacks["dict_press"]()
                    callbacks["dict_lock"]()
                    await asyncio.sleep(0.03)
                    callbacks["dict_release"](0.50)
                    await asyncio.sleep(0.15)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                    patch.object(
                        win_tools,
                        "paste_text",
                        return_value={"ok": True, "action": "pasted", "chars": 18, "text": "Tail dictation ok. "},
                    ),
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                self.assertEqual(
                    events_log,
                    [("push", c1), ("push", c2), ("push", c3), ("push", c4_tail), ("finish", None)],
                )
                self.assertIn(dict_tail, dict_chunks_received)
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_esc_lock_cancel_during_locked_ptt_calls_epoch_cancel_with_zero_replies(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live._ws = object()
                daemon.live._setup_complete = True
                daemon.live._ws_is_open = MagicMock(return_value=True)
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.begin_voice_turn = AsyncMock(return_value=True)
                daemon.live.finish_voice_turn = AsyncMock()
                daemon.live.interrupt = AsyncMock(return_value=True)
                daemon.live.cancel_voice_turn = AsyncMock(return_value=True)
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()

                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                fake_cap.begin_ptt.side_effect = lambda *, listen_cue_done=None: fake_cap._ptt_active.set()
                fake_cap.cancel_ptt.side_effect = lambda: fake_cap._ptt_active.clear()
                fake_cap.get_utterance.return_value = None

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    callbacks["ptt_lock"] = kw["on_ptt_lock"]
                    callbacks["lock_cancel"] = kw["on_lock_cancel"]
                    return MagicMock()

                async def _drive() -> None:
                    await asyncio.sleep(0.02)
                    callbacks["press"]()
                    callbacks["ptt_lock"]()
                    deadline = time.monotonic() + 0.6
                    while daemon.live.begin_voice_turn.await_count < 1 and time.monotonic() < deadline:
                        await asyncio.sleep(0.01)
                    callbacks["lock_cancel"]("ptt")
                    await asyncio.sleep(0.10)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                daemon.live.begin_voice_turn.assert_awaited_once()
                daemon.live.cancel_voice_turn.assert_awaited_once_with(expected_epoch=1, discard_connection=True)
                daemon.live.interrupt.assert_not_awaited()
                daemon.live.finish_voice_turn.assert_not_awaited()
                self.assertEqual(daemon.bus.state, "idle")
                self.assertEqual(daemon.bus.reply, "")
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_mid_capture_pcm_send_failed_cancels_and_recovers_from_local_pcm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live._ws = object()
                daemon.live._setup_complete = True
                daemon.live._ws_is_open = MagicMock(return_value=True)
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.interrupt = AsyncMock(return_value=True)
                daemon.live.cancel_voice_turn = AsyncMock(return_value=True)
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()

                begin_calls: list[dict[str, Any]] = []
                recovered_chunks: list[bytes] = []

                async def _begin_turn(**kwargs) -> bool:
                    begin_calls.append(dict(kwargs))
                    daemon.live._pcm_send_failed = False
                    return True

                async def _push_chunk(chunk: bytes, *, turn_epoch=None) -> bool:
                    if turn_epoch is not None:
                        daemon.live._pcm_send_failed = True
                        return False
                    recovered_chunks.append(chunk)
                    return True

                daemon.live.begin_voice_turn = AsyncMock(side_effect=_begin_turn)
                daemon.live.push_pcm_chunk = AsyncMock(side_effect=_push_chunk)
                daemon.live.finish_voice_turn = AsyncMock(
                    return_value={"outcome": "ok", "reply": "Recovered.", "transcript": "Hello"}
                )

                speech_pcm = b"\x00\x40" * 3200
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                pcb_holder: list[Optional[Callable[[bytes], None]]] = [None]
                utt_holder: list[bytes] = []

                fake_cap.set_pcm_chunk_callback.side_effect = lambda cb: pcb_holder.__setitem__(0, cb)
                fake_cap.begin_ptt.side_effect = lambda *, listen_cue_done=None: fake_cap._ptt_active.set()

                def _fake_end_ptt():
                    fake_cap._ptt_active.clear()
                    utt_holder.append(speech_pcm)
                    return True

                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                callbacks: dict[str, Any] = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    callbacks["ptt_lock"] = kw["on_ptt_lock"]
                    return MagicMock()

                async def _drive() -> None:
                    await asyncio.sleep(0.02)
                    callbacks["press"]()
                    if pcb_holder[0] is not None:
                        pcb_holder[0](b"\x00\x40" * 1280)
                    callbacks["ptt_lock"]()
                    await asyncio.sleep(0.05)
                    callbacks["release"](0.50)
                    await asyncio.sleep(0.15)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                daemon.live.cancel_voice_turn.assert_awaited_once_with(expected_epoch=1, discard_connection=True)
                self.assertEqual(len(begin_calls), 2)
                self.assertEqual(begin_calls[0].get("turn_epoch"), 1)
                self.assertIs(begin_calls[1].get("emit_listening"), False)
                self.assertEqual(b"".join(recovered_chunks), speech_pcm)
                daemon.live.finish_voice_turn.assert_awaited_once()
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_play_music_normalizes_generic_and_local_queries_to_shuffle_without_online(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.live._turn_input_parts = ["Play something."]
        fake_res = {"ok": True, "queue_count": 1, "active_track": {"title": "Track A", "artist": "Artist A"}}
        with (
            patch.object(music_win, "play_local_inprocess", return_value=fake_res) as m_local,
            patch.object(music_win, "_play_online", side_effect=AssertionError("Must never fall back to online")) as m_online,
        ):
            r1 = asyncio.run(daemon._execute_live_tool("play_music", {"query": "popular music", "mode": "auto"}))
            r2 = asyncio.run(daemon._execute_live_tool("play_music", {"query": "local music", "mode": "local"}))
            r3 = asyncio.run(daemon._execute_live_tool("play_music", {"query": "", "mode": "shuffle"}))
        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])
        self.assertTrue(r3["ok"])
        self.assertEqual(m_local.call_count, 3)
        for call in m_local.call_args_list:
            self.assertEqual(call.kwargs, {"shuffle": True, "limit": music_win.DEFAULT_SHUFFLE_LIMIT})
        m_online.assert_not_called()

    def test_play_music_deduplicates_identical_calls_within_same_turn(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.live._active_turn_epoch = 42
        fake_res = {"ok": True, "queue_count": 1, "active_track": {"title": "505", "artist": "Arctic Monkeys"}}
        with (
            patch.object(music_win, "match_local_music_request", return_value=None),
            patch.object(music_win, "play_local_inprocess", return_value=fake_res) as m_local,
        ):
            r1 = asyncio.run(daemon._execute_live_tool("play_music", {"query": "505", "mode": "auto"}))
            r2 = asyncio.run(daemon._execute_live_tool("play_music", {"query": "505", "mode": "auto"}))
            self.assertTrue(r1["ok"])
            self.assertNotIn("deduplicated", r1)
            self.assertTrue(r2["ok"])
            self.assertTrue(r2.get("deduplicated"))
            self.assertEqual(m_local.call_count, 1)

            # New turn epoch clears cache and executes fresh call
            daemon.live._active_turn_epoch = 43
            r3 = asyncio.run(daemon._execute_live_tool("play_music", {"query": "505", "mode": "auto"}))
            self.assertTrue(r3["ok"])
            self.assertNotIn("deduplicated", r3)
            self.assertEqual(m_local.call_count, 2)

    def test_play_music_playback_error_never_falls_back_to_online(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        with (
            patch.object(music_win, "match_local_music_request", return_value=None),
            patch.object(
                music_win,
                "play_local_inprocess",
                side_effect=music_win.MusicError("mpv failed", code=2, reason="playback_error"),
            ),
            patch.object(music_win, "_play_online", side_effect=AssertionError("Must not fall back to online")) as m_online,
        ):
            res = asyncio.run(daemon._execute_live_tool("play_music", {"query": "505", "mode": "auto"}))
        self.assertFalse(res["ok"])
        self.assertIn("mpv failed", res["error"])
        m_online.assert_not_called()

    def test_narrow_dictation_recovery_fallback_only_on_ok_explicit_prefix_with_content(self) -> None:
        self.assertEqual(
            gideon_win._extract_explicit_dictation_fallback("Transcribe this. The blue notebook is on the kitchen table."),
            ("transcribe this", True),
        )
        self.assertEqual(
            gideon_win._extract_explicit_dictation_fallback("Copy this: alpha beta gamma"),
            ("copy this", False),
        )
        self.assertIsNone(gideon_win._extract_explicit_dictation_fallback("Transcribe this."))
        self.assertIsNone(gideon_win._extract_explicit_dictation_fallback("Can you transcribe this note please?"))

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live._ws = object()
                daemon.live._setup_complete = True
                daemon.live._ws_is_open = MagicMock(return_value=True)
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.begin_voice_turn = AsyncMock(return_value=True)
                daemon.live.push_pcm_chunk = AsyncMock(return_value=True)
                daemon.live.interrupt = AsyncMock(return_value=True)
                daemon.live.cancel_voice_turn = AsyncMock(return_value=True)
                daemon.live.abort_audio_now = MagicMock()
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()

                summaries = [
                    {
                        "outcome": "ok",
                        "transcript": "Transcribe this. The blue notebook is on the kitchen table.",
                        "reply": "",
                        "tool_calls": [],
                    },
                    {
                        "outcome": "ok",
                        "transcript": "Transcribe this.",
                        "reply": "",
                        "tool_calls": [],
                    },
                    {
                        "outcome": "interrupted",
                        "transcript": "Transcribe this. The blue notebook is on the kitchen table.",
                        "reply": "",
                        "tool_calls": [],
                    },
                    {
                        "outcome": "ok",
                        "transcript": "Transcribe this. The blue notebook is on the kitchen table.",
                        "reply": "Pasted.",
                        "tool_calls": [{"name": "dictate_text", "args": {"text": "The blue notebook is on the kitchen table."}, "result": {"ok": True}}],
                    },
                ]
                daemon.live.finish_voice_turn = AsyncMock(side_effect=summaries)
                daemon.stt.transcribe_pcm = MagicMock(
                    return_value="Transcribe this. The blue notebook is on the kitchen table."
                )

                speech_pcm = b"\x00\x40" * 3200
                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                utt_holder: list[bytes] = []
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utt_holder.pop(0) if utt_holder else None

                async def _drive() -> None:
                    for _ in range(len(summaries)):
                        utt_holder.append(speech_pcm)
                        await asyncio.sleep(0.06)
                    await asyncio.sleep(0.05)
                    stop_file.write_text("stop", encoding="utf-8")

                async def _run_all() -> int:
                    driver = asyncio.create_task(_drive())
                    rc = await gideon_win.run_daemon(cli_mode=False)
                    await driver
                    return rc

                with (
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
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
                    patch.object(
                        win_tools,
                        "paste_text",
                        return_value={"ok": True, "action": "pasted", "chars": 44, "text": "The blue notebook is on the kitchen table. "},
                    ) as m_paste,
                    patch.object(
                        win_tools,
                        "copy_to_clipboard",
                        return_value={"ok": True},
                    ) as m_copy,
                ):
                    rc = asyncio.run(_run_all())

                self.assertEqual(rc, 0)
                m_paste.assert_called_once_with(
                    "The blue notebook is on the kitchen table.",
                    trailing_space=True,
                )
                m_copy.assert_not_called()
            finally:
                gideon_win.LOG_DIR = orig_log_dir


class TestAilmentsIncidentRegressions(unittest.TestCase):
    def test_capture_screen_runtime_authorization_guardrail(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)

        with patch.object(win_tools, "take_screenshot", side_effect=AssertionError("must not take screenshot")):
            # 1. File lookup disguised by Live's hallucinated question arg
            daemon.live._turn_input_parts = ["I downloaded the quotation in Downloads, can you see it?"]
            r1 = asyncio.run(
                daemon._execute_live_tool(
                    "capture_screen",
                    {"question": "Is the quotation file visible in the open Downloads folder?"},
                )
            )
            self.assertFalse(r1["ok"])
            self.assertEqual(r1["status"], "screen_capture_blocked")

            # 2. Running-app check ("Is Spotify running?")
            daemon.live._turn_input_parts = ["Is Spotify running?"]
            r2 = asyncio.run(daemon._execute_live_tool("capture_screen", {"question": "Is Spotify running?"}))
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["status"], "screen_capture_blocked")

            # 3. Missing transcription fails closed (never authorizes via tool question arg)
            daemon.live._turn_input_parts = []
            r3 = asyncio.run(daemon._execute_live_tool("capture_screen", {"question": "What's on my screen?"}))
            self.assertFalse(r3["ok"])
            self.assertEqual(r3["status"], "screen_capture_needs_explicit_request")

        # 4. Explicit screen request IS authorized
        daemon.live._turn_input_parts = ["Look at my screen and read this error."]
        with tempfile.TemporaryDirectory() as tmp:
            png_path = Path(tmp) / "ok.png"
            png_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            with (
                patch.object(win_tools, "take_screenshot", return_value={"ok": True, "path": str(png_path)}),
                patch.object(win_tools, "get_active_window_info", return_value={"ok": True, "process": "Code.exe"}),
            ):
                r4 = asyncio.run(daemon._execute_live_tool("capture_screen", {"question": "Read the error"}))
            self.assertTrue(r4["ok"])

        # 5. Classic screen_context rejects non-screen utterances without taking a screenshot
        self.assertFalse(gideon_win.is_explicit_screen_intent("Send my latest screenshot from Downloads"))
        self.assertFalse(gideon_win.is_explicit_screen_intent("Find the saved screenshot in Pictures"))
        self.assertTrue(gideon_win.is_explicit_screen_intent("Take a screenshot and send it to my phone"))

        daemon.decision.classify = MagicMock(return_value=("screen_context", 0.95, {}))
        with (
            patch.object(win_tools, "take_screenshot", side_effect=AssertionError("Classic must not screenshot")),
            patch.object(
                win_tools,
                "window_control",
                return_value={"ok": True, "action": "check", "target": "Spotify", "running": True, "message": "Spotify is running in the background."},
            ) as m_wc,
        ):
            res_classic = asyncio.run(daemon.handle_utterance("Is Spotify running?"))
        self.assertEqual(res_classic["intent"], "window_control")
        m_wc.assert_called_once_with("check", "Spotify")

    def test_stuck_alt_key_ownership_injected_unpaired_esc_and_recovery(self) -> None:
        # 1. Repeat KEYDOWN on passed-through RAlt during dictation chord MUST NOT flip ownership
        listener = gideon_win.WinHotkeyListener(
            "alt+space",
            lambda: None,
            lambda _h: None,
            on_dictation_press=lambda: None,
            on_dictation_release=lambda _h: None,
        )
        self.assertIsNone(listener._handle_key_event(0xA5, True, False, flags=0x21))
        self.assertEqual(listener._handle_key_event(0xA1, True, False, flags=0x20), 1)
        # Repeat RAlt while chord is active must STILL pass through (None), not enter swallowed set
        self.assertIsNone(listener._handle_key_event(0xA5, True, False, flags=0x21))
        # Releasing RAlt MUST pass through so Windows never sticks Alt down
        self.assertIsNone(listener._handle_key_event(0xA5, False, True, flags=0x81))
        self.assertEqual(listener._handle_key_event(0xA1, False, True, flags=0x80), 1)

        # 2. Unpaired RAlt KEYUP (no prior swallowed KEYDOWN) MUST pass through on ralt PTT
        listener_ralt = gideon_win.WinHotkeyListener(
            "ralt",
            lambda: None,
            lambda _h: None,
            on_dictation_press=lambda: None,
            on_dictation_release=lambda _h: None,
            on_ptt_lock=lambda: None,
            on_lock_cancel=lambda _m: None,
        )
        self.assertIsNone(listener_ralt._handle_key_event(0xA5, False, True, flags=0x81))

        # 3. Synthetic LLKHF_INJECTED (0x10) RAlt KEYUP passes straight through without mutating state
        self.assertEqual(listener_ralt._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertIsNone(listener_ralt._handle_key_event(0xA5, False, True, flags=0x91))  # 0x81 | 0x10
        self.assertTrue(listener_ralt._active)
        self.assertEqual(listener_ralt._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertFalse(listener_ralt._active)

        # 4. Esc cancel while locked preserves physical ownership for held RAlt
        self.assertEqual(listener_ralt._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertEqual(listener_ralt._handle_key_event(0xA5, False, True, flags=0x81), 1)
        self.assertEqual(listener_ralt._handle_key_event(0xA5, True, False, flags=0x21), 1)
        self.assertTrue(listener_ralt.ptt_locked)
        # Esc while RAlt is still physically held
        self.assertEqual(listener_ralt._handle_key_event(0x1B, True, False, flags=0x00), 1)
        self.assertEqual(listener_ralt._handle_key_event(0x1B, False, True, flags=0x80), 1)
        self.assertFalse(listener_ralt.ptt_locked)
        # Releasing the held RAlt still releases symmetrically (was swallowed on down -> 1)
        self.assertEqual(listener_ralt._handle_key_event(0xA5, False, True, flags=0x81), 1)

        # 5. Delayed RAlt recovery fires only when generation matches & key not physically held
        released_calls: list[int] = []
        gen = listener_ralt._phys_ralt_gen
        ok_rec = listener_ralt._check_ralt_stuck_now(
            gen,
            is_async_down=lambda _vk: True,
            release_fn=lambda: (released_calls.append(1) or True),
        )
        self.assertTrue(ok_rec)
        self.assertEqual(len(released_calls), 1)
        # Stale generation is ignored (newer physical press arrived)
        ok_stale = listener_ralt._check_ralt_stuck_now(
            gen - 1,
            is_async_down=lambda _vk: True,
            release_fn=lambda: (released_calls.append(1) or True),
        )
        self.assertFalse(ok_stale)
        self.assertEqual(len(released_calls), 1)

        # 6. Queue overflow must NEVER drop a critical release event or evict an earlier critical release
        while not listener_ralt._cb_queue.empty():
            listener_ralt._cb_queue.get_nowait()
        listener_ralt._cb_queue.put_nowait(("release", 0.42))
        while not listener_ralt._cb_queue.full():
            listener_ralt._cb_queue.put_nowait(("press", None))
        listener_ralt._enqueue_event("release", 1.25)
        items = []
        while not listener_ralt._cb_queue.empty():
            items.append(listener_ralt._cb_queue.get_nowait())
        self.assertEqual(items[0], ("release", 0.42))
        self.assertEqual(items[-1], ("release", 1.25))

        # 7. Injected media key passes through without triggering media callback
        media_hits: list[str] = []
        listener_media = gideon_win.WinHotkeyListener(
            "ralt",
            lambda: None,
            lambda _h: None,
            on_media_key=lambda act: media_hits.append(act),
            should_intercept_media=lambda: True,
        )
        self.assertIsNone(listener_media._handle_key_event(0xB3, True, False, flags=0x10))
        self.assertTrue(listener_media._cb_queue.empty())
        # Physical media key still intercepts symmetrically
        self.assertEqual(listener_media._handle_key_event(0xB3, True, False, flags=0x00), 1)
        self.assertEqual(listener_media._handle_key_event(0xB3, False, True, flags=0x80), 1)
        self.assertEqual(listener_media._cb_queue.get_nowait(), ("media", "play_pause"))

    def test_helium_escalation_intercepts_codex_and_never_silently_punts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = gideon_win.GideonWindows(
                    speak_enabled=False,
                    track_pids=False,
                    conversation_path=Path(tmpdir) / "conv.json",
                )
                daemon.voice_mode = "live"
                daemon.tts.wait_until_done = AsyncMock()
                daemon.hydrogen.api_keys = ("test-key",)
                daemon.hydrogen.send_prompt = AsyncMock(return_value="Nick Diaz is 43.")
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=AssertionError("Must not punt explicit Helium escalation to Codex")
                )

                # Live mistakenly calls ask_codex when user explicitly asked for Helium -> intercepted!
                daemon.live._turn_input_parts = ["Ask Helium how old Nick Diaz is."]
                res = asyncio.run(daemon._execute_live_tool("ask_codex", {"prompt": "How old is Nick Diaz?"}))
                self.assertTrue(res["ok"])
                self.assertEqual(res["engine"], "hydrogen")
                daemon.hydrogen.send_prompt.assert_awaited_once()
                daemon.codex.send_prompt.assert_not_awaited()

                # When Gemini chain fails, run_gideon_handoff reports failure honestly (no silent Codex punt)
                daemon.hydrogen.send_prompt = AsyncMock(side_effect=gideon_win.HydrogenUnavailableError("All Gemini models down"))
                res_fail = asyncio.run(daemon.run_gideon_handoff(question="Explain quantum tunneling"))
                self.assertFalse(res_fail["ok"])
                daemon.codex.send_prompt.assert_not_awaited()

                # "Ask Gideon to launch Spotify" launches deterministically
                with patch.object(win_tools, "launch_app", return_value={"ok": True, "target": "Spotify"}) as m_launch:
                    res_sp = asyncio.run(daemon.run_gideon_handoff(question="launch Spotify"))
                self.assertTrue(res_sp["ok"])
                m_launch.assert_called_once_with("Spotify")
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_sticky_gideon_switch_vs_window_switch_mpv_close_and_trash_guard(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.voice_mode = "live"
        daemon._gideon_warm_until = time.monotonic() + 60.0

        # 1. "switch to browser" / "switch to notepad" parse as window switches, NOT Jori exit
        self.assertEqual(gideon_win._parse_fast_window_control("switch to browser"), {"action": "switch", "target": "browser"})
        self.assertEqual(gideon_win._parse_fast_window_control("switch to notepad"), {"action": "switch", "target": "notepad"})
        for reserved in ("switch to jori", "switch to gideon", "switch to helium", "switch to live", "switch to classic"):
            self.assertIsNone(gideon_win._parse_fast_window_control(reserved), msg=reserved)

        with patch.object(win_tools, "window_control", return_value={"ok": True, "action": "switch", "process": "chrome.exe", "silent": True}) as m_wc:
            res_win = asyncio.run(daemon.handle_warm_gideon_transcript("switch to browser"))
        self.assertEqual(res_win["intent"], "window_control")
        self.assertTrue(daemon.is_gideon_warm())
        m_wc.assert_called_once_with("switch", "browser")

        # 2. Bare "switch" in sticky Gideon exits cleanly back to Jori
        res_exit = asyncio.run(daemon.handle_warm_gideon_transcript("switch"))
        self.assertEqual(res_exit["handled_by"], "warm_gideon_exit")
        self.assertFalse(daemon.is_gideon_warm())

        # 3. window_control(close, mpv) routes to native quit_mpv
        with patch.object(
            gideon_win,
            "_exec_music_control_inprocess",
            return_value={"ok": True, "action": "quit_mpv", "reply": "Closed mpv."},
        ) as m_quit:
            res_mpv = asyncio.run(daemon._execute_live_tool("window_control", {"action": "close", "target": "mpv"}))
        self.assertTrue(res_mpv["ok"])
        m_quit.assert_called_once_with("quit_mpv")

        # 4. Local trash parser ignores WhatsApp sent-delete phrasing
        self.assertIsNone(gideon_win._parse_trash_local_file("delete the two PDFs you sent"))
        self.assertIsNone(gideon_win._parse_trash_local_file("delete that for everyone"))

        # 5. Retention constants bumped
        self.assertGreaterEqual(gideon_win.MAX_RECENT_TURNS, 500)
        self.assertGreaterEqual(gideon_win.MAX_DIAGNOSTIC_EVENTS, 2000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
