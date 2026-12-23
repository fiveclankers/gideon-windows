"""Unit tests for tray_menu_win.py and the clean square icon.png asset."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

import answer_view_win
import gideon_win
import tray_menu_win


ROOT = Path(__file__).resolve().parent.parent


class TrayIconTests(unittest.TestCase):
    def test_repo_icon_is_square_rgba_under_30kb_and_downscales_cleanly(self) -> None:
        icon_path = ROOT / "icon.png"
        self.assertTrue(icon_path.is_file(), "icon.png must exist at repo root")

        file_size = icon_path.stat().st_size
        self.assertLess(file_size, 30 * 1024, f"icon.png should be < 30 KB, got {file_size} bytes")
        self.assertLess(file_size, 50 * 1024)

        with Image.open(icon_path) as im:
            self.assertEqual(im.format, "PNG")
            self.assertEqual(im.size, (256, 256))
            self.assertEqual(im.width, im.height)
            self.assertEqual(im.mode, "RGBA")
            # Corner pixels outside rounded badge should be transparent.
            self.assertEqual(im.getpixel((0, 0))[3], 0)
            self.assertEqual(im.getpixel((255, 255))[3], 0)
            # Center orb pixel should be opaque and bright.
            center = im.getpixel((128, 128))
            self.assertEqual(center[3], 255)
            self.assertGreater(max(center[:3]), 180)

        for target_size in (16, 32, 64):
            resized = tray_menu_win.build_tray_icon_image(size=target_size, icon_path=icon_path)
            self.assertEqual(resized.size, (target_size, target_size))
            self.assertEqual(resized.mode, "RGBA")
            # Ensure image is non-empty and not flat after downscaling.
            extrema = resized.getextrema()
            self.assertGreater(extrema[3][1], 200)
            self.assertGreater(extrema[2][1] - extrema[2][0], 50)

    def test_build_tray_icon_handles_non_square_without_squashing_and_missing_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tall_path = Path(tmp) / "tall.png"
            tall = Image.new("RGB", (100, 200), (20, 120, 220))
            tall.save(tall_path)

            out = tray_menu_win.build_tray_icon_image(size=64, icon_path=tall_path)
            self.assertEqual(out.size, (64, 64))
            self.assertEqual(out.mode, "RGBA")
            # Left/right padded edges should be transparent (aspect ratio preserved).
            self.assertEqual(out.getpixel((0, 32))[3], 0)
            self.assertEqual(out.getpixel((63, 32))[3], 0)
            self.assertEqual(out.getpixel((32, 32))[3], 255)

            # Missing path falls back to procedural icon generation.
            fallback = tray_menu_win.build_tray_icon_image(size=32, icon_path=Path(tmp) / "missing.png")
            self.assertEqual(fallback.size, (32, 32))
            self.assertEqual(fallback.mode, "RGBA")


class DarkMenusTests(unittest.TestCase):
    def test_enable_windows_dark_menus_calls_uxtheme_ordinals(self) -> None:
        calls: list[tuple[str, Any]] = []

        class _FakeFn:
            def __init__(self, name: str) -> None:
                self.name = name
                self.argtypes = None
                self.restype = None

            def __call__(self, *args: Any) -> int:
                calls.append((self.name, args))
                return 0

        class _FakeUxTheme:
            def __init__(self) -> None:
                self._fns = {135: _FakeFn("SetPreferredAppMode"), 136: _FakeFn("FlushMenuThemes")}

            def __getitem__(self, ordinal: int) -> _FakeFn:
                return self._fns[ordinal]

        loaded = []

        def fake_loader(name: str) -> _FakeUxTheme:
            loaded.append(name)
            return _FakeUxTheme()

        ok = tray_menu_win.enable_windows_dark_menus(_is_windows=True, _dll_loader=fake_loader)
        self.assertTrue(ok)
        self.assertEqual(loaded, ["uxtheme"])
        self.assertEqual(calls, [("SetPreferredAppMode", (1,)), ("FlushMenuThemes", ())])

    def test_enable_windows_dark_menus_handles_non_windows_and_failures(self) -> None:
        self.assertFalse(tray_menu_win.enable_windows_dark_menus(_is_windows=False))

        def boom(_name: str) -> None:
            raise OSError("uxtheme unavailable")

        self.assertFalse(tray_menu_win.enable_windows_dark_menus(_is_windows=True, _dll_loader=boom))

        # Runs safely on current host without raising.
        result = tray_menu_win.enable_windows_dark_menus()
        self.assertIsInstance(result, bool)


class ProviderRolesTests(unittest.TestCase):
    def test_no_secret_leakage_and_presence_only(self) -> None:
        secrets = {
            "GEMINI_API_KEY": "AIzaSySUPER_SECRET_GEMINI_VALUE_987654",
            "GEMINI_API_KEYS": "AIzaSyPOOL_ONE_1111111111,AIzaSyPOOL_TWO_2222222222",
            "GROQ_API_KEY": "gsk_SUPER_SECRET_GROQ_KEY_1234567890",
            "FISH_API_KEY": "fish_ultra_secret_token_abcdefg",
            "GIDEON_DICTATION_CLEANUP_API_KEY": "sk-proj-ULTRA_SECRET_CLEANUP_XYZ",
            "OPENAI_API_KEY": "sk-ULTRA_SECRET_OPENAI_VALUE_55555",
            "PATH": "C:\\secrets\\AIzaSyFAKE_PATH_KEY_SHOULD_NOT_BE_SCANNED",
        }
        report = tray_menu_win.inspect_provider_roles(environ=secrets)
        serialized = json.dumps(report)

        self.assertFalse(report["keys_scanned_from_path"])
        for var, val in secrets.items():
            if var == "PATH":
                self.assertNotIn("FAKE_PATH_KEY", serialized)
                continue
            for part in val.split(","):
                self.assertNotIn(part, serialized)
                self.assertNotIn(part[:10], serialized)
                self.assertNotIn(part[-8:], serialized)

        self.assertEqual(set(report["roles"].keys()), set(tray_menu_win.PROVIDER_ROLES))
        self.assertTrue(report["credentials_present"]["GEMINI_API_KEY"])
        self.assertTrue(report["credentials_present"]["GROQ_API_KEY"])
        self.assertTrue(report["credentials_present"]["FISH_API_KEY"])

    def test_distinguishes_manual_automatic_fallback_and_active_model(self) -> None:
        env = {
            "GEMINI_API_KEY": "AIzaSyKEY_FOR_TEST_00000000000000",
            "GROQ_API_KEY": "gsk_KEY_FOR_TEST_00000000000000",
            "GIDEON_STT_BACKEND": "groq",
            "GIDEON_LIVE_MODEL": "gemini-4-live",
            "GIDEON_CODEX_MODEL": "gpt-6.1-terra",
            "GIDEON_DICTATION_CLEANUP": "cloud",
        }
        overrides = {
            "reasoning": {
                "manual_selection": "gpt-6.1-terra",
                "actual_active_model": "gemini-4-hydrogen",
                "fallback_active": True,
            },
            "transcription": {
                "actual_active_model": "whisper-large-v3 (groq)",
            },
        }
        report = tray_menu_win.inspect_provider_roles(environ=env, active_overrides=overrides)
        roles = report["roles"]

        # Reasoning fell back from manual gpt-6.1-terra to gemini-4-hydrogen.
        reasoning = roles["reasoning"]
        self.assertEqual(reasoning["manual_selection"], "gpt-6.1-terra")
        self.assertEqual(reasoning["actual_active_model"], "gemini-4-hydrogen")
        self.assertEqual(reasoning["selection_source"], "fallback")
        self.assertTrue(reasoning["fallback_active"])
        self.assertIn("gemini-4-hydrogen", reasoning["automatic_fallback"])

        # Transcription stayed on manual selection.
        stt = roles["transcription"]
        self.assertEqual(stt["manual_selection"], "whisper-large-v3 (groq)")
        self.assertEqual(stt["actual_active_model"], "whisper-large-v3 (groq)")
        self.assertEqual(stt["selection_source"], "manual")
        self.assertFalse(stt["fallback_active"])

        # Live used manual selection.
        live = roles["live"]
        self.assertEqual(live["selection_source"], "manual")
        self.assertEqual(live["actual_active_model"], "gemini-4-live")

        # Unconfigured TTS reports missing credential and unconfigured/fallback distinctly.
        no_key_report = tray_menu_win.inspect_provider_roles(environ={})
        self.assertFalse(no_key_report["credentials_present"]["FISH_API_KEY"])
        self.assertEqual(no_key_report["roles"]["tts"]["selection_source"], "unconfigured")
        self.assertEqual(no_key_report["roles"]["tts"]["actual_active_model"], "unconfigured")
        self.assertEqual(no_key_report["roles"]["routing"]["selection_source"], "fallback")
        self.assertEqual(no_key_report["roles"]["routing"]["actual_active_model"], "local-reflex")

    def test_ignores_secret_if_accidentally_passed_in_override(self) -> None:
        secret = "AIzaSyACCIDENTAL_OVERRIDE_SECRET_999"
        report = tray_menu_win.inspect_provider_roles(
            environ={"GEMINI_API_KEY": secret},
            active_overrides={"live": {"actual_active_model": secret, "manual_selection": secret}},
        )
        serialized = json.dumps(report)
        self.assertNotIn(secret, serialized)
        self.assertNotIn("ACCIDENTAL_OVERRIDE", serialized)

    def test_gemini_keys_file_count_and_transcription_resolution(self) -> None:
        # Explicit environ={} must NOT probe host ~/.config/gideon/gemini_keys.txt.
        isolated = tray_menu_win.inspect_provider_roles(environ={})
        self.assertEqual(isolated["gemini_key_count"], 0)
        self.assertFalse(isolated["roles"]["live"]["any_credential_present"])
        self.assertEqual(isolated["roles"]["transcription"]["actual_active_model"], "whisper.cpp")

        # Explicit gemini_key_count enables Gemini across Transcription, Live, Routing, Reasoning, Cleanup.
        with_count = tray_menu_win.inspect_provider_roles(
            environ={"GROQ_API_KEY": "gsk_TEST_ONLY_0000000000"},
            active_overrides={"cleanup_mode": "auto"},
            gemini_key_count=4,
        )
        self.assertEqual(with_count["gemini_key_count"], 4)
        self.assertEqual(with_count["roles"]["transcription"]["actual_active_model"], "gemini-transcribe-live-1")
        self.assertEqual(with_count["roles"]["transcription"]["provider"], "gemini")
        self.assertIn(
            {"env": "gemini_keys.txt", "present": True, "count": 4},
            with_count["roles"]["transcription"]["credentials"],
        )
        for role_name in ("live", "routing", "reasoning", "cleanup"):
            self.assertTrue(with_count["roles"][role_name]["any_credential_present"], role_name)
            self.assertIn(
                {"env": "gemini_keys.txt", "present": True, "count": 4},
                with_count["roles"][role_name]["credentials"],
                role_name,
            )

        # Manual STT backend selection via overrides.
        for backend, expected in (
            ("live", "gemini-transcribe-live-1"),
            ("groq", "whisper-large-v3 (groq)"),
            ("whispercpp", "whisper.cpp"),
        ):
            r = tray_menu_win.inspect_provider_roles(
                environ={"GROQ_API_KEY": "gsk_TEST_ONLY_0000000000"},
                active_overrides={"stt_backend": backend},
                gemini_key_count=4,
            )
            self.assertEqual(r["roles"]["transcription"]["actual_active_model"], expected)
            self.assertEqual(r["roles"]["transcription"]["selection_source"], "manual")

        # GIDEON_GEMINI_KEYS_FILE inside explicit environ is read safely without leaking secrets.
        with tempfile.TemporaryDirectory() as tmp:
            keys_file = Path(tmp) / "gemini_keys.txt"
            secret_a = "AIzaSyFILE_SECRET_ALPHA_1111111111"
            secret_b = "AIzaSyFILE_SECRET_BETA_22222222222"
            keys_file.write_text(f"# comment\n{secret_a}\n\n{secret_b} # inline\n", encoding="utf-8")
            file_report = tray_menu_win.inspect_provider_roles(
                environ={"GIDEON_GEMINI_KEYS_FILE": str(keys_file)},
            )
            serialized = json.dumps(file_report)
            self.assertNotIn(secret_a, serialized)
            self.assertNotIn(secret_b, serialized)
            self.assertEqual(file_report["gemini_key_count"], 2)
            self.assertEqual(file_report["roles"]["transcription"]["actual_active_model"], "gemini-transcribe-live-1")
            self.assertEqual(file_report["roles"]["live"]["selection_source"], "default")

    def test_reasoning_and_routing_defaults_with_gemini(self) -> None:
        for router_val in ("", "decision", "auto", "default"):
            env = {"GIDEON_TIER1_ROUTER": router_val} if router_val else {}
            report = tray_menu_win.inspect_provider_roles(environ=env, gemini_key_count=2)
            routing = report["roles"]["routing"]
            self.assertEqual(routing["actual_active_model"], "gemini-decision-2")
            self.assertIsNone(routing["manual_selection"])
            self.assertEqual(routing["selection_source"], "default")
            self.assertEqual(routing["automatic_fallback"], ["gemini-decision-1", "local-reflex"])

            reasoning = report["roles"]["reasoning"]
            self.assertEqual(reasoning["provider"], "gemini")
            self.assertEqual(reasoning["actual_active_model"], "gemini-helium")
            self.assertEqual(reasoning["selection_source"], "default")
            self.assertEqual(
                reasoning["automatic_fallback"],
                ["gemini-4-hydrogen", "gemini-2.5-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it", "gpt-6.1-terra"],
            )

        # Explicit GIDEON_REASONING_PROVIDER=codex promotes codex model to primary.
        codex_report = tray_menu_win.inspect_provider_roles(
            environ={"GIDEON_REASONING_PROVIDER": "codex"},
            gemini_key_count=2,
        )
        codex_reasoning = codex_report["roles"]["reasoning"]
        self.assertEqual(codex_reasoning["provider"], "codex")
        self.assertEqual(codex_reasoning["actual_active_model"], "gpt-6.1-terra")
        self.assertEqual(codex_reasoning["automatic_fallback"][0], "gemini-helium")
        self.assertIn("gemini-4-hydrogen", codex_reasoning["automatic_fallback"])

        # Explicit non-alias GIDEON_TIER1_ROUTER remains manual.
        manual_routing = tray_menu_win.inspect_provider_roles(
            environ={"GIDEON_TIER1_ROUTER": "gemini-decision-1"},
            gemini_key_count=2,
        )["roles"]["routing"]
        self.assertEqual(manual_routing["manual_selection"], "gemini-decision-1")
        self.assertEqual(manual_routing["actual_active_model"], "gemini-decision-1")
        self.assertEqual(manual_routing["selection_source"], "manual")


class OptionalServicesTests(unittest.TestCase):
    def test_omits_uninstalled_and_reports_warm_idle_timer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Only install hud_win.py and codex CLI; omit agy, wa_courier, answer_view, lyrics.
            (root / "hud_win.py").write_text("# hud", encoding="utf-8")

            daemon = SimpleNamespace(
                _gideon_warm_until=142.4,
                _gideon_warm_backend="codex",
                _active_codex_job=None,
                hud_alive=True,
            )
            services = tray_menu_win.inspect_optional_services(
                daemon=daemon,
                root=root,
                which_fn=lambda name: "C:\\bin\\codex.exe" if name == "codex" else None,
                lyrics_probe_fn=lambda: {"community_mod_installed": False, "status": "mod_missing"},
                now_monotonic=100.0,
            )
            ids = [s["id"] for s in services]
            self.assertEqual(ids, ["codex", "hud"])

            by_id = {s["id"]: s for s in services}
            self.assertTrue(by_id["codex"]["warm"])
            self.assertAlmostEqual(by_id["codex"]["idle_remaining_s"], 42.4, places=1)
            self.assertIn("42s", by_id["codex"]["detail"])
            self.assertTrue(by_id["hud"]["warm"])

    def test_includes_installed_lyrics_mod_and_wa_courier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wa_courier").mkdir()
            (root / "wa_courier" / "wa_send.mjs").write_text("// wa", encoding="utf-8")
            (root / "answer_view_win.py").write_text("# av", encoding="utf-8")

            services = tray_menu_win.inspect_optional_services(
                daemon=None,
                root=root,
                which_fn=lambda _name: None,
                lyrics_probe_fn=lambda: {
                    "community_mod_installed": True,
                    "community_mod_enabled": False,
                    "community_mod_version": "1.4.0",
                    "status": "mod_disabled",
                    "cached_file_count": 7,
                    "visibility_confirmed": False,
                },
            )
            by_id = {s["id"]: s for s in services}
            self.assertEqual(set(by_id.keys()), {"wa_courier", "answer_view", "lyrics"})
            self.assertFalse(by_id["wa_courier"]["warm"])
            self.assertFalse(by_id["lyrics"]["warm"])
            self.assertIn("1.4.0", by_id["lyrics"]["detail"])
            self.assertIn("Disabled", by_id["lyrics"]["detail"])
            self.assertFalse(by_id["lyrics"]["visibility_confirmed"])


class QuickHealthSummaryTests(unittest.TestCase):
    def test_quick_health_summary_mocked_and_redacted(self) -> None:
        secret = "gsk_HEALTH_SECRET_TOKEN_999999"
        seen_kwargs: dict[str, Any] = {}

        def fake_doctor(**kwargs: Any) -> dict[str, Any]:
            seen_kwargs.update(kwargs)
            return {
                "ok": True,
                "quick": True,
                "elapsed_ms": 145.6,
                "summary": {"ok": 3, "slow": 0, "rate_limited": 0, "warn": 1, "failed": 0, "skipped": 2},
                "checks": [
                    {"id": "mic", "target": "Microphone", "status": "ok", "status_label": "OK", "latency_ms": 12.3, "detail": "Ready"},
                    {"id": "groq", "target": "Groq STT", "status": "warn", "status_label": "DEGRADED", "latency_ms": 98.1, "detail": f"Key {secret}"},
                ],
            }

        res = tray_menu_win.run_quick_health_summary(doctor_runner=fake_doctor, extra_secrets=[secret])
        self.assertTrue(seen_kwargs.get("quick"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "degraded")

        serialized = json.dumps(res)
        self.assertNotIn(secret, serialized)
        self.assertIn("[REDACTED]", res["summary_text"])

        valid, warnings, doc = answer_view_win.validate_answer_payload(res["answer_payload"])
        self.assertTrue(valid, f"Answer payload invalid: {warnings}")
        self.assertEqual(len(doc.items), 2)
        self.assertEqual(doc.provider, "doctor_win")

    def test_quick_health_summary_handles_runner_error(self) -> None:
        secret = "AIzaSyBOOM_SECRET_VALUE_1234567"

        def exploding_doctor(**_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError(f"boom {secret}")

        res = tray_menu_win.run_quick_health_summary(doctor_runner=exploding_doctor, extra_secrets=[secret])
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "error")
        self.assertNotIn(secret, json.dumps(res))
        valid, warnings, _doc = answer_view_win.validate_answer_payload(res["answer_payload"])
        self.assertTrue(valid, f"Error payload invalid: {warnings}")


class CleanRestartTests(unittest.TestCase):
    def test_trigger_clean_restart_launches_detached_and_sets_stop_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "manage_gideon.ps1"
            script.write_text("# mock", encoding="utf-8")
            stop_event = threading.Event()
            launched_cmds: list[list[str]] = []

            def fake_launcher(cmd: list[str]) -> SimpleNamespace:
                # stop_event must NOT be set before launcher finishes spawning.
                self.assertFalse(stop_event.is_set())
                launched_cmds.append(list(cmd))
                return SimpleNamespace(pid=4242)

            res = tray_menu_win.trigger_clean_restart(
                stop_event,
                manage_script=script,
                launcher=fake_launcher,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["stop_signaled"])
            self.assertTrue(stop_event.is_set())
            self.assertEqual(res["pid"], 4242)
            self.assertEqual(len(launched_cmds), 1)
            cmd = launched_cmds[0]
            self.assertIn("-WindowStyle", cmd)
            self.assertIn("Hidden", cmd)
            self.assertIn("-Command", cmd)
            ps_script = cmd[cmd.index("-Command") + 1]
            self.assertIn("Start-Sleep -Milliseconds 600", ps_script)
            self.assertIn("-Action restart", ps_script)
            self.assertIn(str(script), ps_script)
            self.assertIn("restart.log", ps_script)

    def test_trigger_clean_restart_creation_flags_and_breakaway_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "manage_gideon.ps1"
            script.write_text("# mock", encoding="utf-8")

            # Primary launch attempts CREATE_BREAKAWAY_FROM_JOB | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
            # and never combines DETACHED_PROCESS with CREATE_NO_WINDOW.
            seen_flags: list[int] = []
            stop_event = threading.Event()

            def fake_popen_ok(_cmd: list[str], **kwargs: Any) -> SimpleNamespace:
                flags = int(kwargs["creationflags"])
                self.assertFalse(stop_event.is_set())
                self.assertFalse(
                    bool(flags & tray_menu_win._DETACHED_PROCESS)
                    and bool(flags & tray_menu_win._CREATE_NO_WINDOW)
                )
                seen_flags.append(flags)
                return SimpleNamespace(pid=5150)

            with patch.object(tray_menu_win.os, "name", "nt"), patch.object(
                tray_menu_win.subprocess, "Popen", side_effect=fake_popen_ok
            ):
                res = tray_menu_win.trigger_clean_restart(stop_event, manage_script=script)

            self.assertTrue(res["ok"])
            self.assertTrue(res["stop_signaled"])
            self.assertTrue(stop_event.is_set())
            self.assertEqual(res["pid"], 5150)
            self.assertEqual(
                seen_flags,
                [
                    tray_menu_win._CREATE_BREAKAWAY_FROM_JOB
                    | tray_menu_win._CREATE_NEW_PROCESS_GROUP
                    | tray_menu_win._CREATE_NO_WINDOW
                ],
            )

            # Fallback on PermissionError / OSError strips CREATE_BREAKAWAY_FROM_JOB.
            seen_flags_fb: list[int] = []
            stop_event_fb = threading.Event()

            def fake_popen_fallback(_cmd: list[str], **kwargs: Any) -> SimpleNamespace:
                flags = int(kwargs["creationflags"])
                seen_flags_fb.append(flags)
                if len(seen_flags_fb) == 1:
                    raise PermissionError("job object disallows breakaway")
                return SimpleNamespace(pid=6262)

            with patch.object(tray_menu_win.os, "name", "nt"), patch.object(
                tray_menu_win.subprocess, "Popen", side_effect=fake_popen_fallback
            ):
                res_fb = tray_menu_win.trigger_clean_restart(stop_event_fb, manage_script=script)

            self.assertTrue(res_fb["ok"])
            self.assertTrue(res_fb["stop_signaled"])
            self.assertTrue(stop_event_fb.is_set())
            self.assertEqual(res_fb["pid"], 6262)
            self.assertEqual(
                seen_flags_fb,
                [
                    tray_menu_win._CREATE_BREAKAWAY_FROM_JOB
                    | tray_menu_win._CREATE_NEW_PROCESS_GROUP
                    | tray_menu_win._CREATE_NO_WINDOW,
                    tray_menu_win._CREATE_NEW_PROCESS_GROUP | tray_menu_win._CREATE_NO_WINDOW,
                ],
            )

            # If both primary and fallback fail, stop_event must NOT be signaled.
            stop_event_fail = threading.Event()
            with patch.object(tray_menu_win.os, "name", "nt"), patch.object(
                tray_menu_win.subprocess, "Popen", side_effect=OSError("spawn blocked")
            ):
                res_fail = tray_menu_win.trigger_clean_restart(stop_event_fail, manage_script=script)

            self.assertFalse(res_fail["ok"])
            self.assertFalse(res_fail["stop_signaled"])
            self.assertFalse(stop_event_fail.is_set())

    def test_trigger_clean_restart_does_not_stop_if_launch_fails(self) -> None:
        stop_event = threading.Event()

        def bad_launcher(_cmd: list[str]) -> None:
            raise OSError("spawn failed")

        res = tray_menu_win.trigger_clean_restart(
            stop_event,
            manage_script="C:\\nonexistent\\manage_gideon.ps1",
            launcher=bad_launcher,
        )
        self.assertFalse(res["ok"])
        self.assertFalse(res["stop_signaled"])
        self.assertFalse(stop_event.is_set())


class GamingModeTests(unittest.TestCase):
    def test_gaming_mode_sheds_optional_ui_keeps_essentials_and_restores_exact_prefs(self) -> None:
        state = {
            "hud_enabled": True,
            "hud_style": "plasma_pill",
            "cleanup_mode": "cloud",
            "answer_view_enabled": True,
        }
        applied: list[dict[str, Any]] = []
        unload_calls = 0

        def apply_fn(prefs: dict[str, Any]) -> None:
            applied.append(dict(prefs))
            state.update(prefs)

        def unload_fn() -> None:
            nonlocal unload_calls
            unload_calls += 1

        ctrl = tray_menu_win.GamingModeController(
            get_preferences=lambda: dict(state),
            apply_preferences=apply_fn,
            unload_idle_fn=unload_fn,
        )

        # Enter gaming mode.
        entered = ctrl.enter()
        self.assertTrue(ctrl.active)
        self.assertTrue(entered["active"])
        self.assertTrue(entered["dictation_active"])
        self.assertTrue(entered["hotkeys_active"])
        self.assertTrue(entered["essential_voice_active"])
        self.assertTrue(entered["unloaded_idle"])
        self.assertEqual(unload_calls, 1)
        self.assertFalse(state["hud_enabled"])
        self.assertEqual(state["cleanup_mode"], "off")
        self.assertFalse(state["answer_view_enabled"])

        # Re-entering is idempotent and does not clobber saved preferences.
        ctrl.enter()
        self.assertEqual(unload_calls, 1)

        # Exit gaming mode restores exact prior preferences.
        exited = ctrl.exit()
        self.assertFalse(ctrl.active)
        self.assertFalse(exited["active"])
        self.assertTrue(exited["dictation_active"])
        self.assertTrue(exited["hotkeys_active"])
        self.assertEqual(
            state,
            {
                "hud_enabled": True,
                "hud_style": "plasma_pill",
                "cleanup_mode": "cloud",
                "answer_view_enabled": True,
            },
        )
        self.assertEqual(exited["restored_preferences"], state)

        # Toggle enters and exits cleanly.
        self.assertTrue(ctrl.toggle()["active"])
        self.assertFalse(ctrl.toggle()["active"])
        self.assertEqual(state["cleanup_mode"], "cloud")


class MenuModelTests(unittest.TestCase):
    def test_build_tray_menu_model_preserves_existing_and_adds_new_controls(self) -> None:
        secret = "AIzaSyMENU_MODEL_SECRET_1111111"
        roles = tray_menu_win.inspect_provider_roles(environ={"GEMINI_API_KEY": secret})
        services = [
            {"id": "codex", "label": "Codex CLI", "installed": True, "warm": True, "detail": "Warm (exits in 35s)", "can_unload": True},
            {"id": "hud", "label": "Plasma HUD", "installed": True, "warm": False, "detail": "Stopped", "can_unload": False},
        ]
        model = tray_menu_win.build_tray_menu_model(
            voice_mode="live",
            live_voice="Aoede",
            hud_style="compact_bottom_pill",
            cleanup_mode="local",
            gaming_mode=True,
            provider_roles=roles,
            optional_services=services,
        )

        # Zero secret leakage in serialized menu model.
        self.assertNotIn(secret, json.dumps(model))
        self.assertTrue(model["dark_mode_preferred"])

        by_id = {item["id"]: item for item in model["items"]}
        for required in (
            "voice_mode",
            "live_voice",
            "hud_style",
            "cleanup_mode",
            "gaming_mode",
            "providers_models",
            "warm_services",
            "quick_health_check",
            "unload_engines",
            "open_music_folder",
            "restart_gideon",
            "quit",
        ):
            self.assertIn(required, by_id, f"Missing menu item: {required}")

        # Live voice radio check.
        checked_voices = [c["value"] for c in by_id["live_voice"]["children"] if c["checked"]]
        self.assertEqual(checked_voices, ["Aoede"])

        # HUD style radio check.
        hud_labels = [c["label"] for c in by_id["hud_style"]["children"]]
        self.assertEqual(hud_labels, ["Top Pill", "Top Pill + Bottom Dictation"])
        self.assertEqual([c["value"] for c in by_id["hud_style"]["children"] if c["checked"]], ["compact_bottom_pill"])

        # Dictation cleanup radio check.
        cleanup_labels = [c["label"] for c in by_id["cleanup_mode"]["children"]]
        self.assertEqual(cleanup_labels, ["Off", "Local", "Cloud"])
        self.assertEqual([c["value"] for c in by_id["cleanup_mode"]["children"] if c["checked"]], ["local"])

        # Gaming mode toggle.
        self.assertTrue(by_id["gaming_mode"]["checked"])

        # Providers submenu lists all 6 roles.
        provider_ids = [c["value"] for c in by_id["providers_models"]["children"]]
        self.assertEqual(provider_ids, list(tray_menu_win.PROVIDER_ROLES))

        # Live model radio items appear under Providers & Models -> Live.
        live_sub = next(c for c in by_id["providers_models"]["children"] if c["id"] == "provider:live")
        live_radios = [c for c in live_sub["children"] if c["kind"] == "radio"]
        self.assertEqual(
            [c["value"] for c in live_radios],
            ["gemini-4-live", "gemini-live-1", "gemini-live-duplex-1"],
        )
        self.assertEqual([c["value"] for c in live_radios if c["checked"]], ["gemini-4-live"])

        # Warm services submenu contains only provided installed services.
        svc_ids = [c["value"] for c in by_id["warm_services"]["children"]]
        self.assertEqual(svc_ids, ["codex", "hud"])

    def test_stt_and_cleanup_chains_reflect_gemini_defaults(self) -> None:
        report = tray_menu_win.inspect_provider_roles(
            environ={
                "GEMINI_API_KEY": "AIzaSyTEST_ONLY_000000000000",
                "GROQ_API_KEY": "gsk_TEST_ONLY_0000000000",
                "GIDEON_DICTATION_CLEANUP": "cloud",
            },
        )
        stt = report["roles"]["transcription"]
        self.assertEqual(stt["actual_active_model"], "gemini-transcribe-live-1")
        self.assertEqual(
            stt["automatic_fallback"],
            ["gemini-transcribe-1", "whisper-large-v3 (groq)", "whisper.cpp"],
        )
        cleanup = report["roles"]["cleanup"]
        self.assertEqual(cleanup["provider"], "gemini")
        self.assertEqual(cleanup["actual_active_model"], "gemma-4-31b-it (gemini)")
        self.assertEqual(cleanup["automatic_fallback"], ["qwen/qwen3-32b (groq)", "raw (passthrough)"])


class _FakeMenuItem:
    def __init__(self, text, action, **kwargs):
        self.text = text
        self.action = action
        self.checked = kwargs.get("checked")
        self.radio = kwargs.get("radio", False)
        self.enabled = kwargs.get("enabled", True)
        self.kwargs = kwargs

    def label(self) -> str:
        return self.text(self) if callable(self.text) else str(self.text)

    def is_checked(self) -> bool:
        if callable(self.checked):
            return bool(self.checked(self))
        return bool(self.checked)


class _FakeMenu:
    SEPARATOR = object()

    def __init__(self, *items):
        self._items = tuple(items)

    @property
    def items(self):
        if (
            len(self._items) == 1
            and not isinstance(self._items[0], _FakeMenuItem)
            and callable(self._items[0])
        ):
            return tuple(self._items[0]())
        return self._items


class _FakeIcon:
    def __init__(self, name, icon, title, menu):
        self.name = name
        self.icon = icon
        self.title = title
        self.menu = menu
        self.stopped = False

    def stop(self):
        self.stopped = True

    def run(self):
        pass


class _FakePystray:
    Menu = _FakeMenu
    MenuItem = _FakeMenuItem
    Icon = _FakeIcon


class _RecordingLoop:
    """Minimal running-loop stand-in that records call_soon_threadsafe invocations."""

    def __init__(self) -> None:
        self.scheduled: list[Any] = []
        self.coros: list[Any] = []

    def is_running(self) -> bool:
        return True

    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, fn, *args):
        self.scheduled.append((fn, args))
        fn(*args)


class DaemonTrayWiringTests(unittest.TestCase):
    def _make_daemon(self) -> gideon_win.GideonWindows:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.live.preconnect = AsyncMock()
        daemon.live.shutdown = AsyncMock()
        daemon.codex.shutdown = AsyncMock()
        daemon.hydrogen.shutdown = AsyncMock()
        daemon.agy.shutdown = AsyncMock()
        daemon.tts.interrupt = AsyncMock()
        return daemon

    def test_controller_exposes_all_existing_and_new_controls(self) -> None:
        daemon = self._make_daemon()
        loop = _RecordingLoop()
        stop_event = threading.Event()
        dark_called = []
        icon_called = []

        ctrl = gideon_win._create_tray_controller(
            loop,  # type: ignore[arg-type]
            daemon,
            MagicMock(),
            stop_event,
            pystray_module=_FakePystray,
            dark_menu_fn=lambda: dark_called.append(True) or True,
            icon_builder_fn=lambda **kw: icon_called.append(kw) or Image.new("RGBA", (64, 64), (0, 0, 0, 255)),
        )

        self.assertTrue(ctrl["dark_menus_enabled"])
        self.assertEqual(len(dark_called), 1)
        self.assertEqual(len(icon_called), 1)
        self.assertEqual(icon_called[0]["size"], 64)
        self.assertEqual(icon_called[0]["icon_path"], gideon_win.ROOT / "icon.png")

        labels = [
            it.label()
            for it in ctrl["items"]
            if it is not _FakeMenu.SEPARATOR
        ]
        for expected in (
            "Voice Mode",
            "Live Model",
            "Live Voice",
            "Transcription (STT)",
            "Dictation Cleanup",
            "Providers & Models",
            "HUD & Circle-and-Ask",
            "Audio & Behavior",
            "Health Check (Quick)",
            "Sync Dynamic Island Lyrics",
            "Folders & Config",
            "Unload Engines (Bye Bye)",
            "Restart GIDEON",
            "Quit",
        ):
            self.assertIn(expected, labels, f"Missing tray menu control: {expected}")
        self.assertNotIn("Optional Services", labels)

        # Verify radio submenus contain expected options.
        hud_labels = [it.label() for it in ctrl["callbacks"]["hud_style_items"]]
        self.assertEqual(hud_labels, ["Top Pill", "Top Pill + Bottom Dictation"])
        stt_labels = [it.label() for it in ctrl["callbacks"]["stt_backend_items"]]
        self.assertIn("Gemini Batch (gemini-transcribe-1)", stt_labels)
        cleanup_labels = [
            it.label()
            for it in ctrl["callbacks"]["cleanup_items"]
            if it is not _FakeMenu.SEPARATOR
        ]
        self.assertIn("Off (Raw)", cleanup_labels)
        self.assertIn("Gemini — gemini-2.5-flash (Fast)", cleanup_labels)
        self.assertIn("Gemini — gemma-4-31b-it", cleanup_labels)
        self.assertIn("Groq — qwen/qwen3-32b", cleanup_labels)
        self.assertIn("Edit Cleanup Prompt & Vocabulary...", cleanup_labels)
        self.assertNotIn("Local (Ollama)", cleanup_labels)
        voice_labels = [it.label() for it in ctrl["callbacks"]["voice_items"]]
        self.assertEqual(tuple(voice_labels), gideon_win.LIVE_VOICES)

        # Verify existing Voice Mode & Live Voice callbacks marshal through the loop.
        ctrl["callbacks"]["toggle_voice_mode"]()
        self.assertEqual(daemon.voice_mode, "classic")
        self.assertGreaterEqual(len(loop.scheduled), 1)

        target_voice = gideon_win.LIVE_VOICES[2]
        next(it for it in ctrl["callbacks"]["voice_items"] if it.label() == target_voice).action()
        self.assertEqual(daemon.live.voice, target_voice)

        # Verify Quit sets stop_event and stops the tray icon.
        ctrl["callbacks"]["quit"]()
        self.assertTrue(stop_event.is_set())
        self.assertTrue(ctrl["tray"].stopped)

    def test_quick_health_runs_off_caller_thread_and_writes_redacted_answer_state(self) -> None:
        daemon = self._make_daemon()
        daemon._launch_answer_view_if_enabled = MagicMock(return_value=None)  # type: ignore[method-assign]
        caller_tid = threading.get_ident()
        worker_tid: list[int] = []
        written_payloads: list[dict[str, Any]] = []
        secret = "gsk_TRAY_HEALTH_SECRET_123456789"

        def fake_health_runner() -> dict[str, Any]:
            worker_tid.append(threading.get_ident())
            return tray_menu_win.run_quick_health_summary(
                doctor_runner=lambda **_kw: {
                    "ok": True,
                    "quick": True,
                    "elapsed_ms": 88.2,
                    "summary": {"ok": 2, "slow": 0, "rate_limited": 0, "warn": 0, "failed": 0, "skipped": 1},
                    "checks": [
                        {"id": "mic", "target": "Microphone", "status": "ok", "status_label": "OK", "latency_ms": 11.0, "detail": "Ready"},
                        {"id": "groq", "target": "Groq", "status": "ok", "status_label": "OK", "latency_ms": 34.0, "detail": f"token {secret}"},
                    ],
                },
                extra_secrets=[secret],
            )

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "answer_view.json"

            def writer(payload: dict[str, Any]) -> Path:
                written_payloads.append(dict(payload))
                return answer_view_win.write_answer_state(payload, path=state_path)

            ctrl = gideon_win._create_tray_controller(
                _RecordingLoop(),  # type: ignore[arg-type]
                daemon,
                MagicMock(),
                threading.Event(),
                pystray_module=_FakePystray,
                health_runner=fake_health_runner,
                answer_state_writer=writer,
                dark_menu_fn=lambda: False,
                icon_builder_fn=lambda **_kw: Image.new("RGBA", (64, 64), (0, 0, 0, 255)),
            )

            ctrl["callbacks"]["quick_health_check"]()
            worker = ctrl["last_health_thread"][0]
            self.assertIsNotNone(worker)
            worker.join(timeout=5.0)
            self.assertFalse(worker.is_alive())

            self.assertEqual(len(worker_tid), 1)
            self.assertNotEqual(worker_tid[0], caller_tid, "Quick health must run off caller thread")
            self.assertEqual(len(written_payloads), 1)
            daemon._launch_answer_view_if_enabled.assert_called_once_with(force=True)

            raw_json = state_path.read_text(encoding="utf-8")
            self.assertNotIn(secret, raw_json)
            self.assertIn("[REDACTED]", raw_json)
            valid, warnings, doc = answer_view_win.validate_answer_payload(written_payloads[0])
            self.assertTrue(valid, f"Invalid health Answer View payload: {warnings}")
            self.assertEqual(doc.title, "Quick Health Check")

    def test_hud_style_and_dictation_cleanup_update_daemon_via_event_loop(self) -> None:
        daemon = self._make_daemon()
        loop = _RecordingLoop()
        ctrl = gideon_win._create_tray_controller(
            loop,  # type: ignore[arg-type]
            daemon,
            MagicMock(),
            threading.Event(),
            pystray_module=_FakePystray,
            dark_menu_fn=lambda: False,
            icon_builder_fn=lambda **_kw: Image.new("RGBA", (64, 64), (0, 0, 0, 255)),
        )

        compact_item = next(it for it in ctrl["callbacks"]["hud_style_items"] if it.label() == "Top Pill + Bottom Dictation")
        plasma_item = next(it for it in ctrl["callbacks"]["hud_style_items"] if it.label() == "Top Pill")
        self.assertTrue(plasma_item.is_checked())
        compact_item.action()
        self.assertEqual(daemon.bus.hud_style, "compact_bottom")
        self.assertTrue(compact_item.is_checked())
        self.assertFalse(plasma_item.is_checked())

        cleanup_action_items = [
            it for it in ctrl["callbacks"]["cleanup_items"] if it is not _FakeMenu.SEPARATOR
        ]
        cloud_item = next(it for it in cleanup_action_items if "gemini-2.5-flash" in it.label())
        auto_item = next(it for it in cleanup_action_items if it.label().startswith("Auto"))
        cloud_item.action()
        self.assertEqual(daemon.dictation_cleanup_mode, "cloud")
        self.assertEqual(daemon.dictation_cleanup_model, "gemini-2.5-flash")
        self.assertTrue(daemon._dictation_cleanup_mode_explicit)
        self.assertTrue(cloud_item.is_checked())

        auto_item.action()
        self.assertEqual(daemon.dictation_cleanup_mode, "auto")
        self.assertEqual(daemon.dictation_cleanup_model, "")
        self.assertTrue(auto_item.is_checked())
        self.assertGreaterEqual(len(loop.scheduled), 3)

    def test_gaming_mode_round_trip_sheds_ui_dismisses_and_restores_exact_prefs(self) -> None:
        daemon = self._make_daemon()
        daemon.hud_enabled = True
        daemon.bus.set_hud_style("plasma")
        daemon.dictation_cleanup_mode = "auto"
        daemon.answer_view_enabled = True
        daemon._answer_view_enabled_override = True

        fake_hud = MagicMock()
        fake_hud.poll.return_value = None
        fake_av = MagicMock()
        fake_av.poll.return_value = None
        daemon._hud_proc = fake_hud
        daemon._hud_pid = 1234
        daemon._answer_view_proc = fake_av
        relaunched = []
        daemon._hud_relaunch_fn = lambda: relaunched.append(daemon.bus.hud_style) or MagicMock()

        dismiss_calls = []

        async def fake_dismiss(*, play_clip: bool = True):
            dismiss_calls.append(play_clip)
            return {"intent": "dismiss"}

        daemon.handle_dismiss = fake_dismiss  # type: ignore[method-assign]

        loop = asyncio.new_event_loop()
        loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
        loop_thread.start()
        try:
            daemon._daemon_loop = loop
            ctrl = gideon_win._create_tray_controller(
                loop,
                daemon,
                MagicMock(),
                threading.Event(),
                pystray_module=_FakePystray,
                dark_menu_fn=lambda: False,
                icon_builder_fn=lambda **_kw: Image.new("RGBA", (64, 64), (0, 0, 0, 255)),
            )

            # Enter Gaming Mode.
            ctrl["callbacks"]["toggle_gaming_mode"]()
            deadline = time.monotonic() + 3.0
            while not daemon.gaming_mode.active and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(daemon.gaming_mode.active)
            self.assertFalse(daemon.hud_enabled)
            self.assertFalse(daemon.answer_view_enabled)
            self.assertEqual(daemon.dictation_cleanup_mode, "off")
            fake_hud.terminate.assert_called_once()
            fake_av.terminate.assert_called_once()
            self.assertIsNone(daemon._hud_proc)
            self.assertIsNone(daemon._answer_view_proc)

            # Wait briefly for scheduled handle_dismiss(play_clip=False).
            deadline = time.monotonic() + 3.0
            while not dismiss_calls and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(dismiss_calls, [False])

            # Dictation & Answer View suppression checks while active.
            self.assertFalse(daemon._effective_answer_view_enabled())
            self.assertTrue(daemon.gaming_mode.status()["dictation_active"])
            self.assertTrue(daemon.gaming_mode.status()["hotkeys_active"])

            # Exit Gaming Mode restores exact prior HUD style, cleanup mode ("auto"), and HUD enabled.
            ctrl["callbacks"]["toggle_gaming_mode"]()
            deadline = time.monotonic() + 3.0
            while daemon.gaming_mode.active and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(daemon.gaming_mode.active)
            self.assertTrue(daemon.hud_enabled)
            self.assertEqual(daemon.bus.hud_style, "plasma")
            self.assertEqual(daemon.dictation_cleanup_mode, "auto")
            self.assertTrue(daemon.answer_view_enabled)
            self.assertEqual(relaunched, ["plasma"])
        finally:
            loop.call_soon_threadsafe(loop.stop)
            loop_thread.join(timeout=3.0)
            loop.close()

    def test_restart_triggers_clean_restart_and_stops_icon_only_on_success(self) -> None:
        daemon = self._make_daemon()
        stop_event = threading.Event()
        calls = []

        def ok_restart(evt, *, manage_script):
            calls.append(manage_script)
            evt.set()
            return {"ok": True, "stop_signaled": True, "pid": 777}

        ctrl = gideon_win._create_tray_controller(
            _RecordingLoop(),  # type: ignore[arg-type]
            daemon,
            MagicMock(),
            stop_event,
            pystray_module=_FakePystray,
            restart_fn=ok_restart,
            dark_menu_fn=lambda: False,
            icon_builder_fn=lambda **_kw: Image.new("RGBA", (64, 64), (0, 0, 0, 255)),
        )
        ctrl["callbacks"]["restart_gideon"]()
        self.assertEqual(calls, [gideon_win.ROOT / "manage_gideon.ps1"])
        self.assertTrue(stop_event.is_set())
        self.assertTrue(ctrl["tray"].stopped)

        # Failed restart must NOT stop the tray icon or signal stop_event.
        stop_event2 = threading.Event()
        ctrl2 = gideon_win._create_tray_controller(
            _RecordingLoop(),  # type: ignore[arg-type]
            daemon,
            MagicMock(),
            stop_event2,
            pystray_module=_FakePystray,
            restart_fn=lambda _evt, **_kw: {"ok": False, "error": "boom"},
            dark_menu_fn=lambda: False,
            icon_builder_fn=lambda **_kw: Image.new("RGBA", (64, 64), (0, 0, 0, 255)),
        )
        ctrl2["callbacks"]["restart_gideon"]()
        self.assertFalse(stop_event2.is_set())
        self.assertFalse(ctrl2["tray"].stopped)

    def test_providers_and_optional_services_submenus_never_leak_secrets(self) -> None:
        fake_env = {
            "GEMINI_API_KEY": "AIzaSyTRAY_NEVER_LEAK_GEMINI_999999",
            "GROQ_API_KEY": "gsk_TRAY_NEVER_LEAK_GROQ_88888888",
            "FISH_API_KEY": "fish_tray_never_leak_7777777777",
            "GIDEON_DICTATION_CLEANUP_API_KEY": "sk-proj-TRAY_NEVER_LEAK_CLEANUP_6666",
            "OPENAI_API_KEY": "sk-TRAY_NEVER_LEAK_OPENAI_5555555",
        }
        daemon = self._make_daemon()
        with patch.dict(os.environ, fake_env, clear=False):
            ctrl = gideon_win._create_tray_controller(
                _RecordingLoop(),  # type: ignore[arg-type]
                daemon,
                MagicMock(),
                threading.Event(),
                pystray_module=_FakePystray,
                optional_services_fn=lambda daemon=None, root=None: [
                    {"id": "codex", "label": "Codex CLI", "installed": True, "warm": True, "detail": "Warm (exits in 25s)"},
                ],
                dark_menu_fn=lambda: False,
                icon_builder_fn=lambda **_kw: Image.new("RGBA", (64, 64), (0, 0, 0, 255)),
            )

            provider_items = ctrl["callbacks"]["build_provider_items"]()
            # 6 core provider roles + Circle Vision + Web Search
            self.assertEqual(len(provider_items), len(tray_menu_win.PROVIDER_ROLES) + 2)
            all_labels: list[str] = []
            for pitem in provider_items:
                all_labels.append(pitem.label())
                for sub in pitem.action.items:
                    if sub is not _FakeMenu.SEPARATOR:
                        all_labels.append(sub.label())

            joined = "\n".join(all_labels)
            self.assertIn("present", joined)
            for val in fake_env.values():
                self.assertNotIn(val, joined)
                self.assertNotIn(val[:10], joined)
                self.assertNotIn(val[-8:], joined)

            svc_items = ctrl["callbacks"]["build_optional_service_items"]()
            self.assertEqual([it.label() for it in svc_items], ["Codex CLI — Warm (exits in 25s)"])
            self.assertFalse(svc_items[0].enabled)

    def test_providers_submenu_items_are_interactive_and_update_daemon(self) -> None:
        daemon = self._make_daemon()
        daemon.stt.backend = "auto"
        daemon.dictation_cleanup_mode = "off"
        daemon.voice_mode = "live"
        loop = _RecordingLoop()

        ctrl = gideon_win._create_tray_controller(
            loop,  # type: ignore[arg-type]
            daemon,
            MagicMock(),
            threading.Event(),
            pystray_module=_FakePystray,
            provider_roles_fn=lambda active_overrides=None: tray_menu_win.inspect_provider_roles(
                environ={"GROQ_API_KEY": "gsk_TEST_KEY_00000000000"},
                active_overrides=active_overrides,
                gemini_key_count=4,
            ),
            dark_menu_fn=lambda: False,
            icon_builder_fn=lambda **_kw: Image.new("RGBA", (64, 64), (0, 0, 0, 255)),
        )

        provider_items = ctrl["callbacks"]["build_provider_items"]()
        stt_menu = next(it for it in provider_items if it.label().startswith("Transcription:"))
        stt_actions = [sub for sub in stt_menu.action.items if sub is not _FakeMenu.SEPARATOR and sub.enabled]
        groq_item = next(it for it in stt_actions if it.label().startswith("Groq Whisper"))
        batch_item = next(it for it in stt_actions if "gemini-transcribe-1" in it.label())
        live_item = next(it for it in stt_actions if it.label().startswith("Gemini Live"))
        auto_item = next(it for it in stt_actions if it.label().startswith("Auto"))
        self.assertTrue(auto_item.is_checked())
        batch_item.action()
        self.assertEqual(daemon.stt.backend, "gemini_batch")
        self.assertTrue(batch_item.is_checked())
        groq_item.action()
        self.assertEqual(daemon.stt.backend, "groq")
        self.assertTrue(groq_item.is_checked())
        live_item.action()
        self.assertEqual(daemon.stt.backend, "live")
        self.assertTrue(live_item.is_checked())

        cleanup_menu = next(it for it in provider_items if it.label().startswith("Dictation Cleanup:"))
        cleanup_actions = [sub for sub in cleanup_menu.action.items if sub is not _FakeMenu.SEPARATOR and sub.enabled]
        cloud_item = next(it for it in cleanup_actions if "gemma-4-31b-it" in it.label())
        cloud_item.action()
        self.assertEqual(daemon.dictation_cleanup_mode, "cloud")
        self.assertEqual(daemon.dictation_cleanup_model, "gemma-4-31b-it")
        self.assertTrue(cloud_item.is_checked())

        router_menu = next(it for it in provider_items if it.label().startswith("Routing:"))
        router_actions = [sub for sub in router_menu.action.items if sub is not _FakeMenu.SEPARATOR and sub.enabled]
        d1_item = next(it for it in router_actions if it.label() == "gemini-decision-1")
        d1_item.action()
        self.assertEqual(daemon.decision.preferred_model, "gemini-decision-1")

        vision_menu = next(it for it in provider_items if it.label().startswith("Circle Vision:"))
        vision_actions = [sub for sub in vision_menu.action.items if sub is not _FakeMenu.SEPARATOR and sub.enabled]
        helium_vis = next(it for it in vision_actions if "gemini-helium" in it.label())
        helium_vis.action()
        self.assertEqual(daemon._circle_vision_model, "gemini-helium")
        codex_vis = next(it for it in vision_actions if it.label().startswith("Codex"))
        codex_vis.action()
        self.assertEqual(daemon._circle_vision_model, "codex")

        ws_menu = next(it for it in provider_items if it.label().startswith("Web Search:"))
        ws_actions = [sub for sub in ws_menu.action.items if sub is not _FakeMenu.SEPARATOR and sub.enabled]
        gem_ws = next(it for it in ws_actions if it.label().startswith("Gemini"))
        gem_ws.action()
        self.assertEqual(daemon._web_search_backend, "gemini")

        live_menu = next(it for it in provider_items if it.label().startswith("Live Voice:"))
        live_actions = [sub for sub in live_menu.action.items if sub is not _FakeMenu.SEPARATOR and sub.enabled]
        classic_item = next(it for it in live_actions if it.label().startswith("Classic"))
        classic_item.action()
        self.assertEqual(daemon.voice_mode, "classic")
        self.assertTrue(classic_item.is_checked())

        # Verify _collect_tray_provider_overrides includes stt_backend, voice_mode, cleanup_mode.
        ov = gideon_win._collect_tray_provider_overrides(daemon)
        self.assertEqual(ov["stt_backend"], "live")
        self.assertEqual(ov["voice_mode"], "classic")
        self.assertEqual(ov["cleanup_mode"], "cloud")


if __name__ == "__main__":
    unittest.main()
