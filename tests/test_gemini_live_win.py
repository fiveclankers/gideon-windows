import asyncio
import base64
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import decision_router
import live_engine_win as le
import tts_win


class _BusSpy:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []
        self.state = "idle"

    def set_state(self, state: str, detail: str = "", **kwargs: Any) -> None:
        self.state = state
        self.events.append((state, detail, dict(kwargs)))


class _FakeWebSocket:
    """In-memory bidirectional WebSocket stub driving deterministic Live frames."""

    def __init__(self, script_fn=None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.closed = False
        self.close_code: int | None = None
        self._script_fn = script_fn

    def push_server(self, payload: dict[str, Any] | str) -> None:
        if isinstance(payload, str):
            self._incoming.put_nowait(payload)
        else:
            self._incoming.put_nowait(json.dumps(payload))

    def close_server(self, code: int = 1000) -> None:
        self.closed = True
        self.close_code = code
        self._incoming.put_nowait(StopAsyncIteration())

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.sent.append(msg)
        if self._script_fn is not None:
            res = self._script_fn(self, msg)
            if asyncio.iscoroutine(res):
                await res

    async def recv(self) -> str:
        item = await self._incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(StopAsyncIteration())


def _make_pcm_tone(samples: int = 2400, amplitude: int = 8000) -> bytes:
    return struct.pack(f"<{samples}h", *([amplitude if i % 2 == 0 else -amplitude for i in range(samples)]))


class TestWinGeminiLiveEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._keys_patch = patch.object(
            decision_router,
            "DEFAULT_KEYS_FILE",
            Path(self._tmpdir.name) / "absent-keys.txt",
        )
        self._keys_patch.start()

    def tearDown(self) -> None:
        self._keys_patch.stop()
        self._tmpdir.cleanup()

    def test_select_live_api_keys_slices_dedicated_pool(self):
        self.assertEqual(le.select_live_api_keys(["k1", "k2", "k3", "k4"]), ("k3", "k4"))
        self.assertEqual(le.select_live_api_keys(["k1", "k2", "k3"]), ("k3",))
        self.assertEqual(le.select_live_api_keys(["k1", "k2"]), ("k1", "k2"))
        self.assertEqual(le.select_live_api_keys(["k1"]), ("k1",))
        self.assertEqual(le.select_live_api_keys([" k1 ", "", "k1", "k2", "k3", "k4 "]), ("k3", "k4"))
        self.assertEqual(le.select_live_api_keys([]), ())

    def test_engine_reads_keys_3_and_4_from_decision_router(self):
        with patch.object(le, "gemini_api_keys", return_value=("k1", "k2", "k3", "k4")):
            eng = le.WinGeminiLiveEngine(_BusSpy(), speak_enabled=False)
            self.assertEqual(eng.api_keys, ("k3", "k4"))

    def test_tool_declarations_and_non_blocking_behavior(self):
        decls = le.build_live_tool_declarations()
        names = [d["name"] for d in decls]
        expected = [
            "play_music",
            "control_media",
            "set_volume",
            "web_search",
            "capture_screen",
            "launch_app",
            "search_files",
            "open_local_file",
            "read_local_document",
            "check_notifications",
            "ring_phone",
            "send_file_to_phone",
            "list_phone_files",
            "pull_from_phone",
            "trash_local_file",
            "send_whatsapp_document",
            "confirm_whatsapp_send",
            "cancel_whatsapp_send",
            "delete_whatsapp_message",
            "whatsapp_inbox",
            "window_control",
            "search_phone_contacts",
            "manage_snippet",
            "manage_bookmark",
            "ask_codex",
            "manage_codex",
            "ask_gideon",
            "switch_voice_or_mode",
            "dictate_text",
        ]
        self.assertEqual(names, expected)
        self.assertNotIn("prepare_whatsapp_send", names)
        self.assertNotIn("ask_antigravity", names)
        by_name = {d["name"]: d for d in decls}
        self.assertEqual(by_name["ask_codex"]["behavior"], "NON_BLOCKING")
        self.assertEqual(by_name["ask_gideon"]["behavior"], "NON_BLOCKING")
        self.assertEqual(by_name["window_control"]["behavior"], "NON_BLOCKING")
        self.assertEqual(by_name["open_local_file"]["behavior"], "NON_BLOCKING")
        self.assertEqual(by_name["launch_app"]["behavior"], "NON_BLOCKING")
        self.assertIn("ask_gideon", le.NON_BLOCKING_TOOLS)
        self.assertIn("window_control", le.NON_BLOCKING_TOOLS)
        self.assertIn("open_local_file", le.NON_BLOCKING_TOOLS)
        self.assertIn("launch_app", le.NON_BLOCKING_TOOLS)
        self.assertNotIn("ask_antigravity", le.NON_BLOCKING_TOOLS)
        self.assertIn("must invoke this tool", by_name["launch_app"]["description"].lower())
        for media_tool in ("play_music", "control_media", "set_volume"):
            desc = by_name[media_tool]["description"].lower()
            self.assertIn("must invoke this tool", desc)
            self.assertIn("does nothing", desc)
        for name in expected:
            self.assertIn(name, le.TOOL_STATUS_LABELS)

        # Verify schemas for newly wired WhatsApp, Window, Contacts, and Snippet tools
        wa_send = by_name["send_whatsapp_document"]["parameters"]
        self.assertEqual(wa_send["required"], ["recipient"])
        self.assertIn("file_query", wa_send["properties"])
        self.assertEqual(wa_send["properties"]["file_queries"]["type"], "ARRAY")

        self.assertEqual(
            by_name["whatsapp_inbox"]["parameters"]["properties"]["action"]["enum"],
            ["summarize", "list_docs", "pull_doc"],
        )
        self.assertIn("from_contact", by_name["whatsapp_inbox"]["parameters"]["properties"])
        self.assertEqual(
            by_name["whatsapp_inbox"]["parameters"]["properties"]["direction"]["enum"],
            ["all", "received", "sent"],
        )
        for wa_field in ("media_type", "extension", "date_filter", "ordering", "message_id"):
            self.assertIn(wa_field, by_name["whatsapp_inbox"]["parameters"]["properties"])
        self.assertIn("folder", by_name["search_files"]["parameters"]["properties"])
        self.assertIn("all_today", by_name["search_files"]["parameters"]["properties"])
        self.assertEqual(
            by_name["open_local_file"]["parameters"]["properties"]["action"]["enum"],
            ["open", "reveal", "folder"],
        )
        self.assertEqual(
            by_name["manage_codex"]["parameters"]["properties"]["action"]["enum"],
            ["status", "cancel"],
        )
        self.assertEqual(
            by_name["manage_bookmark"]["parameters"]["properties"]["action"]["enum"],
            ["list", "add", "remove"],
        )
        self.assertEqual(
            by_name["window_control"]["parameters"]["properties"]["action"]["enum"],
            ["minimize", "maximize", "restore", "close", "switch", "list", "check"],
        )
        self.assertIn("ask_codex", by_name["window_control"]["description"])
        self.assertEqual(by_name["search_phone_contacts"]["parameters"]["required"], ["query"])
        self.assertEqual(
            by_name["manage_snippet"]["parameters"]["properties"]["action"]["enum"],
            ["list", "add", "remove"],
        )
        instr_lower = le.build_live_system_instruction().lower()
        self.assertIn("window_control", instr_lower)
        self.assertIn("un-maximize", instr_lower)
        self.assertIn("whatsapp_inbox", instr_lower)
        self.assertIn("delete_whatsapp_message", instr_lower)
        self.assertIn("search_phone_contacts", instr_lower)
        self.assertIn("manage_snippet", instr_lower)
        self.assertIn("open_local_file", instr_lower)
        self.assertIn("manage_codex", instr_lower)
        self.assertIn("summary_hint", instr_lower)
        self.assertIn("sent_filenames", instr_lower)
        self.assertIn("failed_filenames", instr_lower)

    def test_dictate_text_tool_declaration_and_instruction(self):
        decls = {d["name"]: d for d in le.build_live_tool_declarations()}
        self.assertIn("dictate_text", decls)
        decl = decls["dictate_text"]
        self.assertIn("transcribe this", decl["description"].lower())
        self.assertIn("verbatim", decl["description"].lower())
        params = decl["parameters"]
        self.assertEqual(params["type"], "OBJECT")
        self.assertEqual(params["required"], ["text"])
        props = params["properties"]
        self.assertEqual(props["text"]["type"], "STRING")
        self.assertEqual(props["paste"]["type"], "BOOLEAN")
        self.assertEqual(le.TOOL_STATUS_LABELS["dictate_text"], "Transcribing to clipboard...")

        instr = le.build_live_system_instruction()
        self.assertIn("dictate_text", instr)
        self.assertIn("transcribe this", instr.lower())
        self.assertIn("'Pasted.' or 'Copied.'", instr)

    def test_persona_and_fewshot_seed(self):
        instr = le.build_live_system_instruction()
        self.assertIn("GIDEON", instr)
        self.assertIn("corporate", instr.lower())
        self.assertIn("control_media", instr)
        self.assertIn("ok: true", instr)
        self.assertIn("does nothing", instr.lower())
        seed = le.build_live_fewshot_seed()
        self.assertEqual(len(seed), 4)
        self.assertEqual([t["role"] for t in seed], ["user", "model", "user", "model"])

    def test_live_system_instruction_prioritizes_precision_and_tool_honesty(self):
        instr = le.build_live_system_instruction()
        lower = instr.lower()
        # Blanket 20-word / 1-sentence cap removed in favor of proportional precision
        self.assertNotIn("under ~20 words", lower)
        self.assertNotIn("1 punchy spoken sentence by default", lower)
        self.assertIn("precision beats brevity", lower)
        self.assertIn("3 to 5", lower)
        self.assertIn("mechanism", lower)
        self.assertIn("linkedin", lower)
        # Anti-corporate personality preserved
        self.assertIn("witty", lower)
        self.assertIn("zero corporate assistant filler", lower)
        # Anti-bullshit tool lookup + faithful relay
        self.assertIn("web_search", instr)
        self.assertIn("ask_codex", instr)
        self.assertIn("100% certain", lower)
        self.assertIn("never bluff", lower)
        self.assertIn("without stripping out the substance", lower)

    def test_setup_payload_obeys_non_lobotomy_and_kore_defaults(self):
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({})  # bare keepalive must be ignored
                ws.push_server({"setupComplete": {}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            ok = await eng.preconnect()
            self.assertTrue(ok)
            self.assertTrue(eng.is_connected)
            self.assertEqual(eng.voice, "Jori")
            self.assertEqual(eng.model, "gemini-4-live")

            setup = ws_list[0].sent[0]["setup"]
            self.assertEqual(setup["model"], "models/gemini-4-live")
            gen_cfg = setup["generationConfig"]
            self.assertEqual(gen_cfg["responseModalities"], ["AUDIO"])
            self.assertAlmostEqual(gen_cfg["temperature"], 1.05)
            self.assertAlmostEqual(gen_cfg["topP"], 0.95)
            self.assertEqual(
                gen_cfg["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"],
                "Jori",
            )
            # CRITICAL non-lobotomy + no rejected Live fields
            self.assertNotIn("thinkingConfig", gen_cfg)
            self.assertNotIn("thinkingBudget", gen_cfg)
            self.assertNotIn("enableAffectiveDialog", gen_cfg)
            self.assertEqual(
                setup["realtimeInputConfig"],
                {"automaticActivityDetection": {"disabled": True}},
            )
            self.assertEqual(setup["inputAudioTranscription"], {"languageCodes": ["en-IN"]})
            self.assertEqual(setup["outputAudioTranscription"], {})
            self.assertEqual(setup["sessionResumption"], {})
            self.assertEqual(setup["contextWindowCompression"], {"slidingWindow": {}})
            tools_json = json.dumps(setup["tools"])
            self.assertNotIn("googleSearch", tools_json)
            self.assertNotIn("google_search", tools_json)

            # 2-turn cheeky banter few-shot seed immediately after setupComplete
            seed_msg = ws_list[0].sent[1]
            self.assertFalse(seed_msg["clientContent"]["turnComplete"])
            self.assertEqual(len(seed_msg["clientContent"]["turns"]), 4)
            await eng.shutdown()

        asyncio.run(run())

    def test_voice_switching_and_resumption_reconnect(self):
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
                ws.push_server({"sessionResumptionUpdate": {"newHandle": "handles/abc-1", "resumable": True}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Ready."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            with self.assertRaises(ValueError):
                eng.set_voice("RobotVoice")

            self.assertTrue(await eng.ensure_connected())
            await asyncio.sleep(0.02)
            self.assertEqual(eng.resumption_handle, "handles/abc-1")

            self.assertEqual(eng.set_voice("zephyr"), "Zephyr")
            res = await eng.send_text_turn("Hi")
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["voice"], "Zephyr")
            self.assertEqual(len(ws_list), 2)
            voice_cfg = ws_list[1].sent[0]["setup"]["generationConfig"]["speechConfig"]["voiceConfig"]
            self.assertEqual(voice_cfg["prebuiltVoiceConfig"]["voiceName"], "Zephyr")
            self.assertEqual(ws_list[1].sent[0]["setup"]["sessionResumption"], {})
            await eng.shutdown()

        asyncio.run(run())

    def test_resumption_handle_passed_on_reconnect_without_reseed(self):
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
                ws.push_server({"sessionResumptionUpdate": {"newHandle": "handles/keep-1", "resumable": True}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Resumed."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            self.assertTrue(await eng.ensure_connected())
            await asyncio.sleep(0.02)
            self.assertEqual(eng.resumption_handle, "handles/keep-1")

            # Simulate transport drop, then reconnect on next turn
            await eng._close_transport()
            res = await eng.send_text_turn("Still there?")
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "Resumed.")
            self.assertEqual(len(ws_list), 2)
            self.assertEqual(ws_list[1].sent[0]["setup"]["sessionResumption"], {"handle": "handles/keep-1"})
            # Resumed session should NOT resend few-shot seed with turnComplete=False
            self.assertFalse(
                any(
                    "clientContent" in m and m["clientContent"].get("turnComplete") is False
                    for m in ws_list[1].sent
                )
            )
            await eng.shutdown()

        asyncio.run(run())

    def test_key_rotation_and_cooldown_on_429_and_1011(self):
        urls_tried: list[str] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Back online."}, "turnComplete": True}})

        async def connector(url: str) -> _FakeWebSocket:
            urls_tried.append(url)
            if "key-three" in url:
                raise RuntimeError("HTTP 429 Too Many Requests")
            return _FakeWebSocket(script)

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three", "key-four"),
                ws_connector=connector,
            )
            res = await eng.send_text_turn("Ping")
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "Back online.")
            self.assertEqual(len(urls_tried), 2)
            self.assertIn("key=key-three", urls_tried[0])
            self.assertIn("key=key-four", urls_tried[1])
            self.assertGreater(eng._cooldown_until["key-three"], time.monotonic())
            await eng.shutdown()

        asyncio.run(run())

    def test_idle_1008_inactivity_close_does_not_cooldown_key_and_clears_handle(self):
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
                ws.push_server({"sessionResumptionUpdate": {"newHandle": "handles/idle-1", "resumable": True}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Still ready."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three", "key-four"),
                ws_connector=connector,
            )
            self.assertTrue(await eng.preconnect())
            await asyncio.sleep(0.02)
            self.assertEqual(eng.resumption_handle, "handles/idle-1")

            close_frame = Close(1008, "Session closed due to client inactivity.")
            ws_list[0].closed = True
            ws_list[0].close_code = 1008
            ws_list[0]._incoming.put_nowait(ConnectionClosedError(close_frame, close_frame, True))
            await asyncio.sleep(0.03)

            self.assertFalse(eng.is_connected)
            self.assertEqual(eng._cooldown_until, {})
            self.assertIsNone(eng.resumption_handle)

            res = await eng.send_text_turn("Hello again")
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "Still ready.")
            self.assertEqual(ws_list[1].sent[0]["setup"]["sessionResumption"], {})
            await eng.shutdown()

        asyncio.run(run())

    def test_stale_resumption_handle_1008_retries_same_key_fresh_and_logs_code_reason(self):
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                handle = msg["setup"].get("sessionResumption", {}).get("handle")
                if handle == "handles/expired":
                    close_frame = Close(1008, "BidiGenerateContent session not found")
                    ws.closed = True
                    ws.close_code = 1008
                    ws._incoming.put_nowait(ConnectionClosedError(close_frame, close_frame, True))
                    return
                ws.push_server({"setupComplete": {}})
                ws.push_server({"sessionResumptionUpdate": {"newHandle": "handles/fresh-2", "resumable": True}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Recovered."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            eng.resumption_handle = "handles/expired"
            eng._resumption_key = "key-three"

            with self.assertLogs("gideon.win.live", level="WARNING") as logs:
                res = await eng.send_text_turn("Ping")

            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "Recovered.")
            self.assertEqual(len(ws_list), 2)
            self.assertEqual(ws_list[0].sent[0]["setup"]["sessionResumption"], {"handle": "handles/expired"})
            self.assertEqual(ws_list[1].sent[0]["setup"]["sessionResumption"], {})
            self.assertEqual(eng._cooldown_until, {})
            self.assertTrue(
                any("code=1008" in line and "BidiGenerateContent session not found" in line for line in logs.output),
                logs.output,
            )
            await eng.shutdown()

        asyncio.run(run())

    def test_cross_key_rotation_drops_foreign_resumption_handle(self):
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
                ws.push_server({"sessionResumptionUpdate": {"newHandle": "handles/k4", "resumable": True}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Key 4 clean."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three", "key-four"),
                ws_connector=connector,
            )
            self.assertTrue(await eng.ensure_connected())
            await asyncio.sleep(0.02)
            self.assertEqual(eng.resumption_handle, "handles/k4")
            self.assertEqual(eng._resumption_key, "key-three")
            await eng._close_transport()
            # Force key-three into cooldown so ensure_connected rotates to key-four
            eng._mark_rate_limited("key-three")
            res = await eng.send_text_turn("Hello")
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(ws_list[1].sent[0]["setup"]["sessionResumption"], {})
            await eng.shutdown()

        asyncio.run(run())

    def test_voice_turn_ack_gate_and_live_transcriptions(self):
        ws_list: list[_FakeWebSocket] = []
        bus = _BusSpy()
        pcm_chunk_out = _make_pcm_tone(1200, 9000)

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "realtimeInput" in msg:
                ri = msg["realtimeInput"]
                if "audio" in ri:
                    ws.push_server({"serverContent": {"inputTranscription": {"text": "Check "}}})
                elif "activityEnd" in ri:
                    ws.push_server({})  # bare keepalive ignored
                    ws.push_server({"serverContent": {"inputTranscription": {"text": "the weather"}}})
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "Clear skies "}}})
                    ws.push_server(
                        {
                            "serverContent": {
                                "modelTurn": {
                                    "parts": [
                                        {"text": "internal thought", "thought": True},
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/pcm;rate=24000",
                                                "data": base64.b64encode(pcm_chunk_out).decode("ascii"),
                                            }
                                        },
                                    ]
                                }
                            }
                        }
                    )
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "all day."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                bus,
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            self.assertTrue(await eng.ensure_connected())
            # Ack gate: must NOT send audio before begin_voice_turn()
            await eng.push_pcm_chunk(b"\x01\x02" * 160)
            self.assertTrue(all("realtimeInput" not in m for m in ws_list[0].sent))

            self.assertTrue(await eng.begin_voice_turn(active_window_context="Chrome - Weather"))
            self.assertTrue(eng.activity_open)
            self.assertEqual(eng.phase, "CAPTURING")
            self.assertTrue(await eng.push_pcm_chunk(b"\x03\x04" * 160))
            res = await eng.finish_voice_turn(timeout_s=5.0)

            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["transcript"], "Check the weather")
            self.assertEqual(res["reply"], "Clear skies all day.")
            self.assertIsNotNone(res["first_audio_s"])
            self.assertIsNotNone(res["first_server_frame_s"])
            self.assertEqual(res["pcm_bytes_sent"], 320)
            self.assertFalse(res["pcm_send_failed"])
            self.assertEqual(res["connection_gen"], 1)
            self.assertEqual(res["model"], "gemini-4-live")
            self.assertEqual(res["voice"], "Jori")
            self.assertFalse(res["disarm_hot_mic"])
            self.assertEqual(eng.phase, "IDLE")
            self.assertFalse(eng.activity_open)

            ri_msgs = [m["realtimeInput"] for m in ws_list[0].sent if "realtimeInput" in m]
            self.assertIn({"activityStart": {}}, ri_msgs)
            self.assertIn({"activityEnd": {}}, ri_msgs)
            audio_msgs = [m for m in ws_list[0].sent if "realtimeInput" in m and "audio" in m["realtimeInput"]]
            self.assertEqual(len(audio_msgs), 1)
            self.assertEqual(audio_msgs[0]["realtimeInput"]["audio"]["mimeType"], "audio/pcm;rate=16000")
            self.assertTrue(any(s == "listening" and kw.get("engine") == "gemini_live" for s, _, kw in bus.events))
            self.assertTrue(any(s == "speaking" and "Clear skies" in kw.get("reply", "") for s, _, kw in bus.events))
            self.assertEqual(bus.state, "idle")
            await eng.shutdown()

        asyncio.run(run())

    def test_pre_tool_response_turn_complete_and_capture_screen_and_codex_relay(self):
        ws_list: list[_FakeWebSocket] = []
        bus = _BusSpy()
        fake_png = b"\x89PNG\r\n\x1a\nfakepng"

        async def fake_tool_executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
            if name == "capture_screen":
                return {"ok": True, "width": 1920, "height": 1080, "_image_png_bytes": fake_png}
            if name == "ask_codex":
                return {"status": "warming", "codex_state": "starting"}
            if name == "play_music":
                return {"ok": True, "display": "Daft Punk - Voyager"}
            return {"ok": True}

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                text = msg["clientContent"]["turns"][0]["parts"][0]["text"]
                if "screen" in text:
                    ws.push_server(
                        {"toolCall": {"functionCalls": [{"id": "c1", "name": "capture_screen", "args": {"question": "what"}}]}}
                    )
                    # Pre-toolResponse generationComplete + turnComplete quirk
                    ws.push_server({"serverContent": {"generationComplete": True, "turnComplete": True}})
                elif "codex" in text:
                    ws.push_server(
                        {"toolCall": {"functionCalls": [{"id": "c2", "name": "ask_codex", "args": {"prompt": "fix bug"}}]}}
                    )
                    ws.push_server({"serverContent": {"generationComplete": True, "turnComplete": True}})
                elif "music" in text:
                    ws.push_server(
                        {"toolCall": {"functionCalls": [{"id": "c3", "name": "play_music", "args": {"query": "voyager"}}]}}
                    )
                    ws.push_server({"serverContent": {"generationComplete": True, "turnComplete": True}})
                elif "Codex finished" in text:
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "Codex fixed the bug."}, "turnComplete": True}})
            elif "toolResponse" in msg:
                fresp = msg["toolResponse"]["functionResponses"][0]
                if fresp["name"] == "capture_screen":
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "I see your desktop."}, "turnComplete": True}})
                elif fresp["name"] == "ask_codex":
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "Codex is warming up on it."}, "turnComplete": True}})
                elif fresp["name"] == "play_music":
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "Spinning Voyager now."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                bus,
                tool_executor=fake_tool_executor,
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )

            # 1. capture_screen: pre-toolResponse turnComplete ignored + PNG injected via clientContent
            r1 = await eng.send_text_turn("Look at my screen")
            self.assertEqual(r1["outcome"], "ok")
            self.assertEqual(r1["reply"], "I see your desktop.")
            self.assertEqual(len(r1["tool_calls"]), 1)
            self.assertNotIn("_image_png_bytes", r1["tool_calls"][0]["result"])
            img_msgs = [
                m
                for m in ws_list[0].sent
                if "clientContent" in m
                and m["clientContent"].get("turnComplete") is False
                and any("inlineData" in p for p in m["clientContent"]["turns"][0]["parts"])
            ]
            self.assertEqual(len(img_msgs), 1)
            self.assertEqual(img_msgs[0]["clientContent"]["turns"][0]["parts"][0]["inlineData"]["mimeType"], "image/png")
            self.assertTrue(all("video" not in m.get("realtimeInput", {}) for m in ws_list[0].sent))

            # 2. ask_codex NON_BLOCKING -> WHEN_IDLE + proactive inject_system_event
            r2 = await eng.send_text_turn("Ask codex to fix the bug")
            self.assertEqual(r2["outcome"], "ok")
            self.assertEqual(r2["reply"], "Codex is warming up on it.")
            codex_resps = [
                m["toolResponse"]["functionResponses"][0]
                for m in ws_list[0].sent
                if "toolResponse" in m and m["toolResponse"]["functionResponses"][0]["name"] == "ask_codex"
            ]
            self.assertEqual(codex_resps[0]["scheduling"], "WHEN_IDLE")
            self.assertEqual(codex_resps[0]["response"]["status"], "warming")

            r2b = await eng.inject_system_event("[Codex finished]: Bug fixed in app.py")
            self.assertEqual(r2b["outcome"], "ok")
            self.assertEqual(r2b["reply"], "Codex fixed the bug.")

            # 3. play_music sets disarm_hot_mic and emits HUD tool status label
            r3 = await eng.send_text_turn("Play music Voyager")
            self.assertEqual(r3["outcome"], "ok")
            self.assertTrue(r3["disarm_hot_mic"])
            self.assertTrue(any(s == "thinking" and d == "Playing music..." for s, d, _ in bus.events))

            await eng.shutdown()

        asyncio.run(run())

    def test_barge_in_interrupt_drains_aborted_turn_and_stops_player(self):
        ws_list: list[_FakeWebSocket] = []
        bus = _BusSpy()
        pcm = _make_pcm_tone(2400, 10000)

        class _FakeStream:
            def __init__(self) -> None:
                self.writes: list[bytes] = []
                self.aborted = False
                self.closed = False

            def start(self) -> None:
                pass

            def write(self, data: bytes) -> None:
                self.writes.append(data)
                time.sleep(0.02)

            def abort(self) -> None:
                self.aborted = True

            def stop(self) -> None:
                pass

            def close(self) -> None:
                self.closed = True

        class _FakeSD:
            def __init__(self) -> None:
                self.streams: list[_FakeStream] = []

            def RawOutputStream(self, **_kwargs: Any) -> _FakeStream:
                s = _FakeStream()
                self.streams.append(s)
                return s

        fake_sd = _FakeSD()

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                text = msg["clientContent"]["turns"][0]["parts"][0]["text"]
                if text == "long":
                    ws.push_server(
                        {
                            "serverContent": {
                                "modelTurn": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/pcm;rate=24000",
                                                "data": base64.b64encode(pcm * 5).decode("ascii"),
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    )
                elif text == "next":
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "Fresh turn."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            player = le.LiveAudioPlayer(speak_enabled=True, sd_module=fake_sd)
            eng = le.WinGeminiLiveEngine(
                bus,
                speak_enabled=True,
                api_keys=("key-three",),
                ws_connector=connector,
                audio_player=player,
            )
            turn_task = asyncio.create_task(eng.send_text_turn("long", timeout_s=5.0))
            await asyncio.sleep(0.08)
            bus_events_before = len(bus.events)
            await eng.interrupt()
            res1 = await turn_task
            self.assertEqual(res1["outcome"], "interrupted")
            self.assertFalse(player.is_busy())
            await asyncio.sleep(0.05)
            self.assertTrue(any(s.aborted for s in fake_sd.streams))
            self.assertTrue(all(s != "idle" for s, _, _ in bus.events[bus_events_before:]))

            # Trailing frame + aborted turnComplete from old turn arrive while starting Turn 2
            self.assertTrue(await eng.begin_voice_turn())
            ws_list[0].push_server(
                {
                    "serverContent": {
                        "modelTurn": {
                            "parts": [
                                {
                                    "inlineData": {
                                        "mimeType": "audio/pcm;rate=24000",
                                        "data": base64.b64encode(pcm).decode("ascii"),
                                    }
                                }
                            ]
                        }
                    }
                }
            )
            ws_list[0].push_server({"serverContent": {"interrupted": True, "turnComplete": True}})
            await asyncio.sleep(0.03)
            self.assertFalse(player.is_busy())

            res2 = await eng.send_text_turn("next")
            self.assertEqual(res2["outcome"], "ok")
            self.assertEqual(res2["reply"], "Fresh turn.")
            await eng.shutdown()

        asyncio.run(run())

    def test_live_audio_player_writes_plasma_audio_level(self):
        level_path = Path(self._tmpdir.name) / "audio_level.bin"
        observed_levels: list[float] = []
        real_write = tts_win.write_audio_level

        def spy_write(level: float, *, path=None) -> None:
            observed_levels.append(float(level))
            real_write(level, path=path)

        class _Stream:
            def start(self) -> None:
                pass

            def write(self, _data: bytes) -> None:
                time.sleep(0.005)

            def abort(self) -> None:
                pass

            def stop(self) -> None:
                pass

            def close(self) -> None:
                pass

        class _SD:
            def RawOutputStream(self, **_kwargs: Any) -> _Stream:
                return _Stream()

        async def run() -> None:
            with patch.dict(os.environ, {"GIDEON_AUDIO_LEVEL_FILE": str(level_path)}):
                with patch.object(le, "write_audio_level", side_effect=spy_write):
                    player = le.LiveAudioPlayer(speak_enabled=True, sd_module=_SD())
                    pcm = _make_pcm_tone(2400, 12000)
                    player.enqueue(pcm[:1001])
                    player.enqueue(pcm[1001:])
                    done = await player.wait_until_done(timeout_s=5.0)
                    self.assertTrue(done)
                    self.assertTrue(any(lvl > 0.5 for lvl in observed_levels))
                    self.assertEqual(observed_levels[-1], 0.0)
                    self.assertGreater(player.last_speech_finished_ts, 0.0)
                    player.close()

        asyncio.run(run())

    def test_extract_active_live_sentence_and_edge_cases(self):
        self.assertEqual(le.extract_active_live_sentence(""), "")
        self.assertEqual(le.extract_active_live_sentence("   \n\t  "), "")
        self.assertEqual(
            le.extract_active_live_sentence("That tangle of cables"),
            "That tangle of cables",
        )
        self.assertEqual(
            le.extract_active_live_sentence("That tangle of cables screams regret. "),
            "That tangle of cables screams regret.",
        )
        self.assertEqual(
            le.extract_active_live_sentence("That tangle of cables screams regret. It looks like"),
            "It looks like",
        )
        self.assertEqual(
            le.extract_active_live_sentence("Wait!   Really?  Yes."),
            "Yes.",
        )

    def test_multi_sentence_streaming_captions_and_stale_frame_guard(self):
        ws_list: list[_FakeWebSocket] = []
        bus = _BusSpy()
        pcm_chunk_out = _make_pcm_tone(1200, 9000)

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                # Emit audio BEFORE outputTranscription, then stream 2 sentences
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(pcm_chunk_out).decode("ascii"),
                                        }
                                    }
                                ]
                            }
                        }
                    }
                )
                ws.push_server({"serverContent": {"outputTranscription": {"text": "First sentence. "}}})
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Second "}}})
                ws.push_server({"serverContent": {"outputTranscription": {"text": "sentence."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                bus,
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            self.assertTrue(await eng.ensure_connected())

            # Stray late frames when no turn is active must be ignored completely
            await eng._dispatch_incoming_raw(
                json.dumps({"serverContent": {"outputTranscription": {"text": "Phantom late words."}}})
            )
            await eng._dispatch_incoming_raw(
                json.dumps(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(pcm_chunk_out).decode("ascii"),
                                        }
                                    }
                                ]
                            }
                        }
                    }
                )
            )
            self.assertTrue(eng._turn_queue.empty())
            self.assertEqual(eng._turn_output_parts, [])
            self.assertEqual(bus.events, [])

            # begin_voice_turn clears stale reply immediately on bus
            self.assertTrue(await eng.begin_voice_turn())
            self.assertEqual(bus.events[-1][0], "listening")
            self.assertEqual(bus.events[-1][2].get("reply"), "")
            eng._voice_turn_open = False
            eng._turn_active = False

            # send_text_turn clears reply via thinking and streams active sentence only
            res = await eng.send_text_turn("Tell me two things")
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "First sentence. Second sentence.")

            thinking_replies = [kw.get("reply") for s, _, kw in bus.events if s == "thinking" and "reply" in kw]
            self.assertIn("", thinking_replies)

            speaking_replies = [kw.get("reply") for s, _, kw in bus.events if s == "speaking"]
            self.assertEqual(speaking_replies, ["", "First sentence.", "Second", "Second sentence."])
            self.assertTrue(all("First sentence. Second" not in r for r in speaking_replies))

            await eng.shutdown()

        asyncio.run(run())

    def test_live_audio_player_soft_gain_prebuffer_and_idle_stream_close(self):
        self.assertAlmostEqual(le.DEFAULT_LIVE_GAIN, 1.0)
        pcm_loud = _make_pcm_tone(1200, 26000)
        boosted = le.apply_pcm16_soft_gain(pcm_loud, 1.6)
        boosted_samples = struct.unpack(f"<{len(boosted) // 2}h", boosted)
        # Soft-limiting keeps signal strictly below hard square-clipping ceiling while increasing RMS
        self.assertGreater(le.pcm16_rms(boosted), le.pcm16_rms(pcm_loud))
        self.assertLess(max(abs(s) for s in boosted_samples), 32767)

        events: list[str] = []

        class _SpyStream:
            def start(self) -> None:
                events.append("start")

            def write(self, data: bytes) -> None:
                events.append(f"write:{len(data)}")

            def stop(self) -> None:
                events.append("stop")

            def abort(self) -> None:
                events.append("abort")

            def close(self) -> None:
                events.append("close")

        class _SpySD:
            def __init__(self) -> None:
                self.streams: list[_SpyStream] = []

            def RawOutputStream(self, **_kwargs: Any) -> _SpyStream:
                s = _SpyStream()
                self.streams.append(s)
                events.append("open")
                return s

        async def run() -> None:
            spy_sd = _SpySD()
            with patch.object(le, "_IDLE_STREAM_TIMEOUT_S", 0.05), patch.object(le, "_PREBUFFER_WAIT_S", 0.03):
                player = le.LiveAudioPlayer(speak_enabled=True, sd_module=spy_sd)
                self.assertAlmostEqual(player.gain, 1.0)
                tiny = _make_pcm_tone(600, 6000)  # 1200 bytes (25 ms) < 120 ms prebuffer
                player.enqueue(tiny)
                player.enqueue(tiny)
                done = await player.wait_until_done(timeout_s=5.0)
                self.assertTrue(done)
                # Wait past idle timeout -> stream must be stopped and closed cleanly
                await asyncio.sleep(0.12)
                self.assertIn("stop", events)
                self.assertIn("close", events)
                player.close()

        asyncio.run(run())

    def test_audio_clock_caption_pacing_holds_future_text_and_reveals_progressively(self):
        bus = _BusSpy()
        chunk1_pcm = _make_pcm_tone(12000, 9000)  # 24,000 bytes = 0.50 s
        chunk2_pcm = _make_pcm_tone(24000, 9000)  # 48,000 bytes = 1.00 s

        reached_gate = threading.Event()
        release_gate = threading.Event()

        class _GatedStream:
            def __init__(self) -> None:
                self.written_bytes = 0

            def start(self) -> None:
                pass

            def write(self, data: bytes) -> None:
                if self.written_bytes >= len(chunk1_pcm) and not release_gate.is_set():
                    reached_gate.set()
                    release_gate.wait(timeout=4.0)
                self.written_bytes += len(data)

            def stop(self) -> None:
                pass

            def abort(self) -> None:
                release_gate.set()

            def close(self) -> None:
                release_gate.set()

        class _GatedSD:
            def RawOutputStream(self, **_kwargs: Any) -> _GatedStream:
                return _GatedStream()

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(chunk1_pcm).decode("ascii"),
                                        }
                                    }
                                ]
                            }
                        }
                    }
                )
                ws.push_server({"serverContent": {"outputTranscription": {"text": "First part done. "}}})
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(chunk2_pcm).decode("ascii"),
                                        }
                                    }
                                ]
                            }
                        }
                    }
                )
                ws.push_server(
                    {
                        "serverContent": {
                            "outputTranscription": {"text": "Second sentence arrives way too early."},
                            "turnComplete": True,
                        }
                    }
                )

        async def run() -> None:
            with patch.object(le, "_PREBUFFER_WAIT_S", 0.01):
                player = le.LiveAudioPlayer(speak_enabled=True, sd_module=_GatedSD())
                eng = le.WinGeminiLiveEngine(
                    bus,
                    speak_enabled=True,
                    api_keys=("key-three",),
                    ws_connector=lambda _url: _FakeWebSocket(script),
                    audio_player=player,
                )
                turn_task = asyncio.create_task(eng.send_text_turn("Explain it", timeout_s=5.0))

                # Wait until LiveAudioPlayer has played chunk 1 (24,000 B) and paused before chunk 2
                deadline = time.monotonic() + 2.0
                while not reached_gate.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                self.assertTrue(reached_gate.is_set())
                await asyncio.sleep(0.02)

                self.assertEqual(player.bytes_enqueued, len(chunk1_pcm) + len(chunk2_pcm))
                self.assertEqual(player.bytes_played, len(chunk1_pcm))

                mid_replies = [kw.get("reply", "") for s, _, kw in bus.events if s == "speaking"]
                self.assertIn("First part done.", mid_replies)
                # Future audio's caption MUST still be held back while gated at 24,000 B
                self.assertFalse(any("Second" in r for r in mid_replies), mid_replies)
                self.assertFalse(any("early" in r for r in mid_replies), mid_replies)

                # Release chunk 2 playback and verify progressive reveal through completion
                release_gate.set()
                res = await turn_task
                self.assertEqual(res["outcome"], "ok")
                self.assertEqual(res["reply"], "First part done. Second sentence arrives way too early.")
                self.assertEqual(player.bytes_played, len(chunk1_pcm) + len(chunk2_pcm))

                all_speaking = [kw.get("reply", "") for s, _, kw in bus.events if s == "speaking"]
                second_phase = [r for r in all_speaking if "Second" in r]
                self.assertGreaterEqual(len(second_phase), 3, all_speaking)
                self.assertEqual(second_phase[0], "Second")
                self.assertEqual(second_phase[-1], "Second sentence arrives way too early.")
                self.assertTrue(all("First part done." not in r for r in second_phase))
                self.assertEqual(bus.state, "idle")

                await eng.shutdown()

        asyncio.run(run())

    def test_audio_clock_caption_pacing_cancels_pending_captions_on_abort(self):
        bus = _BusSpy()
        long_pcm = _make_pcm_tone(36000, 9000)  # 72,000 bytes = 1.50 s
        first_chunk_done = threading.Event()
        release_gate = threading.Event()

        class _PauseAfterFirstStream:
            def __init__(self) -> None:
                self.writes = 0

            def start(self) -> None:
                pass

            def write(self, _data: bytes) -> None:
                self.writes += 1
                if self.writes >= 2 and not release_gate.is_set():
                    first_chunk_done.set()
                    release_gate.wait(timeout=4.0)

            def stop(self) -> None:
                pass

            def abort(self) -> None:
                release_gate.set()

            def close(self) -> None:
                release_gate.set()

        class _PauseSD:
            def RawOutputStream(self, **_kwargs: Any) -> _PauseAfterFirstStream:
                return _PauseAfterFirstStream()

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(long_pcm).decode("ascii"),
                                        }
                                    }
                                ]
                            }
                        }
                    }
                )
                ws.push_server(
                    {
                        "serverContent": {
                            "outputTranscription": {"text": "Alpha beta gamma delta epsilon zeta."}
                        }
                    }
                )

        async def run() -> None:
            with patch.object(le, "_PREBUFFER_WAIT_S", 0.01):
                player = le.LiveAudioPlayer(speak_enabled=True, sd_module=_PauseSD())
                eng = le.WinGeminiLiveEngine(
                    bus,
                    speak_enabled=True,
                    api_keys=("key-three",),
                    ws_connector=lambda _url: _FakeWebSocket(script),
                    audio_player=player,
                )
                turn_task = asyncio.create_task(eng.send_text_turn("Ramble", timeout_s=5.0))
                deadline = time.monotonic() + 2.0
                while not first_chunk_done.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                self.assertTrue(first_chunk_done.is_set())
                await asyncio.sleep(0.02)

                pre_abort_speaking = [kw.get("reply", "") for s, _, kw in bus.events if s == "speaking"]
                self.assertEqual(pre_abort_speaking, ["", "Alpha"])

                await eng.interrupt()
                release_gate.set()
                res = await turn_task
                self.assertEqual(res["outcome"], "interrupted")
                await asyncio.sleep(0.03)

                self.assertEqual(player.bytes_enqueued, 0)
                self.assertEqual(player.bytes_played, 0)
                all_speaking = [kw.get("reply", "") for s, _, kw in bus.events if s == "speaking"]
                self.assertFalse(any("beta" in r or "zeta" in r for r in all_speaking), all_speaking)
                await eng.shutdown()

        asyncio.run(run())

    def test_audio_clock_flushes_tail_and_resets_clock_across_turns(self):
        bus = _BusSpy()
        pcm = _make_pcm_tone(4800, 7000)  # 9,600 bytes = 0.20 s
        ws_list: list[_FakeWebSocket] = []

        class _FastStream:
            def start(self) -> None:
                pass

            def write(self, _data: bytes) -> None:
                time.sleep(0.002)

            def stop(self) -> None:
                pass

            def abort(self) -> None:
                pass

            def close(self) -> None:
                pass

        class _FastSD:
            def RawOutputStream(self, **_kwargs: Any) -> _FastStream:
                return _FastStream()

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                txt = msg["clientContent"]["turns"][0]["parts"][0]["text"]
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(pcm).decode("ascii"),
                                        }
                                    }
                                ]
                            }
                        }
                    }
                )
                if txt == "turn1":
                    ws.push_server(
                        {
                            "serverContent": {
                                "outputTranscription": {"text": "One two three."},
                                "turnComplete": True,
                            }
                        }
                    )
                else:
                    ws.push_server(
                        {
                            "serverContent": {
                                "outputTranscription": {"text": "Second turn clean."},
                                "turnComplete": True,
                            }
                        }
                    )

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            with patch.object(le, "_PREBUFFER_WAIT_S", 0.01):
                player = le.LiveAudioPlayer(speak_enabled=True, sd_module=_FastSD())
                eng = le.WinGeminiLiveEngine(
                    bus,
                    speak_enabled=True,
                    api_keys=("key-three",),
                    ws_connector=connector,
                    audio_player=player,
                )
                r1 = await eng.send_text_turn("turn1", timeout_s=5.0)
                self.assertEqual(r1["outcome"], "ok")
                self.assertEqual(player.bytes_enqueued, len(pcm))
                self.assertEqual(player.bytes_played, len(pcm))
                t1_speaking = [kw.get("reply", "") for s, _, kw in bus.events if s == "speaking"]
                self.assertEqual(t1_speaking[-1], "One two three.")

                events_before_t2 = len(bus.events)
                r2 = await eng.send_text_turn("turn2", timeout_s=5.0)
                self.assertEqual(r2["outcome"], "ok")
                # Clock reset cleanly per turn -> bytes_enqueued/played reflect turn 2 only
                self.assertEqual(player.bytes_enqueued, len(pcm))
                self.assertEqual(player.bytes_played, len(pcm))
                t2_speaking = [
                    kw.get("reply", "") for s, _, kw in bus.events[events_before_t2:] if s == "speaking"
                ]
                self.assertEqual(t2_speaking[-1], "Second turn clean.")
                self.assertTrue(all("One two" not in r for r in t2_speaking))
                await eng.shutdown()

        asyncio.run(run())

    def test_barge_in_drain_survives_finish_voice_turn_and_drops_stale_tail(self):
        """Regression for 17:14:59->17:15:17 desync: finish_voice_turn must not clear _drain_aborted_turn."""
        bus = _BusSpy()
        pcm_stale = _make_pcm_tone(2400, 9000)
        pcm_fresh = _make_pcm_tone(2400, 5000)
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                text = msg["clientContent"]["turns"][0]["parts"][0]["text"]
                if text == "Explain embeddings":
                    ws.push_server(
                        {
                            "serverContent": {
                                "modelTurn": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/pcm;rate=24000",
                                                "data": base64.b64encode(pcm_stale).decode("ascii"),
                                            }
                                        }
                                    ]
                                },
                                "outputTranscription": {"text": "Embedding models compress data into dense vectors"},
                            }
                        }
                    )
                else:
                    ws.push_server(
                        {
                            "serverContent": {
                                "outputTranscription": {"text": "Follow up clean."},
                                "turnComplete": True,
                            }
                        }
                    )
            elif "realtimeInput" in msg and "activityEnd" in msg["realtimeInput"]:
                # Stale audio + outputTranscription ("stale tail") + turnComplete from Turn 1
                # arrive AFTER finish_voice_turn() was called, followed by Turn 2's real turn.
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(pcm_stale).decode("ascii"),
                                        }
                                    }
                                ]
                            },
                            "outputTranscription": {"text": "stale tail"},
                        }
                    }
                )
                ws.push_server({"serverContent": {"turnComplete": True}})
                ws.push_server({"serverContent": {"inputTranscription": {"text": "what time is it"}}})
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(pcm_fresh).decode("ascii"),
                                        }
                                    }
                                ]
                            },
                            "outputTranscription": {"text": "Fresh answer."},
                            "turnComplete": True,
                        }
                    }
                )

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                bus,
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            turn1 = asyncio.create_task(eng.send_text_turn("Explain embeddings", timeout_s=5.0))
            await asyncio.sleep(0.05)
            await eng.interrupt()
            res1 = await turn1
            self.assertEqual(res1["outcome"], "interrupted")
            self.assertTrue(eng._drain_aborted_turn)

            # Turn 2 starts and finishes BEFORE Turn 1's stale tail & turnComplete arrive
            self.assertTrue(await eng.begin_voice_turn())
            await eng.push_pcm_chunk(b"\x01\x00" * 320)
            res2 = await eng.finish_voice_turn(timeout_s=5.0)
            self.assertEqual(res2["outcome"], "ok")
            self.assertEqual(res2["transcript"], "what time is it")
            self.assertEqual(res2["reply"], "Fresh answer.")
            self.assertNotIn("stale tail", res2["reply"])
            self.assertFalse(eng._drain_aborted_turn)

            # Turn 3 stays completely in sync too
            res3 = await eng.send_text_turn("Follow up", timeout_s=5.0)
            self.assertEqual(res3["outcome"], "ok")
            self.assertEqual(res3["reply"], "Follow up clean.")
            await eng.shutdown()

        asyncio.run(run())

    def test_barge_in_drain_preserves_new_input_transcription_and_drops_split_interrupted_turn_complete(self):
        """inputTranscription during drain belongs to Turn 2; split interrupted + bare turnComplete must not end Turn 2."""
        bus = _BusSpy()
        pcm = _make_pcm_tone(1200, 4000)

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Long interrupted output"}}})
            elif "realtimeInput" in msg and "audio" in msg["realtimeInput"]:
                # User speech triggers inputTranscription WHILE old turn is still draining
                ws.push_server(
                    {
                        "serverContent": {
                            "inputTranscription": {"text": "check status"},
                            "outputTranscription": {"text": "stale chunk"},
                        }
                    }
                )
            elif "realtimeInput" in msg and "activityEnd" in msg["realtimeInput"]:
                # Server emits split interrupted (without turnComplete) then delayed bare turnComplete for Turn 1
                ws.push_server({"serverContent": {"interrupted": True}})
                ws.push_server({"serverContent": {"turnComplete": True}})
                ws.push_server({"serverContent": {"inputTranscription": {"text": " please"}}})
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(pcm).decode("ascii"),
                                        }
                                    }
                                ]
                            },
                            "outputTranscription": {"text": "All systems nominal."},
                            "turnComplete": True,
                        }
                    }
                )

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                bus,
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=lambda _url: _FakeWebSocket(script),
            )
            turn1 = asyncio.create_task(eng.send_text_turn("Ramble", timeout_s=5.0))
            await asyncio.sleep(0.05)
            await eng.interrupt()
            res1 = await turn1
            self.assertEqual(res1["outcome"], "interrupted")

            self.assertTrue(await eng.begin_voice_turn())
            await eng.push_pcm_chunk(b"\x02\x00" * 320)
            await asyncio.sleep(0.03)
            res2 = await eng.finish_voice_turn(timeout_s=5.0)
            self.assertEqual(res2["outcome"], "ok")
            self.assertEqual(res2["transcript"], "check status please")
            self.assertEqual(res2["reply"], "All systems nominal.")
            self.assertNotIn("stale chunk", res2["reply"])
            await eng.shutdown()

        asyncio.run(run())

    def test_interrupt_during_post_turn_complete_playback_does_not_arm_drain(self):
        """If server already sent turnComplete and only local audio playback is running, Turn 2 must not drain."""
        bus = _BusSpy()
        pcm_long = _make_pcm_tone(24000, 8000)
        writing_started = threading.Event()
        release_write = threading.Event()

        class _SlowStream:
            def start(self) -> None:
                pass

            def write(self, _data: bytes) -> None:
                writing_started.set()
                release_write.wait(timeout=3.0)

            def abort(self) -> None:
                release_write.set()

            def stop(self) -> None:
                pass

            def close(self) -> None:
                release_write.set()

        class _SlowSD:
            def RawOutputStream(self, **_kwargs: Any) -> _SlowStream:
                return _SlowStream()

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(pcm_long).decode("ascii"),
                                        }
                                    }
                                ]
                            },
                            "outputTranscription": {"text": "Turn one finished on server."},
                            "turnComplete": True,
                        }
                    }
                )
            elif "realtimeInput" in msg and "activityEnd" in msg["realtimeInput"]:
                ws.push_server(
                    {
                        "serverContent": {
                            "outputTranscription": {"text": "Turn two works."},
                            "turnComplete": True,
                        }
                    }
                )

        async def run() -> None:
            with patch.object(le, "_PREBUFFER_WAIT_S", 0.01):
                player = le.LiveAudioPlayer(speak_enabled=True, sd_module=_SlowSD())
                eng = le.WinGeminiLiveEngine(
                    bus,
                    speak_enabled=True,
                    api_keys=("key-three",),
                    ws_connector=lambda _url: _FakeWebSocket(script),
                    audio_player=player,
                )
                turn1 = asyncio.create_task(eng.send_text_turn("Speak", timeout_s=5.0))
                deadline = time.monotonic() + 2.0
                while not writing_started.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                self.assertTrue(writing_started.is_set())
                await asyncio.sleep(0.03)  # turnComplete already processed; now in wait_until_done()

                await eng.interrupt()
                res1 = await turn1
                self.assertEqual(res1["outcome"], "interrupted")
                self.assertFalse(eng._drain_aborted_turn)

                self.assertTrue(await eng.begin_voice_turn())
                await eng.push_pcm_chunk(b"\x01\x00" * 320)
                res2 = await eng.finish_voice_turn(timeout_s=5.0)
                self.assertEqual(res2["outcome"], "ok")
                self.assertEqual(res2["reply"], "Turn two works.")
                await eng.shutdown()

        asyncio.run(run())

    def test_interrupt_silent_turn_without_server_output_does_not_deadlock_next_tool_turn(self):
        """Regression for 04:16->04:19 deadlock & cyan-listening overwrite on late inputTranscription."""
        bus = _BusSpy()
        tool_calls: list[tuple[str, dict]] = []
        turn_count = [0]

        def script(ws: _FakeWebSocket, msg: dict) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "realtimeInput" in msg and "activityEnd" in msg["realtimeInput"]:
                turn_count[0] += 1
                if turn_count[0] == 1:
                    # Simulate silent PTT clip: Google VAD emits zero output / no turnComplete
                    return
                # Turn 2: late inputTranscription arrives AFTER audioStreamEnd, then toolCall
                ws.push_server({"serverContent": {"inputTranscription": {"text": "Open Spotify"}}})
                ws.push_server(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "call-spotify-1", "name": "launch_app", "args": {"app": "Spotify"}}
                            ]
                        }
                    }
                )
            elif "toolResponse" in msg:
                ws.push_server(
                    {
                        "serverContent": {
                            "outputTranscription": {"text": "Opened Spotify."},
                            "turnComplete": True,
                        }
                    }
                )

        async def _tool_exec(name: str, args: dict) -> dict:
            tool_calls.append((name, args))
            return {"ok": True, "label": "Spotify"}

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                bus,
                speak_enabled=False,
                api_keys=("key-silent-repro",),
                ws_connector=lambda _url: _FakeWebSocket(script),
                tool_executor=_tool_exec,
            )
            # Turn 1: silent clip hangs waiting for server output, user interrupts it
            self.assertTrue(await eng.begin_voice_turn())
            await eng.push_pcm_chunk(b"\x00\x00" * 320)
            t1 = asyncio.create_task(eng.finish_voice_turn(timeout_s=5.0))
            await asyncio.sleep(0.05)
            await eng.interrupt()
            r1 = await t1
            self.assertEqual(r1["outcome"], "interrupted")
            self.assertFalse(eng._drain_aborted_turn)

            # Turn 2: real speech + launch_app tool call must NOT be dropped or painted back to listening
            self.assertTrue(await eng.begin_voice_turn())
            await eng.push_pcm_chunk(b"\x10\x00" * 320)
            bus.events.clear()
            r2 = await eng.finish_voice_turn(timeout_s=5.0)
            self.assertEqual(r2["outcome"], "ok")
            self.assertEqual(r2["reply"], "Opened Spotify.")
            self.assertEqual(tool_calls, [("launch_app", {"app": "Spotify"})])
            post_release_states = [ev[0] for ev in bus.events]
            self.assertIn("thinking", post_release_states)
            self.assertNotIn("listening", post_release_states)
            await eng.shutdown()

        asyncio.run(run())

    def test_ask_gideon_declaration_and_system_instruction(self):
        decls = {d["name"]: d for d in le.build_live_tool_declarations()}
        self.assertIn("ask_gideon", decls)
        decl = decls["ask_gideon"]
        self.assertEqual(decl["behavior"], "NON_BLOCKING")
        self.assertIn("ask gideon", decl["description"].lower())
        params = decl["parameters"]
        self.assertEqual(params["type"], "OBJECT")
        self.assertNotIn("required", params)
        self.assertEqual(set(params["properties"].keys()), {"question", "reason"})
        self.assertEqual(le.TOOL_STATUS_LABELS["ask_gideon"], "Handing off to Gideon...")

        instr = le.build_live_system_instruction()
        self.assertIn("ask_gideon", instr)
        self.assertIn("Ask Gideon", instr)
        self.assertIn("spoken_directly=true", instr)

    def test_ask_gideon_spoken_directly_suppresses_live_audio_and_finishes_fast(self):
        bus = _BusSpy()
        ws_list: list[_FakeWebSocket] = []
        pcm = _make_pcm_tone(2400, 9000)
        executed_tools: list[str] = []

        class _QuietStream:
            def __init__(self) -> None:
                self.aborted = False

            def start(self) -> None:
                pass

            def write(self, _data: bytes) -> None:
                time.sleep(0.01)

            def abort(self) -> None:
                self.aborted = True

            def stop(self) -> None:
                pass

            def close(self) -> None:
                pass

        class _QuietSD:
            def __init__(self) -> None:
                self.streams: list[_QuietStream] = []

            def RawOutputStream(self, **_kwargs: Any) -> _QuietStream:
                s = _QuietStream()
                self.streams.append(s)
                return s

        async def fake_tool_executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
            executed_tools.append(name)
            if name == "ask_gideon":
                await asyncio.sleep(0.03)
                return {
                    "ok": True,
                    "_spoken_directly": True,
                    "_scheduling": "SILENT",
                    "_image_png_bytes": b"",
                    "summary": "Explained attention scaling via Fish TTS.",
                }
            return {"ok": True}

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                text = msg["clientContent"]["turns"][0]["parts"][0]["text"]
                if "Ask Gideon" in text:
                    # Pre-tool Live audio/caption that must be aborted once ask_gideon speaks directly
                    ws.push_server(
                        {
                            "serverContent": {
                                "modelTurn": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/pcm;rate=24000",
                                                "data": base64.b64encode(pcm).decode("ascii"),
                                            }
                                        }
                                    ]
                                },
                                "outputTranscription": {"text": "Sure, passing it over."},
                            }
                        }
                    )
                    ws.push_server(
                        {"toolCall": {"functionCalls": [{"id": "g1", "name": "ask_gideon", "args": {"question": "why"}}]}}
                    )
                    ws.push_server({"serverContent": {"generationComplete": True, "turnComplete": True}})
                else:
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "Normal Live reply."}, "turnComplete": True}})
            elif "toolResponse" in msg:
                # Even if server emits late audio, captions, or follow-on tool calls, delegated silence suppresses them
                ws.push_server(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {"text": "Should be suppressed"},
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(pcm).decode("ascii"),
                                        }
                                    },
                                ]
                            },
                            "outputTranscription": {"text": "Suppressed late transcript."},
                        }
                    }
                )
                ws.push_server(
                    {"toolCall": {"functionCalls": [{"id": "g2", "name": "web_search", "args": {"query": "ignored"}}]}}
                )

        async def run() -> None:
            player = le.LiveAudioPlayer(speak_enabled=True, sd_module=_QuietSD())
            eng = le.WinGeminiLiveEngine(
                bus,
                tool_executor=fake_tool_executor,
                speak_enabled=True,
                api_keys=("key-three",),
                ws_connector=lambda _url: _FakeWebSocket(script) if not ws_list else ws_list[0],
                audio_player=player,
            )

            def connector(_url: str) -> _FakeWebSocket:
                ws = _FakeWebSocket(script)
                ws_list.append(ws)
                return ws

            eng._ws_connector = connector

            t0 = time.monotonic()
            res = await eng.send_text_turn("Ask Gideon why attention is quadratic", timeout_s=35.0)
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 2.0)
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "")
            self.assertTrue(res["delegated_to_gideon"])
            self.assertEqual(executed_tools, ["ask_gideon"])
            self.assertEqual(len(res["tool_calls"]), 1)
            tool_res = res["tool_calls"][0]["result"]
            self.assertEqual(tool_res["summary"], "Explained attention scaling via Fish TTS.")
            self.assertNotIn("_spoken_directly", tool_res)
            self.assertNotIn("_scheduling", tool_res)
            self.assertNotIn("_image_png_bytes", tool_res)

            tool_resps = [
                m["toolResponse"]["functionResponses"][0]
                for m in ws_list[0].sent
                if "toolResponse" in m
            ]
            self.assertEqual(len(tool_resps), 1)
            self.assertEqual(tool_resps[0]["scheduling"], "SILENT")
            self.assertNotIn("_spoken_directly", tool_resps[0]["response"])
            self.assertNotIn("_scheduling", tool_resps[0]["response"])
            self.assertNotIn("_image_png_bytes", tool_resps[0]["response"])

            # Live must NOT emit idle (Fish Audio / Gideon owns HUD & audio) and must abort queued Live PCM
            self.assertNotEqual(bus.state, "idle")
            self.assertFalse(player.is_busy())

            # Next fresh turn resets _delegated_silence and works normally
            res2 = await eng.send_text_turn("Quick check", timeout_s=5.0)
            self.assertEqual(res2["outcome"], "ok")
            self.assertFalse(res2["delegated_to_gideon"])
            self.assertEqual(res2["reply"], "Normal Live reply.")
            self.assertEqual(bus.state, "idle")
            await eng.shutdown()

        asyncio.run(run())

    def test_enter_delegated_silence_suppresses_dispatch_and_resets_on_new_turn(self):
        bus = _BusSpy()
        pcm = _make_pcm_tone(1200, 6000)

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                bus,
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=lambda _url: _FakeWebSocket(
                    lambda ws, m: ws.push_server({"setupComplete": {}}) if "setup" in m else None
                ),
            )
            self.assertTrue(await eng.ensure_connected())
            eng._turn_active = True
            eng._receiving_response = True
            eng.enter_delegated_silence()
            self.assertTrue(eng._delegated_silence)

            await eng._dispatch_incoming_raw(
                json.dumps(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {"text": "hidden text"},
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(pcm).decode("ascii"),
                                        }
                                    },
                                ]
                            },
                            "outputTranscription": {"text": "hidden transcript"},
                        }
                    }
                )
            )
            await eng._dispatch_incoming_raw(
                json.dumps({"toolCall": {"functionCalls": [{"id": "x1", "name": "web_search", "args": {"query": "x"}}]}})
            )
            self.assertTrue(eng._turn_queue.empty())
            self.assertEqual(bus.events, [])

            eng._turn_active = False
            eng._receiving_response = False
            self.assertTrue(await eng.begin_voice_turn())
            self.assertFalse(eng._delegated_silence)
            eng.enter_delegated_silence()
            await eng.shutdown()
            self.assertFalse(eng._delegated_silence)

        asyncio.run(run())

    def test_win_tts_speech_gen_barge_in_and_wait_until_done_detailed(self):
        import io
        import wave

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(44100)
            wf.writeframes(b"\x01\x00" * 4410)
        wav_bytes = buf.getvalue()

        bus = _BusSpy()
        player = tts_win.WinFishTTS(bus)

        class _FakeStream:
            def __init__(self) -> None:
                self.writes = 0
                self.aborted = False

            def start(self) -> None:
                pass

            def write(self, _data: bytes) -> None:
                self.writes += 1

            def abort(self) -> None:
                self.aborted = True

            def stop(self) -> None:
                pass

            def close(self) -> None:
                pass

        async def run_delivered_and_stale() -> None:
            with (
                patch("sounddevice.RawOutputStream", side_effect=lambda **_kw: _FakeStream()),
                patch.dict(os.environ, {"FISH_API_KEY": ""}, clear=False),
                patch.object(player, "synthesize", side_effect=[wav_bytes, wav_bytes]),
            ):
                gen0 = player.begin_speech_session()
                self.assertEqual(gen0, 0)
                self.assertEqual(player.current_gen, 0)
                self.assertEqual(player.current_gen(), 0)
                self.assertEqual(player.sentences_played, 0)

                self.assertTrue(player.queue_sentence("First sentence.", gen=gen0))
                self.assertTrue(player.queue_sentence("Second sentence.", gen=gen0))
                res = await player.wait_until_done_detailed(timeout_s=5.0)
                self.assertEqual(res, {"ok": True, "delivery": "delivered", "sentences_played": 2})
                self.assertEqual(player.sentences_played, 2)

                # Barge-in increments speech_gen, resets sentences_played, and drops stale sentences
                player.abort_active_speech()
                self.assertEqual(player.current_gen, 1)
                self.assertEqual(player.sentences_played, 0)
                self.assertTrue(player._cancel_playback)

                accepted = player.queue_sentence("Late stale sentence.", gen=gen0)
                self.assertFalse(accepted)
                self.assertTrue(player._cancel_playback)
                interrupted_res = await player.wait_until_done_detailed(timeout_s=1.0)
                self.assertEqual(
                    interrupted_res,
                    {"ok": False, "delivery": "interrupted", "sentences_played": 0},
                )

                # interrupt() also bumps generation and resets sentences_played
                gen1 = player.begin_speech_session()
                self.assertEqual(gen1, 1)
                await player.interrupt()
                self.assertEqual(player.current_gen, 2)
                self.assertEqual(player.sentences_played, 0)
                self.assertFalse(player.queue_sentence("Stale after interrupt.", gen=gen1))

                # Timeout reporting
                player.begin_speech_session()
                player._is_speaking = True
                timed_out = await player.wait_until_done_detailed(timeout_s=0.04)
                self.assertEqual(
                    timed_out,
                    {"ok": False, "delivery": "timed_out", "sentences_played": 0},
                )
                player._is_speaking = False
            await player.close()

        asyncio.run(run_delivered_and_stale())

    def test_manual_vad_setup_payload_and_configurable_input_langs(self):
        def make_engine(env_overrides: dict[str, str]) -> tuple[le.WinGeminiLiveEngine, dict[str, Any]]:
            with patch.dict(os.environ, env_overrides, clear=False):
                eng = le.WinGeminiLiveEngine(_BusSpy(), speak_enabled=False, api_keys=("key-three",))
                return eng, eng._build_setup_payload()["setup"]

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIDEON_LIVE_INPUT_LANGS", None)
            _, setup_default = make_engine({})
            self.assertEqual(
                setup_default["realtimeInputConfig"],
                {"automaticActivityDetection": {"disabled": True}},
            )
            self.assertEqual(setup_default["inputAudioTranscription"], {"languageCodes": ["en-IN"]})

        _, setup_multi = make_engine({"GIDEON_LIVE_INPUT_LANGS": " en-IN , hi-IN , "})
        self.assertEqual(setup_multi["inputAudioTranscription"], {"languageCodes": ["en-IN", "hi-IN"]})

        _, setup_empty = make_engine({"GIDEON_LIVE_INPUT_LANGS": " ,  "})
        self.assertEqual(setup_empty["inputAudioTranscription"], {})

    def test_capturing_ignores_premature_server_frames_and_subsequent_turn_succeeds_same_ws(self):
        """Reproduces 05:51 bug: premature interrupted/modelTurn during CAPTURING must not poison finish_voice_turn."""
        ws_list: list[_FakeWebSocket] = []
        bus = _BusSpy()
        executed_tools: list[tuple[str, dict[str, Any]]] = []
        turn_idx = [0]

        async def fake_tool_executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
            executed_tools.append((name, dict(args)))
            return {"ok": True, "pasted": True}

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "realtimeInput" in msg:
                ri = msg["realtimeInput"]
                if "activityStart" in ri:
                    turn_idx[0] += 1
                elif "audio" in ri and turn_idx[0] == 1:
                    ws.push_server({"serverContent": {"inputTranscription": {"text": "transcribe this hello world"}}})
                    # Premature server VAD/model frames during CAPTURING must be dropped with WARNING
                    ws.push_server({"serverContent": {"modelTurn": {"parts": [{"text": "premature"}]}}})
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "premature out"}}})
                    ws.push_server({"toolCall": {"functionCalls": [{"id": "bad", "name": "web_search", "args": {"query": "x"}}]}})
                    ws.push_server({"serverContent": {"interrupted": True}})
                    ws.push_server({"serverContent": {"turnComplete": True}})
                elif "activityEnd" in ri:
                    if turn_idx[0] == 1:
                        ws.push_server(
                            {
                                "toolCall": {
                                    "functionCalls": [
                                        {
                                            "id": "dict-1",
                                            "name": "dictate_text",
                                            "args": {"text": "hello world", "paste": True},
                                        }
                                    ]
                                }
                            }
                        )
                        ws.push_server({"serverContent": {"generationComplete": True, "turnComplete": True}})
                    else:
                        ws.push_server({"serverContent": {"inputTranscription": {"text": "second turn"}}})
                        ws.push_server(
                            {
                                "serverContent": {
                                    "outputTranscription": {"text": "Second turn clean."},
                                    "turnComplete": True,
                                }
                            }
                        )
            elif "toolResponse" in msg:
                ws.push_server(
                    {
                        "serverContent": {
                            "outputTranscription": {"text": "Pasted."},
                            "turnComplete": True,
                        }
                    }
                )

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                bus,
                tool_executor=fake_tool_executor,
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            self.assertTrue(await eng.begin_voice_turn(turn_epoch=1))
            self.assertEqual(eng.phase, "CAPTURING")
            self.assertEqual(eng.active_turn_epoch, 1)
            self.assertTrue(eng.activity_open)

            with self.assertLogs("gideon.win.live", level="WARNING") as logs:
                self.assertTrue(await eng.push_pcm_chunk(b"\x01\x02" * 160, turn_epoch=1))
                await asyncio.sleep(0.03)

            self.assertGreaterEqual(
                sum("[Live] Ignored premature server frame during CAPTURING" in line for line in logs.output),
                5,
                logs.output,
            )

            res1 = await eng.finish_voice_turn(timeout_s=5.0, turn_epoch=1)
            self.assertEqual(res1["outcome"], "ok")
            self.assertEqual(res1["transcript"], "transcribe this hello world")
            self.assertEqual(res1["reply"], "Pasted.")
            self.assertEqual(res1["turn_epoch"], 1)
            self.assertEqual(res1["connection_gen"], 1)
            self.assertEqual(res1["pcm_bytes_sent"], 320)
            self.assertEqual(executed_tools, [("dictate_text", {"text": "hello world", "paste": True})])
            self.assertEqual(eng.phase, "IDLE")
            self.assertFalse(eng.activity_open)
            self.assertIsNone(eng.active_turn_epoch)

            # Subsequent independent voice turn on the same WS works cleanly with zero stale state
            self.assertTrue(await eng.begin_voice_turn())
            self.assertEqual(eng.active_turn_epoch, 2)
            self.assertTrue(await eng.push_pcm_chunk(b"\x03\x04" * 80))
            res2 = await eng.finish_voice_turn(timeout_s=5.0)
            self.assertEqual(res2["outcome"], "ok")
            self.assertEqual(res2["transcript"], "second turn")
            self.assertEqual(res2["reply"], "Second turn clean.")
            self.assertEqual(res2["turn_epoch"], 2)
            self.assertEqual(res2["connection_gen"], 1)
            self.assertEqual(res2["pcm_bytes_sent"], 160)
            self.assertEqual(len(ws_list), 1)
            await eng.shutdown()

        asyncio.run(run())

    def test_stale_expected_epoch_is_noop_across_turn_controls(self):
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "realtimeInput" in msg and "activityEnd" in msg["realtimeInput"]:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Turn 2 intact."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            self.assertTrue(await eng.begin_voice_turn(turn_epoch=1))
            self.assertTrue(await eng.cancel_voice_turn(expected_epoch=1, discard_connection=True))

            self.assertTrue(await eng.begin_voice_turn(turn_epoch=2))
            sent_before = len(ws_list[1].sent)

            # Stale epoch=1 calls must all be strict no-ops
            self.assertFalse(await eng.push_pcm_chunk(b"\x01\x02" * 80, turn_epoch=1))
            self.assertFalse(await eng.interrupt(expected_epoch=1, force_close_if_activity_open=True))
            self.assertFalse(await eng.cancel_voice_turn(expected_epoch=1, discard_connection=True))
            self.assertFalse(eng.cancel_silent_voice_turn(expected_epoch=1))
            with self.assertLogs("gideon.win.live", level="WARNING"):
                stale_finish = await eng.finish_voice_turn(turn_epoch=1)
            self.assertEqual(stale_finish["outcome"], "error")
            self.assertTrue(stale_finish.get("stale"))
            self.assertEqual(len(ws_list[1].sent), sent_before)

            # Active turn_epoch=2 remains completely healthy
            self.assertEqual(eng.phase, "CAPTURING")
            self.assertEqual(eng.active_turn_epoch, 2)
            self.assertTrue(eng.activity_open)
            self.assertTrue(await eng.push_pcm_chunk(b"\x05\x06" * 80, turn_epoch=2))
            res = await eng.finish_voice_turn(timeout_s=5.0, turn_epoch=2)
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "Turn 2 intact.")
            self.assertEqual(res["turn_epoch"], 2)
            await eng.shutdown()

        asyncio.run(run())

    def test_cancel_after_activity_start_discards_ws_and_increments_connection_gen(self):
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
                ws.push_server({"sessionResumptionUpdate": {"newHandle": "handles/active-1", "resumable": True}})
            elif "realtimeInput" in msg and "activityEnd" in msg["realtimeInput"]:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Fresh WS clean."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            self.assertTrue(await eng.begin_voice_turn(turn_epoch=10))
            await asyncio.sleep(0.02)
            self.assertEqual(eng.connection_gen, 1)
            self.assertEqual(eng.resumption_handle, "handles/active-1")
            self.assertTrue(eng.activity_open)

            # Cancel while activityStart is open -> closes WS cleanly and clears resumption handle
            self.assertTrue(await eng.cancel_voice_turn(expected_epoch=10, discard_connection=True))
            self.assertTrue(ws_list[0].closed)
            self.assertIsNone(eng.resumption_handle)
            self.assertEqual(eng.phase, "IDLE")
            self.assertFalse(eng.activity_open)
            self.assertFalse(eng._drain_aborted_turn)
            self.assertIsNone(eng.active_turn_epoch)

            # Next turn connects on a brand-new WS with incremented connection_gen and no activityEnd sent on WS 0
            self.assertFalse(any("activityEnd" in m.get("realtimeInput", {}) for m in ws_list[0].sent))
            self.assertTrue(await eng.begin_voice_turn(turn_epoch=11))
            self.assertEqual(eng.connection_gen, 2)
            self.assertEqual(ws_list[1].sent[0]["setup"]["sessionResumption"], {})

            # Test sync cancel_silent_voice_turn also drops orphaned activityStart on next turn
            self.assertTrue(eng.cancel_silent_voice_turn(expected_epoch=11))
            self.assertEqual(eng.phase, "IDLE")
            self.assertFalse(eng.activity_open)
            self.assertTrue(eng._reconnect_required)

            self.assertTrue(await eng.begin_voice_turn(turn_epoch=12))
            self.assertEqual(eng.connection_gen, 3)
            self.assertTrue(ws_list[1].closed)
            res = await eng.finish_voice_turn(timeout_s=5.0, turn_epoch=12)
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "Fresh WS clean.")
            self.assertEqual(res["connection_gen"], 3)
            await eng.shutdown()

        asyncio.run(run())

    def test_push_pcm_chunk_send_failure_marks_pcm_send_failed(self):
        class _FailingAudioWS(_FakeWebSocket):
            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                if "realtimeInput" in msg and "audio" in msg["realtimeInput"]:
                    raise RuntimeError("socket write broken")
                await super().send(raw)

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=lambda _u: _FailingAudioWS(script),
            )
            self.assertTrue(await eng.begin_voice_turn())
            with self.assertLogs("gideon.win.live", level="WARNING") as logs:
                ok = await eng.push_pcm_chunk(b"\x01\x02" * 160)
            self.assertFalse(ok)
            self.assertTrue(eng.pcm_send_failed)
            self.assertEqual(eng.pcm_bytes_sent, 0)
            self.assertTrue(any("push_pcm_chunk send failed:" in line for line in logs.output), logs.output)
            await eng.shutdown()

        asyncio.run(run())

    def test_inject_system_event_defers_when_busy_and_preserves_capturing_turn(self):
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "realtimeInput" in msg and "activityEnd" in msg["realtimeInput"]:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "User recording won."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=connector,
            )
            self.assertTrue(await eng.begin_voice_turn(turn_epoch=7))
            self.assertTrue(await eng.push_pcm_chunk(b"\x02\x03" * 80, turn_epoch=7))
            sent_before = len(ws_list[0].sent)

            with self.assertLogs("gideon.win.live", level="WARNING"):
                relay_res = await eng.inject_system_event("[Codex finished]", wait_idle_s=0.12)

            self.assertEqual(relay_res["outcome"], "deferred")
            self.assertEqual(len(ws_list[0].sent), sent_before)
            self.assertEqual(eng.phase, "CAPTURING")
            self.assertEqual(eng.active_turn_epoch, 7)
            self.assertTrue(eng.activity_open)

            res = await eng.finish_voice_turn(timeout_s=5.0, turn_epoch=7)
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "User recording won.")
            await eng.shutdown()

        asyncio.run(run())

    def test_play_music_declaration_and_prompt_include_shuffle_rules(self):
        decls = {d["name"]: d for d in le.build_live_tool_declarations()}
        pm = decls["play_music"]
        params = pm["parameters"]
        self.assertEqual(params["required"], ["mode"])
        self.assertEqual(
            params["properties"]["mode"]["enum"],
            ["shuffle", "auto", "local", "online", "mood", "genre", "artist", "enqueue"],
        )
        self.assertIn("omit for shuffle", params["properties"]["query"]["description"].lower())

        instr = le.build_live_system_instruction()
        lower = instr.lower()
        self.assertIn("mode='shuffle'", lower)
        self.assertIn("no query", lower)
        self.assertIn("never invent search terms", lower)

    def test_silent_window_control_turn_suppresses_audio_and_dedups(self):
        bus = _BusSpy()
        pcm = _make_pcm_tone(1200, 6000)
        ws_list: list[_FakeWebSocket] = []
        executed_calls: list[tuple[str, dict[str, Any]]] = []

        async def fake_tool_executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
            executed_calls.append((name, dict(args)))
            if name == "window_control":
                act = str(args.get("action") or "")
                if act == "switch" and args.get("target") == "missing":
                    return {"ok": False, "action": "switch", "error": "No open window matching 'missing'"}
                return {"ok": True, "action": act, "title": "Chat — Muse - ego", "process": "ego.exe", "silent": True}
            return {"ok": True}

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                text = msg["clientContent"]["turns"][0]["parts"][0]["text"]
                if "Switch to browser" in text:
                    # Emit pre-tool audio + duplicate window_control calls in the same batch
                    ws.push_server({
                        "serverContent": {
                            "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(pcm).decode("ascii")}}]},
                            "outputTranscription": {"text": "Switching now."},
                        }
                    })
                    ws.push_server({
                        "toolCall": {
                            "functionCalls": [
                                {"id": "wc1", "name": "window_control", "args": {"action": "switch", "target": "browser"}},
                                {"id": "wc2", "name": "window_control", "args": {"action": "switch", "target": "browser"}},
                            ]
                        }
                    })
                    ws.push_server({"serverContent": {"generationComplete": True, "turnComplete": True}})
                elif "missing" in text:
                    ws.push_server({"toolCall": {"functionCalls": [{"id": "wc3", "name": "window_control", "args": {"action": "switch", "target": "missing"}}]}})
                    ws.push_server({"serverContent": {"generationComplete": True, "turnComplete": True}})
                else:
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "Normal reply."}, "turnComplete": True}})
            elif "toolResponse" in msg:
                # On non-silent error response, speak error normally
                resps = msg["toolResponse"]["functionResponses"]
                if resps and resps[0].get("scheduling") != "SILENT":
                    ws.push_server({"serverContent": {"outputTranscription": {"text": "No matching window."}, "turnComplete": True}})

        async def run() -> None:
            eng = le.WinGeminiLiveEngine(
                bus,
                tool_executor=fake_tool_executor,
                speak_enabled=False,
                api_keys=("key-three",),
                ws_connector=lambda _url: ws_list.append(_FakeWebSocket(script)) or ws_list[-1],
            )
            t0 = time.monotonic()
            res = await eng.send_text_turn("Switch to browser", timeout_s=10.0)
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "")
            self.assertFalse(res["delegated_to_gideon"])
            # Duplicate window_control call in the same turn was deduplicated
            self.assertEqual(len(executed_calls), 1)
            tool_resps = [m["toolResponse"]["functionResponses"] for m in ws_list[0].sent if "toolResponse" in m][-1]
            self.assertTrue(all(r.get("scheduling") == "SILENT" for r in tool_resps))
            self.assertEqual(bus.state, "idle")

            # Error path still speaks normally (scheduling != SILENT)
            res_err = await eng.send_text_turn("Switch to missing", timeout_s=5.0)
            self.assertEqual(res_err["outcome"], "ok")
            self.assertEqual(res_err["reply"], "No matching window.")
            await eng.shutdown()

        asyncio.run(run())

    def test_helium_primary_and_scoped_cooldown_isolation(self):
        import httpx
        import engines_win

        self.assertEqual(engines_win.DEFAULT_HYDROGEN_MODEL, "gemini-helium")
        self.assertEqual(
            engines_win.DEFAULT_HYDROGEN_FALLBACK_MODELS,
            ("gemini-4-hydrogen", "gemini-2.5-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it"),
        )
        codex_preamble = engines_win.build_codex_win_preamble().lower()
        self.assertIn("never take screenshots for local file lookups", codex_preamble)

        # 1. Search-grounding HTTP 400 on gemini-helium cools down (gemini-helium, True) only
        calls: list[tuple[str, bool]] = []

        class _FakeStreamCtx:
            def __init__(self, status: int, text: str = ""):
                self._status = status
                self._text = text

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            @property
            def status_code(self):
                return self._status

            @property
            def headers(self):
                return {}

            async def aread(self):
                return self._text.encode("utf-8")

            async def aiter_lines(self):
                for line in self._text.splitlines():
                    yield line

        class _SearchClient:
            def stream(self, method, url, headers=None, json=None, timeout=None):
                model = url.split("/models/")[1].split(":")[0]
                use_search = bool(json and json.get("tools"))
                calls.append((model, use_search))
                if model == "gemini-helium" and use_search:
                    return _FakeStreamCtx(400, "google_search unsupported")
                sse = 'data: {"candidates":[{"content":{"parts":[{"text":"Answer ok."}]}}]}\n\n'
                return _FakeStreamCtx(200, sse)

        async def run_search() -> None:
            eng = engines_win.WinGeminiAPIEngine(
                bus=None,
                tts=None,
                model="gemini-helium",
                fallback_models=("gemini-4-hydrogen", "gemini-2.5-flash"),
                api_keys=("k1",),
                client=_SearchClient(),  # type: ignore[arg-type]
            )
            r1 = await eng.send_prompt("latest news", speak=False, use_search=True, stateless=True)
            self.assertEqual(r1, "Answer ok.")
            self.assertEqual(calls, [("gemini-helium", True), ("gemini-4-hydrogen", True)])
            self.assertGreater(eng._model_search_cooldown_until.get(("gemini-helium", True), 0.0), time.monotonic())
            self.assertEqual(eng._model_cooldown_until.get("gemini-helium", 0.0), 0.0)

            # Regular non-search turn still uses gemini-helium directly!
            r2 = await eng.send_prompt("explain recursion", speak=False, use_search=False, stateless=True)
            self.assertEqual(r2, "Answer ok.")
            self.assertEqual(calls[-1], ("gemini-helium", False))

            # Another search turn skips cooled-down gemini-helium and goes straight to gemini-4-hydrogen
            r3 = await eng.send_prompt("weather today", speak=False, use_search=True, stateless=True)
            self.assertEqual(r3, "Answer ok.")
            self.assertEqual(calls[-1], ("gemini-4-hydrogen", True))

        asyncio.run(run_search())

        # 2. Transport error on gemini-helium with fallback chain does NOT globally cool down key for gemini-4-hydrogen
        class _TransportFailClient:
            def stream(self, method, url, headers=None, json=None, timeout=None):
                raise httpx.ConnectError("network blip")

        async def run_transport() -> None:
            eng = engines_win.WinGeminiAPIEngine(
                bus=None,
                tts=None,
                model="gemini-helium",
                fallback_models=("gemini-4-hydrogen",),
                api_keys=("k1",),
                client=_TransportFailClient(),  # type: ignore[arg-type]
            )
            with self.assertRaises(engines_win.HydrogenUnavailableError):
                await eng.send_prompt("hello", speak=False, stateless=True)
            self.assertEqual(eng._cooldown_until.get("k1", 0.0), 0.0)
            self.assertGreater(eng._model_key_cooldown_until.get(("gemini-helium", "k1"), 0.0), time.monotonic())
            self.assertEqual(eng._take_key(set(), model_name="gemini-4-hydrogen"), "k1")

        asyncio.run(run_transport())

    def test_prompt_declarations_source_lock_and_ledger_keys(self):
        decls = {d["name"]: d for d in le.build_live_tool_declarations()}
        instr = le.build_live_system_instruction()
        instr_low = instr.lower()

        # capture_screen strictly explicit screen-only
        cap_desc = decls["capture_screen"]["description"].lower()
        self.assertIn("only for explicit screen-content", cap_desc)
        self.assertIn("search_files", cap_desc)
        self.assertIn("window_control", cap_desc)
        self.assertIn("is spotify running", instr_low)
        self.assertIn("i downloaded x in downloads, can you see it?", instr_low)
        self.assertIn("strictly forbidden", instr_low)

        # search_files explicitly claims download/looking questions
        sf_desc = decls["search_files"]["description"].lower()
        self.assertIn("i downloaded x, can you see it?", sf_desc)
        self.assertIn("looking for <file>", sf_desc)

        # Source-Lock & cryptic vendor PDF rules
        self.assertIn("source-lock rule", instr_low)
        self.assertIn("on whatsapp", instr_low)
        self.assertIn("on my phone", instr_low)
        self.assertIn("cryptic vendor pdfs", instr_low)
        self.assertIn("message_id", instr_low)

        # Unhindered ask_gideon / Helium escalation & narrow ask_codex
        self.assertIn("use helium", instr_low)
        self.assertIn("switch to gideon", instr_low)
        self.assertIn("escalate to gideon", instr_low)
        self.assertIn("zero pushback", instr_low)
        self.assertIn("use helium", decls["ask_gideon"]["description"].lower())
        self.assertIn("never route 'ask gideon'", decls["ask_codex"]["description"].lower())

        # window_control check action (read-only lookup, not silent mutation)
        self.assertIn("check", decls["window_control"]["parameters"]["properties"]["action"]["enum"])
        self.assertIn("spotify", decls["window_control"]["description"].lower())
        self.assertTrue(le._is_internal_lookup_call("window_control", {"action": "check", "target": "Spotify"}))
        self.assertIsNone(le.normalize_side_effect_key("t1", "window_control", {"action": "check", "target": "Spotify"}))

        # delete_whatsapp_message transaction args & default destinations
        del_decl = decls["delete_whatsapp_message"]
        del_props = del_decl["parameters"]["properties"]
        self.assertEqual(del_props["action"]["enum"], ["list_recent", "delete", "confirm"])
        for field in ("message_ids", "filenames", "batch_id", "confirm_id", "recipient_or_id", "count"):
            self.assertIn(field, del_props)
        self.assertIn("never blindly delete by count", del_decl["description"].lower())
        self.assertIn("default 'downloads'", decls["pull_from_phone"]["parameters"]["properties"]["destination"]["description"].lower())
        self.assertIn("default 'downloads'", decls["whatsapp_inbox"]["parameters"]["properties"]["destination"]["description"].lower())

        # TurnExecutionLedger dedupe keys: delete_whatsapp_message
        k_del_a = le.normalize_side_effect_key(
            "t1",
            "delete_whatsapp_message",
            {
                "action": "delete",
                "recipient_or_id": "Dad",
                "count": 2,
                "filenames": ["B.pdf", "a.pdf"],
                "message_ids": ["IDb", "IDa"],
                "batch_id": "Batch1",
                "confirm_id": "CfM1",
            },
        )
        k_del_b = le.normalize_side_effect_key(
            "t1",
            "delete_whatsapp_message",
            {
                "action": "delete",
                "recipient_or_id": "dad",
                "count": 2,
                "filenames": ["A.PDF", "b.pdf"],
                "message_ids": ["IDa", "IDb"],
                "batch_id": "Batch1",
                "confirm_id": "CfM1",
            },
        )
        k_del_case_mid = le.normalize_side_effect_key(
            "t1",
            "delete_whatsapp_message",
            {
                "action": "delete",
                "recipient_or_id": "dad",
                "count": 2,
                "filenames": ["a.pdf", "b.pdf"],
                "message_ids": ["ida", "idb"],
                "batch_id": "Batch1",
                "confirm_id": "CfM1",
            },
        )
        k_del_case_cid = le.normalize_side_effect_key(
            "t1",
            "delete_whatsapp_message",
            {
                "action": "delete",
                "recipient_or_id": "dad",
                "count": 2,
                "filenames": ["a.pdf", "b.pdf"],
                "message_ids": ["IDa", "IDb"],
                "batch_id": "Batch1",
                "confirm_id": "cfm1",
            },
        )
        k_del_confirm = le.normalize_side_effect_key(
            "t1",
            "delete_whatsapp_message",
            {"action": "confirm", "confirm_id": "CfM1"},
        )
        self.assertEqual(k_del_a, k_del_b)
        self.assertNotEqual(k_del_a, k_del_case_mid)
        self.assertNotEqual(k_del_a, k_del_case_cid)
        self.assertNotEqual(k_del_a, k_del_confirm)
        self.assertNotEqual(
            le.normalize_side_effect_key("t1", "delete_whatsapp_message", {"action": "delete", "recipient_or_id": "3EB0AbC"}),
            le.normalize_side_effect_key("t1", "delete_whatsapp_message", {"action": "delete", "recipient_or_id": "3EB0abc"}),
        )

        # TurnExecutionLedger dedupe keys: whatsapp_inbox(pull_doc) preserves message_id case
        self.assertIsNone(le.normalize_side_effect_key("t1", "whatsapp_inbox", {"action": "summarize"}))
        self.assertIsNone(le.normalize_side_effect_key("t1", "whatsapp_inbox", {"action": "list_docs"}))
        k_pull_1 = le.normalize_side_effect_key(
            "t1", "whatsapp_inbox", {"action": "pull_doc", "message_id": "3EB0AbC", "destination": "downloads"}
        )
        k_pull_default = le.normalize_side_effect_key(
            "t1", "whatsapp_inbox", {"action": "pull_doc", "message_id": "3EB0AbC"}
        )
        k_pull_lower = le.normalize_side_effect_key(
            "t1", "whatsapp_inbox", {"action": "pull_doc", "message_id": "3EB0abc", "destination": "downloads"}
        )
        k_pull_desktop = le.normalize_side_effect_key(
            "t1", "whatsapp_inbox", {"action": "pull_doc", "message_id": "3EB0AbC", "destination": "desktop"}
        )
        self.assertEqual(k_pull_1, k_pull_default)
        self.assertNotEqual(k_pull_1, k_pull_lower)
        self.assertNotEqual(k_pull_1, k_pull_desktop)

        # Verify async TurnExecutionLedger deduplicates identical parallel pull_doc calls
        async def run_ledger() -> None:
            ledger = le.TurnExecutionLedger()
            ran = []

            async def do_pull(tag: str) -> dict[str, Any]:
                await asyncio.sleep(0.01)
                ran.append(tag)
                return {"ok": True, "tag": tag}

            r_a, r_b, r_c = await asyncio.gather(
                ledger.execute_once(k_pull_1, lambda: do_pull("upper-1")),
                ledger.execute_once(k_pull_default, lambda: do_pull("upper-2")),
                ledger.execute_once(k_pull_lower, lambda: do_pull("lower-1")),
            )
            self.assertEqual(r_a["ok"], True)
            self.assertEqual(r_b["ok"], True)
            self.assertEqual(r_c["ok"], True)
            self.assertTrue(r_a.get("deduplicated") or r_b.get("deduplicated"))
            self.assertFalse(r_c.get("deduplicated", False))
            self.assertEqual(len(ran), 2)

        asyncio.run(run_ledger())

    def test_execute_tool_batch_rejects_non_dict_args_and_redacts_ws_error(self):
        async def _run() -> None:
            called: list[tuple[str, dict[str, Any]]] = []

            async def _executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
                called.append((name, args))
                return {"ok": True}

            eng = le.WinGeminiLiveEngine(_BusSpy(), speak_enabled=False, tool_executor=_executor)
            sent: list[dict[str, Any]] = []

            async def _fake_send(_ws: Any, payload: dict[str, Any]) -> None:
                sent.append(payload)

            eng._ws = object()
            eng._setup_complete = True
            eng._send_json = _fake_send  # type: ignore[method-assign]
            disarm = [False]
            await eng._execute_tool_batch(
                [{"id": "c1", "name": "trash_local_file", "args": "not-a-dict"}],
                disarm,
            )
            self.assertEqual(called, [])
            self.assertTrue(sent)
            fr = sent[-1]["toolResponse"]["functionResponses"][0]
            self.assertEqual(fr["id"], "c1")
            self.assertEqual(fr["response"], {"ok": False, "error": "Invalid tool arguments"})

            # Verify WS error log redaction in begin_voice_turn
            async def _fail_send(_ws: Any, _payload: dict[str, Any]) -> None:
                raise RuntimeError("wss://example.test/ws?key=SUPER_SECRET_123&alt=json closed")

            eng._send_json = _fail_send  # type: ignore[method-assign]
            async def _ensure_ok() -> bool:
                return True

            eng.ensure_connected = _ensure_ok  # type: ignore[method-assign]
            eng._voice_turn_open = False
            eng._activity_open = False
            with self.assertLogs("gideon.win.live", level="WARNING") as cm:
                ok = await eng.begin_voice_turn()
            self.assertFalse(ok)
            joined = "\n".join(cm.output)
            self.assertNotIn("SUPER_SECRET_123", joined)
            self.assertIn("key=***", joined)

        asyncio.run(_run())

    def test_live_model_catalog_and_gemini_live_1_skips_model_role_seed(self):
        self.assertEqual(
            le.LIVE_MODELS,
            ("gemini-4-live", "gemini-live-1", "gemini-live-duplex-1"),
        )
        self.assertTrue(le.get_live_model_spec("gemini-live-1")["skip_model_role_seed"])
        self.assertFalse(le.get_live_model_spec("gemini-live-1")["allow_prewarm"])
        self.assertEqual(le.get_live_model_spec("gemini-live-duplex-1")["transport"], "interactions_live")
        self.assertFalse(le.get_live_model_spec("gemini-live-duplex-1")["allow_prewarm"])

        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                ws.push_server({"serverContent": {"outputTranscription": {"text": "Ready."}, "turnComplete": True}})

        def connector(_url: str) -> _FakeWebSocket:
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def _run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                model="gemini-live-1",
                speak_enabled=False,
                api_keys=("k3",),
                ws_connector=connector,
            )
            # Prewarm is disabled on scarce 20 RPD model
            self.assertFalse(await eng.preconnect())
            self.assertEqual(len(ws_list), 0)

            res = await eng.send_text_turn("Hello")
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(len(ws_list), 1)
            self.assertEqual(ws_list[0].sent[0]["setup"]["model"], "models/gemini-live-1")
            # No model-role fewshot seed sent
            model_role_turns = [
                m for m in ws_list[0].sent
                if "clientContent" in m
                and any(t.get("role") == "model" for t in m["clientContent"].get("turns", []))
            ]
            self.assertEqual(model_role_turns, [])
            await eng.shutdown()

        asyncio.run(_run())

    def test_gemini_live_duplex_1_routes_to_interactions_live_never_bidi(self):
        urls_seen: list[str] = []
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "interaction.create" in msg:
                ws.push_server({"type": "interaction.ready"})
            elif "interaction.input.end" in msg:
                ws.push_server({"type": "interaction.output.transcript", "text": "Duplex reply."})
                ws.push_server({"type": "interaction.turn_complete"})

        def connector(url: str) -> _FakeWebSocket:
            urls_seen.append(url)
            ws = _FakeWebSocket(script)
            ws_list.append(ws)
            return ws

        async def _run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                model="gemini-live-duplex-1",
                speak_enabled=False,
                api_keys=("k3", "k4"),
                ws_connector=connector,
            )
            self.assertFalse(await eng.preconnect())
            self.assertEqual(urls_seen, [])

            ok = await eng.begin_voice_turn()
            self.assertTrue(ok)
            self.assertEqual(len(urls_seen), 1)
            self.assertIn("v1beta/interactions/live", urls_seen[0])
            self.assertNotIn("BidiGenerateContent", urls_seen[0])
            self.assertIn("interaction.create", ws_list[0].sent[0])

            await eng.push_pcm_chunk(b"\x00\x00" * 160)
            self.assertIn("interaction.input.audio", ws_list[0].sent[1])

            res = await eng.finish_voice_turn(timeout_s=2.0)
            self.assertEqual(res["outcome"], "ok")
            self.assertEqual(res["reply"], "Duplex reply.")
            await eng.shutdown()

        asyncio.run(_run())

    def test_set_model_switches_lazily_clears_handle_and_preserves_cooldowns(self):
        ws_list: list[_FakeWebSocket] = []

        def script(ws: _FakeWebSocket, msg: dict[str, Any]) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})

        async def _run() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(),
                model="gemini-4-live",
                speak_enabled=False,
                api_keys=("k3", "k4"),
                ws_connector=lambda _url: (ws := _FakeWebSocket(script), ws_list.append(ws))[0],
            )
            self.assertTrue(await eng.ensure_connected())
            eng.resumption_handle = "handles/old"
            eng._resumption_key = "k3"
            eng._mark_rate_limited("k4")
            cd_before = eng._cooldown_until["k4"]

            # No-op when selecting same model
            self.assertEqual(await eng.set_model("gemini-4-live"), "gemini-4-live")
            self.assertTrue(eng.is_connected)
            self.assertEqual(eng.resumption_handle, "handles/old")

            # Switching clears WS & resumption handle, preserves cooldowns, does not connect eagerly
            self.assertEqual(await eng.set_model("gemini-live-1"), "gemini-live-1")
            self.assertFalse(eng.is_connected)
            self.assertIsNone(eng.resumption_handle)
            self.assertEqual(eng._cooldown_until["k4"], cd_before)
            self.assertEqual(len(ws_list), 1)

            with self.assertRaises(ValueError):
                await eng.set_model("unknown-model-xyz")
            await eng.shutdown()

        asyncio.run(_run())

    def test_live_retry_hygiene_overload_stale_handle_and_no_tool_replay(self):
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        # 1. 1011 / 503 classified as transient overload, not escalating quota
        overload_exc = ConnectionClosedError(Close(1011, "Service overloaded"), Close(1011, "Service overloaded"), True)
        self.assertFalse(le.WinGeminiLiveEngine._is_rate_limit_error(overload_exc, close_code=1011))
        self.assertTrue(le.WinGeminiLiveEngine._is_transient_overload_error(overload_exc, close_code=1011))
        quota_exc = RuntimeError("HTTP 429 quota exceeded")
        self.assertTrue(le.WinGeminiLiveEngine._is_rate_limit_error(quota_exc))

        # 2. Close reason sanitization redacts keys and strips newlines
        bad_exc = ConnectionClosedError(
            Close(1008, "bad?key=AIzaSySECRETKEY1234567890\nline2"),
            Close(1008, "bad?key=AIzaSySECRETKEY1234567890\nline2"),
            True,
        )
        formatted = le.WinGeminiLiveEngine._format_ws_error(bad_exc)
        self.assertNotIn("AIzaSySECRETKEY1234567890", formatted)
        self.assertNotIn("\n", formatted)

        # 3. Non-stale handle error does NOT retry immediately on same key
        attempts: list[str] = []

        def non_stale_connector(url: str) -> _FakeWebSocket:
            attempts.append(url)
            raise ConnectionClosedError(Close(1008, "Permission denied"), Close(1008, "Permission denied"), True)

        async def _run_non_stale() -> None:
            eng = le.WinGeminiLiveEngine(
                _BusSpy(), speak_enabled=False, api_keys=("k3",), ws_connector=non_stale_connector
            )
            eng.resumption_handle = "handles/foo"
            eng._resumption_key = "k3"
            self.assertFalse(await eng.ensure_connected())
            self.assertEqual(len(attempts), 1)
            await eng.shutdown()

        asyncio.run(_run_non_stale())

        # 4. Text turn is NOT replayed when a tool already executed
        turn_calls = 0

        async def _run_no_replay() -> None:
            nonlocal turn_calls
            eng = le.WinGeminiLiveEngine(_BusSpy(), speak_enabled=False, api_keys=("k3",))

            async def _ensure_ok() -> bool:
                eng._ws = object()
                eng._setup_complete = True
                return True

            async def _fake_send(_ws: Any, _payload: dict[str, Any]) -> None:
                nonlocal turn_calls
                turn_calls += 1

            async def _fake_collect(*, timeout_s: float) -> dict[str, Any]:
                return {
                    "outcome": "error",
                    "reply": "",
                    "first_audio_s": None,
                    "tool_calls": [{"name": "launch_app", "result": {"ok": True}}],
                }

            eng.ensure_connected = _ensure_ok  # type: ignore[method-assign]
            eng._send_json = _fake_send  # type: ignore[method-assign]
            eng._collect_turn_response = _fake_collect  # type: ignore[method-assign]
            res = await eng.send_text_turn("Open notepad")
            self.assertEqual(res["outcome"], "error")
            self.assertEqual(turn_calls, 1)

        asyncio.run(_run_no_replay())


if __name__ == "__main__":
    unittest.main()
