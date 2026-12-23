import asyncio
import base64
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engines_win
import gideon_win


class _Bus:
    def __init__(self) -> None:
        self.states = []

    def set_state(self, state, detail="") -> None:
        self.states.append(state)


class _TTS:
    def __init__(self) -> None:
        self.queued: list[str] = []

    async def prewarm_ws(self) -> None:
        pass

    def queue_sentence(self, s: str) -> None:
        self.queued.append(s)


class TestBoundedHydrogenFallbackAndDiagnostics(unittest.TestCase):
    def test_default_initial_budget_is_5_to_6_seconds_and_log_rotates(self):
        self.assertGreaterEqual(engines_win.DEFAULT_HYDROGEN_INITIAL_TIMEOUT_S, 5.0)
        self.assertLessEqual(engines_win.DEFAULT_HYDROGEN_INITIAL_TIMEOUT_S, 6.0)
        root_handlers = logging.getLogger().handlers
        self.assertTrue(
            any(isinstance(h, RotatingFileHandler) and h.maxBytes > 0 and h.backupCount >= 1 for h in root_handlers),
            f"Expected RotatingFileHandler on root logger, got {root_handlers!r}",
        )

    def test_shared_initial_budget_across_keys_bounds_total_wait_and_preserves_cooldown(self):
        calls: list[str] = []

        class _SlowStreamResp:
            def __init__(self, key: str, delay_s: float, status_code: int = 503):
                self.status_code = status_code
                self.headers = {}
                self._key = key
                self._delay_s = delay_s

            async def __aenter__(self):
                await asyncio.sleep(self._delay_s)
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aread(self):
                return b'{"error":{"message":"unavailable"}}'

            async def aiter_lines(self):
                if False:
                    yield ""

        class _Client:
            def stream(self, method, url, headers=None, json=None, timeout=None):
                key = (headers or {}).get("x-goog-api-key", "")
                calls.append(key)
                # Key 1 fails with 503 after 0.15s; Key 2 hangs for 2.0s (beyond 0.45s shared budget)
                delay = 0.15 if len(calls) == 1 else 2.0
                return _SlowStreamResp(key, delay_s=delay, status_code=503)

        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            api_keys=("secret-key-one", "secret-key-two"),
            initial_timeout_s=0.45,
            stream_timeout_s=2.0,
            client=_Client(),
        )

        t0 = time.monotonic()
        with self.assertRaises(engines_win.HydrogenUnavailableError):
            asyncio.run(eng.send_prompt("Hello?", speak=False))
        elapsed = time.monotonic() - t0

        self.assertEqual(calls, ["secret-key-one", "secret-key-two"])
        self.assertLess(elapsed, 0.85)
        self.assertGreater(eng._cooldown_until.get("secret-key-one", 0.0), time.monotonic())
        self.assertGreater(eng._cooldown_until.get("secret-key-two", 0.0), time.monotonic())
        self.assertEqual(eng.last_call_meta.get("attempts"), 2)
        self.assertEqual(eng.last_call_meta.get("error"), "InitialTimeout")

    def test_thought_only_timeout_does_not_count_as_visible_output(self):
        class _ThoughtThenHangResp:
            status_code = 200
            headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aiter_lines(self):
                chunk = json.dumps({"candidates": [{"content": {"parts": [{"text": "Internal thought", "thought": True}]}}]})
                yield f"data: {chunk}"
                await asyncio.sleep(2.0)

        class _Client:
            def __init__(self):
                self.calls = 0

            def stream(self, method, url, headers=None, json=None, timeout=None):
                self.calls += 1
                return _ThoughtThenHangResp()

        client = _Client()
        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            api_keys=("k1", "k2"),
            initial_timeout_s=0.35,
            stream_timeout_s=2.0,
            client=client,
        )
        with self.assertRaises(engines_win.HydrogenUnavailableError):
            asyncio.run(eng.send_prompt("Hi", speak=False))
        # Key 1 consumed the full 0.35s initial budget, so Key 2 should not even be started
        self.assertEqual(client.calls, 1)

    def test_no_fallback_after_spoken_or_visible_partial_response(self):
        class _PartialThenDropResp:
            status_code = 200
            headers = {}

            def __init__(self, first_text: str):
                self._first_text = first_text

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aiter_lines(self):
                c1 = json.dumps({"candidates": [{"content": {"parts": [{"text": self._first_text}]}}]})
                yield f"data: {c1}"
                raise httpx.ReadTimeout("stream dropped mid-reply")

        class _Client:
            def __init__(self, first_text: str):
                self.calls = 0
                self._first_text = first_text

            def stream(self, method, url, headers=None, json=None, timeout=None):
                self.calls += 1
                return _PartialThenDropResp(self._first_text)

        # Case 1: spoken partial response on _dispatch_to_hydrogen -> no retry on k2 and no Codex fallback
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        tts = _TTS()
        client_spoken = _Client("First sentence.")
        daemon.hydrogen = engines_win.WinGeminiAPIEngine(
            daemon.bus, tts, api_keys=("k1", "k2"), client=client_spoken
        )
        daemon.codex.send_prompt = AsyncMock(return_value="Codex should not run")

        engine, reply = asyncio.run(daemon._dispatch_to_hydrogen("Explain orbits"))
        self.assertEqual(client_spoken.calls, 1)
        self.assertEqual(engine, "hydrogen")
        self.assertEqual(reply, "First sentence.")
        self.assertTrue(daemon.hydrogen.last_call_meta.get("partial"))
        daemon.codex.send_prompt.assert_not_awaited()

        # Case 2: visible partial text without sentence punctuation (speak=False) -> still no fallback
        client_vis = _Client("Partial clause without period")
        eng_vis = engines_win.WinGeminiAPIEngine(
            _Bus(), _TTS(), api_keys=("k1", "k2"), client=client_vis
        )
        out = asyncio.run(eng_vis.send_prompt("Tell me", speak=False))
        self.assertEqual(client_vis.calls, 1)
        self.assertEqual(out, "Partial clause without period")
        self.assertTrue(eng_vis.last_call_meta.get("partial"))

    def test_conversation_and_web_search_route_directly_to_codex_without_hydrogen(self):
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.hydrogen.send_prompt = AsyncMock(side_effect=AssertionError("Hydrogen must not be called"))
        daemon.codex.send_prompt = AsyncMock(return_value="Quick answer.")

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon.decision.classify = MagicMock(return_value=("conversation", 0.95, {}))
                r_conv = asyncio.run(daemon.handle_utterance("What is 2 plus 2?"))
                self.assertEqual(r_conv["engine"], "codex")
                self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))
                daemon.hydrogen.send_prompt.assert_not_awaited()

                daemon.codex.send_prompt.reset_mock()
                daemon.decision.classify = MagicMock(return_value=("web_search", 0.95, {}))
                r_web = asyncio.run(daemon.handle_utterance("Current weather in Tokyo"))
                self.assertEqual(r_web["engine"], "codex")
                self.assertIsNone(daemon.codex.send_prompt.await_args.kwargs.get("effort"))
                daemon.hydrogen.send_prompt.assert_not_awaited()
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_turn_diagnostics_bounded_and_safe_error_recovery_no_spoken_traceback(self):
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        spoken: list[str] = []
        daemon._say = lambda msg: spoken.append(msg)

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            orig_max = gideon_win.MAX_RECENT_TURNS
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                gideon_win.MAX_RECENT_TURNS = 5

                # 1. Codex-primary turns record requested/actual backend="codex" cleanly
                daemon.hydrogen.send_prompt = AsyncMock(side_effect=AssertionError("Hydrogen must not be called"))
                daemon.codex.send_prompt = AsyncMock(return_value="Four.")
                daemon.decision.classify = MagicMock(return_value=("conversation", 0.91, {}))

                for i in range(6):
                    asyncio.run(daemon.handle_utterance(f"Turn {i}", stt_duration_s=0.42, source="voice"))

                # 2. Unhandled exception inside turn recovers cleanly with no spoken traceback
                daemon.decision.classify = MagicMock(
                    side_effect=RuntimeError('Traceback (most recent call last):\n  File "C:\\secret\\bad.py", line 9\nboom')
                )
                err_res = asyncio.run(daemon.handle_utterance("Crash cleanly", stt_duration_s=0.31, source="voice"))
                self.assertEqual(err_res["handled_by"], "error")
                self.assertEqual(daemon.bus.state, "idle")
                self.assertTrue(spoken)
                self.assertNotIn("Traceback", spoken[-1])
                self.assertNotIn("C:\\", spoken[-1])

                turns_file = Path(tmpdir) / "turns.jsonl"
                self.assertTrue(turns_file.is_file())
                raw_text = turns_file.read_text(encoding="utf-8")
                lines = [json.loads(ln) for ln in raw_text.splitlines() if ln.strip()]
                self.assertEqual(len(lines), 5)  # bounded to MAX_RECENT_TURNS=5
                self.assertEqual(lines[-2]["requested_backend"], "codex")
                self.assertEqual(lines[-2]["actual_backend"], "codex")
                self.assertIsNone(lines[-2]["fallback_reason"])
                self.assertEqual(lines[-2]["stt_duration_s"], 0.42)
                self.assertEqual(lines[-2]["outcome"], "ok")
                self.assertEqual(lines[-1]["outcome"], "error")
                self.assertIn("RuntimeError", lines[-1]["execution_status"])
            finally:
                gideon_win.LOG_DIR = orig_log_dir
                gideon_win.MAX_RECENT_TURNS = orig_max


class TestHydrogenEphemeralInlineImages(unittest.TestCase):
    @staticmethod
    def _ok_stream_client(captured_payloads: list[dict], reply_text: str = "Looks like a sine wave."):
        class _OkResp:
            status_code = 200
            headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aiter_lines(self):
                chunk = json.dumps({"candidates": [{"content": {"parts": [{"text": reply_text}]}}]})
                yield f"data: {chunk}"

        class _Client:
            def stream(self, method, url, headers=None, json=None, timeout=None):
                captured_payloads.append(json)
                return _OkResp()

        return _Client()

    def test_image_bytes_and_ask_with_ephemeral_image_send_exact_inline_data_without_disk_writes(self):
        fake_png = b"\x89PNG\r\n\x1a\nFAKE_SECRET_CROP_BYTES_12345"
        expected_b64 = base64.b64encode(fake_png).decode("ascii")
        captured: list[dict] = []
        tts = _TTS()
        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            tts,
            api_keys=("k1",),
            client=self._ok_stream_client(captured, "That's a parabola."),
        )

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(Path, "write_bytes", side_effect=AssertionError("Must not write bytes to disk")),
            patch.object(Path, "write_text", side_effect=AssertionError("Must not write text to disk")),
            self.assertLogs("gideon.win.engines", level="DEBUG") as log_cm,
        ):
            before_files = list(Path(tmpdir).iterdir())
            reply = asyncio.run(
                eng.ask_with_ephemeral_image("What curve is this?", fake_png, mime_type="image/png")
            )
            after_files = list(Path(tmpdir).iterdir())

        self.assertEqual(reply, "That's a parabola.")
        self.assertEqual(before_files, [])
        self.assertEqual(after_files, [])
        self.assertEqual(tts.queued, [])
        self.assertEqual(eng._history, [])  # stateless=True by default
        self.assertEqual(len(captured), 1)
        parts = captured[0]["contents"][0]["parts"]
        self.assertEqual(parts[0], {"text": "What curve is this?"})
        self.assertEqual(
            parts[1],
            {"inlineData": {"mimeType": "image/png", "data": expected_b64}},
        )

        joined_logs = "\n".join(log_cm.output)
        self.assertIn(f"image/png:{len(fake_png)}B", joined_logs)
        self.assertNotIn(expected_b64, joined_logs)
        self.assertNotIn("FAKE_SECRET_CROP_BYTES_12345", joined_logs)
        self.assertNotIn(expected_b64, json.dumps(eng.last_call_meta))

    def test_inline_images_multiple_and_skips_empty_payloads(self):
        img_a = b"PNG_ONE"
        img_b = b"WEBP_TWO"
        captured: list[dict] = []
        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            api_keys=("k1",),
            client=self._ok_stream_client(captured, "Two images received."),
        )

        reply = asyncio.run(
            eng.send_prompt(
                "Compare these",
                speak=False,
                stateless=True,
                image_bytes=b"",
                inline_images=[(img_a, "image/png"), (b"", "image/jpeg"), (img_b, "image/webp")],
            )
        )
        self.assertEqual(reply, "Two images received.")
        parts = captured[0]["contents"][0]["parts"]
        self.assertEqual(len(parts), 3)
        self.assertEqual(
            parts[1],
            {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(img_a).decode("ascii")}},
        )
        self.assertEqual(
            parts[2],
            {"inlineData": {"mimeType": "image/webp", "data": base64.b64encode(img_b).decode("ascii")}},
        )

    def test_existing_image_paths_unchanged(self):
        raw_jpg = b"\xff\xd8\xff\xe0FAKEJPEG"
        expected_b64 = base64.b64encode(raw_jpg).decode("ascii")
        captured: list[dict] = []
        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            api_keys=("k1",),
            client=self._ok_stream_client(captured, "Got the jpeg."),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "shot.jpg"
            img_path.write_bytes(raw_jpg)
            reply = asyncio.run(
                eng.send_prompt("Describe this", speak=False, image_paths=[str(img_path)])
            )

        self.assertEqual(reply, "Got the jpeg.")
        parts = captured[0]["contents"][0]["parts"]
        self.assertEqual(parts[0], {"text": "Describe this"})
        self.assertEqual(
            parts[1],
            {"inlineData": {"mimeType": "image/jpeg", "data": expected_b64}},
        )
        # Non-stateless call still records screenshot marker in history
        self.assertEqual(eng._history[0]["parts"][0]["text"], "[Screenshot attached] Describe this")

    def test_cancel_event_aborts_precancelled_and_midstream_without_hanging_or_leaking_logs(self):
        secret_png = b"\x89PNG\r\n\x1a\nSENSITIVE_CANCEL_BYTES"
        secret_b64 = base64.b64encode(secret_png).decode("ascii")

        # 1. Pre-cancelled event never hits HTTP client
        class _NeverCallClient:
            def __init__(self):
                self.calls = 0

            def stream(self, *args, **kwargs):
                self.calls += 1
                raise AssertionError("HTTP client must not be called when pre-cancelled")

        never_client = _NeverCallClient()
        eng_pre = engines_win.WinGeminiAPIEngine(
            _Bus(), _TTS(), api_keys=("k1",), client=never_client
        )
        pre_ev = threading.Event()
        pre_ev.set()
        out_pre = asyncio.run(
            eng_pre.ask_with_ephemeral_image("Skip me", secret_png, cancel_event=pre_ev)
        )
        self.assertEqual(out_pre, "")
        self.assertEqual(never_client.calls, 0)
        self.assertEqual(eng_pre.last_call_meta.get("error"), "interrupted")

        # 2. Mid-stream cancel aborts promptly and closes stream context cleanly
        closed = {"flag": False}

        class _HangingResp:
            status_code = 200
            headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                closed["flag"] = True
                return False

            async def aiter_lines(self):
                await asyncio.sleep(5.0)
                yield ""

        class _HangClient:
            def __init__(self):
                self.calls = 0

            def stream(self, *args, **kwargs):
                self.calls += 1
                return _HangingResp()

        hang_client = _HangClient()
        eng_mid = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            api_keys=("k1", "k2"),
            initial_timeout_s=5.0,
            stream_timeout_s=5.0,
            client=hang_client,
        )
        cancel_ev = threading.Event()

        async def _run_cancel():
            timer = threading.Timer(0.08, cancel_ev.set)
            timer.start()
            try:
                t0 = time.monotonic()
                res = await eng_mid.ask_with_ephemeral_image(
                    "Explain this crop",
                    secret_png,
                    cancel_event=cancel_ev,
                )
                return res, time.monotonic() - t0
            finally:
                timer.cancel()

        with self.assertLogs("gideon.win.engines", level="DEBUG") as log_cm:
            out_mid, elapsed = asyncio.run(_run_cancel())

        self.assertEqual(out_mid, "")
        self.assertLess(elapsed, 0.8)
        self.assertTrue(closed["flag"])
        self.assertEqual(hang_client.calls, 1)  # must not retry on k2 after cancel
        self.assertEqual(eng_mid.last_call_meta.get("error"), "interrupted")

        joined_logs = "\n".join(log_cm.output)
        self.assertIn(f"image/png:{len(secret_png)}B", joined_logs)
        self.assertNotIn(secret_b64, joined_logs)
        self.assertNotIn("SENSITIVE_CANCEL_BYTES", joined_logs)


class TestAgentEnvSanitization(unittest.TestCase):
    def test_sanitized_agent_env_strips_secrets_and_preserves_basics(self):
        fake_env = {
            "PATH": r"C:\Windows\System32",
            "USERPROFILE": r"C:\Users\cat",
            "GEMINI_API_KEY": "gem-1",
            "GEMINI_API_KEYS": "gem-2,gem-3",
            "GROQ_API_KEY": "groq-1",
            "FISH_API_KEY": "fish-1",
            "OPENAI_API_KEY": "openai-1",
            "GIDEON_LASTFM_API_KEY": "lastfm-1",
            "GIDEON_LASTFM_USER": "cat",
            "GIDEON_DICTATION_CLEANUP_API_KEY": "dict-1",
            "GITHUB_TOKEN": "gh-1",
            "APP_SECRET_VALUE": "sec-1",
        }
        with patch.dict(engines_win.os.environ, fake_env, clear=True):
            cleaned = engines_win._sanitized_agent_env(extra={"CODEX_HOME": r"C:\codex"})
        self.assertEqual(cleaned["PATH"], r"C:\Windows\System32")
        self.assertEqual(cleaned["USERPROFILE"], r"C:\Users\cat")
        self.assertEqual(cleaned["CODEX_HOME"], r"C:\codex")
        for secret_key in (
            "GEMINI_API_KEY",
            "GEMINI_API_KEYS",
            "GROQ_API_KEY",
            "FISH_API_KEY",
            "OPENAI_API_KEY",
            "GIDEON_LASTFM_API_KEY",
            "GIDEON_LASTFM_USER",
            "GIDEON_DICTATION_CLEANUP_API_KEY",
            "GITHUB_TOKEN",
            "APP_SECRET_VALUE",
        ):
            self.assertNotIn(secret_key, cleaned)


class TestGemmaFallbackAndQuotaHygiene(unittest.TestCase):
    def test_default_fallback_chain_includes_gemma_4_31b_it(self):
        self.assertEqual(
            engines_win.DEFAULT_HYDROGEN_FALLBACK_MODELS,
            ("gemini-4-hydrogen", "gemini-2.5-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it"),
        )

    def test_gemma_payload_uses_minimal_thinking_preserves_system_instruction_and_omits_search(self):
        eng = engines_win.WinGeminiAPIEngine(_Bus(), _TTS(), api_keys=("k1",), client=MagicMock())
        payload = eng._build_payload_for_model(
            "gemma-4-31b-it",
            [{"text": "Hello Gemma"}],
            resolved_level="high",
            use_search=True,
            stateless=True,
        )
        self.assertIn("systemInstruction", payload)
        self.assertEqual(payload["generationConfig"], {"thinkingConfig": {"thinkingLevel": "minimal"}})
        self.assertNotIn("tools", payload)

    def test_gemma_skipped_when_use_search_true_and_reachable_when_false(self):
        called_urls: list[str] = []

        class _Resp:
            def __init__(self, status_code: int, text: str = ""):
                self.status_code = status_code
                self.headers = {}
                self._text = text

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aread(self):
                return b'{"error":{"message":"unavailable"}}'

            async def aiter_lines(self):
                if self._text:
                    chunk = json.dumps({"candidates": [{"content": {"parts": [{"text": self._text}]}}]})
                    yield f"data: {chunk}"

        class _Client:
            def stream(self, method, url, headers=None, json=None, timeout=None):
                called_urls.append(url)
                if "gemma-4-31b-it" in url:
                    return _Resp(200, "Gemma answered.")
                return _Resp(503)

        # 1. use_search=False falls all the way through to gemma-4-31b-it
        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            model="gemini-helium",
            fallback_models=("gemini-4-hydrogen", "gemini-2.5-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it"),
            api_keys=("k1", "k2"),
            client=_Client(),
        )
        res = asyncio.run(eng.ask_with_ephemeral_image_result("What is this?", b"PNGDATA"))
        self.assertEqual(res["text"], "Gemma answered.")
        self.assertEqual(res["model"], "gemma-4-31b-it")
        self.assertEqual(res["meta"]["model"], "gemma-4-31b-it")
        self.assertTrue(any("gemma-4-31b-it" in u for u in called_urls))

        # 2. use_search=True skips Gemma fallback automatically
        called_urls.clear()
        eng_search = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            model="gemini-helium",
            fallback_models=("gemini-4-hydrogen", "gemma-4-31b-it"),
            api_keys=("k1",),
            client=_Client(),
        )
        with self.assertRaises(engines_win.HydrogenUnavailableError):
            asyncio.run(eng_search.send_prompt("Latest news", speak=False, use_search=True))
        self.assertFalse(any("gemma-4-31b-it" in u for u in called_urls))

    def test_all_models_cooling_fails_fast_without_http_bypass(self):
        class _FailIfCalled:
            def stream(self, *args, **kwargs):
                raise AssertionError("Must not issue HTTP when all models are cooling")

        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            model="gemini-helium",
            fallback_models=("gemini-4-hydrogen", "gemma-4-31b-it"),
            api_keys=("k1", "k2"),
            client=_FailIfCalled(),
        )
        now = time.monotonic()
        for m in ("gemini-helium", "gemini-4-hydrogen", "gemma-4-31b-it"):
            eng._model_cooldown_until[m] = now + 120.0
        with self.assertRaises(engines_win.HydrogenUnavailableError) as ctx:
            asyncio.run(eng.send_prompt("Hi", speak=False))
        self.assertIn("all models cooling", str(ctx.exception))
        self.assertEqual(eng.last_call_meta["attempts"], 0)

    def test_final_fallback_reserves_budget_within_25s_total(self):
        seen_init_budgets: list[tuple[str, float]] = []

        class _Client:
            def stream(self, *args, **kwargs):
                raise AssertionError("unused")

        eng = engines_win.WinGeminiAPIEngine(
            _Bus(),
            _TTS(),
            model="gemini-helium",
            fallback_models=("gemini-4-hydrogen", "gemini-2.5-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it"),
            api_keys=("k1",),
            initial_timeout_s=5.5,
            stream_timeout_s=25.0,
            client=_Client(),
        )
        fake_now = [1000.0]

        async def _fake_stream_once(_key, url, _payload, **kw):
            model = url.split("/models/")[1].split(":")[0]
            budget = kw["initial_deadline"] - fake_now[0]
            seen_init_budgets.append((model, round(budget, 2)))
            if model == "gemma-4-31b-it":
                return "Gemma saved it.", False, None, True, fake_now[0] + 0.5
            fake_now[0] = kw["initial_deadline"]
            return "", False, "InitialTimeout", False, None

        with (
            patch.object(engines_win.time, "monotonic", side_effect=lambda: fake_now[0]),
            patch.object(eng, "_stream_once", side_effect=_fake_stream_once),
        ):
            out = asyncio.run(eng.send_prompt("Hello", speak=False))
        self.assertEqual(out, "Gemma saved it.")
        self.assertEqual(seen_init_budgets[-1][0], "gemma-4-31b-it")
        self.assertGreaterEqual(seen_init_budgets[-1][1], 4.5)

    def test_codex_quota_regex_excludes_generic_try_again(self):
        self.assertIsNone(engines_win._CODEX_QUOTA_RE.search("Temporary hiccup, please try again."))
        self.assertIsNotNone(engines_win._CODEX_QUOTA_RE.search("You have hit your usage limit."))
        self.assertIsNotNone(engines_win._CODEX_QUOTA_RE.search("HTTP 429 Too Many Requests"))
        self.assertIsNotNone(engines_win._CODEX_QUOTA_RE.search("Rate limit exceeded"))
        self.assertIsNotNone(engines_win._CODEX_QUOTA_RE.search("Insufficient quota remaining"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
