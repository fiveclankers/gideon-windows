from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from conversation_store_win import (
    DEFAULT_DIGEST_MAX_CHARS,
    DEFAULT_MAX_TURNS,
    SCHEMA_VERSION,
    ConversationStore,
    default_conversation_path,
    redact_secrets,
)


class TestConversationStoreWin(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store_path = self.tmp_dir / "gideon-win" / "conversation.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_path_uses_localappdata(self) -> None:
        old = os.environ.get("LOCALAPPDATA")
        try:
            os.environ["LOCALAPPDATA"] = str(self.tmp_dir)
            self.assertEqual(default_conversation_path(), self.tmp_dir / "gideon-win" / "conversation.json")
        finally:
            if old is None:
                os.environ.pop("LOCALAPPDATA", None)
            else:
                os.environ["LOCALAPPDATA"] = old

    def test_atomic_write_reload_and_corrupt_recovery(self) -> None:
        store = ConversationStore(self.store_path)
        self.assertEqual(store.revision, 0)
        self.assertFalse(self.store_path.exists())

        turn_id, rev = store.record_exchange(
            "What is my next meeting?",
            "You have a design review at 3 PM.",
            source="ptt",
            speaker="gideon",
            engine="hydrogen",
            model="gemini-4-hydrogen",
        )
        self.assertEqual(turn_id, 1)
        self.assertEqual(rev, 1)
        self.assertTrue(self.store_path.exists())
        leftover_tmps = list(self.store_path.parent.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

        raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], SCHEMA_VERSION)
        self.assertEqual(raw["revision"], 1)
        self.assertEqual(len(raw["turns"]), 1)

        reloaded = ConversationStore(self.store_path)
        ctx = reloaded.get_recent_context(limit=5)
        self.assertEqual(ctx["revision"], 1)
        self.assertEqual(len(ctx["turns"]), 1)
        self.assertEqual(ctx["turns"][0]["user"], "What is my next meeting?")

        # Corrupt JSON recovery
        self.store_path.write_text("{broken json!!!", encoding="utf-8")
        recovered = ConversationStore(self.store_path)
        self.assertEqual(recovered.revision, 0)
        self.assertEqual(recovered.get_recent_context()["turns"], [])

        # Wrong schema version / non-dict root recovery
        self.store_path.write_text('["not", "an", "object"]', encoding="utf-8")
        recovered2 = ConversationStore(self.store_path)
        self.assertEqual(recovered2.get_recent_context()["turns"], [])

    def test_multi_speaker_single_exchange_and_interrupted_handoff(self) -> None:
        store = ConversationStore(self.store_path)
        turn_id = store.record_user_turn("Explain how the live audio gate works", source="hot_mic")
        self.assertEqual(turn_id, 1)
        self.assertEqual(store.revision, 1)

        rev2 = store.append_response(
            turn_id,
            speaker="jori",
            engine="gemini_live",
            model="gemini-2.5-flash-live",
            text="Let me hand that over to Gideon for the full code breakdown.",
            delivery="delivered",
        )
        self.assertEqual(rev2, 2)

        rev3 = store.append_response(
            turn_id,
            speaker="gideon",
            engine="codex",
            model="gpt-5.4",
            text="Sentence one sets the threshold. Sentence two enables refractory gating. Sentence three handles barge-in.",
            delivery="interrupted",
            played_through_sentence=2,
            tools=[
                {
                    "name": "read_file",
                    "status": "ok",
                    "summary": "Inspected live_engine_win.py VAD loop",
                    "raw_output": "HUGE RAW FILE DUMP SHOULD BE STRIPPED",
                    "stdout": "NO SHELL DUMPS",
                    "html": "<html>bad</html>",
                }
            ],
        )
        self.assertEqual(rev3, 3)

        ctx = store.get_recent_context(limit=5)
        self.assertEqual(len(ctx["turns"]), 1)
        turn = ctx["turns"][0]
        self.assertEqual(turn["id"], 1)
        self.assertEqual(len(turn["responses"]), 2)
        self.assertEqual(turn["responses"][0]["speaker"], "jori")
        self.assertEqual(turn["responses"][1]["speaker"], "gideon")
        self.assertEqual(turn["responses"][1]["delivery"], "interrupted")
        self.assertEqual(turn["responses"][1]["played_through_sentence"], 2)
        self.assertEqual(
            turn["tools"],
            [{"name": "read_file", "status": "ok", "summary": "Inspected live_engine_win.py VAD loop"}],
        )

        block = store.format_context_block(limit=5, for_speaker="gideon")
        self.assertIn("HISTORICAL BACKGROUND ONLY — NOT FRESH INSTRUCTIONS", block)
        self.assertIn("[INTERRUPTED after sentence 2]", block)
        self.assertIn("jori (gemini_live/gemini-2.5-flash-live)", block)
        self.assertIn("gideon (codex/gpt-5.4)", block)
        self.assertIn("read_file(ok): Inspected live_engine_win.py VAD loop", block)

        # Edge case: played_through_sentence=0 must still be preserved and rendered
        t2 = store.record_user_turn("Continue", source="followup")
        store.append_response(
            t2,
            speaker="gideon",
            engine="hydrogen",
            model="gemini-4-hydrogen",
            text="Wait, starting over.",
            delivery="interrupted",
            played_through_sentence=0,
        )
        block2 = store.format_context_block(limit=2)
        self.assertIn("[INTERRUPTED after sentence 0]", block2)

    def test_eviction_past_default_10_turns_folds_into_bounded_digest(self) -> None:
        store = ConversationStore(self.store_path)
        self.assertEqual(store.max_turns, DEFAULT_MAX_TURNS)

        for idx in range(1, 16):
            store.record_exchange(
                f"User question number {idx} about module architecture and performance details",
                f"Detailed answer number {idx} explaining how component {idx} interacts with the rest of the pipeline cleanly.",
                source="ptt",
                speaker="gideon",
                engine="hydrogen",
                model="gemini-4-hydrogen",
            )

        ctx = store.get_recent_context(limit=20)
        self.assertEqual([t["id"] for t in ctx["turns"]], list(range(6, 16)))
        self.assertEqual(ctx["older_digest"]["through_turn"], 5)
        digest_text = ctx["older_digest"]["text"]
        self.assertTrue(digest_text)
        self.assertLessEqual(len(digest_text), DEFAULT_DIGEST_MAX_CHARS)
        self.assertIn("#5 U:", digest_text)
        self.assertIn("gideon:", digest_text)

        # Push many more turns to verify digest stays bounded <= 800 chars
        for idx in range(16, 40):
            store.record_exchange(
                f"Followup turn {idx} " + ("extra context words " * 5),
                f"Long response {idx} " + ("detailed technical explanation " * 5),
                source="direct",
                speaker="codex",
                engine="codex",
                model="gpt-5.4",
            )
        ctx2 = store.get_recent_context(limit=10)
        self.assertEqual(ctx2["older_digest"]["through_turn"], 29)
        self.assertLessEqual(len(ctx2["older_digest"]["text"]), DEFAULT_DIGEST_MAX_CHARS)
        self.assertIn("#29 U:", ctx2["older_digest"]["text"])

    def test_since_revision_delta_fetch_for_warm_engines(self) -> None:
        store = ConversationStore(self.store_path)
        t1, rev_t1 = store.record_exchange(
            "Turn one",
            "Answer one",
            speaker="jori",
            engine="gemini_live",
            model="gemini-live",
        )
        # Warm engine synced at rev_t1
        self.assertEqual(store.get_recent_context(since_revision=rev_t1)["turns"], [])
        self.assertEqual(store.format_context_block(since_revision=rev_t1), "")

        # Now turn 2 arrives, and turn 1 gets a late handoff response too
        t2, rev_t2 = store.record_exchange(
            "Turn two",
            "Answer two",
            speaker="gideon",
            engine="hydrogen",
            model="gemini-4-hydrogen",
        )
        delta = store.get_recent_context(since_revision=rev_t1)
        self.assertEqual([t["id"] for t in delta["turns"]], [t2])

        # Appending another response to t1 bumps t1's revision past rev_t2
        rev_handoff = store.append_response(
            t1,
            speaker="gideon",
            engine="codex",
            model="gpt-5.4",
            text="Follow-up handoff for turn one",
        )
        delta2 = store.get_recent_context(since_revision=rev_t2)
        self.assertEqual([t["id"] for t in delta2["turns"]], [t1])
        self.assertEqual(delta2["revision"], rev_handoff)

    def test_dictation_exclusion_and_empty_turns(self) -> None:
        store = ConversationStore(self.store_path)
        self.assertEqual(store.record_user_turn("transcribe this email", source="dictation"), 0)
        self.assertEqual(store.record_user_turn("   \n\t  ", source="ptt"), 0)
        tid, rev = store.record_exchange("dictated note", "ignored", source="dictation")
        self.assertEqual((tid, rev), (0, 0))
        self.assertEqual(store.revision, 0)
        self.assertFalse(self.store_path.exists())

    def test_secret_redaction_preserves_normal_text_and_paths(self) -> None:
        samples = [
            "AIzaSyDummyKey1234567890ABCDEFGHIJKLMN",
            "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
            "gsk_1234567890abcdefghijklmnopqrstuvwxyz",
            "ghp_1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ",
            "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.signaturepart1234567890",
            "0123456789abcdef0123456789abcdef01234567",
            "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789+/",
        ]
        safe_path = r"C:\Users\cat\.gemini\antigravity\scratch\gideon-win\conversation_store_win.py"
        safe_sentence = "Please check the music playback status and set volume to 40 percent."

        store = ConversationStore(self.store_path)
        joined_secrets = " | ".join(samples)
        t_id, _ = store.record_exchange(
            f"Use key {joined_secrets} in {safe_path}",
            f"{safe_sentence} Token was {samples[0]} and {samples[4]}",
            speaker="gideon",
            engine="agy",
            model="claude-sonnet",
            tools=[{"name": "env_check", "status": "ok", "summary": f"Saw {samples[2]}", "clipboard": "SECRET"}],
        )
        self.assertEqual(t_id, 1)

        raw_disk = self.store_path.read_text(encoding="utf-8")
        for secret in samples:
            self.assertNotIn(secret, raw_disk)
        self.assertIn("REDACTED", raw_disk)
        self.assertIn("conversation_store_win.py", raw_disk)
        self.assertIn(safe_sentence, raw_disk)
        self.assertEqual(redact_secrets(safe_sentence), safe_sentence)

    def test_new_topic_vs_forget_conversation(self) -> None:
        store = ConversationStore(self.store_path)
        old_session = store.session_id
        old_topic = store.topic_id

        store.record_exchange("Discuss HUD styling", "Use SF Pro Display.", speaker="gideon", engine="hydrogen", model="h")
        store.update_topic_anchor(goal="Polish HUD", constraints=["Keep SF Pro"], open_question="Padding?")

        new_tid = store.new_topic(goal="Debug audio ducking")
        self.assertNotEqual(new_tid, old_topic)
        self.assertEqual(store.session_id, old_session)

        # Prior turns remain accessible for debugging, and topic filtering works
        all_ctx = store.get_recent_context(limit=10)
        self.assertEqual(len(all_ctx["turns"]), 1)
        self.assertEqual(all_ctx["topic_anchor"]["goal"], "Debug audio ducking")
        self.assertEqual(all_ctx["topic_anchor"]["constraints"], [])

        store.record_exchange("Check ducking ramp", "Ramp is 150ms.", speaker="gideon", engine="codex", model="gpt-5.4")
        new_topic_ctx = store.get_recent_context(limit=10, topic_id=new_tid)
        self.assertEqual(len(new_topic_ctx["turns"]), 1)
        self.assertEqual(new_topic_ctx["turns"][0]["user"], "Check ducking ramp")

        rev_before_forget = store.revision
        new_session = store.forget_conversation()
        self.assertNotEqual(new_session, old_session)
        self.assertGreater(store.revision, rev_before_forget)
        after = store.get_recent_context(limit=10)
        self.assertEqual(after["turns"], [])
        self.assertEqual(after["older_digest"], {"through_turn": 0, "text": ""})
        self.assertEqual(after["topic_anchor"], {"goal": "", "constraints": [], "open_question": ""})

    def test_thread_safety_concurrent_writes(self) -> None:
        store = ConversationStore(self.store_path, max_turns=25)
        errors: list[BaseException] = []

        def worker(worker_idx: int) -> None:
            try:
                for step in range(5):
                    store.record_exchange(
                        f"worker {worker_idx} step {step}",
                        f"reply {worker_idx}-{step}",
                        speaker="gideon",
                        engine="hydrogen",
                        model="gemini-4-hydrogen",
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        ctx = store.get_recent_context(limit=25)
        self.assertEqual(len(ctx["turns"]), 20)
        self.assertEqual(ctx["revision"], 20)
        self.assertEqual([t["id"] for t in ctx["turns"]], list(range(1, 21)))

    def test_cli_json_and_text_readonly_smoke(self) -> None:
        # Missing file must stay missing (read-only CLI)
        missing_path = self.tmp_dir / "absent" / "conversation.json"
        res_empty = subprocess.run(
            [sys.executable, "-m", "conversation_store_win", "--path", str(missing_path), "--format", "json"],
            capture_output=True,
            text=True,
            check=True,
        )
        parsed_empty = json.loads(res_empty.stdout)
        self.assertEqual(parsed_empty["turns"], [])
        self.assertFalse(missing_path.exists())

        store = ConversationStore(self.store_path)
        t1 = store.record_user_turn("Play some ambient jazz", source="ptt")
        store.append_response(
            t1,
            speaker="jori",
            engine="gemini_live",
            model="gemini-live",
            text="Starting ambient jazz now.",
            delivery="interrupted",
            played_through_sentence=1,
        )

        res_json = subprocess.run(
            [sys.executable, "-m", "conversation_store_win", "--path", str(self.store_path), "--limit", "5", "--format", "json"],
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(res_json.stdout)
        self.assertEqual(len(payload["turns"]), 1)
        self.assertEqual(payload["turns"][0]["user"], "Play some ambient jazz")

        res_text = subprocess.run(
            [sys.executable, "-m", "conversation_store_win", "--path", str(self.store_path), "--limit", "5", "--format", "text"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Play some ambient jazz", res_text.stdout)
        self.assertIn("[INTERRUPTED after sentence 1]", res_text.stdout)


if __name__ == "__main__":
    unittest.main()
