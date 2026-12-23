"""End-to-end daily-driver workflow regression suite (Astra Audit Wave 2)."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import answer_view_win
import engines_win
import gideon_win
import hud_status_win as hs
import hud_win
import live_engine_win as le
import local_files_win as lf
import phone_pull_win as pp
import phone_transfer_win as pt
import whatsapp_win as wa
import win_tools
from datetime import datetime, timedelta


def _write_nonempty(path: Path, data: bytes = b"sample-bytes") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class _FakeLiveWS:
    def __init__(self, script_fn=None) -> None:
        self.sent: list[dict] = []
        self._incoming: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.close_code: int | None = None
        self._script_fn = script_fn

    def push_server(self, payload: dict) -> None:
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


class _FakeCodexTransport:
    def __init__(self, *, delay_turn_started: bool = False) -> None:
        self.is_alive = True
        self.proc = MagicMock(pid=4242)
        self.requests: list[tuple[str, dict]] = []
        self.delay_turn_started = delay_turn_started
        self.turn_start_gate: asyncio.Event = asyncio.Event()
        self.interrupt_seen: asyncio.Event = asyncio.Event()
        self.on_notification = None

    async def start(self) -> None:
        self.is_alive = True

    async def close(self) -> None:
        self.is_alive = False

    async def request(self, method: str, params: dict, timeout: float = 20.0):
        self.requests.append((method, dict(params)))
        if method == "initialize":
            return {"capabilities": {}}
        if method == "thread/start":
            return {"thread": {"id": "thr-audit-1"}}
        if method == "turn/start":
            if self.delay_turn_started:
                await self.turn_start_gate.wait()
            if self.on_notification is not None:
                await self.on_notification("turn/started", {"turn": {"id": "turn-cold-99"}})
            return {"turn": {"id": "turn-cold-99"}}
        if method == "turn/interrupt":
            self.interrupt_seen.set()
            if self.on_notification is not None:
                await self.on_notification(
                    "turn/completed",
                    {"turn": {"id": params.get("turnId"), "status": "interrupted"}},
                )
            return {}
        return {}


class TestDailyDriverFileAndWhatsAppWorkflows(unittest.TestCase):
    def setUp(self) -> None:
        lf.reset_session_context()
        pp.reset_state()

    def tearDown(self) -> None:
        lf.reset_session_context()
        pp.reset_state()

    def test_firebricks_find_open_send_reveal_same_file_zero_codex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            dl = home / "Downloads"
            desk = home / "Desktop"
            docs = home / "Documents"
            pics = home / "Pictures"
            for d in (dl, desk, docs, pics):
                d.mkdir(parents=True)

            target_png = _write_nonempty(dl / "Jay-Jagdamba-Fire-Bricks-Section.png", b"\x89PNGfirebricks")

            wa_dir = root / "wa"
            wa_dir.mkdir()
            contacts_path = wa_dir / "contacts.json"
            wa.save_contact("Dad", "+919990609333", aliases=["Father", "Papa"], trusted=True, path=contacts_path)
            sess_dir = wa_dir / "session"
            sess_dir.mkdir()
            (sess_dir / "creds.json").write_text(
                json.dumps({"me": {"id": "919999999999:1@s.whatsapp.net"}, "registered": True}),
                encoding="utf-8",
            )

            sent_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], timeout_s: float = 30.0, **_kw):
                subcmd = cmd[2] if len(cmd) > 2 else ""
                if subcmd == "status":
                    return 0, json.dumps({"ok": True, "linked": True}), ""
                sent_cmds.append(list(cmd))
                return 0, json.dumps(
                    {
                        "ok": True,
                        "status": "sent",
                        "message_id": "MSG_FB_1",
                        "mimetype": "image/png",
                        "results": [
                            {
                                "file": str(target_png.resolve()),
                                "filename": target_png.name,
                                "size_bytes": target_png.stat().st_size,
                                "mimetype": "image/png",
                                "message_id": "MSG_FB_1",
                            }
                        ],
                    }
                ), ""

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_dir,
                contacts_path=contacts_path,
                recent_sent_path=wa_dir / "recent.json",
                runner=fake_runner,
            )

            daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
            daemon.codex.send_prompt = AsyncMock(side_effect=AssertionError("must not call Codex"))

            def _fake_known_folder(name: str) -> Path:
                return {"downloads": dl, "desktop": desk, "documents": docs, "pictures": pics}.get(name, dl)

            with (
                patch.object(Path, "home", return_value=home),
                patch.object(lf, "get_known_folder", side_effect=_fake_known_folder),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
                patch("local_files_win.os.startfile", create=True) as m_start,
                patch("local_files_win.subprocess.Popen") as m_popen,
                patch.object(wa, "get_default_manager", return_value=mgr),
            ):
                # 1. "Find my Firebricks picture"
                res_search = asyncio.run(daemon._execute_live_tool("search_files", {"query": "Firebricks"}))
                self.assertTrue(res_search["ok"], msg=res_search)
                self.assertEqual(Path(res_search["best"]["path"]), target_png.resolve())

                # 2. "Open it"
                res_open = asyncio.run(daemon._execute_live_tool("open_local_file", {"query": "it"}))
                self.assertTrue(res_open["ok"], msg=res_open)
                self.assertTrue(res_open["silent"])
                self.assertEqual(Path(res_open["path"]), target_png.resolve())
                m_start.assert_called_with(str(target_png.resolve()))

                # 3. "Send that to Dad"
                res_send = asyncio.run(
                    daemon._execute_live_tool("send_whatsapp_document", {"recipient": "Dad", "file_query": "that"})
                )
                self.assertTrue(res_send["ok"], msg=res_send)
                self.assertEqual(res_send["status"], "sent")
                self.assertEqual(res_send["filename"], "Jay-Jagdamba-Fire-Bricks-Section.png")
                self.assertIn(str(target_png.resolve()), sent_cmds[0])

                # 4. "Open where it is" (via fast-lane reflex too!)
                res_rev = asyncio.run(daemon.handle_utterance("open where it is saved"))
                self.assertEqual(res_rev["handled_by"], "reflex")
                self.assertEqual(res_rev["intent"], "open_local_file")
                self.assertEqual(res_rev["reply"], "")
                m_popen.assert_called_once_with(["explorer.exe", f"/select,{target_png.resolve()}"])

                # 5. "Open Downloads" via fast-lane reflex
                res_dl = asyncio.run(daemon.handle_utterance("open Downloads"))
                self.assertEqual(res_dl["handled_by"], "reflex")
                self.assertEqual(res_dl["reply"], "")
                self.assertEqual(Path(res_dl["result"]["path"]), dl)

    def test_stale_phone_pdf_never_beats_newer_downloads_search_on_whatsapp_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            dl = home / "Downloads"
            desk = home / "Desktop"
            dl.mkdir(parents=True)
            desk.mkdir(parents=True)

            old_phone_pdf = _write_nonempty(desk / "confidential_phone.pdf", b"%PDF-old-secret")
            new_dl_quote = _write_nonempty(dl / "SRJ_Quotation_2026.pdf", b"%PDF-srj-new")

            wa_dir = root / "wa"
            wa_dir.mkdir()
            contacts_path = wa_dir / "contacts.json"
            wa.save_contact("Dad", "+919990609333", trusted=True, path=contacts_path)
            sess_dir = wa_dir / "session"
            sess_dir.mkdir()
            (sess_dir / "creds.json").write_text(
                json.dumps({"me": {"id": "919999999999:1@s.whatsapp.net"}, "registered": True}),
                encoding="utf-8",
            )

            sent_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], timeout_s: float = 30.0, **_kw):
                subcmd = cmd[2] if len(cmd) > 2 else ""
                if subcmd == "status":
                    return 0, json.dumps({"ok": True, "linked": True}), ""
                sent_cmds.append(list(cmd))
                return 0, json.dumps(
                    {
                        "ok": True,
                        "status": "sent",
                        "message_id": "MSG_SRJ_1",
                        "mimetype": "application/pdf",
                        "results": [
                            {
                                "file": str(new_dl_quote.resolve()),
                                "filename": new_dl_quote.name,
                                "size_bytes": new_dl_quote.stat().st_size,
                                "mimetype": "application/pdf",
                                "message_id": "MSG_SRJ_1",
                            }
                        ],
                    }
                ), ""

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_dir,
                contacts_path=contacts_path,
                recent_sent_path=wa_dir / "recent.json",
                runner=fake_runner,
            )

            daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)

            def _fake_known_folder(name: str) -> Path:
                return dl if name == "downloads" else desk

            with (
                patch.object(Path, "home", return_value=home),
                patch.object(lf, "get_known_folder", side_effect=_fake_known_folder),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
                patch.object(wa, "get_default_manager", return_value=mgr),
            ):
                # 1. Earlier phone pull sets last_pulled_path
                pp._set_last_pulled_path(old_phone_pdf)
                self.assertEqual(pp.get_last_pulled_path(), old_phone_pdf)

                # 2. Newer local Downloads search
                found = asyncio.run(daemon._execute_live_tool("search_files", {"query": "SRJ quotation"}))
                self.assertTrue(found["ok"])
                self.assertEqual(Path(found["best"]["path"]), new_dl_quote.resolve())

                # 3. "send it to Dad" MUST send SRJ_Quotation_2026.pdf, NOT confidential_phone.pdf
                res_send = asyncio.run(
                    daemon._execute_live_tool("send_whatsapp_document", {"recipient": "Dad", "file_query": "it"})
                )
                self.assertTrue(res_send["ok"], msg=res_send)
                self.assertEqual(res_send["filename"], "SRJ_Quotation_2026.pdf")
                self.assertIn(str(new_dl_quote.resolve()), sent_cmds[0])
                self.assertNotIn(str(old_phone_pdf.resolve()), sent_cmds[0])

    def test_recent_downloads_defaults_to_3_and_everything_today_returns_full_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)
            now = time.time()
            for idx in range(6):
                p = _write_nonempty(dl / f"doc_{idx}.pdf", b"%PDF-item")
                os.utime(p, (now - idx * 30, now - idx * 30))
            _write_nonempty(dl / "in_progress.crdownload", b"partial")

            daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
            with (
                patch.object(Path, "home", return_value=home),
                patch.object(lf, "get_known_folder", return_value=dl),
            ):
                recent = asyncio.run(
                    daemon._execute_live_tool("search_files", {"query": "What's in my recent downloads?"})
                )
                self.assertTrue(recent["ok"])
                self.assertEqual(recent["count"], 3)
                self.assertNotIn("in_progress.crdownload", [f["filename"] for f in recent["results"]])

                full_day = asyncio.run(
                    daemon._execute_live_tool(
                        "search_files",
                        {"query": "everything today", "folder": "downloads", "all_today": True},
                    )
                )
                self.assertTrue(full_day["ok"])
                self.assertEqual(full_day["count"], 6)

    def test_whatsapp_inbox_passes_wave1b_structured_fields(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        with patch.object(wa, "list_incoming_whatsapp_docs", return_value={"ok": True, "items": []}) as m_list:
            asyncio.run(
                daemon._execute_live_tool(
                    "whatsapp_inbox",
                    {
                        "action": "list_docs",
                        "from_contact": "Dad",
                        "direction": "received",
                        "media_type": "document",
                        "extension": "pdf",
                        "date_filter": "yesterday",
                        "ordering": "newest",
                        "limit": 5,
                    },
                )
            )
        self.assertEqual(m_list.call_args.kwargs["media_type"], "document")
        self.assertEqual(m_list.call_args.kwargs["extension"], "pdf")
        self.assertEqual(m_list.call_args.kwargs["date_filter"], "yesterday")
        self.assertEqual(m_list.call_args.kwargs["ordering"], "newest")

        with patch.object(wa, "pull_incoming_whatsapp_doc", return_value={"ok": True, "status": "pulled"}) as m_pull:
            asyncio.run(
                daemon._execute_live_tool(
                    "whatsapp_inbox",
                    {
                        "action": "pull_doc",
                        "message_id": "MSG_Q2",
                        "from_contact": "Dad",
                        "direction": "received",
                        "media_type": "document",
                        "extension": "pdf",
                        "date_filter": "yesterday",
                        "ordering": "oldest",
                    },
                )
            )
        self.assertEqual(m_pull.call_args.kwargs["message_id"], "MSG_Q2")
        self.assertEqual(m_pull.call_args.kwargs["ordering"], "oldest")


class TestPerTurnLedgerAndSilentPolicy(unittest.TestCase):
    def test_window_switch_dedup_vs_distinct_actions_and_turns_and_search_then_open_silent(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        ws_list: list[_FakeLiveWS] = []
        os_calls: list[tuple[str, str]] = []

        def fake_win_ctrl(action: str, target: str = "") -> dict:
            os_calls.append((action, target))
            return {"ok": True, "action": action, "title": target or "Muse", "process": "ego.exe", "silent": True}

        def script(ws: _FakeLiveWS, msg: dict) -> None:
            if "setup" in msg:
                ws.push_server({"setupComplete": {}})
            elif "clientContent" in msg and msg["clientContent"].get("turnComplete") is True:
                txt = msg["clientContent"]["turns"][0]["parts"][0]["text"]
                if txt == "Switch x3":
                    ws.push_server(
                        {
                            "toolCall": {
                                "functionCalls": [
                                    {"id": "s1", "name": "window_control", "args": {"action": "switch"}},
                                    {"id": "s2", "name": "window_control", "args": {"action": "switch"}},
                                    {"id": "s3", "name": "window_control", "args": {"action": "switch"}},
                                ]
                            }
                        }
                    )
                elif txt == "Switch Muse and maximize":
                    ws.push_server(
                        {
                            "toolCall": {
                                "functionCalls": [
                                    {"id": "sm1", "name": "window_control", "args": {"action": "switch", "target": "Muse"}},
                                    {"id": "sm2", "name": "window_control", "args": {"action": "maximize"}},
                                ]
                            }
                        }
                    )
                elif txt == "Switch turn A" or txt == "Switch turn B":
                    ws.push_server(
                        {"toolCall": {"functionCalls": [{"id": f"t-{txt}", "name": "window_control", "args": {"action": "switch"}}]}}
                    )
                elif txt == "Open quote":
                    ws.push_server(
                        {"toolCall": {"functionCalls": [{"id": "q1", "name": "search_files", "args": {"query": "SRJ"}}]}}
                    )
            elif "toolResponse" in msg:
                resps = msg["toolResponse"]["functionResponses"]
                if resps and resps[0]["name"] == "search_files":
                    ws.push_server(
                        {"toolCall": {"functionCalls": [{"id": "q2", "name": "open_local_file", "args": {"query": "it"}}]}}
                    )

        async def run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                dl = Path(tmp) / "Downloads"
                dl.mkdir()
                quote = _write_nonempty(dl / "SRJ_Quote.pdf", b"%PDF-srj")
                eng = le.WinGeminiLiveEngine(
                    daemon.bus,
                    tool_executor=daemon._execute_live_tool,
                    speak_enabled=False,
                    api_keys=("key-ledger",),
                    ws_connector=lambda _url: ws_list.append(_FakeLiveWS(script)) or ws_list[-1],
                )
                daemon.live = eng

                with (
                    patch.object(win_tools, "window_control", side_effect=fake_win_ctrl),
                    patch.object(lf, "get_known_folder", return_value=dl),
                    patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
                    patch("local_files_win.os.startfile", create=True),
                ):
                    # 1. 3 concurrent switch calls in 1 turn -> 1 physical switch
                    os_calls.clear()
                    r1 = await eng.send_text_turn("Switch x3", timeout_s=5.0)
                    self.assertEqual(r1["outcome"], "ok")
                    self.assertEqual(r1["reply"], "")
                    self.assertEqual(os_calls, [("switch", "")])

                    # 2. switch(Muse) + maximize in 1 turn -> BOTH execute
                    os_calls.clear()
                    r2 = await eng.send_text_turn("Switch Muse and maximize", timeout_s=5.0)
                    self.assertEqual(r2["outcome"], "ok")
                    self.assertEqual(r2["reply"], "")
                    self.assertEqual(os_calls, [("switch", "Muse"), ("maximize", "")])

                    # 3. Two separate quick "Switch" turns back-to-back -> BOTH execute
                    os_calls.clear()
                    await eng.send_text_turn("Switch turn A", timeout_s=5.0)
                    await eng.send_text_turn("Switch turn B", timeout_s=5.0)
                    self.assertEqual(os_calls, [("switch", ""), ("switch", "")])

                    # 4. Internal search_files followed by open_local_file in same turn -> SILENT!
                    r4 = await eng.send_text_turn("Open quote", timeout_s=5.0)
                    self.assertEqual(r4["outcome"], "ok")
                    self.assertEqual(r4["reply"], "")
                    last_resp = [m["toolResponse"]["functionResponses"] for m in ws_list[0].sent if "toolResponse" in m][-1]
                    self.assertEqual(last_resp[0]["name"], "open_local_file")
                    self.assertEqual(last_resp[0]["scheduling"], "SILENT")
                    self.assertEqual(Path(r4["tool_calls"][-1]["result"]["path"]), quote.resolve())

                await eng.shutdown()

        asyncio.run(run())


class TestCodexLifecycleAndHudOwnership(unittest.TestCase):
    def setUp(self) -> None:
        lf.reset_session_context()

    def tearDown(self) -> None:
        lf.reset_session_context()

    def test_90s_codex_hud_survives_live_idle_and_unrelated_jori_turn(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.voice_mode = "live"
        daemon._codex_heartbeat_interval_s = 0.03
        codex_gate = asyncio.Event()

        async def slow_codex(prompt: str, *, speak: bool = False, **_kw) -> str:
            await codex_gate.wait()
            return "Updated 4 files."

        daemon.codex.send_prompt = slow_codex
        daemon.live._ws = object()
        daemon.live._setup_complete = True
        daemon.live._ws_is_open = MagicMock(return_value=True)
        daemon.live.inject_system_event = AsyncMock(return_value={"outcome": "ok", "reply": "Done."})

        async def run() -> None:
            res = await daemon._execute_live_tool("ask_codex", {"prompt": "Refactor the invoice parser"})
            self.assertIn(res["status"], {"warming", "queued"})
            await asyncio.sleep(0.05)
            self.assertTrue(daemon.has_active_background_codex_job())
            self.assertIsNotNone(lf.get_session_context().active_codex_job)

            # Simulate 90s elapsed on the active Codex job
            daemon._active_codex_job.started_mono = time.monotonic() - 90.0  # type: ignore[union-attr]

            # Unrelated Jori PTT turn + ordinary barge-in MUST NOT kill Codex!
            daemon.live.interrupt = AsyncMock()
            daemon.hydrogen.interrupt = AsyncMock()
            daemon.agy.interrupt = AsyncMock()
            await daemon.interrupt_active_turn()
            self.assertTrue(daemon.has_active_background_codex_job())

            # Foreground Jori takes HUD briefly...
            daemon.bus.set_state(
                "listening",
                detail="PTT",
                engine="gemini_live",
                model="gemini-4-live",
                activity=hs.HudActivity(operation_id="ptt-9", mode="jori", domain="jori_listening", action="listening", phase="running").to_dict(),
            )
            self.assertEqual(daemon.bus.state, "listening")

            # ...then Jori finishes and tries to set "idle": WinSignalBus MUST restore Codex pill!
            daemon.bus.set_state("idle")
            snap = daemon.bus.snapshot()
            self.assertEqual(snap["state"], "thinking")
            self.assertEqual(snap["engine"], "codex")
            self.assertTrue(snap["background_job_active"])
            self.assertGreaterEqual(snap["elapsed_s"], 89.0)

            # HudStateController must NOT mark a 90s active background Codex snapshot stale at 60s
            wall = [1700000000.0]
            mono = [100.0]
            ctrl = hud_win.HudStateController(
                fullscreen_checker=lambda: False,
                pid_alive_checker=lambda _pid: True,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )
            ctrl.ingest_payload({**snap, "ts": wall[0], "pid": 100})
            wall[0] += 90.0
            mono[0] += 90.0
            model = ctrl.step()
            self.assertTrue(model.visible)
            self.assertEqual(model.accent_hex, "#D8B4FE")
            self.assertEqual(model.secondary_text, "CODEX")
            self.assertIn("90s", model.primary_text)

            # Status query reflex while running
            st_res = await daemon.handle_utterance("What is Codex doing?")
            self.assertEqual(st_res["handled_by"], "reflex")
            self.assertIn("90 seconds", st_res["reply"])

            # Finish Codex cleanly
            codex_gate.set()
            await asyncio.gather(*list(daemon._live_bg_tasks))
            self.assertFalse(daemon.has_active_background_codex_job())
            self.assertIsNone(lf.get_session_context().active_codex_job)

        asyncio.run(run())

    def test_hold_codex_during_startup_sends_turn_interrupt_and_never_leaks_partial_reply(self) -> None:
        async def run() -> None:
            fake_t = _FakeCodexTransport(delay_turn_started=True)
            eng = engines_win.WinCodexEngine(bus=None, tts=None)
            eng._transport = fake_t  # type: ignore[assignment]
            eng._thread_id = "thr-audit-1"
            fake_t.on_notification = eng._on_notification

            # 1. Cold/starting turn: cancel BEFORE turn/started delivers _active_turn_id
            turn_task = asyncio.create_task(eng.send_prompt("Long audit", speak=False))
            await asyncio.sleep(0.02)
            self.assertIsNone(eng._active_turn_id)
            cancel_res = await eng.cancel_active_turn()
            self.assertTrue(cancel_res["cancelled"])
            self.assertEqual(cancel_res["status"], "cancelling")
            self.assertTrue(cancel_res["pending_interrupt"])

            # Now turn/start completes & emits turn/started -> engine immediately sends turn/interrupt!
            fake_t.turn_start_gate.set()
            reply = await asyncio.wait_for(turn_task, timeout=2.0)
            self.assertEqual(reply, "")
            self.assertTrue(eng.last_turn_cancelled)
            self.assertTrue(fake_t.interrupt_seen.is_set())
            self.assertTrue(any(m == "turn/interrupt" for m, _ in fake_t.requests))

        asyncio.run(run())

    def test_hold_codex_daemon_reflex_and_safety_net_never_relay_partial_reply(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.voice_mode = "live"
        fake_t = _FakeCodexTransport(delay_turn_started=True)
        daemon.codex._transport = fake_t  # type: ignore[assignment]
        daemon.codex._thread_id = "thr-audit-1"
        fake_t.on_notification = daemon.codex._on_notification
        daemon.live._ws = object()
        daemon.live._setup_complete = True
        daemon.live._ws_is_open = MagicMock(return_value=True)
        daemon.live.inject_system_event = AsyncMock(return_value={"outcome": "ok"})

        async def run() -> None:
            await daemon._execute_live_tool("ask_codex", {"prompt": "Check everything"})
            await asyncio.sleep(0.02)

            # Simulate Live 0-tool turn where Jori failed to call manage_codex and user said "Hold Codex"
            safety = await daemon.handle_live_voice_turn(
                {
                    "outcome": "ok",
                    "transcript": "Hold Codex",
                    "reply": "I cannot stop Codex right now.",
                    "tool_calls": [],
                    "model": "gemini-4-live",
                }
            )
            self.assertIsNotNone(safety["safety_net"])
            self.assertEqual(safety["safety_net"]["kind"], "codex_control")
            self.assertEqual(safety["safety_net"]["action"], "cancel")

            fake_t.turn_start_gate.set()
            await asyncio.gather(*list(daemon._live_bg_tasks))
            daemon.live.inject_system_event.assert_not_awaited()

        asyncio.run(run())


class TestFocusProtectedDictationPaste(unittest.TestCase):
    def test_focus_change_before_paste_copies_without_ctrl_v(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stop_file = root / "stop.signal"
            orig_log, orig_rt = gideon_win.LOG_DIR, gideon_win.RUNTIME_ROOT
            gideon_win.LOG_DIR = root / "logs"
            gideon_win.RUNTIME_ROOT = root
            try:
                daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
                daemon.voice_mode = "classic"
                daemon.stt = MagicMock()
                daemon.stt.live_streaming_enabled.return_value = False
                daemon.stt.active_backend.return_value = "groq"
                daemon.stt.transcribe_pcm.return_value = "Quotation for AF Enterprises"
                daemon.tts = MagicMock()
                daemon.tts._is_speaking = False
                daemon.tts.is_busy.return_value = False
                daemon.tts.interrupt = AsyncMock()
                daemon.tts.close = AsyncMock()
                daemon.live = MagicMock()
                daemon.live.is_busy.return_value = False
                daemon.live.is_connected = False
                daemon.live.shutdown = AsyncMock()
                daemon.codex = MagicMock()
                daemon.codex.is_running = False
                daemon.codex.start = AsyncMock()
                daemon.codex.shutdown = AsyncMock()
                daemon.close = AsyncMock()
                daemon.hydrogen = MagicMock()
                daemon.hydrogen.is_running = False
                daemon.hydrogen.shutdown = AsyncMock()
                daemon.agy = MagicMock()
                daemon.agy.is_running = False
                daemon.agy.shutdown = AsyncMock()

                callbacks: dict = {}
                pcm_block = b"\x00\x20" * 4000  # 0.25s active tone

                class _FakeCap:
                    sample_rate = 16000
                    block_frames = 1280

                    def __init__(self, **_kw):
                        self._ptt_active = threading.Event()
                        self.recording = None
                        self._cb = None

                    def start(self):
                        pass

                    def stop(self):
                        pass

                    def set_hot_mic(self, _v):
                        pass

                    def set_tts_playing(self, _v):
                        pass

                    def get_utterance(self, **_kw):
                        return None

                    def cancel_ptt(self):
                        self._ptt_active.clear()

                    def drain_utterances(self):
                        pass

                    def set_pcm_chunk_callback(self, cb):
                        self._cb = cb

                    def begin_ptt(self, **_kw):
                        self._ptt_active.set()
                        if self._cb:
                            self._cb(pcm_block)

                    def end_ptt(self):
                        self._ptt_active.clear()
                        return self.recording

                def _fake_hk(*_a, **kw):
                    callbacks.update(kw)
                    hk = MagicMock()
                    hk.start = MagicMock()
                    hk.stop = MagicMock()
                    return hk

                fake_user32 = MagicMock()
                fake_user32.GetForegroundWindow.return_value = 2222  # Changed from 1111!
                fake_user32.SendInput = MagicMock()

                async def _runner() -> None:
                    with (
                        patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                        patch.object(gideon_win, "GideonWindows", return_value=daemon),
                        patch.object(gideon_win, "WinAudioCapture", side_effect=_FakeCap),
                        patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                        patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hk),
                        patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                        patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                        patch.object(gideon_win, "_start_tray", return_value=None),
                        patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                        patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                        patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                        patch.object(gideon_win.music_win, "load_library", return_value=[]),
                        patch.object(win_tools, "get_foreground_hwnd", return_value=1111),
                        patch.object(win_tools, "copy_to_clipboard", return_value={"ok": True, "action": "copied"}) as m_clip,
                        patch.object(win_tools, "_win32", return_value=(fake_user32, MagicMock())),
                    ):
                        task = asyncio.create_task(gideon_win.run_daemon(cli_mode=False))
                        await asyncio.sleep(0.08)
                        callbacks["on_dictation_press"]("rec-focus-1")
                        await asyncio.sleep(0.05)
                        callbacks["on_dictation_release"](0.6, "rec-focus-1", cancel=False)
                        await asyncio.sleep(0.25)
                        stop_file.write_text("stop", encoding="utf-8")
                        await asyncio.wait_for(task, timeout=5.0)
                        if daemon and getattr(gideon_win, "WinAudioCapture", None):
                            pass

                    m_clip.assert_called_once_with("Quotation for AF Enterprises ")
                    fake_user32.SendInput.assert_not_called()

                asyncio.run(_runner())
                turns = [json.loads(ln) for ln in (root / "logs" / "turns.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(turns), 1)
                self.assertEqual(turns[0]["outcome"], "partial")
                self.assertEqual(turns[0]["execution_status"], "copied_focus_changed")
                self.assertEqual(daemon.bus.detail, "Copied")
            finally:
                gideon_win.LOG_DIR = orig_log
                gideon_win.RUNTIME_ROOT = orig_rt


class TestPdfWalkthroughEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        lf.reset_session_context()
        pp.reset_state()

    def tearDown(self) -> None:
        lf.reset_session_context()
        pp.reset_state()

    @staticmethod
    def _mock_recency_map(ts_by_name: dict[str, float]):
        orig = lf._file_record_dict

        def fake_record(path: Path, *, in_downloads: bool = False):
            rec = orig(path, in_downloads=in_downloads)
            if path.name in ts_by_name:
                ts = float(ts_by_name[path.name])
                rec["modified_ts"] = ts
                rec["created_ts"] = ts
                rec["recency_ts"] = ts
            return rec

        return patch.object(lf, "_file_record_dict", side_effect=fake_record)

    def _setup_walkthrough_dir(self, root: Path) -> tuple[Path, Path, dict[str, Path], dict[str, float]]:
        home = root / "home"
        dl = home / "Downloads"
        dl.mkdir(parents=True)
        today = datetime.now().date()
        yday = today - timedelta(days=1)
        two_days_ago = today - timedelta(days=2)

        y_base = datetime(yday.year, yday.month, yday.day, 18, 0, 0).timestamp()
        t_ts = datetime(today.year, today.month, today.day, 9, 0, 0).timestamp()
        old_ts = datetime(two_days_ago.year, two_days_ago.month, two_days_ago.day, 23, 59, 59).timestamp()

        f1 = _write_nonempty(dl / "Electrostatics Assignment.pdf", b"%PDF-1" * 400)
        f2 = _write_nonempty(dl / "Gauss Law Solutions.pdf", b"%PDF-2" * 200)
        f3 = _write_nonempty(dl / "December Invoice.pdf", b"%PDF-3" * 80)
        f4 = _write_nonempty(dl / "Research Paper.pdf", b"%PDF-4" * 600)
        f_today = _write_nonempty(dl / "Today Notes.pdf", b"%PDF-today")
        f_old = _write_nonempty(dl / "Old Archive.pdf", b"%PDF-old")
        f_png = _write_nonempty(dl / "Yesterday Diagram.png", b"\x89PNG-yday")

        files = {
            "f1": f1,
            "f2": f2,
            "f3": f3,
            "f4": f4,
            "today": f_today,
            "old": f_old,
            "png": f_png,
        }
        ts_map = {
            f1.name: y_base,
            f2.name: y_base - 60,
            f3.name: y_base - 120,
            f4.name: y_base - 180,
            f_today.name: t_ts,
            f_old.name: old_ts,
            f_png.name: y_base - 30,
        }
        return home, dl, files, ts_map

    def test_live_tool_schemas_and_multi_ordinal_parsers(self) -> None:
        decls = {d["name"]: d for d in le.build_live_tool_declarations()}
        self.assertIn("search_files", decls)
        sf_props = decls["search_files"]["parameters"]["properties"]
        self.assertIn("date_filter", sf_props)
        self.assertIn("full_day", sf_props)
        self.assertIn("extension", sf_props)

        self.assertIn("send_file_to_phone", decls)
        sp_params = decls["send_file_to_phone"]["parameters"]
        self.assertIn("queries", sp_params["properties"])
        self.assertEqual(sp_params["required"], ["query"])

        self.assertIn("read_local_document", decls)
        self.assertIn("query", decls["read_local_document"]["parameters"]["properties"])

        self.assertEqual(
            gideon_win._parse_send_file_to_phone("Send the first two to my phone"),
            {"query": "the first two", "kind": "auto"},
        )
        self.assertEqual(
            gideon_win._parse_send_file_to_phone("send rows 1 and 2 to my phone"),
            {"query": "rows 1 and 2", "kind": "auto"},
        )
        self.assertEqual(
            gideon_win._parse_send_file_to_phone("send the first and second to my phone"),
            {"query": "the first and second", "kind": "auto"},
        )

        # Ensure system instruction includes single-source written answers & honest reading guidance
        sys_inst = le.build_live_system_instruction()
        self.assertIn("read_local_document", sys_inst)
        self.assertIn("speech_summary", sys_inst)
        self.assertIn("answer_displayed", sys_inst)

    def test_pdf_walkthrough_via_direct_tools_and_simulated_nectarlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, dl, files, ts_map = self._setup_walkthrough_dir(root)
            ans_path = root / "answer_view.json"

            daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
            daemon.voice_mode = "classic"
            daemon.decision.classify = MagicMock(side_effect=AssertionError("must not call Decision1"))

            send_calls: list[str] = []

            def fake_nectarlink_do(op: str, params=None):
                if op == "devices.list":
                    return {"ok": True, "result": {"devices": [{"id": "phone-1", "name": "Galaxy S23", "kind": "phone", "online": True}]}}
                if op == "files.send":
                    p_str = str((params or {}).get("paths", [""])[0])
                    name = Path(p_str).name
                    send_calls.append(name)
                    if name == "Electrostatics Assignment.pdf":
                        return {"ok": True, "result": {"transfer_id": "nl-tx-1"}}
                    if name == "Gauss Law Solutions.pdf":
                        return {"ok": False, "error_code": "CONFIRM_DENIED", "error": "User denied transfer on phone"}
                    return {"ok": False, "error": f"Unexpected file: {name}"}
                if op == "transfers.list":
                    return {
                        "ok": True,
                        "result": {
                            "transfers": [
                                {"id": "nl-tx-1", "state": "completed", "bytes_done": 100, "bytes_total": 100}
                            ]
                        },
                    }
                return {"ok": False, "error": f"Unhandled op: {op}"}

            orig_send_files = pt._DEFAULT_MANAGER.send_files_to_phone

            def sync_send_files(*args, **kwargs):
                kwargs["background"] = False
                return orig_send_files(*args, **kwargs)

            with (
                patch.dict(os.environ, {"GIDEON_ANSWER_VIEW_ENABLED": "1"}, clear=False),
                patch.object(answer_view_win, "ANSWER_VIEW_STATE_PATH", ans_path),
                patch.object(Path, "home", return_value=home),
                patch.object(lf, "get_known_folder", return_value=dl),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
                patch.object(win_tools, "nectarlink_do", side_effect=fake_nectarlink_do),
                patch.object(pt, "send_files_to_phone", side_effect=sync_send_files),
                patch("local_files_win.os.startfile", create=True) as m_start,
                patch("subprocess.Popen") as m_popen_any,
                self._mock_recency_map(ts_map),
            ):
                # 1. "What PDFs did I download yesterday?"
                sf = asyncio.run(
                    daemon._execute_live_tool("search_files", {"query": "What PDFs did I download yesterday?"})
                )
                self.assertTrue(sf["ok"], msg=sf)
                self.assertEqual(sf["count"], 4)
                self.assertTrue(sf["answer_written"])
                self.assertFalse(sf["answer_displayed"])
                self.assertTrue(ans_path.is_file())
                self.assertTrue(daemon.bus.answer_active)
                self.assertEqual(daemon.bus.answer_domain, "pc_files")
                self.assertGreater(daemon.bus.answer_revision, 0)
                # Headless guard prevented spawning any UI subprocess even with GIDEON_ANSWER_VIEW_ENABLED=1
                m_popen_any.assert_not_called()

                expected_names = [
                    "Electrostatics Assignment.pdf",
                    "Gauss Law Solutions.pdf",
                    "December Invoice.pdf",
                    "Research Paper.pdf",
                ]
                self.assertEqual([it["name"] for it in sf["items"]], expected_names)
                self.assertIn("four PDFs yesterday", sf["speech_summary"])
                self.assertIn("ctime", sf["timestamp_caveat"].lower())

                persisted = answer_view_win.read_answer_state(path=ans_path)
                self.assertIsNotNone(persisted)
                self.assertEqual([it.name for it in persisted.items], expected_names)
                self.assertEqual(persisted.speech_summary, sf["speech_summary"])
                self.assertEqual(persisted.list_id, sf["list_id"])
                self.assertEqual(persisted.domain, "pc_files")
                self.assertGreater(persisted.revision, 0)

                # 2. Brand-new 5th PDF lands right after step 1 -> "Open the second one" stays pinned!
                f5 = _write_nonempty(dl / "Brand New Download 5.pdf", b"%PDF-5" * 100)
                ts_map[f5.name] = datetime.now().timestamp() + 10.0

                op2 = asyncio.run(daemon._execute_live_tool("open_local_file", {"query": "the second one"}))
                self.assertTrue(op2["ok"], msg=op2)
                self.assertEqual(Path(op2["path"]), files["f2"].resolve())
                m_start.assert_called_once_with(str(files["f2"].resolve()))
                m_start.reset_mock()

                # 3. "Send the first two to my phone" -> ONLY rows 1 & 2, partial success, NO retry on denial
                tx = asyncio.run(
                    daemon._execute_live_tool("send_file_to_phone", {"query": "the first two"})
                )
                self.assertFalse(tx["ok"])
                self.assertEqual(tx["status"], "partial")
                self.assertTrue(tx.get("approval_denied"))
                self.assertEqual(tx["sent_count"], 1)
                self.assertEqual(tx["failed_count"], 1)
                self.assertEqual(send_calls, ["Electrostatics Assignment.pdf", "Gauss Law Solutions.pdf"])
                self.assertIn("Electrostatics Assignment.pdf", tx["spoken"])
                self.assertIn("Gauss Law Solutions.pdf", tx["spoken"])
                self.assertIn("denied", tx["spoken"].lower())

                # 4a. "What does the fourth one talk about?" -> honest unreadable_pdf when no extractor
                with patch.object(lf, "_extract_pdf_text_optional", return_value=(None, "", 0, 0)):
                    rd_un = asyncio.run(
                        daemon._execute_live_tool("read_local_document", {"query": "the fourth one"})
                    )
                self.assertFalse(rd_un["ok"])
                self.assertEqual(rd_un["status"], "unreadable_pdf")
                self.assertEqual(rd_un["filename"], "Research Paper.pdf")
                self.assertIn("won't guess", rd_un["speech_summary"].lower())

                # 4b. When PDF text IS extracted, summarizes actual text
                with patch.object(
                    lf,
                    "_extract_pdf_text_optional",
                    return_value=("This paper benchmarks sparse attention kernels for edge inference.", "pypdf", 1, 8),
                ):
                    rd_ok = asyncio.run(
                        daemon._execute_live_tool("read_local_document", {"query": "the fourth one"})
                    )
                self.assertTrue(rd_ok["ok"], msg=rd_ok)
                self.assertIn("sparse attention kernels", rd_ok["speech_summary"])
                self.assertTrue(daemon.bus.answer_active)
                self.assertEqual(daemon.bus.answer_domain, "pc_files")
                rd_persisted = answer_view_win.read_answer_state(path=ans_path)
                self.assertIsNotNone(rd_persisted)
                self.assertEqual(rd_persisted.domain, "pc_files")
                self.assertGreater(rd_persisted.revision, persisted.revision)
                m_popen_any.assert_not_called()

                # 5. Mutate row 2 size/mtime on disk -> refuses to silently open replaced file!
                files["f2"].write_bytes(b"%PDF-REPLACED-CONTENT-" * 200)
                op2_mod = asyncio.run(daemon._execute_live_tool("open_local_file", {"query": "the second one"}))
                self.assertFalse(op2_mod["ok"])
                self.assertEqual(op2_mod["status"], "modified_since_selected")
                self.assertTrue(op2_mod.get("needs_confirmation"))
                m_start.assert_not_called()

    def test_pdf_walkthrough_via_spoken_handle_utterance_and_decision1_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, dl, files, ts_map = self._setup_walkthrough_dir(root)
            ans_path = root / "answer_view.json"

            daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
            daemon.voice_mode = "classic"
            spoken: list[str] = []
            daemon._say = lambda msg: spoken.append(msg)

            send_calls: list[str] = []

            def fake_nectarlink_do(op: str, params=None):
                if op == "devices.list":
                    return {"ok": True, "result": {"devices": [{"id": "phone-1", "name": "Galaxy S23", "kind": "phone", "online": True}]}}
                if op == "files.send":
                    name = Path(str((params or {}).get("paths", [""])[0])).name
                    send_calls.append(name)
                    if name == "Electrostatics Assignment.pdf":
                        return {"ok": True, "result": {"transfer_id": "nl-sp-1"}}
                    return {"ok": False, "error_code": "CONFIRM_DENIED", "error": "Denied on phone"}
                if op == "transfers.list":
                    return {
                        "ok": True,
                        "result": {"transfers": [{"id": "nl-sp-1", "state": "completed", "bytes_done": 50, "bytes_total": 50}]},
                    }
                return {"ok": False, "error": op}

            orig_send_files = pt._DEFAULT_MANAGER.send_files_to_phone

            def sync_send_files(*args, **kwargs):
                kwargs["background"] = False
                return orig_send_files(*args, **kwargs)

            with (
                patch.object(answer_view_win, "ANSWER_VIEW_STATE_PATH", ans_path),
                patch.object(Path, "home", return_value=home),
                patch.object(lf, "get_known_folder", return_value=dl),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
                patch.object(win_tools, "nectarlink_do", side_effect=fake_nectarlink_do),
                patch.object(pt, "send_files_to_phone", side_effect=sync_send_files),
                patch("local_files_win.os.startfile", create=True) as m_start,
                self._mock_recency_map(ts_map),
            ):
                # 1. Spoken query via handle_utterance
                r1 = asyncio.run(daemon.handle_utterance("What PDFs did I download yesterday?"))
                self.assertEqual(r1["intent"], "search_files")
                self.assertEqual(r1["result"]["count"], 4)
                self.assertIn("four PDFs yesterday", r1["reply"])
                self.assertEqual(len(answer_view_win.read_answer_state(path=ans_path).items), 4)

                # 1b. Decision1 fallback search_files uses speech_summary verbatim (does NOT truncate to 3)
                daemon.decision.classify = MagicMock(return_value=("screen_context", 0.91, {}))
                r1b = asyncio.run(daemon.handle_utterance("show downloads pdfs from yesterday"))
                self.assertEqual(r1b["handled_by"], "decision1")
                self.assertEqual(r1b["intent"], "search_files")
                self.assertIn("four PDFs yesterday", r1b["reply"])

                # 2. Brand-new 5th PDF arrives -> spoken "Open the second one" opens Gauss Law Solutions.pdf
                f5 = _write_nonempty(dl / "Arrival After List.pdf", b"%PDF-new-5")
                ts_map[f5.name] = datetime.now().timestamp() + 15.0
                r2 = asyncio.run(daemon.handle_utterance("Open the second one"))
                self.assertEqual(r2["intent"], "open_local_file")
                self.assertTrue(r2["result"]["ok"], msg=r2)
                self.assertEqual(Path(r2["result"]["path"]), files["f2"].resolve())
                m_start.assert_called_once_with(str(files["f2"].resolve()))
                m_start.reset_mock()

                # 3. Spoken "Send the first two to my phone" -> partial transfer, zero retry on denial
                r3 = asyncio.run(daemon.handle_utterance("Send the first two to my phone"))
                self.assertEqual(r3["intent"], "phone_transfer")
                self.assertEqual(r3["result"]["status"], "partial")
                self.assertEqual(send_calls, ["Electrostatics Assignment.pdf", "Gauss Law Solutions.pdf"])
                self.assertIn("Electrostatics Assignment.pdf", r3["reply"])
                self.assertIn("Gauss Law Solutions.pdf", r3["reply"])
                self.assertIn("denied", r3["reply"].lower())

                # 4. Spoken "What does the fourth one talk about?" -> honest unreadable_pdf
                with patch.object(lf, "_extract_pdf_text_optional", return_value=(None, "", 0, 0)):
                    r4 = asyncio.run(daemon.handle_utterance("What does the fourth one talk about?"))
                self.assertEqual(r4["intent"], "read_local_document")
                self.assertEqual(r4["result"]["status"], "unreadable_pdf")
                self.assertIn("Research Paper.pdf", r4["reply"])
                self.assertIn("won't guess", r4["reply"].lower())

                # 5. Mutate row 2 on disk -> spoken "Open the second one" refuses & asks confirmation
                files["f2"].write_bytes(b"%PDF-MUTATED-ROW2" * 50)
                r5 = asyncio.run(daemon.handle_utterance("Open the second one"))
                self.assertEqual(r5["intent"], "open_local_file")
                self.assertFalse(r5["result"]["ok"])
                self.assertEqual(r5["result"]["status"], "modified_since_selected")
                self.assertIn("modified or replaced", r5["reply"].lower())
                m_start.assert_not_called()

                # 6. Expired displayed list -> refuses to silently pick a new file
                ctx_obj = lf.get_session_context()
                ctx_obj.displayed_expires_at = time.time() - 10.0
                r6 = asyncio.run(daemon.handle_utterance("Open the second one"))
                self.assertFalse(r6["result"]["ok"])
                self.assertEqual(r6["result"]["status"], "list_expired")
                self.assertIn("expired", r6["reply"].lower())
                m_start.assert_not_called()

    def test_ordinary_answer_followup_updates_hud_without_circle_hijack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "answer_view.json"
            daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
            daemon.handle_utterance = AsyncMock(  # type: ignore[method-assign]
                return_value={
                    "reply": "Because Gauss's law equates net flux to enclosed charge over epsilon-nought.",
                    "intent": "question",
                    "engine": "codex",
                }
            )
            loop = asyncio.new_event_loop()
            th = threading.Thread(target=loop.run_forever, daemon=True)
            th.start()
            orig_write = answer_view_win.write_answer_state
            try:
                pipe = gideon_win.WinCmdPipeServer(daemon, loop, threading.Event())
                with patch.object(
                    answer_view_win,
                    "write_answer_state",
                    side_effect=lambda doc, *, path=None: orig_write(doc, path=state_path),
                ):
                    resp = pipe._process_request(
                        json.dumps({
                            "cmd": "answer_followup",
                            "question": "Why does flux cancel outside?",
                            "answer_id": "ans_prev_1",
                            "revision": 1,
                        })
                    )
                self.assertTrue(resp["ok"])
                self.assertEqual(resp["route"], "utterance")
                self.assertEqual(resp["domain"], "reasoning")
                self.assertTrue(resp["answer_written"])
                updated = answer_view_win.read_answer_state(path=state_path)
                self.assertIsNotNone(updated)
                assert updated is not None
                self.assertIn("Gauss's law", updated.short_answer)
                self.assertEqual(updated.revision, 2)
            finally:
                loop.call_soon_threadsafe(loop.stop)
                th.join(timeout=2.0)
                loop.close()


if __name__ == "__main__":
    unittest.main()
