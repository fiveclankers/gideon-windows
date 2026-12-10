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

        # Thinking with long transcript (>260 chars)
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
        self.assertTrue(m.primary_text.startswith("x"))
        self.assertTrue(m.primary_text.endswith("..."))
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
        self.assertEqual(m.accent_hex, "#34D399")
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
        self.assertEqual(hud_win.format_model_badge("gpt-6.1-terra", "codex"), "CODEX")
        self.assertEqual(hud_win.format_model_badge("gemini-3.5-flash", ""), "3.5 FLASH")
        self.assertEqual(hud_win.format_model_badge("gemini-3-flash-preview", ""), "3 FLASH")
        self.assertEqual(hud_win.format_model_badge("gemini-4-neon", ""), "NEON")
        self.assertEqual(hud_win.format_model_badge("gemini-4-carbon", ""), "CARBON")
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

        # Generic thinking detail falls back to transcript
        ctrl.ingest_payload({
            "state": "thinking",
            "detail": "thinking",
            "transcript": "Play some chill jazz",
            "engine": "hydrogen",
            "model": "gemini-2.5-flash",
            "ts": 1700000001.0,
            "pid": 100,
        })
        m2 = ctrl.step()
        self.assertEqual(m2.primary_text, "Play some chill jazz")
        self.assertEqual(m2.secondary_text, "2.5 FLASH")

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

        # Initial hold for 0.65s: scroll_x stays at 0.0
        dt = 0.05
        m = anim.update(raw, target_w, dt)
        self.assertEqual(m.scroll_x, 0.0)
        for _ in range(11):  # total 0.60s <= 0.65s
            wall[0] += dt
            m = anim.update(ctrl.step(), target_w, dt)
            self.assertEqual(m.scroll_x, 0.0)

        # Advance past 0.65s hold -> glides smoothly at ~72 px/s
        for _ in range(21):  # total 1.65s => 1.00s of glide => ~72px
            wall[0] += dt
            m = anim.update(ctrl.step(), target_w, dt)
        expected_mid = min(overflow_px, (1.65 - hud_win.MARQUEE_HOLD_START_S) * hud_win.MARQUEE_SPEED_PX_S)
        self.assertAlmostEqual(m.scroll_x, expected_mid, delta=1.5)
        self.assertGreater(m.scroll_x, 50.0)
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
            "timeBeginPeriod(1)",
            "MAX_PILL_WIDTH_PX",
            "MARQUEE_HOLD_START_S",
            "MARQUEE_SPEED_PX_S",
            "MARQUEE_FEATHER_PX",
            "marqueeScrollX",
            "marqueeOverflowPx",
            "PushAxisAlignedClip",
            "ID2D1LinearGradientBrush",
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
