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


if __name__ == "__main__":
    unittest.main()
