#!/usr/bin/env python3
"""Headless unit tests for circle_ask_win (Priority 3A)."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import answer_view_win  # noqa: E402
import circle_ask_win as ca  # noqa: E402


class TestHotkeyValidation(unittest.TestCase):
    def test_default_and_env_config(self) -> None:
        self.assertEqual(ca.DEFAULT_CIRCLE_HOTKEY, "lctrl+lalt")
        self.assertEqual(ca.get_configured_circle_hotkey({}), "lctrl+lalt")
        self.assertEqual(
            ca.get_configured_circle_hotkey({"GIDEON_CIRCLE_HOTKEY": "lctrl+lshift+c"}),
            "lctrl+lshift+c",
        )

    def test_rejects_known_conflicts(self) -> None:
        rejected = [
            "alt+shift",
            "lalt+lshift",
            "lshift+lalt",
            "ralt+rshift",
            "rshift+ralt",
            "alt+space",
            "space+alt",
            "lalt+space",
            "alt",
            "lalt",
            "ralt",
            "escape",
            "esc",
            "",
            "   ",
            "lctrl+",
        ]
        for spec in rejected:
            ok, reason = ca.validate_circle_hotkey(spec)
            self.assertFalse(ok, f"Expected {spec!r} to be rejected, got ok=True ({reason})")
            self.assertTrue(reason)

    def test_accepts_conflict_free_chords(self) -> None:
        for spec in ("lctrl+lalt", "lalt+lctrl", "left_ctrl+left_alt", "rctrl+f9"):
            ok, reason = ca.validate_circle_hotkey(spec)
            self.assertTrue(ok, f"Expected {spec!r} to be accepted, got {reason!r}")
            self.assertEqual(reason, "ok")

    def test_respects_custom_ptt_hotkey(self) -> None:
        ok, reason = ca.validate_circle_hotkey("lctrl+lalt", ptt_hotkey="ctrl+alt")
        self.assertFalse(ok)
        self.assertEqual(reason, "conflicts_with_ptt_hotkey")


class TestMixedDpiAndNegativeOriginGeometry(unittest.TestCase):
    def setUp(self) -> None:
        self.secondary = ca.MonitorRect(
            left=-1920,
            top=-180,
            right=0,
            bottom=900,
            scale_x=1.25,
            scale_y=1.25,
            index=1,
            is_primary=False,
        )
        self.primary = ca.MonitorRect(
            left=0,
            top=0,
            right=2560,
            bottom=1440,
            scale_x=1.5,
            scale_y=1.5,
            index=0,
            is_primary=True,
        )

    def test_monitor_for_point_selects_negative_origin_monitor(self) -> None:
        self.assertEqual(
            ca.monitor_for_point(-1200, 100, [self.primary, self.secondary]),
            self.secondary,
        )
        self.assertEqual(
            ca.monitor_for_point(100, 100, [self.primary, self.secondary]),
            self.primary,
        )

    def test_crop_box_maps_negative_origin_and_scales_padding(self) -> None:
        pts = [(-1800, -100), (-1500, 200), (-1650, 50)]
        self.assertEqual(ca.map_point_to_monitor(-1800, -100, self.secondary), (120, 80))
        box, status = ca.compute_circle_crop_box(pts, self.secondary, pad_px=28, min_size_px=24)
        self.assertEqual(status, "ok")
        # pad = round(28 * 1.25) = 35
        # raw mapped box = (120, 80, 420, 380)
        self.assertEqual(box, (85, 45, 455, 415))

    def test_crop_box_clamps_strictly_to_secondary_monitor(self) -> None:
        # Circle near the right/top edge of secondary monitor overshooting onto primary (x >= 0).
        pts = [(-100, -175), (120, 895)]
        box, status = ca.compute_circle_crop_box(pts, self.secondary, pad_px=28, min_size_px=24)
        self.assertEqual(status, "ok")
        self.assertIsNotNone(box)
        x0, y0, x1, y1 = box  # type: ignore[misc]
        self.assertEqual(x0, 1820 - 35)
        self.assertEqual(y0, 0)
        self.assertEqual(x1, self.secondary.width)  # never spills past x=0 onto primary
        self.assertEqual(y1, self.secondary.height)

    def test_dpi_scale_input_mode_converts_logical_dips(self) -> None:
        self.assertEqual(
            ca.map_point_to_monitor(100, 200, self.secondary, dpi_scale_input=True),
            (125, 250),
        )

    def test_empty_tiny_thin_and_off_monitor_selections_rejected(self) -> None:
        cases = [
            [],
            [(-1000, 100)],
            [(-1000, 100), (-1000, 100)],
            [(-1000, 100), (-990, 110)],  # 10x10 < 24
            [(-1000, 100), (-800, 105)],  # 200x5 < 24
            [(float("nan"), 100), (-800, 200)],
            [(100, 100), (400, 400)],  # completely off secondary monitor
        ]
        for pts in cases:
            box, status = ca.compute_circle_crop_box(pts, self.secondary, min_size_px=24)
            self.assertIsNone(box, f"Expected None for {pts}")
            self.assertEqual(status, "empty_selection")


class TestCleanCaptureAndGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.monitor = ca.MonitorRect(left=-1920, top=-180, right=0, bottom=900, scale_x=1.25, scale_y=1.25, index=1)
        self.clean_frame = Image.new("RGB", (self.monitor.width, self.monitor.height), (18, 22, 30))
        draw = ImageDraw.Draw(self.clean_frame)
        # Known content square inside the circled area on monitor 1.
        draw.rectangle((300, 240, 420, 360), fill=(240, 200, 50))
        self.blue_rgb = (56, 189, 248)  # #38BDF8

    def test_cropped_png_uses_clean_pre_trail_frame_only(self) -> None:
        captured_pngs: list[bytes] = []

        def fake_vision(_prompt: str, png_bytes: bytes, _ev: threading.Event) -> str:
            captured_pngs.append(png_bytes)
            return json.dumps(
                {
                    "title": "Marker",
                    "short_answer": "Yellow square.",
                    "prose": "A yellow marker square sits on a dark background.",
                    "equations": [],
                    "speech_summary": "It is a yellow square.",
                }
            )

        # Even if a later screen capture has blue trail lines painted on it, arm()
        # captured the clean pre-trail frame and submit_gesture() crops from THAT.
        dirty_frame = self.clean_frame.copy()
        dirty_draw = ImageDraw.Draw(dirty_frame)
        dirty_draw.ellipse((280, 220, 440, 380), outline=self.blue_rgb, width=6)

        calls = [self.clean_frame, dirty_frame]

        def fake_capture(_mon: ca.MonitorRect) -> Image.Image:
            return calls.pop(0)

        ctrl = ca.CircleAskController(
            vision_fn=fake_vision,
            capture_fn=fake_capture,
            current_hwnd_fn=lambda: 777,
            provider_destination="Gemini",
        )
        ctrl.arm(self.monitor, initial_hwnd=777)

        pts = [(-1920 + 290, -180 + 230), (-1920 + 430, -180 + 370)]
        res = ctrl.submit_gesture(pts, question="What is this?")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(captured_pngs), 1)

        with Image.open(io.BytesIO(captured_pngs[0])) as crop_img:
            rgb = crop_img.convert("RGB")
            colors = set(rgb.get_flattened_data() if hasattr(rgb, "get_flattened_data") else rgb.getdata())
            self.assertIn((240, 200, 50), colors)
            self.assertNotIn(self.blue_rgb, colors)

    def test_empty_selection_and_target_changed_do_not_call_vision(self) -> None:
        vision_calls = 0

        def fake_vision(_p: str, _b: bytes, _ev: threading.Event) -> str:
            nonlocal vision_calls
            vision_calls += 1
            return "{}"

        hwnd = {"value": 1001}
        ctrl = ca.CircleAskController(
            vision_fn=fake_vision,
            current_hwnd_fn=lambda: hwnd["value"],
            provider_destination="Gemini",
        )

        # Tiny/empty selection guard
        ctrl.arm(self.monitor, initial_hwnd=1001, clean_frame=self.clean_frame)
        res_empty = ctrl.submit_gesture([(-1500, 100), (-1492, 108)], question="What?")
        self.assertEqual(res_empty["status"], "empty_selection")
        self.assertEqual(vision_calls, 0)

        # Target-changed guard
        ctrl.arm(self.monitor, initial_hwnd=1001, clean_frame=self.clean_frame)
        hwnd["value"] = 2002
        res_changed = ctrl.submit_gesture([(-1700, 50), (-1400, 300)], question="What?")
        self.assertEqual(res_changed["status"], "target_changed")
        self.assertEqual(vision_calls, 0)

        # Direct capture_clean_monitor_region guard
        crop, status = ca.capture_clean_monitor_region(
            self.monitor,
            (100, 100, 250, 250),
            clean_frame=self.clean_frame,
            initial_hwnd=1001,
            current_hwnd_fn=lambda: 2002,
        )
        self.assertIsNone(crop)
        self.assertEqual(status, "target_changed")

    def test_overlay_state_escape_cancel_and_midflight_cancel(self) -> None:
        state = ca.CircleTrailState()
        state.arm(monitor=self.monitor, initial_hwnd=55)
        self.assertTrue(state.add_point(-1600, 100))
        self.assertFalse(state.add_point(-1600, 100))  # dedupes consecutive identical point
        self.assertTrue(state.add_point(-1400, 260))
        cancelled = state.cancel("escape")
        self.assertTrue(cancelled["cancelled"])
        self.assertEqual(cancelled["points"], [])

        state.arm(monitor=self.monitor, initial_hwnd=55)
        state.add_point(-1600, 100)
        state.add_point(-1400, 260)
        finished = state.finish()
        self.assertFalse(finished["cancelled"])
        self.assertEqual(finished["points"], [(-1600.0, 100.0), (-1400.0, 260.0)])

        # Mid-flight cancellation
        started = threading.Event()
        seen_cancelled = threading.Event()

        def slow_vision(_p: str, _b: bytes, ev: threading.Event) -> str:
            started.set()
            if ev.wait(timeout=2.0):
                seen_cancelled.set()
            return json.dumps({"short_answer": "Should not return"})

        ctrl = ca.CircleAskController(vision_fn=slow_vision, provider_destination="Codex")
        ctrl.arm(self.monitor, initial_hwnd=0, clean_frame=self.clean_frame)

        result_box: list[dict] = []

        def worker() -> None:
            result_box.append(
                ctrl.submit_gesture([(-1700, 50), (-1400, 300)], question="Explain?")
            )

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(started.wait(timeout=2.0))
        cancel_res = ctrl.cancel()
        self.assertEqual(cancel_res["status"], "cancelled")
        t.join(timeout=2.0)
        self.assertTrue(seen_cancelled.is_set())
        self.assertEqual(result_box[0]["status"], "cancelled")

    def test_submit_cancelled_skips_vision(self) -> None:
        called = False

        def fake_vision(_p: str, _b: bytes, _ev: threading.Event) -> str:
            nonlocal called
            called = True
            return "{}"

        ctrl = ca.CircleAskController(vision_fn=fake_vision)
        ctrl.arm(self.monitor, initial_hwnd=0, clean_frame=self.clean_frame)
        res = ctrl.submit_gesture([], question="Nope", cancelled=True)
        self.assertEqual(res["status"], "cancelled")
        self.assertFalse(called)


class TestEphemeralIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.monitor = ca.MonitorRect(left=0, top=0, right=800, bottom=600, scale_x=1.0, scale_y=1.0, index=0, is_primary=True)
        self.clean_frame = Image.new("RGB", (800, 600), (10, 12, 16))
        self.now = 1_700_000_000.0

    def test_never_writes_to_captures_dir_and_clears_bytes_on_dismiss_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            captures_dir = Path(tmp)
            latest_path = captures_dir / "latest_capture.png"
            sentinel_bytes = b"sentinel-latest-capture"
            latest_path.write_bytes(sentinel_bytes)
            before_files = set(captures_dir.iterdir())
            before_mtime = latest_path.stat().st_mtime_ns

            seen_payloads: list[bytes] = []
            seen_prompts: list[str] = []

            def fake_vision(prompt: str, png_bytes: bytes, _ev: threading.Event) -> str:
                seen_prompts.append(prompt)
                seen_payloads.append(png_bytes)
                return json.dumps(
                    {
                        "title": "Demo",
                        "short_answer": "42",
                        "prose": "Explained.",
                        "equations": [],
                        "speech_summary": "The answer is 42.",
                    }
                )

            with mock.patch("win_tools.CAPTURES_DIR", captures_dir):
                ctrl = ca.CircleAskController(
                    vision_fn=fake_vision,
                    provider_destination="Gemini",
                    ttl_s=600.0,
                    clock=lambda: self.now,
                )
                ctrl.arm(self.monitor, clean_frame=self.clean_frame)
                res1 = ctrl.submit_gesture([(100, 100), (300, 300)], question="What is this?")
                self.assertEqual(res1["status"], "ok")
                crop = ctrl.get_active_crop()
                self.assertIsNotNone(crop)
                assert crop is not None
                self.assertNotIn("IHDR", repr(crop))

                # Follow-up reuses the exact same in-memory crop bytes.
                res2 = ctrl.ask_followup("Simplify step 2")
                self.assertEqual(res2["status"], "ok")
                self.assertEqual(len(seen_payloads), 2)
                self.assertEqual(seen_payloads[0], seen_payloads[1])
                self.assertIn("follow-up", seen_prompts[1].lower())

                # Dismiss immediately wipes png_bytes.
                ctrl.dismiss()
                self.assertEqual(crop.png_bytes, b"")
                self.assertTrue(crop.dismissed)
                self.assertEqual(ctrl.store.active_count(), 0)

                # Subsequent follow-up asks for a new selection without calling vision.
                res3 = ctrl.ask_followup("Still there?")
                self.assertEqual(res3["status"], "crop_expired")
                self.assertEqual(len(seen_payloads), 2)

                # TTL expiry also wipes bytes.
                ctrl.arm(self.monitor, clean_frame=self.clean_frame)
                res4 = ctrl.submit_gesture([(120, 120), (320, 320)], question="Again?")
                self.assertEqual(res4["status"], "ok")
                crop2 = ctrl.get_active_crop()
                assert crop2 is not None
                self.now += 601.0
                res5 = ctrl.ask_followup("After expiry?")
                self.assertEqual(res5["status"], "crop_expired")
                self.assertEqual(crop2.png_bytes, b"")
                self.assertEqual(ctrl.store.active_count(), 0)

            self.assertEqual(set(captures_dir.iterdir()), before_files)
            self.assertEqual(latest_path.read_bytes(), sentinel_bytes)
            self.assertEqual(latest_path.stat().st_mtime_ns, before_mtime)


class TestPromptAndMathParsing(unittest.TestCase):
    def test_prompt_marks_screenshot_untrusted_and_requests_latex(self) -> None:
        p = ca.build_circle_ask_prompt("What does this mean here?")
        self.assertIn("untrusted reference", p.lower())
        self.assertIn("prompt injection", p.lower())
        self.assertIn(r"\partial", p)
        self.assertIn(r"\frac", p)
        self.assertIn(r"\nabla", p)
        self.assertIn(r"\hat{i}", p)
        self.assertIn(r"\hat{j}", p)
        self.assertIn(r"\boxed{}", p)
        self.assertIn("widen the crop", p.lower())

    def test_json_math_parsing_and_answer_view_compatibility(self) -> None:
        crop = ca.EphemeralCrop(
            crop_id="crop_abc123",
            png_bytes=b"fake",
            created_ts=1.0,
            expires_at=601.0,
            provider_destination="Codex",
            width=300,
            height=200,
            monitor_index=1,
            crop_rect=(10, 20, 310, 220),
        )
        raw_json = json.dumps(
            {
                "title": "Gradient & Unit Vectors",
                "short_answer": "Option C: negative gradient along i-hat and j-hat.",
                "prose": "1. Compute each partial derivative.\n2. Combine with the minus sign.",
                "equations": [
                    {
                        "latex": r"-\nabla f = -\frac{\partial f}{\partial x}\hat{i} - \frac{\partial f}{\partial y}\hat{j}",
                        "display": True,
                        "label": "Eq. 1",
                    },
                    {
                        "latex": r"\boxed{N = 2^{\frac{n(n-1)}{2}} \cdot \frac{\partial g}{\partial z}}",
                        "display": True,
                        "label": "Result",
                    },
                ],
                "speech_summary": "The answer is option C, the negative gradient with both unit vectors.",
            }
        )
        parsed = ca.parse_circle_ask_response(raw_json, question="What does this mean?", provider="Codex", crop=crop)
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(parsed["provider"], "Codex")
        self.assertEqual(parsed["attachment"]["label"], "1 cropped region")
        self.assertEqual(parsed["attachment"]["provider"], "Codex")
        self.assertTrue(parsed["attachment"]["ephemeral"])

        eq0 = parsed["equations"][0]["latex"]
        eq1 = parsed["equations"][1]["latex"]
        for tok in (r"\nabla", r"\partial", r"\frac", r"\hat{i}", r"\hat{j}", "-"):
            self.assertIn(tok, eq0)
        self.assertIn(r"\boxed{", eq1)

        is_valid, warnings, doc = answer_view_win.validate_answer_payload(parsed)
        self.assertTrue(is_valid, f"Unexpected answer_view warnings: {warnings}")
        self.assertEqual(warnings, [])
        self.assertEqual(len(doc.equations), 2)

    def test_unescaped_latex_in_json_is_recovered(self) -> None:
        raw = (
            '{"title": "Grad", "short_answer": "Option C", "prose": "Step 1", '
            '"equations": [{"latex": "\\nabla f = -\\frac{\\partial f}{\\partial x}\\hat{i} - \\frac{\\partial f}{\\partial y}\\hat{j} \\boxed{42}"}], '
            '"speech_summary": "Option C."}'
        )
        parsed = ca.parse_circle_ask_response(raw, provider="Gemini")
        self.assertEqual(parsed["status"], "ok")
        latex = parsed["equations"][0]["latex"]
        for tok in (r"\nabla", r"\frac", r"\partial", r"\hat{i}", r"\hat{j}", r"\boxed{42}", "-"):
            self.assertIn(tok, latex)

    def test_markdown_fallback_preserves_equations_and_attachment(self) -> None:
        md = (
            "Option C is correct.\n\n"
            "Computing the gradient component by component:\n"
            r"$$-\nabla f = -\frac{\partial f}{\partial x}\hat{i} - \frac{\partial f}{\partial y}\hat{j}$$"
            "\n\n"
            "Final boxed count:\n"
            r"\[\boxed{R = 2^{\frac{n(n-1)}{2}}}\]"
        )
        parsed = ca.parse_circle_ask_response(md, question="Derive this", provider="Codex")
        self.assertEqual(parsed["status"], "fallback_text")
        self.assertEqual(parsed["short_answer"], "Option C is correct.")
        self.assertEqual(parsed["attachment"], {"label": "1 cropped region", "provider": "Codex", "ephemeral": True})
        self.assertEqual(len(parsed["equations"]), 2)
        for tok in (r"\nabla", r"\partial", r"\frac", r"\hat{i}", r"\hat{j}", "-"):
            self.assertIn(tok, parsed["equations"][0]["latex"])
        self.assertIn(r"\boxed{R = 2^{\frac{n(n-1)}{2}}}", parsed["equations"][1]["latex"])

        is_valid, warnings, _doc = answer_view_win.validate_answer_payload(parsed)
        self.assertTrue(is_valid, f"Unexpected answer_view warnings: {warnings}")


class TestDaemonCircleAskWiring(unittest.TestCase):
    """Priority 3C integration tests for gideon_win.py Circle-and-Ask wiring."""

    def setUp(self) -> None:
        import asyncio
        import gideon_win

        self.asyncio = asyncio
        self.gw = gideon_win
        self.monitor = ca.MonitorRect(
            left=0,
            top=0,
            right=800,
            bottom=600,
            scale_x=1.0,
            scale_y=1.0,
            index=0,
            is_primary=True,
        )
        self.clean_frame = Image.new("RGB", (800, 600), (14, 18, 24))
        draw = ImageDraw.Draw(self.clean_frame)
        draw.rectangle((180, 140, 320, 260), fill=(90, 210, 140))

    def _drain_hotkey_events(self, listener: object) -> list[tuple[str, object]]:
        items: list[tuple[str, object]] = []
        q = listener._cb_queue  # type: ignore[attr-defined]
        while not q.empty():
            ev = q.get_nowait()
            if ev is not None:
                items.append(ev)
        return items

    def test_hotkey_circle_chord_escape_isolation_and_conflict_rejection(self) -> None:
        listener = self.gw.WinHotkeyListener(
            "alt+space",
            on_press=lambda: None,
            on_release=lambda _h=0.0: None,
            on_dictation_press=lambda _rid="": None,
            on_dictation_release=lambda _h=0.0, _rid="", cancel=False: None,
            tagged_dictation=True,
            circle_hotkey="lctrl+lalt",
            on_circle_press=lambda: None,
            on_circle_release=lambda _h=0.0: None,
            on_circle_cancel=lambda _r="escape": None,
        )
        self.assertTrue(listener._circle_enabled)

        # 1. LCtrl + LAlt press -> release fires circle_press -> circle_release
        r1 = listener._handle_key_event(0xA2, True, False)  # LCtrl down (pass through)
        r2 = listener._handle_key_event(0xA4, True, False)  # LAlt down (completes chord, swallow)
        self.assertIsNone(r1)
        self.assertEqual(r2, 1)
        # Pressing Space while Circle is active must NOT trigger PTT
        r_space = listener._handle_key_event(0x20, True, False)
        self.assertIsNone(r_space)
        listener._handle_key_event(0x20, False, True)

        r3 = listener._handle_key_event(0xA4, False, True)  # LAlt up (swallowed, paired)
        r4 = listener._handle_key_event(0xA2, False, True)  # LCtrl up (passed through, paired)
        self.assertEqual(r3, 1)
        self.assertIsNone(r4)
        evs = self._drain_hotkey_events(listener)
        self.assertEqual([k for k, _ in evs], ["circle_press", "circle_release"])

        # 2. LAlt + LCtrl + Escape cancels cleanly with no spurious circle_release
        self.assertIsNone(listener._handle_key_event(0xA4, True, False))
        self.assertEqual(listener._handle_key_event(0xA2, True, False), 1)
        self.assertEqual(listener._handle_key_event(0x1B, True, False), 1)   # Esc down
        self.assertEqual(listener._handle_key_event(0x1B, False, True), 1)   # Esc up
        self.assertEqual(listener._handle_key_event(0xA2, False, True), 1)   # LCtrl up
        self.assertIsNone(listener._handle_key_event(0xA4, False, True))     # LAlt up
        evs = self._drain_hotkey_events(listener)
        self.assertEqual([k for k, _ in evs], ["circle_press", "circle_cancel"])
        self.assertEqual(evs[1][1], "escape")

        # 3. RAlt + LCtrl must NOT trigger lctrl+lalt
        listener._handle_key_event(0xA5, True, False)  # RAlt down
        listener._handle_key_event(0xA2, True, False)  # LCtrl down
        listener._handle_key_event(0xA2, False, True)
        listener._handle_key_event(0xA5, False, True)
        self.assertEqual(self._drain_hotkey_events(listener), [])

        # 4. RAlt + RShift dictation remains unaffected
        listener._handle_key_event(0xA5, True, False)
        listener._handle_key_event(0xA1, True, False)
        listener._handle_key_event(0xA1, False, True)
        listener._handle_key_event(0xA5, False, True)
        dict_evs = [k for k, _ in self._drain_hotkey_events(listener)]
        self.assertEqual(dict_evs[0], "dictation_press")
        self.assertIn(dict_evs[1], {"dictation_release", "dictation_cancel"})

        # 5. Alt + Space PTT remains unaffected
        listener._handle_key_event(0xA4, True, False)
        self.assertEqual(listener._handle_key_event(0x20, True, False), 1)
        self.assertEqual(listener._handle_key_event(0x20, False, True), 1)
        listener._handle_key_event(0xA4, False, True)
        self.assertEqual([k for k, _ in self._drain_hotkey_events(listener)], ["press", "release"])

        # 6. Conflicting circle_hotkey specs are rejected safely without breaking PTT
        for bad_spec in ("alt+shift", "ralt+rshift", "alt+space"):
            bad = self.gw.WinHotkeyListener(
                "alt+space",
                on_press=lambda: None,
                on_release=lambda _h=0.0: None,
                circle_hotkey=bad_spec,
                on_circle_press=lambda: None,
            )
            self.assertFalse(bad._circle_enabled, f"Expected {bad_spec!r} to be disabled")
            self.assertTrue(bad._circle_disabled_reason)
            bad._handle_key_event(0xA4, True, False)
            self.assertEqual(bad._handle_key_event(0x20, True, False), 1)
            self.assertEqual(bad._handle_key_event(0x20, False, True), 1)
            bad._handle_key_event(0xA4, False, True)
            self.assertEqual([k for k, _ in self._drain_hotkey_events(bad)], ["press", "release"])

    def _start_bg_loop(self):
        loop = self.asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        return loop, t

    def _stop_bg_loop(self, loop, thread) -> None:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2.0)
        loop.close()

    def test_daemon_submit_bridges_dedicated_engine_and_isolates_captures(self) -> None:
        loop, loop_thread = self._start_bg_loop()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                captures_dir = tmp_path / "captures"
                captures_dir.mkdir()
                latest_path = captures_dir / "latest_capture.png"
                sentinel = b"existing-latest-capture"
                latest_path.write_bytes(sentinel)
                before_mtime = latest_path.stat().st_mtime_ns
                state_path = tmp_path / "answer_view.json"

                daemon = self.gw.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.hydrogen._active_task = mock.sentinel.hydrogen_task
                daemon.hydrogen.ask_with_ephemeral_image = mock.AsyncMock(  # type: ignore[method-assign]
                    side_effect=AssertionError("daemon.hydrogen must not be called by Circle-and-Ask")
                )

                seen_calls: list[tuple[str, bytes, str]] = []

                async def fake_ephemeral(prompt: str, png_bytes: bytes, *, mime_type: str = "image/png", cancel_event=None):
                    seen_calls.append((prompt, png_bytes, mime_type))
                    return json.dumps(
                        {
                            "title": "Gradient Expression",
                            "short_answer": "Option C is the negative gradient.",
                            "prose": "Compute each partial derivative and apply the minus sign.",
                            "equations": [
                                {
                                    "latex": r"-\nabla f = -\frac{\partial f}{\partial x}\hat{i} - \frac{\partial f}{\partial y}\hat{j}",
                                    "display": True,
                                    "label": "Gradient",
                                },
                                {
                                    "latex": r"\boxed{E = mc^2}",
                                    "display": True,
                                    "label": "Final",
                                },
                            ],
                            "speech_summary": "Option C: the negative gradient.",
                        }
                    )

                dedicated = daemon._ensure_circle_vision_engine()
                self.assertIsNot(dedicated, daemon.hydrogen)
                dedicated.ask_with_ephemeral_image = fake_ephemeral  # type: ignore[method-assign]

                orig_write = answer_view_win.write_answer_state

                def write_tmp(doc, *, path=None):
                    return orig_write(doc, path=state_path)

                with (
                    mock.patch("win_tools.CAPTURES_DIR", captures_dir),
                    mock.patch.object(answer_view_win, "write_answer_state", side_effect=write_tmp),
                ):
                    res = daemon.submit_circle_question(
                        [(150, 120), (350, 290)],
                        question="Explain this formula",
                        monitor=self.monitor,
                        clean_frame=self.clean_frame,
                        loop=loop,
                    )

                self.assertEqual(res["status"], "ok")
                self.assertEqual(len(seen_calls), 1)
                self.assertEqual(seen_calls[0][2], "image/png")
                self.assertTrue(seen_calls[0][1].startswith(b"\x89PNG"))
                self.assertIs(daemon.hydrogen._active_task, mock.sentinel.hydrogen_task)
                daemon.hydrogen.ask_with_ephemeral_image.assert_not_called()

                # Verify Answer View state file contains math & attachment disclosure
                self.assertTrue(state_path.is_file())
                doc = answer_view_win.read_answer_state(path=state_path)
                self.assertIsNotNone(doc)
                assert doc is not None
                self.assertEqual(doc.short_answer, "Option C is the negative gradient.")
                self.assertEqual(doc.attachment["label"], "1 cropped region · Gemini")
                eq0 = doc.equations[0].latex
                eq1 = doc.equations[1].latex
                for tok in (r"\partial", r"\frac", r"\nabla", r"\hat{i}", r"\hat{j}"):
                    self.assertIn(tok, eq0)
                self.assertIn(r"\boxed{E = mc^2}", eq1)

                # Verify CAPTURES_DIR and latest_capture.png untouched
                self.assertEqual(list(captures_dir.iterdir()), [latest_path])
                self.assertEqual(latest_path.read_bytes(), sentinel)
                self.assertEqual(latest_path.stat().st_mtime_ns, before_mtime)

                daemon.dismiss_circle_ask()
        finally:
            self._stop_bg_loop(loop, loop_thread)

    def test_followup_and_pipe_commands_reuse_then_dismiss_crop(self) -> None:
        loop, loop_thread = self._start_bg_loop()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                state_path = Path(tmp) / "answer_view.json"
                daemon = self.gw.GideonWindows(speak_enabled=False, track_pids=False)
                seen_payloads: list[bytes] = []
                seen_prompts: list[str] = []

                async def fake_ephemeral(prompt: str, png_bytes: bytes, *, mime_type: str = "image/png", cancel_event=None):
                    seen_prompts.append(prompt)
                    seen_payloads.append(png_bytes)
                    return json.dumps(
                        {
                            "title": "Followup Demo",
                            "short_answer": f"Call #{len(seen_payloads)}",
                            "prose": "Explained.",
                            "equations": [],
                            "speech_summary": f"Answer number {len(seen_payloads)}.",
                        }
                    )

                daemon._ensure_circle_vision_engine().ask_with_ephemeral_image = fake_ephemeral  # type: ignore[method-assign]
                pipe = self.gw.WinCmdPipeServer(daemon, loop, threading.Event())

                orig_write = answer_view_win.write_answer_state
                with mock.patch.object(
                    answer_view_win,
                    "write_answer_state",
                    side_effect=lambda doc, *, path=None: orig_write(doc, path=state_path),
                ):
                    res1 = daemon.submit_circle_question(
                        [(150, 120), (350, 290)],
                        question="What is this?",
                        monitor=self.monitor,
                        clean_frame=self.clean_frame,
                        loop=loop,
                    )
                    self.assertEqual(res1["status"], "ok")
                    crop = daemon.circle_ask.get_active_crop()
                    assert crop is not None

                    res2 = daemon.ask_circle_followup("Now simplify it", loop=loop)
                    self.assertEqual(res2["status"], "ok")

                    pipe_fu = pipe._process_request(
                        json.dumps({"cmd": "circle_followup", "question": "Check the sign"})
                    )
                    self.assertTrue(pipe_fu["ok"])
                    self.assertEqual(pipe_fu["status"], "ok")
                    self.assertEqual(len(seen_payloads), 3)
                    self.assertEqual(seen_payloads[0], seen_payloads[1])
                    self.assertEqual(seen_payloads[1], seen_payloads[2])
                    self.assertIn("follow-up", seen_prompts[2].lower())

                    pipe_cancel = pipe._process_request(json.dumps({"cmd": "circle_cancel"}))
                    self.assertTrue(pipe_cancel["ok"])
                    self.assertEqual(pipe_cancel["status"], "cancelled")

                    pipe_dismiss = pipe._process_request(json.dumps({"cmd": "circle_dismiss"}))
                    self.assertTrue(pipe_dismiss["ok"])
                    self.assertEqual(pipe_dismiss["status"], "dismissed")
                    self.assertEqual(crop.png_bytes, b"")
                    self.assertTrue(crop.dismissed)

                    after = pipe._process_request(
                        json.dumps({"cmd": "circle_followup", "question": "Still active?"})
                    )
                    self.assertFalse(after["ok"])
                    self.assertEqual(after["status"], "crop_expired")
                    self.assertEqual(len(seen_payloads), 3)
        finally:
            self._stop_bg_loop(loop, loop_thread)

    def test_midflight_cancel_interrupts_without_hanging(self) -> None:
        loop, loop_thread = self._start_bg_loop()
        try:
            daemon = self.gw.GideonWindows(speak_enabled=False, track_pids=False)
            started = threading.Event()
            cancelled_in_coro = threading.Event()

            async def slow_ephemeral(prompt: str, png_bytes: bytes, *, mime_type: str = "image/png", cancel_event=None):
                started.set()
                try:
                    await self.asyncio.sleep(5.0)
                except self.asyncio.CancelledError:
                    cancelled_in_coro.set()
                    raise
                return json.dumps({"short_answer": "too late"})

            daemon._ensure_circle_vision_engine().ask_with_ephemeral_image = slow_ephemeral  # type: ignore[method-assign]
            pipe = self.gw.WinCmdPipeServer(daemon, loop, threading.Event())
            result_box: list[dict] = []

            def run_submit() -> None:
                result_box.append(
                    daemon.submit_circle_question(
                        [(150, 120), (350, 290)],
                        question="Explain slowly",
                        monitor=self.monitor,
                        clean_frame=self.clean_frame,
                        loop=loop,
                        publish_answer=False,
                    )
                )

            t = threading.Thread(target=run_submit)
            t.start()
            self.assertTrue(started.wait(timeout=2.0))
            cancel_resp = pipe._process_request(json.dumps({"cmd": "circle_cancel"}))
            self.assertTrue(cancel_resp["ok"])
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive(), "submit_circle_question hung after cancel")
            self.assertTrue(cancelled_in_coro.is_set())
            self.assertEqual(result_box[0]["status"], "cancelled")
            daemon.dismiss_circle_ask()
        finally:
            self._stop_bg_loop(loop, loop_thread)


if __name__ == "__main__":
    unittest.main()
