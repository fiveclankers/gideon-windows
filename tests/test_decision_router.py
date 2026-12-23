#!/usr/bin/env python3
"""Unit tests for the Gemini Decision 2 Tier-1 router (no real API calls)."""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

import decision_router
from decision_router import (
    DECISION_MODEL,
    GeminiDecisionDispatcher,
    _INTENT_INSTRUCTIONS,
    gemini_api_keys,
    load_intent_criteria,
    select_rest_gemini_keys,
)


def _response(payload: dict, status_code: int = 200, headers: dict | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = json.dumps(payload)
    resp.headers = dict(headers or {})
    resp.json.return_value = payload
    return resp


def _choice_answer(choice: str = "music_control", confidence: float = 0.99) -> dict:
    return {
        "answers": {
            "intent": {
                "type": "choice",
                "choice": choice,
                "confidence": confidence,
                "probabilities": {choice: confidence, "conversation": 1 - confidence},
            }
        },
        "usage": {"total_tokens": 115, "total_input_tokens": 115, "total_output_tokens": 0},
    }


class TestGeminiDecisionDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.client = MagicMock()
        self.dispatcher = GeminiDecisionDispatcher(api_keys=["test-key"], client=self.client)

    def test_choice_prediction_loads_windows_schema_and_caches(self):
        self.client.post.return_value = _response(_choice_answer())
        intent, confidence, probs = self.dispatcher.predict("pause the music")

        self.assertEqual(intent, "music_control")
        self.assertEqual(confidence, 0.99)
        self.assertEqual(probs["music_control"], 0.99)
        call = self.client.post.call_args.kwargs
        self.assertEqual(call["headers"]["x-goog-api-key"], "test-key")
        payload = call["json"]
        self.assertEqual(payload["model"], "gemini-decision-2")
        self.assertEqual(payload["input"], "pause the music")
        question = payload["questions"]["intent"]
        self.assertEqual(question["type"], "choice")
        self.assertEqual(len(question["criteria"]), 11)
        self.assertIn("music_control", question["criteria"])
        self.assertEqual(question["instructions"], _INTENT_INSTRUCTIONS)
        self.assertEqual(question["instructions"], "Pick the best intent for the voice command.")
        self.assertIn("shuffle", question["criteria"]["music_control"])
        self.assertEqual(self.dispatcher.peek_cached_intent("pause the music"), "music_control")
        self.assertIsNone(self.dispatcher.peek_cached_intent("something else"))

    def test_peek_cached_intent_expires(self):
        self.client.post.return_value = _response(_choice_answer())
        self.dispatcher.predict("pause")
        self.dispatcher._last_prediction = ("pause", "music_control", 0.99, 0.0)
        self.assertIsNone(self.dispatcher.peek_cached_intent("pause"))

    def test_429_rotates_keys_and_success_uses_next_key(self):
        client = MagicMock()
        client.post.side_effect = [
            _response({}, status_code=429),
            _response(_choice_answer()),
        ]
        dispatcher = GeminiDecisionDispatcher(api_keys=["key-a", "key-b"], client=client)
        intent, _confidence, _probs = dispatcher.predict("pause")
        self.assertEqual(intent, "music_control")
        headers = [call.kwargs["headers"]["x-goog-api-key"] for call in client.post.call_args_list]
        self.assertEqual(headers, ["key-a", "key-b"])

    def test_401_and_403_cool_bad_key_and_rotate_to_healthy_key(self):
        for bad_status in (401, 403):
            with self.subTest(status=bad_status):
                client = MagicMock()
                client.post.side_effect = [
                    _response({}, status_code=bad_status),
                    _response(_choice_answer()),
                ]
                dispatcher = GeminiDecisionDispatcher(api_keys=["bad-key", "good-key"], client=client)
                intent, _confidence, _probs = dispatcher.predict("pause")
                self.assertEqual(intent, "music_control")
                headers = [call.kwargs["headers"]["x-goog-api-key"] for call in client.post.call_args_list]
                self.assertEqual(headers, ["bad-key", "good-key"])
                self.assertGreater(dispatcher._cooldown_until.get("bad-key", 0.0), time.monotonic())
                self.assertNotIn("good-key", dispatcher._cooldown_until)

    def test_win_decision_router_honors_timeout_env_without_mutating_tier1_env(self):
        import decision_win

        with patch.dict(os.environ, {"GIDEON_DECISION_TIMEOUT_S": "4.25"}, clear=True):
            router = decision_win.WinDecisionRouter()
            self.assertAlmostEqual(router.timeout_s, 4.25)
            self.assertNotIn("GIDEON_TIER1_ROUTER", os.environ)

    def test_all_keys_429_falls_back_to_conversation(self):
        client = MagicMock()
        client.post.return_value = _response({}, status_code=429)
        dispatcher = GeminiDecisionDispatcher(api_keys=["key-a", "key-b"], client=client)
        intent, confidence, probs = dispatcher.predict("play some music")
        self.assertEqual((intent, confidence), ("conversation", 0.0))
        self.assertEqual(probs, {"conversation": 1.0})
        # 2 keys on gemini-decision-2 + 2 keys on gemini-decision-1 fallback
        self.assertEqual(client.post.call_count, 4)
        models = [call.kwargs["json"]["model"] for call in client.post.call_args_list]
        self.assertEqual(
            models,
            ["gemini-decision-2", "gemini-decision-2", "gemini-decision-1", "gemini-decision-1"],
        )
        self.assertEqual(dispatcher.fallback_count, 1)
        self.assertIsNone(dispatcher.peek_cached_intent("play some music"))

    def test_decision_2_falls_back_to_decision_1_on_404_and_429(self):
        # 1. HTTP 404 on gemini-decision-2 immediately falls back to gemini-decision-1 without cooling healthy keys
        client = MagicMock()
        client.post.side_effect = [
            _response({}, status_code=404),
            _response(_choice_answer("music_control", 0.97)),
            _response(_choice_answer("music_control", 0.98)),
        ]
        dispatcher = GeminiDecisionDispatcher(api_keys=["key-a", "key-b"], client=client)
        with patch.object(decision_router.time, "monotonic", return_value=1000.0):
            intent, _conf, _probs = dispatcher.predict("pause")
            self.assertEqual(intent, "music_control")
            self.assertEqual(dispatcher.last_model_used, "gemini-decision-1")
            self.assertEqual(dispatcher._cooldown_until.get("key-a", 0.0), 0.0)
            self.assertGreater(dispatcher._model_cooldown_until.get("gemini-decision-2", 0.0), 1000.0)
            # Next turn skips cooled gemini-decision-2 and goes straight to gemini-decision-1
            self.assertEqual(dispatcher.predict("pause again")[0], "music_control")
        models = [call.kwargs["json"]["model"] for call in client.post.call_args_list]
        self.assertEqual(models, ["gemini-decision-2", "gemini-decision-1", "gemini-decision-1"])
        keys = [call.kwargs["headers"]["x-goog-api-key"] for call in client.post.call_args_list]
        self.assertEqual(keys, ["key-a", "key-b", "key-a"])

        # 2. HTTP 429 on gemini-decision-2 for all keys still tries gemini-decision-1 on the same keys
        client2 = MagicMock()
        client2.post.side_effect = [
            _response({}, status_code=429),
            _response({}, status_code=429),
            _response(_choice_answer("music_control", 0.96)),
        ]
        dispatcher2 = GeminiDecisionDispatcher(api_keys=["key-a", "key-b"], client=client2)
        with patch.object(decision_router.time, "monotonic", return_value=2000.0):
            self.assertEqual(dispatcher2.predict("pause")[0], "music_control")
            self.assertEqual(dispatcher2.last_model_used, "gemini-decision-1")
        models2 = [call.kwargs["json"]["model"] for call in client2.post.call_args_list]
        self.assertEqual(models2, ["gemini-decision-2", "gemini-decision-2", "gemini-decision-1"])

    def test_timeout_and_missing_key_fall_back_to_conversation(self):
        self.client.post.side_effect = httpx.TimeoutException("timed out")
        intent, confidence, probs = self.dispatcher.predict("play")
        self.assertEqual((intent, confidence), ("conversation", 0.0))
        self.assertEqual(probs, {"conversation": 1.0})

        no_key = GeminiDecisionDispatcher(api_keys=[], client=MagicMock())
        self.assertEqual(no_key.predict("play")[0], "conversation")
        self.assertEqual(no_key.fallback_count, 1)

    def test_browser_step_payload_is_multimodal_and_single_pass(self):
        client = MagicMock()
        answers = {
            "answers": {
                "candidate_action": {
                    "type": "choice",
                    "choice": "click_search",
                    "confidence": 0.95,
                    "probabilities": {"click_search": 0.95, "close_modal": 0.05},
                },
                "has_blocking_modal": {"type": "noul", "noul": 0.07, "confidence": 0.93},
                "goal_complete": {"type": "noul", "noul": 0.12, "confidence": 0.88},
            },
            "usage": {"total_tokens": 220},
        }
        client.post.return_value = _response(answers)
        dispatcher = GeminiDecisionDispatcher(api_keys=["test-key"], client=client)
        png = b"\x89PNG\r\n\x1a\n-fake-png"
        result = dispatcher.decide_browser_step(
            "find the order status",
            "<button id='search'>Search</button>",
            {"click_search": "Click the search button", "close_modal": "Dismiss the modal"},
            screenshot_png_bytes=png,
        )

        payload = client.post.call_args.kwargs["json"]
        self.assertEqual(client.post.call_count, 1)
        blocks = payload["input"]
        self.assertEqual([b["type"] for b in blocks], ["text", "image"])
        self.assertIn("find the order status", blocks[0]["text"])
        self.assertIn("<button id='search'>", blocks[0]["text"])
        self.assertEqual(blocks[1]["mime_type"], "image/png")
        self.assertEqual(base64.b64decode(blocks[1]["data"]), png)
        questions = payload["questions"]
        self.assertEqual(set(questions), {"candidate_action", "has_blocking_modal", "goal_complete"})
        self.assertEqual(questions["candidate_action"]["type"], "choice")
        self.assertEqual(set(questions["candidate_action"]["criteria"]), {"click_search", "close_modal"})
        self.assertEqual(questions["has_blocking_modal"]["type"], "noul")
        self.assertEqual(questions["goal_complete"]["type"], "noul")
        self.assertEqual(result["candidate_action"], "click_search")
        self.assertEqual(result["has_blocking_modal"], 0.07)
        self.assertEqual(result["goal_complete"], 0.12)
        self.assertEqual(result["usage"], {"total_tokens": 220})
        with self.assertRaises(ValueError):
            dispatcher.decide_browser_step("goal", "<div/>", {})


class TestKeyPoolCooldown(unittest.TestCase):
    """429 handling, cooldown rotation and pool status (no real network)."""

    def test_429_puts_key_in_62s_cooldown_and_next_turn_skips_it(self):
        client = MagicMock()
        client.post.side_effect = [
            _response({}, status_code=429),
            _response(_choice_answer()),
            _response(_choice_answer()),
        ]
        dispatcher = GeminiDecisionDispatcher(api_keys=["key-a", "key-b"], client=client)
        with patch.object(decision_router.time, "monotonic", return_value=1000.0):
            self.assertEqual(dispatcher.predict("pause")[0], "music_control")
            self.assertEqual(dispatcher._rate_limit_strikes["key-a"], 1)
            self.assertAlmostEqual(dispatcher._cooldown_until["key-a"], 1062.0)
            # Second turn must never touch the cooling key again.
            self.assertEqual(dispatcher.predict("pause again")[0], "music_control")
        keys = [call.kwargs["headers"]["x-goog-api-key"] for call in client.post.call_args_list]
        self.assertEqual(keys, ["key-a", "key-b", "key-b"])

    def test_429_honours_and_clamps_retry_after_header(self):
        for header, expected in (("17", 17.0), ("1", 5.0), ("99999", 3600.0), ("garbage", 62.0)):
            client = MagicMock()
            client.post.return_value = _response({}, status_code=429, headers={"Retry-After": header})
            dispatcher = GeminiDecisionDispatcher(api_keys=["key-a"], client=client)
            with patch.object(decision_router.time, "monotonic", return_value=500.0):
                self.assertEqual(dispatcher.predict("pause")[0], "conversation")
            self.assertAlmostEqual(
                dispatcher._cooldown_until["key-a"], 500.0 + expected, msg=header
            )

    def test_consecutive_429s_escalate_and_200_resets_streak(self):
        client = MagicMock()
        client.post.return_value = _response({}, status_code=429)
        dispatcher = GeminiDecisionDispatcher(api_keys=["key-a"], client=client)
        now = 1000.0
        for strikes, expected in ((1, 62.0), (2, 180.0), (3, 600.0)):
            with patch.object(decision_router.time, "monotonic", return_value=now):
                self.assertEqual(dispatcher.predict("pause")[0], "conversation")
            self.assertEqual(dispatcher._rate_limit_strikes["key-a"], strikes)
            self.assertAlmostEqual(dispatcher._cooldown_until["key-a"], now + expected)
            now += expected + 1.0  # let the cooldown lapse before the next turn

        client.post.return_value = _response(_choice_answer())
        with patch.object(decision_router.time, "monotonic", return_value=now):
            self.assertEqual(dispatcher.predict("pause")[0], "music_control")
        self.assertEqual(dispatcher._rate_limit_strikes.get("key-a", 0), 0)
        self.assertNotIn("key-a", dispatcher._cooldown_until)

    def test_all_keys_cooling_down_skips_http_and_falls_back_immediately(self):
        client = MagicMock()
        client.post.return_value = _response({}, status_code=429)
        dispatcher = GeminiDecisionDispatcher(api_keys=["key-a", "key-b"], client=client)
        with patch.object(decision_router.time, "monotonic", return_value=1000.0):
            self.assertEqual(dispatcher.predict("pause")[0], "conversation")
            self.assertEqual(client.post.call_count, 4)
            self.assertEqual(dispatcher.key_pool_status()["available_keys"], 0)
            self.assertEqual(dispatcher.key_pool_status()["cooling_down_keys"], 2)
            # Second turn: no HTTP at all, straight to the safe conversation fallback.
            self.assertEqual(dispatcher.predict("play something")[0], "conversation")
        self.assertEqual(client.post.call_count, 4)
        self.assertEqual(dispatcher.fallback_count, 2)

    def test_key_pool_status_never_leaks_key_strings(self):
        dispatcher = GeminiDecisionDispatcher(
            api_keys=["secret-key-alpha", "secret-key-beta"], client=MagicMock()
        )
        status = dispatcher.key_pool_status()
        self.assertEqual(
            set(status),
            {"total_keys", "available_keys", "cooling_down_keys", "next_recovery_s"},
        )
        self.assertEqual(status["total_keys"], 2)
        self.assertEqual(status["available_keys"], 2)
        self.assertEqual(status["cooling_down_keys"], 0)
        self.assertEqual(status["next_recovery_s"], 0.0)
        blob = json.dumps(status) + repr(dispatcher)
        self.assertNotIn("secret-key", blob)
        self.assertNotIn("alpha", blob)
        self.assertNotIn("beta", blob)


class TestHotReloadKeysFile(unittest.TestCase):
    """The keys file is re-read on every request when no keys were passed in."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "gemini_keys.txt"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _env(self) -> dict:
        return {"GIDEON_GEMINI_KEYS_FILE": str(self.path)}

    def test_create_edit_delete_reloads_live_and_preserves_cooldowns(self):
        client = MagicMock()
        client.post.return_value = _response(_choice_answer())
        with patch.dict(os.environ, self._env(), clear=True):
            dispatcher = GeminiDecisionDispatcher(client=client)  # no explicit keys
            self.assertEqual(dispatcher.api_keys, ())
            self.assertEqual(dispatcher.key_pool_status()["total_keys"], 0)

            # Created: comments, blank lines, inline comments and duplicates ignored.
            self.path.write_text(
                "# gideon keys\n\n  key-a  \nkey-b   # secondary\nkey-a\n", encoding="utf-8"
            )
            self.assertEqual(dispatcher.key_pool_status()["total_keys"], 2)
            self.assertEqual(dispatcher.api_keys, ("key-a", "key-b"))
            dispatcher.predict("pause")
            self.assertEqual(client.post.call_args.kwargs["headers"]["x-goog-api-key"], "key-a")

            # Pin cooldown state on a key that survives the next edit.
            dispatcher._cooldown_until["key-a"] = time.monotonic() + 300.0
            dispatcher._rate_limit_strikes["key-a"] = 2

            # Adding a 3rd key keeps REST routing strictly capped to Keys #1-#2 (reserving Key #3 for Live).
            self.path.write_text("key-a\nkey-b\nkey-c\n", encoding="utf-8")
            self.assertEqual(dispatcher.key_pool_status()["total_keys"], 2)
            self.assertEqual(dispatcher.api_keys, ("key-a", "key-b"))
            self.assertIn("key-a", dispatcher._cooldown_until)
            self.assertEqual(dispatcher._rate_limit_strikes["key-a"], 2)

            # Removed keys are pruned from the cooldown/strike bookkeeping.
            self.path.write_text("key-b\nkey-c\n", encoding="utf-8")
            self.assertEqual(dispatcher.key_pool_status()["total_keys"], 2)
            self.assertNotIn("key-a", dispatcher._cooldown_until)
            self.assertNotIn("key-a", dispatcher._rate_limit_strikes)
            self.assertEqual(dispatcher.api_keys, ("key-b", "key-c"))

            # Deleted: pool empties without raising.
            self.path.unlink()
            self.assertEqual(dispatcher.key_pool_status()["total_keys"], 0)
            self.assertEqual(dispatcher.api_keys, ())

    def test_explicit_keys_ignore_the_keys_file(self):
        self.path.write_text("file-key\n", encoding="utf-8")
        with patch.dict(os.environ, self._env(), clear=True):
            dispatcher = GeminiDecisionDispatcher(api_keys=["explicit-key"], client=MagicMock())
            self.assertEqual(dispatcher.api_keys, ("explicit-key",))
            self.assertIsNone(dispatcher._keys_file)


class TestCompactCriteria(unittest.TestCase):
    """Compact descriptions must cover every Windows intent and stay distinguishable."""

    def test_compact_criteria_cover_windows_schema_and_stay_distinct(self):
        raw = load_intent_criteria(compact=False)
        compact = load_intent_criteria(compact=True)
        self.assertEqual(len(raw), 11)
        self.assertEqual(len(compact), 11)
        self.assertEqual(set(raw), set(compact))
        for intent_id, text in compact.items():
            self.assertTrue(text.strip(), intent_id)
            self.assertLessEqual(len(text), 55, intent_id)
            self.assertNotEqual(text, raw[intent_id], intent_id)
        self.assertEqual(len(set(compact.values())), 11, "compact descriptions must be distinct")

    def test_compact_criteria_cut_serialized_payload_substantially(self):
        def payload(criteria: dict) -> str:
            return json.dumps(
                {
                    "model": DECISION_MODEL,
                    "input": "pause the music",
                    "questions": {
                        "intent": {
                            "type": "choice",
                            "instructions": _INTENT_INSTRUCTIONS,
                            "criteria": criteria,
                        }
                    },
                },
                ensure_ascii=False,
            )

        raw_size = len(payload(load_intent_criteria(compact=False)))
        compact_size = len(payload(load_intent_criteria(compact=True)))
        self.assertLessEqual(compact_size, 1000)
        self.assertGreaterEqual(1 - compact_size / raw_size, 0.38)

    def test_compact_flag_and_env_toggle(self):
        raw = load_intent_criteria(compact=False)
        compact = load_intent_criteria(compact=True)
        with patch.dict(os.environ, {"GIDEON_DECISION_COMPACT_CRITERIA": "0"}, clear=True):
            dispatcher = GeminiDecisionDispatcher(api_keys=["k"], client=MagicMock())
            self.assertEqual(dispatcher.criteria["conversation"], raw["conversation"])
        with patch.dict(os.environ, {"GIDEON_DECISION_COMPACT_CRITERIA": "1"}, clear=True):
            dispatcher = GeminiDecisionDispatcher(api_keys=["k"], client=MagicMock())
            self.assertEqual(dispatcher.criteria["conversation"], compact["conversation"])
        with patch.dict(os.environ, {"GIDEON_DECISION_COMPACT_CRITERIA": "off"}, clear=True):
            dispatcher = GeminiDecisionDispatcher(api_keys=["k"], client=MagicMock())
            self.assertEqual(dispatcher.criteria["conversation"], raw["conversation"])


class TestGeminiApiKeys(unittest.TestCase):
    def test_env_and_key_file_order_and_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gemini_keys.txt"
            path.write_text("# comment\n\nfile-key-1\nfile-key-2\n", encoding="utf-8")
            env = {
                "GIDEON_GEMINI_KEYS_FILE": str(path),
                "GEMINI_API_KEY": "file-key-2",
                "GEMINI_API_KEYS": "env-key-3, env-key-4, env-key-1",
            }
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(
                    gemini_api_keys(),
                    ("file-key-1", "file-key-2", "env-key-3", "env-key-4", "env-key-1"),
                )
            env["GEMINI_API_KEY"] = "env-key-1"
            env["GEMINI_API_KEYS"] = "env-key-1, env-key-2"
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(
                    gemini_api_keys(), ("file-key-1", "file-key-2", "env-key-1", "env-key-2")
                )

    def test_blank_keys_file_env_falls_back_to_environment(self):
        env = {"GIDEON_GEMINI_KEYS_FILE": "", "GEMINI_API_KEY": "", "GEMINI_API_KEYS": " k1 , k2 , k1 "}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(gemini_api_keys(), ("k1", "k2"))

    def test_select_rest_gemini_keys_caps_pool_to_first_two(self):
        self.assertEqual(select_rest_gemini_keys(("k1", "k2", "k3", "k4")), ("k1", "k2"))
        self.assertEqual(select_rest_gemini_keys(("k1", "k1", "k2", "k3")), ("k1", "k2"))
        self.assertEqual(select_rest_gemini_keys(("k1", "k2")), ("k1", "k2"))
        self.assertEqual(select_rest_gemini_keys(("k1",)), ("k1",))
        self.assertEqual(select_rest_gemini_keys(()), ())

    def test_dispatcher_auto_loads_only_rest_pool_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gemini_keys.txt"
            path.write_text("k1\nk2\nk3\nk4\n", encoding="utf-8")
            with patch.dict(os.environ, {"GIDEON_GEMINI_KEYS_FILE": str(path)}, clear=True):
                dispatcher = GeminiDecisionDispatcher(client=MagicMock())
                self.assertEqual(dispatcher.api_keys, ("k1", "k2"))

    def test_all_models_cooling_returns_fallback_without_http(self):
        client = MagicMock()
        dispatcher = GeminiDecisionDispatcher(api_keys=["k1", "k2"], client=client)
        with patch.object(decision_router.time, "monotonic", return_value=1000.0):
            dispatcher._model_cooldown_until["gemini-decision-2"] = 1200.0
            dispatcher._model_cooldown_until["gemini-decision-1"] = 1200.0
            intent, conf, probs = dispatcher.predict("pause music")
        self.assertEqual((intent, conf, probs), ("conversation", 0.0, {"conversation": 1.0}))
        self.assertEqual(client.post.call_count, 0)
        self.assertEqual(dispatcher.fallback_count, 1)

    def test_429_honours_http_date_retry_after_header(self):
        from email.utils import formatdate

        future_date = formatdate(time.time() + 45.0, usegmt=True)
        client = MagicMock()
        client.post.return_value = _response({}, status_code=429, headers={"retry-after": future_date})
        dispatcher = GeminiDecisionDispatcher(api_keys=["key-a"], client=client)
        with patch.object(decision_router.time, "monotonic", return_value=500.0):
            self.assertEqual(dispatcher.predict("pause")[0], "conversation")
        cd = dispatcher._cooldown_until["key-a"] - 500.0
        self.assertGreaterEqual(cd, 30.0)
        self.assertLessEqual(cd, 60.0)


if __name__ == "__main__":
    unittest.main()
