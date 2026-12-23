#!/usr/bin/env python3
"""Headless unit tests for circle_ask_win (Priority 3A)."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import answer_view_win  # noqa: E402
import circle_ask_win as ca  # noqa: E402


class TestSpokenSelection(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import gideon_win
        self.daemon = object.__new__(gideon_win.GideonWindows)
        self.daemon.bus = mock.Mock(answer_active=True, answer_domain="screen", answer_revision=3)
        self.daemon._hud_proc = mock.Mock()
        self.daemon._hud_proc.poll.return_value = None
        self.daemon.circle_ask = mock.Mock()
        self.daemon.circle_ask.get_active_crop.return_value.crop_id = "a"
        self.daemon.ask_circle_followup = mock.Mock(return_value={"status": "ok"})
        self.daemon._publish_circle_answer = mock.Mock()

    async def test_only_visible_screen_answer_routes_to_crop(self):
        daemon = self.daemon
        target = daemon.active_circle_target()
        self.assertEqual(target, (3, "a"))
        await daemon.run_circle_voice_followup(target, "Explain this")
        daemon._publish_circle_answer.assert_called_once_with({"status": "ok"})
        daemon.bus.answer_domain = "reasoning"
        self.assertIsNone(daemon.active_circle_target())
        await daemon.run_circle_voice_followup(target, "Too late")
        daemon.ask_circle_followup.assert_called_once()

    async def test_dismiss_while_waiting_does_not_reopen(self):
        daemon = self.daemon
        def dismiss(*args, **kwargs):
            daemon.bus.answer_active = False
            return {"status": "ok"}
        daemon.ask_circle_followup.side_effect = dismiss
        await daemon.run_circle_voice_followup(daemon.active_circle_target(), "More")
        daemon._publish_circle_answer.assert_not_called()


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
        self.assertEqual(parsed["domain"], "screen")
        self.assertEqual(parsed["attachment"]["label"], "1 cropped region · Codex")
        self.assertEqual(parsed["attachment"]["provider"], "Codex")
        self.assertEqual(parsed["attachment"]["model"], "")
        self.assertEqual(parsed["attachment"]["expires_at"], crop.expires_at)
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
        self.assertEqual(parsed["domain"], "screen")
        self.assertEqual(parsed["short_answer"], "Option C is correct.")
        self.assertEqual(
            parsed["attachment"],
            {
                "label": "1 cropped region · Codex",
                "provider": "Codex",
                "model": "",
                "ephemeral": True,
            },
        )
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

                daemon.set_circle_vision_model("gemini-helium")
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

                daemon.set_circle_vision_model("gemini-helium")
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
                    self.assertIn("Call #1", seen_prompts[1])
                    self.assertIn("Call #2", seen_prompts[2])
                    self.assertEqual(daemon.circle_ask.ask_followup("wrong crop", expected_crop_id="other")["status"], "cancelled")

                    pipe_cancel = pipe._process_request(json.dumps({"cmd": "circle_cancel"}))
                    self.assertTrue(pipe_cancel["ok"])
                    self.assertEqual(pipe_cancel["status"], "cancelled")

                    pipe_dismiss = pipe._process_request(json.dumps({"cmd": "circle_dismiss"}))
                    self.assertTrue(pipe_dismiss["ok"])
                    self.assertEqual(pipe_dismiss["status"], "dismissed")
                    self.assertFalse(daemon.bus.answer_active)
                    self.assertEqual(crop.png_bytes, b"")
                    self.assertEqual(crop.last_exchange, "")
                    self.assertTrue(crop.dismissed)

                    after = pipe._process_request(
                        json.dumps({"cmd": "circle_followup", "question": "Still active?"})
                    )
                    self.assertFalse(after["ok"])
                    self.assertEqual(after["status"], "crop_expired")
                    self.assertEqual(len(seen_payloads), 3)

                    # Re-submit a crop, verify answer_followup routes to circle ONLY when crop_id matches
                    res4 = daemon.submit_circle_question(
                        [(150, 120), (350, 290)],
                        question="New crop",
                        monitor=self.monitor,
                        clean_frame=self.clean_frame,
                        loop=loop,
                    )
                    self.assertEqual(res4["status"], "ok")
                    self.assertTrue(daemon.bus.answer_active)
                    self.assertEqual(daemon.bus.answer_domain, "screen")
                    active_crop_for_fu = daemon.circle_ask.get_active_crop()
                    assert active_crop_for_fu is not None
                    af_circle = pipe._process_request(
                        json.dumps({
                            "cmd": "answer_followup",
                            "question": "Check domain",
                            "crop_id": active_crop_for_fu.crop_id,
                        })
                    )
                    self.assertTrue(af_circle["ok"])
                    self.assertEqual(af_circle["route"], "circle")
                    self.assertEqual(len(seen_payloads), 5)

                    # answer_followup with mismatched crop_id returns crop_expired without hijacking
                    af_bad_crop = pipe._process_request(
                        json.dumps({
                            "cmd": "answer_followup",
                            "question": "Stale crop",
                            "crop_id": "crop_nonexistent",
                        })
                    )
                    self.assertFalse(af_bad_crop["ok"])
                    self.assertEqual(af_bad_crop["status"], "crop_expired")
                    self.assertEqual(len(seen_payloads), 5)

                    # Ordinary answer_followup WITHOUT crop_id does NOT get hijacked by active circle crop!
                    daemon.handle_utterance = mock.AsyncMock(  # type: ignore[method-assign]
                        return_value={"reply": "Ordinary reply.", "intent": "general", "engine": "codex"}
                    )
                    af_no_hijack = pipe._process_request(
                        json.dumps({
                            "cmd": "answer_followup",
                            "question": "Follow up ordinary card",
                            "answer_id": "ans_ordinary_1",
                            "revision": 2,
                        })
                    )
                    self.assertTrue(af_no_hijack["ok"])
                    self.assertEqual(af_no_hijack["route"], "utterance")
                    self.assertTrue(af_no_hijack["answer_written"])
                    self.assertEqual(af_no_hijack["domain"], "reasoning")
                    published_fu = answer_view_win.read_answer_state(path=state_path)
                    assert published_fu is not None
                    self.assertEqual(published_fu.short_answer, "Ordinary reply.")
                    self.assertEqual(published_fu.revision, 3)
                    self.assertEqual(len(seen_payloads), 5)

                    # answer_dismiss retracts HUD answer AND releases active circle crop
                    active_crop2 = daemon.circle_ask.get_active_crop()
                    assert active_crop2 is not None
                    ad_res = pipe._process_request(json.dumps({"cmd": "answer_dismiss"}))
                    self.assertTrue(ad_res["ok"])
                    self.assertEqual(ad_res["status"], "dismissed")
                    self.assertFalse(daemon.bus.answer_active)
                    self.assertTrue(active_crop2.dismissed)
                    self.assertEqual(active_crop2.png_bytes, b"")

                    # Without active crop, answer_followup dispatches to daemon.handle_utterance and publishes to HUD
                    daemon.handle_utterance = mock.AsyncMock(  # type: ignore[method-assign]
                        return_value={"reply": "Followup handled.", "intent": "general", "engine": "codex"}
                    )
                    af_utt = pipe._process_request(
                        json.dumps({"cmd": "answer_followup", "question": "Tell me more"})
                    )
                    self.assertTrue(af_utt["ok"])
                    self.assertEqual(af_utt["route"], "utterance")
                    self.assertEqual(af_utt["reply"], "Followup handled.")
                    self.assertTrue(af_utt["answer_written"])
                    daemon.handle_utterance.assert_awaited_once()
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

            daemon.set_circle_vision_model("gemini-helium")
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
            self.assertTrue(cancelled_in_coro.wait(timeout=1.0))
            self.assertEqual(result_box[0]["status"], "cancelled")
            daemon.dismiss_circle_ask()
        finally:
            self._stop_bg_loop(loop, loop_thread)


class TestCircleTrailOverlayHeadless(unittest.TestCase):
    def setUp(self) -> None:
        self.monitor = ca.MonitorRect(left=0, top=0, right=640, bottom=480, scale_x=1.0, scale_y=1.0, index=0, is_primary=True)
        self.clean_frame = Image.new("RGB", (640, 480), (20, 24, 30))

    def _make_fake_tk_and_imagetk(self, *, on_mainloop=None):
        tk_mod = types.ModuleType("tkinter")
        pil_imagetk = types.ModuleType("PIL.ImageTk")
        state = {
            "destroyed": False,
            "after_polls": 0,
            "cancelled_ids": [],
            "bindings": {},
            "rects": [],
            "lines": [],
            "image_updates": 0,
            "uploads": [],
            "coords": {},
            "focus_force_calls": 0,
        }

        class _FakeCanvas:
            def __init__(self, *args, **kwargs) -> None:
                self.images: list = []

            def pack(self, **kwargs) -> None:
                pass

            def create_image(self, *args, **kwargs) -> int:
                self.images.append(kwargs.get("image"))
                return 1

            def itemconfigure(self, _item_id: int, **kwargs) -> None:
                if "image" in kwargs:
                    self.images.append(kwargs["image"])
                    state["image_updates"] += 1

            def coords(self, item, *args):
                state["coords"][item] = args

            def create_rectangle(self, *args, **kwargs) -> int:
                state["rects"].append((args, kwargs))
                return 3

            def create_line(self, *args, **kwargs) -> int:
                state["lines"].append((args, kwargs))
                return 2

            def bind(self, seq: str, fn) -> None:
                state["bindings"][seq] = fn

        class _FakeRoot:
            def __init__(self) -> None:
                self._next_id = 1
                self._scheduled: dict[int, tuple[int, object]] = {}
                self._quit = False

            def overrideredirect(self, _v: bool) -> None:
                pass

            def attributes(self, _k: str, _v) -> None:
                pass

            def geometry(self, _g: str) -> None:
                pass

            def configure(self, **kwargs) -> None:
                pass

            def bind(self, seq: str, fn) -> None:
                state["bindings"][seq] = fn

            def protocol(self, name: str, fn) -> None:
                state["bindings"][name] = fn

            def focus_force(self) -> None:
                state["focus_force_calls"] += 1

            def update_idletasks(self) -> None:
                pass

            def after(self, ms: int, fn):
                aid = self._next_id
                self._next_id += 1
                self._scheduled[aid] = (ms, fn)
                if ms in (16, 25, 50):
                    state["after_polls"] += 1
                return aid

            def after_cancel(self, aid) -> None:
                state["cancelled_ids"].append(aid)
                self._scheduled.pop(aid, None)

            def quit(self) -> None:
                self._quit = True

            def destroy(self) -> None:
                state["destroyed"] = True

            def mainloop(self) -> None:
                if on_mainloop is not None:
                    on_mainloop(self, state)
                # Drive scheduled after(50, _poll_cancel) callbacks until quit
                for _ in range(20):
                    if self._quit or not self._scheduled:
                        break
                    aid = next(iter(self._scheduled))
                    _ms, fn = self._scheduled.pop(aid)
                    fn()

        class _FakePhotoImage:
            def __init__(self, img, master=None) -> None:
                state["uploads"].append(img.size)
                self.img = img
                self.master = master

        tk_mod.Tk = _FakeRoot  # type: ignore[attr-defined]
        tk_mod.Canvas = _FakeCanvas  # type: ignore[attr-defined]
        pil_imagetk.PhotoImage = _FakePhotoImage  # type: ignore[attr-defined]
        return tk_mod, pil_imagetk, state

    def test_overlay_cancel_event_closes_and_clears_clean_frame(self) -> None:
        cancel_ev = threading.Event()
        calls = {"count": 0}

        def drive_mainloop(_root, _state) -> None:
            calls["count"] += 1
            cancel_ev.set()

        tk_mod, imagetk_mod, state = self._make_fake_tk_and_imagetk(on_mainloop=drive_mainloop)
        overlay = ca.CircleTrailOverlay(self.monitor, self.clean_frame, initial_hwnd=42)
        with mock.patch.dict(sys.modules, {"tkinter": tk_mod, "PIL.ImageTk": imagetk_mod}):
            res = overlay.run(cancel_event=cancel_ev, timeout_s=30.0)

        self.assertTrue(res["cancelled"])
        self.assertEqual(res["reason"], "escape")
        self.assertGreaterEqual(state["after_polls"], 1)
        self.assertTrue(state["destroyed"])
        self.assertIsNone(overlay.clean_frame)

    def test_overlay_timeout_closes_and_clears_clean_frame(self) -> None:
        fake_now = [100.0]

        def drive_mainloop(_root, _state) -> None:
            fake_now[0] += 31.0

        tk_mod, imagetk_mod, state = self._make_fake_tk_and_imagetk(on_mainloop=drive_mainloop)
        overlay = ca.CircleTrailOverlay(self.monitor, self.clean_frame, initial_hwnd=42)
        with (
            mock.patch.dict(sys.modules, {"tkinter": tk_mod, "PIL.ImageTk": imagetk_mod}),
            mock.patch.object(ca.time, "monotonic", side_effect=lambda: fake_now[0]),
        ):
            res = overlay.run(cancel_event=threading.Event(), timeout_s=30.0)

        self.assertTrue(res["cancelled"])
        self.assertEqual(res["reason"], "timeout")
        self.assertGreaterEqual(state["after_polls"], 1)
        self.assertTrue(state["destroyed"])
        self.assertIsNone(overlay.clean_frame)

    def test_overlay_preset_cancel_event_skips_tk_and_clears_frame(self) -> None:
        cancel_ev = threading.Event()
        cancel_ev.set()
        overlay = ca.CircleTrailOverlay(self.monitor, self.clean_frame, initial_hwnd=99)
        res = overlay.run(cancel_event=cancel_ev, timeout_s=30.0)
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["reason"], "escape")
        self.assertIsNone(overlay.clean_frame)

    def test_overlay_motion_without_click_and_release_event_finishes(self) -> None:
        release_ev = threading.Event()

        def drive_mainloop(_root, state) -> None:
            on_motion = state["bindings"]["<Motion>"]
            # Move pointer without any <ButtonPress-1>; include tiny < 3px jitter to filter out.
            on_motion(types.SimpleNamespace(x=100, y=120))
            on_motion(types.SimpleNamespace(x=101, y=121))  # jitter (< 3px), ignored
            on_motion(types.SimpleNamespace(x=220, y=120))
            on_motion(types.SimpleNamespace(x=220, y=240))
            release_ev.set()

        tk_mod, imagetk_mod, state = self._make_fake_tk_and_imagetk(on_mainloop=drive_mainloop)
        overlay = ca.CircleTrailOverlay(self.monitor, self.clean_frame, initial_hwnd=77)
        with mock.patch.dict(sys.modules, {"tkinter": tk_mod, "PIL.ImageTk": imagetk_mod}):
            res = overlay.run(cancel_event=threading.Event(), release_event=release_ev, timeout_s=30.0)

        self.assertFalse(res["cancelled"])
        self.assertEqual(res["reason"], "released")
        self.assertEqual(res["points"], [(100.0, 120.0), (220.0, 120.0), (220.0, 240.0)])
        self.assertEqual(state["uploads"].count(self.clean_frame.size), 1)
        self.assertEqual(state["coords"][2][-1], (220, 240))
        self.assertIn(3, state["coords"])
        self.assertGreaterEqual(state["image_updates"], 1)
        # Never steals foreground focus via focus_force()
        self.assertEqual(state["focus_force_calls"], 0)
        self.assertGreaterEqual(state["after_polls"], 1)
        self.assertTrue(state["destroyed"])
        self.assertIsNone(overlay.clean_frame)

    def test_overlay_preset_release_event_skips_tk_and_clears_frame(self) -> None:
        release_ev = threading.Event()
        release_ev.set()
        overlay = ca.CircleTrailOverlay(self.monitor, self.clean_frame, initial_hwnd=99)
        res = overlay.run(release_event=release_ev, timeout_s=30.0)
        self.assertFalse(res["cancelled"])
        self.assertEqual(res["reason"], "released")
        self.assertEqual(res["points"], [])
        self.assertIsNone(overlay.clean_frame)

    def _make_fake_popen(self, stdout_text: str, returncode: int = 0, *, exit_on_cmd: str = ""):
        written: list[str] = []
        created_paths: list[Path] = []
        state = {"terminated": False, "killed": False, "exited": False}

        class _FakeStdin:
            def write(self, data: str) -> int:
                written.append(data)
                if exit_on_cmd and exit_on_cmd in data:
                    state["exited"] = True
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        class _FakeStdout:
            def read(self) -> str:
                return stdout_text

            def close(self) -> None:
                pass

        class _FakeStderr:
            def read(self) -> str:
                return ""

            def close(self) -> None:
                pass

        class _FakeProc:
            def __init__(self, cmd, **_kwargs) -> None:
                self.cmd = list(cmd)
                self.stdin = _FakeStdin()
                self.stdout = _FakeStdout()
                self.stderr = _FakeStderr()
                self.returncode = None
                idx = self.cmd.index("--overlay-session") + 1
                cfg_p = Path(self.cmd[idx])
                created_paths.append(cfg_p)
                if cfg_p.is_file():
                    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
                    created_paths.append(Path(cfg["image_path"]))
                if not exit_on_cmd:
                    state["exited"] = True

            def poll(self):
                if state["exited"] or state["terminated"] or state["killed"]:
                    self.returncode = returncode if not (state["terminated"] or state["killed"]) else -1
                    return self.returncode
                return None

            def wait(self, timeout=None):
                return self.poll()

            def terminate(self) -> None:
                state["terminated"] = True
                self.returncode = -1

            def kill(self) -> None:
                state["killed"] = True
                self.returncode = -1

        return _FakeProc, written, created_paths, state

    def test_run_overlay_subprocess_preset_events_skip_popen(self) -> None:
        with mock.patch.object(ca.subprocess, "Popen") as mock_popen:
            cancel_ev = threading.Event()
            cancel_ev.set()
            res_c = ca.run_overlay_subprocess(self.monitor, self.clean_frame, cancel_event=cancel_ev)
            self.assertEqual(res_c, {"points": [], "cancelled": True, "reason": "escape"})

            release_ev = threading.Event()
            release_ev.set()
            res_r = ca.run_overlay_subprocess(self.monitor, self.clean_frame, release_event=release_ev)
            self.assertEqual(res_r, {"points": [], "cancelled": False, "reason": "release"})
            mock_popen.assert_not_called()

    def test_run_overlay_subprocess_forwards_events_cleans_temp_and_avoids_tkinter(self) -> None:
        had_tk = "tkinter" in sys.modules
        with tempfile.TemporaryDirectory() as tmp_cap:
            captures_dir = Path(tmp_cap)
            with mock.patch("win_tools.CAPTURES_DIR", captures_dir):
                # 1. Release forwarding & valid JSON parsing
                rel_ev = threading.Event()
                rel_ev.set()
                # Clear before call; set on a short timer so Popen runs
                rel_ev.clear()
                fake_cls, written, paths, _state = self._make_fake_popen(
                    json.dumps({"points": [[10, 20], [100, 120]], "cancelled": False, "reason": "released"}) + "\n",
                    returncode=0,
                    exit_on_cmd="release",
                )
                timer = threading.Timer(0.03, rel_ev.set)
                timer.start()
                try:
                    with mock.patch.object(ca.subprocess, "Popen", side_effect=fake_cls):
                        res = ca.run_overlay_subprocess(
                            self.monitor,
                            self.clean_frame,
                            initial_hwnd=123,
                            release_event=rel_ev,
                        )
                finally:
                    timer.cancel()

                self.assertEqual(res, {"points": [(10.0, 20.0), (100.0, 120.0)], "cancelled": False, "reason": "released"})
                self.assertEqual(written, ["release\n"])
                self.assertEqual(len(paths), 2)
                for p in paths:
                    self.assertFalse(p.exists(), f"Temp file not cleaned up: {p}")
                    self.assertNotIn(str(captures_dir).lower(), str(p).lower())
                self.assertEqual(list(captures_dir.iterdir()), [])

                # 2. Cancel forwarding
                can_ev = threading.Event()
                fake_cls_c, written_c, paths_c, _state_c = self._make_fake_popen(
                    json.dumps({"points": [], "cancelled": True, "reason": "escape"}) + "\n",
                    returncode=0,
                    exit_on_cmd="cancel",
                )
                timer_c = threading.Timer(0.03, can_ev.set)
                timer_c.start()
                try:
                    with mock.patch.object(ca.subprocess, "Popen", side_effect=fake_cls_c):
                        res_c = ca.run_overlay_subprocess(
                            self.monitor,
                            self.clean_frame,
                            initial_hwnd=123,
                            cancel_event=can_ev,
                        )
                finally:
                    timer_c.cancel()

                self.assertEqual(res_c, {"points": [], "cancelled": True, "reason": "escape"})
                self.assertEqual(written_c, ["cancel\n"])
                for p in paths_c:
                    self.assertFalse(p.exists())
                self.assertEqual(list(captures_dir.iterdir()), [])

                # 3. Abnormal exit and invalid JSON return overlay_error and still clean temp files
                for stdout_txt, rc in (("not-json\n", 0), (json.dumps({"points": [], "cancelled": False, "reason": "released"}), 1)):
                    fake_cls_e, _w_e, paths_e, _s_e = self._make_fake_popen(stdout_txt, returncode=rc)
                    with mock.patch.object(ca.subprocess, "Popen", side_effect=fake_cls_e):
                        res_e = ca.run_overlay_subprocess(self.monitor, self.clean_frame)
                    self.assertEqual(res_e, {"points": [], "cancelled": True, "reason": "overlay_error"})
                    self.assertEqual(len(paths_e), 2)
                    for p in paths_e:
                        self.assertFalse(p.exists(), f"Temp file leaked on error: {p}")
                self.assertEqual(list(captures_dir.iterdir()), [])

        if not had_tk:
            self.assertNotIn("tkinter", sys.modules)


class TestCircleVoiceBridgeAndAnswerViewLaunch(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import gideon_win

        cls.gw = gideon_win

    @staticmethod
    def _make_speech_pcm(duration_s: float = 0.5, sample_rate: int = 16000) -> bytes:
        import math
        import struct

        n = int(duration_s * sample_rate)
        amp = 9000
        return struct.pack(
            f"<{n}h",
            *[int(amp * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)) for i in range(n)],
        )

    @staticmethod
    def _make_silent_pcm(duration_s: float = 0.5, sample_rate: int = 16000) -> bytes:
        return b"\x00\x00" * int(duration_s * sample_rate)

    def test_finalize_circle_spoken_question_waits_transcribes_silence_and_cancel(self) -> None:
        speech_pcm = self._make_speech_pcm(0.5)
        silent_pcm = self._make_silent_pcm(0.5)

        # 1. Waits for release_evt, calls end_ptt, transcribes audible speech via stt.transcribe_pcm.
        release_ev = threading.Event()
        cancel_ev = threading.Event()
        order: list[str] = []
        fake_cap = mock.MagicMock()
        fake_cap.sample_rate = 16000
        fake_cap.end_ptt.side_effect = lambda: (order.append("end_ptt") or True)
        fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: (
            order.append(f"get_utterance:{timeout_s}") or speech_pcm
        )
        fake_stt = mock.MagicMock()
        fake_stt.transcribe_pcm.side_effect = lambda pcm, sample_rate=16000, channels=1: (
            order.append(f"transcribe:{len(pcm)}:{sample_rate}:{channels}") or "  Explain this integral  "
        )
        timer = threading.Timer(0.05, lambda: (order.append("release") or release_ev.set()))
        timer.start()
        try:
            q = self.gw._finalize_circle_spoken_question(
                fake_cap, fake_stt, release_ev, cancel_ev, grace_s=1.5
            )
        finally:
            timer.cancel()
        self.assertEqual(q, "Explain this integral")
        self.assertEqual(order[0], "release")
        self.assertIn("end_ptt", order)
        self.assertIn("get_utterance:0.0", order)
        self.assertIn(f"transcribe:{len(speech_pcm)}:16000:1", order)

        # 2. Silent PCM returns "" without invoking transcribe_pcm.
        fake_cap_sil = mock.MagicMock()
        fake_cap_sil.sample_rate = 16000
        fake_cap_sil.end_ptt.return_value = True
        fake_cap_sil.get_utterance.return_value = silent_pcm
        fake_stt_sil = mock.MagicMock()
        rel2 = threading.Event()
        rel2.set()
        q_sil = self.gw._finalize_circle_spoken_question(
            fake_cap_sil, fake_stt_sil, rel2, threading.Event(), grace_s=0.5
        )
        self.assertEqual(q_sil, "")
        fake_stt_sil.transcribe_pcm.assert_not_called()

        # 3. Cancel before/during grace calls cancel_ptt and never transcribes.
        fake_cap_can = mock.MagicMock()
        fake_cap_can.sample_rate = 16000
        fake_stt_can = mock.MagicMock()
        rel3 = threading.Event()
        can3 = threading.Event()

        def _trigger_cancel() -> None:
            can3.set()
            rel3.set()

        t_can = threading.Timer(0.05, _trigger_cancel)
        t_can.start()
        try:
            q_can = self.gw._finalize_circle_spoken_question(
                fake_cap_can, fake_stt_can, rel3, can3, grace_s=1.5
            )
        finally:
            t_can.cancel()
        self.assertEqual(q_can, "")
        fake_cap_can.cancel_ptt.assert_called_once()
        fake_cap_can.end_ptt.assert_not_called()
        fake_stt_can.transcribe_pcm.assert_not_called()

    def test_circle_worker_wires_hold_to_speak_cancel_event_and_default_fallback(self) -> None:
        import asyncio

        speech_pcm = self._make_speech_pcm(0.5)
        monitor = ca.MonitorRect(left=0, top=0, right=800, bottom=600, index=0, is_primary=True)
        clean_frame = Image.new("RGB", (800, 600), (20, 20, 20))

        def _run_scenario(mode: str) -> dict:
            with tempfile.TemporaryDirectory() as tmp:
                tmpdir = Path(tmp)
                stop_file = tmpdir / "stop.flag"
                log_dir = tmpdir / "logs"
                runtime_dir = tmpdir / "runtime"
                log_dir.mkdir()
                runtime_dir.mkdir()

                daemon = self.gw.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live.preconnect = mock.AsyncMock(return_value=True)
                daemon.live.abort_audio_now = mock.MagicMock()
                daemon.live.cancel_voice_turn = mock.AsyncMock()
                daemon.live.interrupt = mock.AsyncMock()
                daemon.codex.start = mock.AsyncMock()
                daemon.close = mock.AsyncMock()
                daemon.stt.live_streaming_enabled = mock.MagicMock(return_value=False)
                daemon.stt.create_live_session = mock.MagicMock(return_value=None)
                daemon.stt.active_backend = mock.MagicMock(return_value="groq")
                daemon.stt.transcribe_pcm = mock.MagicMock(return_value="What is the slope here?")

                submitted: list[dict] = []
                submitted_ev = threading.Event()

                def _fake_submit(pts, question="", **kw):
                    submitted.append({"pts": pts, "question": question, **kw})
                    submitted_ev.set()
                    return {"status": "ok", "speech_summary": ""}

                daemon.submit_circle_question = _fake_submit  # type: ignore[method-assign]
                daemon.cancel_circle_ask = mock.MagicMock(return_value={"status": "cancelled"})  # type: ignore[method-assign]

                fake_cap = mock.MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = mock.MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                fake_cap.recording = None
                utts: list[bytes] = []
                fake_cap.begin_ptt.side_effect = lambda **_kw: fake_cap._ptt_active.set()

                def _fake_end_ptt() -> bool:
                    fake_cap._ptt_active.clear()
                    if mode == "spoken":
                        utts.append(speech_pcm)
                        return True
                    return False

                fake_cap.end_ptt.side_effect = _fake_end_ptt
                fake_cap.cancel_ptt.side_effect = lambda: (fake_cap._ptt_active.clear(), utts.clear())
                fake_cap.get_utterance.side_effect = lambda timeout_s=0.0: utts.pop(0) if utts else None

                callbacks: dict = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["circle_press"] = kw["on_circle_press"]
                    callbacks["circle_release"] = kw["on_circle_release"]
                    callbacks["circle_cancel"] = kw["on_circle_cancel"]
                    return mock.MagicMock()

                overlay_cancel_evs: list = []
                overlay_started = threading.Event()

                def _fake_overlay_subprocess(
                    _mon,
                    _frame,
                    *,
                    initial_hwnd=0,
                    initial_points=None,
                    owns_capture=False,
                    audio_level_path=None,
                    status_queue=None,
                    cancel_event=None,
                    release_event=None,
                    timeout_s=30.0,
                    python_exe=None,
                ) -> dict:
                    del initial_hwnd, initial_points, owns_capture, audio_level_path, status_queue, release_event, timeout_s, python_exe
                    overlay_cancel_evs.append(cancel_event)
                    overlay_started.set()
                    if mode == "cancel":
                        if cancel_event is not None:
                            cancel_event.wait(timeout=2.0)
                        return {"cancelled": True, "reason": "escape", "points": []}
                    return {
                        "cancelled": False,
                        "reason": "released",
                        "points": [(100.0, 100.0), (200.0, 100.0), (200.0, 200.0), (100.0, 200.0)],
                    }

                orig_log_dir = self.gw.LOG_DIR
                orig_runtime = self.gw.RUNTIME_ROOT
                orig_pid = self.gw.PID_FILE

                async def _driver() -> None:
                    try:
                        for _ in range(100):
                            if "circle_press" in callbacks:
                                break
                            await asyncio.sleep(0.01)
                        callbacks["circle_press"]()
                        await asyncio.to_thread(overlay_started.wait, 2.0)
                        if mode == "cancel":
                            callbacks["circle_cancel"]("escape")
                            await asyncio.sleep(0.15)
                        else:
                            callbacks["circle_release"](0.4)
                            await asyncio.to_thread(submitted_ev.wait, 2.0)
                    finally:
                        stop_file.write_text("stop", encoding="utf-8")

                async def _runner() -> None:
                    drv = asyncio.create_task(_driver())
                    await self.gw.run_daemon(cli_mode=False)
                    await drv

                from contextlib import ExitStack

                with ExitStack() as stack:
                    for ctx in (
                        mock.patch.dict(
                            "os.environ",
                            {"GIDEON_STATE_FILE": str(runtime_dir / "state.json")},
                            clear=False,
                        ),
                        mock.patch.object(self.gw, "STOP_SIGNAL_FILE", stop_file),
                        mock.patch.object(self.gw, "GideonWindows", return_value=daemon),
                        mock.patch.object(self.gw, "WinAudioCapture", return_value=fake_cap),
                        mock.patch.object(self.gw, "WinCmdPipeServer", return_value=mock.MagicMock()),
                        mock.patch.object(self.gw, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                        mock.patch.object(self.gw, "AudioDucker", return_value=mock.MagicMock(is_ducked=False)),
                        mock.patch.object(self.gw, "_launch_hud_if_enabled", return_value=None),
                        mock.patch.object(self.gw, "_start_tray", return_value=None),
                        mock.patch.object(self.gw, "_is_headless_test_env", return_value=False),
                        mock.patch.object(self.gw.lastfm_win, "start_scrobbler", return_value=None),
                        mock.patch.object(self.gw.music_win, "mpv_has_active_media", return_value=False),
                        mock.patch.object(self.gw.music_win, "quit_mpv", return_value=None),
                        mock.patch.object(self.gw.music_win, "load_library", return_value=[]),
                        mock.patch.object(ca, "enable_per_monitor_dpi_awareness"),
                        mock.patch.object(ca, "enumerate_monitors", return_value=[monitor]),
                        mock.patch.object(ca, "monitor_for_point", return_value=monitor),
                        mock.patch.object(ca, "get_foreground_hwnd", return_value=555),
                        mock.patch.object(ca, "capture_monitor_image", return_value=clean_frame),
                        mock.patch.object(ca, "run_overlay_subprocess", side_effect=_fake_overlay_subprocess),
                    ):
                        stack.enter_context(ctx)
                    try:
                        self.gw.LOG_DIR = log_dir
                        self.gw.RUNTIME_ROOT = runtime_dir
                        self.gw.PID_FILE = tmpdir / "runtime.pid.json"
                        asyncio.run(_runner())
                    finally:
                        self.gw.LOG_DIR = orig_log_dir
                        self.gw.RUNTIME_ROOT = orig_runtime
                        self.gw.PID_FILE = orig_pid

                return {
                    "fake_cap": fake_cap,
                    "fake_stt": daemon.stt,
                    "submitted": submitted,
                    "overlay_cancel_evs": overlay_cancel_evs,
                    "cancel_circle_ask": daemon.cancel_circle_ask,
                }

        spoken_out = _run_scenario("spoken")
        spoken_out["fake_cap"].begin_ptt.assert_called_once()
        spoken_out["fake_cap"].end_ptt.assert_called_once()
        spoken_out["fake_stt"].transcribe_pcm.assert_called_once()
        self.assertIsInstance(spoken_out["overlay_cancel_evs"][0], threading.Event)
        self.assertEqual(len(spoken_out["submitted"]), 1)
        self.assertEqual(spoken_out["submitted"][0]["question"], "What is the slope here?")

        silent_out = _run_scenario("silent")
        silent_out["fake_cap"].begin_ptt.assert_called_once()
        silent_out["fake_stt"].transcribe_pcm.assert_not_called()
        self.assertEqual(len(silent_out["submitted"]), 1)
        self.assertEqual(silent_out["submitted"][0]["question"], self.gw.DEFAULT_CIRCLE_QUESTION)

        cancel_out = _run_scenario("cancel")
        cancel_out["fake_cap"].begin_ptt.assert_called_once()
        cancel_out["fake_cap"].cancel_ptt.assert_called_once()
        cancel_out["fake_stt"].transcribe_pcm.assert_not_called()
        self.assertEqual(cancel_out["submitted"], [])
        self.assertTrue(cancel_out["overlay_cancel_evs"][0].is_set())

    def test_launch_answer_view_force_and_accurate_answer_displayed(self) -> None:
        import asyncio

        daemon = self.gw.GideonWindows(speak_enabled=False, track_pids=False)
        daemon._answer_view_enabled_override = None

        # 0. Idle WinSignalBus snapshot omits answer fields; tray labels updated.
        idle_snap = daemon.bus.snapshot()
        self.assertNotIn("answer_revision", idle_snap)
        self.assertNotIn("answer_active", idle_snap)
        self.assertNotIn("answer_domain", idle_snap)
        self.assertEqual(
            self.gw._TRAY_HUD_STYLES,
            (
                ("plasma", "Top Pill"),
                ("compact_bottom", "Top Pill + Bottom Dictation"),
            ),
        )

        # 1. Headless guard always returns False, even with force=True, and never spawns Popen.
        with (
            mock.patch.dict("os.environ", {"GIDEON_ANSWER_VIEW_ENABLED": "1"}, clear=False),
            mock.patch.object(self.gw.subprocess, "Popen") as mock_popen,
        ):
            self.assertFalse(daemon._launch_answer_view_if_enabled(force=True))
            mock_popen.assert_not_called()

        # 2. Non-headless desktop with GIDEON_ANSWER_VIEW_ENABLED="0":
        #    force=False skips launch, force=True launches native hud_win.py (NEVER answer_view_win.py!).
        fake_proc = mock.MagicMock(pid=4242)
        fake_proc.poll.return_value = None
        with (
            mock.patch.dict("os.environ", {"GIDEON_ANSWER_VIEW_ENABLED": "0"}, clear=False),
            mock.patch.object(self.gw, "_is_headless_test_env", return_value=False),
            mock.patch.object(self.gw.subprocess, "Popen", return_value=fake_proc) as mock_popen,
        ):
            daemon_disabled = self.gw.GideonWindows(speak_enabled=False, track_pids=False)
            self.assertFalse(daemon_disabled.answer_view_enabled)
            self.assertFalse(daemon_disabled._launch_answer_view_if_enabled(force=False))
            mock_popen.assert_not_called()
            self.assertTrue(daemon_disabled._launch_answer_view_if_enabled(force=True))
            mock_popen.assert_called_once()
            spawned_cmd = " ".join(str(x) for x in mock_popen.call_args.args[0])
            self.assertIn("hud_win.py", spawned_cmd)
            self.assertNotIn("answer_view_win.py", spawned_cmd)
            # Already-alive native HUD returns True without spawning again.
            self.assertTrue(daemon_disabled._launch_answer_view_if_enabled(force=True))
            mock_popen.assert_called_once()

            # answer_view_open reflects (bus.answer_active and hud_alive)
            self.assertFalse(daemon_disabled.answer_view_open)
            rev = daemon_disabled.bus.publish_answer_ready(domain="screen")
            self.assertGreater(rev, 0)
            self.assertTrue(daemon_disabled.answer_view_open)
            snap = daemon_disabled.bus.snapshot()
            self.assertEqual(snap["answer_revision"], rev)
            self.assertTrue(snap["answer_active"])
            self.assertEqual(snap["answer_domain"], "screen")

            # Gaming Mode _terminate_optional_ui retracts answer_active
            daemon_disabled._terminate_optional_ui()
            self.assertFalse(daemon_disabled.bus.answer_active)
            self.assertFalse(daemon_disabled.answer_view_open)

        # 3. _publish_circle_answer writes first, publishes domain="screen", and passes force=True.
        call_order: list[str] = []
        with (
            mock.patch.object(
                answer_view_win,
                "write_answer_state",
                side_effect=lambda *_a, **_kw: call_order.append("write"),
            ),
            mock.patch.object(
                daemon.bus,
                "publish_answer_ready",
                wraps=daemon.bus.publish_answer_ready,
            ) as mock_pub,
            mock.patch.object(
                daemon,
                "_launch_answer_view_if_enabled",
                side_effect=lambda **_kw: (call_order.append("launch"), True)[1],
            ) as mock_launch,
        ):
            self.assertTrue(daemon._publish_circle_answer({"title": "T", "status": "ok"}))
            mock_pub.assert_called_once_with(domain="screen")
            mock_launch.assert_called_once_with(force=True)
            self.assertEqual(call_order, ["write", "launch"])

        # 4. search_files & read_local_document persist first, publish domain="pc_files", and never spawn Tk viewer.
        with tempfile.TemporaryDirectory() as tmp:
            ans_path = Path(tmp) / "answer_view.json"
            sample_pdf = Path(tmp) / "notes.pdf"
            sample_pdf.write_bytes(b"%PDF-1.4\n")
            fake_sf = {
                "ok": True,
                "count": 1,
                "results": [{"path": str(sample_pdf), "filename": "notes.pdf", "size": 9}],
                "files": [{"path": str(sample_pdf), "filename": "notes.pdf", "size": 9}],
            }
            with (
                mock.patch.object(answer_view_win, "ANSWER_VIEW_STATE_PATH", ans_path),
                mock.patch.object(self.gw.local_files_win, "find_local_files", return_value=fake_sf),
                mock.patch.object(self.gw.local_files_win, "list_recent_files", return_value=fake_sf),
                mock.patch.object(self.gw.win_tools, "everything_search", return_value={"ok": True, "results": []}),
            ):
                with mock.patch.object(daemon, "_launch_answer_view_if_enabled", return_value=False):
                    r_off = asyncio.run(daemon._execute_live_tool("search_files", {"query": "notes.pdf"}))
                self.assertTrue(r_off["answer_written"])
                self.assertFalse(r_off["answer_displayed"])
                self.assertEqual(daemon.bus.answer_domain, "pc_files")
                self.assertTrue(daemon.bus.answer_active)

                with mock.patch.object(daemon, "_launch_answer_view_if_enabled", return_value=True):
                    r_on = asyncio.run(daemon._execute_live_tool("search_files", {"query": "notes.pdf"}))
                self.assertTrue(r_on["answer_written"])
                self.assertTrue(r_on["answer_displayed"])
                self.assertEqual(daemon.bus.answer_domain, "pc_files")

                with mock.patch.object(
                    self.gw.local_files_win,
                    "read_local_document_text",
                    return_value={"ok": True, "filename": "notes.pdf", "excerpt": "Hello world.", "reader": "pypdf"},
                ):
                    with mock.patch.object(daemon, "_launch_answer_view_if_enabled", return_value=False):
                        rd_off = asyncio.run(daemon._execute_live_tool("read_local_document", {"query": "notes.pdf"}))
                    self.assertTrue(rd_off["answer_written"])
                    self.assertFalse(rd_off["answer_displayed"])
                    self.assertEqual(rd_off["answer_payload"]["domain"], "pc_files")

                    with mock.patch.object(daemon, "_launch_answer_view_if_enabled", return_value=True):
                        rd_on = asyncio.run(daemon._execute_live_tool("read_local_document", {"query": "notes.pdf"}))
                    self.assertTrue(rd_on["answer_written"])
                    self.assertTrue(rd_on["answer_displayed"])
                    self.assertEqual(daemon.bus.answer_domain, "pc_files")

        # 5. Escape retracts expanded answer only when idle (never interferes with PTT/dictation/circle).
        answer_state = {"active": True}
        hk = self.gw.WinHotkeyListener(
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
            should_dismiss_answer=lambda: answer_state["active"],
            on_answer_dismiss=lambda _r="escape": answer_state.__setitem__("active", False),
        )
        def _drain_events(listener: object) -> list[tuple[str, object]]:
            items: list[tuple[str, object]] = []
            q = listener._cb_queue  # type: ignore[attr-defined]
            while not q.empty():
                ev = q.get_nowait()
                if ev is not None:
                    items.append(ev)
            return items

        # Idle + answer active -> Esc swallowed and emits answer_dismiss
        self.assertEqual(hk._handle_key_event(0x1B, True, False), 1)
        self.assertEqual(hk._handle_key_event(0x1B, False, True), 1)
        evs = _drain_events(hk)
        self.assertEqual([k for k, _ in evs], ["answer_dismiss"])

        # Idle + answer inactive -> Esc passes through
        answer_state["active"] = False
        self.assertIsNone(hk._handle_key_event(0x1B, True, False))
        self.assertIsNone(hk._handle_key_event(0x1B, False, True))
        self.assertEqual(_drain_events(hk), [])

        # Circle active + answer active -> circle_cancel takes precedence, NO answer_dismiss
        answer_state["active"] = True
        hk._handle_key_event(0xA2, True, False)
        hk._handle_key_event(0xA4, True, False)
        _drain_events(hk)
        self.assertEqual(hk._handle_key_event(0x1B, True, False), 1)
        self.assertEqual(hk._handle_key_event(0x1B, False, True), 1)
        evs = _drain_events(hk)
        self.assertEqual([k for k, _ in evs], ["circle_cancel"])


class TestTrackCCircleUxOverhaul(unittest.TestCase):
    """Regression tests for Track C adaptive crop, preview pill, model tag, Fish tags, stop/Esc."""

    def test_adaptive_crop_geometry_155x104_underline_and_edge_translation(self) -> None:
        mon_100 = ca.MonitorRect(left=0, top=0, right=1920, bottom=1080, scale_x=1.0, scale_y=1.0, index=0, is_primary=True)

        # 1. Former 155x104 case (99x48 gesture at 100% DPI) expands to at least 480x240
        box, status = ca.compute_circle_crop_box([(500, 400), (599, 448)], mon_100)
        self.assertEqual(status, "ok")
        assert box is not None
        x0, y0, x1, y1 = box
        self.assertGreaterEqual(x1 - x0, 480)
        self.assertGreaterEqual(y1 - y0, 240)
        self.assertEqual((x1 - x0, y1 - y0), (480, 240))

        # 2. Thin horizontal underline (350x2) is accepted with >=104px above and >=48px below
        u_box, u_status = ca.compute_circle_crop_box([(600, 500), (950, 502)], mon_100)
        self.assertEqual(u_status, "ok")
        assert u_box is not None
        ux0, uy0, ux1, uy1 = u_box
        self.assertGreaterEqual(ux1 - ux0, 480)
        self.assertLessEqual(uy0, 500 - 104)
        self.assertGreaterEqual(uy1, 502 + 48)

        # 3. Tiny dot/blob (<8 logical px on both axes) is still rejected
        t_box, t_status = ca.compute_circle_crop_box([(500, 500), (506, 505)], mon_100)
        self.assertIsNone(t_box)
        self.assertEqual(t_status, "empty_selection")

        # 4. Near left/top edge translates rectangle inward preserving full 480x240
        e_box, e_status = ca.compute_circle_crop_box([(10, 10), (100, 50)], mon_100)
        self.assertEqual(e_status, "ok")
        assert e_box is not None
        self.assertEqual(e_box, (0, 0, 480, 240))

        # 5. Controller uses adaptive default (no hardcoded pad_px=28, min_size_px=24)
        ctrl = ca.CircleAskController(provider_destination="Gemini")
        self.assertIsNone(ctrl.pad_px)
        self.assertIsNone(ctrl.min_size_px)

    def test_render_circle_overlay_preview_has_pill_crop_box_and_keeps_clean_frame_immutable(self) -> None:
        mon = ca.MonitorRect(left=0, top=0, right=960, bottom=540, scale_x=1.0, scale_y=1.0, index=0, is_primary=True)
        clean = Image.new("RGB", (960, 540), (245, 245, 245))
        before_bytes = clean.tobytes()
        pts = [(300.0, 250.0), (420.0, 310.0)]

        preview = ca.render_circle_overlay_preview(
            clean,
            pts,
            mon,
            listening_state="listening",
            audio_level=0.72,
        )
        self.assertEqual(preview.size, (960, 540))
        self.assertEqual(clean.tobytes(), before_bytes)

        # Outside crop area is dimmed (~14% darker than 245 -> ~211)
        outside_px = preview.getpixel((20, 200))
        self.assertLess(outside_px[0], 225)
        self.assertGreater(outside_px[0], 195)

        # Top-center Listening pill surface is near-black (around y=20..56, x=480)
        pill_px = preview.getpixel((480, 25))
        self.assertLess(pill_px[0], 35)
        self.assertLess(pill_px[1], 35)
        self.assertLess(pill_px[2], 35)

        # Other pill states render cleanly without error
        for st in ("starting", "no_mic", "processing"):
            img_st = ca.render_circle_overlay_preview(clean, pts, mon, listening_state=st, audio_level=0.0)
            self.assertEqual(img_st.size, (960, 540))

    def test_model_attribution_expiry_fish_tag_cleanup_and_empty_rejection(self) -> None:
        import asyncio
        import gideon_win as gw

        mon = ca.MonitorRect(left=0, top=0, right=1280, bottom=720, scale_x=1.0, scale_y=1.0, index=0, is_primary=True)
        frame = Image.new("RGB", (1280, 720), (20, 24, 32))

        # 1. Fish stage tags stripped while math brackets & citations survive
        self.assertEqual(
            ca.strip_fish_stage_tags("[chuckle] The interval is [0, 1] and f([x]) = [ x ] [sigh]."),
            "The interval is [0, 1] and f([x]) = [ x ].",
        )
        self.assertEqual(
            ca.strip_fish_stage_tags("[whisper] See [1] and [pause] [Smith 2024]."),
            "See [1] and [Smith 2024].",
        )

        # 2. Empty vision response rejected as error instead of fallback_text success
        empty_parsed = ca.parse_circle_ask_response("   ", provider="Gemini", model="gemini-helium")
        self.assertEqual(empty_parsed["status"], "error")
        self.assertEqual(empty_parsed["attachment"]["label"], "1 cropped region · Gemini (gemini-helium)")

        # 3. Daemon vision callback captures actual model from last_call_meta & populates expires_at
        daemon = gw.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.set_circle_vision_model("gemini-helium")
        eng = daemon._ensure_circle_vision_engine()

        async def _fake_ask(prompt: str, png_bytes: bytes, *, mime_type: str = "image/png", cancel_event=None):
            del prompt, png_bytes, mime_type, cancel_event
            eng.last_call_meta = {"model": "gemini-helium"}
            return json.dumps({
                "title": "Interval",
                "short_answer": "x is in [0, 1]",
                "prose": "Solve on [0, 1].",
                "equations": [],
                "speech_summary": "[chuckle] The solution lies in [0, 1] [sigh].",
            })

        eng.ask_with_ephemeral_image = _fake_ask  # type: ignore[method-assign]
        loop = asyncio.new_event_loop()
        th = threading.Thread(target=loop.run_forever, daemon=True)
        th.start()
        try:
            res = daemon.submit_circle_question(
                [(200, 200), (320, 260)],
                question="Where is x?",
                monitor=mon,
                clean_frame=frame,
                loop=loop,
                publish_answer=False,
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["model"], "gemini-helium")
            self.assertEqual(res["attachment"]["label"], "1 cropped region · Gemini (gemini-helium)")
            self.assertEqual(res["attachment"]["model"], "gemini-helium")
            self.assertGreater(res["attachment"]["expires_at"], 0.0)
            self.assertEqual(res["speech_summary"], "The solution lies in [0, 1].")

            # 4. Default Circle-and-Ask routes directly to Codex with ephemeral image_paths & tool attribution
            daemon_codex = gw.GideonWindows(speak_enabled=False, track_pids=False)
            self.assertEqual(daemon_codex._circle_vision_model, "codex")
            seen_img_paths: list[str] = []

            async def _fake_codex_send(prompt: str, *, speak: bool = True, timeout_s: float = 90.0, image_paths=None, effort=None):
                del prompt, speak, timeout_s, effort
                self.assertTrue(image_paths)
                p = Path(image_paths[0])
                self.assertTrue(p.is_file())
                self.assertTrue(p.read_bytes().startswith(b"\x89PNG"))
                seen_img_paths.append(str(p))
                daemon_codex.codex.last_tool_calls = ["Checking WhatsApp sent..."]
                return json.dumps({
                    "title": "PO Status",
                    "short_answer": "Sent to Dad on WhatsApp.",
                    "prose": "Matched AF-26-27-PO-030 in recent_sent.",
                    "equations": [],
                    "speech_summary": "Yes, that PO was already sent to Dad on WhatsApp.",
                })

            daemon_codex.codex.send_prompt = _fake_codex_send  # type: ignore[method-assign]
            res_codex = daemon_codex.submit_circle_question(
                [(200, 200), (340, 280)],
                question="Has this PO been sent?",
                monitor=mon,
                clean_frame=frame,
                loop=loop,
                publish_answer=False,
            )
            self.assertEqual(res_codex["status"], "ok")
            self.assertEqual(res_codex["provider"], "Codex")
            self.assertIn("Codex", res_codex["attachment"]["label"])
            self.assertIn("Checking WhatsApp sent...", res_codex["note"])
            self.assertEqual(len(seen_img_paths), 1)
            self.assertFalse(Path(seen_img_paths[0]).exists(), "Ephemeral Codex temp PNG must be deleted after turn")
        finally:
            loop.call_soon_threadsafe(loop.stop)
            th.join(timeout=2.0)
            loop.close()

    def test_pipe_circle_stop_and_answer_stop_cancel_and_interrupt(self) -> None:
        import asyncio
        import gideon_win as gw

        daemon = gw.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.cancel_circle_ask = mock.MagicMock(return_value={"status": "cancelled"})  # type: ignore[method-assign]
        daemon.interrupt_active_turn = mock.AsyncMock()  # type: ignore[method-assign]

        loop = asyncio.new_event_loop()
        th = threading.Thread(target=loop.run_forever, daemon=True)
        th.start()
        try:
            pipe = gw.WinCmdPipeServer(daemon, loop, threading.Event())
            for cmd in ("circle_stop", "answer_stop"):
                daemon.cancel_circle_ask.reset_mock()
                daemon.interrupt_active_turn.reset_mock()
                resp = pipe._process_request(json.dumps({"cmd": cmd}))
                self.assertTrue(resp["ok"])
                self.assertEqual(resp["status"], "cancelled")
                daemon.cancel_circle_ask.assert_called_once()
                # Wait briefly for coroutine scheduled onto loop
                fut = asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop)
                fut.result(timeout=1.0)
                daemon.interrupt_active_turn.assert_awaited_once()
        finally:
            loop.call_soon_threadsafe(loop.stop)
            th.join(timeout=2.0)
            loop.close()

    def test_escape_passes_through_when_followup_popup_is_foreground(self) -> None:
        import gideon_win as gw

        answer_state = {"active": True}
        hk = gw.WinHotkeyListener(
            "alt+space",
            on_press=lambda: None,
            on_release=lambda _h=0.0: None,
            should_dismiss_answer=lambda: answer_state["active"],
            on_answer_dismiss=lambda _r="escape": answer_state.__setitem__("active", False),
        )
        # First Escape while follow-up editor popup is foreground: NOT swallowed, NO dismiss
        with mock.patch.object(gw, "_is_followup_popup_foreground", return_value=True):
            self.assertIsNone(hk._handle_key_event(0x1B, True, False))
            self.assertIsNone(hk._handle_key_event(0x1B, False, True))
        self.assertTrue(hk._cb_queue.empty())
        self.assertTrue(answer_state["active"])

        # Second Escape after popup closes: swallowed and emits answer_dismiss
        with mock.patch.object(gw, "_is_followup_popup_foreground", return_value=False):
            self.assertEqual(hk._handle_key_event(0x1B, True, False), 1)
            self.assertEqual(hk._handle_key_event(0x1B, False, True), 1)
        evs = []
        while not hk._cb_queue.empty():
            ev = hk._cb_queue.get_nowait()
            if ev is not None:
                evs.append(ev)
        self.assertEqual([k for k, _ in evs], ["answer_dismiss"])

    def test_preset_release_preserves_buffered_initial_points(self) -> None:
        mon = ca.MonitorRect(left=0, top=0, right=1920, bottom=1080, scale_x=1.0, scale_y=1.0, index=0, is_primary=True)
        frame = Image.new("RGB", (1920, 1080), (10, 10, 10))
        rel_ev = threading.Event()
        rel_ev.set()
        with mock.patch.object(ca.subprocess, "Popen") as mock_popen:
            res = ca.run_overlay_subprocess(
                mon,
                frame,
                initial_points=[(100, 100), (200, 150), (300, 200)],
                release_event=rel_ev,
            )
        mock_popen.assert_not_called()
        self.assertFalse(res["cancelled"])
        self.assertEqual(res["points"], [(100.0, 100.0), (200.0, 150.0), (300.0, 200.0)])

    def test_superseded_circle_generation_cannot_publish_or_speak(self) -> None:
        import asyncio
        from contextlib import ExitStack
        import gideon_win as gw

        mon = ca.MonitorRect(left=0, top=0, right=1280, bottom=720, scale_x=1.0, scale_y=1.0, index=0, is_primary=True)
        frame = Image.new("RGB", (1280, 720), (15, 18, 22))
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            stop_file = tmpdir / "stop.signal"
            log_dir = tmpdir / "logs"
            runtime_dir = tmpdir / "runtime"
            log_dir.mkdir()
            runtime_dir.mkdir()

            daemon = gw.GideonWindows(speak_enabled=True, track_pids=False)
            daemon.voice_mode = "classic"
            daemon.codex.start = mock.AsyncMock()
            daemon.close = mock.AsyncMock()
            daemon.tts.queue_sentence = mock.MagicMock()
            published: list[dict] = []
            daemon._publish_circle_answer = lambda r: (published.append(r), True)[1]  # type: ignore[method-assign]
            daemon.stt.live_streaming_enabled = mock.MagicMock(return_value=False)
            daemon.stt.create_live_session = mock.MagicMock(return_value=None)
            daemon.stt.active_backend = mock.MagicMock(return_value="groq")

            fake_cap = mock.MagicMock()
            fake_cap.sample_rate = 16000
            fake_cap.block_frames = 1280
            fake_cap._ptt_active = threading.Event()
            fake_cap._hot_mic_capturing = False
            fake_cap._utterance_queue = mock.MagicMock()
            fake_cap._utterance_queue.empty.return_value = True
            fake_cap.recording = None
            fake_cap.begin_ptt.side_effect = lambda **_kw: fake_cap._ptt_active.set()
            fake_cap.end_ptt.side_effect = lambda: (fake_cap._ptt_active.clear(), False)[1]
            fake_cap.cancel_ptt.side_effect = lambda: fake_cap._ptt_active.clear()
            fake_cap.get_utterance.return_value = None

            callbacks: dict = {}

            def _fake_hk(_spec, on_press, on_release, **kw):
                callbacks["circle_press"] = kw["on_circle_press"]
                callbacks["circle_release"] = kw["on_circle_release"]
                callbacks["circle_cancel"] = kw["on_circle_cancel"]
                return mock.MagicMock()

            first_in_vision = threading.Event()
            allow_first_return = threading.Event()
            second_done = threading.Event()
            call_count = [0]

            def _fake_submit(pts, question="", **kw):
                del pts, question, kw
                call_count[0] += 1
                idx = call_count[0]
                if idx == 1:
                    first_in_vision.set()
                    allow_first_return.wait(timeout=2.0)
                    return {"status": "ok", "short_answer": "STALE", "speech_summary": "[chuckle] STALE"}
                second_done.set()
                return {"status": "ok", "short_answer": "FRESH", "speech_summary": "[chuckle] FRESH [0, 1]"}

            daemon.submit_circle_question = _fake_submit  # type: ignore[method-assign]

            def _fake_overlay(*_a, **_kw):
                return {"cancelled": False, "reason": "released", "points": [(100.0, 100.0), (260.0, 220.0)]}

            async def _driver():
                try:
                    for _ in range(100):
                        if "circle_press" in callbacks:
                            break
                        await asyncio.sleep(0.01)
                    callbacks["circle_press"]()
                    callbacks["circle_release"](0.2)
                    await asyncio.to_thread(first_in_vision.wait, 2.0)
                    # Supersede gen 1 with gen 2 before gen 1 finishes!
                    callbacks["circle_press"]()
                    callbacks["circle_release"](0.2)
                    allow_first_return.set()
                    await asyncio.sleep(0.25)
                finally:
                    stop_file.write_text("stop", encoding="utf-8")

            orig_log_dir = gw.LOG_DIR
            orig_runtime = gw.RUNTIME_ROOT
            orig_pid = gw.PID_FILE

            async def _runner():
                drv = asyncio.create_task(_driver())
                await gw.run_daemon(cli_mode=False)
                await drv

            with ExitStack() as stack:
                for ctx in (
                    mock.patch.dict("os.environ", {"GIDEON_STATE_FILE": str(runtime_dir / "state.json")}, clear=False),
                    mock.patch.object(gw, "STOP_SIGNAL_FILE", stop_file),
                    mock.patch.object(gw, "GideonWindows", return_value=daemon),
                    mock.patch.object(gw, "WinAudioCapture", return_value=fake_cap),
                    mock.patch.object(gw, "WinCmdPipeServer", return_value=mock.MagicMock()),
                    mock.patch.object(gw, "WinHotkeyListener", side_effect=_fake_hk),
                    mock.patch.object(gw, "AudioDucker", return_value=mock.MagicMock(is_ducked=False)),
                    mock.patch.object(gw, "_launch_hud_if_enabled", return_value=None),
                    mock.patch.object(gw, "_start_tray", return_value=None),
                    mock.patch.object(gw, "_is_headless_test_env", return_value=False),
                    mock.patch.object(gw.lastfm_win, "start_scrobbler", return_value=None),
                    mock.patch.object(gw.music_win, "mpv_has_active_media", return_value=False),
                    mock.patch.object(gw.music_win, "quit_mpv", return_value=None),
                    mock.patch.object(gw.music_win, "load_library", return_value=[]),
                    mock.patch.object(ca, "enable_per_monitor_dpi_awareness"),
                    mock.patch.object(ca, "enumerate_monitors", return_value=[mon]),
                    mock.patch.object(ca, "monitor_for_point", return_value=mon),
                    mock.patch.object(ca, "get_foreground_hwnd", return_value=111),
                    mock.patch.object(ca, "capture_monitor_image", return_value=frame),
                    mock.patch.object(ca, "run_overlay_subprocess", side_effect=_fake_overlay),
                ):
                    stack.enter_context(ctx)
                try:
                    gw.LOG_DIR = log_dir
                    gw.RUNTIME_ROOT = runtime_dir
                    gw.PID_FILE = tmpdir / "runtime.pid.json"
                    asyncio.run(_runner())
                finally:
                    gw.LOG_DIR = orig_log_dir
                    gw.RUNTIME_ROOT = orig_runtime
                    gw.PID_FILE = orig_pid

            self.assertFalse(any(p.get("short_answer") == "STALE" for p in published))
            for call in daemon.tts.queue_sentence.call_args_list:
                self.assertNotIn("STALE", call.args[0])
                self.assertNotIn("[chuckle]", call.args[0])


if __name__ == "__main__":
    unittest.main()
