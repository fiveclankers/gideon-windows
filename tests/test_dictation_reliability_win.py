import asyncio
import base64
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import wave

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import gideon_win
import hud_win
import stt_win
import win_tools


def _make_speech_pcm(duration_s: float, sample_rate: int = 16000, amp: int = 5000) -> bytes:
    """Create deterministic active-speech-level 16-bit mono PCM."""
    n_samples = max(2, int(round(duration_s * sample_rate)))
    frame = struct.pack("<hh", amp, -amp)
    return frame * (n_samples // 2)


def _make_silence_pcm(duration_s: float, sample_rate: int = 16000) -> bytes:
    n_samples = max(2, int(round(duration_s * sample_rate)))
    return b"\x00\x00" * n_samples


class ScriptedLiveWebSocket:
    """Deterministic fake BidiGenerateContent WebSocket for continuous dictation tests."""

    def __init__(
        self,
        *,
        on_audio=None,
        on_stream_end=None,
        close_after_audio_chunks: int | None = None,
        close_error: Exception | None = None,
        hang_on_finish: bool = False,
        setup_delay_s: float = 0.0,
    ) -> None:
        self.on_audio = on_audio
        self.on_stream_end = on_stream_end
        self.close_after_audio_chunks = close_after_audio_chunks
        self.close_error = close_error
        self.hang_on_finish = hang_on_finish
        self.setup_delay_s = setup_delay_s
        self.audio_chunks: list[bytes] = []
        self.sent_payloads: list[dict] = []
        self.closed = False
        self._incoming: asyncio.Queue[object] = asyncio.Queue()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    def push_server(self, msg: dict | object) -> None:
        self._incoming.put_nowait(json.dumps(msg) if isinstance(msg, dict) else msg)

    async def send(self, raw: str) -> None:
        payload = json.loads(raw)
        self.sent_payloads.append(payload)
        if "setup" in payload:
            if self.setup_delay_s > 0:
                await asyncio.sleep(self.setup_delay_s)
            self.push_server({"setupComplete": {}})
            return

        rt = payload.get("realtimeInput") or {}
        if "audio" in rt:
            raw_pcm = base64.b64decode(rt["audio"].get("data", ""))
            self.audio_chunks.append(raw_pcm)
            idx = len(self.audio_chunks)
            if self.on_audio is not None:
                for msg in self.on_audio(self, idx, raw_pcm) or ():
                    self.push_server(msg)
            if self.close_after_audio_chunks is not None and idx >= self.close_after_audio_chunks:
                err = self.close_error or ConnectionError("ConnectionClosedOK: simulated abrupt close")
                self.push_server(err)
        elif rt.get("audioStreamEnd"):
            if self.hang_on_finish:
                return
            if self.on_stream_end is not None:
                for msg in self.on_stream_end(self) or ():
                    self.push_server(msg)
            else:
                self.push_server({"serverContent": {"generationComplete": True}})

    async def recv(self) -> str:
        item = await self._incoming.get()
        if isinstance(item, BaseException):
            raise item
        return str(item)

    async def close(self) -> None:
        self.closed = True


class _ConnectionClosedOK(Exception):
    pass


class TestDictationLiveReliability(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(os.environ, LOCALAPPDATA=self._tmp.name)
        self._env.start()
        self.addCleanup(self._env.stop)
        with stt_win._VOCAB_CACHE_LOCK:
            stt_win._VOCAB_CACHE.clear()

    def test_five_minute_healthy_dictation_with_rollovers_and_zero_groq(self) -> None:
        """5-minute Gemini Live dictation rolls over cleanly with zero Groq fallback requests."""
        sockets: list[ScriptedLiveWebSocket] = []

        def make_session() -> stt_win.GeminiTranscribeLiveSession:
            sess_idx = len(sockets)

            def on_audio(ws, idx, _pcm):
                if idx % 10 == 0:
                    return [
                        {"serverContent": {"inputTranscription": {"text": f"Segment {sess_idx} clause {idx}."}}},
                        {"serverContent": {"turnComplete": True}},
                    ]
                return [{"serverContent": {"interimInputTranscription": {"text": f"segment {sess_idx} part {idx}"}}}]

            def on_end(_ws):
                return [
                    {"serverContent": {"inputTranscription": {"text": f"Segment {sess_idx} confirmed."}}},
                    {"serverContent": {"generationComplete": True}},
                ]

            ws = ScriptedLiveWebSocket(on_audio=on_audio, on_stream_end=on_end)
            sockets.append(ws)
            return stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"],
                vocabulary=["Gideon"],
                sample_rate=16000,
                ws_connector=lambda _url, _ws=ws: _ws,
                continuous=True,
            )

        transcriber = stt_win.ContinuousLiveTranscriber(make_session, rate=16000)
        transcriber.start_preconnect()

        # 300s (5 minutes): 10 x (29.5s speech + 0.5s pause) -> natural rollovers around 30s
        speech_chunk = _make_speech_pcm(0.5)
        pause_chunk = _make_silence_pcm(0.5)
        all_chunks: list[bytes] = []
        for _ in range(10):
            for _ in range(59):
                all_chunks.append(speech_chunk)
            all_chunks.append(pause_chunk)

        for chunk in all_chunks:
            transcriber.push_pcm(chunk)
            time.sleep(0.001)
        full_pcm = b"".join(all_chunks)
        self.assertEqual(len(full_pcm), 300 * 16000 * 2)

        groq_calls = 0

        def fail_if_fallback() -> str:
            nonlocal groq_calls
            groq_calls += 1
            return "unexpected groq fallback"

        result = transcriber.resolve(full_pcm, fail_if_fallback, "groq")
        self.assertEqual(groq_calls, 0)
        self.assertEqual(result.backend, "gemini_transcribe_live")
        self.assertEqual(result.fallback_reason, "")
        self.assertGreaterEqual(len(result.sessions), 7)
        self.assertTrue(all(s.verified for s in result.sessions))
        for i in range(len(result.sessions)):
            self.assertIn(f"Segment {i} clause 10.", result.text)
            self.assertTrue(
                f"Segment {i} clause 60." in result.text or f"Segment {i} confirmed." in result.text,
                f"Missing final clause for session {i}",
            )

    def test_verified_end_does_not_wait_for_slow_socket_close(self) -> None:
        class SlowClose(ScriptedLiveWebSocket):
            async def close(self):
                await asyncio.sleep(1)
                await super().close()

        ws = SlowClose(on_stream_end=lambda _: [
            {"serverContent": {"inputTranscription": {"text": "The last sentence."}}},
            {"serverContent": {"generationComplete": True}},
        ])
        session = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws, continuous=True,
        )
        session.start_preconnect()
        session.push_pcm(_make_speech_pcm(.5))
        result = session.finish_result(timeout_s=.5)
        self.assertTrue(result.verified)
        self.assertEqual(result.text, "The last sentence.")

    def test_long_monologue_final_only_at_stream_end(self) -> None:
        sockets = []

        def make_session():
            index = len(sockets)
            ws = ScriptedLiveWebSocket(
                on_audio=lambda _, n, pcm: [
                    {"serverContent": {"interimInputTranscription": {"text": f"draft {n}"}}}
                ],
                on_stream_end=lambda _: [
                    {"serverContent": {"inputTranscription": {"text": f"Confirmed passage {index}."}}},
                    {"serverContent": {"generationComplete": True}},
                ],
            )
            sockets.append(ws)
            return stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws, continuous=True,
            )

        stream = stt_win.ContinuousLiveTranscriber(make_session)
        stream.start_preconnect()
        chunk = _make_speech_pcm(.5)
        health = set()
        for _ in range(130):
            stream.push_pcm(chunk)
            health.add(stream.health)
            time.sleep(.002)
        result = stream.resolve(chunk * 130, lambda: self.fail("unexpected recovery"), "groq")
        self.assertEqual(health, {"healthy"})
        self.assertEqual(result.text, "Confirmed passage 0. Confirmed passage 1.")
        self.assertEqual(len(result.sessions), 2)
        self.assertEqual(result.sessions[0].captured_bytes, 35 * 32000)
        self.assertTrue(all(s.verified and s.sent_bytes == s.captured_bytes for s in result.sessions))

    def test_completed_but_clipped_final_recovers_entire_recording(self) -> None:
        draft = "We walked down the hill to see the boats in the harbor and then we went home."
        ws = ScriptedLiveWebSocket(
            on_audio=lambda *_: [{"serverContent": {"interimInputTranscription": {"text": draft}}}],
            on_stream_end=lambda _: [
                {"serverContent": {"inputTranscription": {"text": "Then we went home."}}},
                {"serverContent": {"generationComplete": True}},
            ],
        )
        stream = stt_win.ContinuousLiveTranscriber(lambda: stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws, continuous=True,
        ))
        stream.start_preconnect()
        pcm = _make_speech_pcm(6)
        stream.push_pcm(pcm)
        result = stream.resolve(pcm, lambda: draft, "groq")
        self.assertTrue(result.sessions[0].verified)
        self.assertEqual(result.fallback_reason, "truncated_final")
        self.assertEqual(result.backend, "groq")
        self.assertEqual(result.text, draft)

    def test_65s_interims_only_after_final_freezes_triggers_recovery(self) -> None:
        """65s recording where interims keep arriving after final text freezes triggers fallback instead of truncating."""
        sockets: list[ScriptedLiveWebSocket] = []

        def make_session() -> stt_win.GeminiTranscribeLiveSession:
            sess_idx = len(sockets)

            def on_audio(_ws, idx, _pcm):
                if sess_idx == 0:
                    if idx == 4:
                        return [
                            {"serverContent": {"inputTranscription": {"text": "First confirmed line."}}},
                            {"serverContent": {"turnComplete": True}},
                        ]
                    # After idx=4, only interims arrive; final freezes forever!
                    return [
                        {"serverContent": {"interimInputTranscription": {"text": f"frozen draft {idx}"}}},
                    ]
                return [{"serverContent": {"interimInputTranscription": {"text": f"later {idx}"}}}]

            ws = ScriptedLiveWebSocket(on_audio=on_audio)
            sockets.append(ws)
            return stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"],
                vocabulary=["Gideon"],
                sample_rate=16000,
                ws_connector=lambda _url, _ws=ws: _ws,
                continuous=True,
            )

        transcriber = stt_win.ContinuousLiveTranscriber(make_session, rate=16000)
        transcriber.start_preconnect()

        chunk = _make_speech_pcm(0.5)
        chunks = [chunk for _ in range(130)]  # 65s
        saw_live_stalled = False
        for c in chunks:
            transcriber.push_pcm(c)
            if transcriber.health == "Live stalled":
                saw_live_stalled = True
            time.sleep(0.001)  # allow recv loop to process interim events

        # Revisions count as progress, but cannot replace a missing final.
        self.assertFalse(saw_live_stalled)
        recovering_called = []
        transcriber.on_recovering = lambda: recovering_called.append(True)

        full_pcm = b"".join(chunks)
        result = transcriber.resolve(full_pcm, lambda: "Full recovered 65s transcript.", "groq")
        self.assertTrue(recovering_called)
        self.assertEqual(result.backend, "groq")
        self.assertEqual(result.text, "Full recovered 65s transcript.")
        self.assertEqual(result.fallback_reason, "tail_timeout")

    def test_repeated_unchanged_interim_still_triggers_watchdog(self) -> None:
        def make_session():
            ws = ScriptedLiveWebSocket(on_audio=lambda _, n, pcm: [
                {"serverContent": {"interimInputTranscription": {"text": "Same draft!" if n % 2 else "same draft"}}}
            ])
            return stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws, continuous=True,
            )

        stream = stt_win.ContinuousLiveTranscriber(make_session)
        stream.start_preconnect()
        self.addCleanup(stream.cancel)
        chunk = _make_speech_pcm(.5)
        health = set()
        for _ in range(24):
            stream.push_pcm(chunk)
            health.add(stream.health)
            time.sleep(.002)
        self.assertIn("Live stalled", health)
        self.assertEqual(stream.pending[0][1].result(timeout=1).reason, "speech_progress_stalled")

    def test_11s_delayed_final_truthful_completion_and_timeout_recovery(self) -> None:
        """11s recording with delayed final either completes cleanly (>2.5s) or recovers cleanly on tail timeout."""
        # A. Delayed final arriving after 2.7s (beyond old 2.5s/0.9s window, within 3.5s limit) -> completes cleanly
        def make_delayed_ok() -> stt_win.GeminiTranscribeLiveSession:
            ws = ScriptedLiveWebSocket()

            async def delayed_send(raw: str) -> None:
                payload = json.loads(raw)
                ws.sent_payloads.append(payload)
                if "setup" in payload:
                    ws.push_server({"setupComplete": {}})
                    return
                rt = payload.get("realtimeInput") or {}
                if "audio" in rt:
                    ws.audio_chunks.append(base64.b64decode(rt["audio"]["data"]))
                    ws.push_server({"serverContent": {"interimInputTranscription": {"text": f"Eleven seconds {len(ws.audio_chunks)}"}}})
                elif rt.get("audioStreamEnd"):
                    async def emit_late() -> None:
                        await asyncio.sleep(0.18)
                        ws.push_server({"serverContent": {"inputTranscription": {"text": "Eleven seconds delayed final."}}})
                        ws.push_server({"serverContent": {"generationComplete": True}})

                    asyncio.create_task(emit_late())

            ws.send = delayed_send  # type: ignore[method-assign]
            return stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"],
                vocabulary=["Gideon"],
                sample_rate=16000,
                ws_connector=lambda _url, _ws=ws: _ws,
                continuous=True,
            )

        t_ok = stt_win.ContinuousLiveTranscriber(make_delayed_ok, rate=16000)
        t_ok.start_preconnect()
        pcm_11s = _make_speech_pcm(11.0)
        for off in range(0, len(pcm_11s), 16000):
            t_ok.push_pcm(pcm_11s[off : off + 16000])
            time.sleep(0.002)
        res_ok = t_ok.resolve(pcm_11s, lambda: "fallback", "groq")
        self.assertEqual(res_ok.backend, "gemini_transcribe_live")
        self.assertEqual(res_ok.text, "Eleven seconds delayed final.")

        # B. Tail timeout beyond finish timeout -> NEVER silently drops; recovers via fallback
        ws_hang = ScriptedLiveWebSocket(hang_on_finish=True)
        sess_timeout = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=["Gideon"],
            sample_rate=16000,
            ws_connector=lambda _url: ws_hang,
            continuous=True,
        )
        sess_timeout.start_preconnect()
        sess_timeout.push_pcm(_make_speech_pcm(11.0))
        res_to = sess_timeout.finish_result(timeout_s=0.12)
        self.assertFalse(res_to.verified)
        self.assertEqual(res_to.reason, "tail_timeout")

        # ContinuousLiveTranscriber invokes fallback when a session returns tail_timeout
        t_fb = stt_win.ContinuousLiveTranscriber(lambda: sess_timeout, rate=16000)
        # Re-test via ContinuousLiveTranscriber directly with a hanging WS and short finish timeout
        with patch.object(
            stt_win.GeminiTranscribeLiveSession,
            "finish_result",
            return_value=stt_win.LiveSessionResult("tail_timeout", (), len(pcm_11s), len(pcm_11s), 1, 2, 11.0, 0),
        ):
            ws_live = ScriptedLiveWebSocket(hang_on_finish=True)
            t_fb2 = stt_win.ContinuousLiveTranscriber(
                lambda: stt_win.GeminiTranscribeLiveSession(
                    api_keys=["k3"],
                    vocabulary=["Gideon"],
                    ws_connector=lambda _url: ws_live,
                    continuous=True,
                ),
                rate=16000,
            )
            t_fb2.start_preconnect()
            t_fb2.push_pcm(pcm_11s)
            res_fb = t_fb2.resolve(pcm_11s, lambda: "Recovered 11s audio.", "groq")
        self.assertEqual(res_fb.backend, "groq")
        self.assertEqual(res_fb.text, "Recovered 11s audio.")
        self.assertEqual(res_fb.fallback_reason, "tail_timeout")

    def test_repeated_six_word_sentence_openings_preserved_and_not_stripped(self) -> None:
        """Repeated 6-word sentence openings stay intact across interims and final segments."""
        interims: list[str] = []

        def on_audio(_ws, idx, _pcm):
            if idx == 1:
                return [
                    {"serverContent": {"inputTranscription": {"text": "I want to make sure that we ship today."}}},
                    {"serverContent": {"turnComplete": True}},
                    {"serverContent": {"interimInputTranscription": {"text": "I want to make sure that"}}},
                ]
            return ()

        def on_end(_ws):
            return [
                {"serverContent": {"inputTranscription": {"text": "I want to make sure that we test tomorrow."}}},
                {"serverContent": {"generationComplete": True}},
            ]

        ws = ScriptedLiveWebSocket(on_audio=on_audio, on_stream_end=on_end)
        sess = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=["Gideon"],
            on_interim=interims.append,
            ws_connector=lambda _url: ws,
            continuous=True,
        )
        sess.start_preconnect()
        sess.push_pcm(_make_speech_pcm(1.0))
        time.sleep(0.05)
        sess.push_pcm(_make_speech_pcm(1.0))
        res = sess.finish_result(timeout_s=2.0)
        self.assertTrue(res.verified)
        self.assertEqual(
            res.text,
            "I want to make sure that we ship today. I want to make sure that we test tomorrow.",
        )
        self.assertTrue(
            any("I want to make sure that we ship today. I want to make sure that" in x for x in interims),
            f"Expected cumulative interim preserving opening, got {interims}",
        )

    def test_interim_revision_followed_by_disconnect_preserves_committed_segments(self) -> None:
        """Interim revision before abrupt WS disconnect leaves committed segments intact and triggers fallback."""
        ws = ScriptedLiveWebSocket(
            on_audio=lambda _ws, idx, _pcm: (
                [
                    {"serverContent": {"inputTranscription": {"text": "Committed first sentence."}}},
                    {"serverContent": {"turnComplete": True}},
                ]
                if idx == 1
                else [
                    {"serverContent": {"interimInputTranscription": {"text": "Draft second"}}},
                    {"serverContent": {"interimInputTranscription": {"text": "Draft second revised"}}},
                ]
            ),
            close_after_audio_chunks=2,
            close_error=_ConnectionClosedOK("closed abruptly"),
        )
        sess = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=["Gideon"],
            ws_connector=lambda _url: ws,
            continuous=True,
        )
        sess.start_preconnect()
        sess.push_pcm(_make_speech_pcm(0.5))
        time.sleep(0.05)
        sess.push_pcm(_make_speech_pcm(0.5))
        res = sess.finish_result(timeout_s=2.0)
        self.assertFalse(res.verified)
        self.assertEqual([s.text for s in res.segments], ["Committed first sentence."])

    def test_duplicate_generation_and_turn_complete_and_reemitted_interim_idempotent(self) -> None:
        """Duplicate completion events and re-emitted identical final/interim pairs stay idempotent and sealed."""

        def on_audio(_ws, idx, _pcm):
            if idx == 1:
                return [
                    {"serverContent": {"inputTranscription": {"text": "Alpha beta gamma."}}},
                    {"serverContent": {"generationComplete": True}},
                    {"serverContent": {"turnComplete": True}},
                    {"serverContent": {"turnComplete": True}},
                ]
            return ()

        def on_end(_ws):
            return [
                {"serverContent": {"inputTranscription": {"text": "Delta epsilon."}}},
                {"serverContent": {"interimInputTranscription": {"text": "Delta epsilon."}}},
                {"serverContent": {"inputTranscription": {"text": "Delta epsilon."}}},
                {"serverContent": {"generationComplete": True}},
            ]

        ws = ScriptedLiveWebSocket(on_audio=on_audio, on_stream_end=on_end)
        sess = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=["Gideon"],
            ws_connector=lambda _url: ws,
            continuous=True,
        )
        sess.start_preconnect()
        sess.push_pcm(_make_speech_pcm(0.5))
        time.sleep(0.05)
        sess.push_pcm(_make_speech_pcm(0.5))
        res = sess.finish_result(timeout_s=2.0)
        self.assertTrue(res.verified)
        self.assertEqual(res.reason, "completed")
        self.assertEqual([s.text for s in res.segments], ["Alpha beta gamma.", "Delta epsilon."])

    def test_planned_rollover_mid_word_or_phrase_reconciles_overlap_cleanly(self) -> None:
        """Forced 45s rollover mid-word/phrase reconciles overlap without dropping or repeating words."""
        self.assertEqual(
            stt_win._join_overlap("we are testing continuous dict", "dictation across rollovers"),
            "we are testing continuous dictation across rollovers",
        )
        self.assertEqual(
            stt_win._join_overlap("please ship the new", "the new dictation engine"),
            "please ship the new dictation engine",
        )

        sockets: list[ScriptedLiveWebSocket] = []

        def make_session() -> stt_win.GeminiTranscribeLiveSession:
            idx = len(sockets)

            def on_audio(_ws, n, _pcm, _i=idx):
                if _i == 0 and n in (12, 24, 36):
                    return [
                        {"serverContent": {"inputTranscription": {"text": f"prefix {_i} part {n}"}}},
                        {"serverContent": {"turnComplete": True}},
                    ]
                return [{"serverContent": {"interimInputTranscription": {"text": f"part {_i} chunk {n}"}}}]

            ws = ScriptedLiveWebSocket(
                on_audio=on_audio,
                on_stream_end=lambda _ws, _i=idx: [
                    {
                        "serverContent": {
                            "inputTranscription": {
                                "text": (
                                    "we are testing continuous dict"
                                    if _i == 0
                                    else "dictation across rollovers"
                                )
                            }
                        }
                    },
                    {"serverContent": {"generationComplete": True}},
                ],
            )
            sockets.append(ws)
            return stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"],
                vocabulary=["Gideon"],
                ws_connector=lambda _url, _ws=ws: _ws,
                continuous=True,
            )

        transcriber = stt_win.ContinuousLiveTranscriber(make_session, rate=16000)
        transcriber.start_preconnect()
        # Continuous speech for 47s forces age >= 45 rollover with 1.8s overlap
        chunk = _make_speech_pcm(1.0)
        chunks = [chunk for _ in range(47)]
        for c in chunks:
            transcriber.push_pcm(c)
            time.sleep(0.002)
        res = transcriber.resolve(b"".join(chunks), lambda: "fallback", "groq")
        self.assertEqual(res.backend, "gemini_transcribe_live")
        self.assertEqual(len(res.sessions), 2)
        self.assertIn("we are testing continuous dictation across rollovers", res.text)

    def test_20s_intentional_silence_no_false_stall_or_fallback(self) -> None:
        """20s of intentional silence after speech raises no false stall warning and no spurious fallback."""
        def on_audio(_ws, idx, _pcm):
            if idx == 3:
                return [
                    {"serverContent": {"inputTranscription": {"text": "Before the long pause."}}},
                    {"serverContent": {"turnComplete": True}},
                ]
            return ()

        ws = ScriptedLiveWebSocket(on_audio=on_audio)
        sess = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=["Gideon"],
            ws_connector=lambda _url: ws,
            continuous=True,
        )
        transcriber = stt_win.ContinuousLiveTranscriber(lambda: sess, rate=16000)
        transcriber.start_preconnect()

        chunks: list[bytes] = []
        for _ in range(3):
            c = _make_speech_pcm(1.0)
            chunks.append(c)
            transcriber.push_pcm(c)
            time.sleep(0.01)

        # Wait briefly so turnComplete commits segment 1
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            _, unsealed, _ = sess.progress()
            if unsealed == 0.0:
                break
            time.sleep(0.01)

        silent_c = _make_silence_pcm(1.0)
        for _ in range(20):
            chunks.append(silent_c)
            transcriber.push_pcm(silent_c)
            self.assertEqual(transcriber.health, "healthy")

        fallback_called = False

        def fallback() -> str:
            nonlocal fallback_called
            fallback_called = True
            return "should not run"

        res = transcriber.resolve(b"".join(chunks), fallback, "groq")
        self.assertFalse(fallback_called)
        self.assertEqual(res.backend, "gemini_transcribe_live")
        self.assertEqual(res.text, "Before the long pause.")

    def test_failed_middle_groq_chunk_retried_and_never_silently_omitted(self) -> None:
        """Failed >120s chunk does NOT blindly double-retry the full chain and refuses partial transcripts."""
        pcm = _make_speech_pcm(250.0)
        chunks = stt_win.split_pcm16_chunks(pcm, sample_rate=16000, channels=1, max_chunk_s=120.0)
        self.assertEqual(len(chunks), 3)

        stt = stt_win.WinSTT(backend="groq")
        try:
            # Middle chunk fails once -> no blind second full-chain retry, refuses partial ("Part one. Part three.")
            calls = 0
            responses_fail = iter(["Part one.", None, "Part three."])

            def _fake_wav(_w):
                nonlocal calls
                calls += 1
                return next(responses_fail)

            with patch.object(stt, "transcribe_wav_bytes", side_effect=_fake_wav):
                text_fail = stt.transcribe_pcm(pcm, sample_rate=16000, channels=1)
            self.assertEqual(text_fail, "")
            self.assertEqual(calls, 2)
        finally:
            stt.close()

    def test_failed_transcription_retains_wav_and_retry_dictation_recovers_and_cleans_up(self) -> None:
        """Recovery WAV is written continuously, retained on failure, and recovered+cleaned via --retry-dictation."""
        with patch.object(gideon_win, "RUNTIME_ROOT", Path(self._tmp.name) / "gideon-win"):
            rec = gideon_win.DictationRecording(epoch=1, rate=16000)
            speech = _make_speech_pcm(1.0)
            rec.push_pcm(speech[:16000])
            rec.push_pcm(speech[16000:])
            rec.close(discard=False)
            self.assertTrue(rec.retain())
            self.assertTrue(rec.path.is_file())
            with wave.open(str(rec.path), "rb") as wf:
                self.assertEqual(wf.getnframes(), 16000)

            # Failed retry keeps the WAV intact and returns exit code 1
            buf_fail = io.StringIO()
            with (
                patch.object(gideon_win.WinSTT, "transcribe_pcm", return_value=""),
                redirect_stdout(buf_fail),
            ):
                rc_fail = gideon_win.main(["--retry-dictation"])
            self.assertEqual(rc_fail, 1)
            self.assertTrue(rec.path.is_file())

            # Successful retry prints transcript, exits 0, and cleans up WAV
            buf_ok = io.StringIO()
            with (
                patch.object(gideon_win.WinSTT, "transcribe_pcm", return_value="Recovered after crash."),
                redirect_stdout(buf_ok),
            ):
                rc_ok = gideon_win.main(["--retry-dictation"])
            self.assertEqual(rc_ok, 0)
            self.assertIn("Recovered after crash.", buf_ok.getvalue())
            self.assertFalse(rec.path.exists())

    def test_personal_vocabulary_wired_into_live_and_groq_without_leaking_phones(self) -> None:
        """dictation-vocabulary.json + approved whatsapp_contacts.json feed both Live vocab and Groq prompt cleanly."""
        gdir = Path(self._tmp.name) / "gideon-win"
        gdir.mkdir(parents=True, exist_ok=True)
        (gdir / "dictation-vocabulary.json").write_text(
            json.dumps({"terms": ["Anthropic", "AstraCore", "1234567890"]}),
            encoding="utf-8",
        )
        (gdir / "whatsapp_contacts.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "contacts": [
                        {
                            "name": "Nihal",
                            "display_name": "Sinh Zeva",
                            "aliases": ["Sina", "+15551234567", "15551234567@s.whatsapp.net"],
                            "phone": "+15551234567",
                            "jid": "15551234567@s.whatsapp.net",
                            "approved": True,
                        },
                        {
                            "name": "Unapproved Contact",
                            "display_name": "Secret Blocked",
                            "phone": "+15559998888",
                            "approved": False,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        vocab = stt_win.build_live_stt_vocabulary(
            max_terms=100,
            tracks_path=Path(self._tmp.name) / "missing_tracks.json",
        )
        for expected in ("Anthropic", "AstraCore", "Nihal", "Sinh Zeva", "Sina"):
            self.assertIn(expected, vocab)
        for forbidden in ("Unapproved Contact", "Secret Blocked", "+15551234567", "15551234567@s.whatsapp.net", "+15559998888"):
            self.assertNotIn(forbidden, vocab)

        # Verify _transcribe_groq includes vocabulary prompt without phone numbers
        captured_post: dict = {}

        class FakeResp:
            status_code = 200

            @staticmethod
            def json():
                return {"text": "Hello Sinh Zeva."}

        class FakeClient:
            is_closed = False

            def post(self, url, *, headers=None, data=None, files=None, timeout=None):
                captured_post["url"] = url
                captured_post["data"] = dict(data or {})
                return FakeResp()

            def close(self):
                pass

        with patch.dict(os.environ, GROQ_API_KEY="gsk_test"):
            stt = stt_win.WinSTT(backend="groq")
            stt._http = FakeClient()  # type: ignore[assignment]
            out = stt._transcribe_groq(stt_win.pcm16_to_wav_bytes(_make_speech_pcm(0.5)))
        self.assertEqual(out, "Hello Sinh Zeva.")
        prompt = captured_post["data"].get("prompt", "")
        self.assertIn("Anthropic", prompt)
        self.assertIn("Sinh Zeva", prompt)
        self.assertNotIn("15551234567", prompt)
        self.assertNotIn("Unapproved Contact", prompt)


class TestDictationDaemonAndHotkeyReliability(unittest.TestCase):
    def _run_daemon_driver(self, driver_coro_fn, *, live_session_factory=None, paste_side_effect=None):
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            orig_runtime = gideon_win.RUNTIME_ROOT
            orig_pid_file = gideon_win.PID_FILE
            stop_file = Path(tmpdir) / "stop.signal"
            try:
                gideon_win.LOG_DIR = Path(tmpdir) / "logs"
                gideon_win.RUNTIME_ROOT = Path(tmpdir) / "runtime"
                gideon_win.PID_FILE = Path(tmpdir) / "runtime.pid.json"
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "live"
                daemon.live.preconnect = AsyncMock(return_value=True)
                daemon.live.abort_audio_now = MagicMock()
                daemon.live.cancel_voice_turn = AsyncMock()
                daemon.live.interrupt = AsyncMock()
                daemon.codex.start = AsyncMock()
                daemon.close = AsyncMock()
                daemon.stt.live_streaming_enabled = MagicMock(return_value=live_session_factory is not None)
                if live_session_factory is not None:
                    daemon.stt.create_live_session = MagicMock(side_effect=live_session_factory)
                else:
                    daemon.stt.create_live_session = MagicMock(return_value=None)

                fake_cap = MagicMock()
                fake_cap.sample_rate = 16000
                fake_cap.block_frames = 1280
                fake_cap._ptt_active = threading.Event()
                fake_cap._hot_mic_capturing = False
                fake_cap._utterance_queue = MagicMock()
                fake_cap._utterance_queue.empty.return_value = True
                fake_cap.recording = None
                pcm_cb_holder = [None]

                def _set_cb(cb):
                    pcm_cb_holder[0] = cb

                def _begin_ptt(*, listen_cue_done=None):
                    fake_cap._ptt_active.set()

                def _end_ptt():
                    fake_cap._ptt_active.clear()
                    return fake_cap.recording if fake_cap.recording is not None else False

                def _cancel_ptt():
                    fake_cap._ptt_active.clear()

                fake_cap.set_pcm_chunk_callback.side_effect = _set_cb
                fake_cap.begin_ptt.side_effect = _begin_ptt
                fake_cap.end_ptt.side_effect = _end_ptt
                fake_cap.cancel_ptt.side_effect = _cancel_ptt
                fake_cap.get_utterance.return_value = None

                callbacks: dict = {}

                def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                    callbacks["press"] = on_press
                    callbacks["release"] = on_release
                    callbacks["dict_press"] = kw["on_dictation_press"]
                    callbacks["dict_release"] = kw["on_dictation_release"]
                    callbacks["dict_lock"] = kw["on_dictation_lock"]
                    callbacks["lock_cancel"] = kw["on_lock_cancel"]
                    callbacks["tagged_dictation"] = kw.get("tagged_dictation")
                    return MagicMock()

                paste_mock = MagicMock(
                    side_effect=paste_side_effect
                    or (lambda txt, trailing_space=True, **_kw: {"ok": True, "action": "pasted", "chars": len(txt), "text": txt})
                )

                async def _safe_driver():
                    try:
                        await driver_coro_fn(daemon, fake_cap, pcm_cb_holder, callbacks, stop_file)
                    finally:
                        stop_file.write_text("stop", encoding="utf-8")

                async def _runner():
                    driver = asyncio.create_task(_safe_driver())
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
                    patch.object(win_tools, "paste_text", paste_mock),
                ):
                    rc = asyncio.run(_runner())
                return rc, paste_mock, daemon
            finally:
                gideon_win.LOG_DIR = orig_log_dir
                gideon_win.RUNTIME_ROOT = orig_runtime
                gideon_win.PID_FILE = orig_pid_file

    def test_double_tap_0ms_bounce_held_unlock_and_esc_cancel(self) -> None:
        """Rapid double-tap + 0ms bounce never cancels locked recording; unlock pastes and Esc discards cleanly."""
        # 1. Listener tagging + 0ms bounce + Esc cancel check
        received: list[tuple[str, object]] = []
        listener = gideon_win.WinHotkeyListener(
            "alt+space",
            lambda: None,
            lambda _h: None,
            tagged_dictation=True,
            on_dictation_press=lambda rid: received.append(("press", rid)),
            on_dictation_release=lambda held, rid, cancel=False: received.append(("release", (rid, held, cancel))),
            on_dictation_lock=lambda rid: received.append(("lock", rid)),
            on_lock_cancel=lambda mode: received.append(("lock_cancel", mode)),
        )
        # Tap 1 with 0ms bounce -> dictation_cancel(rid1)
        listener._handle_key_event(0xA5, True, False, flags=0x21)
        listener._handle_key_event(0xA1, True, False, flags=0x20)
        listener._handle_key_event(0xA1, False, True, flags=0x80)
        listener._handle_key_event(0xA5, False, True, flags=0x81)
        # Tap 2 -> lock(rid2)
        listener._handle_key_event(0xA5, True, False, flags=0x21)
        listener._handle_key_event(0xA1, True, False, flags=0x20)
        self.assertTrue(listener.dictation_locked)
        # Release keys -> stays locked
        listener._handle_key_event(0xA1, False, True, flags=0x80)
        listener._handle_key_event(0xA5, False, True, flags=0x81)
        self.assertTrue(listener.dictation_locked)

        evs = []
        while not listener._cb_queue.empty():
            evs.append(listener._cb_queue.get_nowait())
        self.assertEqual(evs[0][0], "dictation_press")
        rid1 = evs[0][1][0]
        self.assertEqual(evs[1][0], "dictation_cancel")
        self.assertEqual(evs[1][1][0], rid1)
        self.assertEqual(evs[2][0], "dictation_press")
        rid2 = evs[2][1][0]
        self.assertNotEqual(rid1, rid2)
        self.assertEqual(evs[3], ("dictation_lock", (rid2, None)))

        # Esc cancels lock cleanly
        self.assertEqual(listener._handle_key_event(0x1B, True, False, flags=0x00), 1)
        self.assertEqual(listener._handle_key_event(0x1B, False, True, flags=0x80), 1)
        self.assertFalse(listener.dictation_locked)
        self.assertEqual(listener._cb_queue.get_nowait(), ("lock_cancel", "dictation"))

        # 2. End-to-end daemon callbacks: 0ms bounce never cancels locked recording; unlock pastes; Esc discards WAV
        pasted_texts: list[str] = []
        discarded_paths: list[Path] = []

        async def _driver(daemon, fake_cap, pcm_cb_holder, callbacks, stop_file):
            for _ in range(100):
                if "tagged_dictation" in callbacks:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(callbacks["tagged_dictation"])
            # Tap 1 (0ms bounce)
            callbacks["dict_press"]("rid-1")
            callbacks["dict_release"](0.0, "rid-1", cancel=True)
            # Tap 2 (lock)
            callbacks["dict_press"]("rid-2")
            callbacks["dict_lock"]("rid-2")
            rec_locked = fake_cap.recording
            self.assertIsNotNone(rec_locked)
            self.assertTrue(rec_locked.locked)
            # Push PCM
            pcm_cb_holder[0](_make_speech_pcm(0.5))
            # Stale bounce from rid-1 AND 0ms bounce on rid-2 must NOT cancel locked recording!
            callbacks["dict_release"](0.0, "rid-1", cancel=True)
            callbacks["dict_release"](0.0, "rid-2", cancel=True)
            self.assertFalse(rec_locked.closed)
            self.assertIs(fake_cap.recording, rec_locked)
            # Intentional unlock
            with patch.object(daemon.stt, "transcribe_pcm", return_value="Locked dictation succeeded."):
                callbacks["dict_release"](0.8, "rid-2", cancel=False)
                await asyncio.sleep(0.15)
            self.assertEqual(pasted_texts, ["Locked dictation succeeded."])

            # Now lock rid-3 and press Esc -> discards WAV & does NOT paste!
            callbacks["dict_press"]("rid-3")
            callbacks["dict_lock"]("rid-3")
            rec_esc = fake_cap.recording
            pcm_cb_holder[0](_make_speech_pcm(0.5))
            discarded_paths.append(rec_esc.path)
            callbacks["lock_cancel"]("dictation")
            rec_esc.writer.join(timeout=2.0)
            await asyncio.sleep(0.05)
            self.assertTrue(rec_esc.discard)
            self.assertFalse(rec_esc.path.exists())
            self.assertEqual(daemon.bus.state, "idle")
            stop_file.write_text("stop", encoding="utf-8")

        def _paste(txt, trailing_space=True, **_kw):
            pasted_texts.append(txt)
            return {"ok": True, "action": "pasted", "chars": len(txt), "text": txt}

        rc, _, _ = self._run_daemon_driver(_driver, paste_side_effect=_paste)
        self.assertEqual(rc, 0)
        self.assertEqual(pasted_texts, ["Locked dictation succeeded."])
        self.assertTrue(discarded_paths and not discarded_paths[0].exists())

    def test_two_immediately_consecutive_dictations_zero_cross_contamination(self) -> None:
        """Two immediately consecutive dictations isolate frames, sessions, recording_ids, and HUD states."""
        pasted: list[tuple[str, int]] = []
        bus_snapshots: list[tuple[str, str, str]] = []

        async def _driver(daemon, fake_cap, pcm_cb_holder, callbacks, stop_file):
            for _ in range(100):
                if "dict_press" in callbacks:
                    break
                await asyncio.sleep(0.01)

            def fake_transcribe(pcm, sample_rate=16000, channels=1):
                # Distinct signature by amplitude/duration so any cross-contamination fails immediately
                first_sample = struct.unpack("<h", pcm[:2])[0]
                if first_sample == 3000:
                    time.sleep(0.08)
                    return "First dictation."
                if first_sample == 6000:
                    return "Second dictation."
                return f"Unexpected sample {first_sample}"

            with patch.object(daemon.stt, "transcribe_pcm", side_effect=fake_transcribe):
                # Dictation 1
                callbacks["dict_press"]("c-1")
                pcm_cb_holder[0](_make_speech_pcm(0.3, amp=3000))
                callbacks["dict_release"](0.6, "c-1", cancel=False)

                # Immediately start Dictation 2 before Dictation 1 finishes pasting!
                callbacks["dict_press"]("c-2")
                bus_snapshots.append((daemon.bus.state, daemon.bus.detail, daemon.bus.snapshot().get("recording_id", "")))
                pcm_cb_holder[0](_make_speech_pcm(0.3, amp=6000))
                await asyncio.sleep(0.15)  # Dictation 1 finishes in background while #2 is still active!
                self.assertEqual(daemon.bus.state, "transcribing")
                callbacks["dict_release"](0.6, "c-2", cancel=False)
                await asyncio.sleep(0.15)
            stop_file.write_text("stop", encoding="utf-8")

        def _paste(txt, trailing_space=True, **_kw):
            pasted.append((txt, len(txt)))
            return {"ok": True, "action": "pasted", "chars": len(txt), "text": txt}

        rc, _, _ = self._run_daemon_driver(_driver, paste_side_effect=_paste)
        self.assertEqual(rc, 0)
        self.assertEqual([t for t, _ in pasted], ["First dictation.", "Second dictation."])

    def test_bug_a_tiny_silent_misclick_and_short_empty_discard_without_audio_saved(self) -> None:
        """0.08s silent misclick and <5s empty clip discard cleanly: 0 saved WAVs, no Audio saved, no ERROR log."""
        bus_history: list[tuple[str, str]] = []
        recovery_wavs_after: list[Path] = []
        pasted: list[str] = []

        async def _driver(daemon, fake_cap, pcm_cb_holder, callbacks, stop_file):
            for _ in range(100):
                if "dict_press" in callbacks:
                    break
                await asyncio.sleep(0.01)

            orig_set = daemon.bus.set_state

            def _spy_set(state, detail="", **kw):
                bus_history.append((state, detail))
                return orig_set(state, detail, **kw)

            daemon.bus.set_state = _spy_set

            # 1. 0.08s tiny low-amplitude misclick (like 17:44:00 log: peak ~0.00159, rms ~0.00023)
            misclick_pcm = struct.pack("<hh", 52, -52) * int(0.08 * 16000 / 2)
            with self.assertNoLogs(gideon_win.logger, level="ERROR"):
                callbacks["dict_press"]("misclick-1")
                pcm_cb_holder[0](misclick_pcm)
                callbacks["dict_release"](0.08, "misclick-1", cancel=False)
                await asyncio.sleep(0.12)
            self.assertEqual(daemon.bus.state, "idle")

            # 2. Short (<5s, <2s active) clip where STT returns empty string -> discards cleanly without Audio saved
            short_pcm = _make_speech_pcm(1.0, amp=4000)
            with (
                patch.object(daemon.stt, "transcribe_pcm", return_value=""),
                self.assertNoLogs(gideon_win.logger, level="ERROR"),
            ):
                callbacks["dict_press"]("short-empty-1")
                pcm_cb_holder[0](short_pcm)
                callbacks["dict_release"](1.0, "short-empty-1", cancel=False)
                await asyncio.sleep(0.15)
            self.assertEqual(daemon.bus.state, "idle")

            # 3. Substantial (>=5s) clip where STT returns empty -> DOES retain recovery WAV & flash Audio saved
            long_pcm = _make_speech_pcm(5.2, amp=4000)
            with patch.object(daemon.stt, "transcribe_pcm", return_value=""):
                callbacks["dict_press"]("long-empty-1")
                pcm_cb_holder[0](long_pcm)
                callbacks["dict_release"](5.2, "long-empty-1", cancel=False)
                await asyncio.sleep(0.15)

            rec_dir = gideon_win.RUNTIME_ROOT / "dictation-recovery"
            if rec_dir.exists():
                recovery_wavs_after.extend(sorted(rec_dir.glob("*.wav")))
            stop_file.write_text("stop", encoding="utf-8")

        rc, _, _ = self._run_daemon_driver(
            _driver,
            paste_side_effect=lambda txt, trailing_space=True, **_kw: (pasted.append(txt) or {"ok": True}),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(pasted, [])
        # Only the 5.2s substantial clip retained a WAV; misclick & 1.0s short empty produced 0 WAVs
        self.assertEqual(len(recovery_wavs_after), 1)
        self.assertIn("long-empty-1", recovery_wavs_after[0].name)
        audio_saved_indices = [i for i, (_st, det) in enumerate(bus_history) if det == "Audio saved"]
        self.assertEqual(len(audio_saved_indices), 1)
        # No "Audio saved" flashed before the substantial 5.2s clip
        self.assertTrue(all(det != "Audio saved" for _st, det in bus_history[: audio_saved_indices[0]]))

    def test_bug_b_cumulative_gemini_live_input_transcription_dedup_non_destructive(self) -> None:
        """Cumulative 2-turn inputTranscription strips only exact prior sealed prefix without mutating history."""
        s1 = (
            "Also, I've seen it just goes much more into the recovery mode now than it did before. "
            "What the fuck is that about?"
        )
        s2_cumulative = f"{s1} And also we should fix the HUD."

        def on_audio(_ws, idx, _pcm):
            if idx == 1:
                return [
                    {"serverContent": {"inputTranscription": {"text": s1}}},
                    {"serverContent": {"turnComplete": True}},
                ]
            if idx == 2:
                return [
                    {"serverContent": {"inputTranscription": {"text": s2_cumulative}}},
                    {"serverContent": {"turnComplete": True}},
                ]
            return ()

        def on_end(_ws):
            return [
                {"serverContent": {"inputTranscription": {"text": s2_cumulative}}},
                {"serverContent": {"generationComplete": True}},
            ]

        interims: list[str] = []
        ws = ScriptedLiveWebSocket(on_audio=on_audio, on_stream_end=on_end)
        sess = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=["Gideon"],
            on_interim=interims.append,
            ws_connector=lambda _url: ws,
            continuous=True,
        )
        sess.start_preconnect()
        sess.push_pcm(_make_speech_pcm(0.5))
        time.sleep(0.06)
        sess.push_pcm(_make_speech_pcm(0.5))
        time.sleep(0.06)
        sess.push_pcm(_make_speech_pcm(0.2))
        res = sess.finish_result(timeout_s=2.0)

        self.assertTrue(res.verified)
        self.assertEqual([seg.text for seg in res.segments], [s1, "And also we should fix the HUD."])
        self.assertEqual(res.text, f"{s1} And also we should fix the HUD.")
        self.assertEqual(res.text.count("recovery mode"), 1)

        # Repeated 6-word openings must still remain intact (never stripped)
        self.assertEqual(
            stt_win._strip_sealed_prefix(
                "I think what we should do is B.",
                [stt_win.LiveSegment("I think what we should do is A.", 100)],
            ),
            "I think what we should do is B.",
        )
        # Multi-segment cumulative prefix (sealed=2) also strips cleanly
        self.assertEqual(
            stt_win._strip_sealed_prefix(
                "First sentence. Second sentence. Third sentence.",
                [stt_win.LiveSegment("First sentence.", 10), stt_win.LiveSegment("Second sentence.", 20)],
            ),
            "Third sentence.",
        )


class TestDictationHudHeartbeatAndRendering(unittest.TestCase):
    def test_five_minute_healthy_heartbeat_never_hides_and_stale_mic_transitions(self) -> None:
        """5-minute heartbeat with zero transcript events stays visible; stale mic transitions to Mic stalled."""
        mono = [100.0]
        wall = [1700000000.0]
        ctrl = hud_win.HudStateController(
            stale_state_s=60.0,
            dynamic_island_active=True,
            hide_in_fullscreen=False,
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: mono[0],
            wall_clock=lambda: wall[0],
        )

        rec = gideon_win.DictationRecording(epoch=1, rate=16000, recording_id="rec-300s")
        rec.locked = True
        try:
            # 300s of healthy capture with ZERO transcript text
            for sec in range(300):
                rec.push_pcm(_make_silence_pcm(0.5))
                rec.last_frame = mono[0]
                beat = rec.heartbeat(mono[0])
                payload = {
                    **beat,
                    "state": "transcribing",
                    "detail": "Transcribing (Locked)",
                    "transcript": "",
                    "engine": "gemini_transcribe_live",
                    "model": "gemini-transcribe-live-1",
                    "ts": wall[0],
                    "pid": 4242,
                }
                ctrl.ingest_payload(payload, now=mono[0])
                m = ctrl.step(now=mono[0])
                self.assertTrue(m.visible, f"Pill hid prematurely at t={sec}s")
                self.assertEqual(m.opacity, 1.0)
                self.assertEqual(m.dictation_mode, "locked")
                mono[0] += 1.0
                wall[0] += 1.0

            # Mic stalls (last_frame_age_ms > 2000) -> transitions cleanly to Mic stalled
            beat_stalled = rec.heartbeat(rec.last_frame + 2.2)
            self.assertGreater(beat_stalled["last_frame_age_ms"], 2000)
            self.assertEqual(beat_stalled["capture_health"], "Mic stalled")
            ctrl.ingest_payload(
                {
                    **beat_stalled,
                    "state": "transcribing",
                    "detail": beat_stalled["capture_health"],
                    "transcript": "",
                    "engine": "gemini_transcribe_live",
                    "model": "gemini-transcribe-live-1",
                    "ts": wall[0],
                    "pid": 4242,
                },
                now=mono[0],
            )
            m_stalled = ctrl.step(now=mono[0])
            self.assertTrue(m_stalled.visible)
            self.assertEqual(m_stalled.dictation_mode, "mic stalled")
            self.assertEqual(m_stalled.primary_text, "Mic stalled")
            self.assertEqual(m_stalled.accent_hex, "#FB7185")

            # Daemon itself stops heartbeating (> 6s) -> controller marks stale and hides pill after fade
            mono[0] += 7.0
            wall[0] += 7.0
            _ = ctrl.step(now=mono[0])
            mono[0] += 0.25
            wall[0] += 0.25
            m_dead = ctrl.step(now=mono[0])
            self.assertFalse(m_dead.visible)
            self.assertEqual(m_dead.state, "idle")
        finally:
            rec.close(discard=True)
            rec.writer.join(timeout=2.0)

    def test_hud_dictation_status_states_controller_and_pillow_rendering(self) -> None:
        """Finalizing Live, Transcribing recorded audio, Live stalled, Retrying, Mic stalled, Recovering, Audio saved, Copy failed, Needs attention render cleanly."""
        cases = [
            ("Finalizing", "dictation", "stopping", "Finalizing Live", "#9B72CF"),
            ("Transcribing recorded audio", "groq", "stopping", "Transcribing recorded audio", "#9B72CF"),
            ("Live stalled", "gemini_transcribe_live", "live stalled", "Live stalled", "#FBBF24"),
            ("Retrying", "gemini_transcribe_live", "retrying", "Retrying", "#FBBF24"),
            ("Mic stalled", "gemini_transcribe_live", "mic stalled", "Mic stalled", "#FB7185"),
            ("Recovering", "dictation", "recovering", "Recovering", "#FBBF24"),
            ("Audio saved", "dictation", "audio saved", "Audio saved", "#FBBF24"),
            ("Copy failed", "dictation", "copy failed", "Copy failed", "#FB7185"),
            ("Audio failed", "dictation", "audio failed", "Audio failed", "#FB7185"),
            ("Needs attention", "dictation", "needs attention", "Needs attention", "#FB7185"),
        ]
        screen = (0, 0, 1920, 1080)
        renderer = hud_win._PillowRenderer()
        try:
            font = hud_win._load_pil_font("primary", 26)
            for raw_detail, engine, exp_mode, exp_primary, exp_hex in cases:
                ctrl = hud_win.HudStateController(
                    dynamic_island_active=True,
                    hide_in_fullscreen=False,
                    fullscreen_checker=lambda: False,
                    pid_alive_checker=lambda _pid: True,
                )
                ctrl.ingest_payload(
                    {
                        "state": "transcribing",
                        "detail": raw_detail,
                        "engine": engine,
                        "model": "gemini-transcribe-live-1" if engine == "gemini_transcribe_live" else "dictation",
                        "ts": time.time(),
                        "pid": 100,
                    }
                )
                m = ctrl.step()
                self.assertEqual(m.dictation_mode, exp_mode)
                self.assertEqual(m.primary_text, exp_primary)
                self.assertEqual(m.accent_hex, exp_hex)

                geom = hud_win.compute_pill_geometry(m, screen)
                rgba = hud_win.render_rgba_image(m, geom.width, geom.height)
                self.assertEqual(rgba.size, (geom.width, geom.height))
                self.assertGreater(rgba.getbbox()[2], 0)

                bgra = renderer.paint_to_dib(m, geom.width, geom.height)
                self.assertEqual(len(bgra), geom.width * geom.height * 4)

                # Verify primary text fits without ellipsis truncation inside pill
                layout = hud_win._pill_content_layout(
                    state=m.state,
                    secondary_text=m.secondary_text,
                    show_bars=m.show_bars,
                    show_pulse_dot=m.show_pulse_dot,
                    dictation_mode=hud_win._effective_dictation_mode(m),
                    scale=1.0,
                )
                warn_w = 19.0 if exp_mode in hud_win._DICTATION_WARNINGS else 0.0
                avail_1x = geom.pill_w - layout.left_w - layout.right_w - warn_w
                self.assertEqual(
                    hud_win._ellipsize_to_width(m.primary_text, font, avail_1x * 2.0),
                    m.primary_text,
                    f"Label {m.primary_text!r} truncated at pill width {geom.pill_w}px",
                )
        finally:
            renderer.close()


class TestDictationLatencyAndTailTimeoutFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(os.environ, LOCALAPPDATA=self._tmp.name)
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_short_trailing_filler_after_sealed_segment_completes_without_groq(self) -> None:
        """A short trailing sigh/filler (<=1.0s) after a sealed sentence completes cleanly without Groq fallback."""
        # Case A: Server sends generationComplete after audioStreamEnd with no new final text.
        def on_audio(_ws, idx, _pcm):
            if idx == 1:
                return [
                    {"serverContent": {"inputTranscription": {"text": "Also maybe you could include."}}},
                    {"serverContent": {"turnComplete": True}},
                ]
            return ()

        ws_a = ScriptedLiveWebSocket(on_audio=on_audio)
        sess_a = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws_a, continuous=True
        )
        t_a = stt_win.ContinuousLiveTranscriber(lambda: sess_a, rate=16000)
        t_a.start_preconnect()
        c1 = _make_speech_pcm(1.0)
        c2 = _make_speech_pcm(0.5)  # trailing sigh/filler after sealed segment
        t_a.push_pcm(c1)
        time.sleep(0.05)
        t_a.push_pcm(c2)
        res_a = t_a.resolve(c1 + c2, lambda: self.fail("should not fall back to Groq"), "groq")
        self.assertEqual(res_a.backend, "gemini_transcribe_live")
        self.assertEqual(res_a.text, "Also maybe you could include.")

        # Case B: Server never sends generationComplete after audioStreamEnd for a <=1.0s filler tail -> sealed_filler_tail.
        ws_b = ScriptedLiveWebSocket(on_audio=on_audio, hang_on_finish=True)
        sess_b = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws_b, continuous=True
        )
        t_b = stt_win.ContinuousLiveTranscriber(lambda: sess_b, rate=16000)
        t_b.start_preconnect()
        t_b.push_pcm(c1)
        time.sleep(0.05)
        t_b.push_pcm(c2)
        t0 = time.monotonic()
        res_b = t_b.resolve(c1 + c2, lambda: self.fail("should not fall back to Groq on short filler"), "groq")
        elapsed_b = time.monotonic() - t0
        self.assertEqual(res_b.backend, "gemini_transcribe_live")
        self.assertEqual(res_b.text, "Also maybe you could include.")
        self.assertEqual(res_b.sessions[0].reason, "sealed_filler_tail")
        self.assertLess(elapsed_b, 2.0)

        # Case C: Long unsealed speech (>1.25s) after sealed segment MUST STILL fall back to Groq!
        ws_c = ScriptedLiveWebSocket(on_audio=on_audio)
        sess_c = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws_c, continuous=True
        )
        t_c = stt_win.ContinuousLiveTranscriber(lambda: sess_c, rate=16000)
        t_c.start_preconnect()
        c_long = _make_speech_pcm(2.5)
        t_c.push_pcm(c1)
        time.sleep(0.05)
        t_c.push_pcm(c_long)
        res_c = t_c.resolve(c1 + c_long, lambda: "Full recovered sentence.", "groq")
        self.assertEqual(res_c.backend, "groq")
        self.assertEqual(res_c.text, "Full recovered sentence.")

    def test_hedged_groq_fallback_cuts_over_on_stalled_tail(self) -> None:
        """When Gemini hangs past hedge delay, Groq runs in parallel and cuts over well before 3.5s."""
        ws_hang = ScriptedLiveWebSocket(hang_on_finish=True)
        sess = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws_hang, continuous=True
        )
        t = stt_win.ContinuousLiveTranscriber(lambda: sess, rate=16000)
        t.start_preconnect()
        pcm = _make_speech_pcm(2.0)
        t.push_pcm(pcm)
        recovering_events: list[bool] = []
        t.on_recovering = lambda: recovering_events.append(True)

        def fast_groq() -> str:
            time.sleep(0.05)
            return "Hedged Groq recovery."

        with patch.dict(os.environ, {"GIDEON_STT_HEDGE_DELAY_S": "0.15", "GIDEON_STT_HEDGE_CUTOVER_S": "0.35"}):
            t0 = time.monotonic()
            res = t.resolve(pcm, fast_groq, "groq")
            elapsed = time.monotonic() - t0

        self.assertEqual(res.backend, "groq")
        self.assertEqual(res.text, "Hedged Groq recovery.")
        self.assertEqual(res.fallback_reason, "tail_timeout")
        self.assertTrue(recovering_events)
        self.assertLess(elapsed, 1.2)

    def test_dictation_recording_attach_session_replays_frames_in_order(self) -> None:
        """DictationRecording buffers PCM before STT session attaches and replays frames in exact order."""
        pushed: list[bytes] = []

        class FakeSession:
            def push_pcm(self, chunk: bytes) -> None:
                pushed.append(chunk)

            def cancel(self) -> None:
                pass

        with patch.object(gideon_win, "RUNTIME_ROOT", Path(self._tmp.name) / "gideon-win"):
            rec = gideon_win.DictationRecording(epoch=1, rate=16000, session=None)
            f1 = _make_speech_pcm(0.1)
            f2 = _make_speech_pcm(0.1, amp=7000)
            f3 = _make_speech_pcm(0.1, amp=9000)
            rec.push_pcm(f1)
            rec.push_pcm(f2)
            rec.attach_session(FakeSession())
            rec.push_pcm(f3)
            rec.purge()

        self.assertEqual(pushed, [f1, f2, f3])
        self.assertIsNotNone(rec.first_frame_perf)

    def test_short_audible_dictation_not_silently_discarded(self) -> None:
        """Short loud one-word utterances (0.48s, 0.12s speech burst) must NOT be discarded as misclicks."""
        pcm = _make_silence_pcm(0.18) + _make_speech_pcm(0.12, amp=3000) + _make_silence_pcm(0.18)
        dur_s, peak, rms, active_s, is_silent = gideon_win._classify_dictation_audio(pcm, 16000)
        self.assertGreaterEqual(dur_s, 0.45)
        self.assertGreater(peak, 0.05)
        self.assertFalse(is_silent, f"Audible short speech was discarded (active={active_s}, peak={peak}, rms={rms})")

        # Pure silence still discarded
        _, _, _, _, silent_only = gideon_win._classify_dictation_audio(_make_silence_pcm(0.5), 16000)
        self.assertTrue(silent_only)

    def test_smart_cumulative_revision_replaces_prior_segment_without_duplicating(self) -> None:
        """Gemini SMART 1-word edits or dropped pause artifacts in cumulative finals never duplicate paragraphs."""
        # Case 1: Single-word SMART revision ("I don't not GitHub" -> "I don't mean GitHub")
        v1 = (
            "Okay nice, can you now push this to main? If it wasn't already. "
            "I don't not GitHub, I mean just main. Oh and also, while you're at it, "
            "I am quite confused as to how the sandbox mode and the normal mode differ. "
            "And preferably, I would want both of these things to be collapsed."
        )
        v2 = v1.replace("I don't not GitHub", "I don't mean GitHub")

        def on_audio_1(_ws, idx, _pcm):
            if idx == 1:
                return [
                    {"serverContent": {"inputTranscription": {"text": v1}}},
                    {"serverContent": {"turnComplete": True}},
                ]
            return ()

        ws1 = ScriptedLiveWebSocket(
            on_audio=on_audio_1,
            on_stream_end=lambda _: [
                {"serverContent": {"inputTranscription": {"text": v2}}},
                {"serverContent": {"generationComplete": True}},
            ],
        )
        sess1 = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws1, continuous=True
        )
        sess1.start_preconnect()
        sess1.push_pcm(_make_speech_pcm(1.0))
        time.sleep(0.05)
        sess1.push_pcm(_make_speech_pcm(0.5))
        res1 = sess1.finish_result(timeout_s=2.0)
        self.assertTrue(res1.verified)
        self.assertEqual(res1.text, v2)
        self.assertEqual(res1.text.count("Okay nice"), 1)

        # Case 2: Pause artifact ("Over and out.") revised into continuation
        p1 = "Okay, now that you've done that, is there anything else that you reckon is a good idea to implement as well? Over and out."
        p2 = "Okay, now that you've done that, is there anything else that you reckon is a good idea to implement as well? In terms of UI and how it looks, for example."

        def on_audio_2(_ws, idx, _pcm):
            if idx == 1:
                return [
                    {"serverContent": {"inputTranscription": {"text": p1}}},
                    {"serverContent": {"turnComplete": True}},
                ]
            return ()

        ws2 = ScriptedLiveWebSocket(
            on_audio=on_audio_2,
            on_stream_end=lambda _: [
                {"serverContent": {"inputTranscription": {"text": p2}}},
                {"serverContent": {"generationComplete": True}},
            ],
        )
        sess2 = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws2, continuous=True
        )
        sess2.start_preconnect()
        sess2.push_pcm(_make_speech_pcm(1.0))
        time.sleep(0.05)
        sess2.push_pcm(_make_speech_pcm(1.0))
        res2 = sess2.finish_result(timeout_s=2.0)
        self.assertTrue(res2.verified)
        self.assertEqual(res2.text, p2)
        self.assertNotIn("Over and out.", res2.text)

        # Case 3: Forced rollover seam with 2 garbled cut-off words ("code's page" -> "codebase")
        joined = stt_win._join_overlap(
            "With a second I go into code, like the entire code's page",
            "Like the entire codebase is broken.",
        )
        self.assertEqual(joined, "With a second I go into code, Like the entire codebase is broken.")

    def test_fish_audio_default_model_and_voice_id(self) -> None:
        """Default Fish Audio TTS config uses s3-pro-free and the updated voice reference ID."""
        import tts_win

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FISH_MODEL", None)
            os.environ.pop("FISH_REF_ID", None)
            self.assertEqual(tts_win.FISH_MODEL, "s3-pro-free")
            self.assertEqual(tts_win.FISH_REF_ID, "7e9fe06681074145b0227d3685b3b570")

    def test_post_stop_elapsed_and_healthy_capture_retry_display(self) -> None:
        """Healthy capture keeps Recording · Locked + elapsed M:SS + purple through retries; post-stop shows Ns without %."""
        screen = (0, 0, 1920, 1080)
        for stream_h, exp_badge in (
            ("healthy", "1:12"),
            ("Live stalled", "Reconnecting · 1:12"),
            ("Retrying", "Reconnecting · 1:12"),
            ("Local audio", "Recording locally · 1:12"),
        ):
            ctrl = hud_win.HudStateController(
                dynamic_island_active=True,
                hide_in_fullscreen=False,
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
            )
            ctrl.ingest_payload({
                "state": "transcribing",
                "detail": "Transcribing (Locked)",
                "engine": "gemini_transcribe_live",
                "model": "gemini-transcribe-live-1",
                "recording_id": "rec-retry",
                "recording_active": True,
                "capture_health": "healthy",
                "stream_health": stream_h,
                "elapsed_s": 72.4,
                "heartbeat_seq": 72,
                "ts": time.time(),
                "pid": 100,
            })
            m = ctrl.step()
            self.assertEqual(m.accent_hex, "#9B72CF")
            self.assertEqual(m.primary_text, "Recording")
            self.assertEqual(m.secondary_text, exp_badge)
            self.assertEqual(m.dictation_mode, "locked")
            self.assertNotIn("%", m.primary_text)
            geom = hud_win.compute_pill_geometry(m, screen)
            rgba = hud_win.render_rgba_image(m, geom.width, geom.height)
            self.assertEqual(rgba.size, (geom.width, geom.height))

        # At 0s elapsed: no trailing timestamp
        ctrl0 = hud_win.HudStateController(
            dynamic_island_active=True,
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
        )
        ctrl0.ingest_payload({
            "state": "transcribing",
            "detail": "Transcribing",
            "engine": "gemini_transcribe_live",
            "model": "gemini-transcribe-live-1",
            "recording_id": "rec-0",
            "recording_active": True,
            "capture_health": "healthy",
            "stream_health": "healthy",
            "elapsed_s": 0.2,
            "heartbeat_seq": 1,
            "ts": time.time(),
            "pid": 100,
        })
        m0 = ctrl0.step()
        self.assertEqual(m0.primary_text, "Recording")
        self.assertEqual(m0.accent_hex, "#9B72CF")

        # Post-stop slow steps show elapsed seconds without invented percentages
        for raw_detail, exp_prefix, act_name in (
            ("Finalizing", "Finalizing Live · 3s", "finalizing"),
            ("Transcribing recorded audio", "Transcribing recorded audio · 5s", "transcribing_audio"),
        ):
            ctrl_p = hud_win.HudStateController(
                dynamic_island_active=True,
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
            )
            ctrl_p.ingest_payload({
                "state": "transcribing",
                "detail": raw_detail,
                "engine": "dictation",
                "model": "groq" if act_name == "transcribing_audio" else "gemini-transcribe-live-1",
                "elapsed_s": 3.4 if act_name == "finalizing" else 5.8,
                "activity": hud_win.HudActivity(
                    operation_id="rec-p",
                    mode="dictation",
                    domain="dictation",
                    action=act_name,
                    phase="finalizing",
                ).to_dict(),
                "ts": time.time(),
                "pid": 100,
            })
            mp = ctrl_p.step()
            self.assertEqual(mp.primary_text, exp_prefix)
            self.assertNotIn("%", mp.primary_text)
            self.assertEqual(mp.accent_hex, "#9B72CF")

    def test_retain_rejects_missing_or_empty_wav_and_emits_audio_failed(self) -> None:
        """rec.retain() returns False for missing/write-failed/header-only WAV; failure path never emits Audio saved."""
        with patch.object(gideon_win, "RUNTIME_ROOT", Path(self._tmp.name) / "gideon-win"):
            # Missing WAV (no frames pushed)
            rec_empty = gideon_win.DictationRecording(epoch=1, rate=16000, recording_id="empty-wav")
            rec_empty.close(discard=False)
            self.assertFalse(rec_empty.retain())

            # Header-only 44-byte WAV
            rec_hdr = gideon_win.DictationRecording(epoch=2, rate=16000, recording_id="hdr-wav")
            rec_hdr.path.parent.mkdir(parents=True, exist_ok=True)
            rec_hdr.path.write_bytes(b"\x00" * 44)
            rec_hdr.close(discard=False)
            self.assertFalse(rec_hdr.retain())

            # write_failed flag set
            rec_wf = gideon_win.DictationRecording(epoch=3, rate=16000, recording_id="wf-wav")
            rec_wf.push_pcm(_make_speech_pcm(0.2))
            rec_wf.write_failed = True
            rec_wf.close(discard=False)
            self.assertFalse(rec_wf.retain())

            # Real substantial WAV passes retain()
            rec_ok = gideon_win.DictationRecording(epoch=4, rate=16000, recording_id="ok-wav")
            rec_ok.push_pcm(_make_speech_pcm(0.3))
            rec_ok.close(discard=False)
            self.assertTrue(rec_ok.retain())
            self.assertGreater(rec_ok.path.stat().st_size, 44)
            rec_ok.delete()

        # Daemon path: when rec.retain() returns False on substantial clip failure, emit Audio failed (red), never Audio saved
        bus_history: list[tuple[str, str]] = []
        orig_retain = gideon_win.DictationRecording.retain

        def _fail_retain(self_rec):
            orig_retain(self_rec)
            return False

        async def _driver(daemon, _fake_cap, pcm_cb_holder, callbacks, _stop_file):
            daemon.stt.transcribe_pcm = MagicMock(return_value="")
            orig_set_state = daemon.bus.set_state

            def _spy_set_state(state, detail="", **kw):
                bus_history.append((state, detail))
                return orig_set_state(state, detail, **kw)

            daemon.bus.set_state = _spy_set_state
            while "dict_press" not in callbacks:
                await asyncio.sleep(0.01)
            callbacks["dict_press"]("retain-fail-1")
            pcm_cb_holder[0](_make_speech_pcm(5.2))
            callbacks["dict_release"](5.2, "retain-fail-1")
            deadline = time.monotonic() + 3.0
            while not any(d == "Audio failed" for _s, d in bus_history) and time.monotonic() < deadline:
                await asyncio.sleep(0.02)

        with patch.object(gideon_win.DictationRecording, "retain", _fail_retain):
            TestDictationDaemonAndHotkeyReliability()._run_daemon_driver(_driver)
        self.assertTrue(any(st == "error" and d == "Audio failed" for st, d in bus_history))
        self.assertFalse(any(d == "Audio saved" for _s, d in bus_history))

    def test_hedged_parallel_gemini_win_records_timing_and_never_calls_on_recovering(self) -> None:
        """When parallel hedge starts after hedge_delay_s and Gemini still wins, timing separates both and on_recovering is skipped."""
        hedge_started = threading.Event()
        release_live = threading.Event()

        class DelayedFinishWebSocket(ScriptedLiveWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                rt = payload.get("realtimeInput") or {}
                if rt.get("audioStreamEnd"):
                    self.sent_payloads.append(payload)

                    async def _delayed_final() -> None:
                        await asyncio.sleep(0.28)
                        self.push_server({
                            "serverContent": {
                                "inputTranscription": {"text": "Gemini won after hedge started."},
                                "generationComplete": True,
                            }
                        })

                    asyncio.create_task(_delayed_final())
                    return
                await super().send(raw)

        ws = DelayedFinishWebSocket()
        sess = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: ws, continuous=True
        )
        t = stt_win.ContinuousLiveTranscriber(lambda: sess, rate=16000)
        t.start_preconnect()
        pcm = _make_speech_pcm(1.0)
        t.push_pcm(pcm)
        time.sleep(0.05)

        recovering_called: list[bool] = []
        t.on_recovering = lambda: recovering_called.append(True)

        def slow_groq() -> str:
            hedge_started.set()
            release_live.wait(timeout=1.0)
            return "Slow Groq text that should not win."

        with patch.dict(os.environ, {"GIDEON_STT_HEDGE_DELAY_S": "0.10", "GIDEON_STT_HEDGE_CUTOVER_S": "0.80"}):
            res = t.resolve(pcm, slow_groq, "groq")
        release_live.set()

        self.assertTrue(hedge_started.is_set(), "Parallel hedge should have started before Gemini completed")
        self.assertEqual(res.backend, "gemini_transcribe_live")
        self.assertEqual(res.text, "Gemini won after hedge started.")
        self.assertFalse(recovering_called, "on_recovering MUST NOT fire when Gemini wins")
        self.assertTrue(res.timing["batch_started"])
        self.assertTrue(res.timing["batch_parallel"])
        self.assertTrue(res.timing["live_completed"])
        self.assertFalse(res.timing["hedge_early_win"])
        self.assertEqual(res.timing["winning_backend"], "gemini_transcribe_live")
        self.assertIsNotNone(res.timing["live_final_ms"])
        self.assertIsNotNone(res.timing["batch_start_offset_ms"])
        self.assertGreaterEqual(res.timing["live_final_ms"], res.timing["batch_start_offset_ms"])

    def test_dictation_timing_diagnostic_event_zero_content_leakage(self) -> None:
        """record_diagnostic_event('dictation_timing', ...) and [DictationTiming] log contain zero transcript words."""
        secret_phrase = "zxqsecretphrase uniqueword99"
        events: list[tuple[str, dict[str, object]]] = []
        orig_rec = gideon_win.record_diagnostic_event

        def _spy_diag(event_name, **kwargs):
            if event_name == "dictation_timing":
                events.append((event_name, dict(kwargs)))
            return orig_rec(event_name, **kwargs)

        async def _driver(daemon, _fake_cap, pcm_cb_holder, callbacks, _stop_file):
            daemon.stt.transcribe_pcm = MagicMock(return_value=f"Please keep {secret_phrase} private.")
            while "dict_press" not in callbacks:
                await asyncio.sleep(0.01)
            callbacks["dict_press"]("timing-leak-1")
            pcm_cb_holder[0](_make_speech_pcm(0.4))
            callbacks["dict_release"](0.4, "timing-leak-1")
            deadline = time.monotonic() + 3.0
            while not events and time.monotonic() < deadline:
                await asyncio.sleep(0.02)

        with patch.object(gideon_win, "record_diagnostic_event", _spy_diag):
            with self.assertLogs("gideon.win", level="INFO") as log_cm:
                TestDictationDaemonAndHotkeyReliability()._run_daemon_driver(_driver)

        self.assertEqual(len(events), 1)
        _ev, kw = events[0]
        args = kw["args"]
        serialized = json.dumps(kw)
        self.assertNotIn("zxqsecretphrase", serialized)
        self.assertNotIn("uniqueword99", serialized)
        for key in (
            "recording_id",
            "outcome",
            "winning_backend",
            "fallback_reason",
            "captured_s",
            "active_s",
            "overflows",
            "rollovers",
            "live_completed",
            "live_final_ms",
            "batch_started",
            "batch_parallel",
            "batch_start_offset_ms",
            "batch_duration_ms",
            "batch_finish_offset_ms",
            "hedge_early_win",
            "resolve_total_ms",
            "paste_ms",
            "stop_to_paste_ms",
        ):
            self.assertIn(key, args)
        timing_logs = [m for m in log_cm.output if "[DictationTiming]" in m]
        self.assertTrue(timing_logs)
        for line in timing_logs:
            self.assertNotIn("zxqsecretphrase", line)
            self.assertNotIn("uniqueword99", line)


class TestGeminiTranscribeBatchAndHedgeHygiene(unittest.TestCase):
    def test_gemini_transcribe_1_payload_and_audio_transcription_parsing(self) -> None:
        stt = stt_win.WinSTT(backend="auto")
        captured: list[dict] = []
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.headers = {}
        fake_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "internal thought"},
                            {"audioTranscription": {"text": "Hello from Gemini batch."}},
                            {"text": "Should not override audioTranscription."},
                        ]
                    }
                }
            ]
        }

        def _fake_post(url, headers=None, json=None, timeout=None):
            captured.append({"url": url, "headers": headers, "json": json})
            return fake_resp

        fake_client = MagicMock(is_closed=False)
        fake_client.post.side_effect = _fake_post
        stt._http = fake_client

        with patch.object(stt_win, "_load_gemini_api_keys", return_value=("k1", "k2", "k3", "k4")):
            out = stt._transcribe_gemini_batch(_make_speech_pcm(1.0), 16000, 1)

        self.assertEqual(out, "Hello from Gemini batch.")
        self.assertEqual(len(captured), 1)
        self.assertIn("models/gemini-transcribe-1:generateContent", captured[0]["url"])
        self.assertEqual(captured[0]["headers"]["x-goog-api-key"], "k3")
        payload = captured[0]["json"]
        self.assertEqual(payload["generationConfig"], {"audioTranscriptionConfig": {"mode": "SMART"}})
        self.assertEqual(payload["contents"][0]["parts"][0]["inlineData"]["mimeType"], "audio/wav")

        # Fallback to plain text part if audioTranscription absent
        self.assertEqual(
            stt._extract_gemini_transcription_text(
                {"candidates": [{"content": {"parts": [{"text": "Fallback plain text."}]}}]}
            ),
            "Fallback plain text.",
        )

    def test_auto_stt_chain_falls_through_gemini_batch_groq_whispercpp_and_tracks_last_backend(self) -> None:
        wav = stt_win.pcm16_to_wav_bytes(_make_speech_pcm(1.0))
        stt = stt_win.WinSTT(backend="auto")
        order: list[str] = []

        with (
            patch.object(stt_win, "_load_gemini_api_keys", return_value=("k1", "k2", "k3")),
            patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test"}, clear=False),
            patch.object(stt_win, "_find_whisper_cli", return_value=Path("whisper-cli.exe")),
            patch.object(stt, "_transcribe_gemini_batch_wav", side_effect=lambda *_a, **_kw: (order.append("gemini_batch"), "thank you")[1]),
            patch.object(stt, "_transcribe_groq", side_effect=lambda *_a, **_kw: (order.append("groq"), None)[1]),
            patch.object(stt, "_transcribe_whispercpp_bytes", side_effect=lambda *_a, **_kw: (order.append("whispercpp"), "Local recovery worked.")[1]),
        ):
            text = stt.transcribe_wav_bytes(wav)
            self.assertEqual(text, "Local recovery worked.")
            self.assertEqual(order, ["gemini_batch", "groq", "whispercpp"])
            self.assertEqual(stt.last_backend, "whispercpp")
            self.assertEqual(stt.last_model, "whisper.cpp")

            # transcribe_with_live_fallback must report actual winning backend ("whispercpp"), never "groq"
            res_text, res_backend = stt.transcribe_with_live_fallback(None, _make_speech_pcm(1.0))
            self.assertEqual(res_text, "Local recovery worked.")
            self.assertEqual(res_backend, "whispercpp")
            self.assertEqual(stt.last_dictation_timing["winning_backend"], "whispercpp")

    def test_gemini_batch_429_respects_retry_after_and_cools_key(self) -> None:
        stt = stt_win.WinSTT(backend="gemini_batch")
        resp_429 = MagicMock(status_code=429, headers={"Retry-After": "45"})
        fake_client = MagicMock(is_closed=False)
        fake_client.post.return_value = resp_429
        stt._http = fake_client

        with patch.object(stt_win, "_load_gemini_api_keys", return_value=("k1", "k2", "k3")):
            self.assertIsNone(stt._transcribe_gemini_batch(_make_speech_pcm(1.0), 16000, 1))
            self.assertEqual(fake_client.post.call_count, 1)
            # Second call must skip cooling key without hitting HTTP
            self.assertIsNone(stt._transcribe_gemini_batch(_make_speech_pcm(1.0), 16000, 1))
            self.assertEqual(fake_client.post.call_count, 1)

    def test_hedge_cancelled_on_live_win_and_skipped_for_long_healthy_clips(self) -> None:
        # 1. Live wins after hedge started -> cancel_event is set
        seen_ev: list[threading.Event] = []

        class _DelayedWS(ScriptedLiveWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                if (payload.get("realtimeInput") or {}).get("audioStreamEnd"):
                    async def _done() -> None:
                        await asyncio.sleep(0.22)
                        self.push_server({
                            "serverContent": {
                                "inputTranscription": {"text": "Live still won."},
                                "generationComplete": True,
                            }
                        })
                    asyncio.create_task(_done())
                    return
                await super().send(raw)

        sess = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"], vocabulary=[], ws_connector=lambda _: _DelayedWS(), continuous=True
        )
        t = stt_win.ContinuousLiveTranscriber(lambda: sess, rate=16000)
        t.start_preconnect()
        pcm = _make_speech_pcm(1.0)
        t.push_pcm(pcm)
        time.sleep(0.04)

        def _fb(*, cancel_event: threading.Event | None = None) -> str:
            if cancel_event is not None:
                seen_ev.append(cancel_event)
            time.sleep(0.35)
            return "Late fallback"

        with patch.dict(os.environ, {"GIDEON_STT_HEDGE_DELAY_S": "0.08", "GIDEON_STT_HEDGE_CUTOVER_S": "0.90"}):
            res = t.resolve(pcm, _fb, "gemini_batch")
        self.assertEqual(res.backend, "gemini_transcribe_live")
        self.assertTrue(seen_ev and seen_ev[0].is_set())

        # 2. Healthy long clip (>30s) skips speculative hedge
        def _long_on_audio(_ws, idx, _pcm):
            return [
                {
                    "serverContent": {
                        "inputTranscription": {"text": f"word{idx}"},
                    }
                }
            ]

        class _LongOkWS(ScriptedLiveWebSocket):
            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                if (payload.get("realtimeInput") or {}).get("audioStreamEnd"):
                    async def _done() -> None:
                        await asyncio.sleep(0.25)
                        self.push_server({
                            "serverContent": {
                                "inputTranscription": {"text": "Long healthy clip finished cleanly."},
                                "generationComplete": True,
                            }
                        })
                    asyncio.create_task(_done())
                    return
                await super().send(raw)

        def _make_long_sess():
            return stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"],
                vocabulary=[],
                ws_connector=lambda _: _LongOkWS(on_audio=_long_on_audio),
                continuous=True,
            )

        t2 = stt_win.ContinuousLiveTranscriber(_make_long_sess, rate=16000)
        t2.start_preconnect()
        half_s = _make_speech_pcm(0.5)
        long_pcm = half_s * 62  # 31.0s
        for _ in range(62):
            t2.push_pcm(half_s)
            time.sleep(0.005)
        time.sleep(0.05)
        fb_called = False

        def _fb_long() -> str:
            nonlocal fb_called
            fb_called = True
            return "Must not run"

        with patch.dict(os.environ, {"GIDEON_STT_HEDGE_DELAY_S": "0.05"}):
            res2 = t2.resolve(long_pcm, _fb_long, "gemini_batch")
        self.assertFalse(fb_called)
        self.assertFalse(res2.timing["batch_parallel"])
        self.assertEqual(res2.backend, "gemini_transcribe_live")

    def test_rollover_factory_storm_guarded_by_cooldown_and_budget(self) -> None:
        calls = 0

        class _StubSess:
            def __init__(self) -> None:
                self.failed = False
                self.is_ready = True
                self._transport = 1
                self._events = 1

            def start_preconnect(self) -> None:
                pass

            def push_pcm(self, _chunk: bytes) -> None:
                pass

            def progress(self) -> tuple[float, float, float]:
                return (0.0, 0.0, 0.0)

            def finish_result(self, failure: str = ""):
                return stt_win.LiveSessionResult("", 0, 0, 0.0, 0, 0, (), 0, False, failure or "failed", 0)

            def cancel(self) -> None:
                pass

        def _factory():
            nonlocal calls
            calls += 1
            return _StubSess() if calls == 1 else None

        t = stt_win.ContinuousLiveTranscriber(_factory, rate=16000, rollover_cooldown_s=10.0)
        chunk = _make_speech_pcm(1.0)
        for _ in range(30):
            t.push_pcm(chunk)
        # 1 initial session + 1 rollover attempt at 25s (NOT repeated on 26s, 27s, 28s, 29s, 30s!)
        self.assertEqual(calls, 2)
        t.cancel()


if __name__ == "__main__":
    unittest.main()
