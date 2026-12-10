import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
