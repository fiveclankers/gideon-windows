import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import stt_win


class FakeLiveWebSocket:
    """In-memory mock WebSocket supporting async send/recv/close for BidiGenerateContent."""

    def __init__(
        self,
        *,
        setup_delay_s: float = 0.0,
        setup_error: dict | None = None,
        interim_texts: list[str] | None = None,
        final_text: str | None = "Play Tame Impala",
        hang_on_finish: bool = False,
    ) -> None:
        self.setup_delay_s = setup_delay_s
        self.setup_error = setup_error
        self.interim_texts = list(interim_texts or [])
        self.final_text = final_text
        self.hang_on_finish = hang_on_finish
        self.sent_payloads: list[dict] = []
        self.audio_chunks: list[bytes] = []
        self.closed = False
        self._incoming: asyncio.Queue[str] | None = None

    async def __aenter__(self):
        self._incoming = asyncio.Queue()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    async def send(self, raw: str) -> None:
        payload = json.loads(raw)
        self.sent_payloads.append(payload)
        assert self._incoming is not None

        if "setup" in payload:
            if self.setup_delay_s > 0:
                await asyncio.sleep(self.setup_delay_s)
            if self.setup_error is not None:
                await self._incoming.put(json.dumps(self.setup_error))
            else:
                await self._incoming.put(json.dumps({"setupComplete": {}}))
            return

        rt = payload.get("realtimeInput") or {}
        if "audio" in rt:
            data_b64 = rt["audio"].get("data", "")
            self.audio_chunks.append(base64.b64decode(data_b64))
            if self.interim_texts:
                txt = self.interim_texts.pop(0)
                await self._incoming.put(
                    json.dumps({"serverContent": {"interimInputTranscription": {"text": txt}}})
                )
        elif rt.get("audioStreamEnd"):
            if self.hang_on_finish:
                return
            for remaining in self.interim_texts:
                await self._incoming.put(
                    json.dumps({"serverContent": {"interimInputTranscription": {"text": remaining}}})
                )
            self.interim_texts.clear()
            if self.final_text is not None:
                await self._incoming.put(
                    json.dumps({"serverContent": {"inputTranscription": {"text": self.final_text}}})
                )
            await self._incoming.put(json.dumps({"serverContent": {"generationComplete": True}}))

    async def recv(self) -> str:
        assert self._incoming is not None
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True


class TestLiveVocabularyAndKeySelection(unittest.TestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        env = patch.dict(os.environ, LOCALAPPDATA=root.name)
        env.start()
        self.addCleanup(env.stop)
        with stt_win._VOCAB_CACHE_LOCK:
            stt_win._VOCAB_CACHE.clear()

    def test_select_live_stt_keys_slices_third_and_above(self) -> None:
        self.assertEqual(
            stt_win.select_live_stt_keys(["k1", "k2", "k3", "k4"]),
            ("k3", "k4"),
        )
        self.assertEqual(
            stt_win.select_live_stt_keys(["k1", "k2", "k3"]),
            ("k3",),
        )
        self.assertEqual(
            stt_win.select_live_stt_keys(["k1", "k2"]),
            ("k1", "k2"),
        )
        self.assertEqual(
            stt_win.select_live_stt_keys([" k1 ", "", "k1", "k2", "k3 "]),
            ("k3",),
        )
        self.assertEqual(stt_win.select_live_stt_keys([]), ())

    def test_build_live_stt_vocabulary_seeds_reads_tracks_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracks_file = Path(tmp) / "tracks.json"
            tracks_file.write_text(
                json.dumps(
                    {
                        "tracks": [
                            {"artist": "Tame Impala", "album": "Currents", "title": "Let It Happen"},
                            {"artist": "Tame Impala", "album": "Currents", "title": "The Less I Know The Better"},
                            {"artist": "Gideon", "album": "Live Mode", "title": "gideon"},  # dup seed
                            {"artist": "Khruangbin", "album": "Con Todo El Mundo", "title": "Maria Tambien"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            vocab = stt_win.build_live_stt_vocabulary(max_terms=25, tracks_path=tracks_file)
            self.assertEqual(vocab[:3], ["Gideon", "Antigravity", "Codex"])
            self.assertIn("Tame Impala", vocab)
            self.assertIn("Khruangbin", vocab)
            self.assertEqual(len(vocab), len({v.casefold() for v in vocab}))
            self.assertLessEqual(len(vocab), 25)

            # Mutating tracks.json within TTL should return cached copy
            tracks_file.write_text(
                json.dumps({"tracks": [{"artist": "New Artist", "album": "New", "title": "New"}]}),
                encoding="utf-8",
            )
            cached = stt_win.build_live_stt_vocabulary(max_terms=25, tracks_path=tracks_file)
            self.assertEqual(cached, vocab)
            self.assertNotIn("New Artist", cached)

    def test_build_live_stt_vocabulary_missing_or_corrupt_falls_back(self) -> None:
        missing = Path(tempfile.gettempdir()) / "nonexistent_gideon_tracks_xyz.json"
        vocab = stt_win.build_live_stt_vocabulary(max_terms=300, tracks_path=missing)
        self.assertEqual(vocab, list(stt_win._BASE_LIVE_VOCAB_TERMS))

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad_tracks.json"
            bad.write_text("{not valid json", encoding="utf-8")
            vocab2 = stt_win.build_live_stt_vocabulary(max_terms=300, tracks_path=bad)
            self.assertEqual(vocab2, list(stt_win._BASE_LIVE_VOCAB_TERMS))


class TestGeminiTranscribeLiveSession(unittest.TestCase):
    def _wait_ready(self, session: stt_win.GeminiTranscribeLiveSession, timeout_s: float = 2.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if session.is_ready or session.failed:
                return
            time.sleep(0.01)

    def test_zero_leakage_preconnect_and_interim_dedup_streaming(self) -> None:
        sockets: list[FakeLiveWebSocket] = []
        interims: list[str] = []

        def connector(url: str):
            ws = FakeLiveWebSocket(
                interim_texts=["Play", "Play", "Play Tame", "Play Tame Impala"],
                final_text="Play Tame Impala on mpv",
            )
            sockets.append(ws)
            return ws

        session = stt_win.GeminiTranscribeLiveSession(
            api_keys=["key-three"],
            vocabulary=["Gideon", "Tame Impala", "mpv"],
            on_interim=interims.append,
            sample_rate=16000,
            ws_connector=connector,
        )
        session.start_preconnect()
        self._wait_ready(session)

        self.assertTrue(session.is_ready)
        self.assertFalse(session.failed)
        self.assertIsNotNone(session.setup_ms)
        # Ack gate guarantee: zero audio bytes sent before push_pcm()
        self.assertEqual(session.bytes_sent, 0)
        self.assertEqual(len(sockets), 1)
        self.assertEqual(len(sockets[0].audio_chunks), 0)

        setup_msg = sockets[0].sent_payloads[0]["setup"]
        self.assertEqual(setup_msg["model"], "models/gemini-transcribe-live-1")
        self.assertEqual(setup_msg["generationConfig"], {"responseModalities": ["TEXT"]})
        self.assertEqual(
            setup_msg["inputAudioTranscription"],
            {
                "languageCodes": ["en-US"],
                "customVocabulary": ["Gideon", "Tame Impala", "mpv"],
                "mode": "SMART",
            },
        )

        chunk = b"\x01\x02" * 1280  # 80 ms at 16 kHz mono PCM16
        session.push_pcm(chunk)
        session.push_pcm(chunk)
        session.push_pcm(chunk)

        result = session.finish(timeout_s=2.0)
        self.assertEqual(result, "Play Tame Impala on mpv")
        self.assertEqual(session.bytes_sent, len(chunk) * 3)
        self.assertEqual(interims, ["Play", "Play Tame", "Play Tame Impala"])
        self.assertEqual(session.last_interim, "Play Tame Impala")
        self.assertTrue(sockets[0].closed)

    def test_buffers_pcm_pushed_during_slow_setup(self) -> None:
        sockets: list[FakeLiveWebSocket] = []

        def connector(url: str):
            ws = FakeLiveWebSocket(setup_delay_s=0.12, final_text="Check downloads folder")
            sockets.append(ws)
            return ws

        session = stt_win.GeminiTranscribeLiveSession(
            api_keys=["key-three"],
            vocabulary=["Gideon"],
            ws_connector=connector,
        )
        session.start_preconnect()
        c1 = b"\x11\x22" * 320
        c2 = b"\x33\x44" * 320
        session.push_pcm(c1)
        session.push_pcm(c2)

        result = session.finish(timeout_s=2.5)
        self.assertEqual(result, "Check downloads folder")
        self.assertEqual(sockets[0].audio_chunks, [c1, c2])

    def test_hallucination_filtered_zero_audio_and_cancel(self) -> None:
        # Hallucination filtered
        session_h = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=[],
            ws_connector=lambda _u: FakeLiveWebSocket(final_text="Thank you."),
        )
        session_h.start_preconnect()
        session_h.push_pcm(b"\x01\x00" * 500)
        self.assertIsNone(session_h.finish(timeout_s=2.0))

        # Zero audio pushed returns None promptly without waiting full timeout
        t0 = time.monotonic()
        session_empty = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=[],
            ws_connector=lambda _u: FakeLiveWebSocket(final_text="Should not appear"),
        )
        session_empty.start_preconnect()
        self._wait_ready(session_empty)
        self.assertIsNone(session_empty.finish(timeout_s=2.0))
        self.assertLess(time.monotonic() - t0, 1.0)

        # Cancel aborts cleanly
        ws_c = FakeLiveWebSocket(hang_on_finish=True)
        session_c = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=[],
            ws_connector=lambda _u: ws_c,
        )
        session_c.start_preconnect()
        self._wait_ready(session_c)
        session_c.push_pcm(b"\x01\x00" * 400)
        session_c.cancel()
        self.assertIsNone(session_c.finish(timeout_s=0.5))

    def test_key_failover_and_timeout_cleanup(self) -> None:
        failed_keys: list[str] = []
        succeeded_keys: list[str] = []
        seen_urls: list[str] = []

        def connector(url: str):
            seen_urls.append(url)
            if "key=k3" in url:
                return FakeLiveWebSocket(setup_error={"error": {"code": 429, "message": "quota"}})
            return FakeLiveWebSocket(final_text="Open Spotify")

        session = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3", "k4"],
            vocabulary=[],
            ws_connector=connector,
            on_key_failure=lambda k, _r: failed_keys.append(k),
            on_key_success=lambda k: succeeded_keys.append(k),
        )
        session.start_preconnect()
        session.push_pcm(b"\x05\x00" * 400)
        self.assertEqual(session.finish(timeout_s=2.0), "Open Spotify")
        self.assertEqual(failed_keys, ["k3"])
        self.assertEqual(succeeded_keys, ["k4"])
        self.assertEqual(len(seen_urls), 2)

        # Timeout returns None cleanly
        ws_hang = FakeLiveWebSocket(hang_on_finish=True)
        session_to = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k4"],
            vocabulary=[],
            ws_connector=lambda _u: ws_hang,
        )
        session_to.start_preconnect()
        self._wait_ready(session_to)
        session_to.push_pcm(b"\x05\x00" * 400)
        self.assertIsNone(session_to.finish(timeout_s=0.15))


class TestWinSTTLiveIntegration(unittest.TestCase):
    def test_active_backend_backwards_compatibility(self) -> None:
        with (
            patch.object(stt_win, "_load_gemini_api_keys", return_value=()),
            patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test_key"}, clear=False),
        ):
            stt = stt_win.WinSTT(backend="auto")
            self.assertEqual(stt.active_backend(), "groq")
            self.assertEqual(stt_win.WinSTT(backend="whispercpp").active_backend(), "whispercpp")
            self.assertEqual(stt_win.WinSTT(backend="live").active_backend(), "live")

        with (
            patch.object(stt_win, "_load_gemini_api_keys", return_value=()),
            patch.dict(os.environ, {"GROQ_API_KEY": ""}, clear=False),
        ):
            self.assertEqual(stt_win.WinSTT(backend="auto").active_backend(), "whispercpp")

    def test_live_streaming_enabled_and_key_rotation_cooldown(self) -> None:
        with (
            patch.object(stt_win, "_load_gemini_api_keys", return_value=("k1", "k2", "k3", "k4")),
            patch.dict(os.environ, {"GIDEON_LIVE_STT_ENABLED": "1"}, clear=False),
        ):
            stt = stt_win.WinSTT(backend="auto")
            self.assertTrue(stt.live_streaming_enabled())
            self.assertFalse(stt_win.WinSTT(backend="groq").live_streaming_enabled())
            self.assertFalse(stt_win.WinSTT(backend="whispercpp").live_streaming_enabled())

            s1 = stt.create_live_session()
            s2 = stt.create_live_session()
            self.assertIsNotNone(s1)
            self.assertIsNotNone(s2)
            assert s1 is not None and s2 is not None
            self.assertEqual(s1._api_keys, ("k3", "k4"))
            self.assertEqual(s2._api_keys, ("k4", "k3"))

            # Cool down k3 -> only k4 offered
            stt._record_live_key_failure("k3", "429")
            s3 = stt.create_live_session()
            assert s3 is not None
            self.assertEqual(s3._api_keys, ("k4",))

            # Cool down k4 -> returns None so caller falls back cleanly
            stt._record_live_key_failure("k4", "429")
            self.assertIsNone(stt.create_live_session())

        with (
            patch.object(stt_win, "_load_gemini_api_keys", return_value=("k1", "k2", "k3")),
            patch.dict(os.environ, {"GIDEON_LIVE_STT_ENABLED": "0"}, clear=False),
        ):
            self.assertFalse(stt_win.WinSTT(backend="auto").live_streaming_enabled())

    def test_transcribe_with_live_fallback_paths(self) -> None:
        with (
            patch.object(stt_win, "_load_gemini_api_keys", return_value=()),
            patch.dict(os.environ, {"GROQ_API_KEY": "gsk_dummy"}, clear=False),
        ):
            stt = stt_win.WinSTT(backend="auto")

            # Live success skips transcribe_pcm
            fake_live = stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"],
                vocabulary=[],
                ws_connector=lambda _u: FakeLiveWebSocket(final_text="Turn volume to fifty"),
            )
            fake_live.start_preconnect()
            fake_live.push_pcm(b"\x10\x00" * 400)

            with patch.object(stt, "transcribe_pcm", side_effect=AssertionError("should not fall back")):
                text, backend = stt.transcribe_with_live_fallback(fake_live, b"\x10\x00" * 400)
            self.assertEqual((text, backend), ("Turn volume to fifty", "gemini_transcribe_live"))

            # Live failure seamlessly falls back to transcribe_pcm
            failed_live = stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"],
                vocabulary=[],
                ws_connector=lambda _u: FakeLiveWebSocket(setup_error={"error": "boom"}),
            )
            failed_live.start_preconnect()
            failed_live.push_pcm(b"\x10\x00" * 400)
            with patch.object(stt, "transcribe_pcm", return_value="Fallback transcript") as mock_pcm:
                text2, backend2 = stt.transcribe_with_live_fallback(failed_live, b"\x10\x00" * 400)
            mock_pcm.assert_called_once()
            self.assertEqual((text2, backend2), ("Fallback transcript", "groq"))

    def test_continuous_dictation_accumulates_across_pauses_and_preserves_interim_prefix(self) -> None:
        class _FakeContinuousWS:
            def __init__(self) -> None:
                self.closed = False
                self._incoming: asyncio.Queue[str] = asyncio.Queue()
                self._audio_count = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                await self.close()

            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                if "setup" in payload:
                    await self._incoming.put(json.dumps({"setupComplete": {}}))
                    return
                rt = payload.get("realtimeInput") or {}
                if "audio" in rt:
                    self._audio_count += 1
                    if self._audio_count == 1:
                        await self._incoming.put(
                            json.dumps({"serverContent": {"interimInputTranscription": {"text": "First"}}})
                        )
                    elif self._audio_count == 2:
                        await self._incoming.put(
                            json.dumps({"serverContent": {"interimInputTranscription": {"text": "First part"}}})
                        )
                        await self._incoming.put(
                            json.dumps({"serverContent": {"inputTranscription": {"text": "First part."}}})
                        )
                        await self._incoming.put(json.dumps({"serverContent": {"turnComplete": True}}))
                    elif self._audio_count == 3:
                        await self._incoming.put(
                            json.dumps({"serverContent": {"interimInputTranscription": {"text": "Second"}}})
                        )
                elif rt.get("audioStreamEnd"):
                    await self._incoming.put(
                        json.dumps({"serverContent": {"interimInputTranscription": {"text": "Second part"}}})
                    )
                    await self._incoming.put(
                        json.dumps({"serverContent": {"inputTranscription": {"text": "Second part."}}})
                    )
                    await self._incoming.put(json.dumps({"serverContent": {"generationComplete": True}}))

            async def recv(self) -> str:
                return await self._incoming.get()

            async def close(self) -> None:
                self.closed = True

        interims: list[str] = []
        ws = _FakeContinuousWS()
        session = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=[],
            on_interim=interims.append,
            ws_connector=lambda _u: ws,
            continuous=True,
        )
        session.start_preconnect()
        deadline = time.monotonic() + 2.0
        while not session.is_ready and time.monotonic() < deadline:
            time.sleep(0.01)

        chunk = b"\x00\x30" * 1280
        session.push_pcm(chunk)
        session.push_pcm(chunk)
        # Wait past pause turnComplete
        deadline = time.monotonic() + 2.0
        while "First part." not in interims and time.monotonic() < deadline:
            time.sleep(0.01)

        session.push_pcm(chunk)
        deadline = time.monotonic() + 2.0
        while "First part. Second" not in interims and time.monotonic() < deadline:
            time.sleep(0.01)

        final = session.finish(timeout_s=2.0)
        self.assertEqual(final, "First part. Second part.")
        self.assertEqual(
            interims,
            [
                "First",
                "First part",
                "First part.",
                "First part. Second",
                "First part. Second part",
                "First part. Second part.",
            ],
        )
        session._thread.join(timeout=2)
        self.assertTrue(ws.closed)

    def test_continuous_dictation_mid_stream_drop_and_truncation_fallback_to_groq(self) -> None:
        class ConnectionClosedOK(Exception):
            pass

        class _FakeMidDropWS:
            def __init__(self) -> None:
                self.closed = False
                self._incoming: asyncio.Queue[object] = asyncio.Queue()
                self._audio_count = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                await self.close()

            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                if "setup" in payload:
                    await self._incoming.put(json.dumps({"setupComplete": {}}))
                    return
                rt = payload.get("realtimeInput") or {}
                if "audio" in rt:
                    self._audio_count += 1
                    if self._audio_count == 1:
                        await self._incoming.put(
                            json.dumps({"serverContent": {"inputTranscription": {"text": "First partial only."}}})
                        )
                        await self._incoming.put(json.dumps({"serverContent": {"turnComplete": True}}))
                    elif self._audio_count == 2:
                        await self._incoming.put(ConnectionClosedOK("1000 inactivity"))

            async def recv(self) -> str:
                item = await self._incoming.get()
                if isinstance(item, Exception):
                    raise item
                return str(item)

            async def close(self) -> None:
                self.closed = True

        with (
            patch.object(stt_win, "_load_gemini_api_keys", return_value=()),
            patch.dict(os.environ, {"GROQ_API_KEY": "gsk_dummy"}, clear=False),
        ):
            stt = stt_win.WinSTT(backend="auto")

            # 1. Early close after partial segment MUST fall back to Groq on full PCM
            ws_drop = _FakeMidDropWS()
            live_drop = stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"],
                vocabulary=[],
                ws_connector=lambda _u: ws_drop,
                continuous=True,
            )
            live_drop.start_preconnect()
            deadline = time.monotonic() + 2.0
            while not live_drop.is_ready and time.monotonic() < deadline:
                time.sleep(0.01)
            chunk = b"\x00\x30" * 1280
            live_drop.push_pcm(chunk)
            time.sleep(0.05)
            live_drop.push_pcm(chunk)
            time.sleep(0.05)
            full_pcm = chunk * 10
            with patch.object(stt, "transcribe_pcm", return_value="First partial only. Full rest.") as mock_pcm:
                text, backend = stt.transcribe_with_live_fallback(live_drop, full_pcm)
            mock_pcm.assert_called_once_with(full_pcm, sample_rate=16000, channels=1)
            self.assertEqual((text, backend), ("First partial only. Full rest.", "groq"))

            # 2. Suspiciously truncated live transcript (missing tail speech) falls back to Groq
            live_trunc = stt_win.GeminiTranscribeLiveSession(
                api_keys=["k3"],
                vocabulary=[],
                ws_connector=lambda _u: FakeLiveWebSocket(final_text="Only start"),
                continuous=True,
            )
            live_trunc.start_preconnect()
            live_trunc.push_pcm(chunk)
            # Simulate 6s of active speech in fallback_pcm while live only received 80ms
            long_pcm = (b"\x00\x40" * 16000) * 6
            with patch.object(stt, "transcribe_pcm", return_value="Only start and all the rest.") as mock_pcm2:
                text2, backend2 = stt.transcribe_with_live_fallback(live_trunc, long_pcm)
            mock_pcm2.assert_called_once_with(long_pcm, sample_rate=16000, channels=1)
            self.assertEqual((text2, backend2), ("Only start and all the rest.", "groq"))

    def test_long_pcm_chunked_into_120s_segments_for_groq_fallback(self) -> None:
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_dummy"}, clear=False):
            stt = stt_win.WinSTT(backend="groq")
            # 250 seconds of 16 kHz mono PCM16 (with quiet spots near 110s and 220s)
            one_sec_speech = b"\x00\x30" * 16000
            one_sec_quiet = b"\x00\x01" * 16000
            pcm_250s = (
                one_sec_speech * 105
                + one_sec_quiet * 5
                + one_sec_speech * 105
                + one_sec_quiet * 5
                + one_sec_speech * 30
            )
            chunks = stt_win.split_pcm16_chunks(pcm_250s, sample_rate=16000, channels=1, max_chunk_s=120.0)
            self.assertEqual(len(chunks), 3)
            for c in chunks:
                self.assertLessEqual(len(c), 120 * 16000 * 2)

            with patch.object(stt, "transcribe_wav_bytes", side_effect=["Part one.", "Part two.", "Part three."]) as m_wav:
                out = stt.transcribe_pcm(pcm_250s, sample_rate=16000, channels=1)
            self.assertEqual(m_wav.call_count, 3)
            self.assertEqual(out, "Part one. Part two. Part three.")

    def test_cumulative_input_transcription_deduplicated_within_and_across_turns(self) -> None:
        class _FakeCumulativeWS:
            def __init__(self) -> None:
                self.closed = False
                self._incoming: asyncio.Queue[str] = asyncio.Queue()
                self._audio_count = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                await self.close()

            async def send(self, raw: str) -> None:
                payload = json.loads(raw)
                if "setup" in payload:
                    await self._incoming.put(json.dumps({"setupComplete": {}}))
                    return
                rt = payload.get("realtimeInput") or {}
                if "audio" in rt:
                    self._audio_count += 1
                    if self._audio_count == 1:
                        # 4 cumulative inputTranscription snapshots within a single segment
                        for snap in (
                            "Could you also...",
                            "Could you also, what I want...",
                            "Could you also, what I want is to lock",
                            "Could you also, what I want is to lock this mode.",
                        ):
                            await self._incoming.put(
                                json.dumps({"serverContent": {"inputTranscription": {"text": snap}}})
                            )
                        await self._incoming.put(json.dumps({"serverContent": {"turnComplete": True}}))
                    elif self._audio_count == 2:
                        await self._incoming.put(
                            json.dumps(
                                {
                                    "serverContent": {
                                        "interimInputTranscription": {
                                            "text": "Could you also, what I want is to lock this mode. But if I"
                                        }
                                    }
                                }
                            )
                        )
                        await self._incoming.put(
                            json.dumps(
                                {
                                    "serverContent": {
                                        "inputTranscription": {
                                            "text": "But if I double-click"
                                        }
                                    }
                                }
                            )
                        )
                elif rt.get("audioStreamEnd"):
                    await self._incoming.put(
                        json.dumps(
                            {
                                "serverContent": {
                                    "inputTranscription": {
                                        "text": "But if I double-click it stays open."
                                    }
                                }
                            }
                        )
                    )
                    await self._incoming.put(json.dumps({"serverContent": {"generationComplete": True}}))

            async def recv(self) -> str:
                return await self._incoming.get()

            async def close(self) -> None:
                self.closed = True

        interims: list[str] = []
        ws = _FakeCumulativeWS()
        session = stt_win.GeminiTranscribeLiveSession(
            api_keys=["k3"],
            vocabulary=[],
            on_interim=interims.append,
            ws_connector=lambda _u: ws,
            continuous=True,
        )
        session.start_preconnect()
        deadline = time.monotonic() + 2.0
        while not session.is_ready and time.monotonic() < deadline:
            time.sleep(0.01)

        chunk = b"\x00\x30" * 1280
        session.push_pcm(chunk)
        deadline = time.monotonic() + 2.0
        while (
            "Could you also, what I want is to lock this mode." not in interims
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)

        session.push_pcm(chunk)
        deadline = time.monotonic() + 2.0
        while (
            "Could you also, what I want is to lock this mode. But if I double-click" not in interims
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)

        final = session.finish(timeout_s=2.0)
        self.assertEqual(
            final,
            "Could you also, what I want is to lock this mode. But if I double-click it stays open.",
        )
        # Ensure zero duplicated prefix in any interim update as well
        for preview in interims:
            self.assertLessEqual(preview.count("Could you also"), 1, msg=f"Duplicated interim: {preview!r}")
            self.assertLessEqual(preview.count("But if I double-click"), 1, msg=f"Duplicated interim: {preview!r}")
        session._thread.join(timeout=2)
        self.assertTrue(ws.closed)

    def test_dictation_result_backwards_compat_positional_and_timing_default(self) -> None:
        res = stt_win.DictationResult("hello", "gemini_transcribe_live", (), "")
        self.assertEqual(res.text, "hello")
        self.assertEqual(res.backend, "gemini_transcribe_live")
        self.assertEqual(res.fallback_reason, "")
        self.assertEqual(res.timing, {})


if __name__ == "__main__":
    unittest.main()
