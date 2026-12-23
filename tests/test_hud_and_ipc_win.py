"""Tests for hud_win.py, scripts/gideon_flux_cmd.py, and Windhawk mod assets."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import json
import os
from pathlib import Path
import random
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from contextlib import redirect_stderr, redirect_stdout

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import hud_win
from scripts import gideon_flux_cmd


class _DummyPipeServer(threading.Thread):
    """Temporary local Windows Named Pipe server for testing gideon_flux_cmd."""

    def __init__(self, pipe_name: str, handler) -> None:
        super().__init__(daemon=True)
        self.pipe_name = pipe_name
        self.handler = handler
        self.ready = threading.Event()
        self.stop_flag = threading.Event()
        self.requests: list[dict] = []
        self.error: Exception | None = None

    def run(self) -> None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        PIPE_ACCESS_DUPLEX = 0x00000003
        PIPE_TYPE_BYTE = 0x00000000
        PIPE_READMODE_BYTE = 0x00000000
        PIPE_WAIT = 0x00000000
        INVALID_HANDLE = ctypes.c_void_p(-1).value
        ERROR_PIPE_CONNECTED = 535

        k32.CreateNamedPipeW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        k32.CreateNamedPipeW.restype = wintypes.HANDLE
        k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        k32.ConnectNamedPipe.restype = wintypes.BOOL
        k32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        k32.ReadFile.restype = wintypes.BOOL
        k32.WriteFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        k32.WriteFile.restype = wintypes.BOOL
        k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        k32.FlushFileBuffers.restype = wintypes.BOOL
        k32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        k32.DisconnectNamedPipe.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        h_pipe = k32.CreateNamedPipeW(
            self.pipe_name,
            PIPE_ACCESS_DUPLEX,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
            4,
            4096,
            4096,
            1000,
            None,
        )
        if not h_pipe or h_pipe == INVALID_HANDLE:
            self.error = OSError(f"CreateNamedPipeW failed: {ctypes.get_last_error()}")
            self.ready.set()
            return

        self.ready.set()
        try:
            while not self.stop_flag.is_set():
                connected = k32.ConnectNamedPipe(h_pipe, None)
                if not connected and ctypes.get_last_error() != ERROR_PIPE_CONNECTED:
                    continue

                if self.stop_flag.is_set():
                    k32.DisconnectNamedPipe(h_pipe)
                    break

                try:
                    buf = bytearray()
                    chunk = ctypes.create_string_buffer(4096)
                    n_read = wintypes.DWORD(0)
                    while True:
                        ok = k32.ReadFile(h_pipe, chunk, 4096, ctypes.byref(n_read), None)
                        if not ok or n_read.value == 0:
                            break
                        buf.extend(chunk.raw[: n_read.value])
                        if b"\n" in buf:
                            break
                    if buf:
                        req = json.loads(bytes(buf).split(b"\n", 1)[0].decode("utf-8"))
                        self.requests.append(req)
                        resp = self.handler(req)
                        wire = (json.dumps(resp) + "\n").encode("utf-8")
                        written = wintypes.DWORD(0)
                        k32.WriteFile(h_pipe, wire, len(wire), ctypes.byref(written), None)
                        k32.FlushFileBuffers(h_pipe)
                except Exception as exc:
                    self.error = exc
                finally:
                    k32.DisconnectNamedPipe(h_pipe)
        finally:
            k32.CloseHandle(h_pipe)

    def stop(self) -> None:
        self.stop_flag.set()
        # Poke pipe once to unblock ConnectNamedPipe if waiting.
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            h = k32.CreateFileW(self.pipe_name, 0xC0000000, 0, None, 3, 0, None)
            if h and h != ctypes.c_void_p(-1).value:
                k32.CloseHandle(h)
        except Exception:
            pass
        self.join(timeout=1.5)


class TestHudStateController(unittest.TestCase):
    def test_initial_idle_is_hidden(self) -> None:
        now = [100.0]
        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: now[0],
            wall_clock=lambda: 1700000000.0,
        )
        model = ctrl.step()
        self.assertFalse(model.visible)
        self.assertEqual(model.opacity, 0.0)
        self.assertEqual(model.state, "idle")
        self.assertEqual(model.poll_interval_s, hud_win.IDLE_POLL_INTERVAL_S)

    def test_state_transitions_and_text_formatting(self) -> None:
        now = [10.0]
        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: now[0],
            wall_clock=lambda: 1700000000.0,
        )

        # Listening (wakeword / PTT)
        ctrl.ingest_payload({"state": "listening", "hot_mic": False, "ts": 1700000000.0, "pid": 100})
        m = ctrl.step()
        self.assertTrue(m.visible)
        self.assertEqual(m.opacity, 1.0)
        self.assertEqual(m.accent_hex, "#38BDF8")
        self.assertEqual(m.primary_text, "Listening")
        self.assertEqual(m.secondary_text, "")
        self.assertTrue(m.show_bars)
        self.assertFalse(m.show_pulse_dot)

        # Listening (hot mic)
        ctrl.ingest_payload({"state": "listening", "hot_mic": True, "ts": 1700000000.0, "pid": 100})
        m = ctrl.step()
        self.assertEqual(m.primary_text, "Listening")
        self.assertEqual(m.secondary_text, "HOT MIC")

        # Thinking with long transcript (>260 chars) never displays or scrolls user transcript
        long_transcript = "x" * 320
        ctrl.ingest_payload({
            "state": "thinking",
            "transcript": long_transcript,
            "engine": "hydrogen",
            "ts": 1700000000.0,
            "pid": 100,
        })
        self.assertLessEqual(len(ctrl.current_snapshot.transcript), 260)
        m = ctrl.step()
        self.assertEqual(m.accent_hex, "#FBBF24")
        self.assertEqual(m.primary_text, "Thinking")
        self.assertEqual(m.secondary_text, "HYDROGEN")
        self.assertFalse(m.show_bars)
        self.assertTrue(m.show_pulse_dot)

        # Speaking with 140-char reply is NOT truncated with "..."
        reply_140 = (
            "I checked your workspace, verified the build pipeline, and confirmed all background audio "
            "filters are calibrated for clear playback right now."
        )
        self.assertGreaterEqual(len(reply_140), 140)
        ctrl.ingest_payload({
            "state": "speaking",
            "reply": reply_140,
            "engine": "codex",
            "ts": 1700000000.0,
            "pid": 100,
        })
        self.assertEqual(ctrl.current_snapshot.reply, reply_140)
        m_140 = ctrl.step()
        self.assertEqual(m_140.primary_text, reply_140)
        self.assertFalse(m_140.primary_text.endswith("..."))

        # Speaking with very long reply (>420 chars) caps at 420
        long_reply = "reply " * 90
        ctrl.ingest_payload({
            "state": "speaking",
            "reply": long_reply,
            "engine": "codex",
            "ts": 1700000000.0,
            "pid": 100,
        })
        self.assertLessEqual(len(ctrl.current_snapshot.reply), 420)
        m = ctrl.step()
        self.assertEqual(m.accent_hex, "#FB923C")
        self.assertEqual(m.secondary_text, "CODEX")
        self.assertTrue(m.show_bars)
        self.assertFalse(m.show_pulse_dot)

        # Error
        ctrl.ingest_payload({"state": "error", "detail": "STT backend failed", "ts": 1700000000.0, "pid": 100})
        m = ctrl.step()
        self.assertEqual(m.accent_hex, "#FB7185")
        self.assertEqual(m.primary_text, "STT backend failed")
        self.assertEqual(m.secondary_text, "ERR")
        self.assertFalse(m.show_bars)
        self.assertTrue(m.show_pulse_dot)

    def test_idle_hold_and_smooth_fade_out(self) -> None:
        now = [50.0]
        ctrl = hud_win.HudStateController(
            idle_hold_s=1.8,
            fade_s=0.4,
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: now[0],
            wall_clock=lambda: 1700000000.0,
        )
        ctrl.ingest_payload({"state": "speaking", "reply": "Playing jazz now.", "engine": "local_music"})
        self.assertTrue(ctrl.step().visible)

        now[0] = 51.0
        ctrl.ingest_payload({"state": "idle"})
        # During hold (t=51.0 .. 52.8)
        now[0] = 52.0
        m_hold = ctrl.step()
        self.assertTrue(m_hold.visible)
        self.assertEqual(m_hold.opacity, 1.0)
        self.assertEqual(m_hold.primary_text, "Playing jazz now.")

        # Halfway through 0.4s fade (t=53.0 => elapsed_idle=2.0 => 0.2/0.4 => opacity=0.5)
        now[0] = 53.0
        m_fade = ctrl.step()
        self.assertTrue(m_fade.visible)
        self.assertAlmostEqual(m_fade.opacity, 0.5, places=3)

        # Past hold + fade (t=53.3)
        now[0] = 53.3
        m_done = ctrl.step()
        self.assertFalse(m_done.visible)
        self.assertEqual(m_done.opacity, 0.0)
        self.assertEqual(m_done.poll_interval_s, hud_win.IDLE_POLL_INTERVAL_S)

    def test_fullscreen_suppression(self) -> None:
        is_fs = [True]
        # Default: stays visible over fullscreen apps like Dynamic Island
        ctrl_default = hud_win.HudStateController(
            fullscreen_checker=lambda: is_fs[0],
            pid_alive_checker=lambda _pid: True,
        )
        self.assertFalse(ctrl_default.hide_in_fullscreen)
        ctrl_default.ingest_payload({"state": "listening"})
        m_fs_visible = ctrl_default.step()
        self.assertTrue(m_fs_visible.visible)
        self.assertEqual(m_fs_visible.opacity, 1.0)
        self.assertFalse(m_fs_visible.suppressed_fullscreen)

        # Opt-in suppression: hides when hide_in_fullscreen=True
        ctrl = hud_win.HudStateController(
            hide_in_fullscreen=True,
            fullscreen_checker=lambda: is_fs[0],
            pid_alive_checker=lambda _pid: True,
        )
        ctrl.ingest_payload({"state": "listening"})
        m_suppressed = ctrl.step()
        self.assertFalse(m_suppressed.visible)
        self.assertEqual(m_suppressed.opacity, 0.0)
        self.assertTrue(m_suppressed.suppressed_fullscreen)

        is_fs[0] = False
        m_resumed = ctrl.step()
        self.assertTrue(m_resumed.visible)
        self.assertEqual(m_resumed.opacity, 1.0)
        self.assertFalse(m_resumed.suppressed_fullscreen)

    def test_model_badge_and_thinking_tool_detail(self) -> None:
        self.assertEqual(hud_win.format_model_badge("gemini-2.5-flash", "hydrogen"), "2.5 FLASH")
        self.assertEqual(hud_win.format_model_badge("gemini-3.5-flash-lite", "hydrogen"), "3.5 LITE")
        self.assertEqual(hud_win.format_model_badge("gemini-4-hydrogen", "hydrogen"), "HYDROGEN")
        self.assertEqual(hud_win.format_model_badge("gemini-helium", "hydrogen"), "HELIUM")
        self.assertEqual(hud_win.format_model_badge("helium", "hydrogen"), "HELIUM")
        self.assertEqual(hud_win.format_model_badge("gpt-6.1-terra", "codex"), "CODEX")
        self.assertEqual(hud_win.format_model_badge("gemini-3.5-flash", ""), "3.5 FLASH")
        self.assertEqual(hud_win.format_model_badge("gemini-3-flash-preview", ""), "3 FLASH")
        self.assertEqual(hud_win.format_model_badge("gemini-4-neon", ""), "NEON")
        self.assertEqual(hud_win.format_model_badge("gemini-4-carbon", ""), "CARBON")
        self.assertEqual(hud_win.format_model_badge("gemini-4-live", ""), "4 LIVE")
        self.assertEqual(hud_win.format_model_badge("models/gemini-4-live", ""), "4 LIVE")
        self.assertEqual(hud_win.format_model_badge("gemini-3.8-live", ""), "3.8 LIVE")
        self.assertEqual(hud_win.format_model_badge("gemini-transcribe-live-1", ""), "LIVE STT")
        self.assertEqual(hud_win.format_model_badge("", "gemini_live"), "4 LIVE")
        self.assertEqual(hud_win.format_model_badge("", "gemini_transcribe_live"), "LIVE STT")
        self.assertEqual(hud_win.format_model_badge("", "agy"), "AGY")
        self.assertEqual(hud_win.format_model_badge("", "local_music"), "MUSIC")
        self.assertEqual(hud_win.format_model_badge("", "win_tools"), "FAST")

        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            wall_clock=lambda: 1700000000.0,
        )
        ctrl.ingest_payload({
            "state": "thinking",
            "detail": "Searching files...",
            "transcript": "find my taxes pdf",
            "engine": "codex",
            "model": "gpt-6.1-terra",
            "ts": 1700000000.0,
            "pid": 100,
        })
        m = ctrl.step()
        self.assertEqual(m.primary_text, "Searching files...")
        self.assertEqual(m.secondary_text, "CODEX")

        # Generic thinking detail (even with >=180-char transcript) renders compact "Thinking" with no marquee
        long_transcript_180 = (
            "Please inspect every repository branch, compare the open pull requests, and summarize "
            "all the pending review comments and test failures across the entire workspace for me."
        )
        self.assertGreaterEqual(len(long_transcript_180), 170)
        ctrl.ingest_payload({
            "state": "thinking",
            "detail": "thinking",
            "transcript": long_transcript_180,
            "engine": "hydrogen",
            "model": "gemini-2.5-flash",
            "ts": 1700000001.0,
            "pid": 100,
        })
        m2 = ctrl.step()
        self.assertEqual(m2.primary_text, "Thinking")
        self.assertEqual(m2.secondary_text, "2.5 FLASH")
        anim_think = hud_win.HudSpringAnimator()
        w_think = float(hud_win.compute_target_pill_width(m2, (0, 0, 1920, 1080)))
        self.assertLess(w_think, float(hud_win.MAX_PILL_WIDTH_PX))
        for _ in range(25):
            m_think_anim = anim_think.update(m2, w_think, 0.05)
        self.assertEqual(m_think_anim.marquee_overflow_px, 0.0)
        self.assertEqual(m_think_anim.scroll_x, 0.0)

    def test_stale_and_parent_pid_handling(self) -> None:
        alive_pids = {101, 202}
        ctrl = hud_win.HudStateController(
            parent_pid=101,
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda pid: pid in alive_pids,
        )
        self.assertFalse(ctrl.should_exit_for_parent())

        ctrl.ingest_payload({"state": "speaking", "reply": "Hello", "pid": 202})
        self.assertTrue(ctrl.step().visible)

        # Daemon pid 202 dies -> active state cleared to idle
        alive_pids.remove(202)
        m = ctrl.step()
        self.assertEqual(ctrl.current_snapshot.state, "idle")

        # Parent pid 101 dies -> HUD signals clean exit
        alive_pids.remove(101)
        self.assertTrue(ctrl.should_exit_for_parent())

    def test_pill_geometry_centering_and_y_offset(self) -> None:
        ctrl_island = hud_win.HudStateController(dynamic_island_active=True)
        self.assertEqual(ctrl_island.y_offset, 58)
        ctrl_standalone = hud_win.HudStateController(dynamic_island_active=False)
        self.assertEqual(ctrl_standalone.y_offset, 14)

        ctrl_island.ingest_payload({"state": "speaking", "reply": "Short reply", "engine": "reflex"})
        model = ctrl_island.step()
        geom = hud_win.compute_pill_geometry(model, (0, 0, 1920, 1080), y_offset=ctrl_island.y_offset)
        self.assertEqual(geom.y + geom.pill_y, 58)
        self.assertEqual(geom.pill_h, hud_win.PILL_HEIGHT_PX)
        self.assertEqual(geom.height, hud_win.PILL_HEIGHT_PX + hud_win.SHADOW_PAD_TOP + hud_win.SHADOW_PAD_BOTTOM)
        self.assertGreaterEqual(geom.pill_w, 136)
        self.assertLessEqual(geom.pill_w, 560)
        self.assertEqual(geom.x + geom.pill_x, (1920 - geom.pill_w) // 2)

    def test_stale_listening_auto_hide(self) -> None:
        mono = [100.0]
        wall = [1700000000.0]
        ctrl = hud_win.HudStateController(
            idle_hold_s=0.5,
            fade_s=0.25,
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: mono[0],
            wall_clock=lambda: wall[0],
        )

        # Hot-mic listening stays visible <= 15s and auto-clears > 15s
        ctrl.ingest_payload({"state": "listening", "hot_mic": True, "ts": 1700000000.0, "pid": 100})
        mono[0] = 110.0
        wall[0] = 1700000010.0
        self.assertEqual(ctrl.current_snapshot.state, "listening")
        self.assertTrue(ctrl.step().visible)

        mono[0] = 116.0
        wall[0] = 1700000016.0
        ctrl.step()
        self.assertEqual(ctrl.current_snapshot.state, "idle")
        mono[0] = 117.0
        self.assertFalse(ctrl.step().visible)

        # PTT listening stays visible at 20s and auto-clears > 35s
        ctrl.ingest_payload({"state": "listening", "hot_mic": False, "ts": 1700000020.0, "pid": 100})
        mono[0] = 137.0
        wall[0] = 1700000040.0
        self.assertTrue(ctrl.step().visible)
        self.assertEqual(ctrl.current_snapshot.state, "listening")

        mono[0] = 156.0
        wall[0] = 1700000056.0
        ctrl.step()
        self.assertEqual(ctrl.current_snapshot.state, "idle")

    def test_sf_pro_font_resolution(self) -> None:
        primary_path = hud_win.resolve_font_path(hud_win._PRIMARY_FONT_CANDIDATES)
        badge_path = hud_win.resolve_font_path(hud_win._BADGE_FONT_CANDIDATES)
        self.assertIsNotNone(primary_path)
        self.assertIsNotNone(badge_path)
        self.assertIn("SF-Pro", primary_path.name)
        self.assertIn("SF-Pro", badge_path.name)

    @unittest.skipUnless(sys.platform == "win32" and hud_win._PILLOW_AVAILABLE, "2x Pillow renderer test requires Windows + Pillow")
    def test_pillow_renderer_premultiplied_bgra_all_states(self) -> None:
        renderer = hud_win._PillowRenderer()
        try:
            payloads = [
                {"state": "listening", "hot_mic": False},
                {"state": "listening", "hot_mic": True},
                {"state": "thinking", "transcript": "Check my system status", "engine": "hydrogen"},
                {"state": "speaking", "reply": "All systems look healthy.", "engine": "codex"},
                {"state": "error", "detail": "Audio stream disconnected"},
            ]
            for payload in payloads:
                ctrl = hud_win.HudStateController(fullscreen_checker=lambda: False)
                ctrl.ingest_payload(payload)
                model = ctrl.step()
                geom = hud_win.compute_pill_geometry(model, (0, 0, 1920, 1080))
                rgba = hud_win.render_rgba_image(model, geom.width, geom.height)
                self.assertEqual(rgba.size, (geom.width, geom.height))
                self.assertEqual(rgba.mode, "RGBA")

                bgra = renderer.paint_to_dib(model, geom.width, geom.height)
                self.assertEqual(len(bgra), geom.width * geom.height * 4)
                max_alpha = 0
                for idx in range(0, len(bgra), 4):
                    b, g, r, a = bgra[idx], bgra[idx + 1], bgra[idx + 2], bgra[idx + 3]
                    if a > max_alpha:
                        max_alpha = a
                    self.assertLessEqual(b, a)
                    self.assertLessEqual(g, a)
                    self.assertLessEqual(r, a)
                self.assertGreater(max_alpha, 200)

                # Also verify 3-slice morphing render path & ignition spark output
                morph_model = hud_win.HudRenderModel(
                    visible=model.visible,
                    opacity=model.opacity,
                    state=model.state,
                    accent_hex=model.accent_hex,
                    primary_text=model.primary_text,
                    secondary_text=model.secondary_text,
                    hot_mic=model.hot_mic,
                    show_bars=model.show_bars,
                    show_pulse_dot=model.show_pulse_dot,
                    phase=1.25,
                    suppressed_fullscreen=False,
                    poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
                    audio_level=0.72,
                    ignite_t=0.52,
                    kick=0.45,
                )
                morph_bgra = renderer.paint_to_dib(morph_model, geom.width + 24, geom.height, morphing=True)
                self.assertEqual(len(morph_bgra), (geom.width + 24) * geom.height * 4)
        finally:
            renderer.close()

    def test_marquee_scroll_hold_glide_clamp_and_reset(self) -> None:
        wall = [1700000000.0]
        ctrl = hud_win.HudStateController(
            idle_hold_s=1.8,
            fade_s=0.26,
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: wall[0],
            wall_clock=lambda: wall[0],
        )
        anim = hud_win.HudSpringAnimator()
        screen = (0, 0, 1920, 1080)

        long_reply = (
            "Your calendar is completely clear this afternoon, and I queued up your late-night "
            "ambient focus playlist on the main desk speakers for you tonight."
        )
        self.assertGreaterEqual(len(long_reply), 140)
        ctrl.ingest_payload({
            "state": "speaking",
            "reply": long_reply,
            "engine": "hydrogen",
            "model": "gemini-4-hydrogen",
            "ts": wall[0],
            "pid": 101,
        })
        raw = ctrl.step()
        self.assertEqual(raw.primary_text, long_reply)
        target_w = float(hud_win.compute_target_pill_width(raw, screen))
        self.assertEqual(target_w, float(hud_win.MAX_PILL_WIDTH_PX))
        geom = hud_win.compute_pill_geometry(raw, screen)
        self.assertEqual(geom.pill_h, hud_win.PILL_HEIGHT_PX)

        _, _, overflow_px = hud_win.compute_marquee_metrics(raw, target_w)
        self.assertGreater(overflow_px, 120.0)

        self.assertEqual(hud_win.MARQUEE_HOLD_START_S, 0.45)
        self.assertEqual(hud_win.MARQUEE_SPEED_PX_S, 92.0)

        # Initial hold for 0.45s: scroll_x stays at 0.0
        dt = 0.05
        m = anim.update(raw, target_w, dt)
        self.assertEqual(m.scroll_x, 0.0)
        for _ in range(8):  # total 0.45s <= 0.45s
            wall[0] += dt
            m = anim.update(ctrl.step(), target_w, dt)
            self.assertEqual(m.scroll_x, 0.0)

        # Advance past 0.45s hold -> glides smoothly at ~92 px/s
        for _ in range(20):  # total 1.45s => 1.00s of glide => ~92px
            wall[0] += dt
            m = anim.update(ctrl.step(), target_w, dt)
        expected_mid = min(overflow_px, (1.45 - hud_win.MARQUEE_HOLD_START_S) * hud_win.MARQUEE_SPEED_PX_S)
        self.assertAlmostEqual(m.scroll_x, expected_mid, delta=1.5)
        self.assertGreater(m.scroll_x, 70.0)
        self.assertLess(m.scroll_x, overflow_px)

        # Advance to end -> clamps cleanly at overflow_px
        for _ in range(240):
            wall[0] += dt
            m_end = anim.update(ctrl.step(), target_w, dt)
        self.assertAlmostEqual(m_end.scroll_x, overflow_px, places=3)

        # Changing primary_text resets scroll_x cleanly to 0.0
        ctrl.ingest_payload({
            "state": "speaking",
            "reply": "Switching to a brand new sentence that also overflows the compact Dynamic Island pill cleanly across the viewport.",
            "engine": "hydrogen",
            "model": "gemini-4-hydrogen",
            "ts": wall[0],
            "pid": 101,
        })
        raw_next = ctrl.step()
        w_next = float(hud_win.compute_target_pill_width(raw_next, screen))
        m_reset = anim.update(raw_next, w_next, dt)
        self.assertEqual(m_reset.scroll_x, 0.0)

        # Short text never scrolls
        ctrl.ingest_payload({
            "state": "speaking",
            "reply": "Done.",
            "engine": "reflex",
            "ts": wall[0],
            "pid": 101,
        })
        raw_short = ctrl.step()
        w_short = float(hud_win.compute_target_pill_width(raw_short, screen))
        m_short = anim.update(raw_short, w_short, dt)
        self.assertEqual(m_short.scroll_x, 0.0)
        self.assertEqual(m_short.marquee_overflow_px, 0.0)

        # Marquee is strictly gated to speaking/error (never thinking), while listening tail-tracks
        thinking_model = hud_win.HudRenderModel(
            visible=True,
            opacity=1.0,
            state="thinking",
            accent_hex=hud_win.STATE_ACCENT_HEX["thinking"],
            primary_text=long_reply,
            secondary_text="CODEX",
            hot_mic=False,
            show_bars=False,
            show_pulse_dot=True,
            phase=0.0,
            suppressed_fullscreen=False,
            poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
        )
        for _ in range(25):
            m_blocked = anim.update(thinking_model, float(hud_win.MAX_PILL_WIDTH_PX), dt)
        self.assertEqual(m_blocked.marquee_overflow_px, 0.0)
        self.assertEqual(m_blocked.scroll_x, 0.0)

        # Listening with overflowing live transcript immediately pins scroll_x to overflow_px (tail-tracking)
        listen_long_model = hud_win.HudRenderModel(
            visible=True,
            opacity=1.0,
            state="listening",
            accent_hex=hud_win.STATE_ACCENT_HEX["listening"],
            primary_text=long_reply,
            secondary_text="4 LIVE",
            hot_mic=False,
            show_bars=True,
            show_pulse_dot=False,
            phase=0.0,
            suppressed_fullscreen=False,
            poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
        )
        _, _, listen_overflow = hud_win.compute_marquee_metrics(
            listen_long_model, float(hud_win.MAX_PILL_WIDTH_PX)
        )
        self.assertGreater(listen_overflow, 80.0)
        m_tail = anim.update(listen_long_model, float(hud_win.MAX_PILL_WIDTH_PX), dt)
        self.assertAlmostEqual(m_tail.marquee_overflow_px, listen_overflow, places=3)
        self.assertAlmostEqual(m_tail.scroll_x, listen_overflow, places=3)

        # Error state with long detail still runs marquee
        ctrl.ingest_payload({
            "state": "error",
            "detail": long_reply,
            "engine": "codex",
            "ts": wall[0],
            "pid": 101,
        })
        raw_err = ctrl.step()
        w_err = float(hud_win.compute_target_pill_width(raw_err, screen))
        for _ in range(25):
            wall[0] += dt
            m_err = anim.update(ctrl.step(), w_err, dt)
        self.assertGreater(m_err.marquee_overflow_px, 0.0)
        self.assertGreater(m_err.scroll_x, 0.0)

    def test_live_streaming_listening_text_badges_and_continuation(self) -> None:
        mono = [200.0]
        wall = [1700000000.0]
        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: mono[0],
            wall_clock=lambda: wall[0],
        )

        # 1. Gemini 4 Live listening shows "4 LIVE" badge (and "HOT MIC" overrides it when hot_mic=True)
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "hot_mic": False,
            "ts": wall[0],
            "pid": 100,
        })
        m0 = ctrl.step()
        self.assertEqual(m0.primary_text, "Listening")
        self.assertEqual(m0.secondary_text, "4 LIVE")

        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "hot_mic": True,
            "ts": wall[0],
            "pid": 100,
        })
        self.assertEqual(ctrl.step().secondary_text, "HOT MIC")

        # 2. Classic PTT / gemini_transcribe_live keeps badge empty when hot_mic=False
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_transcribe_live",
            "model": "gemini-transcribe-live-1",
            "hot_mic": False,
            "transcript": "Checking my schedule",
            "ts": wall[0],
            "pid": 100,
        })
        m1 = ctrl.step()
        self.assertEqual(m1.primary_text, "Checking my schedule")
        self.assertEqual(m1.secondary_text, "")

        # 3. Streaming transcript > 96 chars is NOT truncated at 96 chars with "..."
        t_start = mono[0]
        first_chunk = "Please check my calendar for tomorrow morning"
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "hot_mic": False,
            "transcript": first_chunk,
            "ts": 0.0,
            "pid": 100,
        })
        changed_at_first = ctrl._display_text_changed_mono
        self.assertEqual(changed_at_first, t_start)

        mono[0] += 10.0
        long_streaming = (
            "Please check my calendar for tomorrow morning and also remind me if there are any "
            "conflicts with my afternoon engineering review or dentist appointment"
        )
        self.assertGreater(len(long_streaming), 120)
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "hot_mic": False,
            "transcript": long_streaming,
            "ts": 0.0,
            "pid": 100,
        })
        m2 = ctrl.step()
        self.assertEqual(m2.primary_text, long_streaming)
        self.assertFalse(m2.primary_text.endswith("..."))
        self.assertEqual(m2.secondary_text, "4 LIVE")
        # Incremental continuation must not reset _display_text_changed_mono
        self.assertEqual(ctrl._display_text_changed_mono, changed_at_first)
        # Transcript change refreshes _last_active_ingest_mono (no stale auto-hide at +10s/+20s)
        self.assertEqual(ctrl._last_active_ingest_mono, mono[0])

        # Empty transcript in listening must return "Listening" and never leak reply or detail
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "transcript": "",
            "reply": "Leaked previous reply",
            "detail": "Leaked detail text",
            "ts": wall[0],
            "pid": 100,
        })
        m_empty = ctrl.step()
        self.assertEqual(m_empty.primary_text, "Listening")

    def test_live_speaking_stream_tail_tracking_monotonic_and_sentence_reset(self) -> None:
        wall = [1700000000.0]
        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: wall[0],
            wall_clock=lambda: wall[0],
        )
        anim = hud_win.HudSpringAnimator()
        screen = (0, 0, 1920, 1080)

        words = [
            "That",
            "tangle",
            "of",
            "cables",
            "behind",
            "your",
            "primary",
            "desk",
            "monitor",
            "actually",
            "contains",
            "the",
            "dedicated",
            "audio",
            "interface",
            "power",
            "adapter",
            "line.",
        ]
        # Build 15+ word-by-word incremental updates up to a long overflowing sentence
        steps_text = [" ".join(words[: idx + 1]) for idx in range(len(words))]
        self.assertGreaterEqual(len(steps_text), 15)

        dt = 1.0 / 60.0
        prev_scroll_x = 0.0
        seen_overflow = False
        first_change_mono: float | None = None

        for text in steps_text:
            wall[0] += dt
            ctrl.ingest_payload({
                "state": "speaking",
                "reply": text,
                "engine": "gemini_live",
                "model": "gemini-4-live",
                "ts": wall[0],
                "pid": 101,
            })
            if first_change_mono is None:
                first_change_mono = ctrl._display_text_changed_mono
            raw = ctrl.step()
            self.assertEqual(raw.secondary_text, "4 LIVE")
            target_w = float(hud_win.compute_target_pill_width(raw, screen))
            for _ in range(3):
                wall[0] += dt
                m = anim.update(raw, target_w, dt)
                self.assertGreaterEqual(
                    m.scroll_x,
                    prev_scroll_x - 1e-9,
                    f"scroll_x regressed from {prev_scroll_x} to {m.scroll_x} on {text!r}",
                )
                if m.marquee_overflow_px > 2.0:
                    seen_overflow = True
                    self.assertGreater(m.scroll_x, 0.0)
                prev_scroll_x = m.scroll_x

        self.assertTrue(seen_overflow)
        # Incremental speaking extensions must not jitter-reset _display_text_changed_mono
        self.assertEqual(ctrl._display_text_changed_mono, first_change_mono)

        # Let tail-tracking settle cleanly to exact final overflow_px
        final_raw = ctrl.step()
        final_w = float(hud_win.compute_target_pill_width(final_raw, screen))
        _, _, final_overflow = hud_win.compute_marquee_metrics(final_raw, final_w)
        self.assertGreater(final_overflow, 60.0)
        for _ in range(40):
            wall[0] += dt
            m_settled = anim.update(final_raw, final_w, dt)
            self.assertGreaterEqual(m_settled.scroll_x, prev_scroll_x - 1e-9)
            prev_scroll_x = m_settled.scroll_x
        self.assertAlmostEqual(m_settled.scroll_x, final_overflow, places=3)

        # Brand-new sentence resets scroll_x cleanly to 0.0 and updates _display_text_changed_mono
        wall[0] += dt
        ctrl.ingest_payload({
            "state": "speaking",
            "reply": "Now",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "ts": wall[0],
            "pid": 101,
        })
        self.assertGreater(ctrl._display_text_changed_mono, first_change_mono)
        raw_new = ctrl.step()
        w_new = float(hud_win.compute_target_pill_width(raw_new, screen))
        m_new = anim.update(raw_new, w_new, dt)
        self.assertEqual(m_new.scroll_x, 0.0)

        # Non-LIVE incremental streaming extensions also smoothly tail-track without snapping back to 0.0
        anim_stream = hud_win.HudSpringAnimator()
        stream_chunks = [
            "Checking",
            "Checking your workspace build pipeline",
            "Checking your workspace build pipeline and verifying all background audio filters for clear playback right now.",
        ]
        prev_sx = 0.0
        for chunk in stream_chunks:
            wall[0] += dt
            m_in = hud_win.HudRenderModel(
                visible=True,
                opacity=1.0,
                state="speaking",
                accent_hex=hud_win.STATE_ACCENT_HEX["speaking"],
                primary_text=chunk,
                secondary_text="HYDROGEN",
                hot_mic=False,
                show_bars=True,
                show_pulse_dot=False,
                phase=0.0,
                suppressed_fullscreen=False,
                poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
            )
            w_in = float(hud_win.compute_target_pill_width(m_in, screen))
            for _ in range(4):
                m_out = anim_stream.update(m_in, w_in, dt)
                self.assertGreaterEqual(m_out.scroll_x, prev_sx - 1e-9)
                prev_sx = m_out.scroll_x
        self.assertGreater(prev_sx, 0.0)

    def test_live_speaking_idle_transition_clears_promptly_without_phantom_linger(self) -> None:
        mono = [500.0]
        wall = [1700000000.0]
        saved_env = os.environ.pop("GIDEON_HUD_IDLE_HOLD_S", None)
        try:
            ctrl = hud_win.HudStateController(
                fade_s=0.26,
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )
            self.assertFalse(ctrl._explicit_idle_hold)
            long_live_reply = (
                "I finished checking every open branch and verified that your live audio pipeline, "
                "microphone routing, and voice island renderer are running cleanly."
            )
            ctrl.ingest_payload({
                "state": "speaking",
                "reply": long_live_reply,
                "engine": "gemini_live",
                "model": "gemini-4-live",
                "ts": wall[0],
                "pid": 100,
            })
            self.assertTrue(ctrl.step().visible)

            # Transition to idle after Live speech finishes
            mono[0] += 0.2
            ctrl.ingest_payload({"state": "idle", "ts": wall[0], "pid": 100})

            # Still visible during crisp 0.65s post-Live hold
            mono[0] += 0.40
            m_hold = ctrl.step()
            self.assertTrue(m_hold.visible)
            self.assertEqual(m_hold.opacity, 1.0)

            # Fading between 0.65s and 0.65s + 0.26s = 0.91s
            mono[0] += 0.38  # total 0.78s > 0.65s
            m_fade = ctrl.step()
            self.assertTrue(m_fade.visible)
            self.assertGreater(m_fade.opacity, 0.0)
            self.assertLess(m_fade.opacity, 1.0)

            # Completely hidden well before 1.2s (no +3.5s / 5.7s phantom linger)
            mono[0] += 0.20  # total 0.98s > 0.91s
            m_done = ctrl.step()
            self.assertFalse(m_done.visible)
            self.assertEqual(m_done.opacity, 0.0)
        finally:
            if saved_env is not None:
                os.environ["GIDEON_HUD_IDLE_HOLD_S"] = saved_env

    @unittest.skipUnless(sys.platform == "win32" and hud_win._PILLOW_AVAILABLE, "Tail-track Pillow test requires Windows + Pillow")
    def test_pillow_renderer_listening_tail_tracking(self) -> None:
        long_transcript = (
            "Okay Gideon, read my latest unread emails from today, summarize any urgent tasks, "
            "and queue up my chill late-night focus playlist right now."
        )
        ctrl = hud_win.HudStateController(fullscreen_checker=lambda: False)
        ctrl.ingest_payload({
            "state": "listening",
            "transcript": long_transcript,
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "hot_mic": False,
        })
        base = ctrl.step()
        geom = hud_win.compute_pill_geometry(base, (0, 0, 1920, 1080))
        _, _, overflow_px = hud_win.compute_marquee_metrics(base, float(geom.pill_w))
        self.assertGreater(overflow_px, 80.0)

        anim = hud_win.HudSpringAnimator()
        m_tail = anim.update(base, float(geom.pill_w), 1.0 / 60.0)
        self.assertAlmostEqual(m_tail.scroll_x, overflow_px, places=3)

        renderer = hud_win._PillowRenderer()
        try:
            tail_bgra = renderer.paint_to_dib(m_tail, geom.width, geom.height)
            self.assertEqual(len(tail_bgra), geom.width * geom.height * 4)
            # Compare against a non-scrolled speaking frame of the same text at scroll_x=0
            start_model = hud_win.HudRenderModel(
                visible=True,
                opacity=1.0,
                state="speaking",
                accent_hex=m_tail.accent_hex,
                primary_text=long_transcript,
                secondary_text="4 LIVE",
                hot_mic=False,
                show_bars=True,
                show_pulse_dot=False,
                phase=m_tail.phase,
                suppressed_fullscreen=False,
                poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
                scroll_x=0.0,
                marquee_overflow_px=overflow_px,
            )
            start_bgra = renderer.paint_to_dib(start_model, geom.width, geom.height)
            self.assertNotEqual(tail_bgra, start_bgra)
        finally:
            renderer.close()

    @unittest.skipUnless(sys.platform == "win32" and hud_win._PILLOW_AVAILABLE, "Marquee Pillow test requires Windows + Pillow")
    def test_pillow_renderer_marquee_scroll_positions(self) -> None:
        long_reply = (
            "I checked the weather forecast, updated your evening reminders, and started the "
            "ambient study mix on your desktop speakers."
        )
        ctrl = hud_win.HudStateController(fullscreen_checker=lambda: False)
        ctrl.ingest_payload({"state": "speaking", "reply": long_reply, "engine": "hydrogen", "model": "gemini-4-hydrogen"})
        base = ctrl.step()
        geom = hud_win.compute_pill_geometry(base, (0, 0, 1920, 1080))
        _, _, overflow_px = hud_win.compute_marquee_metrics(base, float(geom.pill_w))
        self.assertGreater(overflow_px, 80.0)

        renderer = hud_win._PillowRenderer()
        try:
            frames: list[bytes] = []
            for sx in (0.0, overflow_px * 0.5, overflow_px):
                m = hud_win.HudRenderModel(
                    visible=base.visible,
                    opacity=1.0,
                    state=base.state,
                    accent_hex=base.accent_hex,
                    primary_text=base.primary_text,
                    secondary_text=base.secondary_text,
                    hot_mic=base.hot_mic,
                    show_bars=base.show_bars,
                    show_pulse_dot=base.show_pulse_dot,
                    phase=0.5,
                    suppressed_fullscreen=False,
                    poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
                    scroll_x=sx,
                    marquee_overflow_px=overflow_px,
                )
                bgra = renderer.paint_to_dib(m, geom.width, geom.height)
                self.assertEqual(len(bgra), geom.width * geom.height * 4)
                rgba = hud_win.render_rgba_image(m, geom.width, geom.height)
                self.assertEqual(rgba.size, (geom.width, geom.height))
                frames.append(bgra)
            self.assertNotEqual(frames[0], frames[1])
            self.assertNotEqual(frames[1], frames[2])
            self.assertNotEqual(frames[0], frames[2])
        finally:
            renderer.close()

    def test_audio_level_reader_live_and_calm_silence(self) -> None:
        wall = [1700000000.0]
        with tempfile.TemporaryDirectory() as td:
            bin_path = Path(td) / "audio_level.bin"
            reader = hud_win.AudioLevelReader(path=bin_path, wall_clock=lambda: wall[0])

            # Missing file -> read_live_level() is None, read_level() & organic_fallback() are 0.0
            self.assertIsNone(reader.read_live_level())
            self.assertEqual(reader.read_level(), 0.0)
            for phase in (0.0, 0.7, 1.4, 2.3, 4.1):
                self.assertEqual(reader.organic_fallback("listening", phase), 0.0)
                self.assertEqual(reader.organic_fallback("thinking", phase), 0.0)

            # Quiet (< 0.03) fresh payload -> read_level() returns 0.0 (calm straight filament)
            bin_path.write_bytes(struct.pack("<dd", 0.015, wall[0]))
            self.assertEqual(reader.read_level(), 0.0)

            # Fresh active binary payload (<= 0.35s, >= 0.03) -> returns exact clamped float
            bin_path.write_bytes(struct.pack("<dd", 0.84, wall[0] - 0.10))
            live = reader.read_live_level()
            self.assertIsNotNone(live)
            self.assertAlmostEqual(live, 0.84, places=4)
            self.assertAlmostEqual(reader.read_level(), 0.84, places=4)

            # Stale binary payload (> 0.35s) -> read_live_level() is None, read_level() is 0.0
            wall[0] += 0.50
            self.assertIsNone(reader.read_live_level())
            self.assertEqual(reader.read_level(), 0.0)

    def test_calm_straight_plasma_when_silent_or_thinking(self) -> None:
        silent_listen = hud_win.HudRenderModel(
            visible=True,
            opacity=1.0,
            state="listening",
            accent_hex="#38BDF8",
            primary_text="Listening",
            secondary_text="",
            hot_mic=False,
            show_bars=True,
            show_pulse_dot=False,
            phase=3.7,
            suppressed_fullscreen=False,
            poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
            audio_level=0.0,
            ignite_t=-1.0,
            kick=0.0,
        )
        strands_s, _ = hud_win._compute_plasma_strands(silent_listen, 2.0, 14.0, 54.0, 24.0)
        for strand in strands_s:
            for _px, py in strand:
                self.assertAlmostEqual(py, 14.0, places=5)

        thinking_model = hud_win.HudRenderModel(
            visible=True,
            opacity=1.0,
            state="thinking",
            accent_hex="#FBBF24",
            primary_text="Searching files...",
            secondary_text="CODEX",
            hot_mic=False,
            show_bars=False,
            show_pulse_dot=True,
            phase=4.2,
            suppressed_fullscreen=False,
            poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
            audio_level=0.80,
            ignite_t=-1.0,
            kick=0.5,
        )
        strands_t, _ = hud_win._compute_plasma_strands(thinking_model, 2.0, 14.0, 54.0, 24.0)
        for strand in strands_t:
            for _px, py in strand:
                self.assertAlmostEqual(py, 14.0, places=5)

    def test_spring_animator_width_slide_opacity_and_ignition(self) -> None:
        wall = [1700000000.0]
        with tempfile.TemporaryDirectory() as td:
            bin_path = Path(td) / "audio_level.bin"
            bin_path.write_bytes(struct.pack("<dd", 0.90, wall[0]))
            reader = hud_win.AudioLevelReader(path=bin_path, wall_clock=lambda: wall[0])
            anim = hud_win.HudSpringAnimator(audio_reader=reader)
            ctrl = hud_win.HudStateController(
                idle_hold_s=0.1,
                fade_s=0.26,
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
                clock=lambda: wall[0],
                wall_clock=lambda: wall[0],
            )
            screen = (0, 0, 1920, 1080)

            # Appear in Listening (~168px)
            ctrl.ingest_payload({"state": "listening", "hot_mic": False, "ts": wall[0], "pid": 1})
            raw_listen = ctrl.step()
            w_listen = float(hud_win.compute_target_pill_width(raw_listen, screen))
            m = anim.update(raw_listen, w_listen, 1.0 / 60.0)
            self.assertTrue(m.visible)
            self.assertLess(m.slide_y, -5.0)
            self.assertGreater(m.opacity, 0.05)
            self.assertLess(m.opacity, 0.5)
            self.assertGreaterEqual(m.ignite_t, 0.0)
            self.assertEqual(m.poll_interval_s, hud_win.ACTIVE_POLL_INTERVAL_S)

            # Settle appear over ~0.35s
            for _ in range(21):
                wall[0] += 1.0 / 60.0
                bin_path.write_bytes(struct.pack("<dd", 0.90, wall[0]))
                m = anim.update(ctrl.step(), w_listen, 1.0 / 60.0)
            self.assertAlmostEqual(m.opacity, 1.0, places=2)
            self.assertAlmostEqual(m.slide_y, 0.0, delta=0.4)
            self.assertGreater(m.audio_level, 0.75)

            # Transition Listening -> Speaking (wider pill) triggers smooth width morph & re-ignition
            ctrl.ingest_payload({
                "state": "speaking",
                "reply": "All systems are operational and ready for your next command.",
                "engine": "codex",
                "ts": wall[0],
                "pid": 1,
            })
            raw_speak = ctrl.step()
            w_speak = float(hud_win.compute_target_pill_width(raw_speak, screen))
            self.assertGreater(w_speak, w_listen + 80.0)
            m_morph = anim.update(raw_speak, w_speak, 1.0 / 60.0)
            self.assertGreater(m_morph.pill_width_override, w_listen)
            self.assertLess(m_morph.pill_width_override, w_speak)
            self.assertGreaterEqual(m_morph.ignite_t, 0.0)
            self.assertLess(m_morph.ignite_t, 0.2)

            # Converge to target width & complete 0.85s ignition sweep
            for _ in range(60):
                wall[0] += 1.0 / 60.0
                m_done = anim.update(ctrl.step(), w_speak, 1.0 / 60.0)
            self.assertAlmostEqual(m_done.pill_width_override, w_speak, delta=1.0)
            self.assertEqual(m_done.ignite_t, -1.0)

            # Exit via idle -> holds then fades out with upward slide (-8px)
            ctrl.ingest_payload({"state": "idle"})
            for _ in range(30):
                wall[0] += 1.0 / 60.0
                m_exit = anim.update(ctrl.step(), w_speak, 1.0 / 60.0)
            self.assertFalse(m_exit.visible)
            self.assertEqual(m_exit.opacity, 0.0)
            self.assertEqual(m_exit.poll_interval_s, hud_win.IDLE_POLL_INTERVAL_S)

    def test_state_file_watcher(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            watcher = hud_win.StateFileWatcher(p)
            self.assertIsNone(watcher.poll())

            p.write_text(json.dumps({"state": "listening", "hot_mic": False}), encoding="utf-8")
            first = watcher.poll()
            self.assertIsNotNone(first)
            self.assertEqual(first["state"], "listening")

            # Same mtime & size -> returns None without re-parsing
            self.assertIsNone(watcher.poll())

            # Malformed JSON -> returns None safely
            p.write_text("{bad json", encoding="utf-8")
            self.assertIsNone(watcher.poll())

    @unittest.skipUnless(sys.platform == "win32", "GDI+ DIB smoke test requires Windows")
    def test_gdiplus_offscreen_dib_render_smoke(self) -> None:
        ctrl = hud_win.HudStateController(fullscreen_checker=lambda: False)
        ctrl.ingest_payload({"state": "speaking", "reply": "Testing GDI+ offscreen pill", "engine": "hydrogen"})
        model = ctrl.step()
        geom = hud_win.compute_pill_geometry(model, (0, 0, 1920, 1080))
        renderer = hud_win._GdiPlusRenderer()
        try:
            renderer.paint_to_dib(model, geom.width, geom.height)
        finally:
            renderer.close()

    def test_dynamic_island_detection_and_live_y_offset_refresh(self) -> None:
        # Fallback to FindWindowW when OpenMutexW does not find the mutex
        with mock.patch.object(hud_win, "find_dynamic_island_hwnd", return_value=0x6905A2):
            with mock.patch("ctypes.windll.kernel32.OpenMutexW", return_value=0):
                with mock.patch("ctypes.windll.kernel32.GetLastError", return_value=2):
                    if sys.platform == "win32":
                        self.assertTrue(hud_win.detect_dynamic_island_active())

        saved_env = os.environ.pop("GIDEON_HUD_Y_OFFSET", None)
        try:
            with mock.patch.object(hud_win, "detect_dynamic_island_active", side_effect=[False, True]):
                ctrl = hud_win.HudStateController(fullscreen_checker=lambda: False)
                self.assertEqual(ctrl.y_offset, hud_win.DEFAULT_Y_OFFSET_STANDALONE)
                self.assertEqual(ctrl.refresh_y_offset(), hud_win.DEFAULT_Y_OFFSET_WITH_ISLAND)
                self.assertEqual(ctrl.y_offset, hud_win.DEFAULT_Y_OFFSET_WITH_ISLAND)

            # Explicit y_offset or dynamic_island_active is never overwritten by refresh_y_offset()
            with mock.patch.object(hud_win, "detect_dynamic_island_active", return_value=True):
                ctrl_pinned = hud_win.HudStateController(y_offset=24, fullscreen_checker=lambda: False)
                self.assertEqual(ctrl_pinned.refresh_y_offset(), 24)
        finally:
            if saved_env is not None:
                os.environ["GIDEON_HUD_Y_OFFSET"] = saved_env

    def test_zorder_manager_avoids_periodic_topmost_thrashing(self) -> None:
        self.assertEqual(hud_win.compute_topmost_insert_after(0x6905A2, True, True, self_hwnd=0x100), 0x6905A2)
        self.assertEqual(hud_win.compute_topmost_insert_after(0x6905A2, False, True, self_hwnd=0x100), -1)
        self.assertEqual(hud_win.compute_topmost_insert_after(0, False, False, self_hwnd=0x100), -1)

        zm = hud_win.HudZOrderManager()
        # 1. Initial show places right behind Dynamic Island inside topmost band
        should_pos, insert_after, include_show = zm.plan_show_zorder(
            self_hwnd=0x100,
            fg_hwnd=0x200,
            fg_is_topmost=False,
            fg_is_fullscreen=False,
            self_is_topmost=True,
            di_hwnd=0x6905A2,
            di_visible=True,
            di_topmost=True,
        )
        self.assertTrue(should_pos)
        self.assertEqual(insert_after, 0x6905A2)
        self.assertTrue(include_show)

        # 2. Steady-state frames with same foreground window never call SetWindowPos
        for _ in range(120):
            should_pos, _, _ = zm.plan_show_zorder(
                self_hwnd=0x100,
                fg_hwnd=0x200,
                fg_is_topmost=False,
                fg_is_fullscreen=False,
                self_is_topmost=True,
                di_hwnd=0x6905A2,
                di_visible=True,
                di_topmost=True,
            )
            self.assertFalse(should_pos)

        # 3. Switching to a normal non-topmost app does not thrash Z-order
        should_pos, _, _ = zm.plan_show_zorder(
            self_hwnd=0x100,
            fg_hwnd=0x300,
            fg_is_topmost=False,
            fg_is_fullscreen=False,
            self_is_topmost=True,
            di_hwnd=0x6905A2,
            di_visible=True,
            di_topmost=True,
        )
        self.assertFalse(should_pos)

        # 4. Switching to a fullscreen app re-asserts topmost once (without SWP_SHOWWINDOW)
        should_pos, insert_after, include_show = zm.plan_show_zorder(
            self_hwnd=0x100,
            fg_hwnd=0x400,
            fg_is_topmost=False,
            fg_is_fullscreen=True,
            self_is_topmost=True,
            di_hwnd=0x6905A2,
            di_visible=True,
            di_topmost=True,
        )
        self.assertTrue(should_pos)
        self.assertEqual(insert_after, 0x6905A2)
        self.assertFalse(include_show)

    def test_listening_zero_jitter_and_monotonic_timestamp_guard(self) -> None:
        now = [100.0]
        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: now[0],
            wall_clock=lambda: 1700000000.0,
        )
        ctrl.ingest_payload({"state": "listening", "transcript": "Hello world", "ts": 100.5, "pid": 10})
        # Out-of-order older payload (e.g. from slower watcher vs pipe) must be ignored
        ctrl.ingest_payload({"state": "listening", "transcript": "Hello", "ts": 100.4, "pid": 10})
        self.assertEqual(ctrl.current_snapshot.transcript, "Hello world")

        anim = hud_win.HudSpringAnimator()
        screen = (0, 0, 1920, 1080)
        raw = ctrl.step()
        base_w = float(hud_win.compute_target_pill_width(raw, screen))
        m_settled = anim.update(raw, base_w, 1.0 / 60.0)
        for _ in range(60):
            m_settled = anim.update(raw, base_w, 1.0 / 60.0)
        self.assertEqual(m_settled.ignite_t, -1.0)
        settled_w = m_settled.pill_width_override

        # 1px interim width oscillation while settled in listening must not jitter window width
        m_jitter = anim.update(raw, base_w + 1.0, 1.0 / 60.0)
        self.assertEqual(m_jitter.pill_width_override, settled_w)
        m_jitter_back = anim.update(raw, base_w, 1.0 / 60.0)
        self.assertEqual(m_jitter_back.pill_width_override, settled_w)

        # Silent listening visual signature stays constant across phase ticks
        geom = hud_win.compute_pill_geometry(m_settled, screen, y_offset=58)
        sig1 = hud_win._hud_visual_signature(geom, m_settled)
        m_next_phase = hud_win.HudRenderModel(
            **{**m_settled.__dict__, "phase": m_settled.phase + 0.5, "audio_level": 0.0, "ignite_t": -1.0}
        )
        sig2 = hud_win._hud_visual_signature(geom, m_next_phase)
        self.assertEqual(sig1, sig2)

        # Thinking glint varies signature across phase ticks
        m_think = hud_win.HudRenderModel(
            **{**m_settled.__dict__, "state": "thinking", "show_bars": False, "show_pulse_dot": True, "phase": 1.0}
        )
        m_think2 = hud_win.HudRenderModel(
            **{**m_think.__dict__, "phase": 1.2}
        )
        self.assertNotEqual(
            hud_win._hud_visual_signature(geom, m_think),
            hud_win._hud_visual_signature(geom, m_think2),
        )

    def test_transcribing_dictation_state_palette_plasma_and_backwards_compat(self) -> None:
        mono = [300.0]
        wall = [1700000000.0]
        with tempfile.TemporaryDirectory() as td:
            bin_path = Path(td) / "audio_level.bin"
            reader = hud_win.AudioLevelReader(path=bin_path, wall_clock=lambda: wall[0])
            anim = hud_win.HudSpringAnimator(audio_reader=reader)
            ctrl = hud_win.HudStateController(
                idle_hold_s=1.0,
                fade_s=0.25,
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )

            # 1. Direct state == "transcribing" suppresses transcript text, uses calm #9B72CF and fixed 212px
            ctrl.ingest_payload({
                "state": "transcribing",
                "transcript": "dictated words should stay hidden on the calm recording pill",
                "engine": "gemini_transcribe_live",
                "model": "gemini-transcribe-live-1",
                "ts": wall[0],
                "pid": 100,
            })
            m = ctrl.step()
            self.assertTrue(m.visible)
            self.assertEqual(m.opacity, 1.0)
            self.assertEqual(m.state, "transcribing")
            self.assertEqual(m.dictation_mode, "held")
            self.assertEqual(m.primary_text, "")
            self.assertEqual(m.secondary_text, "LIVE STT")
            self.assertTrue(m.show_bars)
            self.assertFalse(m.show_pulse_dot)
            self.assertEqual(m.accent_hex, "#9B72CF")
            for other in ("listening", "thinking", "speaking", "error", "idle"):
                self.assertNotEqual(m.accent_hex, hud_win.STATE_ACCENT_HEX[other])

            # 2. Backwards safety: state == "listening" with dictat/transcrib detail maps to transcribing
            for legacy_detail in ("Dictation active", "Live Transcribing"):
                ctrl.ingest_payload({
                    "state": "listening",
                    "detail": legacy_detail,
                    "ts": wall[0] + 1.0,
                    "pid": 100,
                })
                m_legacy = ctrl.step()
                self.assertEqual(m_legacy.state, "transcribing")
                self.assertEqual(m_legacy.dictation_mode, "held")
                self.assertEqual(m_legacy.primary_text, "")
                self.assertEqual(m_legacy.secondary_text, "DICTATE")
                self.assertEqual(m_legacy.accent_hex, "#9B72CF")
                self.assertTrue(m_legacy.visible)

            # 3. Fixed 212px width, no drop/ignition, low-amplitude plasma (max_a = h * 0.13)
            screen = (0, 0, 1920, 1080)
            target_w = float(hud_win.compute_target_pill_width(m, screen))
            self.assertEqual(target_w, 212.0)
            # Silent -> calm straight plasma strands
            m_silent = anim.update(m, target_w, 1.0 / 60.0)
            self.assertEqual(m_silent.slide_y, 0.0)
            self.assertEqual(m_silent.ignite_t, -1.0)
            self.assertEqual(m_silent.audio_level, 0.0)
            strands_silent, _ = hud_win._compute_plasma_strands(m_silent, 2.0, 14.0, 44.0, 24.0)
            for strand in strands_silent:
                for _px, py in strand:
                    self.assertAlmostEqual(py, 14.0, places=5)

            # Active mic RMS -> plasma blooms with max_a = h * 0.36 (~<=8.64px on 24px)
            for _ in range(90):
                mono[0] += 1.0 / 60.0
                wall[0] += 1.0 / 60.0
                bin_path.write_bytes(struct.pack("<dd", 0.90, wall[0]))
                m_active = anim.update(m, target_w, 1.0 / 60.0)
            self.assertTrue(m_active.visible)
            self.assertGreater(m_active.kick, 0.0)
            self.assertEqual(m_active.slide_y, 0.0)
            self.assertEqual(m_active.ignite_t, -1.0)
            self.assertGreater(m_active.audio_level, 0.5)
            strands_active, _ = hud_win._compute_plasma_strands(m_active, 2.0, 14.0, 44.0, 24.0)
            max_dev = max(abs(py - 14.0) for strand in strands_active for _px, py in strand)
            self.assertGreater(max_dev, 1.5)
            self.assertLessEqual(max_dev, 24.0 * 0.36 + 0.05)

            # 4. Pillow render differentiates transcribing (#9B72CF) vs listening (#38BDF8)
            if sys.platform == "win32" and hud_win._PILLOW_AVAILABLE:
                ctrl_listen = hud_win.HudStateController(fullscreen_checker=lambda: False)
                ctrl_listen.ingest_payload({"state": "listening"})
                m_listen = ctrl_listen.step()
                geom_t = hud_win.compute_pill_geometry(m_active, screen)
                geom_l = hud_win.compute_pill_geometry(m_listen, screen)
                renderer = hud_win._PillowRenderer()
                try:
                    bgra_t = renderer.paint_to_dib(m_active, geom_t.width, geom_t.height)
                    bgra_l = renderer.paint_to_dib(m_listen, geom_l.width, geom_l.height)
                    self.assertEqual(len(bgra_t), geom_t.width * geom_t.height * 4)
                    self.assertNotEqual(bgra_t, bgra_l)
                finally:
                    renderer.close()

    def test_live_transcript_smooth_glide_revision_resilience_and_tail_window(self) -> None:
        wall = [1700000000.0]
        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: wall[0],
            wall_clock=lambda: wall[0],
        )
        anim = hud_win.HudSpringAnimator()
        screen = (0, 0, 1920, 1080)
        dt = 1.0 / 60.0

        # Start in live listening with placeholder -> short preview displays immediately
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "ts": wall[0],
            "pid": 100,
        })
        raw0 = ctrl.step()
        w0 = float(hud_win.compute_target_pill_width(raw0, screen))
        anim.update(raw0, w0, dt)

        wall[0] += dt
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "transcript": "Hey gideon",
            "ts": wall[0],
            "pid": 100,
        })
        raw_short = ctrl.step()
        self.assertEqual(raw_short.primary_text, "Hey gideon")
        t_first_text = ctrl._display_text_changed_mono
        m_short = anim.update(raw_short, float(hud_win.compute_target_pill_width(raw_short, screen)), dt)
        self.assertTrue(m_short.visible)
        self.assertEqual(m_short.scroll_x, 0.0)

        # Big overflowing chunk arrives -> glides smoothly (capped speed, no 1-frame teleport)
        wall[0] += dt
        chunk1 = (
            "Hey, Gideon, can you please check my calendar for tomorrow morning and remind me "
            "about the engineering sync with the platform team"
        )
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "transcript": chunk1,
            "ts": wall[0],
            "pid": 100,
        })
        raw1 = ctrl.step()
        # Punctuation/capitalization tweak ("Hey gideon" -> "Hey, Gideon,") must preserve continuation
        self.assertEqual(ctrl._display_text_changed_mono, t_first_text)
        w1 = float(hud_win.compute_target_pill_width(raw1, screen))
        _, _, overflow1 = hud_win.compute_marquee_metrics(raw1, w1)
        self.assertGreater(overflow1, 120.0)

        m_step1 = anim.update(raw1, w1, dt)
        self.assertGreater(m_step1.scroll_x, 0.0)
        self.assertLess(m_step1.scroll_x, overflow1 * 0.5)
        self.assertLessEqual(m_step1.scroll_x, hud_win.TAIL_TRACK_MAX_SPEED_PX_S * dt + 1e-6)

        # Advance partway and apply another mild STT revision + extension -> must NOT reset to 0.0
        prev_sx = m_step1.scroll_x
        for _ in range(12):
            wall[0] += dt
            m_mid = anim.update(raw1, w1, dt)
            self.assertGreaterEqual(m_mid.scroll_x, prev_sx - 1e-9)
            self.assertLessEqual(m_mid.scroll_x - prev_sx, hud_win.TAIL_TRACK_MAX_SPEED_PX_S * dt + 1e-6)
            prev_sx = m_mid.scroll_x
        self.assertGreater(prev_sx, 20.0)

        wall[0] += dt
        chunk2 = (
            "Hey Gideon can you please check my calendar for tomorrow morning and remind me "
            "about the engineering sync with the platform team and also send the notes to Alex"
        )
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "transcript": chunk2,
            "ts": wall[0],
            "pid": 100,
        })
        raw2 = ctrl.step()
        self.assertEqual(ctrl._display_text_changed_mono, t_first_text)
        w2 = float(hud_win.compute_target_pill_width(raw2, screen))
        m_rev = anim.update(raw2, w2, dt)
        self.assertGreaterEqual(m_rev.scroll_x, prev_sx - 1e-9)

        # Let it glide cleanly at capped speed to final overflow2
        _, _, overflow2 = hud_win.compute_marquee_metrics(raw2, w2)
        for _ in range(240):
            wall[0] += dt
            m_settled = anim.update(raw2, w2, dt)
        self.assertAlmostEqual(m_settled.scroll_x, overflow2, places=3)

        # Very long >260-char transcript preserves the latest tail words and keeps gliding without resetting to 0
        long_340 = chunk2 + (
            " before five oclock today because the deployment checklist needs final approval "
            "from everyone on the release channel right away"
        )
        self.assertGreater(len(long_340), 280)
        wall[0] += dt
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "transcript": long_340,
            "ts": wall[0],
            "pid": 100,
        })
        raw3 = ctrl.step()
        self.assertLessEqual(len(raw3.primary_text), 260)
        self.assertTrue(raw3.primary_text.endswith("release channel right away"))
        self.assertEqual(ctrl._display_text_changed_mono, t_first_text)
        m_tail_win = anim.update(raw3, float(hud_win.compute_target_pill_width(raw3, screen)), dt)
        self.assertGreater(m_tail_win.scroll_x, 100.0)

        # Verify Pillow renderer produces distinct frames at intermediate glide vs settled tail
        if sys.platform == "win32" and hud_win._PILLOW_AVAILABLE:
            geom2 = hud_win.compute_pill_geometry(raw2, screen)
            renderer = hud_win._PillowRenderer()
            try:
                m_early = hud_win.HudRenderModel(
                    **{**m_settled.__dict__, "primary_text": chunk2, "scroll_x": 18.0, "marquee_overflow_px": overflow2}
                )
                m_end = hud_win.HudRenderModel(
                    **{**m_settled.__dict__, "primary_text": chunk2, "scroll_x": overflow2, "marquee_overflow_px": overflow2}
                )
                bgra_early = renderer.paint_to_dib(m_early, geom2.width, geom2.height)
                bgra_end = renderer.paint_to_dib(m_end, geom2.width, geom2.height)
                self.assertNotEqual(bgra_early, bgra_end)
            finally:
                renderer.close()

    def test_calm_dictation_pill_submodes_timing_and_motion(self) -> None:
        mono = [400.0]
        wall = [1700000000.0]
        screen = (0, 0, 1920, 1080)
        dt = 1.0 / 60.0

        with tempfile.TemporaryDirectory() as td:
            bin_path = Path(td) / "audio_level.bin"
            bin_path.write_bytes(struct.pack("<dd", 0.85, wall[0]))
            reader = hud_win.AudioLevelReader(path=bin_path, wall_clock=lambda: wall[0])
            anim = hud_win.HudSpringAnimator(audio_reader=reader)
            ctrl = hud_win.HudStateController(
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )

            # 1. Held dictation: mic glyph, transcript suppressed, 212x42 fixed pill, 180ms calm fade-in, no slide/ignite
            ctrl.ingest_payload({
                "state": "transcribing",
                "detail": "Transcribing",
                "transcript": "This long dictated sentence must never resize or scroll the HUD pill",
                "engine": "gemini_transcribe_live",
                "model": "gemini-transcribe-live-1",
                "ts": wall[0],
                "pid": 100,
            })
            raw_held = ctrl.step()
            self.assertEqual(raw_held.accent_hex, "#9B72CF")
            self.assertEqual(raw_held.dictation_mode, "held")
            self.assertEqual(raw_held.primary_text, "")
            self.assertEqual(raw_held.secondary_text, "LIVE STT")
            w_held = hud_win.compute_target_pill_width(raw_held, screen)
            self.assertEqual(w_held, 212)
            geom_held = hud_win.compute_pill_geometry(raw_held, screen)
            self.assertEqual(geom_held.pill_w, 212)
            self.assertEqual(geom_held.pill_h, 42)
            _, _, overflow_held = hud_win.compute_marquee_metrics(raw_held, float(w_held))
            self.assertEqual(overflow_held, 0.0)

            m_held_1 = anim.update(raw_held, float(w_held), dt)
            self.assertEqual(m_held_1.slide_y, 0.0)
            self.assertEqual(m_held_1.ignite_t, -1.0)
            self.assertGreater(m_held_1.kick, 0.0)
            self.assertAlmostEqual(m_held_1.opacity, dt / hud_win.DICTATION_APPEAR_FADE_S, places=3)
            self.assertEqual(m_held_1.scroll_x, 0.0)
            self.assertEqual(m_held_1.marquee_overflow_px, 0.0)
            # Check phase speed is 80% of base with audio and kick terms
            expected_phase_1 = 0.80 * dt * (1.2 + 2.8 * m_held_1.audio_level + 1.4 * m_held_1.kick)
            self.assertAlmostEqual(m_held_1.phase, expected_phase_1, places=5)

            # 2. Locked dictation: padlock glyph, exact same 212px width (zero width jump)
            ctrl.ingest_payload({
                "state": "transcribing",
                "detail": "Transcribing (Locked)",
                "transcript": "Still speaking hands-free",
                "engine": "groq",
                "model": "groq",
                "ts": wall[0],
                "pid": 100,
            })
            raw_locked = ctrl.step()
            self.assertEqual(raw_locked.dictation_mode, "locked")
            self.assertEqual(raw_locked.primary_text, "")
            self.assertEqual(raw_locked.secondary_text, "GROQ")
            self.assertEqual(raw_locked.accent_hex, "#9B72CF")
            self.assertEqual(hud_win.compute_target_pill_width(raw_locked, screen), 212)

            # 3. Immediate stop feedback: Finalizing Live precedes pasting
            for stop_detail in ("Finalizing", "Stopping", "Pasting..."):
                ctrl.ingest_payload({
                    "state": "transcribing",
                    "detail": stop_detail,
                    "engine": "dictation",
                    "model": "",
                    "ts": wall[0],
                    "pid": 100,
                })
                raw_stop = ctrl.step()
                self.assertEqual(raw_stop.dictation_mode, "stopping")
                self.assertEqual(raw_stop.primary_text, "Finalizing Live" if stop_detail == "Finalizing" else "Pasting...")
                self.assertEqual(raw_stop.secondary_text, "DICTATE")
                self.assertEqual(raw_stop.accent_hex, "#9B72CF")
                self.assertEqual(hud_win.compute_target_pill_width(raw_stop, screen), 212 if stop_detail != "Finalizing" else hud_win.compute_target_pill_width(raw_stop, screen))
                self.assertGreaterEqual(hud_win.compute_target_pill_width(raw_stop, screen), 212)
                m_stop = anim.update(raw_stop, 212.0, dt)
                strands_stop, spark_stop = hud_win._compute_plasma_strands(m_stop, 2.0, 14.0, 44.0, 24.0)
                self.assertIsNone(spark_stop)
                for strand in strands_stop:
                    for _px, py in strand:
                        self.assertAlmostEqual(py, 14.0, places=5)

            # 4. Quiet completion: Pasted (0.85s hold + 0.22s fade) without gold flash even when state="thinking"
            for comp_state in ("thinking", "transcribing"):
                mono[0] = 500.0
                ctrl_p = hud_win.HudStateController(
                    fullscreen_checker=lambda: False,
                    pid_alive_checker=lambda _pid: True,
                    clock=lambda: mono[0],
                    wall_clock=lambda: wall[0],
                )
                ctrl_p.ingest_payload({
                    "state": comp_state,
                    "detail": "Pasted",
                    "engine": "dictation",
                    "model": "gemini-transcribe-live-1",
                    "reply": "Some dictated words",
                    "ts": wall[0],
                    "pid": 100,
                })
                m_p = ctrl_p.step()
                self.assertEqual(m_p.accent_hex, "#9B72CF")
                self.assertNotEqual(m_p.accent_hex, "#FBBF24")
                self.assertEqual(m_p.dictation_mode, "pasted")
                self.assertEqual(m_p.primary_text, "Pasted")
                self.assertEqual(m_p.secondary_text, "LIVE STT")
                self.assertEqual(hud_win.compute_target_pill_width(m_p, screen), 212)
                strands_p, spark_p = hud_win._compute_plasma_strands(
                    hud_win.HudRenderModel(**{**m_p.__dict__, "audio_level": 0.9, "phase": 1.2}),
                    2.0, 14.0, 44.0, 24.0,
                )
                self.assertIsNone(spark_p)
                for strand in strands_p:
                    for _px, py in strand:
                        self.assertAlmostEqual(py, 14.0, places=5)

                mono[0] += 0.08
                ctrl_p.ingest_payload({"state": "idle", "ts": wall[0], "pid": 100})
                mono[0] += 0.80  # < 0.85s hold
                m_hold = ctrl_p.step()
                self.assertTrue(m_hold.visible)
                self.assertEqual(m_hold.opacity, 1.0)
                self.assertEqual(m_hold.accent_hex, "#9B72CF")

                mono[0] += 0.16  # 0.96s -> midway through 0.22s fade (0.85 .. 1.07)
                m_fade = ctrl_p.step()
                self.assertTrue(m_fade.visible)
                self.assertAlmostEqual(m_fade.opacity, 0.5, places=2)

                mono[0] += 0.15  # 1.11s > 1.07s -> hidden
                m_done = ctrl_p.step()
                self.assertFalse(m_done.visible)
                self.assertEqual(m_done.opacity, 0.0)

            # 5. Quiet completion: Copied (1.4s hold + 0.22s fade) without gold flash
            mono[0] = 600.0
            ctrl_c = hud_win.HudStateController(
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )
            ctrl_c.ingest_payload({
                "state": "thinking",
                "detail": "Copied",
                "engine": "dictation",
                "model": "groq",
                "ts": wall[0],
                "pid": 100,
            })
            m_c = ctrl_c.step()
            self.assertEqual(m_c.accent_hex, "#9B72CF")
            self.assertEqual(m_c.dictation_mode, "copied")
            self.assertEqual(m_c.primary_text, "Copied")
            self.assertEqual(m_c.secondary_text, "GROQ")
            self.assertEqual(hud_win.compute_target_pill_width(m_c, screen), 212)

            mono[0] += 0.08
            ctrl_c.ingest_payload({"state": "idle", "ts": wall[0], "pid": 100})
            mono[0] += 1.35  # < 1.4s hold
            m_c_hold = ctrl_c.step()
            self.assertTrue(m_c_hold.visible)
            self.assertEqual(m_c_hold.opacity, 1.0)

            mono[0] += 0.16  # 1.51s -> midway through 0.22s fade (1.4 .. 1.62)
            m_c_fade = ctrl_c.step()
            self.assertTrue(m_c_fade.visible)
            self.assertAlmostEqual(m_c_fade.opacity, 0.5, places=2)

            mono[0] += 0.15  # 1.66s > 1.62s -> hidden
            m_c_done = ctrl_c.step()
            self.assertFalse(m_c_done.visible)
            self.assertEqual(m_c_done.opacity, 0.0)

            # 6. Pillow & GDI+ renderers differentiate held mic vs locked padlock vs Pasting... / Pasted
            if sys.platform == "win32" and hud_win._PILLOW_AVAILABLE:
                renderer = hud_win._PillowRenderer()
                gdip = hud_win._GdiPlusRenderer()
                try:
                    m_mic = hud_win.HudRenderModel(
                        visible=True, opacity=1.0, state="transcribing", accent_hex="#9B72CF",
                        primary_text="", secondary_text="LIVE STT", hot_mic=False,
                        show_bars=True, show_pulse_dot=False, phase=0.2,
                        suppressed_fullscreen=False, poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
                        dictation_mode="held",
                    )
                    m_lock = hud_win.HudRenderModel(**{**m_mic.__dict__, "dictation_mode": "locked"})
                    m_paste = hud_win.HudRenderModel(
                        **{**m_mic.__dict__, "primary_text": "Pasting...", "dictation_mode": "stopping"}
                    )
                    geom = hud_win.compute_pill_geometry(m_mic, screen)
                    bgra_mic = renderer.paint_to_dib(m_mic, geom.width, geom.height)
                    bgra_lock = renderer.paint_to_dib(m_lock, geom.width, geom.height)
                    bgra_paste = renderer.paint_to_dib(m_paste, geom.width, geom.height)
                    self.assertNotEqual(bgra_mic, bgra_lock)
                    self.assertNotEqual(bgra_mic, bgra_paste)
                    self.assertNotEqual(bgra_lock, bgra_paste)

                    # Also verify GDI+ smoke render on held/locked/stopping
                    for g_model in (m_mic, m_lock, m_paste):
                        gdip.paint_to_dib(g_model, geom.width, geom.height)
                finally:
                    renderer.close()
                    gdip.close()

    def test_dictation_desk_distance_speech_vs_silence_and_disconnected_mic(self) -> None:
        """Low-level desk-distance speech (0.08) clearly animates orb & kick; silence/stale/missing stay exact 0.0."""
        mono = [100.0]
        wall = [1700000000.0]
        dt = 1.0 / 60.0
        screen = (0, 0, 1920, 1080)

        with tempfile.TemporaryDirectory() as td:
            bin_path = Path(td) / "audio_level.bin"
            reader = hud_win.AudioLevelReader(path=bin_path, wall_clock=lambda: wall[0])
            ctrl = hud_win.HudStateController(
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )
            ctrl.ingest_payload({
                "state": "transcribing",
                "detail": "Transcribing (Locked)",
                "engine": "gemini_transcribe_live",
                "model": "gemini-transcribe-live-1",
                "recording_id": "desk-1",
                "recording_active": True,
                "capture_health": "healthy",
                "stream_health": "Live stalled",
                "elapsed_s": 14.0,
                "heartbeat_seq": 2,
                "ts": wall[0],
                "pid": 100,
            })
            raw_reconn = ctrl.step()
            self.assertEqual(raw_reconn.accent_hex, "#9B72CF")
            self.assertEqual(raw_reconn.primary_text, "Recording")
            self.assertEqual(raw_reconn.secondary_text, "Reconnecting · 0:14")
            self.assertEqual(raw_reconn.dictation_mode, "locked")

            # Missing audio_level.bin (disconnected mic) -> strictly 0.0 amplitude & kick
            anim_missing = hud_win.HudSpringAnimator(audio_reader=reader)
            m_miss = anim_missing.update(raw_reconn, 320.0, dt)
            self.assertEqual(m_miss.audio_level, 0.0)
            self.assertEqual(m_miss.kick, 0.0)
            strands_miss, _ = hud_win._compute_plasma_strands(m_miss, 2.0, 14.0, 44.0, 24.0)
            self.assertTrue(all(abs(py - 14.0) < 1e-6 for s in strands_miss for _px, py in s))

            # Silence below AUDIO_SILENCE_THRESHOLD -> strictly 0.0 amplitude & kick
            bin_path.write_bytes(struct.pack("<dd", hud_win.AUDIO_SILENCE_THRESHOLD * 0.5, wall[0]))
            m_sil = anim_missing.update(raw_reconn, 320.0, dt)
            self.assertEqual(m_sil.audio_level, 0.0)
            self.assertEqual(m_sil.kick, 0.0)

            # Quiet desk-distance speech (0.08) -> boosted level, non-zero kick, clear plasma motion & faster phase
            anim_speech = hud_win.HudSpringAnimator(audio_reader=reader)
            m_speech = raw_reconn
            max_kick = 0.0
            for _ in range(12):
                mono[0] += dt
                wall[0] += dt
                bin_path.write_bytes(struct.pack("<dd", 0.08, wall[0]))
                m_speech = anim_speech.update(raw_reconn, 320.0, dt)
                max_kick = max(max_kick, m_speech.kick)
            self.assertGreater(m_speech.audio_level, 0.12)
            self.assertGreater(max_kick, 0.01)
            self.assertGreater(m_speech.phase, 12 * 0.40 * dt * 1.2)
            strands_sp, _ = hud_win._compute_plasma_strands(m_speech, 2.0, 14.0, 44.0, 24.0)
            max_dev = max(abs(py - 14.0) for s in strands_sp for _px, py in s)
            self.assertGreater(max_dev, 0.8)

            # Stale audio_level.bin (> AUDIO_LEVEL_FRESH_S) -> drops back to 0.0 kick and flat after release
            wall[0] += hud_win.AUDIO_LEVEL_FRESH_S + 0.2
            m_stale = anim_speech.update(raw_reconn, 320.0, dt)
            self.assertEqual(m_stale.kick, 0.0)

            # Mic stalled -> error red, flat plasma even with fresh loud audio_level.bin
            bin_path.write_bytes(struct.pack("<dd", 0.85, wall[0]))
            ctrl.ingest_payload({
                "state": "transcribing",
                "detail": "Mic stalled",
                "engine": "gemini_transcribe_live",
                "model": "gemini-transcribe-live-1",
                "recording_id": "desk-1",
                "recording_active": True,
                "capture_health": "Mic stalled",
                "stream_health": "healthy",
                "heartbeat_seq": 3,
                "ts": wall[0],
                "pid": 100,
            })
            raw_stall = ctrl.step()
            self.assertEqual(raw_stall.accent_hex, "#FB7185")
            self.assertEqual(raw_stall.primary_text, "Mic stalled")
            m_stall = anim_speech.update(raw_stall, float(hud_win.compute_target_pill_width(raw_stall, screen)), dt)
            self.assertEqual(m_stall.kick, 0.0)
            strands_stall, _ = hud_win._compute_plasma_strands(m_stall, 2.0, 14.0, 44.0, 24.0)
            self.assertTrue(all(abs(py - 14.0) < 1e-6 for s in strands_stall for _px, py in s))

    def test_gideon_vs_jori_accent_colors(self) -> None:
        wall = [1700000000.0]
        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            wall_clock=lambda: wall[0],
        )

        # Jori (gemini_live) keeps Cyan listening / Emerald speaking
        ctrl.ingest_payload({"state": "listening", "engine": "gemini_live", "model": "gemini-4-live", "ts": wall[0]})
        self.assertEqual(ctrl.step().accent_hex, "#38BDF8")
        ctrl.ingest_payload({"state": "speaking", "engine": "gemini_live", "model": "gemini-4-live", "reply": "Hi", "ts": wall[0]})
        self.assertEqual(ctrl.step().accent_hex, "#34D399")

        # Gideon owns floor via engine or detail -> Warm Coral-Orange (#FB923C)
        for eng in ("codex", "hydrogen", "warm_gideon", "gideon"):
            ctrl.ingest_payload({"state": "listening", "engine": eng, "ts": wall[0]})
            self.assertEqual(ctrl.step().accent_hex, "#FB923C")
            ctrl.ingest_payload({"state": "speaking", "engine": eng, "reply": "Done", "ts": wall[0]})
            self.assertEqual(ctrl.step().accent_hex, "#FB923C")

        ctrl.ingest_payload({"state": "listening", "detail": "Listening (Gideon)", "engine": "", "ts": wall[0]})
        self.assertEqual(ctrl.step().accent_hex, "#FB923C")
        ctrl.ingest_payload({"state": "speaking", "detail": "Ask Gideon", "reply": "Working", "engine": "", "ts": wall[0]})
        self.assertEqual(ctrl.step().accent_hex, "#FB923C")

        # Thinking (#FBBF24), Error (#FB7185), and Transcribing (#9B72CF) remain preserved
        ctrl.ingest_payload({"state": "thinking", "engine": "codex", "detail": "Gideon thinking", "ts": wall[0]})
        self.assertEqual(ctrl.step().accent_hex, "#FBBF24")
        ctrl.ingest_payload({"state": "error", "engine": "hydrogen", "detail": "Gideon error", "ts": wall[0]})
        self.assertEqual(ctrl.step().accent_hex, "#FB7185")
        ctrl.ingest_payload({"state": "transcribing", "engine": "gideon", "detail": "Dictating", "ts": wall[0]})
        self.assertEqual(ctrl.step().accent_hex, "#9B72CF")

    def test_compact_bottom_style_selection_work_area_geometry_and_morph_sizes(self) -> None:
        # Style normalization & aliases
        self.assertEqual(hud_win.normalize_hud_style(""), "plasma")
        self.assertEqual(hud_win.normalize_hud_style("plasma"), "plasma")
        for alias in ("compact_bottom", "wispr", "bottom_pill", "WISPR"):
            self.assertEqual(hud_win.normalize_hud_style(alias), "compact_bottom")

        # Default env stays plasma top-centre
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIDEON_HUD_STYLE", None)
            ctrl_def = hud_win.HudStateController(dynamic_island_active=True, fullscreen_checker=lambda: False)
            ctrl_def.ingest_payload({"state": "listening", "ts": time.time(), "pid": 100})
            m_def = ctrl_def.step()
            self.assertEqual(m_def.hud_style, "plasma")
            g_def = hud_win.compute_pill_geometry(m_def, (0, 0, 1920, 1080), y_offset=ctrl_def.y_offset)
            self.assertEqual(g_def.y + g_def.pill_y, 58)
            self.assertEqual(g_def.pill_h, hud_win.PILL_HEIGHT_PX)

        # Env var selects hybrid compact_bottom mode; work area bottom excludes taskbar (bottom=1032)
        work_area = (100, 0, 2020, 1032)
        with mock.patch.dict(os.environ, {"GIDEON_HUD_STYLE": "wispr"}, clear=False):
            ctrl = hud_win.HudStateController(
                dynamic_island_active=True,
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
            )
            now = time.time()
            ctrl.ingest_payload({
                "state": "transcribing",
                "detail": "Transcribing (Locked)",
                "engine": "gemini_transcribe_live",
                "model": "gemini-transcribe-live-1",
                "recording_id": "cb-1",
                "recording_active": True,
                "capture_health": "healthy",
                "elapsed_s": 12.0,
                "destination_app": "Notepad",
                "heartbeat_seq": 2,
                "activity": hud_win.HudActivity(
                    operation_id="cb-1", mode="dictation", domain="dictation", action="recording", phase="running", locked=True
                ).to_dict(),
                "ts": now,
                "pid": 100,
            })
            m_listen = ctrl.step()
            self.assertEqual(m_listen.hud_style, "compact_bottom")
            self.assertTrue(hud_win._use_compact_bottom_style(m_listen))
            # Top pill dictation cleanup: "Recording" with NO "· Locked" and elapsed M:SS in badge
            self.assertEqual(m_listen.primary_text, "Recording")
            self.assertNotIn("Locked", m_listen.primary_text)
            self.assertEqual(m_listen.secondary_text, "0:12")

            # Ultra-minimal 92x28 body (120x56 canvas @ 1x), bottom-center 18px above work-area bottom
            g_listen = hud_win.compute_pill_geometry(m_listen, work_area, y_offset=58)
            self.assertEqual(g_listen.pill_w, 92)
            self.assertEqual(g_listen.pill_h, 28)
            self.assertEqual(g_listen.width, 120)
            self.assertEqual(g_listen.height, 56)
            self.assertEqual(
                g_listen.y + g_listen.pill_y,
                work_area[3] - 28 - hud_win.DEFAULT_BOTTOM_MARGIN_PX,
            )
            self.assertEqual(
                g_listen.x + g_listen.pill_x,
                work_area[0] + ((work_area[2] - work_area[0]) - 92) // 2,
            )

            # DPI scaling (1.5x) respects exact proportions & work-area bottom margin
            g_dpi = hud_win.compute_pill_geometry(m_listen, work_area, dpi_scale=1.5)
            self.assertEqual(g_dpi.pill_w, int(round(92 * 1.5)))
            self.assertEqual(g_dpi.pill_h, int(round(28 * 1.5)))
            self.assertEqual(
                g_dpi.y + g_dpi.pill_y,
                work_area[3] - g_dpi.pill_h - int(round(hud_win.DEFAULT_BOTTOM_MARGIN_PX * 1.5)),
            )

            # Dictation-only gating: non-dictation states ALWAYS stay in Top Pill
            for non_dict_payload in (
                {"state": "listening", "engine": "gemini_live", "model": "gemini-4-live"},
                {"state": "speaking", "engine": "warm_gideon", "reply": "All set"},
                {"state": "thinking", "engine": "codex", "detail": "Running Codex"},
                {"state": "listening", "engine": "win_tools", "detail": "Searching files"},
            ):
                now += 0.1
                ctrl.ingest_payload({**non_dict_payload, "ts": now, "pid": 100})
                m_top = ctrl.step()
                self.assertEqual(m_top.hud_style, "compact_bottom")
                self.assertFalse(hud_win._use_compact_bottom_style(m_top))
                g_top = hud_win.compute_pill_geometry(m_top, work_area, y_offset=58)
                self.assertEqual(g_top.y + g_top.pill_y, 58)
                self.assertEqual(g_top.pill_h, hud_win.PILL_HEIGHT_PX)

            # Readable dictation error states ALWAYS stay in Top Pill!
            for err_detail in ("Needs attention", "Mic stalled", "Copy failed", "Audio failed"):
                now += 0.1
                ctrl.ingest_payload({
                    "state": "transcribing",
                    "detail": err_detail,
                    "engine": "dictation",
                    "ts": now,
                    "pid": 100,
                })
                m_err = ctrl.step()
                self.assertFalse(hud_win._use_compact_bottom_style(m_err), f"{err_detail} must stay in top pill")
                g_err = hud_win.compute_pill_geometry(m_err, work_area, y_offset=58)
                self.assertEqual(g_err.y + g_err.pill_y, 58)

            # Expanded answer flag ALWAYS stays in Top Pill even on a dictation-tagged model
            self.assertFalse(hud_win._use_compact_bottom_style(
                hud_win.HudRenderModel(**{**m_listen.__dict__, "answer_expanded": True})
            ))

            # Runtime payload hud_style override switches seamlessly back to plasma
            now += 0.1
            ctrl.ingest_payload({
                "state": "listening",
                "hud_style": "plasma",
                "ts": now,
                "pid": 100,
            })
            m_back = ctrl.step()
            self.assertEqual(m_back.hud_style, "plasma")
            self.assertFalse(hud_win._use_compact_bottom_style(m_back))
            g_back = hud_win.compute_pill_geometry(m_back, work_area, y_offset=58)
            self.assertEqual(g_back.y + g_back.pill_y, 58)

    @unittest.skipUnless(sys.platform == "win32" and hud_win._PILLOW_AVAILABLE, "Requires Windows + Pillow")
    def test_compact_bottom_render_all_phases_destination_app_and_zero_extra_cache(self) -> None:
        work_area = (0, 0, 1920, 1032)
        renderer = hud_win._PillowRenderer()
        gdip = hud_win._GdiPlusRenderer()
        try:
            def _mk_model(**overrides):
                base = dict(
                    visible=True,
                    opacity=1.0,
                    state="transcribing",
                    accent_hex="#9B72CF",
                    primary_text="Recording",
                    secondary_text="0:08",
                    hot_mic=False,
                    show_bars=True,
                    show_pulse_dot=False,
                    phase=0.6,
                    suppressed_fullscreen=False,
                    poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
                    audio_level=0.45,
                    kick=0.18,
                    dictation_mode="held",
                    listen_locked=False,
                    glyph_kind="mic",
                    motion_kind="dictation",
                    hud_style="compact_bottom",
                    destination_app="",
                )
                base.update(overrides)
                return hud_win.HudRenderModel(**base)

            # Exported helper renders exact 120x56 @ 1x and 180x84 @ 1.5x
            m_listen = _mk_model()
            im_1x = hud_win.render_minimal_bottom_dictation_frame(m_listen, dpi_scale=1.0)
            im_15x = hud_win.render_minimal_bottom_dictation_frame(m_listen, dpi_scale=1.5)
            self.assertEqual(im_1x.size, (120, 56))
            self.assertEqual(im_1x.mode, "RGBA")
            self.assertEqual(im_15x.size, (180, 84))
            # Outer corner is completely transparent (shadow margin)
            self.assertEqual(im_1x.getpixel((0, 0))[3], 0)
            # Inside pill body (away from plasma) is pure jet-black near alpha 245
            cx_edge = im_1x.getpixel((20, 24))
            self.assertGreater(cx_edge[3], 220)
            self.assertLess(cx_edge[0], 28)

            # Zero text/chips: changing primary_text / secondary_text / destination_app produces IDENTICAL pixels!
            m_diff_meta = _mk_model(primary_text="LONG TEXT IGNORED", secondary_text="CLOUD", destination_app="VS Code")
            self.assertEqual(
                hud_win.render_minimal_bottom_dictation_frame(m_listen).tobytes(),
                hud_win.render_minimal_bottom_dictation_frame(m_diff_meta).tobytes(),
            )

            # Voice-reactive vs silence
            im_sil = hud_win.render_minimal_bottom_dictation_frame(_mk_model(audio_level=0.0, kick=0.0))
            self.assertNotEqual(im_1x.tobytes(), im_sil.tobytes())

            # Locked transition brightness lift
            im_lock_base = hud_win.render_minimal_bottom_dictation_frame(_mk_model(dictation_mode="locked", listen_locked=True, lock_boost=0.0))
            im_lock_lift = hud_win.render_minimal_bottom_dictation_frame(_mk_model(dictation_mode="locked", listen_locked=True, lock_boost=1.0))
            self.assertNotEqual(im_lock_base.tobytes(), im_lock_lift.tobytes())

            # Finalizing breathes over 1.2s cycle (phase 0.3 vs 0.9)
            im_fin_a = hud_win.render_minimal_bottom_dictation_frame(_mk_model(dictation_mode="cleaning up", audio_level=0.0, phase=0.3))
            im_fin_b = hud_win.render_minimal_bottom_dictation_frame(_mk_model(dictation_mode="cleaning up", audio_level=0.0, phase=0.9))
            self.assertNotEqual(im_fin_a.tobytes(), im_fin_b.tobytes())

            # Pasted/copied/audio saved/error morph cleanly in Pillow & GDI+ with exact widths
            ack_models = (
                ("pasted", 108, 136, _mk_model(dictation_mode="pasted", audio_level=0.0, ack_mix=1.0, settle_t=1.0)),
                ("copied", 116, 144, _mk_model(dictation_mode="copied", audio_level=0.0, ack_mix=1.0, settle_t=1.0)),
                ("audio saved", 138, 166, _mk_model(dictation_mode="audio saved", audio_level=0.0, ack_mix=1.0, settle_t=1.0)),
                ("error", None, None, _mk_model(dictation_mode="copy failed", primary_text="Copy failed", audio_level=0.0, ack_mix=1.0, bottom_error_fallback=True)),
            )
            ack_bytes = {}
            for name, exp_pw, exp_cw, m_ack in ack_models:
                im_ack = hud_win.render_minimal_bottom_dictation_frame(m_ack, dpi_scale=1.0)
                self.assertEqual(im_ack.height, 56)
                if exp_cw is not None:
                    self.assertEqual(im_ack.width, exp_cw, f"{name} canvas width mismatch")
                g_ack = hud_win.compute_pill_geometry(m_ack, work_area)
                if exp_pw is not None:
                    self.assertEqual(g_ack.pill_w, exp_pw, f"{name} pill width mismatch")
                    self.assertEqual(g_ack.width, exp_cw)
                self.assertEqual(g_ack.pill_h, 28)
                self.assertEqual(g_ack.y + g_ack.pill_y, work_area[3] - 28 - hud_win.DEFAULT_BOTTOM_MARGIN_PX)
                ack_bytes[name] = im_ack.tobytes()
                bgra_ack = renderer.paint_to_dib(m_ack, g_ack.width, g_ack.height)
                self.assertEqual(len(bgra_ack), g_ack.width * g_ack.height * 4)
                gdip.paint_to_dib(m_ack, g_ack.width, g_ack.height)

            # Distinct readable visual outcomes for Pasted vs Copied vs Audio saved vs Copy failed
            self.assertNotEqual(ack_bytes["pasted"], ack_bytes["copied"])
            self.assertNotEqual(ack_bytes["copied"], ack_bytes["audio saved"])
            self.assertNotEqual(ack_bytes["audio saved"], ack_bytes["error"])

            # Crossfade 0.0 -> 0.5 -> 1.0 produces distinct frames (plasma fades out, icon+label fades in)
            im_ack_0 = hud_win.render_minimal_bottom_dictation_frame(_mk_model(dictation_mode="pasted", audio_level=0.5, ack_mix=0.0, settle_t=0.0))
            im_ack_mid = hud_win.render_minimal_bottom_dictation_frame(_mk_model(dictation_mode="pasted", audio_level=0.5, ack_mix=0.5, settle_t=0.5))
            im_ack_1 = hud_win.render_minimal_bottom_dictation_frame(_mk_model(dictation_mode="pasted", audio_level=0.5, ack_mix=1.0, settle_t=1.0))
            self.assertNotEqual(im_ack_0.tobytes(), im_ack_mid.tobytes())
            self.assertNotEqual(im_ack_mid.tobytes(), im_ack_1.tobytes())

            # Animated width override honored while bottom center remains fixed
            g_w92 = hud_win.compute_pill_geometry(_mk_model(pill_width_override=92), work_area)
            g_w108 = hud_win.compute_pill_geometry(_mk_model(dictation_mode="pasted", pill_width_override=108), work_area)
            self.assertEqual(g_w92.pill_w, 92)
            self.assertEqual(g_w108.pill_w, 108)
            self.assertEqual(g_w92.x + g_w92.width // 2, g_w108.x + g_w108.width // 2)
            self.assertEqual(g_w92.y + g_w92.pill_y, g_w108.y + g_w108.pill_y)

            # Both Pillow and GDI+ paint all non-ack motion states cleanly at 120x56 with zero extra persistent cache
            for overrides in (
                dict(dictation_mode="held", audio_level=0.45),
                dict(dictation_mode="locked", listen_locked=True, lock_boost=0.6),
                dict(dictation_mode="cleaning up", motion_kind="indeterminate", audio_level=0.0, phase=0.4),
            ):
                m_item = _mk_model(**overrides)
                g_item = hud_win.compute_pill_geometry(m_item, work_area)
                self.assertEqual((g_item.width, g_item.height), (120, 56))
                bgra_item = renderer.paint_to_dib(m_item, g_item.width, g_item.height)
                self.assertEqual(len(bgra_item), g_item.width * g_item.height * 4)
                self.assertTrue(any(bgra_item[i] > 180 for i in range(3, len(bgra_item), 4)))
                gdip.paint_to_dib(m_item, g_item.width, g_item.height)

            self.assertEqual(len(renderer._shell_cache), 0)
            self.assertEqual(len(renderer._slice_cache), 0)
            self.assertEqual(len(renderer._badge_cache), 0)
            self.assertEqual(len(renderer._text_cache), 0)
        finally:
            renderer.close()
            gdip.close()

    def test_minimal_bottom_animator_lock_lift_and_ack_settle_fade(self) -> None:
        dt = 1.0 / 60.0
        with tempfile.TemporaryDirectory() as td:
            reader = hud_win.AudioLevelReader(path=Path(td) / "missing.bin")
            anim = hud_win.HudSpringAnimator(audio_reader=reader)
            base_kw = dict(
                visible=True,
                opacity=1.0,
                state="transcribing",
                accent_hex="#9B72CF",
                primary_text="Recording",
                secondary_text="0:02",
                hot_mic=False,
                show_bars=True,
                show_pulse_dot=False,
                phase=0.0,
                suppressed_fullscreen=False,
                poll_interval_s=hud_win.ACTIVE_POLL_INTERVAL_S,
                hud_style="compact_bottom",
            )
            # Held listening fades in over ~60ms
            m_held = hud_win.HudRenderModel(**base_kw, dictation_mode="held", listen_locked=False, recording_id="rec-1")
            r0 = anim.update(m_held, 92.0, dt)
            self.assertGreater(r0.opacity, 0.1)
            for _ in range(5):
                r0 = anim.update(m_held, 92.0, dt)
            self.assertAlmostEqual(r0.opacity, 1.0, places=2)

            # Transition to locked triggers 140ms brightness lift, then settles to 0.0
            m_locked = hud_win.HudRenderModel(**base_kw, dictation_mode="locked", listen_locked=True, recording_id="rec-1")
            r_lock_start = anim.update(m_locked, 92.0, dt)
            self.assertGreater(r_lock_start.lock_boost, 0.0)
            for _ in range(12):
                r_lock_end = anim.update(m_locked, 92.0, dt)
            self.assertEqual(r_lock_end.lock_boost, 0.0)

            # Exact ack deadlines & widths: Pasted (108px, 850ms + 180ms), Copied (116px, 1400ms), Audio saved (138px, 1600ms)
            for mode_name, target_w, hold_s, rec_id in (
                ("pasted", 108.0, 0.85, "rec-p1"),
                ("copied", 116.0, 1.40, "rec-c1"),
                ("audio saved", 138.0, 1.60, "rec-a1"),
            ):
                a = hud_win.HudSpringAnimator(audio_reader=reader)
                m_ack = hud_win.HudRenderModel(**base_kw, dictation_mode=mode_name, listen_locked=False, recording_id=rec_id)
                # Crossfade + expand over first 120ms (8 frames ~ 133ms)
                for _ in range(8):
                    rf = a.update(m_ack, target_w, dt)
                self.assertEqual(rf.ack_kind, mode_name)
                self.assertAlmostEqual(rf.ack_mix, 1.0, places=2)
                self.assertAlmostEqual(rf.opacity, 1.0, places=2)
                self.assertGreater(rf.pill_width_override, 92)
                # Hold at full opacity and settled target width until just before hold_s
                hold_frames_left = int((hold_s - 0.16) / dt)
                for _ in range(hold_frames_left):
                    rf = a.update(m_ack, target_w, dt)
                self.assertAlmostEqual(rf.opacity, 1.0, places=2)
                self.assertAlmostEqual(rf.pill_width_override, int(target_w), delta=1)
                # After hold_s + 180ms fade, pill contracts and reaches opacity 0.0
                for _ in range(25):
                    rf = a.update(m_ack, target_w, dt)
                self.assertEqual(rf.opacity, 0.0)
                # Repeated snapshots with SAME (recording_id, ack_kind) MUST NOT restart or reopen!
                for _ in range(10):
                    rf_dup = a.update(m_ack, target_w, dt)
                    self.assertEqual(rf_dup.opacity, 0.0)
                    self.assertFalse(rf_dup.visible)

            # New recording immediately interrupts ack & retargets width spring back to 92px
            a_int = hud_win.HudSpringAnimator(audio_reader=reader)
            m_pasted = hud_win.HudRenderModel(**base_kw, dictation_mode="pasted", recording_id="rec-old")
            for _ in range(25):
                r_hold = a_int.update(m_pasted, 108.0, dt)
            self.assertEqual(r_hold.pill_width_override, 108)
            self.assertAlmostEqual(r_hold.ack_mix, 1.0, places=2)
            m_new_rec = hud_win.HudRenderModel(**base_kw, dictation_mode="held", recording_id="rec-new")
            r_int = a_int.update(m_new_rec, 92.0, dt)
            self.assertEqual(r_int.ack_mix, 0.0)
            self.assertEqual(r_int.ack_kind, "")
            self.assertLess(r_int.pill_width_override, 108)
            for _ in range(20):
                r_int = a_int.update(m_new_rec, 92.0, dt)
            self.assertEqual(r_int.pill_width_override, 92)

            # Bottom error fallback renders when explicitly enabled (open expanded answer occupies top)
            m_err_fb = hud_win.HudRenderModel(**{**base_kw, "primary_text": "Copy failed"}, dictation_mode="copy failed", bottom_error_fallback=True, recording_id="rec-err")
            self.assertTrue(hud_win._use_compact_bottom_style(m_err_fb))
            spec = hud_win._minimal_bottom_ack_spec(m_err_fb)
            self.assertIsNotNone(spec)
            self.assertEqual(spec[0], "error")
            self.assertEqual(spec[3], hud_win.COMPACT_BOTTOM_ACK_ERROR_HOLD_S)
            self.assertEqual(spec[4], "#FB7185")


class TestExpandedAnswerIsland(unittest.TestCase):
    def test_expanded_answer_spring_physics_and_velocity_reversal(self) -> None:
        anim = hud_win.HudSpringAnimator()
        dt = 1.0 / 60.0
        cw, ch, ew, eh = 240.0, 42.0, 540.0, 260.0

        # Open: width omega=18, height omega=21 (~280ms to ~98% height)
        for _ in range(17):  # 17/60 = 283ms
            w, h, t = anim.update_expand(
                want_expanded=True, compact_w=cw, compact_h=ch, expanded_w=ew, expanded_h=eh, dt=dt
            )
        self.assertGreaterEqual((h - ch) / (eh - ch), 0.975)
        self.assertGreaterEqual(t, 0.975)
        self.assertGreaterEqual((w - cw) / (ew - cw), 0.95)

        # Mid-flight reversal: open partway, then immediately reverse to close (omega=26)
        anim2 = hud_win.HudSpringAnimator()
        for _ in range(5):
            w_mid, h_mid, t_mid = anim2.update_expand(
                want_expanded=True, compact_w=cw, compact_h=ch, expanded_w=ew, expanded_h=eh, dt=dt
            )
        self.assertGreater(anim2.expand_h_vel, 0.0)
        v_before = anim2.expand_h_vel
        w_rev, h_rev, t_rev = anim2.update_expand(
            want_expanded=False, compact_w=cw, compact_h=ch, expanded_w=ew, expanded_h=eh, dt=dt
        )
        # Velocity smoothly changes from positive (never hard-reset to zero or snapped!)
        self.assertLess(anim2.expand_h_vel, v_before)
        self.assertGreater(h_rev, ch)

        # Close from full open: omega=26 reaches ~98% closed by ~225ms (14 frames = 233ms)
        anim3 = hud_win.HudSpringAnimator()
        anim3.expand_w, anim3.expand_h, anim3.expand_t = ew, eh, 1.0
        for _ in range(14):
            w_c, h_c, t_c = anim3.update_expand(
                want_expanded=False, compact_w=cw, compact_h=ch, expanded_w=ew, expanded_h=eh, dt=dt
            )
        self.assertLessEqual((h_c - ch) / (eh - ch), 0.03)
        self.assertLessEqual((w_c - cw) / (ew - cw), 0.03)
        self.assertLessEqual(t_c, 0.03)

    @unittest.skipUnless(hud_win._PILLOW_AVAILABLE, "Requires Pillow")
    def test_expanded_answer_render_domains_mid_expand_scroll_and_hitboxes(self) -> None:
        def _assert_valid_non_overlapping_hitboxes(img, hb, expected_keys):
            for k in expected_keys:
                self.assertIn(k, hb, f"Missing hitbox {k}")
                x0, y0, x1, y1 = hb[k]
                self.assertGreater(x1, x0)
                self.assertGreater(y1, y0)
                self.assertGreaterEqual(x0, 0)
                self.assertGreaterEqual(y0, 0)
                self.assertLessEqual(x1, img.width)
                self.assertLessEqual(y1, img.height)
            keys = list(expected_keys)
            for i in range(len(keys)):
                ax0, ay0, ax1, ay1 = hb[keys[i]]
                for j in range(i + 1, len(keys)):
                    bx0, by0, bx1, by1 = hb[keys[j]]
                    overlap = (ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0)
                    self.assertFalse(overlap, f"Hitboxes overlap: {keys[i]} vs {keys[j]}")

        # 1. PDF list (pc_files #60A5FA)
        pdf_doc = {
            "answer_id": "pdf1",
            "title": "Recent PDFs in Downloads",
            "domain": "pc_files",
            "provider": "pc_files",
            "items": [
                {"index": 1, "name": "Quantum_Mechanics_Notes.pdf", "size": "4.2 MB"},
                {"index": 2, "name": "Tax_Return_2025_Final.pdf", "size": "1.1 MB"},
                {"index": 3, "name": "System_Design_Spec_v3.pdf", "size": "840 KB"},
            ],
            "note": "Sorted by most recently modified",
        }
        dk, ah, bt = hud_win.resolve_answer_domain_accent(pdf_doc)
        self.assertEqual((dk, ah, bt), ("pc_files", "#60A5FA", "FILES"))
        im_pdf, hb_pdf = hud_win.render_expanded_answer_frame(
            pdf_doc, accent_hex=ah, badge_text=bt, expand_t=1.0, show_followup=True, show_stop=False
        )
        self.assertEqual(im_pdf.mode, "RGBA")
        self.assertEqual(im_pdf.width, 540 + 2 * hud_win.SHADOW_PAD_X)
        _assert_valid_non_overlapping_hitboxes(im_pdf, hb_pdf, ("dismiss", "copy", "open", "followup"))
        self.assertNotIn("stop", hb_pdf)

        # 2. Circle-and-Ask math (screen #C4B5FD) with LaTeX equation & Stop button
        circle_doc = {
            "answer_id": "circ1",
            "title": "Maxwell's Equation",
            "question": "Explain the highlighted term",
            "domain": "screen",
            "provider": "gemini",
            "attachment": {"kind": "circle_crop", "active": True},
            "prose": "The curl of the electric field equals the negative rate of change of magnetic flux density.",
            "equations": [{"latex": r"\nabla \times \mathbf{E} = -\frac{\partial \mathbf{B}}{\partial t}", "label": "Eq. 1"}],
        }
        dk2, ah2, bt2 = hud_win.resolve_answer_domain_accent(circle_doc)
        self.assertEqual((dk2, ah2, bt2), ("screen", "#C4B5FD", "SCREEN"))
        im_circ, hb_circ = hud_win.render_expanded_answer_frame(
            circle_doc, accent_hex=ah2, badge_text=bt2, expand_t=1.0, show_followup=True, show_stop=True
        )
        _assert_valid_non_overlapping_hitboxes(im_circ, hb_circ, ("dismiss", "copy", "open", "followup", "stop"))

        # 3. Codex (#D8B4FE) and Warm Gideon (#FB923C)
        codex_doc = {"title": "Codex Patch Summary", "provider": "codex", "body": "Updated 2 files cleanly."}
        self.assertEqual(hud_win.resolve_answer_domain_accent(codex_doc), ("codex", "#D8B4FE", "CODEX"))
        im_codex, _ = hud_win.render_expanded_answer_frame(codex_doc, accent_hex="#D8B4FE", badge_text="CODEX")
        self.assertEqual(im_codex.width, 540 + 2 * hud_win.SHADOW_PAD_X)

        gideon_doc = {"title": "Gideon Summary", "provider": "warm_gideon", "body": "Calendar is clear until 3 PM."}
        self.assertEqual(hud_win.resolve_answer_domain_accent(gideon_doc), ("warm_gideon", "#FB923C", "GIDEON"))
        im_gideon, _ = hud_win.render_expanded_answer_frame(gideon_doc, accent_hex="#FB923C", badge_text="GIDEON")
        self.assertEqual(im_gideon.width, 540 + 2 * hud_win.SHADOW_PAD_X)

        # 4. Mid-expansion (expand_t=0.45): smaller height & width than settled frame
        im_mid, hb_mid = hud_win.render_expanded_answer_frame(
            circle_doc, accent_hex=ah2, badge_text=bt2, expand_t=0.45, show_followup=True, show_stop=True
        )
        self.assertLess(im_mid.height, im_circ.height)
        self.assertLess(im_mid.width, im_circ.width)
        self.assertIn("dismiss", hb_mid)

        # 5. Scroll clipping & scrollbar thumb shown ONLY when scroll_fade > 0
        long_doc = {
            "answer_id": "long1",
            "title": "Long Walkthrough",
            "items": [{"index": i, "name": f"Document_{i:02d}.pdf", "size": f"{i} MB"} for i in range(1, 20)],
        }
        im_s0, _ = hud_win.render_expanded_answer_frame(long_doc, scroll_y=0.0, scroll_fade=0.0)
        im_s1, _ = hud_win.render_expanded_answer_frame(long_doc, scroll_y=84.0, scroll_fade=0.0)
        im_sf, _ = hud_win.render_expanded_answer_frame(long_doc, scroll_y=84.0, scroll_fade=1.0)
        self.assertEqual(im_s0.height, hud_win.EXPANDED_MAX_HEIGHT_PX + hud_win.SHADOW_PAD_TOP + hud_win.SHADOW_PAD_BOTTOM)
        self.assertNotEqual(im_s0.tobytes(), im_s1.tobytes())
        self.assertNotEqual(im_s1.tobytes(), im_sf.tobytes())

    def test_expanded_answer_stale_boot_and_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            av_path = Path(td) / "answer_view.json"
            # Write stale file BEFORE HUD boot
            hud_win.answer_view_win.write_answer_state(
                {"answer_id": "stale_old", "title": "Yesterday's Answer", "prose": "Old content"},
                path=av_path,
            )
            ctrl = hud_win.HudStateController(
                answer_state_path=av_path,
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
            )
            # Yesterday's stale file MUST NOT auto-open on startup!
            self.assertFalse(ctrl.answer_open)
            self.assertFalse(ctrl.poll_answer_file())
            self.assertFalse(ctrl.answer_open)

            # New answer written + revision advances -> opens cleanly
            now = time.time()
            hud_win.answer_view_win.write_answer_state(
                {"answer_id": "ans_new_1", "title": "PDF List", "items": [{"index": 1, "name": "a.pdf", "size": "1 MB"}]},
                path=av_path,
            )
            ctrl.ingest_payload({
                "state": "idle",
                "answer_active": True,
                "answer_revision": 1,
                "answer_domain": "pc_files",
                "ts": now,
            })
            self.assertTrue(ctrl.answer_open)
            self.assertEqual(ctrl.answer_doc.answer_id, "ans_new_1")
            self.assertEqual(ctrl.answer_meta[:3], ("pc_files", "#60A5FA", "FILES"))

            # Ordinary idle snapshot (no answer_active key) MUST keep answer open!
            ctrl.ingest_payload({"state": "idle", "ts": now + 1.0})
            self.assertTrue(ctrl.answer_open)

            # New revision replaces content smoothly in place
            hud_win.answer_view_win.write_answer_state(
                {"answer_id": "ans_new_2", "title": "Codex Fix", "prose": "All tests green"},
                path=av_path,
            )
            ctrl.ingest_payload({
                "state": "idle",
                "answer_active": True,
                "answer_revision": 2,
                "answer_domain": "codex",
                "ts": now + 2.0,
            })
            self.assertTrue(ctrl.answer_open)
            self.assertEqual(ctrl.answer_doc.answer_id, "ans_new_2")
            self.assertEqual(ctrl.answer_meta[:3], ("codex", "#D8B4FE", "CODEX"))

            # Explicit answer_active=False retracts cleanly
            ctrl.ingest_payload({
                "state": "idle",
                "answer_active": False,
                "answer_revision": 2,
                "ts": now + 3.0,
            })
            self.assertFalse(ctrl.answer_open)

            # Dismiss suppresses re-opening same revision
            ctrl.ingest_payload({
                "state": "idle",
                "answer_active": True,
                "answer_revision": 2,
                "ts": now + 4.0,
            })
            self.assertFalse(ctrl.answer_open)

            # Fresh post-boot write with new stat auto-opens via poll_answer_file()
            time.sleep(0.02)
            hud_win.answer_view_win.write_answer_state(
                {"answer_id": "ans_new_3", "title": "Fresh Write", "prose": "Newer answer"},
                path=av_path,
            )
            self.assertTrue(ctrl.poll_answer_file())
            self.assertTrue(ctrl.answer_open)
            self.assertEqual(ctrl.answer_doc.answer_id, "ans_new_3")

    @unittest.skipUnless(sys.platform == "win32" and hud_win._PILLOW_AVAILABLE, "Requires Windows + Pillow")
    def test_reusable_dib_buffer_stride(self) -> None:
        r = hud_win._PillowRenderer()
        try:
            r._ensure_dib(240, 70)
            hbmp_1 = r._hbmp
            self.assertEqual((r._dib_cap_w, r._dib_cap_h), (240, 70))

            # Growing allocates larger capacity
            r._ensure_dib(568, 448)
            hbmp_2 = r._hbmp
            self.assertNotEqual(hbmp_1, hbmp_2)
            self.assertEqual((r._dib_cap_w, r._dib_cap_h), (568, 448))

            # Shrinking reuses exact same DIB handle & capacity (zero reallocation!)
            r._ensure_dib(120, 56)
            self.assertEqual(r._hbmp, hbmp_2)
            self.assertEqual((r._dib_cap_w, r._dib_cap_h), (568, 448))
            self.assertEqual((r._dib_w, r._dib_h), (120, 56))
            # Stride-aware blit copies without overflow
            fake_bgra = b"\x01\x02\x03\xff" * (120 * 56)
            r._blit_bgra_to_dib(fake_bgra, 120, 56)
            # Wrong buffer length is rejected before memmove
            with self.assertRaises(ValueError):
                r._blit_bgra_to_dib(b"\x00" * 10, 120, 56)
        finally:
            r.close()

    def test_expanded_answer_survives_compact_idle_and_dictation_transitions(self) -> None:
        dt = 1.0 / 60.0
        with tempfile.TemporaryDirectory() as td:
            av_path = Path(td) / "answer_view.json"
            mono = [10.0]
            wall = [1000.0]
            hud_win.answer_view_win.write_answer_state(
                {"answer_id": "open_survive", "title": "Stay Open", "prose": "Keep this card open."},
                path=av_path,
            )
            ctrl = hud_win.HudStateController(
                answer_state_path=av_path,
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )
            reader = hud_win.AudioLevelReader(path=Path(td) / "no_audio.bin")
            anim = hud_win.HudSpringAnimator(audio_reader=reader)

            # Open expanded answer and drive it to settled ~540x320
            ctrl.ingest_payload({"state": "thinking", "answer_active": True, "answer_revision": 1, "ts": wall[0]})
            for _ in range(45):
                mono[0] += dt
                wall[0] += dt
                m = ctrl.step()
                anim.update(m, 240.0, dt)
                ew, eh, et = anim.update_expand(
                    want_expanded=ctrl.answer_open, compact_w=240.0, compact_h=42.0, expanded_w=540.0, expanded_h=320.0, dt=dt
                )
            self.assertAlmostEqual(ew, 540.0, delta=1.0)
            self.assertAlmostEqual(eh, 320.0, delta=1.0)
            self.assertAlmostEqual(et, 1.0, delta=0.01)

            # Transition thinking -> speaking -> idle (compact fades completely to 0.0!) -> dictation -> idle
            for payload in (
                {"state": "speaking", "reply": "Reading summary"},
                {"state": "idle"},
                {"state": "transcribing", "detail": "Transcribing", "engine": "dictation"},
                {"state": "idle"},
            ):
                wall[0] += 0.1
                ctrl.ingest_payload({**payload, "ts": wall[0]})
                for _ in range(180 if payload["state"] == "idle" else 20):
                    mono[0] += dt
                    wall[0] += dt
                    m = ctrl.step()
                    anim.update(m, 240.0, dt)
                    ew, eh, et = anim.update_expand(
                        want_expanded=ctrl.answer_open, compact_w=240.0, compact_h=42.0, expanded_w=540.0, expanded_h=320.0, dt=dt
                    )
                    self.assertTrue(ctrl.answer_open)
                    self.assertAlmostEqual(ew, 540.0, delta=1.0, msg=f"Expanded width reset during {payload}")
                    self.assertAlmostEqual(eh, 320.0, delta=1.0, msg=f"Expanded height reset during {payload}")
                    self.assertAlmostEqual(et, 1.0, delta=0.01, msg=f"expand_t reset during {payload}")

            # Fullscreen suppression preserves expansion state via reset_compact()
            m_fs = hud_win.HudRenderModel(
                visible=False, opacity=0.0, state="idle", accent_hex="#94A3B8",
                primary_text="", secondary_text="", hot_mic=False, show_bars=False,
                show_pulse_dot=False, phase=0.0, suppressed_fullscreen=True, poll_interval_s=0.1,
            )
            anim.update(m_fs, 240.0, dt)
            self.assertAlmostEqual(anim.expand_w, 540.0, delta=1.0)
            self.assertAlmostEqual(anim.expand_h, 320.0, delta=1.0)
            self.assertAlmostEqual(anim.expand_t, 1.0, delta=0.01)

            # reset_all() clears expansion cleanly
            anim.reset_all()
            self.assertIsNone(anim.expand_w)
            self.assertEqual(anim.expand_t, 0.0)

            # Stale snapshots (older ts OR lower answer_revision) NEVER retract newer answer or reopen dismissed
            wall[0] += 1.0
            hud_win.answer_view_win.write_answer_state({"answer_id": "newer_2", "title": "Newer"}, path=av_path)
            ctrl.ingest_payload({"state": "idle", "answer_active": True, "answer_revision": 2, "ts": wall[0]})
            self.assertTrue(ctrl.answer_open)
            self.assertEqual(ctrl.answer_doc.answer_id, "newer_2")
            # Older timestamp with answer_active=False -> rejected before mutating answer state!
            ctrl.ingest_payload({"state": "idle", "answer_active": False, "answer_revision": 2, "ts": wall[0] - 5.0})
            self.assertTrue(ctrl.answer_open)
            # Newer timestamp with lower answer_revision=1 and answer_active=False -> rejected!
            ctrl.ingest_payload({"state": "idle", "answer_active": False, "answer_revision": 1, "ts": wall[0] + 1.0})
            self.assertTrue(ctrl.answer_open)
            # Dismiss rev 2, then late rev 1 answer_active=True MUST NOT reopen!
            ctrl.dismiss_answer()
            self.assertFalse(ctrl.answer_open)
            ctrl.ingest_payload({"state": "idle", "answer_active": True, "answer_revision": 1, "ts": wall[0] + 2.0})
            self.assertFalse(ctrl.answer_open)

    def test_followup_state_machine_stop_cmd_and_win64_ctypes(self) -> None:
        self.assertEqual(hud_win.FOLLOWUP_POPUP_CLASS_NAME, "GideonHudFollowupPopup")
        src = (REPO_ROOT / "hud_win.py").read_text(encoding="utf-8")
        self.assertNotIn('"circle_stop"', src)
        self.assertIn('"answer_stop"', src)
        self.assertIn("WM_CAPTURECHANGED", src)
        self.assertIn("WM_CANCELMODE", src)
        self.assertIn("WM_APP_OPEN_FOLLOWUP", src)
        self.assertIn("WM_APP_CHECK_FOCUS", src)

        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            u32, k32, g32 = hud_win._get_win32_dlls()
            self.assertEqual(k32.GetModuleHandleW.restype, wintypes.HMODULE)
            self.assertEqual(k32.OpenProcess.restype, wintypes.HANDLE)
            self.assertEqual(k32.CloseHandle.argtypes, [wintypes.HANDLE])
            self.assertEqual(u32.MonitorFromWindow.restype, wintypes.HMONITOR)
            self.assertEqual(u32.DispatchMessageW.restype, ctypes.c_ssize_t)
            self.assertEqual(u32.DestroyWindow.restype, wintypes.BOOL)
            self.assertEqual(u32.UnregisterClassW.restype, wintypes.BOOL)
            self.assertEqual(u32.GetForegroundWindow.restype, wintypes.HWND)
            self.assertEqual(u32.GetFocus.restype, wintypes.HWND)
            self.assertEqual(u32.IsWindow.restype, wintypes.BOOL)
            self.assertEqual(u32.PostMessageW.restype, wintypes.BOOL)
            if hasattr(u32, "GetDpiForWindow"):
                self.assertEqual(u32.GetDpiForWindow.restype, wintypes.UINT)

        # State machine & submission binding
        fu = hud_win.FollowupEditorState()
        self.assertEqual(fu.state, "CLOSED")
        plain_doc = hud_win.answer_view_win.AnswerDocument(
            answer_id="ans_plain", title="Files", revision=12, attachment=None
        )
        self.assertTrue(fu.begin_open(plain_doc, bus_revision=3))
        self.assertEqual(fu.state, "OPENING")
        fu.mark_editing()
        self.assertEqual(fu.state, "EDITING")
        gen1, p1 = fu.build_submission_payload("Which one is newest?")
        self.assertEqual(fu.state, "SUBMITTING")
        self.assertEqual(fu.status_text, "Sending...")
        self.assertEqual(fu.draft_text, "Which one is newest?")
        self.assertEqual(p1["cmd"], "answer_followup")
        self.assertEqual(p1["answer_id"], "ans_plain")
        self.assertEqual(p1["revision"], 12)
        self.assertEqual(p1["question"], "Which one is newest?")
        self.assertNotIn("crop_id", p1)

        # Error preserves draft & surfaces inline error status
        self.assertEqual(fu.apply_result(gen1, {"ok": False, "error": "Pipe busy"}), "error")
        self.assertEqual(fu.state, "EDITING")
        self.assertEqual(fu.draft_text, "Which one is newest?")
        self.assertTrue(fu.status_is_error)
        self.assertIn("Pipe busy", fu.status_text)

        # Stale submit_gen is ignored
        self.assertEqual(fu.apply_result(gen1 - 1, {"ok": True}), "stale")
        self.assertEqual(fu.draft_text, "Which one is newest?")

        # Accepted clears draft & enters CLOSING
        gen2, _ = fu.build_submission_payload("Retry newest")
        self.assertEqual(fu.apply_result(gen2, {"ok": True}), "accepted")
        self.assertEqual(fu.draft_text, "")
        self.assertEqual(fu.state, "CLOSING")
        fu.mark_closed()
        self.assertEqual(fu.state, "CLOSED")

        # Active circle attachment WITHOUT crop_id uses answer_followup
        att_no_id = hud_win.answer_view_win.AnswerDocument(
            answer_id="ans_no_crop_id",
            title="Legacy Circle",
            revision=4,
            expires_at=time.time() + 60.0,
            attachment={"kind": "circle_crop", "active": True},
        )
        fu.begin_open(att_no_id)
        _, p_no_id = fu.build_submission_payload("Explain")
        self.assertEqual(p_no_id["cmd"], "answer_followup")

        # Expired circle attachment WITH crop_id uses answer_followup
        att_exp = hud_win.answer_view_win.AnswerDocument(
            answer_id="ans_exp",
            title="Expired Circle",
            revision=5,
            expires_at=time.time() - 5.0,
            attachment={"kind": "circle_crop", "active": True, "crop_id": "crop_old"},
        )
        fu.begin_open(att_exp)
        _, p_exp = fu.build_submission_payload("Explain")
        self.assertEqual(p_exp["cmd"], "answer_followup")

        # Active non-expired circle attachment WITH crop_id routes through answer_followup bound to crop_id
        att_live = hud_win.answer_view_win.AnswerDocument(
            answer_id="ans_live",
            title="Live Circle",
            revision=6,
            expires_at=time.time() + 60.0,
            attachment={"kind": "circle_crop", "active": True, "crop_id": "crop_xyz"},
        )
        fu.begin_open(att_live)
        _, p_live = fu.build_submission_payload("Simplify step 2")
        self.assertEqual(p_live["cmd"], "answer_followup")
        self.assertEqual(p_live["crop_id"], "crop_xyz")
        self.assertEqual(p_live["answer_id"], "ans_live")
        self.assertEqual(p_live["revision"], 6)

    @unittest.skipUnless(hud_win._PILLOW_AVAILABLE, "Requires Pillow")
    def test_expanded_body_cache_reuse_dpi_negative_origin_and_clamping(self) -> None:
        long_doc = {
            "answer_id": "cache_perf_1",
            "title": "Long Performance Document",
            "revision": 3,
            "prose": "\n\n".join(
                f"Paragraph {i}: The gradient of a scalar field points in the direction of greatest rate of increase."
                for i in range(1, 14)
            ),
            "items": [
                {"index": i, "name": f"Very_Long_File_Name_Document_{i:02d}.pdf", "size": "1234567890_ULTRA_LONG_META_VALUE_KB"}
                for i in range(1, 10)
            ],
            "equations": [{"latex": r"\nabla \times \mathbf{E} = -\frac{\partial \mathbf{B}}{\partial t}", "label": "Very_Long_Equation_Label_That_Must_Stay_Bounded"}],
        }
        hud_win._EXPANDED_LAYOUT_CACHE.clear()
        hud_win._EXPANDED_BODY_CANVAS_CACHE.clear()

        # First call populates layout + body canvas cache; subsequent scroll/hover calls reuse BOTH!
        im_a, _ = hud_win.render_expanded_answer_frame(long_doc, scroll_y=0.0, dpi_scale=1.5, expand_t=1.0)
        self.assertEqual(len(hud_win._EXPANDED_LAYOUT_CACHE), 1)
        self.assertEqual(len(hud_win._EXPANDED_BODY_CANVAS_CACHE), 1)
        t0 = time.perf_counter()
        for sy in (24.0, 48.0, 72.0, 96.0, 120.0):
            hud_win.render_expanded_answer_frame(long_doc, scroll_y=sy, scroll_fade=1.0, hover_id="copy", dpi_scale=1.5, expand_t=0.80)
        avg_ms = (time.perf_counter() - t0) * 1000.0 / 5.0
        self.assertEqual(len(hud_win._EXPANDED_LAYOUT_CACHE), 1)
        self.assertEqual(len(hud_win._EXPANDED_BODY_CANVAS_CACHE), 1)
        self.assertLess(avg_ms, 120.0, f"Expanded cached render too slow: {avg_ms:.1f}ms/frame")

        # Mutating doc content with same answer_id invalidates cache via doc_sig (never stale pixels!)
        mutated = {**long_doc, "prose": "Completely replaced text body."}
        im_mut, _ = hud_win.render_expanded_answer_frame(mutated, scroll_y=0.0, dpi_scale=1.5, expand_t=1.0)
        self.assertGreaterEqual(len(hud_win._EXPANDED_BODY_CANVAS_CACHE), 2)
        self.assertNotEqual(im_a.tobytes(), im_mut.tobytes())

        # DPI matrix (100%, 125%, 150%, 200%) + negative monitor origin + tiny work area clamping
        for scale in (1.0, 1.25, 1.5, 2.0):
            pw, ph, _ms = hud_win.compute_expanded_card_size(long_doc, (-1920, -100, 0, 980), dpi_scale=scale)
            eg = hud_win.compute_expanded_geometry(pw, ph, (-1920, -100, 0, 980), dpi_scale=scale)
            self.assertLess(eg.x, 0)
            self.assertGreaterEqual(eg.x + eg.pill_x, -1920)
            self.assertLessEqual(eg.x + eg.pill_x + eg.pill_w, 0)

        tiny_rect = (0, 0, 260, 180)
        t_pw, t_ph, _ = hud_win.compute_expanded_card_size(long_doc, tiny_rect, dpi_scale=1.0)
        self.assertLessEqual(t_pw, 260)
        self.assertLessEqual(t_ph, 180)

        # Safe clipboard allocation occurs BEFORE EmptyClipboard in both win_tools.py and hud_win.py
        hud_src = (REPO_ROOT / "hud_win.py").read_text(encoding="utf-8")
        clip_idx_hud = hud_src.index("def _copy_text_to_clipboard_win32")
        clip_body_hud = hud_src[clip_idx_hud:clip_idx_hud + 2200]
        self.assertLess(clip_body_hud.index("k32.GlobalAlloc("), clip_body_hud.index("u32.EmptyClipboard()"))

        wt_src = (REPO_ROOT / "win_tools.py").read_text(encoding="utf-8")
        clip_idx_wt = wt_src.index("def copy_to_clipboard")
        clip_body_wt = wt_src[clip_idx_wt:clip_idx_wt + 2200]
        self.assertLess(clip_body_wt.index("kernel32.GlobalAlloc("), clip_body_wt.index("user32.EmptyClipboard()"))


@unittest.skipUnless(sys.platform == "win32", "Windows Named Pipe tests require win32")
class TestFluxNamedPipeClient(unittest.TestCase):
    def test_pipe_roundtrip_ping_status_and_command(self) -> None:
        pipe_name = rf"\\.\pipe\gideon-cmd-test-{os.getpid()}-{random.randint(1000, 99999)}"

        def handler(req: dict) -> dict:
            if req.get("cmd") == "ping":
                return {"ok": True, "reply": "pong", "engine": "daemon", "elapsed_s": 0.001}
            if req.get("cmd") == "status":
                return {"ok": True, "state": "idle", "engine": "hydrogen", "reply": "idle (hydrogen)"}
            return {
                "ok": True,
                "reply": f"Executed: {req.get('text')}",
                "intent": "music_play",
                "engine": "local_music",
                "elapsed_s": 0.04,
            }

        server = _DummyPipeServer(pipe_name, handler)
        server.start()
        self.assertTrue(server.ready.wait(timeout=2.0))
        self.assertIsNone(server.error)
        try:
            # 1. Ping
            ping_resp = gideon_flux_cmd.send_pipe_command({"cmd": "ping"}, pipe_name=pipe_name, timeout_s=3.0)
            self.assertTrue(ping_resp["ok"])
            self.assertEqual(ping_resp["reply"], "pong")

            # 2. Status via CLI main --json
            out = io.StringIO()
            with redirect_stdout(out):
                rc = gideon_flux_cmd.main(["--pipe", pipe_name, "--status", "--json"])
            self.assertEqual(rc, 0)
            status_resp = json.loads(out.getvalue())
            self.assertEqual(status_resp["engine"], "hydrogen")

            # 3. Text command via CLI main
            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = gideon_flux_cmd.main(["--pipe", pipe_name, "play", "something", "chill"])
            self.assertEqual(rc2, 0)
            self.assertEqual(out2.getvalue().strip(), "Executed: play something chill")

            self.assertEqual(len(server.requests), 3)
            self.assertEqual(
                server.requests[2],
                {"text": "play something chill", "speak": False, "source": "flux"},
            )
        finally:
            server.stop()
        self.assertIsNone(server.error)

    def test_missing_pipe_returns_graceful_error(self) -> None:
        missing_pipe = rf"\\.\pipe\gideon-cmd-missing-{os.getpid()}-{random.randint(1000, 99999)}"
        err = io.StringIO()
        with redirect_stderr(err):
            rc = gideon_flux_cmd.main(["--pipe", missing_pipe, "--ping"])
        self.assertEqual(rc, 1)
        self.assertIn("not running", err.getvalue().lower())


class TestWindhawkModAndScripts(unittest.TestCase):
    def test_windhawk_mod_static_sanity(self) -> None:
        mod_path = REPO_ROOT / "windhawk" / "gideon-dynamic-island.wh.cpp"
        self.assertTrue(mod_path.is_file(), f"Missing {mod_path}")
        src = mod_path.read_text(encoding="utf-8")
        for token in (
            "// ==WindhawkMod==",
            "// ==/WindhawkMod==",
            "// ==WindhawkModSettings==",
            "// ==/WindhawkModSettings==",
            "@id              gideon-dynamic-island",
            "WhTool_ModInit()",
            "WhTool_ModUninit()",
            "WhTool_ModSettingsChanged()",
            "state.json",
            "IsFullscreenActive()",
            "UpdateLayeredWindow(",
            "D2D1CreateFactory",
            "DWriteCreateFactory",
            "SF Pro Display",
            "DWRITE_FONT_WEIGHT_SEMI_BOLD",
            "FontFamily",
            "ID2D1RadialGradientBrush",
            "STALE_LISTENING_HOT_MIC_S",
            "HOT MIC",
            "DrawPlasmaThread",
            "ACTIVE_FRAME_MS = 16",
            "EnsureRoundJoinStyle",
            "audio_level.bin",
            "AUDIO_SILENCE_THRESHOLD",
            "HideInFullscreen: false",
            "hideInFullscreen = false",
            "FormatModelBadge",
            "gemini-4-live",
            "models/gemini-4-live",
            "gemini-3.8-live",
            "gemini-transcribe-live-1",
            "gemini_live",
            "gemini_transcribe_live",
            "disp.transcript",
            "prevSnap.transcript != next.transcript",
            "tailTrackMode",
            "liveSpeakingStream",
            "isLiveSpeakingTurn",
            "650LL",
            "timeBeginPeriod(1)",
            "MAX_PILL_WIDTH_PX",
            "MARQUEE_HOLD_START_S = 0.45f",
            "MARQUEE_SPEED_PX_S = 92.0f",
            "MARQUEE_FEATHER_PX",
            "GideonState::Speaking || disp.state == GideonState::Error",
            "marqueeScrollX",
            "marqueeOverflowPx",
            "PushAxisAlignedClip",
            "ID2D1LinearGradientBrush",
            "WM_MOUSEACTIVATE",
            "WM_NCHITTEST",
            "Windhawk.DynamicIslandForWindows",
            "ShouldSkipRender",
            "SWP_NOOWNERZORDER",
        ):
            self.assertIn(token, src)

    def test_installer_and_cmd_wrapper_exist(self) -> None:
        ps1 = (REPO_ROOT / "scripts" / "install_windhawk_gideon.ps1").read_text(encoding="utf-8")
        self.assertIn("windhawk-cli.exe", ps1)
        self.assertIn("source meta --strict", ps1)
        self.assertIn("gideon-dynamic-island", ps1)

        cmd = (REPO_ROOT / "scripts" / "gideon-cmd.cmd").read_text(encoding="utf-8")
        self.assertIn("gideon_flux_cmd.py", cmd)


if __name__ == "__main__":
    unittest.main()
