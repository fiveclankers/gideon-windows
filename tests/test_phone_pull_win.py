"""Unit tests for phone_pull_win and GIDEON Windows phone retrieval + Recycle Bin wiring."""
from __future__ import annotations

import asyncio
import ctypes
from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import gideon_win
import live_engine_win as le
import phone_pull_win as pp
import win_tools


def _write_nonempty(path: Path, data: bytes = b"payload") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _fake_devices_ok() -> dict:
    return {
        "ok": True,
        "result": {
            "devices": [
                {
                    "id": "dev_s23fe",
                    "kind": "phone",
                    "name": "Gunny's S23 FE",
                    "online": True,
                    "os": "android",
                }
            ]
        },
    }


class TestListPhoneFiles(unittest.TestCase):
    def setUp(self) -> None:
        pp.reset_state()

    def test_lists_download_and_documents_newest_first_with_sizes_and_dates(self) -> None:
        now = datetime(2026, 12, 16, 14, 0, 0).astimezone()
        ts_today = int(now.replace(hour=10, minute=30).timestamp() * 1000)
        ts_yest = int((now - timedelta(days=1)).replace(hour=18, minute=15).timestamp() * 1000)
        ts_old = int((now - timedelta(days=10)).timestamp() * 1000)

        calls: list[tuple[str, dict | None]] = []

        def fake_nectar(action: str, params=None):
            calls.append((action, params))
            if action == "devices.list":
                return _fake_devices_ok()
            if action == "storage.list":
                path = (params or {}).get("path")
                if path == "Download":
                    return {
                        "ok": True,
                        "result": {
                            "path": "Download",
                            "entries": [
                                {"folder": True, "modified": ts_today, "name": "Subdir", "size": 0},
                                {"folder": False, "modified": ts_old, "name": "old_notes.txt", "size": 512},
                                {"folder": False, "modified": ts_today, "name": "invoice_today.pdf", "size": 204800},
                                {"folder": False, "modified": ts_today, "name": "../escape.pdf", "size": 100},
                            ],
                        },
                    }
                if path == "Documents":
                    return {
                        "ok": True,
                        "result": {
                            "path": "Documents",
                            "entries": [
                                {"folder": False, "modified": ts_yest, "name": "contract.docx", "size": 2097152},
                            ],
                        },
                    }
            raise AssertionError(f"Unexpected action: {action} {params}")

        with patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar):
            res = pp.list_phone_files(limit=10, now_dt=now)

        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "files")
        self.assertEqual(res["folders_checked"], ["Download", "Documents"])
        self.assertTrue(res["untrusted_data"])
        names = [it["name"] for it in res["items"]]
        self.assertEqual(names, ["invoice_today.pdf", "contract.docx", "old_notes.txt"])
        self.assertEqual(res["items"][0]["index"], 1)
        self.assertEqual(res["items"][0]["size_display"], "200 KB")
        self.assertTrue(res["items"][0]["modified_display"].startswith("Today "))
        self.assertTrue(res["items"][1]["modified_display"].startswith("Yesterday "))
        self.assertEqual(res["items"][2]["size_display"], "512 B")
        self.assertEqual(len(pp.get_last_listed_items()), 3)

    def test_today_filter_returns_recent_fallback_when_empty(self) -> None:
        now = datetime(2026, 12, 16, 14, 0, 0).astimezone()
        ts_old = int((now - timedelta(days=3)).timestamp() * 1000)

        def fake_nectar(action: str, params=None):
            if action == "devices.list":
                return _fake_devices_ok()
            if action == "storage.list":
                if (params or {}).get("path") == "Download":
                    return {
                        "ok": True,
                        "result": {"entries": [{"folder": False, "modified": ts_old, "name": "earlier.pdf", "size": 4096}]},
                    }
                return {"ok": True, "result": {"entries": []}}
            raise AssertionError(action)

        with patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar):
            res = pp.list_phone_files(query="what did i download today", now_dt=now)

        self.assertTrue(res["ok"])
        self.assertEqual(res["date_filter"], "today")
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["items"], [])
        self.assertEqual(len(res["recent_fallback"]), 1)
        self.assertEqual(res["recent_fallback"][0]["name"], "earlier.pdf")

    def test_photos_list_and_denial_stops_without_retry(self) -> None:
        now = datetime(2026, 12, 16, 14, 0, 0).astimezone()
        ts_now = int(now.timestamp() * 1000)

        def fake_photos(action: str, params=None):
            if action == "devices.list":
                return _fake_devices_ok()
            if action == "photos.list":
                return {
                    "ok": True,
                    "result": {
                        "items": [
                            {"id": "media:10", "name": "IMG_20261216.jpg", "date": ts_now, "size": 3145728, "width": 1440, "height": 1080}
                        ]
                    },
                }
            raise AssertionError(action)

        with patch.object(win_tools, "nectarlink_do", side_effect=fake_photos):
            res = pp.list_phone_files(query="what photos did i take", now_dt=now)

        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "photos")
        self.assertEqual(res["items"][0]["photo_id"], "media:10")
        self.assertEqual(res["items"][0]["size_display"], "3.0 MB")

        calls: list[str] = []

        def fake_denied(action: str, params=None):
            calls.append(action)
            if action == "devices.list":
                return _fake_devices_ok()
            return {"ok": False, "error": "Denied", "error_code": "SCOPE_DENIED"}

        with patch.object(win_tools, "nectarlink_do", side_effect=fake_denied):
            denied = pp.list_phone_files(kind="photos")

        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error_code"], "SCOPE_DENIED")
        self.assertEqual(calls, ["devices.list", "photos.list"])


class TestPullFromPhone(unittest.TestCase):
    def setUp(self) -> None:
        pp.reset_state()

    def test_pull_storage_file_via_cloud_files_and_ordinal_followup_and_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "Desktop"
            nl_root = root / "Nectarlink"
            cf_file = _write_nonempty(
                nl_root / "Gunny's S23 FE" / "Download" / "Spec_Sheet.pdf",
                b"%PDF-1.5 spec bytes",
            )
            now_ms = int(datetime.now().timestamp() * 1000)

            def fake_nectar(action: str, params=None):
                if action == "devices.list":
                    return _fake_devices_ok()
                if action == "storage.list":
                    if (params or {}).get("path") == "Download":
                        return {
                            "ok": True,
                            "result": {
                                "entries": [
                                    {"folder": False, "modified": now_ms, "name": "Spec_Sheet.pdf", "size": cf_file.stat().st_size},
                                    {"folder": False, "modified": now_ms - 5000, "name": "Notes.txt", "size": 20},
                                ]
                            },
                        }
                    return {"ok": True, "result": {"entries": []}}
                raise AssertionError(action)

            with patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar):
                listed = pp.list_phone_files(limit=5)
                self.assertTrue(listed["ok"])

                opened_paths: list[str] = []
                pulled = pp.pull_from_phone(
                    "the first one",
                    destination="desktop",
                    open_after=True,
                    desktop_dir=desktop,
                    nectarlink_root=nl_root,
                    open_fn=opened_paths.append,
                )

            self.assertTrue(pulled["ok"], msg=pulled)
            self.assertEqual(pulled["status"], "pulled")
            self.assertEqual(pulled["transport"], "cloud_files")
            self.assertTrue(pulled["opened"])
            dest_file = desktop / "Spec_Sheet.pdf"
            self.assertTrue(dest_file.is_file())
            self.assertEqual(dest_file.read_bytes(), b"%PDF-1.5 spec bytes")
            self.assertEqual(opened_paths, [str(dest_file)])
            self.assertEqual(pp.get_last_pulled_path(), dest_file)

    def test_pull_storage_file_falls_back_to_adb_when_cloud_files_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "Desktop"
            nl_root = root / "Nectarlink"
            adb_fake = _write_nonempty(root / "adb.exe", b"exe")
            now_ms = int(datetime.now().timestamp() * 1000)

            def fake_nectar(action: str, params=None):
                if action == "devices.list":
                    return _fake_devices_ok()
                if action == "storage.list":
                    if (params or {}).get("path") == "Download":
                        return {
                            "ok": True,
                            "result": {"entries": [{"folder": False, "modified": now_ms, "name": "Fresh.pdf", "size": 14}]},
                        }
                    return {"ok": True, "result": {"entries": []}}
                raise AssertionError(action)

            def fake_adb_run(cmd, **kwargs):
                if cmd[1] == "devices":
                    return MagicMock(
                        returncode=0,
                        stdout="List of devices attached\nR5CW123456\tdevice\n",
                        stderr="",
                    )
                self.assertEqual(cmd[1:4], ["-s", "R5CW123456", "pull"])
                self.assertEqual(cmd[4], "/sdcard/Download/Fresh.pdf")
                Path(cmd[5]).write_bytes(b"%PDF-1.7 fresh")
                return MagicMock(returncode=0, stdout="1 file pulled.", stderr="")

            with (
                patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar),
                patch.object(subprocess, "run", side_effect=fake_adb_run),
                patch.object(pp.time, "sleep", return_value=None),
            ):
                res = pp.pull_from_phone(
                    "Fresh.pdf",
                    destination="desktop",
                    desktop_dir=desktop,
                    nectarlink_root=nl_root,
                    adb_bin=str(adb_fake),
                )

            self.assertTrue(res["ok"], msg=res)
            self.assertEqual(res["transport"], "adb_pull")
            self.assertEqual(res["device_serial"], "R5CW123456")
            self.assertTrue((desktop / "Fresh.pdf").is_file())
            self.assertEqual(pp.get_last_pulled_path(), desktop / "Fresh.pdf")

    def test_pull_default_destination_is_downloads_and_cf_retry_and_adb_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl_dir = root / "Downloads"
            nl_root = root / "Nectarlink"
            adb_fake = _write_nonempty(root / "adb.exe", b"exe")
            cf_file = nl_root / "Gunny's S23 FE" / "Download" / "Syncing.pdf"
            cf_file.parent.mkdir(parents=True, exist_ok=True)
            cf_file.write_bytes(b"")  # starts empty while syncing
            now_ms = int(datetime.now().timestamp() * 1000)

            def fake_nectar(action: str, params=None):
                if action == "devices.list":
                    return _fake_devices_ok()
                if action == "storage.list":
                    if (params or {}).get("path") == "Download":
                        return {
                            "ok": True,
                            "result": {"entries": [{"folder": False, "modified": now_ms, "name": "Syncing.pdf", "size": 12}]},
                        }
                    return {"ok": True, "result": {"entries": []}}
                raise AssertionError(action)

            def hydrate_on_sleep(_delay: float) -> None:
                cf_file.write_bytes(b"%PDF-1.4 ok!")

            with (
                patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar),
                patch.object(pp.time, "sleep", side_effect=hydrate_on_sleep),
            ):
                res = pp.pull_from_phone(
                    "Syncing.pdf",
                    downloads_dir=dl_dir,
                    nectarlink_root=nl_root,
                    adb_bin=str(adb_fake),
                )
            self.assertTrue(res["ok"], msg=res)
            self.assertEqual(res["destination"], "downloads")
            self.assertEqual(res["transport"], "cloud_files")
            self.assertTrue((dl_dir / "Syncing.pdf").is_file())

            # Pure resolve_cached_item does NOT mutate global phone cache
            pp._set_last_listed([{"index": 1, "raw_name": "phone_only.pdf", "modified_ts": 0.0}], {"kind": "files"})
            hit, ambig = pp.resolve_cached_item(
                [{"index": 1, "raw_name": "a.pdf"}, {"index": 2, "raw_name": "b.pdf"}],
                "the second one",
            )
            self.assertEqual(hit["raw_name"], "b.pdf")
            self.assertEqual(ambig, [])
            self.assertEqual(pp.get_last_listed_items()[0]["raw_name"], "phone_only.pdf")

            # No authorized ADB device produces actionable error without calling adb pull
            pp.reset_state()
            cf_file.unlink()
            adb_cmds: list[list[str]] = []

            def fake_no_adb(cmd, **kwargs):
                adb_cmds.append(list(cmd))
                return MagicMock(returncode=0, stdout="List of devices attached\nR5CW999\tunauthorized\n", stderr="")

            with (
                patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar),
                patch.object(subprocess, "run", side_effect=fake_no_adb),
                patch.object(pp.time, "sleep", return_value=None),
            ):
                fail_res = pp.pull_from_phone(
                    "Syncing.pdf",
                    downloads_dir=dl_dir,
                    nectarlink_root=nl_root,
                    adb_bin=str(adb_fake),
                )
            self.assertFalse(fail_res["ok"])
            self.assertIn("unauthorized", fail_res["error"].lower())
            self.assertEqual(len(adb_cmds), 1)
            self.assertEqual(adb_cmds[0][1], "devices")

    def test_pull_photo_via_photos_save_and_transfers_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "Desktop"
            downloads = root / "Downloads"
            rx_dir = downloads / "Nectarlink"
            now_ms = int(datetime.now().timestamp() * 1000)
            poll_count = 0

            def fake_nectar(action: str, params=None):
                nonlocal poll_count
                if action == "devices.list":
                    return _fake_devices_ok()
                if action == "photos.list":
                    return {
                        "ok": True,
                        "result": {
                            "items": [
                                {"id": "media:99", "name": "IMG_99.jpg", "date": now_ms, "size": 18},
                            ]
                        },
                    }
                if action == "photos.save":
                    self.assertEqual(params, {"device": "dev_s23fe", "ids": ["media:99"]})
                    return {"ok": True, "result": {"transfer_id": "tr_photo_99"}}
                if action == "transfers.list":
                    poll_count += 1
                    if poll_count == 1:
                        return {
                            "ok": True,
                            "result": {
                                "transfers": [
                                    {"id": "tr_photo_99", "state": "running", "bytes_done": 5, "bytes_total": 18, "names": ["IMG_99.jpg"]}
                                ]
                            },
                        }
                    _write_nonempty(rx_dir / "IMG_99.jpg", b"\xff\xd8\xff\xe0jpegdata")
                    return {
                        "ok": True,
                        "result": {
                            "transfers": [
                                {"id": "tr_photo_99", "state": "done", "bytes_done": 18, "bytes_total": 18, "names": ["IMG_99.jpg"]}
                            ]
                        },
                    }
                raise AssertionError(action)

            with (
                patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar),
                patch.object(pp.time, "sleep", return_value=None),
            ):
                res = pp.pull_from_phone(
                    "latest photo",
                    destination="desktop",
                    kind="photos",
                    desktop_dir=desktop,
                    downloads_dir=downloads,
                    received_dir=rx_dir,
                )

            self.assertTrue(res["ok"], msg=res)
            self.assertEqual(res["transport"], "photos.save")
            self.assertEqual(res["filename"], "IMG_99.jpg")
            self.assertTrue((desktop / "IMG_99.jpg").is_file())
            self.assertEqual(pp.get_last_pulled_path(), desktop / "IMG_99.jpg")

    def test_pull_ambiguous_match_returns_candidates(self) -> None:
        now_ms = int(datetime.now().timestamp() * 1000)

        def fake_nectar(action: str, params=None):
            if action == "devices.list":
                return _fake_devices_ok()
            if action == "storage.list":
                if (params or {}).get("path") == "Download":
                    return {
                        "ok": True,
                        "result": {
                            "entries": [
                                {"folder": False, "modified": now_ms, "name": "invoice_jan.pdf", "size": 100},
                                {"folder": False, "modified": now_ms - 1000, "name": "invoice_feb.pdf", "size": 100},
                            ]
                        },
                    }
                return {"ok": True, "result": {"entries": []}}
            raise AssertionError(action)

        with patch.object(win_tools, "nectarlink_do", side_effect=fake_nectar):
            res = pp.pull_from_phone("invoice")

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "ambiguous")
        self.assertEqual(len(res["candidates"]), 2)


class TestTrashLocalFile(unittest.TestCase):
    def setUp(self) -> None:
        pp.reset_state()

    def test_trash_last_pulled_real_win32_recycle_bin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            desk = Path(tmp) / "Desktop"
            f = _write_nonempty(desk / "dispose_me.txt", b"temp content")
            pp._set_last_pulled_path(f)

            res = pp.trash_local_file("last", desktop_dir=desk)

            self.assertTrue(res["ok"], msg=res)
            self.assertEqual(res["status"], "trashed")
            self.assertTrue(res["recycle_bin"])
            self.assertFalse(f.exists())
            self.assertIsNone(pp.get_last_pulled_path())

    def test_win32_shfileop_flags_double_null_and_abort_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = _write_nonempty(Path(tmp) / "sample.pdf", b"%PDF")
            captured: dict[str, object] = {}

            def fake_shfileop(op_ptr):
                op = ctypes.cast(op_ptr, ctypes.POINTER(pp._SHFILEOPSTRUCTW)).contents
                captured["wFunc"] = op.wFunc
                captured["fFlags"] = op.fFlags
                captured["pFrom"] = op.pFrom
                op.fAnyOperationsAborted = True
                return 0

            fake_shell32 = MagicMock()
            fake_shell32.SHFileOperationW = MagicMock(side_effect=fake_shfileop)

            with patch.object(ctypes, "WinDLL", return_value=fake_shell32):
                res = pp.trash_local_file(str(f))

            self.assertFalse(res["ok"])
            self.assertIn("aborted", res["error"].lower())
            self.assertEqual(captured["wFunc"], pp._FO_DELETE)
            self.assertTrue(int(captured["fFlags"]) & pp._FOF_ALLOWUNDO)
            self.assertEqual(captured["pFrom"], str(f.resolve()))

    def test_trash_refuses_directories_system_paths_and_ambiguous_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desk = root / "Desktop"
            folder = desk / "my_folder"
            folder.mkdir(parents=True)

            # 1. Refuse directories
            res_dir = pp.trash_local_file(str(folder), desktop_dir=desk)
            self.assertFalse(res_dir["ok"])
            self.assertEqual(res_dir["status"], "refused")
            self.assertTrue(folder.is_dir())

            # 2. Refuse system / protected paths
            sys_file = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "notepad.exe"
            if sys_file.exists():
                res_sys = pp.trash_local_file(str(sys_file))
                self.assertFalse(res_sys["ok"])
                self.assertEqual(res_sys["status"], "refused")

            # Refuse NectarLink Cloud Files mirror path
            nl_mirror_file = pp.DEFAULT_NECTARLINK_ROOT / "Gunny's S23 FE" / "Download" / "test.pdf"
            with patch.object(Path, "exists", return_value=True), patch.object(Path, "is_dir", return_value=False), patch.object(Path, "is_file", return_value=True):
                res_nl = pp.trash_local_file(str(nl_mirror_file))
            self.assertFalse(res_nl["ok"])
            self.assertEqual(res_nl["status"], "refused")

            # 3. Refuse ambiguous desktop matches
            f1 = _write_nonempty(desk / "report_2025.pdf", b"a")
            f2 = _write_nonempty(desk / "report_2026.pdf", b"b")
            res_amb = pp.trash_local_file("report", desktop_dir=desk)
            self.assertFalse(res_amb["ok"])
            self.assertEqual(res_amb["status"], "ambiguous")
            self.assertEqual(len(res_amb["candidates"]), 2)
            self.assertTrue(f1.exists() and f2.exists())


class TestDaemonAndLiveWiring(unittest.TestCase):
    def test_live_declarations_labels_and_prompt_include_phone_pull_and_trash(self) -> None:
        decls = {d["name"]: d for d in le.build_live_tool_declarations()}
        for name in ("list_phone_files", "pull_from_phone", "trash_local_file"):
            self.assertIn(name, decls)
            self.assertIn(name, le.TOOL_STATUS_LABELS)
        self.assertEqual(decls["pull_from_phone"]["parameters"]["required"], ["query"])
        instr = le.build_live_system_instruction()
        for name in ("list_phone_files", "pull_from_phone", "trash_local_file"):
            self.assertIn(name, instr)

    def test_fast_lane_parsers_and_negative_guards(self) -> None:
        self.assertEqual(
            gideon_win._parse_list_phone_files("what files are on my phone"),
            {"query": "", "folder": "", "kind": "files"},
        )
        self.assertEqual(
            gideon_win._parse_list_phone_files("what did I download on my phone today"),
            {"query": "today", "folder": "", "kind": "files"},
        )
        self.assertEqual(
            gideon_win._parse_list_phone_files("what photos did I take"),
            {"query": "", "kind": "photos"},
        )
        self.assertEqual(
            gideon_win._parse_pull_from_phone("pull invoice.pdf onto my desktop and open it"),
            {"query": "invoice.pdf", "destination": "desktop", "open_after": True},
        )
        self.assertEqual(
            gideon_win._parse_pull_from_phone("pull the first one from my phone to downloads"),
            {"query": "the first one", "destination": "downloads", "open_after": False},
        )
        self.assertIsNone(gideon_win._parse_pull_from_phone("git pull origin main"))
        self.assertIsNone(gideon_win._parse_pull_from_phone("pull a new git branch"))

        self.assertEqual(gideon_win._parse_trash_local_file("put that into the bin"), {"query_or_path": "that"})
        self.assertEqual(gideon_win._parse_trash_local_file("delete report.pdf from my desktop"), {"query_or_path": "report.pdf"})
        self.assertIsNone(gideon_win._parse_trash_local_file("delete that WhatsApp message"))
        self.assertIsNone(gideon_win._parse_trash_local_file("delete that photo from my phone"))

    def test_daemon_dispatches_live_tools_and_fast_lanes(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        fake_list = {
            "ok": True,
            "kind": "files",
            "device_name": "Gunny's S23 FE",
            "count": 1,
            "items": [{"index": 1, "name": "notes.pdf", "size_display": "12 KB", "modified_display": "Today 9:00 AM"}],
        }
        fake_pull = {
            "ok": True,
            "status": "pulled",
            "filename": "notes.pdf",
            "path": r"C:\Users\cat\Desktop\notes.pdf",
            "destination": "desktop",
            "opened": True,
        }
        fake_trash = {
            "ok": True,
            "status": "trashed",
            "filename": "notes.pdf",
            "path": r"C:\Users\cat\Desktop\notes.pdf",
            "recycle_bin": True,
        }

        with patch.object(pp, "list_phone_files", return_value=fake_list) as m_list:
            r1 = asyncio.run(daemon._execute_live_tool("list_phone_files", {"query": "today", "limit": 5}))
        self.assertTrue(r1["ok"])
        self.assertEqual(m_list.call_args.kwargs["query"], "today")

        with patch.object(pp, "pull_from_phone", return_value=fake_pull) as m_pull:
            r2 = asyncio.run(daemon._execute_live_tool("pull_from_phone", {"query": "notes.pdf", "open_after": True}))
        self.assertTrue(r2["ok"])
        self.assertTrue(m_pull.call_args.kwargs["open_after"])

        with patch.object(pp, "trash_local_file", return_value=fake_trash) as m_trash:
            r3 = asyncio.run(daemon._execute_live_tool("trash_local_file", {"query_or_path": "last"}))
        self.assertTrue(r3["ok"])
        self.assertEqual(m_trash.call_args.kwargs["query_or_path"], "last")

        with (
            patch.object(daemon.decision, "classify", return_value=("desktop_task", 0.95, {"desktop_task": 0.95})),
            patch.object(daemon, "_dispatch_to_codex", new=AsyncMock(side_effect=AssertionError("must not call Codex"))),
            patch.object(pp, "pull_from_phone", return_value=fake_pull),
        ):
            classic = asyncio.run(daemon.handle_utterance("pull notes.pdf onto my desktop and open it", source="text"))
        self.assertEqual(classic["handled_by"], "decision1")
        self.assertEqual(classic["reply"], "Pulled notes.pdf to your Desktop and opened it.")

        with (
            patch.object(daemon, "run_gideon_handoff", new=AsyncMock(side_effect=AssertionError("must not call handoff"))),
            patch.object(pp, "trash_local_file", return_value=fake_trash),
        ):
            warm = asyncio.run(daemon.handle_warm_gideon_transcript("put that into the bin"))
        self.assertEqual(warm["handled_by"], "warm_gideon_reflex")
        self.assertEqual(warm["intent"], "trash_local_file")
        self.assertEqual(warm["reply"], "Moved notes.pdf to the Recycle Bin.")


class TestPhonePullSecurityFixes(unittest.TestCase):
    def test_open_after_blocks_unsafe_extensions_and_allows_pdf_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloads = root / "Downloads"
            nl_root = root / "Nectarlink"
            src_dir = nl_root / "MyPhone" / "Download"
            src_dir.mkdir(parents=True)

            for fname in ("payload.lnk", "setup.exe", "run.bat", "safe.pdf", "shot.png"):
                (src_dir / fname).write_bytes(b"DATA1234")

            def _make_fake(fname: str):
                def fake_nectar(action: str, params=None):
                    if action == "devices.list":
                        return {"ok": True, "result": {"devices": [{"id": "d1", "name": "MyPhone", "kind": "phone", "online": True}]}}
                    if action == "storage.list":
                        p = (params or {}).get("path", "")
                        if p == "Download":
                            return {"ok": True, "result": {"entries": [{"folder": False, "modified": 1000, "name": fname, "size": 8}]}}
                        return {"ok": True, "result": {"entries": []}}
                    raise AssertionError(action)
                return fake_nectar

            for bad_name in ("payload.lnk", "setup.exe", "run.bat"):
                opened: list[str] = []
                with patch.object(win_tools, "nectarlink_do", side_effect=_make_fake(bad_name)):
                    res = pp.pull_from_phone(
                        bad_name,
                        destination="downloads",
                        open_after=True,
                        downloads_dir=downloads,
                        nectarlink_root=nl_root,
                        open_fn=opened.append,
                    )
                self.assertTrue(res["ok"], msg=bad_name)
                self.assertFalse(res["opened"], msg=bad_name)
                self.assertTrue(res.get("open_blocked"), msg=bad_name)
                self.assertEqual(opened, [], msg=bad_name)

            for good_name in ("safe.pdf", "shot.png"):
                opened = []
                with patch.object(win_tools, "nectarlink_do", side_effect=_make_fake(good_name)):
                    res = pp.pull_from_phone(
                        good_name,
                        destination="downloads",
                        open_after=True,
                        downloads_dir=downloads,
                        nectarlink_root=nl_root,
                        open_fn=opened.append,
                    )
                self.assertTrue(res["ok"], msg=good_name)
                self.assertTrue(res["opened"], msg=good_name)
                self.assertFalse(res.get("open_blocked", False), msg=good_name)
                self.assertEqual(len(opened), 1, msg=good_name)

    def test_sanitize_device_name_prevents_path_traversal(self):
        self.assertNotIn("/", pp.sanitize_device_name("../../evil"))
        self.assertNotIn("\\", pp.sanitize_device_name(r"..\..\evil"))
        self.assertNotIn("..", pp.sanitize_device_name("../../evil"))
        self.assertNotIn(":", pp.sanitize_device_name(r"C:\Windows\System32"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nl_root = root / "Nectarlink"
            nl_root.mkdir()
            outside = root / "evil" / "secret.txt"
            outside.parent.mkdir(parents=True)
            outside.write_text("SHOULD_NOT_ESCAPE", encoding="utf-8")
            dest = root / "Downloads" / "secret.txt"
            item = {"remote_path": "secret.txt", "size_bytes": len("SHOULD_NOT_ESCAPE")}
            res = pp._pull_storage_file(
                item,
                "../../evil",
                dest,
                nectarlink_root=nl_root,
                adb_bin="",
                cf_retries=1,
            )
            self.assertFalse(res["ok"])
            self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()
