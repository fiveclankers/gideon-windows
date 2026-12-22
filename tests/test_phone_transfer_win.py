"""Unit tests for phone_transfer_win and send_file_to_phone GIDEON Windows wiring."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import gideon_win
import live_engine_win as le
import phone_transfer_win as pt
import win_tools


def _write_nonempty(path: Path, data: bytes = b"hello world") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class TestFileResolution(unittest.TestCase):
    def test_latest_download_skips_partial_empty_and_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl = Path(tmp) / "Downloads"
            dl.mkdir()
            now = time.time()

            old_pdf = _write_nonempty(dl / "older_report.pdf", b"%PDF-1.4 old")
            os.utime(old_pdf, (now - 120, now - 120))

            good_pdf = _write_nonempty(dl / "invoice_latest.pdf", b"%PDF-1.4 new")
            os.utime(good_pdf, (now - 60, now - 60))

            cr = _write_nonempty(dl / "downloading_now.pdf.crdownload", b"partial")
            os.utime(cr, (now - 10, now - 10))
            part = _write_nonempty(dl / "also_partial.part", b"partial")
            os.utime(part, (now - 9, now - 9))
            empty = _write_nonempty(dl / "empty.pdf", b"")
            os.utime(empty, (now - 5, now - 5))
            folder = dl / "some_folder.pdf"
            folder.mkdir()
            os.utime(folder, (now - 2, now - 2))
            newer_zip = _write_nonempty(dl / "archive.zip", b"PK\x03\x04data")
            os.utime(newer_zip, (now - 1, now - 1))

            res_pdf = pt.resolve_file_for_phone("pdf I just downloaded", downloads_dir=dl)
            self.assertTrue(res_pdf["ok"])
            self.assertEqual(Path(res_pdf["path"]), good_pdf)
            self.assertEqual(res_pdf["filename"], "invoice_latest.pdf")

            res_any = pt.resolve_file_for_phone("latest download", downloads_dir=dl)
            self.assertTrue(res_any["ok"])
            self.assertEqual(Path(res_any["path"]), newer_zip)

            # kind="download" with a supplier/business query MUST NOT drop the query and pick newer_zip/good_pdf
            res_srj = pt.resolve_file_for_phone("latest SRJ quotation", kind="download", downloads_dir=dl)
            self.assertFalse(res_srj["ok"])
            self.assertEqual(res_srj["status"], "not_found")

    def test_latest_screenshot_picks_newest_across_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pic_shots = tmp_path / "Pictures" / "Screenshots"
            cap_dir = tmp_path / "captures"
            now = time.time()

            s1 = _write_nonempty(pic_shots / "Screenshot 2026-12-16 010000.png", b"\x89PNGold")
            os.utime(s1, (now - 100, now - 100))
            s2 = _write_nonempty(cap_dir / "latest_capture.png", b"\x89PNGnew")
            os.utime(s2, (now - 10, now - 10))

            with patch.object(win_tools, "CAPTURES_DIR", cap_dir):
                res = pt.resolve_file_for_phone(
                    "latest screenshot",
                    screenshot_dirs=[pic_shots, cap_dir],
                )
            self.assertTrue(res["ok"])
            self.assertEqual(Path(res["path"]), s2)
            self.assertTrue(res["volatile_capture"])

    def test_new_screenshot_calls_take_screenshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cap_dir = Path(tmp) / "captures"
            fresh = _write_nonempty(cap_dir / "screen_20261216_090000.png", b"\x89PNGfresh")

            with (
                patch.object(win_tools, "CAPTURES_DIR", cap_dir),
                patch.object(win_tools, "take_screenshot", return_value={"ok": True, "path": str(fresh)}) as m_shot,
            ):
                res = pt.resolve_file_for_phone("take a screenshot")
            m_shot.assert_called_once_with()
            self.assertTrue(res["ok"])
            self.assertEqual(Path(res["path"]), fresh)
            self.assertEqual(res["resolution"], "new_screenshot")
            self.assertTrue(res["volatile_capture"])

    def test_allow_fresh_capture_false_refuses_new_but_finds_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pic_shots = Path(tmp) / "Pictures" / "Screenshots"
            existing = _write_nonempty(pic_shots / "Screenshot 2026-12-16 010000.png", b"\x89PNGsaved")

            with patch.object(win_tools, "take_screenshot") as m_shot:
                refused = pt.resolve_file_for_phone(
                    "take a screenshot",
                    allow_fresh_capture=False,
                    screenshot_dirs=[pic_shots],
                )
                m_shot.assert_not_called()
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["status"], "fresh_capture_disabled")

            with patch.object(win_tools, "take_screenshot") as m_shot:
                found = pt.resolve_file_for_phone(
                    "latest screenshot",
                    allow_fresh_capture=False,
                    screenshot_dirs=[pic_shots],
                )
                m_shot.assert_not_called()
            self.assertTrue(found["ok"])
            self.assertEqual(Path(found["path"]), existing)
            self.assertEqual(found["resolution"], "latest_screenshot")

    def test_ambiguous_search_returns_candidates_without_guessing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dl = tmp_path / "Downloads"
            empty_home = tmp_path / "home"
            empty_home.mkdir()

            f1 = _write_nonempty(dl / "AF-Accounts-Revised.pdf", b"%PDF-1")
            f2 = _write_nonempty(dl / "AF-Accounts-15-Dec.pdf", b"%PDF-2")

            with (
                patch.object(Path, "home", return_value=empty_home),
                patch.object(
                    win_tools,
                    "everything_search",
                    return_value={"ok": True, "results": [{"path": str(f1)}, {"path": str(f2)}]},
                ),
            ):
                res = pt.resolve_file_for_phone("AF-Accounts", downloads_dir=dl, screenshot_dirs=[])
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "ambiguous")
            self.assertEqual(
                {c["filename"] for c in res["candidates"]},
                {"AF-Accounts-Revised.pdf", "AF-Accounts-15-Dec.pdf"},
            )

            with (
                patch.object(Path, "home", return_value=empty_home),
                patch.object(
                    win_tools,
                    "everything_search",
                    return_value={"ok": True, "results": [{"path": str(f1)}, {"path": str(f2)}]},
                ),
            ):
                exact = pt.resolve_file_for_phone("AF-Accounts-Revised.pdf", downloads_dir=dl, screenshot_dirs=[])
            self.assertTrue(exact["ok"])
            self.assertEqual(exact["filename"], "AF-Accounts-Revised.pdf")


class TestCaptureProtectionAndStaging(unittest.TestCase):
    def test_take_screenshot_skips_protected_capture_during_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cap_dir = Path(tmp) / "captures"
            now = time.time()

            pinned = _write_nonempty(cap_dir / "screen_20261216_000001.png", b"\x89PNGpinned")
            os.utime(pinned, (now - 500, now - 500))
            older_unpinned = _write_nonempty(cap_dir / "screen_20261216_000002.png", b"\x89PNGold")
            os.utime(older_unpinned, (now - 400, now - 400))
            newest = _write_nonempty(cap_dir / "screen_20261216_000003.png", b"\x89PNGnew")
            os.utime(newest, (now - 10, now - 10))

            pt.protect_capture_path(pinned)
            try:
                with (
                    patch.object(win_tools, "CAPTURES_DIR", cap_dir),
                    patch.dict(sys.modules, {"mss": None}),
                ):
                    win_tools.take_screenshot(keep_last=2)
                self.assertTrue(pinned.exists(), "Protected capture must not be deleted during rotation")
                self.assertTrue(newest.exists())
                self.assertFalse(older_unpinned.exists(), "Older unprotected capture should still rotate out")
            finally:
                pt.unprotect_capture_path(pinned)

    def test_volatile_capture_staged_and_cleaned_after_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cap_dir = tmp_path / "captures"
            staging_dir = tmp_path / "staging"
            shot = _write_nonempty(cap_dir / "latest_capture.png", b"\x89PNGpayload")
            sent_paths: list[str] = []

            def fake_nectar(action: str, params=None):
                if action == "devices.list":
                    return {
                        "ok": True,
                        "result": {"devices": [{"id": "dev1", "name": "Gunny's S23 FE", "kind": "phone", "online": True}]},
                    }
                if action == "files.send":
                    sent_paths.extend(params["paths"])
                    self.assertTrue(Path(params["paths"][0]).exists())
                    shot.unlink(missing_ok=True)
                    return {"ok": True, "result": {"files": 1, "transfer_id": "tr_stage_1"}}
                if action == "transfers.list":
                    return {
                        "ok": True,
                        "result": {"transfers": [{"id": "tr_stage_1", "state": "done", "bytes_done": 11, "bytes_total": 11}]},
                    }
                raise AssertionError(f"Unexpected action: {action}")

            mgr = pt.PhoneTransferManager(staging_dir=staging_dir, poll_timeout_s=5.0)
            with (
                patch.object(win_tools, "CAPTURES_DIR", cap_dir),
                patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar),
            ):
                res = mgr.send_file(str(shot), background=False)

            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "sent")
            self.assertEqual(len(sent_paths), 1)
            staged = Path(sent_paths[0])
            self.assertEqual(staged.parent, staging_dir)
            self.assertFalse(staged.exists(), "Staging file must be removed once transfer reaches terminal state")


class TestJobLifecycleAndDenials(unittest.TestCase):
    def test_async_job_lifecycle_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            f = _write_nonempty(tmp_path / "contract.pdf", b"%PDF-contract-bytes")
            calls: list[tuple[str, object]] = []
            poll_calls = 0

            def fake_nectar(action: str, params=None):
                nonlocal poll_calls
                calls.append((action, params))
                if action == "devices.list":
                    return {
                        "ok": True,
                        "result": {"devices": [{"id": "phone1", "name": "Gunny's S23 FE", "kind": "phone", "online": True}]},
                    }
                if action == "files.send":
                    return {"ok": True, "result": {"files": 1, "transfer_id": "tr_123"}}
                if action == "transfers.list":
                    poll_calls += 1
                    if poll_calls == 1:
                        return {
                            "ok": True,
                            "result": {"transfers": [{"id": "tr_123", "state": "sending", "bytes_done": 5, "bytes_total": 19}]},
                        }
                    return {
                        "ok": True,
                        "result": {"transfers": [{"id": "tr_123", "state": "done", "bytes_done": 19, "bytes_total": 19}]},
                    }
                raise AssertionError(f"Unexpected action: {action}")

            mgr = pt.PhoneTransferManager(staging_dir=tmp_path / "staging", poll_timeout_s=5.0, dedupe_cooldown_s=30.0)
            with patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar):
                start_res = mgr.send_file(str(f), background=True)
                self.assertTrue(start_res["ok"])
                self.assertEqual(start_res["status"], "sending")
                self.assertTrue(start_res["job_id"].startswith("tx_"))
                self.assertEqual(start_res["transfer_id"], "tr_123")
                self.assertEqual(start_res["device_name"], "Gunny's S23 FE")

                dup_res = mgr.send_file(str(f), background=True)
                self.assertTrue(dup_res["ok"])
                self.assertTrue(dup_res["deduplicated"])
                self.assertEqual(dup_res["job_id"], start_res["job_id"])

                deadline = time.monotonic() + 4.0
                final_job = None
                while time.monotonic() < deadline:
                    final_job = mgr.get_job(start_res["job_id"])
                    if final_job and final_job["status"] != "sending":
                        break
                    time.sleep(0.05)

            self.assertIsNotNone(final_job)
            self.assertEqual(final_job["status"], "sent")
            self.assertEqual(final_job["bytes_done"], 19)
            send_calls = [c for c in calls if c[0] == "files.send"]
            self.assertEqual(len(send_calls), 1)
            self.assertEqual(send_calls[0][1], {"device": "phone1", "paths": [str(f.resolve())]})

    def test_denial_never_retries_and_preserves_error_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            f = _write_nonempty(tmp_path / "notes.txt", b"hello")
            calls: list[str] = []

            def fake_nectar(action: str, params=None):
                calls.append(action)
                if action == "devices.list":
                    return {
                        "ok": True,
                        "result": {"devices": [{"id": "phone1", "name": "Gunny's S23 FE", "kind": "phone", "online": True}]},
                    }
                if action == "files.send":
                    return {"ok": False, "error": "User denied file send", "error_code": "CONFIRM_DENIED"}
                raise AssertionError(f"Unexpected action: {action}")

            mgr = pt.PhoneTransferManager(staging_dir=tmp_path / "staging")
            with patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar):
                res = mgr.send_file(str(f), background=False)

            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["error_code"], "CONFIRM_DENIED")
            self.assertEqual(calls, ["devices.list", "files.send"])

    def test_incomplete_transfer_never_marked_sent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            f = _write_nonempty(tmp_path / "doc.pdf", b"%PDF-data-12345")

            def fake_nectar(action: str, params=None):
                if action == "devices.list":
                    return {
                        "ok": True,
                        "result": {"devices": [{"id": "phone1", "name": "Gunny's S23 FE", "kind": "phone", "online": True}]},
                    }
                if action == "files.send":
                    return {"ok": True, "result": {"files": 1, "transfer_id": "tr_inc"}}
                if action == "transfers.list":
                    return {
                        "ok": True,
                        "result": {"transfers": [{"id": "tr_inc", "state": "done", "bytes_done": 5, "bytes_total": 15}]},
                    }
                raise AssertionError(f"Unexpected action: {action}")

            mgr = pt.PhoneTransferManager(staging_dir=tmp_path / "staging", poll_timeout_s=5.0)
            with patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar):
                res = mgr.send_file(str(f), background=False)

            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "failed")
            self.assertIn("incomplete", res["error"].lower())


class TestDaemonAndLiveWiring(unittest.TestCase):
    def test_live_declaration_and_prompt_include_send_file_to_phone(self) -> None:
        decls = {d["name"]: d for d in le.build_live_tool_declarations()}
        self.assertIn("send_file_to_phone", decls)
        self.assertEqual(le.TOOL_STATUS_LABELS["send_file_to_phone"], "Sending to phone...")
        self.assertEqual(decls["send_file_to_phone"]["parameters"]["required"], ["query"])
        self.assertIn("send_file_to_phone", le.build_live_system_instruction())

    def test_parse_send_file_to_phone_filters_non_file_messages(self) -> None:
        self.assertEqual(
            gideon_win._parse_send_file_to_phone("send my latest screenshot to my phone"),
            {"query": "my latest screenshot", "kind": "auto"},
        )
        self.assertEqual(
            gideon_win._parse_send_file_to_phone("take a screenshot and send it to my phone"),
            {"query": "new screenshot", "kind": "new_screenshot"},
        )
        self.assertEqual(
            gideon_win._parse_send_file_to_phone("send the pdf I just downloaded to my phone"),
            {"query": "the pdf I just downloaded", "kind": "auto"},
        )
        self.assertIsNone(gideon_win._parse_send_file_to_phone("send a text message to my phone"))
        self.assertIsNone(gideon_win._parse_send_file_to_phone("send an email to my phone"))
        self.assertIsNone(gideon_win._parse_send_file_to_phone("ring my phone"))

    def test_daemon_live_tool_and_fast_lanes_bypass_codex(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        fake_res = {
            "ok": True,
            "status": "sending",
            "job_id": "tx_abc123",
            "transfer_id": "tr_9",
            "filename": "invoice.pdf",
            "path": r"C:\Users\cat\Downloads\invoice.pdf",
            "size_bytes": 1024,
            "device_name": "Gunny's S23 FE",
        }

        with patch.object(pt, "send_file_to_phone", return_value=fake_res) as m_send:
            live_res = asyncio.run(
                daemon._execute_live_tool("send_file_to_phone", {"query": "latest pdf"})
            )
        self.assertTrue(live_res["ok"])
        self.assertEqual(live_res["status"], "sending")
        self.assertEqual(m_send.call_args.kwargs["query"], "latest pdf")

        with (
            patch.object(daemon.decision, "classify", return_value=("desktop_task", 0.95, {"desktop_task": 0.95})),
            patch.object(daemon, "_dispatch_to_codex", new=AsyncMock(side_effect=AssertionError("must not call Codex"))),
            patch.object(pt, "send_file_to_phone", return_value=fake_res),
        ):
            classic_res = asyncio.run(daemon.handle_utterance("send the latest pdf to my phone", source="text"))
        self.assertEqual(classic_res["handled_by"], "decision1")
        self.assertEqual(classic_res["reply"], "Sending invoice.pdf to Gunny's S23 FE.")

        with (
            patch.object(daemon, "run_gideon_handoff", new=AsyncMock(side_effect=AssertionError("must not call handoff"))),
            patch.object(pt, "send_file_to_phone", return_value=fake_res),
        ):
            warm_res = asyncio.run(daemon.handle_warm_gideon_transcript("send my latest screenshot to my phone"))
        self.assertEqual(warm_res["handled_by"], "warm_gideon_reflex")
        self.assertEqual(warm_res["intent"], "phone_transfer")
        self.assertEqual(warm_res["reply"], "Sending invoice.pdf to Gunny's S23 FE.")

    def test_capture_screen_retains_latest_capture_copy_in_captures_dir(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.live._turn_input_parts = ["What's on my screen right now?"]
        with tempfile.TemporaryDirectory() as tmp:
            cap_dir = Path(tmp) / "captures"
            shot = _write_nonempty(cap_dir / "screen_20261216_091500.png", b"\x89PNG\r\n\x1a\nraw")
            with (
                patch.object(win_tools, "CAPTURES_DIR", cap_dir),
                patch.object(win_tools, "take_screenshot", return_value={"ok": True, "path": str(shot)}),
                patch.object(win_tools, "get_active_window_info", return_value={"ok": True, "process": "Code.exe"}),
            ):
                res = asyncio.run(daemon._execute_live_tool("capture_screen", {"question": "what"}))
            self.assertTrue(res["ok"])
            self.assertFalse(shot.exists(), "Raw timestamped temp shot should still be unlinked")
            latest = cap_dir / "latest_capture.png"
            self.assertTrue(latest.exists(), "Bounded latest_capture.png should be retained for phone transfer")
            self.assertEqual(latest.read_bytes(), b"\x89PNG\r\n\x1a\nraw")


class TestMultiFilePhoneTransfer(unittest.TestCase):
    def setUp(self) -> None:
        pt.local_files_win.reset_session_context()

    def test_send_first_two_partial_success_and_no_retry_on_denial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            f1 = _write_nonempty(tmp_path / "Electrostatics Assignment.pdf", b"%PDF-11111")
            f2 = _write_nonempty(tmp_path / "Gauss Law Solutions.pdf", b"%PDF-22222")
            f3 = _write_nonempty(tmp_path / "December Invoice.pdf", b"%PDF-33333")
            f4 = _write_nonempty(tmp_path / "Research Paper.pdf", b"%PDF-44444")

            ctx = pt.local_files_win.get_session_context()
            ctx.record_file_results([f1, f2, f3, f4], source="recent_downloads", ts=1000.0, ttl_s=1800.0)

            send_calls: list[list[str]] = []

            def fake_nectar(action: str, params=None):
                if action == "devices.list":
                    return {
                        "ok": True,
                        "result": {"devices": [{"id": "phone1", "name": "Gunny's S23 FE", "kind": "phone", "online": True}]},
                    }
                if action == "files.send":
                    paths = list(params["paths"])
                    send_calls.append(paths)
                    if Path(paths[0]).name == f1.name:
                        return {"ok": True, "result": {"files": 1, "transfer_id": "tr_row1"}}
                    return {"ok": False, "error": "User denied file send", "error_code": "CONFIRM_DENIED"}
                if action == "transfers.list":
                    return {
                        "ok": True,
                        "result": {"transfers": [{"id": "tr_row1", "state": "done", "bytes_done": 10, "bytes_total": 10}]},
                    }
                raise AssertionError(f"Unexpected action: {action}")

            mgr = pt.PhoneTransferManager(staging_dir=tmp_path / "staging", poll_timeout_s=5.0)
            with patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar):
                res = mgr.send_files_to_phone(
                    "send the first two to my phone",
                    background=False,
                    ctx=ctx,
                    now_ts=1050.0,
                )

            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "partial")
            self.assertEqual(res["sent_count"], 1)
            self.assertEqual(res["failed_count"], 1)
            self.assertEqual(res["total_count"], 2)
            self.assertTrue(res.get("approval_denied"))
            # Exactly rows 1 and 2 sent, zero retries on denial
            self.assertEqual(
                [Path(p[0]).name for p in send_calls],
                ["Electrostatics Assignment.pdf", "Gauss Law Solutions.pdf"],
            )
            self.assertEqual(res["items"][0]["index"], 1)
            self.assertEqual(res["items"][0]["status"], "sent")
            self.assertEqual(res["items"][1]["index"], 2)
            self.assertEqual(res["items"][1]["error_code"], "CONFIRM_DENIED")
            self.assertIn("Electrostatics Assignment.pdf", res["spoken"])
            self.assertIn("Gauss Law Solutions.pdf", res["spoken"])
            self.assertIn("partial", res["spoken"].lower())

    def test_send_files_respects_expired_list_and_modified_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            f1 = _write_nonempty(tmp_path / "row1.pdf", b"%PDF-1")
            f2 = _write_nonempty(tmp_path / "row2.pdf", b"%PDF-2")

            ctx = pt.local_files_win.get_session_context()
            ctx.record_file_results([f1, f2], source="recent_downloads", ts=1000.0, ttl_s=60.0)

            mgr = pt.PhoneTransferManager(staging_dir=tmp_path / "staging")
            with patch.object(win_tools, "nectarlink_do") as m_nectar:
                exp = mgr.send_files_to_phone("the first two", background=False, ctx=ctx, now_ts=1061.0)
                self.assertFalse(exp["ok"])
                self.assertEqual(exp["status"], "list_expired")
                self.assertTrue(exp["needs_refresh"])
                m_nectar.assert_not_called()

                # Modified row 2 reports partial failure (sends unchanged row 1, asks before substituting row 2)
                ctx.record_file_results([f1, f2], source="recent_downloads", ts=2000.0, ttl_s=1800.0)
                f2.write_bytes(b"%PDF-2-CHANGED")

                def fake_nectar(action: str, params=None):
                    if action == "devices.list":
                        return {
                            "ok": True,
                            "result": {"devices": [{"id": "phone1", "name": "Gunny's S23 FE", "kind": "phone", "online": True}]},
                        }
                    if action == "files.send":
                        return {"ok": True, "result": {"files": 1, "transfer_id": "tr_1"}}
                    if action == "transfers.list":
                        return {
                            "ok": True,
                            "result": {"transfers": [{"id": "tr_1", "state": "done", "bytes_done": 6, "bytes_total": 6}]},
                        }
                    raise AssertionError(f"Unexpected action: {action}")

                m_nectar.side_effect = fake_nectar
                mod = mgr.send_files_to_phone("the first two", background=False, ctx=ctx, now_ts=2010.0)
                self.assertFalse(mod["ok"])
                self.assertEqual(mod["status"], "partial")
                self.assertEqual(mod["sent_count"], 1)
                self.assertEqual(mod["failed_count"], 1)
                self.assertEqual(mod["items"][1]["status"], "modified_since_selected")
                self.assertTrue(mod["items"][1]["needs_confirmation"])

    def test_send_files_array_ordinals_validate_strictly_against_pinned_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            f1 = _write_nonempty(tmp_path / "row1.pdf", b"%PDF-1")
            f2 = _write_nonempty(tmp_path / "row2.pdf", b"%PDF-2")
            f3 = _write_nonempty(tmp_path / "row3.pdf", b"%PDF-3")

            ctx = pt.local_files_win.get_session_context()
            ctx.pin_displayed_file_results([f1, f2, f3], source="search_files", query="pdfs", ts=3000.0, ttl_s=1800.0)

            # Mutate row 2 size/mtime on disk after pinning.
            f2.write_bytes(b"%PDF-2-REPLACED-ON-DISK")
            os.utime(f2, (time.time() + 10, time.time() + 10))

            send_paths: list[str] = []

            def fake_nectar(action: str, params=None):
                if action == "devices.list":
                    return {
                        "ok": True,
                        "result": {"devices": [{"id": "phone1", "name": "Gunny's S23 FE", "kind": "phone", "online": True}]},
                    }
                if action == "files.send":
                    send_paths.extend(params["paths"])
                    return {"ok": True, "result": {"files": 1, "transfer_id": "tr_arr_1"}}
                if action == "transfers.list":
                    return {
                        "ok": True,
                        "result": {"transfers": [{"id": "tr_arr_1", "state": "done", "bytes_done": 6, "bytes_total": 6}]},
                    }
                raise AssertionError(f"Unexpected action: {action}")

            mgr = pt.PhoneTransferManager(staging_dir=tmp_path / "staging", poll_timeout_s=5.0)
            with patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar):
                res = mgr.send_files_to_phone(
                    ["the first one", "the second one"],
                    background=False,
                    ctx=ctx,
                    now_ts=3010.0,
                )

            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "partial")
            self.assertEqual(res["sent_count"], 1)
            self.assertEqual(res["failed_count"], 1)
            self.assertEqual([Path(p).name for p in send_paths], ["row1.pdf"])
            self.assertEqual(res["items"][0]["status"], "sent")
            self.assertEqual(res["items"][1]["status"], "modified_since_selected")
            self.assertTrue(res["items"][1]["needs_confirmation"])

            # Expired pinned list rejects array ordinals before initiating any transfer.
            with patch.object(win_tools, "nectarlink_do") as m_nectar:
                exp = mgr.send_files_to_phone(
                    ["first", "second"],
                    background=False,
                    ctx=ctx,
                    now_ts=5000.0,
                )
            self.assertFalse(exp["ok"])
            self.assertEqual(exp["status"], "list_expired")
            self.assertTrue(exp["needs_refresh"])
            m_nectar.assert_not_called()


class TestPhoneTransferSensitivePathGuards(unittest.TestCase):
    def test_refuses_sensitive_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / ".config" / "gideon"
            cfg_dir.mkdir(parents=True)
            gemini_keys = cfg_dir / "gemini_keys.txt"
            gemini_keys.write_text("SECRET", encoding="utf-8")
            gideon_env = cfg_dir / "gideon.env"
            gideon_env.write_text("SECRET=1", encoding="utf-8")
            wa_sess = root / "whatsapp_session"
            wa_sess.mkdir(parents=True)
            creds = wa_sess / "creds.json"
            creds.write_text('{"secret": true}', encoding="utf-8")

            mgr = pt.PhoneTransferManager(staging_dir=root / "staging")
            with patch.object(win_tools, "nectarlink_do") as m_nl:
                for p in (gemini_keys, gideon_env, creds):
                    res_r = pt.resolve_file_for_phone(str(p))
                    self.assertFalse(res_r["ok"], msg=str(p))
                    self.assertEqual(res_r["status"], "access_denied")
                    res_s = mgr.send_file(str(p), background=False)
                    self.assertFalse(res_s["ok"], msg=str(p))
                    self.assertEqual(res_s["status"], "access_denied")
                m_nl.assert_not_called()


if __name__ == "__main__":
    unittest.main()
