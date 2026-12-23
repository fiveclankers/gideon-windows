import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import AsyncMock, MagicMock, patch
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TEST_LOG_DIR = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.setdefault("GIDEON_LOG_DIR", _TEST_LOG_DIR.name)
os.environ.setdefault("GIDEON_NO_ENV_FILE", "1")
os.environ.setdefault("GIDEON_ANSWER_VIEW_PATH", str(Path(_TEST_LOG_DIR.name) / "answer_view.json"))

import acp_engine_win
import acp_transport_win
import engines_win
import gideon_win
import hud_status_win
import win_tools


FAKE_ACP_SERVER = r'''
import json
import os
import sys
import threading

log_path = sys.argv[1]
out_lock = threading.Lock()
log_lock = threading.Lock()
state = {
    "sid": "sess-%d" % os.getpid(),
    "model": "gemini-4-neon",
    "thought": "high",
    "mode": "default",
    "cancel": threading.Event(),
    "inbound": {},
    "prompt_count": 0,
}

def log(event):
    with log_lock:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")
            fh.flush()

def send(obj):
    with out_lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

def configs():
    models = ["gemini-4-neon", "gemini-helium", "gemini-4-hydrogen", "claude-opus-5-5"]
    thoughts = ["low", "medium", "high", "xhigh"]
    return [
        {"id": "model", "name": "Model", "category": "model", "type": "select",
         "currentValue": state["model"],
         "options": [{"value": m, "name": m} for m in models]},
        {"id": "thought_level", "name": "Thinking Level", "category": "thought_level",
         "type": "select", "currentValue": state["thought"],
         "options": [{"value": t, "name": t} for t in thoughts]},
        {"id": "mode", "name": "Mode", "category": "mode", "type": "select",
         "currentValue": state["mode"],
         "options": [{"value": m, "name": m.title()} for m in
                     ["default", "accept-edits", "auto", "plan"]]},
    ]

def update(sid, upd):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": sid, "update": upd}})

def handle_prompt(msg):
    req_id = msg["id"]
    params = msg.get("params") or {}
    sid = params.get("sessionId") or state["sid"]
    blocks = params.get("prompt") or []
    text = " ".join(str(b.get("text") or "") for b in blocks
                    if isinstance(b, dict) and b.get("type") == "text")
    images = [b for b in blocks if isinstance(b, dict) and b.get("type") == "image"]
    state["prompt_count"] += 1
    count = state["prompt_count"]
    log({"event": "prompt", "id": req_id, "sessionId": sid, "text": text,
         "has_image": bool(images),
         "image_mime": images[0].get("mimeType") if images else None,
         "image_data_len": len(str(images[0].get("data") or "")) if images else 0,
         "count": count})
    if "QUOTA" in text:
        send({"jsonrpc": "2.0", "id": req_id,
              "error": {"code": -32603, "message": "Individual quota reached for Gemini"}})
        return
    if "ERROR" in text:
        send({"jsonrpc": "2.0", "id": req_id,
              "error": {"code": -32603, "message": "fake failure"}})
        return
    if "CANCEL" in text:
        update(sid, {"sessionUpdate": "agent_message_chunk",
                     "content": {"type": "text", "text": "Partial reply should not be spoken."}})
        state["cancel"].wait(4.0)
        cancelled = state["cancel"].is_set()
        state["cancel"].clear()
        log({"event": "prompt_cancelled", "cancelled": cancelled, "sessionId": sid})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
        return
    update(sid, {"sessionUpdate": "tool_call", "toolCallId": "tool-1",
                 "title": "Search library", "kind": "execute", "status": "in_progress",
                 "rawInput": {"CommandLine": 'python music_win.py find "jazz"'}})
    perm_id = 900 + count
    entry = {"event": threading.Event(), "response": None}
    state["inbound"][perm_id] = entry
    send({"jsonrpc": "2.0", "id": perm_id, "method": "session/request_permission",
          "params": {"sessionId": sid,
                     "options": [
                         {"optionId": "allow-always", "name": "Always", "kind": "allow_always"},
                         {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                     ]}})
    entry["event"].wait(5.0)
    perm = state["inbound"].pop(perm_id, {})
    log({"event": "permission_response", "response": perm.get("response")})
    update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "tool-1",
                 "title": "Search library", "kind": "execute", "status": "completed"})
    update(sid, {"sessionUpdate": "tool_call", "toolCallId": "tool-2",
                 "title": "File located.txt", "kind": "read", "status": "in_progress",
                 "locations": [{"path": "C:\\Temp\\located.txt"}], "rawInput": {}})
    update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "tool-2",
                 "status": "completed"})
    update(sid, {"sessionUpdate": "agent_thought_chunk",
                 "content": {"type": "text", "text": "private reasoning not spoken"}})
    update(sid, {"sessionUpdate": "agent_message_chunk",
                 "content": {"type": "text", "text": "First sentence is here and ready. "}})
    update(sid, {"sessionUpdate": "agent_message_chunk",
                 "content": {"type": "text", "text": "Second sentence follows now and is complete."}})
    update(sid, {"sessionUpdate": "usage_update", "used": 1400 + count, "size": 1048576,
                 "_meta": {"antigravity": {"turnUsage": {
                     "inputTokens": 1234 + count, "outputTokens": 34, "thoughtTokens": 12,
                     "cachedReadTokens": 100 + count, "cachedWriteTokens": 0,
                     "totalTokens": 1400 + count}}}})
    send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})

def main():
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            log({"event": "initialize", "params": params})
            send({"jsonrpc": "2.0", "id": req_id, "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "Antigravity ACP Server", "version": "1.6.2-test"},
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": True},
                    "sessionCapabilities": {"close": {}, "resume": {}},
                    "_meta": {"antigravity": {"systemPrompt": {"append": True}, "turnUsage": True}},
                },
                "authMethods": [{"id": "oauth-personal", "name": "Continue with Google"}],
            }})
        elif method == "authenticate":
            log({"event": "authenticate", "params": params})
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "session/new":
            log({"event": "session_new", "params": params})
            send({"jsonrpc": "2.0", "id": req_id, "result": {
                "sessionId": state["sid"],
                "configOptions": configs(),
                "models": {"currentModelId": "gemini-4-neon-high"},
                "modes": {
                    "currentModeId": state["mode"],
                    "availableModes": [
                        {"id": m, "name": m.title()}
                        for m in ["default", "accept-edits", "auto", "plan"]
                    ],
                },
                "_meta": {"antigravity": {"tier": {"name": "Google AI Pro"}}},
            }})
        elif method == "session/set_config_option":
            cid = params.get("configId")
            val = params.get("value")
            log({"event": "set_config_option", "configId": cid, "value": val})
            if cid == "model" and val:
                state["model"] = str(val)
            elif cid == "thought_level" and val:
                state["thought"] = str(val)
            elif cid == "mode" and val:
                state["mode"] = str(val)
            send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": configs()}})
            update(state["sid"], {"sessionUpdate": "config_option_update", "configOptions": configs()})
        elif method == "session/prompt":
            threading.Thread(target=handle_prompt, args=(msg,), daemon=True).start()
        elif method == "session/cancel":
            log({"event": "session_cancel", "params": params})
            state["cancel"].set()
        elif method == "session/close":
            log({"event": "session_close", "params": params})
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method is None and "id" in msg:
            item = state["inbound"].get(req_id)
            if isinstance(item, dict):
                item["response"] = msg.get("result")
                item["event"].set()
        else:
            if req_id is not None:
                send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    log({"event": "eof"})

if __name__ == "__main__":
    main()
'''


class _Bus:
    def __init__(self) -> None:
        self.states: list[tuple[str, dict]] = []

    def set_state(self, state: str, **kw) -> None:
        self.states.append((state, dict(kw)))


class _TTS:
    def __init__(self) -> None:
        self.sentences: list[str] = []
        self._gen = 1
        self.prewarmed = 0

    def current_gen(self) -> int:
        return self._gen

    def queue_sentence(self, text: str, gen=None) -> None:
        self.sentences.append(text)

    async def prewarm_ws(self) -> None:
        self.prewarmed += 1

    def interrupt(self) -> None:
        self._gen += 1


def _read_log(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


class TestAgyAcpEngineIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.server = self.tmp / "fake_acp_server.py"
        self.server.write_text(FAKE_ACP_SERVER, encoding="utf-8")
        self.log = self.tmp / "acp.log"
        self.home = self.tmp / "home"
        self.workspace = self.tmp / "workspace"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_engine(self, **kw):
        eng = acp_engine_win.WinAgyAcpEngine(
            _Bus(),
            _TTS(),
            home_dir=self.home,
            workspace_dir=self.workspace,
            preamble="GIDEON test preamble",
            **kw,
        )
        argv = [sys.executable, "-u", str(self.server), str(self.log)]
        eng._build_argv = lambda: list(argv)
        return eng

    def test_streams_tts_reports_tool_permits_allows_tracks_usage_and_reuses_session(self) -> None:
        async def _run() -> None:
            with patch.dict(
                os.environ,
                {"GIDEON_AGY_MODEL": "gemini-helium", "GIDEON_AGY_EFFORT": "low"},
                clear=False,
            ):
                eng = self._make_engine()
                try:
                    await eng.start()
                    self.assertTrue(eng.is_running)
                    self.assertIsNotNone(eng.pid)
                    self.assertEqual(eng.model, "gemini-helium")
                    self.assertEqual(eng.effort, "low")

                    log = _read_log(self.log)
                    sess = next(e for e in log if e["event"] == "session_new")
                    self.assertEqual(sess["params"]["cwd"], str(self.workspace.resolve()))
                    self.assertEqual(sess["params"]["mcpServers"], [])
                    self.assertEqual(
                        sess["params"]["_meta"]["antigravity"]["systemPrompt"]["append"],
                        "GIDEON test preamble",
                    )
                    sets = [(e["configId"], e["value"]) for e in log if e["event"] == "set_config_option"]
                    self.assertIn(("model", "gemini-helium"), sets)
                    self.assertIn(("thought_level", "low"), sets)

                    reply = await eng.send_prompt("Hello there", speak=True)
                    self.assertEqual(
                        reply,
                        "First sentence is here and ready. Second sentence follows now and is complete.",
                    )
                    tts = eng.tts
                    self.assertEqual(
                        tts.sentences,
                        [
                            "First sentence is here and ready.",
                            "Second sentence follows now and is complete.",
                        ],
                    )
                    self.assertNotIn("private reasoning not spoken", " ".join(tts.sentences))
                    self.assertGreaterEqual(tts.prewarmed, 1)
                    details = [kw.get("detail") for st, kw in eng.bus.states if st == "thinking"]
                    self.assertIn("Checking music library...", details)
                    self.assertTrue(any(kw.get("engine") == "agy" for _, kw in eng.bus.states))

                    meta = eng.last_call_meta
                    self.assertEqual(meta["model"], "gemini-helium")
                    self.assertEqual(meta["effort"], "low")
                    self.assertEqual(meta["stop_reason"], "end_turn")
                    self.assertEqual(meta["input_tokens"], 1235)
                    self.assertEqual(meta["output_tokens"], 34)
                    self.assertEqual(meta["thought_tokens"], 12)
                    self.assertEqual(meta["cached_read_tokens"], 101)
                    self.assertEqual(meta["total_tokens"], 1401)
                    self.assertEqual(meta["context_used"], 1401)
                    self.assertEqual(meta["context_size"], 1048576)
                    self.assertIsNotNone(meta["first_token_s"])
                    self.assertGreaterEqual(meta["first_token_s"], 0.0)
                    self.assertFalse(eng.last_turn_cancelled)

                    log = _read_log(self.log)
                    perm = next(e for e in log if e["event"] == "permission_response")
                    self.assertEqual(perm["response"]["outcome"]["outcome"], "selected")
                    self.assertEqual(perm["response"]["outcome"]["optionId"], "allow-always")
                    prompt_events = [e for e in log if e["event"] == "prompt"]
                    self.assertTrue(str(prompt_events[0]["sessionId"]).startswith("sess-"))
                    first_sid = prompt_events[0]["sessionId"]

                    tts_count_before = len(tts.sentences)
                    reply2 = await eng.send_prompt("Warm follow up", speak=False)
                    self.assertEqual(
                        reply2,
                        "First sentence is here and ready. Second sentence follows now and is complete.",
                    )
                    self.assertEqual(len(tts.sentences), tts_count_before)
                    self.assertEqual(eng.last_call_meta["total_tokens"], 1402)
                    prompt_events = [e for e in _read_log(self.log) if e["event"] == "prompt"]
                    self.assertEqual(len(prompt_events), 2)
                    self.assertEqual(prompt_events[0]["sessionId"], prompt_events[1]["sessionId"])

                    png = self.tmp / "shot.png"
                    png.write_bytes(b"\x89PNG\r\n\x1a\nfake-image-bytes")
                    await eng.send_prompt("Look at this", speak=False, image_paths=[str(png)])
                    prompt_events = [e for e in _read_log(self.log) if e["event"] == "prompt"]
                    self.assertTrue(prompt_events[-1]["has_image"])
                    self.assertEqual(prompt_events[-1]["image_mime"], "image/png")
                    self.assertGreater(prompt_events[-1]["image_data_len"], 0)

                    with self.assertRaises(acp_engine_win.AgyAcpError):
                        await eng.send_prompt("ERROR please", speak=False)
                    self.assertEqual(eng.last_call_meta["error"], "Antigravity ACP rejected the request: fake failure")
                    reply3 = await eng.send_prompt("Recovered after error", speak=False)
                    self.assertTrue(reply3.startswith("First sentence"))

                    log_before_cancel = _read_log(self.log)
                    self.assertFalse(any(e["event"] == "session_cancel" for e in log_before_cancel))
                    task = asyncio.create_task(eng.send_prompt("CANCEL this turn", speak=False))
                    for _ in range(100):
                        if any(e["event"] == "prompt" and "CANCEL" in e.get("text", "") for e in _read_log(self.log)):
                            break
                        await asyncio.sleep(0.02)
                    cancel_res = await eng.cancel_active_turn()
                    cancelled_reply = await task
                    self.assertEqual(cancelled_reply, "")
                    self.assertEqual(cancel_res["status"], "cancelled")
                    self.assertTrue(cancel_res["cancelled"])
                    self.assertTrue(eng.last_turn_cancelled)
                    self.assertTrue(eng.last_call_meta["cancelled"])
                    log = _read_log(self.log)
                    cancel_events = [e for e in log if e["event"] == "session_cancel"]
                    self.assertEqual(len(cancel_events), 1)
                    self.assertEqual(cancel_events[0]["params"]["sessionId"], first_sid)
                    self.assertTrue(any(e["event"] == "prompt_cancelled" and e["cancelled"] for e in log))
                finally:
                    await eng.shutdown()
                log = _read_log(self.log)
                self.assertTrue(any(e["event"] == "session_close" for e in log))
                self.assertTrue(any(e["event"] == "eof" for e in log))
                self.assertFalse(eng.is_running)
                self.assertIsNone(eng.pid)

        asyncio.run(_run())

        async def _restart() -> None:
            with patch.dict(
                os.environ,
                {"GIDEON_AGY_MODEL": "gemini-helium", "GIDEON_AGY_EFFORT": "low"},
                clear=False,
            ):
                eng = self._make_engine()
                try:
                    await eng.start()
                    self.assertTrue(eng.is_running)
                    sessions = [e for e in _read_log(self.log) if e["event"] == "session_new"]
                    self.assertEqual(len(sessions), 2)
                    self.assertEqual(sessions[-1]["params"]["cwd"], str(self.workspace.resolve()))
                    self.assertEqual(eng.model, "gemini-helium")
                finally:
                    await eng.shutdown()

        asyncio.run(_restart())


class TestAgyAcpConfigSelection(unittest.TestCase):
    def test_pick_model_and_effort_mapping(self) -> None:
        values = ["gemini-4-neon", "gemini-helium", "gemini-4-hydrogen", "claude-opus-5-5"]
        self.assertEqual(acp_engine_win._pick_model_value("gemini-helium", values), "gemini-helium")
        self.assertEqual(acp_engine_win._pick_model_value("gemini-helium-low", values), "gemini-helium")
        self.assertEqual(acp_engine_win._pick_model_value("helium", values), "gemini-helium")
        self.assertEqual(acp_engine_win._pick_model_value("gemini-4-hydrogen", values), "gemini-4-hydrogen")
        self.assertEqual(acp_engine_win._pick_model_value("claude-opus-5-5", values), "claude-opus-5-5")
        self.assertIsNone(acp_engine_win._pick_model_value("not-a-model", values))
        self.assertEqual(acp_engine_win._split_model_effort("gemini-helium-low"), ("gemini-helium", "low"))
        self.assertEqual(acp_engine_win._split_model_effort("gemini-helium"), ("gemini-helium", None))

    def test_defaults_and_env_overrides(self) -> None:
        class _TTS:
            async def prewarm_ws(self):
                pass

            def queue_sentence(self, s, gen=None):
                pass

        with patch.dict(os.environ, {"GIDEON_AGY_MODEL": "", "GIDEON_AGY_EFFORT": ""}, clear=False):
            eng = acp_engine_win.WinAgyAcpEngine(_Bus(), _TTS())
            self.assertEqual(eng.model, "gemini-helium")
            self.assertEqual(eng.effort, "high")
            self.assertEqual(eng.name, "agy")

        with patch.dict(
            os.environ,
            {"GIDEON_AGY_MODEL": "gemini-4-hydrogen-high", "GIDEON_AGY_EFFORT": "medium"},
            clear=False,
        ):
            eng = acp_engine_win.WinAgyAcpEngine(_Bus(), _TTS())
            self.assertEqual(eng.model, "gemini-4-hydrogen")
            self.assertEqual(eng.effort, "medium")

        with patch.dict(
            os.environ,
            {"GIDEON_AGY_MODEL": "", "GIDEON_AGY_EFFORT": ""},
            clear=False,
        ):
            eng = acp_engine_win.WinAgyAcpEngine(
                _Bus(), _TTS(), model="gemini-helium-xhigh"
            )
            self.assertEqual(eng.model, "gemini-helium")
            self.assertEqual(eng.effort, "xhigh")

    def test_describe_acp_tool_maps_path_and_command(self) -> None:
        eng = acp_engine_win.WinAgyAcpEngine(_Bus(), _TTS(), preamble="")

        label, act = eng._describe_acp_tool(
            {
                "sessionUpdate": "tool_call",
                "kind": "read",
                "title": "File outside_secret.txt",
                "rawInput": {"Path": r"C:\Temp\outside_secret.txt", "EndLine": 1},
            },
            "tool-1",
        )
        self.assertEqual(label, "Reading outside_secret.txt...")
        self.assertEqual(act.domain, "codex")
        self.assertEqual(act.action, "read_files")

        label2, act2 = eng._describe_acp_tool(
            {"kind": "execute", "rawInput": {"CommandLine": 'python music_win.py find "jazz"'}},
            "tool-2",
        )
        self.assertEqual(label2, "Checking music library...")
        self.assertEqual(act2.domain, "music")

        label3, act3 = eng._describe_acp_tool(
            {"kind": "edit", "rawInput": {"Path": r"C:\Temp\notes.md"}},
            "tool-3",
        )
        self.assertEqual(label3, "Updating notes.md...")
        self.assertEqual(act3.domain, "codex")
        self.assertEqual(act3.action, "update_files")

        # Official ACP location metadata works when rawInput has no path.
        label4, act4 = eng._describe_acp_tool(
            {
                "kind": "read",
                "title": "File by location",
                "rawInput": {},
                "locations": [{"path": r"C:\Temp\located.txt"}],
            },
            "tool-4",
        )
        self.assertEqual(label4, "Reading located.txt...")
        self.assertEqual(act4.domain, "codex")
        self.assertEqual(act4.action, "read_files")

    def test_apply_config_options_uses_session_set_config_option(self) -> None:
        async def _run() -> None:
            bus = _Bus()
            tts = _TTS()
            eng = acp_engine_win.WinAgyAcpEngine(
                bus, tts, model="gemini-helium-low", effort="low", preamble=""
            )
            calls: list[tuple[str, dict]] = []
            configs = [
                {
                    "id": "model",
                    "category": "model",
                    "currentValue": "gemini-4-neon",
                    "options": [
                        {"value": "gemini-4-neon", "name": "Neon"},
                        {"value": "gemini-helium", "name": "Helium"},
                    ],
                },
                {
                    "id": "thought_level",
                    "category": "thought_level",
                    "currentValue": "high",
                    "options": [
                        {"value": "low", "name": "Low"},
                        {"value": "xhigh", "name": "Extra"},
                    ],
                },
            ]

            class _FakeTransport:
                is_closed = False

                async def request(self, method, params=None, timeout=None):
                    calls.append((method, dict(params or {})))
                    if method == "session/set_config_option":
                        cid = params["configId"]
                        val = params["value"]
                        for opt in configs:
                            if opt["id"] == cid:
                                opt["currentValue"] = val
                        return {"configOptions": configs}
                    return {}

            eng._transport = _FakeTransport()
            eng._session_id = "sess-fake"
            eng._conn_state = "ready"
            eng._config_options = configs
            self.assertTrue(await eng._apply_model())
            self.assertEqual(eng.model, "gemini-helium")
            self.assertTrue(await eng._apply_effort("low"))
            self.assertEqual(eng.effort, "low")
            self.assertEqual(
                [(m, p.get("configId"), p.get("value")) for m, p in calls],
                [
                    ("session/set_config_option", "model", "gemini-helium"),
                    ("session/set_config_option", "thought_level", "low"),
                ],
            )
            self.assertTrue(await eng._apply_effort("max"))
            self.assertEqual(eng.effort, "xhigh")
            await eng.set_effort("low")
            self.assertEqual(eng.effort, "low")
            eng.shutdown = AsyncMock()
            await eng.shutdown()

        asyncio.run(_run())


class TestAcpTransportUnit(unittest.TestCase):
    def test_transport_kills_cleanly_on_close_and_rejects_double_start(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                script = Path(tmp) / "srv.py"
                script.write_text(
                    "import sys\n"
                    "for line in sys.stdin:\n"
                    "    if line.strip():\n"
                    "        sys.stdout.write('{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"ok\":true}}\\n')\n"
                    "        sys.stdout.flush()\n",
                    encoding="utf-8",
                )
                tr = acp_transport_win.ACPTransport(
                    [sys.executable, "-u", str(script)], cwd=tmp
                )
                await tr.start()
                with self.assertRaises(RuntimeError):
                    await tr.start()
                res = await tr.request("hello", {"x": 1}, timeout=5.0)
                self.assertEqual(res, {"ok": True})
                self.assertFalse(tr.is_closed)
                await tr.close()
                self.assertTrue(tr.is_closed)
                await tr.close()

        asyncio.run(_run())

    def test_transport_surfaces_jsonrpc_errors_and_eof(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                script = Path(tmp) / "srv.py"
                script.write_text(
                    "import json, sys\n"
                    "for line in sys.stdin:\n"
                    "    msg = json.loads(line)\n"
                    "    if msg.get('method') == 'bad':\n"
                    "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':msg['id'],'error':{'code':-32000,'message':'nope'}})+'\\n')\n"
                    "        sys.stdout.flush()\n"
                    "    elif msg.get('method') == 'die':\n"
                    "        sys.exit(3)\n"
                    "    else:\n"
                    "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'ok':1}})+'\\n')\n"
                    "        sys.stdout.flush()\n",
                    encoding="utf-8",
                )
                tr = acp_transport_win.ACPTransport(
                    [sys.executable, "-u", str(script)], cwd=tmp
                )
                await tr.start()
                try:
                    with self.assertRaises(acp_transport_win.ACPError) as ctx:
                        await tr.request("bad", timeout=5.0)
                    self.assertEqual(ctx.exception.code, -32000)
                    with self.assertRaises(acp_transport_win.ACPEOF):
                        await tr.request("die", timeout=5.0)
                finally:
                    await tr.close()

        asyncio.run(_run())


class TestAgyAcpDaemonRouting(unittest.TestCase):
    def _daemon(self, tmp: str):
        return gideon_win.GideonWindows(
            speak_enabled=False,
            track_pids=False,
            conversation_path=Path(tmp) / "conversation.json",
        )

    @patch.dict(os.environ, {"GIDEON_CONVERSATION_BACKEND": "agy"}, clear=False)
    def test_backend_toggle_selects_acp_engine_and_routes_reasoning_intents(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = self._daemon(tmpdir)
                self.assertIsInstance(daemon.agy, acp_engine_win.WinAgyAcpEngine)
                self.assertEqual(daemon._conversation_backend(), "agy")
                self.assertEqual(daemon._reasoning_engine_name(), "agy")
                self.assertEqual(daemon._gideon_warm_backend, "agy")
                self.assertEqual(daemon._last_engine, "agy")

                daemon.agy.send_prompt = AsyncMock(return_value="ACP is answering.")
                daemon.agy.last_call_meta = {
                    "model": "gemini-helium",
                    "first_token_s": 0.42,
                    "stop_reason": "end_turn",
                    "total_tokens": 1500,
                }
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=AssertionError("Codex must not run when GIDEON_CONVERSATION_BACKEND=agy")
                )
                daemon.decision.classify = MagicMock(return_value=("conversation", 0.99, {}))

                with patch.object(gideon_win, "_augment_context_prompt", side_effect=lambda raw, **kw: f"CTX {raw}"):
                    res = asyncio.run(daemon.handle_utterance("Why is the sky blue?"))
                self.assertEqual(res["engine"], "agy")
                self.assertEqual(res["reply"], "ACP is answering.")
                self.assertEqual(res["model"], "gemini-helium")
                daemon.codex.send_prompt.assert_not_awaited()
                daemon.agy.send_prompt.assert_awaited_once()
                self.assertIn("Why is the sky blue?", daemon.agy.send_prompt.await_args.args[0])
                turn_lines = (Path(tmpdir) / "turns.jsonl").read_text(encoding="utf-8").splitlines()
                turn = json.loads(turn_lines[-1])
                self.assertEqual(turn["actual_backend"], "agy")
                self.assertEqual(turn["requested_backend"], "agy")
                self.assertEqual(turn["first_token_s"], 0.42)

                # desktop_task goes to ACP as agentic reasoning, not Codex.
                daemon.agy.send_prompt.reset_mock()
                daemon.agy.send_prompt.return_value = "Opened downloads audit."
                daemon.decision.classify = MagicMock(return_value=("desktop_task", 0.99, {}))
                with patch.object(gideon_win, "_augment_context_prompt", side_effect=lambda raw, **kw: f"CTX {raw}"):
                    res_desk = asyncio.run(
                        daemon.handle_utterance("Check my Downloads folder", source="direct")
                    )
                self.assertEqual(res_desk["engine"], "agy")
                daemon.codex.send_prompt.assert_not_awaited()
                daemon.agy.send_prompt.assert_awaited_once()

                # screen_context attaches screenshot bytes path to ACP reasoning.
                daemon.agy.send_prompt.reset_mock()
                daemon.agy.send_prompt.return_value = "I see a dialog."
                daemon.decision.classify = MagicMock(return_value=("screen_context", 0.99, {}))
                shot_file = Path(tmpdir) / "shot.png"
                shot_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
                with patch.object(
                    gideon_win, "_build_active_window_hint", return_value=""
                ), patch.object(
                    win_tools, "take_screenshot", return_value={"ok": True, "path": str(shot_file)}
                ):
                    res_scr = asyncio.run(daemon.handle_utterance("Look at my screen and help"))
                self.assertEqual(res_scr["engine"], "agy")
                self.assertEqual(res_scr["reply"], "I see a dialog.")
                daemon.codex.send_prompt.assert_not_awaited()
                scr_kwargs = daemon.agy.send_prompt.await_args.kwargs
                self.assertEqual(scr_kwargs.get("image_paths"), [str(shot_file)])
                self.assertFalse(scr_kwargs.get("speak"))

                # music_play_online stays on ACP reasoning path, not Codex.
                daemon.agy.send_prompt.reset_mock()
                daemon.agy.send_prompt.return_value = "Playing some jazz."
                daemon.decision.classify = MagicMock(return_value=("music_play_online", 0.99, {}))
                with patch.object(daemon.decision, "library_context_for", return_value="[Local library matches: none]"):
                    res_music = asyncio.run(daemon.handle_utterance("Play something obscure from YouTube"))
                self.assertEqual(res_music["engine"], "agy")
                daemon.codex.send_prompt.assert_not_awaited()
                daemon.agy.send_prompt.assert_awaited_once()

                # ask_agy route dispatches with only speak= kwarg for simple calls.
                daemon.agy.send_prompt.reset_mock()
                daemon.agy.send_prompt.return_value = "Antigravity checked it."
                daemon.decision.classify = MagicMock(return_value=("ask_agy", 0.99, {}))
                res_ask = asyncio.run(daemon.handle_utterance("Ask Antigravity to check my disk"))
                self.assertEqual(res_ask["engine"], "agy")
                daemon.agy.send_prompt.assert_awaited_once_with(
                    "Ask Antigravity to check my disk", speak=False
                )
                daemon.codex.send_prompt.assert_not_awaited()
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    @patch.dict(os.environ, {"GIDEON_CONVERSATION_BACKEND": "agy"}, clear=False)
    def test_handoff_falls_back_to_acp_when_no_gemini_keys_and_hydrogen_fallback_uses_acp(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = self._daemon(tmpdir)
                daemon.hydrogen.api_keys = ()
                daemon.hydrogen._keys_file = None
                self.assertFalse(daemon._hydrogen_has_keys())
                daemon.tts.wait_until_done = AsyncMock()
                daemon.tts.wait_until_done_detailed = AsyncMock(
                    return_value={"delivery": "delivered", "played_through_sentence": 1}
                )
                daemon.agy.send_prompt = AsyncMock(return_value="Gideon explains it directly.")
                daemon.agy.last_call_meta = {"model": "gemini-helium", "first_token_s": 0.5}
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=AssertionError("Ask Gideon fallback must not hit Codex")
                )
                res = asyncio.run(daemon.run_gideon_handoff(question="Explain the sky"))
                self.assertTrue(res["ok"])
                self.assertEqual(res["engine"], "agy")
                self.assertEqual(res["model"], "gemini-helium")
                self.assertEqual(res["reply"], "Gideon explains it directly.")
                daemon.codex.send_prompt.assert_not_awaited()
                daemon.agy.send_prompt.assert_awaited_once()
                self.assertTrue(daemon.is_gideon_warm())

                # Hydrogen failure fallback uses ACP when backend is agy.
                daemon.hydrogen.api_keys = ("fake-key",)
                daemon.hydrogen._keys_file = None
                daemon.hydrogen.send_prompt = AsyncMock(
                    side_effect=engines_win.HydrogenUnavailableError("503 down")
                )
                daemon.agy.send_prompt = AsyncMock(return_value="ACP fallback answer.")
                daemon.agy.last_call_meta = {"model": "gemini-helium", "first_token_s": 0.6}
                engine_name, reply = asyncio.run(
                    daemon._dispatch_to_hydrogen("Fallback please", speak=False)
                )
                self.assertEqual(engine_name, "agy")
                self.assertEqual(reply, "ACP fallback answer.")
                daemon.codex.send_prompt.assert_not_awaited()
                self.assertEqual(daemon._last_hydrogen_dispatch["actual_backend"], "agy")
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    @patch.dict(os.environ, {"GIDEON_CONVERSATION_BACKEND": "agy"}, clear=False)
    def test_live_ask_codex_routes_to_acp_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            daemon = self._daemon(tmpdir)
            daemon.voice_mode = "live"
            daemon.agy.send_prompt = AsyncMock(return_value="Workspace audit complete.")
            daemon.codex.send_prompt = AsyncMock(
                side_effect=AssertionError("Live ask_codex must use Antigravity ACP when configured")
            )

            async def _run() -> None:
                daemon.live._ws = object()
                daemon.live._setup_complete = True
                daemon.live._ws_is_open = MagicMock(return_value=True)
                daemon.live.inject_system_event = AsyncMock(return_value={"outcome": "ok"})
                res = await daemon._execute_live_tool("ask_codex", {"prompt": "Audit the repo"})
                self.assertEqual(res["status"], "queued")
                self.assertEqual(res["_scheduling"], "WHEN_IDLE")
                await asyncio.gather(*list(daemon._live_bg_tasks))
                daemon.agy.send_prompt.assert_awaited_once_with("Audit the repo", speak=False)
                daemon.codex.send_prompt.assert_not_awaited()
                msg = daemon.live.inject_system_event.await_args.args[0]
                self.assertIn("Audit the repo", msg)
                self.assertIn("Workspace audit complete.", msg)

            asyncio.run(_run())

    @patch.dict(os.environ, {"GIDEON_CONVERSATION_BACKEND": "agy"}, clear=False)
    def test_idle_reaper_respects_active_turn_and_tray_remaining(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            daemon = self._daemon(tmpdir)
            fake_engine = MagicMock()
            fake_engine.is_running = True
            fake_engine.is_turn_active = False
            fake_engine.last_used_ts = 1.0
            fake_engine.shutdown = AsyncMock()
            daemon.agy = fake_engine
            daemon.agy_idle_ttl_s = 10.0
            self.assertIsNotNone(daemon.agy_idle_remaining_s)
            self.assertLessEqual(daemon.agy_idle_remaining_s, 10.0)
            asyncio.run(daemon.idle_reaper_tick())
            fake_engine.shutdown.assert_awaited_once()

            fake_engine.is_turn_active = True
            fake_engine.last_used_ts = 1.0
            fake_engine.shutdown.reset_mock()
            self.assertIsNone(daemon.agy_idle_remaining_s)
            asyncio.run(daemon.idle_reaper_tick())
            fake_engine.shutdown.assert_not_awaited()

    @patch.dict(os.environ, {"GIDEON_CONVERSATION_BACKEND": "agy"}, clear=False)
    def test_tool_history_modes_quota_and_hydrogen_fallback(self) -> None:
        async def _run() -> None:
            acp_tmp = Path(tmpdir) / "acp_engine"
            acp_tmp.mkdir(parents=True, exist_ok=True)
            server = acp_tmp / "fake_acp_server.py"
            server.write_text(FAKE_ACP_SERVER, encoding="utf-8")
            acp_log = acp_tmp / "acp.log"
            with patch.dict(os.environ, {"GIDEON_AGY_MODEL": "gemini-helium", "GIDEON_AGY_EFFORT": "high"}, clear=False):
                eng = acp_engine_win.WinAgyAcpEngine(
                    _Bus(),
                    _TTS(),
                    home_dir=acp_tmp / "home",
                    workspace_dir=acp_tmp / "workspace",
                    preamble="GIDEON test preamble",
                )
            argv = [sys.executable, "-u", str(server), str(acp_log)]
            eng._build_argv = lambda: list(argv)
            try:
                await eng.start()
                self.assertEqual(eng.mode, "default")
                self.assertTrue(await eng.set_mode("accept-edits"))
                self.assertEqual(eng.mode, "accept-edits")
                await eng.send_prompt("Use your tools", speak=False)
                self.assertIn("Checking music library...", eng.last_tool_calls)
                self.assertIn("Reading located.txt...", eng.last_tool_calls)
                with self.assertRaises(acp_engine_win.AgyAcpError) as ctx:
                    await eng.send_prompt("QUOTA please", speak=False)
                self.assertTrue(ctx.exception.is_quota)
                self.assertTrue(eng.last_call_meta.get("is_quota"))
            finally:
                await eng.shutdown()

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                asyncio.run(_run())
                daemon = self._daemon(tmpdir)
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=AssertionError("Codex must not run for agy fallback")
                )
                daemon.agy.send_prompt = AsyncMock(
                    side_effect=acp_engine_win.AgyAcpError("Individual quota reached", is_quota=True)
                )
                spoken: list[str] = []
                daemon._say = lambda msg: spoken.append(msg)
                reply = asyncio.run(daemon._dispatch_to_agy("Quota hit", speak=True))
                self.assertIn("usage limit", reply.lower())
                self.assertTrue(daemon._agy_in_cooldown())
                self.assertEqual(daemon._last_agy_dispatch["outcome"], "error")
                self.assertTrue(daemon._last_agy_dispatch.get("is_quota"))

                daemon.agy.send_prompt.reset_mock()
                reply2 = asyncio.run(daemon._dispatch_to_agy("Still cooling", speak=True))
                self.assertIn("usage limit", reply2.lower())
                daemon.agy.send_prompt.assert_not_awaited()

                # Non-quota ACP failure falls back to Hydrogen when allowed.
                daemon._agy_quota_until = 0.0
                daemon.agy.send_prompt = AsyncMock(
                    side_effect=acp_engine_win.AgyAcpError("transport hiccup", is_quota=False)
                )
                daemon.hydrogen.api_keys = ("fake-key",)
                daemon.hydrogen._keys_file = None
                daemon.hydrogen.send_prompt = AsyncMock(return_value="Hydrogen picked it up.")
                daemon.hydrogen.last_call_meta = {"model": "gemini-helium", "thinking_level": "high"}
                reply3 = asyncio.run(
                    daemon._dispatch_to_reasoning(
                        "Fallback check",
                        speak=False,
                        allow_hydrogen_fallback=True,
                    )
                )
                self.assertEqual(reply3, "Hydrogen picked it up.")
                self.assertEqual(daemon._last_agy_dispatch["actual_backend"], "hydrogen")
                self.assertEqual(daemon._last_agy_dispatch["outcome"], "fallback_ok")
                daemon.codex.send_prompt.assert_not_awaited()
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    @patch.dict(os.environ, {"GIDEON_CONVERSATION_BACKEND": "agy"}, clear=False)
    def test_circle_screen_web_search_and_tray_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_log_dir = gideon_win.LOG_DIR
            try:
                gideon_win.LOG_DIR = Path(tmpdir)
                daemon = self._daemon(tmpdir)
                daemon.codex.send_prompt = AsyncMock(
                    side_effect=AssertionError("Codex must not run when agy is selected")
                )
                daemon._say = lambda msg: None

                # Circle defaults to ACP, uses image blocks, tool attribution, and Antigravity label.
                self.assertEqual(daemon._circle_vision_model, "agy")
                self.assertEqual(daemon.circle_ask.provider_destination, "Antigravity")
                self.assertEqual(daemon.set_circle_vision_model("antigravity"), "agy")
                daemon.agy.model = "gemini-helium"
                seen_circle_images: list[str] = []

                async def _fake_agy_send(prompt: str, *, speak: bool = True, timeout_s: float = 90.0, image_paths=None, effort=None):
                    del prompt, speak, timeout_s, effort
                    self.assertTrue(image_paths)
                    p = Path(image_paths[0])
                    self.assertTrue(p.is_file())
                    self.assertTrue(p.read_bytes().startswith(b"\x89PNG"))
                    seen_circle_images.append(str(p))
                    daemon.agy.last_tool_calls = ["Checking WhatsApp sent..."]
                    return json.dumps({
                        "title": "PO Status",
                        "short_answer": "Sent to Dad on WhatsApp.",
                        "prose": "Matched AF-26-27-PO-030 in recent_sent.",
                        "equations": [],
                        "speech_summary": "Yes, that PO was already sent.",
                    })

                daemon.agy.send_prompt = _fake_agy_send  # type: ignore[method-assign]
                loop = asyncio.new_event_loop()
                th = threading.Thread(target=loop.run_forever, daemon=True)
                th.start()
                try:
                    with patch.object(gideon_win, "_build_active_window_hint", return_value=""):
                        fn = daemon.build_circle_vision_fn(loop)
                        res = fn("Has this PO been sent?", b"\x89PNG\r\n\x1a\nfake", threading.Event())
                    self.assertEqual(res["provider"], "Antigravity")
                    self.assertEqual(res["model"], "gemini-helium")
                    self.assertIn("Checking WhatsApp sent...", res["tools"])
                    self.assertEqual(len(seen_circle_images), 1)
                    self.assertFalse(Path(seen_circle_images[0]).exists())
                finally:
                    loop.call_soon_threadsafe(loop.stop)
                    th.join(timeout=2.0)
                    loop.close()

                # Live web_search uses ACP when selected.
                daemon.agy.send_prompt = AsyncMock(return_value="Tokyo is sunny and 21 degrees.")
                ws = asyncio.run(daemon._execute_live_tool("web_search", {"query": "Tokyo weather"}))
                self.assertTrue(ws["ok"])
                self.assertEqual(ws["source"], "antigravity_web_search")
                self.assertEqual(ws["answer"], "Tokyo is sunny and 21 degrees.")

                # web_search intent routes to ACP and returns engine=agy.
                daemon.agy.send_prompt.reset_mock()
                daemon.agy.send_prompt.return_value = "Latest news is quiet."
                daemon.decision.classify = MagicMock(return_value=("web_search", 0.99, {}))
                res_web = asyncio.run(daemon.handle_utterance("Latest Tokyo news"))
                self.assertEqual(res_web["engine"], "agy")
                self.assertIn("web search", daemon.agy.send_prompt.await_args.args[0].lower())
                self.assertIn("Latest Tokyo news", daemon.agy.send_prompt.await_args.args[0])

                # Tray options and provider overrides reflect Antigravity.
                self.assertIn("agy", [k for k, _ in gideon_win._TRAY_WEB_SEARCH_BACKENDS])
                self.assertIn("agy", [k for k, _ in gideon_win._TRAY_CIRCLE_VISION_MODELS])
                self.assertEqual(daemon.set_web_search_backend("antigravity"), "agy")
                with self.assertRaises(ValueError):
                    daemon.set_web_search_backend("nope")
                daemon._last_engine = "agy"
                daemon._last_agy_dispatch = {"model": "gemini-helium"}
                ov = gideon_win._collect_tray_provider_overrides(daemon)
                self.assertEqual(ov["reasoning"]["actual_active_model"], "gemini-helium")
                daemon.codex.send_prompt.assert_not_awaited()
            finally:
                gideon_win.LOG_DIR = orig_log_dir

    def test_stream_json_transport_toggle_keeps_legacy_engine(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"GIDEON_AGY_TRANSPORT": "stream-json"}, clear=False):
                daemon = gideon_win.GideonWindows(
                    speak_enabled=False,
                    track_pids=False,
                    conversation_path=Path(tmpdir) / "conversation.json",
                )
            self.assertIsInstance(daemon.agy, engines_win.WinAgyEngine)

    def test_hud_activity_labels_use_antigravity_when_engine_is_agy(self) -> None:
        handoff = hud_status_win.resolve_activity_status(
            hud_status_win.HudActivity(
                operation_id="x",
                mode="codex",
                domain="codex",
                action="handoff",
                phase="running",
            ),
            state="thinking",
            engine="agy",
        )
        self.assertEqual(handoff.primary_label, "Asking Antigravity")
        cancelled = hud_status_win.resolve_activity_status(
            hud_status_win.HudActivity(
                operation_id="x",
                mode="codex",
                domain="codex",
                action="cancelled",
                phase="cancelled",
            ),
            state="thinking",
            engine="agy",
        )
        self.assertEqual(cancelled.primary_label, "Antigravity cancelled")
        codex_handoff = hud_status_win.resolve_activity_status(
            hud_status_win.HudActivity(
                operation_id="x",
                mode="codex",
                domain="codex",
                action="handoff",
                phase="running",
            ),
            state="thinking",
            engine="codex",
        )
        self.assertEqual(codex_handoff.primary_label, "Asking Codex")


if __name__ == "__main__":
    unittest.main(verbosity=2)
