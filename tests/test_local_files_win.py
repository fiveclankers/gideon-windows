"""Comprehensive regression tests for local_files_win (Astra Audit H01, H07, H08)."""
from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import local_files_win as lf
import win_tools


def _write_file(path: Path, data: bytes = b"sample-bytes", *, age_s: float = 0.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if age_s:
        ts = time.time() - age_s
        os.utime(path, (ts, ts))
    return path


class TestLocalFilesDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        lf.reset_session_context()

    def test_firebricks_and_jagdamba_variants_resolve_without_screenshot_or_codex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            target = _write_file(dl / "Jay-Jagdamba-Fire-Bricks-Section.png", b"\x89PNGbrick", age_s=30)
            _write_file(dl / "unrelated_photo.png", b"\x89PNGother", age_s=5)
            _write_file(dl / "unrelated_quote.pdf", b"%PDF-other", age_s=2)

            with (
                patch.object(Path, "home", return_value=home),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
            ):
                for query in (
                    "Find my Firebricks picture",
                    "Firebricks in Downloads",
                    "Jai Jagdamba",
                    "J Jagdamba Firebricks",
                    "Fire brick section",
                ):
                    with self.subTest(query=query):
                        res = lf.find_local_files(query, downloads_dir=dl, screenshot_dirs=[])
                        self.assertTrue(res["ok"], f"Failed for query={query}: {res}")
                        self.assertEqual(Path(res["results"][0]["path"]), target)
                        self.assertEqual(res["results"][0]["filename"], "Jay-Jagdamba-Fire-Bricks-Section.png")

    def test_acronym_and_spoken_unit_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            af_doc = _write_file(dl / "A.F. Enterprises - Quote.pdf", b"%PDF-af")
            srj_doc = _write_file(dl / "SRJ_Quotation_Final (2).pdf", b"%PDF-srj")
            brick_img = _write_file(dl / "4in_Firebrick.png", b"\x89PNG4in")
            mat_doc = _write_file(dl / "Material_List_Final (2).xlsx", b"PK\x03\x04mat")

            with (
                patch.object(Path, "home", return_value=home),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
            ):
                self.assertEqual(
                    Path(lf.resolve_local_file("AF Enterprises", downloads_dir=dl, screenshot_dirs=[])["path"]),
                    af_doc.resolve(),
                )
                self.assertEqual(
                    Path(lf.resolve_local_file("S R J quotation", downloads_dir=dl, screenshot_dirs=[])["path"]),
                    srj_doc.resolve(),
                )
                self.assertEqual(
                    Path(lf.resolve_local_file("Four inch bricks", downloads_dir=dl, screenshot_dirs=[])["path"]),
                    brick_img.resolve(),
                )
                self.assertEqual(
                    Path(lf.resolve_local_file("Material list", downloads_dir=dl, screenshot_dirs=[])["path"]),
                    mat_doc.resolve(),
                )

    def test_strict_constraints_never_fall_back_to_unrelated_newer_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            # Newer unrelated PDF and PNG must NEVER satisfy "latest SRJ quotation"
            _write_file(dl / "OtherVendor_Quotation.pdf", b"%PDF-other", age_s=1)
            _write_file(dl / "Random_Image.png", b"\x89PNGimg", age_s=1)

            with (
                patch.object(Path, "home", return_value=home),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
            ):
                missing = lf.resolve_local_file("latest SRJ quotation", folder="downloads", downloads_dir=dl, screenshot_dirs=[])
                self.assertFalse(missing["ok"])
                self.assertEqual(missing["status"], "not_found")
                self.assertIsNone(missing["selected"])
                self.assertEqual(missing["results"], [])
                # Recent scoped files are returned separately under candidates/recent_fallback, NEVER auto-selected
                self.assertEqual(len(missing["recent_fallback"]), 2)
                self.assertEqual(len(missing["candidates"]), 2)
                self.assertFalse(lf.resolve_file_reference("it")["ok"])

                # When asked for PDF, a newer PNG cannot win over an older PDF
                pdf_file = _write_file(dl / "SRJ_Quotation.pdf", b"%PDF-srj", age_s=120)
                _write_file(dl / "SRJ_Quotation.png", b"\x89PNGsrj", age_s=1)
                pdf_res = lf.resolve_local_file("SRJ quotation pdf", downloads_dir=dl, screenshot_dirs=[])
                self.assertTrue(pdf_res["ok"])
                self.assertEqual(Path(pdf_res["path"]), pdf_file.resolve())

    def test_business_aliases_vendor_punctuation_and_exact_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            bill39 = _write_file(dl / "bill no. 39.pdf", b"%PDF-bill39", age_s=20)
            updated_drg = _write_file(dl / "FORGING DRG 2482 & 2479 COVER PTO - Updated.pdf", b"%PDF-drg", age_s=15)
            po_doc = _write_file(dl / "PO_8280_Vendor.pdf", b"%PDF-po", age_s=10)
            unrelated = _write_file(dl / "newest_unrelated.pdf", b"%PDF-other", age_s=1)

            with (
                patch.object(Path, "home", return_value=home),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
            ):
                r_bill = lf.find_local_files("bill number 39", downloads_dir=dl, screenshot_dirs=[])
                self.assertTrue(r_bill["ok"], msg=r_bill)
                self.assertEqual(Path(r_bill["results"][0]["path"]), bill39)

                # Numeric identifiers stay strictly exact: "bill number 40" MUST miss
                lf.reset_session_context()
                r_bill40 = lf.find_local_files("bill number 40", downloads_dir=dl, screenshot_dirs=[])
                self.assertFalse(r_bill40["ok"])
                self.assertEqual(r_bill40["results"], [])
                self.assertIsNone(r_bill40["selected"])
                self.assertTrue(len(r_bill40["recent_fallback"]) >= 1)
                self.assertFalse(lf.resolve_file_reference("it")["ok"])

                r_drg = lf.find_local_files("updated drawing", downloads_dir=dl, screenshot_dirs=[])
                self.assertTrue(r_drg["ok"], msg=r_drg)
                self.assertEqual(Path(r_drg["results"][0]["path"]), updated_drg)

                r_po = lf.find_local_files("purchase order 8280", downloads_dir=dl, screenshot_dirs=[])
                self.assertTrue(r_po["ok"], msg=r_po)
                self.assertEqual(Path(r_po["results"][0]["path"]), po_doc)
                self.assertNotEqual(Path(r_po["results"][0]["path"]), unrelated)

                # "drawing 2483" must NOT fuzzy-match 2482
                lf.reset_session_context()
                r_bad_num = lf.find_local_files("drawing 2483", downloads_dir=dl, screenshot_dirs=[])
                self.assertFalse(r_bad_num["ok"])
                self.assertIsNone(r_bad_num["selected"])
                self.assertFalse(lf.resolve_file_reference("it")["ok"])

    def test_recent_downloads_defaults_to_three_and_all_today_returns_full_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            created_files: list[Path] = []
            for idx in range(10):
                p = _write_file(dl / f"doc_{idx:02d}.pdf", b"%PDF-item")
                # Stagger ctime/mtime order monotonically
                created_files.append(p)
                time.sleep(0.005)

            # Partial / empty / ~$ temp files must be ignored
            _write_file(dl / "incomplete.pdf.crdownload", b"part")
            _write_file(dl / "empty.pdf", b"")
            _write_file(dl / "~$temp.docx", b"lock")

            with patch.object(Path, "home", return_value=home):
                recent3 = lf.list_recent_files("downloads", downloads_dir=dl)
                self.assertTrue(recent3["ok"])
                self.assertEqual(recent3["count"], 3)
                self.assertEqual(recent3["total_matching"], 10)
                self.assertEqual(
                    [f["filename"] for f in recent3["files"]],
                    ["doc_09.pdf", "doc_08.pdf", "doc_07.pdf"],
                )

                all_today = lf.list_recent_files("downloads", all_today=True, downloads_dir=dl)
                self.assertTrue(all_today["ok"])
                self.assertTrue(all_today["all_today"])
                self.assertEqual(all_today["count"], 10)

    def test_downloads_arrival_uses_max_ctime_mtime_for_preserved_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            # Older download
            older = _write_file(dl / "older.pdf", b"%PDF-old")
            time.sleep(0.02)
            # Newly downloaded file whose embedded mtime is 3 years old
            newly_downloaded = _write_file(dl / "preserved_old_mtime.pdf", b"%PDF-new")
            three_years_ago = (datetime.now() - timedelta(days=365 * 3)).timestamp()
            os.utime(newly_downloaded, (three_years_ago, three_years_ago))

            with patch.object(Path, "home", return_value=home):
                recent = lf.list_recent_files("downloads", limit=3, downloads_dir=dl)
                self.assertTrue(recent["ok"])
                self.assertEqual(recent["files"][0]["filename"], "preserved_old_mtime.pdf")
                all_today = lf.list_recent_files("downloads", all_today=True, downloads_dir=dl)
                self.assertIn("preserved_old_mtime.pdf", [f["filename"] for f in all_today["files"]])


class TestSessionWorkingMemoryAndOpener(unittest.TestCase):
    def setUp(self) -> None:
        lf.reset_session_context()

    def test_stale_phone_pull_never_overrides_newer_local_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            phone_pdf = _write_file(dl / "confidential_phone.pdf", b"%PDF-secret")
            local_quote = _write_file(dl / "SRJ_Quotation_New.pdf", b"%PDF-srj")

            ctx = lf.get_session_context()
            # 1. Pull confidential PDF from phone
            ctx.record_pulled_file(phone_pdf, source="phone_pull")
            # 2. Search local quotation in Downloads
            with (
                patch.object(Path, "home", return_value=home),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
            ):
                found = lf.find_local_files("SRJ quotation", downloads_dir=dl, screenshot_dirs=[])
                self.assertTrue(found["ok"])

                # 3. "send it" / "open that" MUST resolve to the newly found local quotation, NOT phone_pdf
                ref_it = lf.resolve_file_reference("it")
                self.assertTrue(ref_it["ok"])
                self.assertEqual(Path(ref_it["path"]), local_quote.resolve())

                ref_that = lf.resolve_file_reference("that")
                self.assertTrue(ref_that["ok"])
                self.assertEqual(Path(ref_that["path"]), local_quote.resolve())

    def test_ordinals_and_revalidation_when_file_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            f1 = _write_file(tmp_path / "first.pdf", b"%PDF-1")
            f2 = _write_file(tmp_path / "second.pdf", b"%PDF-2")
            f3 = _write_file(tmp_path / "third.pdf", b"%PDF-3")

            ctx = lf.get_session_context()
            ctx.record_file_results([f1, f2, f3], source="local_search", select_top=True)

            second = lf.resolve_file_reference("the second one")
            self.assertTrue(second["ok"])
            self.assertEqual(Path(second["path"]), f2.resolve())

            prev = lf.resolve_file_reference("the one before that")
            self.assertTrue(prev["ok"])
            self.assertEqual(Path(prev["path"]), f3.resolve())

            # Deleting selected file fails honestly without silently substituting another file
            f2.unlink()
            ctx.record_selected_file(f1, source="local_search")
            f1.unlink()
            missing = lf.resolve_file_reference("it")
            self.assertFalse(missing["ok"])
            self.assertEqual(missing["status"], "missing_reference")

    def test_open_local_file_pdf_png_reveal_folder_and_blocks_exe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            pdf = _write_file(dl / "SRJ_Quotation.pdf", b"%PDF-srj")
            png = _write_file(dl / "Jay-Jagdamba-Fire-Bricks-Section.png", b"\x89PNGbrick")
            exe = _write_file(dl / "installer.exe", b"MZ-fake")

            with (
                patch.object(Path, "home", return_value=home),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
                patch("local_files_win.os.startfile", create=True) as m_start,
                patch.object(subprocess, "Popen") as m_popen,
            ):
                # Open PDF by query
                r_pdf = lf.open_local_file("SRJ quotation", downloads_dir=dl, screenshot_dirs=[])
                self.assertTrue(r_pdf["ok"])
                self.assertTrue(r_pdf["silent"])
                self.assertEqual(r_pdf["action"], "open_file")
                self.assertEqual(Path(r_pdf["path"]), pdf.resolve())
                m_start.assert_called_with(str(pdf.resolve()))

                # Open PNG by pronoun after finding it
                lf.find_local_files("Firebricks", downloads_dir=dl, screenshot_dirs=[])
                r_png = lf.open_local_file("it", downloads_dir=dl, screenshot_dirs=[])
                self.assertTrue(r_png["ok"])
                self.assertTrue(r_png["silent"])
                self.assertEqual(Path(r_png["path"]), png.resolve())

                # Reveal "where it is"
                r_rev = lf.open_local_file("it", action="reveal", downloads_dir=dl, screenshot_dirs=[])
                self.assertTrue(r_rev["ok"])
                self.assertTrue(r_rev["silent"])
                self.assertEqual(r_rev["action"], "reveal_file")
                m_popen.assert_called_once_with(["explorer.exe", f"/select,{png.resolve()}"])

                # Open Downloads folder directly
                r_dir = lf.open_local_file("Downloads", downloads_dir=dl)
                self.assertTrue(r_dir["ok"])
                self.assertTrue(r_dir["silent"])
                self.assertEqual(r_dir["action"], "open_folder")
                self.assertEqual(Path(r_dir["path"]), dl)

                # Refuse executable via open_local_file
                m_start.reset_mock()
                r_exe = lf.open_local_file(str(exe), downloads_dir=dl)
                self.assertFalse(r_exe["ok"])
                self.assertTrue(r_exe["blocked"])
                m_start.assert_not_called()


class TestPdfWalkthroughAndPinnedReferences(unittest.TestCase):
    def setUp(self) -> None:
        lf.reset_session_context()

    def _mock_recency_map(self, ts_by_name: dict[str, float]):
        """Patch _file_record_dict so Windows ctime matches deterministic test timestamps."""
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

    def test_yesterday_midnight_boundaries_and_non_pdf_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            today = datetime.now().date()
            yday = today - timedelta(days=1)
            two_days_ago = today - timedelta(days=2)

            ts_two_days_end = datetime(two_days_ago.year, two_days_ago.month, two_days_ago.day, 23, 59, 59).timestamp()
            ts_yday_exact_start = datetime(yday.year, yday.month, yday.day, 0, 0, 0).timestamp()
            ts_yday_start_plus1 = datetime(yday.year, yday.month, yday.day, 0, 0, 1).timestamp()
            ts_yday_mid = datetime(yday.year, yday.month, yday.day, 14, 30, 0).timestamp()
            ts_yday_end = datetime(yday.year, yday.month, yday.day, 23, 59, 59).timestamp()
            ts_today_start = datetime(today.year, today.month, today.day, 0, 0, 0).timestamp()

            _write_file(dl / "too_old.pdf", b"%PDF-old")
            _write_file(dl / "edge_start_00.pdf", b"%PDF-00")
            _write_file(dl / "edge_start_01.pdf", b"%PDF-01")
            _write_file(dl / "midday.pdf", b"%PDF-mid")
            _write_file(dl / "edge_end_59.pdf", b"%PDF-59")
            _write_file(dl / "today_start.pdf", b"%PDF-today")
            _write_file(dl / "yesterday_image.png", b"\x89PNG-img")
            _write_file(dl / "partial.pdf.crdownload", b"part")
            _write_file(dl / "partial2.part", b"part")
            _write_file(dl / "temp.tmp", b"tmp")
            _write_file(dl / "zero.pdf", b"")

            ts_map = {
                "too_old.pdf": ts_two_days_end,
                "edge_start_00.pdf": ts_yday_exact_start,
                "edge_start_01.pdf": ts_yday_start_plus1,
                "midday.pdf": ts_yday_mid,
                "edge_end_59.pdf": ts_yday_end,
                "today_start.pdf": ts_today_start,
                "yesterday_image.png": ts_yday_mid,
                "partial.pdf.crdownload": ts_yday_mid,
                "partial2.part": ts_yday_mid,
                "temp.tmp": ts_yday_mid,
                "zero.pdf": ts_yday_mid,
            }

            with (
                patch.object(Path, "home", return_value=home),
                self._mock_recency_map(ts_map),
            ):
                res = lf.find_local_files(
                    "what PDFs did I download yesterday?",
                    downloads_dir=dl,
                    screenshot_dirs=[],
                )

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["date_filter"], yday.isoformat())
            self.assertTrue(res["full_day"])
            self.assertEqual(res["count"], 4)  # NOT capped at 3!
            self.assertEqual(res["total_matching"], 4)
            names = [f["filename"] for f in res["files"]]
            self.assertEqual(
                names,
                ["edge_end_59.pdf", "midday.pdf", "edge_start_01.pdf", "edge_start_00.pdf"],
            )
            self.assertIn("timestamp_caveat", res)
            self.assertIn("ctime", res["timestamp_caveat"].lower())

            # Direct list_recent_files with explicit date_filter="yesterday" also uncapped
            with (
                patch.object(Path, "home", return_value=home),
                self._mock_recency_map(ts_map),
            ):
                res2 = lf.list_recent_files(
                    "downloads",
                    date_filter="yesterday",
                    allowed_exts=frozenset({".pdf"}),
                    downloads_dir=dl,
                )
            self.assertEqual(res2["count"], 4)

            # Hard explicit limit still honored when caller asks for it
            with (
                patch.object(Path, "home", return_value=home),
                self._mock_recency_map(ts_map),
            ):
                res_lim = lf.list_recent_files(
                    "downloads",
                    date_filter="yesterday",
                    limit=2,
                    allowed_exts=frozenset({".pdf"}),
                    downloads_dir=dl,
                )
            self.assertEqual(res_lim["count"], 2)
            self.assertEqual(res_lim["total_matching"], 4)

    def test_yesterday_zero_matches_never_falls_back_to_today_or_older(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            today = datetime.now().date()
            two_days_ago = today - timedelta(days=2)
            _write_file(dl / "today_doc.pdf", b"%PDF-today")
            _write_file(dl / "older_doc.pdf", b"%PDF-old")
            _write_file(dl / "yday_photo.png", b"\x89PNG-yday")

            yday = today - timedelta(days=1)
            ts_map = {
                "today_doc.pdf": datetime(today.year, today.month, today.day, 10, 0, 0).timestamp(),
                "older_doc.pdf": datetime(two_days_ago.year, two_days_ago.month, two_days_ago.day, 10, 0, 0).timestamp(),
                "yday_photo.png": datetime(yday.year, yday.month, yday.day, 10, 0, 0).timestamp(),
            }

            with (
                patch.object(Path, "home", return_value=home),
                self._mock_recency_map(ts_map),
            ):
                res = lf.find_local_files("what PDFs did I download yesterday?", downloads_dir=dl, screenshot_dirs=[])

            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "not_found")
            self.assertEqual(res["count"], 0)
            self.assertEqual(res["files"], [])
            self.assertEqual(res["results"], [])

            ans = lf.build_file_list_answer_payload(res, question="what PDFs did I download yesterday?")
            self.assertEqual(ans["items"], [])
            self.assertEqual(ans["status"], "empty")
            self.assertIn("didn't download any PDFs yesterday", ans["speech_summary"])

    def test_new_download_does_not_shift_pinned_displayed_ordinals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            f1 = _write_file(dl / "Electrostatics Assignment.pdf", b"%PDF-1" * 100)
            f2 = _write_file(dl / "Gauss Law Solutions.pdf", b"%PDF-2" * 50)
            f3 = _write_file(dl / "December Invoice.pdf", b"%PDF-3" * 20)
            f4 = _write_file(dl / "Research Paper.pdf", b"%PDF-4" * 200)

            yday = datetime.now().date() - timedelta(days=1)
            base_ts = datetime(yday.year, yday.month, yday.day, 18, 0, 0).timestamp()
            ts_map = {
                f1.name: base_ts - 10,
                f2.name: base_ts - 20,
                f3.name: base_ts - 30,
                f4.name: base_ts - 40,
            }

            with (
                patch.object(Path, "home", return_value=home),
                self._mock_recency_map(ts_map),
            ):
                listed = lf.find_local_files(
                    "what PDFs did I download yesterday?",
                    downloads_dir=dl,
                    screenshot_dirs=[],
                    now_ts=1000.0,
                    ttl_s=1800.0,
                )

            self.assertEqual(listed["count"], 4)
            # Brand-new download lands on disk AFTER list was displayed
            _write_file(dl / "Brand New Download.pdf", b"%PDF-NEW")

            second = lf.resolve_file_reference("the second one", strict_unchanged=True, now_ts=1100.0)
            self.assertTrue(second["ok"])
            self.assertEqual(Path(second["path"]), f2.resolve())
            self.assertEqual(second["index"], 2)

            first_two = lf.resolve_file_references_multi("send the first two", strict_unchanged=True, now_ts=1100.0)
            self.assertTrue(first_two["ok"])
            self.assertEqual([Path(it["path"]) for it in first_two["resolved"]], [f1.resolve(), f2.resolve()])

            # Unified answer payload matches displayed list exactly
            payload = lf.build_file_list_answer_payload(
                listed,
                question="what PDFs did I download yesterday?",
                group_summary="Two look like physics assignments, one's an invoice and one's a research paper.",
            )
            self.assertEqual(len(payload["items"]), 4)
            self.assertEqual(payload["items"][1]["name"], "Gauss Law Solutions.pdf")
            self.assertIn("four PDFs yesterday", payload["speech_summary"])
            self.assertIn("I've put them on screen.", payload["speech_summary"])
            self.assertIn("timestamps", payload["note"].lower())

    def test_strict_revalidation_missing_modified_and_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            f1 = _write_file(tmp_path / "one.pdf", b"%PDF-one")
            f2 = _write_file(tmp_path / "two.pdf", b"%PDF-two")
            f3 = _write_file(tmp_path / "three.pdf", b"%PDF-three")

            ctx = lf.get_session_context()
            ctx.record_file_results([f1, f2, f3], source="recent_downloads", ts=2000.0, ttl_s=60.0)

            # Missing file -> missing_reference
            f1.unlink()
            miss = lf.revalidate_displayed_reference(0, ctx=ctx, strict_unchanged=True, now_ts=2010.0)
            self.assertFalse(miss["ok"])
            self.assertEqual(miss["status"], "missing_reference")

            # Modified/replaced file -> ok=False, status=modified_since_selected with confirmation prompt
            f2.write_bytes(b"%PDF-two-REPLACED-WITH-DIFFERENT-CONTENT")
            mod = lf.revalidate_displayed_reference(1, ctx=ctx, strict_unchanged=True, now_ts=2010.0)
            self.assertFalse(mod["ok"])
            self.assertEqual(mod["status"], "modified_since_selected")
            self.assertTrue(mod["needs_confirmation"])
            self.assertIn("modified or replaced", mod["error"].lower())

            # Non-strict call preserves backwards-compatible ok=True + modified_since_selected=True
            non_strict = lf.revalidate_displayed_reference(1, ctx=ctx, strict_unchanged=False, now_ts=2010.0)
            self.assertTrue(non_strict["ok"])
            self.assertTrue(non_strict["modified_since_selected"])

            # Expired list -> list_expired asking to refresh
            exp = lf.resolve_file_reference("the third one", ctx=ctx, strict_unchanged=True, now_ts=2061.0)
            self.assertFalse(exp["ok"])
            self.assertEqual(exp["status"], "list_expired")
            self.assertTrue(exp["needs_refresh"])
            self.assertIn("refresh", exp["error"].lower())

            exp_multi = lf.resolve_file_references_multi("the first two", ctx=ctx, now_ts=2061.0)
            self.assertFalse(exp_multi["ok"])
            self.assertEqual(exp_multi["status"], "list_expired")
            self.assertTrue(exp_multi["needs_refresh"])

    def test_multi_ordinal_parsing_variants(self) -> None:
        self.assertEqual(lf.parse_multi_ordinal_indices("the first two", 4), [0, 1])
        self.assertEqual(lf.parse_multi_ordinal_indices("first 2", 4), [0, 1])
        self.assertEqual(lf.parse_multi_ordinal_indices("top two", 4), [0, 1])
        self.assertEqual(lf.parse_multi_ordinal_indices("the first three", 4), [0, 1, 2])
        self.assertEqual(lf.parse_multi_ordinal_indices("the last two", 4), [2, 3])
        self.assertEqual(lf.parse_multi_ordinal_indices("rows 1 and 2", 4), [0, 1])
        self.assertEqual(lf.parse_multi_ordinal_indices("the first and second", 4), [0, 1])
        self.assertEqual(lf.parse_multi_ordinal_indices("1 and 3", 4), [0, 2])
        self.assertEqual(lf.parse_multi_ordinal_indices("2, 3, and 4", 4), [1, 2, 3])
        self.assertEqual(lf.parse_multi_ordinal_indices("1 to 3", 4), [0, 1, 2])
        self.assertEqual(lf.parse_multi_ordinal_indices("2 through 4", 4), [1, 2, 3])
        self.assertEqual(lf.parse_multi_ordinal_indices("send the first two to my phone", 4), [0, 1])
        self.assertIsNone(lf.parse_multi_ordinal_indices("SRJ quotation", 4))

    def test_read_local_document_text_honest_pdf_and_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            f1 = _write_file(tmp_path / "one.pdf", b"%PDF-1")
            f2 = _write_file(tmp_path / "two.txt", "Gauss law relates electric flux to enclosed charge.".encode("utf-8"))
            f3 = _write_file(tmp_path / "three.pdf", b"%PDF-3")
            f4 = _write_file(tmp_path / "Research Paper.pdf", b"%PDF-4-fake")

            ctx = lf.get_session_context()
            ctx.record_file_results([f1, f2, f3, f4], source="recent_downloads", ts=3000.0, ttl_s=1800.0)

            # Plain text reads cleanly
            txt_res = lf.read_local_document_text("the second one", ctx=ctx, now_ts=3010.0)
            self.assertTrue(txt_res["ok"])
            self.assertEqual(txt_res["status"], "read")
            self.assertEqual(txt_res["index"], 2)
            self.assertIn("Gauss law", txt_res["excerpt"])

            # Fourth one (PDF) with no extractor returns honest unreadable_pdf (no guessing)
            with patch.object(lf, "_extract_pdf_text_optional", return_value=(None, "", 0, 0)):
                pdf_res = lf.read_local_document_text("the fourth one", ctx=ctx, now_ts=3010.0)
            self.assertFalse(pdf_res["ok"])
            self.assertEqual(pdf_res["status"], "unreadable_pdf")
            self.assertEqual(pdf_res["filename"], "Research Paper.pdf")
            self.assertEqual(pdf_res["index"], 4)
            self.assertEqual(pdf_res["reason"], "no_pdf_extractor")

            # Empty/scanned PDF also returns unreadable_pdf honestly
            with patch.object(lf, "_extract_pdf_text_optional", return_value=("", "pypdf", 1, 1)):
                scan_res = lf.read_local_document_text("the fourth one", ctx=ctx, now_ts=3010.0)
            self.assertFalse(scan_res["ok"])
            self.assertEqual(scan_res["status"], "unreadable_pdf")
            self.assertEqual(scan_res["reason"], "empty_or_scanned")

    def test_internal_filename_resolution_does_not_overwrite_pinned_pdf_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            dl = home / "Downloads"
            dl.mkdir(parents=True)

            p1 = _write_file(dl / "Alpha_Report.pdf", b"%PDF-1")
            p2 = _write_file(dl / "Beta_Invoice.pdf", b"%PDF-2")
            p3 = _write_file(dl / "Gamma_Notes.pdf", b"%PDF-3")
            p4 = _write_file(dl / "Delta_Paper.pdf", b"%PDF-4")
            other = _write_file(dl / "Unrelated_Spreadsheet.xlsx", b"PK\x03\x04other")

            ctx = lf.get_session_context()
            pin = ctx.pin_displayed_file_results([p1, p2, p3, p4], source="search_files", query="pdfs", ts=5000.0, ttl_s=1800.0)

            with (
                patch.object(Path, "home", return_value=home),
                patch.object(win_tools, "everything_search", return_value={"ok": True, "results": []}),
            ):
                resolved_other = lf.resolve_local_file(
                    "Unrelated Spreadsheet",
                    downloads_dir=dl,
                    screenshot_dirs=[],
                    ctx=ctx,
                )
                self.assertTrue(resolved_other["ok"])
                self.assertEqual(Path(resolved_other["path"]), other.resolve())

                # Pinned 4-PDF list must remain intact and row 2 must still resolve to Beta_Invoice.pdf.
                displayed, expired, meta = ctx.get_displayed_file_results(now_ts=5050.0)
                self.assertFalse(expired)
                self.assertEqual(meta["list_id"], pin["list_id"])
                self.assertEqual([Path(it["path"]) for it in displayed], [p.resolve() for p in (p1, p2, p3, p4)])

                second = lf.resolve_file_reference("the second one", ctx=ctx, strict_unchanged=True, now_ts=5050.0)
                self.assertTrue(second["ok"])
                self.assertEqual(second["index"], 2)
                self.assertEqual(Path(second["path"]), p2.resolve())


class TestSensitivePathGuards(unittest.TestCase):
    def test_refuses_sensitive_files_and_everything_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / ".config" / "gideon"
            cfg_dir.mkdir(parents=True)
            gemini_keys = cfg_dir / "gemini_keys.txt"
            gemini_keys.write_text("AIzaSySECRETKEY1234567890", encoding="utf-8")
            gideon_env = cfg_dir / "gideon.env"
            gideon_env.write_text("GROQ_API_KEY=gsk_secret", encoding="utf-8")
            wa_sess = root / "AppData" / "Local" / "gideon-win" / "whatsapp_session"
            wa_sess.mkdir(parents=True)
            creds = wa_sess / "creds.json"
            creds.write_text('{"registered": true}', encoding="utf-8")

            for secret_path in (gemini_keys, gideon_env, creds):
                self.assertTrue(lf.is_denied_sensitive_path(secret_path), msg=str(secret_path))
                r_read = lf.read_local_document_text(str(secret_path))
                self.assertFalse(r_read["ok"], msg=str(secret_path))
                self.assertEqual(r_read["status"], "access_denied")
                r_open = lf.open_local_file(str(secret_path), action="open")
                self.assertFalse(r_open["ok"], msg=str(secret_path))
                self.assertTrue(r_open.get("blocked"))

            # Everything fallback must also drop sensitive results
            with patch.object(
                win_tools,
                "everything_search",
                return_value={"ok": True, "results": [{"path": str(gemini_keys)}, {"path": str(creds)}]},
            ):
                found = lf.find_local_files("gemini_keys", use_everything=True)
                self.assertFalse(found["ok"])
                self.assertEqual(found["results"], [])


if __name__ == "__main__":
    unittest.main()
