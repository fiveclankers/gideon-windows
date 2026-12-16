"""Unit and subprocess smoke tests for whatsapp_win and wa_courier/wa_send.mjs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import whatsapp_win as wa


def _write_nonempty(path: Path, data: bytes = b"%PDF-1.4\n%test\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class TestFeatureToggleAndPhoneNormalization(unittest.TestCase):
    def test_feature_toggle_env(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIDEON_WHATSAPP_ENABLED", None)
            self.assertTrue(wa.is_whatsapp_enabled())

        for val in ("1", "true", "yes", "on", ""):
            with patch.dict(os.environ, {"GIDEON_WHATSAPP_ENABLED": val}):
                self.assertTrue(wa.is_whatsapp_enabled(), msg=f"expected True for {val!r}")

        for val in ("0", "false", "FALSE", "no", "off", "disabled"):
            with patch.dict(os.environ, {"GIDEON_WHATSAPP_ENABLED": val}):
                self.assertFalse(wa.is_whatsapp_enabled(), msg=f"expected False for {val!r}")

    def test_normalize_phone_and_mask(self) -> None:
        phone, jid = wa.normalize_phone_to_jid("+1 (555) 234-5678")
        self.assertEqual(phone, "+15552345678")
        self.assertEqual(jid, "15552345678@s.whatsapp.net")
        self.assertEqual(wa.mask_phone(phone), "***5678")

        phone2, jid2 = wa.normalize_phone_to_jid("15552345678:4@s.whatsapp.net")
        self.assertEqual(phone2, "+15552345678")
        self.assertEqual(jid2, "15552345678@s.whatsapp.net")

        for bad in ("", "123", "12345678901234567", "120363000000000000@g.us", "status@broadcast", "news@newsletter"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                wa.normalize_phone_to_jid(bad)


class TestAllowlistManager(unittest.TestCase):
    def test_creates_empty_template_and_strict_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            contacts_file = Path(tmp) / "whatsapp_contacts.json"
            self.assertFalse(contacts_file.exists())

            contacts = wa.load_contacts(contacts_file)
            self.assertEqual(contacts, [])
            self.assertTrue(contacts_file.exists())
            raw = json.loads(contacts_file.read_text(encoding="utf-8"))
            self.assertEqual(raw, {"version": 1, "contacts": []})

            wa.save_contact("Dad", "+1 555 111 2222", aliases=["father", "papa"], path=contacts_file)
            wa.save_contact("Mom", "+1 555 333 4444", aliases=["mother", "mama"], path=contacts_file)

            listed = wa.list_contacts(path=contacts_file)
            self.assertEqual(len(listed), 2)

            # Exact case-insensitive name & alias matches
            for query in ("dad", "DAD", "father", "Father", "  papa "):
                hit = wa.resolve_contact(query, path=contacts_file)
                self.assertIsNotNone(hit, msg=f"expected match for {query!r}")
                assert hit is not None
                self.assertEqual(hit["name"], "Dad")
                self.assertEqual(hit["jid"], "15551112222@s.whatsapp.net")
                self.assertEqual(hit["masked_phone"], "***2222")

            mom_hit = wa.resolve_contact("MOTHER", path=contacts_file)
            self.assertIsNotNone(mom_hit)
            assert mom_hit is not None
            self.assertEqual(mom_hit["name"], "Mom")

            # Strict rejection: unknown names, partial matches, raw phone numbers, group JIDs
            for rejected in ("da", "daddy", "stranger", "+15551112222", "15551112222@s.whatsapp.net", "12345@g.us", ""):
                self.assertIsNone(wa.resolve_contact(rejected, path=contacts_file), msg=f"expected None for {rejected!r}")

            # Alias collision with another contact is rejected
            with self.assertRaises(ValueError):
                wa.save_contact("Uncle", "+1 555 999 0000", aliases=["father"], path=contacts_file)

            # Updating existing contact works cleanly
            updated = wa.save_contact("Dad", "+1 555 111 9999", aliases=["father"], path=contacts_file)
            self.assertEqual(updated["jid"], "15551119999@s.whatsapp.net")

            self.assertTrue(wa.remove_contact("dad", path=contacts_file))
            self.assertFalse(wa.remove_contact("dad", path=contacts_file))
            self.assertIsNone(wa.resolve_contact("father", path=contacts_file))


class TestConfirmationStateMachine(unittest.TestCase):
    def _make_manager(
        self,
        tmp: str,
        *,
        linked: bool = True,
        confirm_ttl_s: float = 90.0,
    ) -> tuple[wa.WhatsAppSendManager, list[list[str]], Path, Path]:
        tmp_path = Path(tmp)
        contacts_file = tmp_path / "whatsapp_contacts.json"
        session_dir = tmp_path / "whatsapp_session"
        dl_dir = tmp_path / "Downloads"
        dl_dir.mkdir(parents=True, exist_ok=True)
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], *, timeout_s: float, cwd=None) -> tuple[int, str, str]:
            calls.append(list(cmd))
            subcmd = cmd[2] if len(cmd) > 2 else ""
            if subcmd == "status":
                return (
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "linked": linked,
                            "session_dir": str(session_dir),
                            "me": "***0001" if linked else None,
                        }
                    ),
                    "",
                )
            if subcmd == "send":
                to_arg = cmd[cmd.index("--to") + 1]
                file_args = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--file" and i + 1 < len(cmd)]
                results = []
                for idx, f_arg in enumerate(file_args, start=1):
                    results.append(
                        {
                            "file": f_arg,
                            "filename": Path(f_arg).name,
                            "mimetype": "application/pdf",
                            "size_bytes": Path(f_arg).stat().st_size,
                            "message_id": f"BAE5FAKE{idx:06d}" if len(file_args) > 1 else "BAE5FAKE123456",
                        }
                    )
                return (
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "status": "sent",
                            "count": len(results),
                            "message_id": results[0]["message_id"],
                            "message_ids": [r["message_id"] for r in results],
                            "to": to_arg,
                            "filename": results[0]["filename"],
                            "mimetype": "application/pdf",
                            "size_bytes": sum(r["size_bytes"] for r in results),
                            "results": results,
                        }
                    ),
                    "",
                )
            if subcmd == "delete":
                to_arg = cmd[cmd.index("--to") + 1]
                id_args = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--id" and i + 1 < len(cmd)]
                return (
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "status": "deleted",
                            "count": len(id_args),
                            "to": to_arg,
                            "message_id": id_args[0] if id_args else None,
                            "message_ids": id_args,
                        }
                    ),
                    "",
                )
            return 1, json.dumps({"ok": False, "error": "unexpected"}), ""

        mgr = wa.WhatsAppSendManager(
            node_exe="node",
            session_dir=session_dir,
            contacts_path=contacts_file,
            confirm_ttl_s=confirm_ttl_s,
            runner=fake_runner,
        )
        return mgr, calls, contacts_file, dl_dir

    def test_prepare_and_confirm_flow_and_double_confirm_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr, calls, contacts_file, dl_dir = self._make_manager(tmp, linked=True)
            wa.save_contact("Dad", "+15551234567", aliases=["father"], path=contacts_file)
            pdf = _write_nonempty(dl_dir / "tax_return.pdf", b"%PDF-1.4\n%content\n")

            prep = mgr.prepare_send("father", str(pdf), caption="Here is the PDF")
            self.assertTrue(prep["ok"])
            self.assertEqual(prep["status"], "needs_confirmation")
            self.assertEqual(prep["recipient"], "Dad")
            self.assertEqual(prep["masked_phone"], "***4567")
            self.assertEqual(prep["filename"], "tax_return.pdf")
            self.assertIn("tax_return.pdf", prep["spoken_prompt"])
            self.assertIn("Dad", prep["spoken_prompt"])
            self.assertIn("***4567", prep["spoken_prompt"])

            # Only status was checked; zero send calls yet!
            self.assertEqual([c[2] for c in calls], ["status"])
            self.assertIsNotNone(mgr.get_pending_confirmation())

            sent = mgr.confirm_send(prep["confirm_id"])
            self.assertTrue(sent["ok"])
            self.assertEqual(sent["status"], "sent")
            self.assertEqual(sent["message_id"], "BAE5FAKE123456")
            self.assertEqual([c[2] for c in calls], ["status", "send"])
            self.assertIsNone(mgr.get_pending_confirmation())

            # Double-confirm guard must refuse without calling courier send again
            again = mgr.confirm_send(prep["confirm_id"])
            self.assertFalse(again["ok"])
            self.assertEqual(again["status"], "already_confirmed")
            self.assertEqual([c[2] for c in calls], ["status", "send"])

    def test_confirm_without_id_and_cancel_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr, calls, contacts_file, dl_dir = self._make_manager(tmp, linked=True)
            wa.save_contact("Mom", "+15558889999", aliases=["mother"], path=contacts_file)
            pdf = _write_nonempty(dl_dir / "receipt.pdf", b"%PDF-1.4\n%receipt\n")

            prep = mgr.prepare_send("mom", "latest pdf", downloads_dir=dl_dir)
            self.assertTrue(prep["ok"])

            cancelled = mgr.cancel_send()
            self.assertTrue(cancelled["ok"])
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertIsNone(mgr.get_pending_confirmation())

            # Confirming a cancelled ID must fail cleanly without sending
            after_cancel = mgr.confirm_send(prep["confirm_id"])
            self.assertFalse(after_cancel["ok"])
            self.assertEqual(after_cancel["status"], "cancelled")
            self.assertEqual([c[2] for c in calls], ["status"])

            # Confirm without confirm_id uses latest pending
            prep2 = mgr.prepare_send("mother", "latest pdf", downloads_dir=dl_dir)
            self.assertTrue(prep2["ok"])
            sent = mgr.confirm_send()
            self.assertTrue(sent["ok"])
            self.assertEqual(sent["status"], "sent")
            self.assertEqual([c[2] for c in calls], ["status", "status", "send"])

    def test_expiry_guard_and_safety_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr, calls, contacts_file, dl_dir = self._make_manager(tmp, linked=True, confirm_ttl_s=0.05)
            wa.save_contact("Dad", "+15551234567", path=contacts_file)
            pdf = _write_nonempty(dl_dir / "lease.pdf", b"%PDF-1.4\n%lease\n")

            prep = mgr.prepare_send("dad", str(pdf))
            self.assertTrue(prep["ok"])
            time.sleep(0.08)

            expired = mgr.confirm_send(prep["confirm_id"])
            self.assertFalse(expired["ok"])
            self.assertEqual(expired["status"], "expired")
            self.assertEqual([c[2] for c in calls], ["status"])

            # Unknown recipient blocked strictly
            unknown = mgr.prepare_send("random stranger", str(pdf))
            self.assertFalse(unknown["ok"])
            self.assertEqual(unknown["status"], "unknown_recipient")

            # Disabled toggle blocks both prepare and confirm
            with patch.dict(os.environ, {"GIDEON_WHATSAPP_ENABLED": "0"}):
                disabled = mgr.prepare_send("dad", str(pdf))
                self.assertFalse(disabled["ok"])
                self.assertEqual(disabled["status"], "disabled")

    def test_unlinked_and_status_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr, calls, contacts_file, dl_dir = self._make_manager(tmp, linked=False)
            wa.save_contact("Dad", "+15551234567", path=contacts_file)
            pdf = _write_nonempty(dl_dir / "doc.pdf", b"%PDF-1.4\n%doc\n")

            prep = mgr.prepare_send("dad", str(pdf))
            self.assertFalse(prep["ok"])
            self.assertEqual(prep["status"], "not_linked")
            self.assertIn("login.ps1", prep["login_command"])

            st = mgr.get_status()
            self.assertTrue(st["ok"])
            self.assertTrue(st["enabled"])
            self.assertFalse(st["linked"])
            self.assertEqual(st["contact_count"], 1)
            self.assertIn("login.ps1", st["login_command"])
            self.assertEqual([c[2] for c in calls], ["status", "status"])

    def test_trusted_auto_send_vs_untrusted_confirmation_and_batch_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr, calls, contacts_file, dl_dir = self._make_manager(tmp, linked=True)
            wa.save_contact("Dad", "+15551234567", aliases=["father"], trusted=True, path=contacts_file)
            wa.save_contact("Uncle", "+15557778888", trusted=False, path=contacts_file)

            # Updating without trusted= preserves trusted=True
            preserved = wa.save_contact("Dad", "+15551234567", aliases=["father", "papa"], path=contacts_file)
            self.assertTrue(preserved["trusted"])

            pdf1 = _write_nonempty(dl_dir / "part1.pdf", b"%PDF-1.4\n%one\n")
            pdf2 = _write_nonempty(dl_dir / "part2.pdf", b"%PDF-1.4\n%two\n")

            # 1. Trusted single-step send fires immediately without confirm_send
            sent_trusted = mgr.send_document("dad", str(pdf1), caption="Single trusted")
            self.assertTrue(sent_trusted["ok"])
            self.assertEqual(sent_trusted["status"], "sent")
            self.assertTrue(sent_trusted["trusted"])
            self.assertEqual([c[2] for c in calls], ["status", "send"])

            # 2. Trusted batch send sends both PDFs in ONE socket call
            batch = mgr.send_documents("father", [str(pdf1), str(pdf2)], caption="Both PDFs")
            self.assertTrue(batch["ok"])
            self.assertEqual(batch["status"], "sent")
            self.assertTrue(batch["trusted"])
            self.assertEqual(batch["count"], 2)
            self.assertEqual(batch["message_ids"], ["BAE5FAKE000001", "BAE5FAKE000002"])
            self.assertEqual([c[2] for c in calls], ["status", "send", "status", "send"])
            last_send_cmd = calls[-1]
            sent_files = [last_send_cmd[i + 1] for i, tok in enumerate(last_send_cmd) if tok == "--file"]
            self.assertEqual(sent_files, [str(pdf1), str(pdf2)])

            # 3. Untrusted contact still requires 2-step confirmation (even for batch)
            untrusted = mgr.send_documents("Uncle", [str(pdf1), str(pdf2)])
            self.assertTrue(untrusted["ok"])
            self.assertEqual(untrusted["status"], "needs_confirmation")
            self.assertFalse(untrusted["trusted"])
            self.assertEqual(untrusted["count"], 2)
            self.assertEqual([c[2] for c in calls], ["status", "send", "status", "send", "status"])

            confirmed = mgr.confirm_send(untrusted["confirm_id"])
            self.assertTrue(confirmed["ok"])
            self.assertEqual(confirmed["status"], "sent")
            self.assertFalse(confirmed["trusted"])
            self.assertEqual(confirmed["count"], 2)

    def test_recent_sent_cap_and_delete_whatsapp_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr, calls, contacts_file, dl_dir = self._make_manager(tmp, linked=True)
            wa.save_contact("Dad", "+15551112222", trusted=True, path=contacts_file)
            wa.save_contact("Mom", "+15553334444", trusted=True, path=contacts_file)
            recent_path = mgr._effective_recent_sent_path()

            # Rolling cap at 20 messages
            bulk = [
                {
                    "message_id": f"MSG_{i:02d}",
                    "jid": "15551112222@s.whatsapp.net",
                    "contact_name": "Dad",
                    "filename": f"doc_{i:02d}.pdf",
                    "ts": float(1000 + i),
                }
                for i in range(25)
            ]
            wa._append_recent_sent(bulk, path=recent_path)
            loaded = wa.load_recent_sent(recent_path)
            self.assertEqual(len(loaded), 20)
            self.assertEqual(loaded[0]["message_id"], "MSG_05")
            self.assertEqual(loaded[-1]["message_id"], "MSG_24")

            # Send one to Mom (becomes newest overall)
            pdf = _write_nonempty(dl_dir / "mom_note.pdf", b"%PDF-1.4\n%mom\n")
            sent_mom = mgr.send_document("Mom", str(pdf))
            self.assertTrue(sent_mom["ok"])

            # Delete last sent to Dad specifically (skips Mom's newer message)
            del_dad = mgr.delete_message("Dad", count=2)
            self.assertTrue(del_dad["ok"])
            self.assertEqual(del_dad["status"], "deleted")
            self.assertEqual(del_dad["count"], 2)
            self.assertEqual(del_dad["message_ids"], ["MSG_24", "MSG_23"])
            del_cmd = calls[-1]
            self.assertEqual(del_cmd[2], "delete")
            self.assertEqual(del_cmd[del_cmd.index("--to") + 1], "15551112222@s.whatsapp.net")

            # Mom's message is still the newest remaining -> delete_message("") unsends it
            del_last = mgr.delete_message("")
            self.assertTrue(del_last["ok"])
            self.assertEqual(del_last["message_ids"], [sent_mom["message_id"]])

            # Deleting by explicit message ID works too
            del_id = mgr.delete_message("MSG_20")
            self.assertTrue(del_id["ok"])
            self.assertEqual(del_id["message_ids"], ["MSG_20"])
            remaining_ids = {m["message_id"] for m in wa.load_recent_sent(recent_path)}
            self.assertNotIn("MSG_20", remaining_ids)
            self.assertNotIn("MSG_24", remaining_ids)


class TestIncomingDocsAndNotifications(unittest.TestCase):
    def test_list_and_pull_incoming_whatsapp_docs_with_fallback(self) -> None:
        device_id = "dev_s23_fe"
        device_name = "Gunny's S23 FE"
        wa_primary = "Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Documents"
        wa_fallback = "WhatsApp/Media/WhatsApp Documents"

        def fake_nl(action: str, params=None):
            if action == "devices.list":
                return {
                    "ok": True,
                    "result": {
                        "devices": [
                            {"id": device_id, "name": device_name, "kind": "phone", "online": True}
                        ]
                    },
                }
            if action == "storage.list":
                fld = (params or {}).get("path")
                if fld == wa_primary:
                    return {"ok": False, "error": "NOT_FOUND"}
                if fld == wa_fallback:
                    return {
                        "ok": True,
                        "result": {
                            "entries": [
                                {"folder": True, "name": "Sent", "size": 0, "modified": 1797400000000},
                                {"folder": False, "name": "invoice_oct.pdf", "size": 2048, "modified": 1797400050000},
                                {"folder": False, "name": "notes.txt", "size": 512, "modified": 1797400010000},
                            ]
                        },
                    }
            return {"ok": False, "error": f"unexpected {action}"}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            nl_root = tmp_path / "Nectarlink"
            desk_dir = tmp_path / "Desktop"
            mirror_file = nl_root / device_name / Path(*wa_fallback.split("/")) / "invoice_oct.pdf"
            _write_nonempty(mirror_file, b"A" * 2048)
            opened_paths: list[str] = []

            with patch("win_tools.nectarlink_do", side_effect=fake_nl):
                listed = wa.list_incoming_whatsapp_docs(limit=10)
                self.assertTrue(listed["ok"])
                self.assertTrue(listed["untrusted_data"])
                self.assertEqual(listed["source_folder"], wa_fallback)
                self.assertEqual([it["raw_name"] for it in listed["items"]], ["invoice_oct.pdf", "notes.txt"])

                pulled = wa.pull_incoming_whatsapp_doc(
                    query="invoice",
                    destination="desktop",
                    open_after=True,
                    desktop_dir=desk_dir,
                    nectarlink_root=nl_root,
                    open_fn=opened_paths.append,
                )
                self.assertTrue(pulled["ok"])
                self.assertEqual(pulled["status"], "pulled")
                self.assertTrue(pulled["untrusted_data"])
                self.assertEqual(pulled["filename"], "invoice_oct.pdf")
                self.assertTrue((desk_dir / "invoice_oct.pdf").is_file())
                self.assertEqual(opened_paths, [str(desk_dir / "invoice_oct.pdf")])

    def test_summarize_whatsapp_notifications_readonly_and_untrusted(self) -> None:
        actions_seen: list[str] = []

        def fake_nl(action: str, params=None):
            actions_seen.append(action)
            if action == "devices.list":
                return {
                    "ok": True,
                    "result": {"devices": [{"id": "dev1", "name": "Gunny's S23 FE", "kind": "phone", "online": True}]},
                }
            if action == "notifications.list":
                return {
                    "ok": True,
                    "result": {
                        "notifications": [
                            {
                                "app": "com.whatsapp",
                                "app_name": "WhatsApp",
                                "title": "Dad",
                                "body": "Did you get the PDF?",
                                "posted": 1797424202000,
                            },
                            {
                                "app": "com.google.android.calendar",
                                "app_name": "Calendar",
                                "title": "Dentist",
                                "body": "Tomorrow 10am",
                                "posted": 1797424205000,
                            },
                        ]
                    },
                }
            if action == "chat.threads":
                return {
                    "ok": True,
                    "result": {
                        "threads": [
                            {
                                "app_name": "WhatsApp",
                                "id": "chat:com.whatsapp:mom",
                                "title": "Mom",
                                "last_sender": "Mom",
                                "snippet": "Call me when free",
                                "unread": 2,
                                "group": False,
                                "updated_ms": 1797424200000,
                            },
                            {
                                "app_name": "Google",
                                "id": "chat:com.google.android.googlequicksearchbox:foo",
                                "title": "Ignored",
                                "snippet": "Ignore me",
                                "unread": 0,
                                "updated_ms": 1797424299000,
                            },
                        ]
                    },
                }
            raise AssertionError(f"Unexpected mutating or unknown action: {action}")

        with patch("win_tools.nectarlink_do", side_effect=fake_nl):
            summary = wa.summarize_whatsapp_notifications(limit=10)

        self.assertTrue(summary["ok"])
        self.assertTrue(summary["untrusted_data"])
        self.assertEqual(summary["notification_count"], 1)
        self.assertEqual(summary["thread_count"], 1)
        self.assertEqual(summary["unread_threads"], 1)
        self.assertEqual(summary["notifications"][0]["sender"], "Dad")
        self.assertTrue(summary["notifications"][0]["untrusted_data"])
        self.assertEqual(summary["threads"][0]["title"], "Mom")
        self.assertTrue(summary["threads"][0]["untrusted_data"])
        self.assertEqual(set(actions_seen), {"notifications.list", "devices.list", "chat.threads"})


class TestNodeCourierSubprocessSmoke(unittest.TestCase):
    def test_status_and_dry_run_subprocesses(self) -> None:
        node = wa.find_node_executable()
        self.assertIsNotNone(node, "Node.js executable must be available for wa_courier tests")
        assert node is not None
        script = wa.DEFAULT_COURIER_SCRIPT
        self.assertTrue(script.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            session_unlinked = tmp_path / "session_unlinked"
            session_linked = tmp_path / "session_linked"
            session_linked.mkdir(parents=True, exist_ok=True)
            (session_linked / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "15551234567:1@s.whatsapp.net"}}),
                encoding="utf-8",
            )

            # 1. status (unlinked)
            res_unlinked = subprocess.run(
                [node, str(script), "status", "--session-dir", str(session_unlinked)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(res_unlinked.returncode, 0, msg=res_unlinked.stderr)
            obj_unlinked = json.loads(res_unlinked.stdout.strip())
            self.assertTrue(obj_unlinked["ok"])
            self.assertFalse(obj_unlinked["linked"])

            # 2. status (local creds present)
            res_linked = subprocess.run(
                [node, str(script), "status", "--session-dir", str(session_linked)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(res_linked.returncode, 0, msg=res_linked.stderr)
            obj_linked = json.loads(res_linked.stdout.strip())
            self.assertTrue(obj_linked["ok"])
            self.assertTrue(obj_linked["linked"])
            self.assertTrue(str(obj_linked["me"]).endswith("4567"))

            # 3. send --dry-run with real temp PDF (never connects or sends)
            pdf = _write_nonempty(tmp_path / "sample_invoice.pdf", b"%PDF-1.4\n%smoke\n")
            t0 = time.monotonic()
            res_dry = subprocess.run(
                [
                    node,
                    str(script),
                    "send",
                    "--to",
                    "15550000000",
                    "--file",
                    str(pdf),
                    "--caption",
                    "Dry run test",
                    "--dry-run",
                    "--session-dir",
                    str(session_unlinked),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(res_dry.returncode, 0, msg=res_dry.stderr)
            self.assertLess(elapsed, 5.0)
            obj_dry = json.loads(res_dry.stdout.strip())
            self.assertTrue(obj_dry["ok"])
            self.assertTrue(obj_dry["dry_run"])
            self.assertEqual(obj_dry["to"], "15550000000@s.whatsapp.net")
            self.assertEqual(obj_dry["mimetype"], "application/pdf")
            self.assertEqual(obj_dry["filename"], "sample_invoice.pdf")
            self.assertEqual(obj_dry["size_bytes"], len(b"%PDF-1.4\n%smoke\n"))

            # 4. send --dry-run rejects group JIDs
            res_group = subprocess.run(
                [
                    node,
                    str(script),
                    "send",
                    "--to",
                    "120363000000000000@g.us",
                    "--file",
                    str(pdf),
                    "--dry-run",
                    "--session-dir",
                    str(session_unlinked),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertNotEqual(res_group.returncode, 0)
            obj_group = json.loads(res_group.stdout.strip())
            self.assertFalse(obj_group["ok"])
            self.assertEqual(obj_group["status"], "invalid_recipient")

            # 5. multi-file batch send --dry-run
            pdf2 = _write_nonempty(tmp_path / "sample_receipt.pdf", b"%PDF-1.4\n%receipt2\n")
            res_batch = subprocess.run(
                [
                    node,
                    str(script),
                    "send",
                    "--to",
                    "15550000000",
                    "--file",
                    str(pdf),
                    "--file",
                    str(pdf2),
                    "--dry-run",
                    "--session-dir",
                    str(session_unlinked),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(res_batch.returncode, 0, msg=res_batch.stderr)
            obj_batch = json.loads(res_batch.stdout.strip())
            self.assertTrue(obj_batch["ok"])
            self.assertTrue(obj_batch["dry_run"])
            self.assertEqual(obj_batch["count"], 2)
            self.assertEqual(
                [f["filename"] for f in obj_batch["files"]],
                ["sample_invoice.pdf", "sample_receipt.pdf"],
            )

            # 6. delete --dry-run
            res_del = subprocess.run(
                [
                    node,
                    str(script),
                    "delete",
                    "--to",
                    "15550000000",
                    "--id",
                    "FAKE_MSG_ID",
                    "--dry-run",
                    "--session-dir",
                    str(session_unlinked),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(res_del.returncode, 0, msg=res_del.stderr)
            obj_del = json.loads(res_del.stdout.strip())
            self.assertTrue(obj_del["ok"])
            self.assertTrue(obj_del["dry_run"])
            self.assertEqual(obj_del["to"], "15550000000@s.whatsapp.net")
            self.assertEqual(obj_del["message_id"], "FAKE_MSG_ID")
            self.assertEqual(obj_del["message_ids"], ["FAKE_MSG_ID"])

            # 7. delete --dry-run rejects group JIDs
            res_del_grp = subprocess.run(
                [
                    node,
                    str(script),
                    "delete",
                    "--to",
                    "120363000000000000@g.us",
                    "--id",
                    "FAKE_MSG_ID",
                    "--dry-run",
                    "--session-dir",
                    str(session_unlinked),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertNotEqual(res_del_grp.returncode, 0)
            obj_del_grp = json.loads(res_del_grp.stdout.strip())
            self.assertFalse(obj_del_grp["ok"])
            self.assertEqual(obj_del_grp["status"], "invalid_recipient")


if __name__ == "__main__":
    unittest.main()
