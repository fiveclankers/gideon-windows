"""Unit and subprocess smoke tests for whatsapp_win and wa_courier/wa_send.mjs."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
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
        session_dir.mkdir(parents=True, exist_ok=True)
        if linked:
            (session_dir / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "15550000001:1@s.whatsapp.net"}}),
                encoding="utf-8",
            )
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

            # Zero Node subprocesses yet (0ms Python preflight, no send until confirm)!
            self.assertEqual(calls, [])
            self.assertIsNotNone(mgr.get_pending_confirmation())

            sent = mgr.confirm_send(prep["confirm_id"])
            self.assertTrue(sent["ok"])
            self.assertEqual(sent["status"], "sent")
            self.assertEqual(sent["message_id"], "BAE5FAKE123456")
            self.assertEqual([c[2] for c in calls], ["send"])
            self.assertIsNone(mgr.get_pending_confirmation())

            # Double-confirm guard must refuse without calling courier send again
            again = mgr.confirm_send(prep["confirm_id"])
            self.assertFalse(again["ok"])
            self.assertEqual(again["status"], "already_confirmed")
            self.assertEqual([c[2] for c in calls], ["send"])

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
            self.assertEqual(calls, [])

            # Confirm without confirm_id uses latest pending
            prep2 = mgr.prepare_send("mother", "latest pdf", downloads_dir=dl_dir)
            self.assertTrue(prep2["ok"])
            sent = mgr.confirm_send()
            self.assertTrue(sent["ok"])
            self.assertEqual(sent["status"], "sent")
            self.assertEqual([c[2] for c in calls], ["send"])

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
            self.assertEqual(calls, [])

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
            # 0ms Python creds.json preflight must NOT spawn Node subprocesses
            self.assertEqual(calls, [])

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
            self.assertEqual([c[2] for c in calls], ["send"])

            # 2. Trusted batch send sends both PDFs in ONE socket call
            batch = mgr.send_documents("father", [str(pdf1), str(pdf2)], caption="Both PDFs")
            self.assertTrue(batch["ok"])
            self.assertEqual(batch["status"], "sent")
            self.assertTrue(batch["trusted"])
            self.assertEqual(batch["count"], 2)
            self.assertEqual(batch["message_ids"], ["BAE5FAKE000001", "BAE5FAKE000002"])
            self.assertEqual([c[2] for c in calls], ["send", "send"])
            last_send_cmd = calls[-1]
            sent_files = [last_send_cmd[i + 1] for i, tok in enumerate(last_send_cmd) if tok == "--file"]
            self.assertEqual(sent_files, [str(pdf1), str(pdf2)])

            # 3. Untrusted contact still requires 2-step confirmation (even for batch)
            untrusted = mgr.send_documents("Uncle", [str(pdf1), str(pdf2)])
            self.assertTrue(untrusted["ok"])
            self.assertEqual(untrusted["status"], "needs_confirmation")
            self.assertFalse(untrusted["trusted"])
            self.assertEqual(untrusted["count"], 2)
            self.assertEqual([c[2] for c in calls], ["send", "send"])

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

            # Delete last 2 sent to Dad specifically -> stages immutable confirmation token
            del_stage = mgr.delete_message("Dad", count=2, turn_id="t1")
            self.assertTrue(del_stage["ok"])
            self.assertEqual(del_stage["status"], "needs_confirmation")
            self.assertEqual(del_stage["count"], 2)
            self.assertEqual([t["message_id"] for t in del_stage["targets"]], ["MSG_24", "MSG_23"])
            self.assertEqual([c[2] for c in calls if c[2] == "delete"], [])

            del_dad = mgr.delete_message(action="confirm", confirm_id=del_stage["confirm_id"], turn_id="t2")
            self.assertTrue(del_dad["ok"])
            self.assertEqual(del_dad["status"], "deleted")
            self.assertEqual(del_dad["count"], 2)
            self.assertEqual(del_dad["deleted_count"], 2)
            self.assertEqual(del_dad["deleted_ids"], ["MSG_24", "MSG_23"])
            self.assertEqual(del_dad["failed_ids"], [])
            del_cmd = calls[-1]
            self.assertEqual(del_cmd[2], "delete")
            self.assertEqual(del_cmd[del_cmd.index("--to") + 1], "15551112222@s.whatsapp.net")

            # Mom's message is still the newest remaining -> blind delete_message("") stages confirmation
            blind_stage = mgr.delete_message("", turn_id="t3")
            self.assertTrue(blind_stage["ok"])
            self.assertEqual(blind_stage["status"], "needs_confirmation")
            self.assertEqual([t["message_id"] for t in blind_stage["targets"]], [sent_mom["message_id"]])
            del_last = mgr.delete_message(action="confirm", confirm_id=blind_stage["confirm_id"], turn_id="t4")
            self.assertTrue(del_last["ok"])
            self.assertEqual(del_last["message_ids"], [sent_mom["message_id"]])

            # Deleting by explicit single message ID executes directly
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
            unlinked_sess = tmp_path / "wa_session_unlinked"
            mirror_file = nl_root / device_name / Path(*wa_fallback.split("/")) / "invoice_oct.pdf"
            _write_nonempty(mirror_file, b"A" * 2048)
            opened_paths: list[str] = []

            with (
                patch.dict(
                    os.environ,
                    {
                        "GIDEON_WA_SESSION_DIR": str(unlinked_sess),
                        "GIDEON_WA_CACHE_PATH": str(tmp_path / "wa_cache.json"),
                    },
                ),
                patch("win_tools.nectarlink_do", side_effect=fake_nl),
            ):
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
            if action == "notifications.history":
                return {
                    "ok": True,
                    "result": {
                        "notifications": [
                            {
                                "app": "com.beeper.android",
                                "app_name": "Beeper",
                                "title": "Sinh",
                                "body": "Check Beeper",
                                "posted": 1797424201000,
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
                                "app_name": "Beeper",
                                "id": "chat:com.beeper.android:work",
                                "title": "Work",
                                "last_sender": "Alex",
                                "snippet": "",
                                "unread": 1,
                                "group": False,
                                "updated_ms": 1797424190000,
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
            if action == "chat.messages":
                tid = (params or {}).get("thread")
                if tid == "chat:com.beeper.android:work":
                    return {
                        "ok": True,
                        "result": {
                            "messages": [
                                {"from": "Alex", "text": "Sent the deck", "time_ms": 1797424195000}
                            ]
                        },
                    }
                return {"ok": True, "result": {"messages": []}}
            raise AssertionError(f"Unexpected mutating or unknown action: {action}")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                patch.dict(
                    os.environ,
                    {
                        "GIDEON_WA_SESSION_DIR": str(tmp_path / "wa_unlinked"),
                        "GIDEON_WA_CACHE_PATH": str(tmp_path / "wa_cache.json"),
                    },
                ),
                patch("win_tools.nectarlink_do", side_effect=fake_nl),
            ):
                summary = wa.summarize_whatsapp_notifications(limit=10)

        self.assertTrue(summary["ok"])
        self.assertTrue(summary["untrusted_data"])
        self.assertEqual(summary["notification_count"], 2)
        self.assertEqual(summary["thread_count"], 2)
        self.assertEqual(summary["unread_threads"], 2)
        self.assertEqual(summary["notifications"][0]["sender"], "Dad")
        self.assertEqual(summary["notifications"][1]["app_name"], "Beeper")
        self.assertTrue(summary["notifications"][0]["untrusted_data"])
        self.assertEqual(summary["threads"][0]["title"], "Mom")
        self.assertEqual(summary["threads"][1]["snippet"], "Sent the deck")
        self.assertTrue(summary["threads"][0]["untrusted_data"])
        self.assertEqual(
            set(actions_seen),
            {"notifications.list", "notifications.history", "devices.list", "chat.threads", "chat.messages"},
        )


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

            # 8. inbox --no-sync & pull-doc --dry-run against cached Baileys messages
            cache_file = tmp_path / "whatsapp_cache.json"
            cache_payload = {
                "version": 1,
                "updated_at": 1797426000,
                "contacts": {"919990609333@s.whatsapp.net": "Dad"},
                "messages": [
                    {
                        "id": "DOC_1",
                        "remoteJid": "919990609333@s.whatsapp.net",
                        "fromMe": False,
                        "senderName": "Dad",
                        "pushName": "Dad",
                        "timestamp": 1797426005,
                        "text": "Here is the tax return",
                        "hasDocument": True,
                        "mediaType": "document",
                        "fileName": "tax_2025.pdf",
                        "mimetype": "application/pdf",
                        "fileLength": 4096,
                        "rawMessage": {"key": {"id": "DOC_1", "remoteJid": "919990609333@s.whatsapp.net"}},
                    },
                    {
                        "id": "DOC_2",
                        "remoteJid": "919990609333@s.whatsapp.net",
                        "fromMe": True,
                        "senderName": "Me",
                        "pushName": "",
                        "timestamp": 1797426003,
                        "text": "",
                        "hasDocument": True,
                        "mediaType": "document",
                        "fileName": "sent_receipt.pdf",
                        "mimetype": "application/pdf",
                        "fileLength": 2048,
                        "rawMessage": {"key": {"id": "DOC_2", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": True}},
                    },
                    {
                        "id": "TXT_1",
                        "remoteJid": "15550000000@s.whatsapp.net",
                        "fromMe": False,
                        "senderName": "Friend",
                        "pushName": "Friend",
                        "timestamp": 1797426004,
                        "text": "Yo",
                        "hasDocument": False,
                        "mediaType": None,
                        "fileName": None,
                        "mimetype": None,
                        "fileLength": 0,
                        "rawMessage": None,
                    },
                ],
            }
            cache_file.write_text(json.dumps(cache_payload), encoding="utf-8")

            res_inbox = subprocess.run(
                [
                    node,
                    str(script),
                    "inbox",
                    "--no-sync",
                    "--from",
                    "919990609333@s.whatsapp.net",
                    "--docs-only",
                    "--direction",
                    "received",
                    "--cache-path",
                    str(cache_file),
                    "--session-dir",
                    str(session_unlinked),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(res_inbox.returncode, 0, msg=res_inbox.stderr)
            obj_inbox = json.loads(res_inbox.stdout.strip())
            self.assertTrue(obj_inbox["ok"])
            self.assertEqual(obj_inbox["count"], 1)
            self.assertEqual(obj_inbox["messages"][0]["fileName"], "tax_2025.pdf")
            self.assertEqual(obj_inbox["messages"][0]["direction"], "received")

            res_pull_ambig = subprocess.run(
                [
                    node,
                    str(script),
                    "pull-doc",
                    "--dry-run",
                    "--from",
                    "919990609333@s.whatsapp.net",
                    "--cache-path",
                    str(cache_file),
                    "--session-dir",
                    str(session_unlinked),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(res_pull_ambig.returncode, 0, msg=res_pull_ambig.stderr)
            obj_ambig = json.loads(res_pull_ambig.stdout.strip())
            self.assertFalse(obj_ambig["ok"])
            self.assertEqual(obj_ambig["status"], "ambiguous")
            self.assertEqual(len(obj_ambig["candidates"]), 2)

            res_pull_latest = subprocess.run(
                [
                    node,
                    str(script),
                    "pull-doc",
                    "--dry-run",
                    "--from",
                    "919990609333@s.whatsapp.net",
                    "--query",
                    "latest",
                    "--cache-path",
                    str(cache_file),
                    "--session-dir",
                    str(session_unlinked),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(res_pull_latest.returncode, 0, msg=res_pull_latest.stderr)
            obj_latest = json.loads(res_pull_latest.stdout.strip())
            self.assertTrue(obj_latest["ok"])
            self.assertEqual(obj_latest["candidate"]["fileName"], "tax_2025.pdf")


class TestBaileysPrimaryInboxAndPull(unittest.TestCase):
    def test_baileys_primary_summarize_list_and_pull_doc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sess_dir = tmp_path / "wa_sess"
            sess_dir.mkdir(parents=True, exist_ok=True)
            (sess_dir / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "15551234567:1@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            contacts_path = tmp_path / "whatsapp_contacts.json"
            wa.save_contact("Dad", "+919990609333", aliases=["father"], trusted=True, path=contacts_path)
            desk_dir = tmp_path / "Desktop"
            desk_dir.mkdir(parents=True, exist_ok=True)
            pulled_file = _write_nonempty(desk_dir / "tax_2025.pdf", b"%PDF-1.4\ntax")

            cmds_seen: list[list[str]] = []

            def fake_runner(cmd, *, timeout_s, cwd=None):
                cmds_seen.append(list(cmd))
                subcmd = cmd[2]
                if subcmd == "status":
                    return 0, json.dumps({"ok": True, "linked": True, "me": "****4567"}), ""
                if subcmd == "inbox":
                    return 0, json.dumps({
                        "ok": True,
                        "status": "ok",
                        "count": 1,
                        "total_matched": 1,
                        "messages": [
                            {
                                "id": "MSG_9",
                                "remoteJid": "919990609333@s.whatsapp.net",
                                "fromMe": False,
                                "direction": "received",
                                "senderName": "Dad",
                                "timestamp": 1797426005,
                                "text": "Here is the PDF",
                                "hasDocument": True,
                                "fileName": "tax_2025.pdf",
                                "mimetype": "application/pdf",
                                "fileLength": 4096,
                            }
                        ],
                    }), ""
                if subcmd == "pull-doc":
                    if "--query" not in cmd:
                        return 0, json.dumps({
                            "ok": False,
                            "status": "ambiguous",
                            "count": 2,
                            "candidates": [
                                {"id": "D1", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": False, "direction": "received", "senderName": "Dad", "timestamp": 1797426005, "fileName": "tax_2025.pdf", "fileLength": 4096},
                                {"id": "D2", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": True, "direction": "sent", "senderName": "Me", "timestamp": 1797426001, "fileName": "receipt.pdf", "fileLength": 1024},
                            ],
                        }), ""
                    return 0, json.dumps({
                        "ok": True,
                        "status": "pulled",
                        "path": str(pulled_file),
                        "filename": "tax_2025.pdf",
                        "size_bytes": pulled_file.stat().st_size,
                        "remoteJid": "919990609333@s.whatsapp.net",
                        "fromMe": False,
                        "direction": "received",
                        "senderName": "Dad",
                        "timestamp": 1797426005,
                    }), ""
                raise AssertionError(f"Unexpected cmd: {cmd}")

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_dir,
                contacts_path=contacts_path,
                cache_path=tmp_path / "wa_cache.json",
                runner=fake_runner,
            )

            with (
                patch.object(wa, "get_default_manager", return_value=mgr),
                patch.object(wa.phone_pull_win, "_set_last_pulled_path") as m_last_pulled,
            ):
                summ = wa.summarize_whatsapp_notifications(limit=5, from_contact="Dad")
                self.assertTrue(summ["ok"])
                self.assertEqual(summ["source"], "whatsapp_courier")
                self.assertTrue(summ["untrusted_data"])
                self.assertEqual(summ["messages"][0]["sender"], "Dad")
                self.assertTrue(any("--from" in c and "919990609333@s.whatsapp.net" in c for c in cmds_seen))

                listed = wa.list_incoming_whatsapp_docs(limit=5, query="sent to father")
                self.assertTrue(listed["ok"])
                self.assertEqual(listed["source"], "whatsapp_courier")
                self.assertEqual(listed["items"][0]["fileName"], "tax_2025.pdf")

                # Context-only query "father" strips filler words -> returns ambiguous candidates instead of dead-end error
                ambig = wa.pull_incoming_whatsapp_doc(query="father", desktop_dir=desk_dir)
                self.assertFalse(ambig["ok"])
                self.assertEqual(ambig["status"], "ambiguous")
                self.assertEqual(len(ambig["candidates"]), 2)

                # Explicit "latest" pulls directly & records last_pulled_path
                pulled = wa.pull_incoming_whatsapp_doc(query="latest from father", desktop_dir=desk_dir)
                self.assertTrue(pulled["ok"])
                self.assertEqual(pulled["status"], "pulled")
                self.assertEqual(pulled["filename"], "tax_2025.pdf")
                m_last_pulled.assert_called_once_with(pulled_file)


class TestWave1BHardening(unittest.TestCase):
    def test_indian_91_domestic_phone_normalization(self) -> None:
        # 10-digit Indian mobile numbers starting with 6-9 -> +91
        for raw_num, exp_digits in (
            ("9876543210", "919876543210"),
            ("98765-43210", "919876543210"),
            ("098765 43210", "919876543210"),
            ("6123456789", "916123456789"),
            ("7000111222", "917000111222"),
            ("8899776655", "918899776655"),
            ("0091 98765 43210", "919876543210"),
            ("+91 98765 43210", "919876543210"),
        ):
            phone, jid = wa.normalize_phone_to_jid(raw_num)
            self.assertEqual(phone, f"+{exp_digits}", msg=f"failed for {raw_num!r}")
            self.assertEqual(jid, f"{exp_digits}@s.whatsapp.net", msg=f"failed jid for {raw_num!r}")

        # Explicit foreign country codes & non-Indian numbers preserved cleanly
        for raw_num, exp_digits in (
            ("+1 (555) 234-5678", "15552345678"),
            ("+44 7911 123456", "447911123456"),
            ("00447911123456", "447911123456"),
            ("5552345678", "5552345678"),
        ):
            phone, jid = wa.normalize_phone_to_jid(raw_num)
            self.assertEqual(phone, f"+{exp_digits}", msg=f"failed foreign for {raw_num!r}")
            self.assertEqual(jid, f"{exp_digits}@s.whatsapp.net")

    def test_direction_inference_and_structured_ist_constraints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            contacts_file = Path(tmp) / "whatsapp_contacts.json"
            wa.save_contact("Dad", "9990609333", aliases=["father", "papa"], trusted=True, path=contacts_file)
            wa.save_contact("Mom", "9811122233", aliases=["mother"], trusted=True, path=contacts_file)

            # 2026-12-16 00:15 IST (= 2026-12-15 18:45 UTC): tests Asia/Kolkata calendar boundary!
            ist_tz = timezone(timedelta(hours=5, minutes=30))
            now_ist = datetime(2026, 12, 16, 0, 15, 0, tzinfo=ist_tz)

            c_recv = wa.parse_wa_query_constraints(
                "the latest PDF Dad sent me yesterday",
                now_dt=now_ist,
                contacts_path=contacts_file,
            )
            self.assertEqual(c_recv["peer"], "Dad")
            self.assertEqual(c_recv["direction"], "received")
            self.assertEqual(c_recv["media_type"], "document")
            self.assertEqual(c_recv["extension"], "pdf")
            self.assertEqual(c_recv["date_filter"], "yesterday")
            self.assertEqual(c_recv["ordering"], "newest")
            self.assertTrue(c_recv["explicit_latest"])
            self.assertEqual(c_recv["remaining_query"], "")
            expected_yest_start = int(datetime(2026, 12, 15, 0, 0, 0, tzinfo=ist_tz).timestamp())
            expected_yest_end = int(datetime(2026, 12, 15, 23, 59, 59, tzinfo=ist_tz).timestamp())
            self.assertEqual(c_recv["after_ts"], expected_yest_start)
            self.assertEqual(c_recv["before_ts"], expected_yest_end)

            c_recv2 = wa.parse_wa_query_constraints(
                "The PDF Dad sent me",
                now_dt=now_ist,
                contacts_path=contacts_file,
            )
            self.assertEqual(c_recv2["direction"], "received")
            self.assertEqual(c_recv2["extension"], "pdf")

            c_sent = wa.parse_wa_query_constraints(
                "the one I sent Dad the other day",
                now_dt=now_ist,
                contacts_path=contacts_file,
            )
            self.assertEqual(c_sent["peer"], "Dad")
            self.assertEqual(c_sent["direction"], "sent")
            self.assertEqual(c_sent["date_filter"], "recent")
            self.assertEqual(c_sent["remaining_query"], "")

            c_today = wa.parse_wa_query_constraints(
                "the oldest xlsx from Mom today",
                now_dt=now_ist,
                contacts_path=contacts_file,
            )
            self.assertEqual(c_today["peer"], "Mom")
            self.assertEqual(c_today["direction"], "received")
            self.assertEqual(c_today["extension"], "xlsx")
            self.assertEqual(c_today["media_type"], "document")
            self.assertEqual(c_today["date_filter"], "today")
            self.assertEqual(c_today["ordering"], "oldest")
            expected_today_start = int(datetime(2026, 12, 16, 0, 0, 0, tzinfo=ist_tz).timestamp())
            expected_today_end = int(datetime(2026, 12, 16, 23, 59, 59, tzinfo=ist_tz).timestamp())
            self.assertEqual(c_today["after_ts"], expected_today_start)
            self.assertEqual(c_today["before_ts"], expected_today_end)

            c_img = wa.parse_wa_query_constraints(
                "pull the picture Dad sent me",
                now_dt=now_ist,
                contacts_path=contacts_file,
            )
            self.assertEqual(c_img["peer"], "Dad")
            self.assertEqual(c_img["direction"], "received")
            self.assertEqual(c_img["media_type"], "image")

    def test_ordinal_duplicate_filename_pull_by_exact_message_id_and_image_pull(self) -> None:
        wa.phone_pull_win.reset_state()
        wa.reset_wa_state()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sess_dir = tmp_path / "wa_sess"
            sess_dir.mkdir(parents=True, exist_ok=True)
            (sess_dir / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "15551234567:1@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            contacts_path = tmp_path / "whatsapp_contacts.json"
            wa.save_contact("Dad", "9990609333", aliases=["father"], trusted=True, path=contacts_path)
            desk_dir = tmp_path / "Desktop"
            desk_dir.mkdir(parents=True, exist_ok=True)
            pulled_q2 = _write_nonempty(desk_dir / "Quotation (1).pdf", b"%PDF-1.4\nq2\n")
            pulled_img = _write_nonempty(desk_dir / "wa_photo_20261216_120000.jpg", b"\xff\xd8\xff\xe0img")

            pull_cmds: list[list[str]] = []

            def fake_runner(cmd, *, timeout_s, cwd=None):
                subcmd = cmd[2]
                if subcmd == "status":
                    return 0, json.dumps({"ok": True, "linked": True, "me": "****4567"}), ""
                if subcmd == "pull-doc":
                    pull_cmds.append(list(cmd))
                    if "--message-id" in cmd:
                        mid = cmd[cmd.index("--message-id") + 1]
                        self.assertEqual(mid, "Q2_ID")
                        return 0, json.dumps({
                            "ok": True,
                            "status": "pulled",
                            "path": str(pulled_q2),
                            "filename": pulled_q2.name,
                            "size_bytes": pulled_q2.stat().st_size,
                            "message_id": mid,
                            "remoteJid": "919990609333@s.whatsapp.net",
                            "fromMe": False,
                            "direction": "received",
                            "senderName": "Dad",
                            "timestamp": 1797426002,
                        }), ""
                    if "--media-type" in cmd and cmd[cmd.index("--media-type") + 1] == "image":
                        return 0, json.dumps({
                            "ok": True,
                            "status": "pulled",
                            "path": str(pulled_img),
                            "filename": pulled_img.name,
                            "size_bytes": pulled_img.stat().st_size,
                            "mediaType": "image",
                            "mimetype": "image/jpeg",
                            "message_id": "IMG_1",
                            "remoteJid": "919990609333@s.whatsapp.net",
                            "fromMe": False,
                            "direction": "received",
                            "senderName": "Dad",
                            "timestamp": 1797426010,
                        }), ""
                    return 0, json.dumps({
                        "ok": False,
                        "status": "ambiguous",
                        "count": 3,
                        "candidates": [
                            {"id": "Q1_ID", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": False, "direction": "received", "senderName": "Dad", "timestamp": 1797426003, "fileName": "Quotation.pdf", "fileLength": 1000, "hasDocument": True, "mediaType": "document"},
                            {"id": "Q2_ID", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": False, "direction": "received", "senderName": "Dad", "timestamp": 1797426002, "fileName": "Quotation.pdf", "fileLength": 2000, "hasDocument": True, "mediaType": "document"},
                            {"id": "Q3_ID", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": False, "direction": "received", "senderName": "Dad", "timestamp": 1797426001, "fileName": "Quotation.pdf", "fileLength": 3000, "hasDocument": True, "mediaType": "document"},
                        ],
                    }), ""
                raise AssertionError(f"Unexpected cmd: {cmd}")

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_dir,
                contacts_path=contacts_path,
                cache_path=tmp_path / "wa_cache.json",
                runner=fake_runner,
            )

            with patch.object(wa, "get_default_manager", return_value=mgr):
                ambig = wa.pull_incoming_whatsapp_doc(query="Quotation.pdf from Dad", desktop_dir=desk_dir)
                self.assertEqual(ambig["status"], "ambiguous")
                self.assertEqual(len(ambig["candidates"]), 3)
                self.assertIn("--direction", pull_cmds[-1])
                self.assertEqual(pull_cmds[-1][pull_cmds[-1].index("--direction") + 1], "received")

                # Even if another phone listing happens in between, WA result set stays isolated
                wa.phone_pull_win._set_last_listed(
                    [{"index": 1, "raw_name": "unrelated_phone_note.txt", "source": "phone"}],
                    {"kind": "files"},
                )
                second = wa.pull_incoming_whatsapp_doc(query="pull the second one", desktop_dir=desk_dir)
                self.assertTrue(second["ok"])
                self.assertEqual(second["message_id"], "Q2_ID")
                self.assertIn("--message-id", pull_cmds[-1])
                self.assertEqual(pull_cmds[-1][pull_cmds[-1].index("--message-id") + 1], "Q2_ID")
                self.assertNotIn("--query", pull_cmds[-1])

                # Normal WhatsApp photo pull
                pic = wa.pull_incoming_whatsapp_doc(query="pull the picture Dad sent me", desktop_dir=desk_dir)
                self.assertTrue(pic["ok"])
                self.assertEqual(pic["message_id"], "IMG_1")
                self.assertEqual(pic["mediaType"], "image")
                self.assertIn("--media-type", pull_cmds[-1])
                self.assertEqual(pull_cmds[-1][pull_cmds[-1].index("--media-type") + 1], "image")

    def test_partial_batch_ack_idempotency_fingerprint_and_chat_scoped_unsend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sess_dir = tmp_path / "wa_sess"
            sess_dir.mkdir(parents=True, exist_ok=True)
            (sess_dir / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "15550000001:1@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            contacts_file = tmp_path / "whatsapp_contacts.json"
            recent_file = tmp_path / "whatsapp_recent_sent.json"
            dl_dir = tmp_path / "Downloads"
            dl_dir.mkdir(parents=True, exist_ok=True)
            wa.save_contact("Dad", "9990609333", trusted=True, path=contacts_file)
            wa.save_contact("Mom", "9811122233", trusted=True, path=contacts_file)
            wa.save_contact("Uncle", "+15557778888", trusted=False, path=contacts_file)

            f1 = _write_nonempty(dl_dir / "quote.pdf", b"%PDF-1.4\n1\n")
            f2 = _write_nonempty(dl_dir / "material.pdf", b"%PDF-1.4\n2\n")
            f3 = _write_nonempty(dl_dir / "diagram.png", b"\x89PNG\r\n\x1a\n3")
            f_tamper = _write_nonempty(dl_dir / "contract.pdf", b"%PDF-1.4\noriginal\n")

            send_calls: list[list[str]] = []
            delete_calls: list[list[str]] = []
            fail_third_batch = True

            def fake_runner(cmd, *, timeout_s, cwd=None):
                subcmd = cmd[2]
                if subcmd == "status":
                    return 0, json.dumps({"ok": True, "linked": True, "me": "****0001"}), ""
                if subcmd == "send":
                    send_calls.append(list(cmd))
                    file_args = [cmd[i + 1] for i, t in enumerate(cmd) if t == "--file"]
                    if fail_third_batch and len(file_args) == 3:
                        return 1, json.dumps({
                            "ok": False,
                            "status": "partial",
                            "count": 2,
                            "total_requested": 3,
                            "message_id": "MSG_B1",
                            "message_ids": ["MSG_B1", "MSG_B2"],
                            "sent": [
                                {"file": file_args[0], "filename": Path(file_args[0]).name, "size_bytes": Path(file_args[0]).stat().st_size, "message_id": "MSG_B1"},
                                {"file": file_args[1], "filename": Path(file_args[1]).name, "size_bytes": Path(file_args[1]).stat().st_size, "message_id": "MSG_B2"},
                            ],
                            "failed": [
                                {"file": file_args[2], "filename": Path(file_args[2]).name, "size_bytes": Path(file_args[2]).stat().st_size, "error": "Socket closed"},
                            ],
                            "error": "diagram.png: Socket closed",
                        }), ""
                    return 0, json.dumps({
                        "ok": True,
                        "status": "sent",
                        "count": len(file_args),
                        "message_id": f"MSG_OK_{len(send_calls)}",
                        "message_ids": [f"MSG_OK_{len(send_calls)}_{idx}" for idx in range(len(file_args))],
                        "results": [
                            {"file": fa, "filename": Path(fa).name, "size_bytes": Path(fa).stat().st_size, "message_id": f"MSG_OK_{len(send_calls)}_{idx}"}
                            for idx, fa in enumerate(file_args)
                        ],
                    }), ""
                if subcmd == "delete":
                    delete_calls.append(list(cmd))
                    id_args = [cmd[i + 1] for i, t in enumerate(cmd) if t == "--id"]
                    return 0, json.dumps({"ok": True, "status": "deleted", "count": len(id_args), "message_ids": id_args}), ""
                raise AssertionError(f"Unexpected cmd: {cmd}")

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_dir,
                contacts_path=contacts_file,
                recent_sent_path=recent_file,
                idempotency_ttl_s=10.0,
                runner=fake_runner,
            )

            # 1. Partial batch 2-of-3 ACK persistence
            partial = mgr.send_documents("Dad", [str(f1), str(f2), str(f3)])
            self.assertFalse(partial["ok"])
            self.assertEqual(partial["status"], "partial")
            self.assertEqual(partial["sent_filenames"], ["quote.pdf", "material.pdf"])
            self.assertEqual(partial["failed_filenames"], ["diagram.png"])
            recent = wa.load_recent_sent(recent_file)
            self.assertEqual([r["message_id"] for r in recent], ["MSG_B1", "MSG_B2"])

            # 2. Trusted-send 10s idempotency suppresses duplicate model calls
            fail_third_batch = False
            s1 = mgr.send_document("Dad", str(f1))
            s2 = mgr.send_document("Dad", str(f1))
            self.assertTrue(s1["ok"])
            self.assertTrue(s2["ok"])
            self.assertTrue(s2.get("duplicate_suppressed"))
            # Only 2 send calls total (partial batch + s1); s2 was suppressed!
            self.assertEqual(len(send_calls), 2)

            # 3. Confirmation file fingerprinting rejects modified file on confirm_send
            prep = mgr.prepare_send("Uncle", str(f_tamper))
            self.assertTrue(prep["ok"])
            f_tamper.write_bytes(b"%PDF-1.4\ntampered_content!\n")
            tampered_confirm = mgr.confirm_send(prep["confirm_id"])
            self.assertFalse(tampered_confirm["ok"])
            self.assertEqual(tampered_confirm["status"], "file_modified")
            self.assertEqual(len(send_calls), 2)

            # Also verify mtime-only change with same byte length is rejected
            f_same_len = _write_nonempty(dl_dir / "same_len.pdf", b"%PDF-1.4\nAAAA\n")
            prep_mtime = mgr.prepare_send("Uncle", str(f_same_len))
            self.assertTrue(prep_mtime["ok"])
            stat_now = f_same_len.stat()
            os.utime(f_same_len, ns=(stat_now.st_atime_ns, stat_now.st_mtime_ns + 5_000_000_000))
            mtime_confirm = mgr.confirm_send(prep_mtime["confirm_id"])
            self.assertFalse(mtime_confirm["ok"])
            self.assertEqual(mtime_confirm["status"], "file_modified")

            # 4. Cross-chat unsend ambiguity guard
            sent_mom = mgr.send_document("Mom", str(f2))
            self.assertTrue(sent_mom["ok"])
            # Last 2 messages are now Mom (MSG_OK_3_0) and Dad (MSG_OK_2_0) -> cross-chat!
            ambig_del = mgr.delete_message("", count=2)
            self.assertFalse(ambig_del["ok"])
            self.assertEqual(ambig_del["status"], "ambiguous")
            self.assertEqual(len(ambig_del["candidates"]), 2)
            self.assertEqual(len(delete_calls), 0)

            # Same-chat count=2 when recipient_or_id="" stages confirmation before deleting
            sent_mom2 = mgr.send_document("Mom", str(f3))
            self.assertTrue(sent_mom2["ok"])
            staged_del = mgr.delete_message("", count=2, turn_id="turn_a")
            self.assertTrue(staged_del["ok"])
            self.assertEqual(staged_del["status"], "needs_confirmation")
            self.assertEqual(staged_del["count"], 2)
            self.assertEqual(len(delete_calls), 0)
            ok_del = mgr.delete_message(action="confirm", confirm_id=staged_del["confirm_id"], turn_id="turn_b")
            self.assertTrue(ok_del["ok"])
            self.assertEqual(ok_del["status"], "deleted")
            self.assertEqual(ok_del["count"], 2)
            self.assertEqual(len(delete_calls), 1)

    def test_node_courier_cold_cache_duplicate_filenames_images_and_group_isolation(self) -> None:
        node = wa.find_node_executable()
        assert node is not None
        script = wa.DEFAULT_COURIER_SCRIPT

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sess_unlinked = tmp_path / "sess_unlinked"
            cold_cache = tmp_path / "cold_cache.json"

            # 1. Cold-cache inbox --no-sync & pull-doc --message-id FAKE_ID --dry-run
            res_cold_inbox = subprocess.run(
                [node, str(script), "inbox", "--no-sync", "--cache-path", str(cold_cache), "--session-dir", str(sess_unlinked)],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            self.assertEqual(res_cold_inbox.returncode, 0, msg=res_cold_inbox.stderr)
            obj_cold = json.loads(res_cold_inbox.stdout.strip())
            self.assertTrue(obj_cold["ok"])
            self.assertFalse(obj_cold["coverage"]["synced"])
            self.assertEqual(obj_cold["coverage"]["total_cached"], 0)
            self.assertFalse(obj_cold["coverage"]["coverage_complete"])
            self.assertIn("cached locally yet", obj_cold["summary_hint"])

            res_cold_pull = subprocess.run(
                [
                    node, str(script), "pull-doc", "--message-id", "FAKE_ID",
                    "--to", "919990609333@s.whatsapp.net", "--dry-run",
                    "--cache-path", str(cold_cache), "--session-dir", str(sess_unlinked),
                ],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            self.assertEqual(res_cold_pull.returncode, 0, msg=res_cold_pull.stderr)
            obj_cold_pull = json.loads(res_cold_pull.stdout.strip())
            self.assertFalse(obj_cold_pull["ok"])
            self.assertEqual(obj_cold_pull["status"], "not_found")
            self.assertIn("coverage", obj_cold_pull)
            self.assertIn("cached locally yet", obj_cold_pull["summary_hint"])

            # 2. Populate cache with 3 duplicate Quotation.pdf, 1 captionless imageMessage, and 1 group msg from Dad
            cache_file = tmp_path / "populated_cache.json"
            cache_payload = {
                "version": 1,
                "updated_at": 1797426020,
                "last_sync_ts": 1797426020,
                "history_sync_received": True,
                "contacts": {"919990609333@s.whatsapp.net": "Dad"},
                "messages": [
                    {
                        "id": "Q1", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": False,
                        "isGroup": False, "chatType": "direct", "senderName": "Dad", "timestamp": 1797426015,
                        "text": "", "hasDocument": True, "mediaType": "document", "fileName": "Quotation.pdf",
                        "mimetype": "application/pdf", "fileLength": 1100,
                        "rawMessage": {"key": {"id": "Q1", "remoteJid": "919990609333@s.whatsapp.net"}},
                    },
                    {
                        "id": "Q2", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": False,
                        "isGroup": False, "chatType": "direct", "senderName": "Dad", "timestamp": 1797426012,
                        "text": "", "hasDocument": True, "mediaType": "document", "fileName": "Quotation.pdf",
                        "mimetype": "application/pdf", "fileLength": 2200,
                        "rawMessage": {"key": {"id": "Q2", "remoteJid": "919990609333@s.whatsapp.net"}},
                    },
                    {
                        "id": "Q3", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": False,
                        "isGroup": False, "chatType": "direct", "senderName": "Dad", "timestamp": 1797426009,
                        "text": "", "hasDocument": True, "mediaType": "document", "fileName": "Quotation.pdf",
                        "mimetype": "application/pdf", "fileLength": 3300,
                        "rawMessage": {"key": {"id": "Q3", "remoteJid": "919990609333@s.whatsapp.net"}},
                    },
                    {
                        "id": "IMG_DAD", "remoteJid": "919990609333@s.whatsapp.net", "fromMe": False,
                        "isGroup": False, "chatType": "direct", "senderName": "Dad", "timestamp": 1797426018,
                        "text": "", "hasDocument": False, "mediaType": "image",
                        "fileName": "wa_photo_20261216_120018.jpg", "mimetype": "image/jpeg", "fileLength": 55000,
                        "rawMessage": {"key": {"id": "IMG_DAD", "remoteJid": "919990609333@s.whatsapp.net"}},
                    },
                    {
                        "id": "GRP_DOC", "remoteJid": "120363000000000000@g.us", "participant": "919990609333@s.whatsapp.net",
                        "fromMe": False, "isGroup": True, "chatType": "group", "senderName": "Dad", "timestamp": 1797426019,
                        "text": "Group file", "hasDocument": True, "mediaType": "document", "fileName": "group_notes.pdf",
                        "mimetype": "application/pdf", "fileLength": 4400,
                        "rawMessage": {"key": {"id": "GRP_DOC", "remoteJid": "120363000000000000@g.us", "participant": "919990609333@s.whatsapp.net"}},
                    },
                ],
            }
            cache_file.write_text(json.dumps(cache_payload), encoding="utf-8")

            # Filtering by Dad's 1:1 JID excludes @g.us group doc
            res_direct = subprocess.run(
                [
                    node, str(script), "inbox", "--no-sync",
                    "--from", "919990609333@s.whatsapp.net", "--docs-only",
                    "--cache-path", str(cache_file), "--session-dir", str(sess_unlinked),
                ],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            self.assertEqual(res_direct.returncode, 0, msg=res_direct.stderr)
            obj_direct = json.loads(res_direct.stdout.strip())
            self.assertEqual([m["id"] for m in obj_direct["messages"]], ["Q1", "Q2", "Q3"])
            self.assertTrue(obj_direct["coverage"]["history_received"])
            self.assertEqual(obj_direct["coverage"]["total_cached"], 5)

            # Group chat is cleanly reachable via --chat-scope group or group JID
            res_group = subprocess.run(
                [
                    node, str(script), "inbox", "--no-sync",
                    "--from", "919990609333@s.whatsapp.net", "--chat-scope", "group", "--docs-only",
                    "--cache-path", str(cache_file), "--session-dir", str(sess_unlinked),
                ],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            self.assertEqual(res_group.returncode, 0, msg=res_group.stderr)
            obj_group = json.loads(res_group.stdout.strip())
            self.assertEqual([m["id"] for m in obj_group["messages"]], ["GRP_DOC"])
            self.assertEqual(obj_group["messages"][0]["chatType"], "group")

            # Exact --message-id Q2 pulls Q2 even among 3 identical Quotation.pdf files
            res_q2 = subprocess.run(
                [
                    node, str(script), "pull-doc", "--dry-run", "--message-id", "Q2",
                    "--cache-path", str(cache_file), "--session-dir", str(sess_unlinked),
                ],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            self.assertEqual(res_q2.returncode, 0, msg=res_q2.stderr)
            obj_q2 = json.loads(res_q2.stdout.strip())
            self.assertTrue(obj_q2["ok"])
            self.assertEqual(obj_q2["candidate"]["id"], "Q2")
            self.assertEqual(obj_q2["candidate"]["fileLength"], 2200)

            # Normal WhatsApp image attachment pull via --media-type image
            res_img = subprocess.run(
                [
                    node, str(script), "pull-doc", "--dry-run", "--from", "919990609333@s.whatsapp.net",
                    "--media-type", "image", "--cache-path", str(cache_file), "--session-dir", str(sess_unlinked),
                ],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            self.assertEqual(res_img.returncode, 0, msg=res_img.stderr)
            obj_img = json.loads(res_img.stdout.strip())
            self.assertTrue(obj_img["ok"])
            self.assertEqual(obj_img["candidate"]["id"], "IMG_DAD")
            self.assertEqual(obj_img["candidate"]["mediaType"], "image")
            self.assertEqual(obj_img["candidate"]["fileName"], "wa_photo_20261216_120018.jpg")


class TestWave2HardeningRegressions(unittest.TestCase):
    def test_interleaved_phone_and_wa_shortlists_stay_isolated_and_no_phone_fallback(self) -> None:
        wa.phone_pull_win.reset_state()
        wa.reset_wa_state()
        wa.phone_pull_win._set_last_listed(
            [{"index": 1, "raw_name": "phone_doc.pdf", "source": "phone"}],
            {"kind": "files"},
        )
        wa._set_wa_last_listed(
            [
                {
                    "index": 1,
                    "source": "whatsapp_courier",
                    "id": "WA_1",
                    "name": "wa_first.pdf",
                    "raw_name": "wa_first.pdf",
                    "fileName": "wa_first.pdf",
                    "remoteJid": "919990609333@s.whatsapp.net",
                    "direction": "received",
                    "mediaType": "document",
                },
                {
                    "index": 2,
                    "source": "whatsapp_courier",
                    "id": "WA_2",
                    "name": "wa_second.pdf",
                    "raw_name": "wa_second.pdf",
                    "fileName": "wa_second.pdf",
                    "remoteJid": "919990609333@s.whatsapp.net",
                    "direction": "received",
                    "mediaType": "document",
                },
            ],
            {"kind": "files", "source": "whatsapp_courier"},
        )
        # Writing WA shortlist MUST NOT touch phone_pull_win's cache
        self.assertEqual([it["raw_name"] for it in wa.phone_pull_win.get_last_listed_items()], ["phone_doc.pdf"])
        self.assertEqual([it["id"] for it in wa._get_wa_last_listed()], ["WA_1", "WA_2"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sess_dir = tmp_path / "wa_sess"
            sess_dir.mkdir()
            (sess_dir / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "15550000001:1@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            dl_dir = tmp_path / "Downloads"
            dl_dir.mkdir()
            pulled_file = _write_nonempty(dl_dir / "wa_second.pdf", b"%PDF-1.4\nwa2\n")
            seen_cmds: list[list[str]] = []

            def fake_runner(cmd, *, timeout_s, cwd=None):
                seen_cmds.append(list(cmd))
                return 0, json.dumps({
                    "ok": True,
                    "status": "pulled",
                    "path": str(pulled_file),
                    "filename": pulled_file.name,
                    "size_bytes": pulled_file.stat().st_size,
                    "message_id": "WA_2",
                }), ""

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_dir,
                contacts_path=tmp_path / "whatsapp_contacts.json",
                cache_path=tmp_path / "wa_cache.json",
                runner=fake_runner,
            )
            with (
                patch.object(wa, "get_default_manager", return_value=mgr),
                patch.object(wa.phone_pull_win, "pull_from_phone", side_effect=AssertionError("must never fall back to pull_from_phone")),
            ):
                res = wa.pull_incoming_whatsapp_doc(query="the second one", downloads_dir=dl_dir)
            self.assertTrue(res["ok"])
            self.assertEqual(res["destination"], "downloads")
            self.assertEqual(res["message_id"], "WA_2")
            self.assertEqual(wa.phone_pull_win.get_last_listed_items()[0]["raw_name"], "phone_doc.pdf")
            self.assertIn("--message-id", seen_cmds[0])
            self.assertEqual(seen_cmds[0][seen_cmds[0].index("--message-id") + 1], "WA_2")

    def test_cryptic_vendor_pdf_no_exact_match_and_aliases_in_node_courier(self) -> None:
        node = wa.find_node_executable()
        assert node is not None
        script = wa.DEFAULT_COURIER_SCRIPT

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sess_unlinked = tmp_path / "sess_unlinked"
            cache_file = tmp_path / "vendor_cache.json"
            vendor_jid = "919876543210@s.whatsapp.net"
            cache_payload = {
                "version": 1,
                "history_received": True,
                "last_sync_ts": 1797426050,
                "messages": [
                    {
                        "id": "V1",
                        "remoteJid": vendor_jid,
                        "isGroup": False,
                        "fromMe": False,
                        "senderName": "YashVendor",
                        "pushName": "YashVendor",
                        "timestamp": 1797426020,
                        "text": "attached file",
                        "hasDocument": True,
                        "mediaType": "document",
                        "fileName": "YI/92/992019580_9213890.pdf",
                        "mimetype": "application/pdf",
                        "fileLength": 4096,
                        "rawMessage": {"key": {"id": "V1", "remoteJid": vendor_jid, "fromMe": False}},
                    },
                    {
                        "id": "V2",
                        "remoteJid": vendor_jid,
                        "isGroup": False,
                        "fromMe": False,
                        "senderName": "YashVendor",
                        "pushName": "YashVendor",
                        "timestamp": 1797426015,
                        "text": "",
                        "hasDocument": True,
                        "mediaType": "document",
                        "fileName": "bill no. 39.pdf",
                        "mimetype": "application/pdf",
                        "fileLength": 2048,
                        "rawMessage": {"key": {"id": "V2", "remoteJid": vendor_jid, "fromMe": False}},
                    },
                    {
                        "id": "V3",
                        "remoteJid": vendor_jid,
                        "isGroup": False,
                        "fromMe": False,
                        "senderName": "YashVendor",
                        "pushName": "YashVendor",
                        "timestamp": 1797426010,
                        "text": "",
                        "hasDocument": True,
                        "mediaType": "document",
                        "fileName": "FORGING DRG 2482 & 2479 COVER PTO - Updated.pdf",
                        "mimetype": "application/pdf",
                        "fileLength": 8192,
                        "rawMessage": {"key": {"id": "V3", "remoteJid": vendor_jid, "fromMe": False}},
                    },
                ],
            }
            cache_file.write_text(json.dumps(cache_payload), encoding="utf-8")

            # Alias match: "bill number 39" -> V2
            r_bill = subprocess.run(
                [node, str(script), "pull-doc", "--dry-run", "--from", vendor_jid, "--query", "bill number 39", "--cache-path", str(cache_file), "--session-dir", str(sess_unlinked)],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            obj_bill = json.loads(r_bill.stdout.strip())
            self.assertTrue(obj_bill["ok"], msg=obj_bill)
            self.assertEqual(obj_bill["candidate"]["id"], "V2")

            # Alias match: "updated drawing" -> V3
            r_drg = subprocess.run(
                [node, str(script), "pull-doc", "--dry-run", "--from", vendor_jid, "--query", "updated drawing", "--cache-path", str(cache_file), "--session-dir", str(sess_unlinked)],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            obj_drg = json.loads(r_drg.stdout.strip())
            self.assertTrue(obj_drg["ok"], msg=obj_drg)
            self.assertEqual(obj_drg["candidate"]["id"], "V3")

            # Subject miss returns recent PDFs with no_exact_match=True & possible_matches=True
            r_miss = subprocess.run(
                [node, str(script), "pull-doc", "--dry-run", "--from", vendor_jid, "--ext", "pdf", "--query", "compressor quote", "--cache-path", str(cache_file), "--session-dir", str(sess_unlinked)],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            obj_miss = json.loads(r_miss.stdout.strip())
            self.assertFalse(obj_miss["ok"])
            self.assertEqual(obj_miss["status"], "ambiguous")
            self.assertTrue(obj_miss["no_exact_match"])
            self.assertTrue(obj_miss["possible_matches"])
            self.assertEqual([c["id"] for c in obj_miss["candidates"]], ["V1", "V2", "V3"])

            # Python wrapper forwards no_exact_match & possible_matches and supports ordinal pull
            wa.reset_wa_state()
            sess_linked = tmp_path / "sess_linked"
            sess_linked.mkdir()
            (sess_linked / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "15550000001:1@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            contacts_path = tmp_path / "whatsapp_contacts.json"
            wa.save_contact("YashVendor", "9876543210", trusted=True, path=contacts_path)
            dl_dir = tmp_path / "Downloads"
            dl_dir.mkdir()
            pulled_v2 = _write_nonempty(dl_dir / "bill no. 39.pdf", b"%PDF-1.4\nbill39\n")

            def fake_runner(cmd, *, timeout_s, cwd=None):
                if "--message-id" in cmd:
                    mid = cmd[cmd.index("--message-id") + 1]
                    return 0, json.dumps({
                        "ok": True,
                        "status": "pulled",
                        "path": str(pulled_v2),
                        "filename": pulled_v2.name,
                        "size_bytes": pulled_v2.stat().st_size,
                        "message_id": mid,
                    }), ""
                return 0, json.dumps(obj_miss), ""

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_linked,
                contacts_path=contacts_path,
                cache_path=cache_file,
                runner=fake_runner,
            )
            with patch.object(wa, "get_default_manager", return_value=mgr):
                py_miss = wa.pull_incoming_whatsapp_doc(query="compressor quote", from_contact="YashVendor", downloads_dir=dl_dir)
                self.assertFalse(py_miss["ok"])
                self.assertTrue(py_miss["no_exact_match"])
                self.assertTrue(py_miss["possible_matches"])
                self.assertEqual(py_miss["candidates"][0]["id"], "V1")

                py_ord = wa.pull_incoming_whatsapp_doc(query="the second one", downloads_dir=dl_dir)
                self.assertTrue(py_ord["ok"])
                self.assertEqual(py_ord["message_id"], "V2")

    def test_immutable_bulk_delete_confirmation_and_partial_failure_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sess_dir = tmp_path / "wa_sess"
            sess_dir.mkdir()
            (sess_dir / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "15550000001:1@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            contacts_file = tmp_path / "whatsapp_contacts.json"
            recent_file = tmp_path / "whatsapp_recent_sent.json"
            wa.save_contact("Dad", "+15551112222", trusted=True, path=contacts_file)
            wa._append_recent_sent(
                [
                    {"message_id": f"D{i}", "jid": "15551112222@s.whatsapp.net", "contact_name": "Dad", "filename": f"f{i}.pdf", "batch_id": "B1", "ts": float(100 + i)}
                    for i in range(1, 6)
                ],
                path=recent_file,
            )
            delete_cmds: list[list[str]] = []

            def fake_runner(cmd, *, timeout_s, cwd=None):
                delete_cmds.append(list(cmd))
                id_args = [cmd[i + 1] for i, t in enumerate(cmd) if t == "--id"]
                return 0, json.dumps({
                    "ok": True,
                    "status": "deleted",
                    "count": len(id_args),
                    "message_ids": id_args,
                    "deleted_ids": id_args,
                    "failed_ids": [],
                }), ""

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_dir,
                contacts_path=contacts_file,
                recent_sent_path=recent_file,
                runner=fake_runner,
            )

            # list_recent works read-only
            listed = mgr.delete_message("Dad", action="list_recent")
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["count"], 5)

            # 1. Bulk delete(count=5) stages needs_confirmation, does NOT execute
            staged = mgr.delete_message(count=5, turn_id="turn_1")
            self.assertTrue(staged["ok"])
            self.assertEqual(staged["status"], "needs_confirmation")
            self.assertEqual(staged["count"], 5)
            self.assertEqual(len(delete_cmds), 0)

            # 2. Same-turn confirm is BLOCKED
            same_turn = mgr.delete_message(action="confirm", confirm_id=staged["confirm_id"], turn_id="turn_1")
            self.assertFalse(same_turn["ok"])
            self.assertEqual(same_turn["status"], "same_turn_confirm_blocked")
            self.assertEqual(len(delete_cmds), 0)

            # 3. A newer 6th PDF arrives BEFORE user confirms!
            wa._append_recent_sent(
                [{"message_id": "D6", "jid": "15551112222@s.whatsapp.net", "contact_name": "Dad", "filename": "f6_new.pdf", "ts": 999.0}],
                path=recent_file,
            )

            # 4. Next-turn confirm deletes ONLY the exact 5 staged IDs (D5..D1), NEVER D6!
            confirmed = mgr.delete_message(action="confirm", confirm_id=staged["confirm_id"], turn_id="turn_2")
            self.assertTrue(confirmed["ok"], msg=confirmed)
            self.assertEqual(confirmed["deleted_count"], 5)
            self.assertEqual(set(confirmed["deleted_ids"]), {"D1", "D2", "D3", "D4", "D5"})
            self.assertEqual(confirmed["failed_ids"], [])
            self.assertEqual(len(delete_cmds), 1)
            remaining = [m["message_id"] for m in wa.load_recent_sent(recent_file)]
            self.assertEqual(remaining, ["D6"])

            # 5. Re-confirming consumed token is rejected
            replay = mgr.delete_message(action="confirm", confirm_id=staged["confirm_id"], turn_id="turn_3")
            self.assertFalse(replay["ok"])
            self.assertEqual(replay["status"], "already_consumed")

            # 6. Partial delete failure reconciles ONLY succeeded IDs out of recent_sent
            wa._append_recent_sent(
                [
                    {"message_id": "P1", "jid": "15551112222@s.whatsapp.net", "contact_name": "Dad", "filename": "p1.pdf", "batch_id": "BP", "ts": 1001.0},
                    {"message_id": "P2", "jid": "15551112222@s.whatsapp.net", "contact_name": "Dad", "filename": "p2.pdf", "batch_id": "BP", "ts": 1002.0},
                    {"message_id": "P3", "jid": "15551112222@s.whatsapp.net", "contact_name": "Dad", "filename": "p3.pdf", "batch_id": "BP", "ts": 1003.0},
                ],
                path=recent_file,
            )

            def partial_runner(cmd, *, timeout_s, cwd=None):
                return 1, json.dumps({
                    "ok": False,
                    "status": "partial",
                    "count": 2,
                    "deleted_ids": ["P1", "P2"],
                    "failed_ids": ["P3"],
                    "error": "P3: socket reset",
                }), ""

            mgr._runner = partial_runner
            p_stage = mgr.delete_message("Dad", batch_id="BP", turn_id="t10")
            self.assertEqual(p_stage["status"], "needs_confirmation")
            # Confirm without explicit confirm_id MUST be rejected (never silently pick latest)
            missing_cid = mgr.delete_message(action="confirm", confirm_id="", turn_id="t11")
            self.assertFalse(missing_cid["ok"])
            self.assertEqual(missing_cid["status"], "missing_confirm_id")
            # Passing confirm_id with action="delete" must NOT accidentally confirm
            wrong_act = mgr.delete_message("Dad", batch_id="BP", action="delete", confirm_id=p_stage["confirm_id"], turn_id="t11")
            self.assertEqual(wrong_act["status"], "needs_confirmation")
            # Cancel action cancels cleanly without deleting
            cancelled = mgr.delete_message(action="cancel", confirm_id=wrong_act["confirm_id"])
            self.assertTrue(cancelled["ok"])
            self.assertEqual(cancelled["status"], "cancelled")
            # Original p_stage confirm with explicit action="confirm" + confirm_id executes
            p_res = mgr.delete_message(action="confirm", confirm_id=p_stage["confirm_id"], turn_id="t11")
            self.assertFalse(p_res["ok"])
            self.assertEqual(p_res["status"], "partial")
            self.assertEqual(p_res["deleted_count"], 2)
            self.assertEqual(set(p_res["deleted_ids"]), {"P1", "P2"})
            self.assertEqual(p_res["failed_ids"], ["P3"])
            self.assertEqual(set(m["message_id"] for m in wa.load_recent_sent(recent_file)), {"D6", "P3"})

    def test_courier_preflight_zero_subprocess_and_verify_calls_node(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sess = tmp_path / "sess"
            sess.mkdir()
            (sess / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "919990609333:2@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            calls: list[list[str]] = []

            def fake_runner(cmd, *, timeout_s, cwd=None):
                calls.append(list(cmd))
                return 0, json.dumps({"ok": True, "linked": True, "verified": True, "me": "****9333"}), ""

            mgr = wa.WhatsAppSendManager(node_exe="node", session_dir=sess, runner=fake_runner)
            fast = mgr.get_courier_status(verify=False)
            self.assertTrue(fast["ok"])
            self.assertTrue(fast["linked"])
            self.assertEqual(fast["me"], "****9333")
            self.assertEqual(calls, [])

            verified = mgr.get_courier_status(verify=True)
            self.assertTrue(verified["ok"])
            self.assertTrue(verified["verified"])
            self.assertEqual(len(calls), 1)
            self.assertIn("--verify", calls[0])


class TestWhatsAppSecurityFixes(unittest.TestCase):
    def test_trusted_string_false_and_phone_change_resets_trust(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            contacts_file = Path(tmp) / "whatsapp_contacts.json"
            contacts_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "contacts": [
                            {"name": "Bob", "phone": "+15551112222", "trusted": "false"},
                            {"name": "Carol", "phone": "+15553334444", "trusted": "no"},
                            {"name": "Dan", "phone": "+15555556666", "trusted": "0"},
                            {"name": "Eve", "phone": "+15557778888", "trusted": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            loaded = {c["name"]: c["trusted"] for c in wa.load_contacts(contacts_file)}
            self.assertFalse(loaded["Bob"])
            self.assertFalse(loaded["Carol"])
            self.assertFalse(loaded["Dan"])
            self.assertTrue(loaded["Eve"])

            # Changing phone number resets trusted=True to False when trusted is omitted
            updated = wa.save_contact("Eve", "+15559990000", path=contacts_file)
            self.assertFalse(updated["trusted"])

    def test_refuses_sensitive_paths_on_resolve_and_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sess_dir = root / "whatsapp_session"
            sess_dir.mkdir()
            creds = sess_dir / "creds.json"
            creds.write_text(
                json.dumps({"registered": True, "me": {"id": "919990609333:2@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            cfg_dir = root / ".config" / "gideon"
            cfg_dir.mkdir(parents=True)
            gemini_keys = cfg_dir / "gemini_keys.txt"
            gemini_keys.write_text("SECRET_KEY", encoding="utf-8")
            gideon_env = cfg_dir / "gideon.env"
            gideon_env.write_text("API_KEY=123", encoding="utf-8")

            contacts_file = root / "contacts.json"
            wa.save_contact("Dad", "+15551234567", trusted=True, path=contacts_file)
            calls: list[list[str]] = []

            def fake_runner(cmd, *, timeout_s, cwd=None):
                calls.append(list(cmd))
                return 0, json.dumps({"ok": True, "status": "sent"}), ""

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_dir,
                contacts_path=contacts_file,
                runner=fake_runner,
            )
            for p in (creds, gemini_keys, gideon_env):
                r_send = mgr.send_document("Dad", str(p))
                self.assertFalse(r_send["ok"], msg=str(p))
                self.assertEqual(r_send["status"], "access_denied")
                r_exec = mgr._execute_send_items(
                    contact_name="Dad",
                    masked_phone="***4567",
                    jid="15551234567@s.whatsapp.net",
                    items=[{"filepath": str(p), "filename": p.name, "size_bytes": p.stat().st_size}],
                    caption="",
                )
                self.assertFalse(r_exec["ok"], msg=str(p))
                self.assertEqual(r_exec["status"], "access_denied")
            self.assertEqual(calls, [])

    def test_same_turn_confirm_send_blocked_and_next_turn_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sess_dir = root / "sess"
            sess_dir.mkdir()
            (sess_dir / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "919990609333:2@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            contacts_file = root / "contacts.json"
            wa.save_contact("Uncle", "+15551234567", trusted=False, path=contacts_file)
            pdf = root / "report.pdf"
            pdf.write_bytes(b"%PDF-1.4\nreport\n")
            seen_timeouts: list[float] = []

            def fake_runner(cmd, *, timeout_s, cwd=None):
                seen_timeouts.append(timeout_s)
                return 0, json.dumps({"ok": True, "status": "sent", "message_id": "M1"}), ""

            mgr = wa.WhatsAppSendManager(
                node_exe="node",
                session_dir=sess_dir,
                contacts_path=contacts_file,
                runner=fake_runner,
            )
            prep = mgr.prepare_send("Uncle", str(pdf), turn_id="t1")
            self.assertEqual(prep["status"], "needs_confirmation")

            blocked = mgr.confirm_send(prep["confirm_id"], turn_id="t1")
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["status"], "same_turn_confirm_blocked")

            sent = mgr.confirm_send(prep["confirm_id"], turn_id="t2")
            self.assertTrue(sent["ok"])
            self.assertEqual(sent["status"], "sent")
            # Python timeout includes +10s headroom over DEFAULT_SEND_TIMEOUT_S
            self.assertGreaterEqual(seen_timeouts[0], wa.DEFAULT_SEND_TIMEOUT_S + 10.0)

    def test_pull_doc_open_after_blocks_unsafe_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sess_dir = root / "sess"
            sess_dir.mkdir()
            (sess_dir / "creds.json").write_text(
                json.dumps({"registered": True, "me": {"id": "919990609333:2@s.whatsapp.net"}}),
                encoding="utf-8",
            )
            dl_dir = root / "Downloads"
            dl_dir.mkdir()

            def _make_mgr(fname: str):
                target = dl_dir / fname
                target.write_bytes(b"PAYLOAD")

                def fake_runner(cmd, *, timeout_s, cwd=None):
                    return 0, json.dumps({"ok": True, "status": "pulled", "path": str(target), "filename": fname}), ""

                return wa.WhatsAppSendManager(node_exe="node", session_dir=sess_dir, runner=fake_runner)

            for bad_name in ("invoice.pdf.exe", "resume.lnk", "run.bat"):
                opened: list[str] = []
                res = _make_mgr(bad_name).pull_doc(
                    query=bad_name,
                    destination="downloads",
                    open_after=True,
                    downloads_dir=dl_dir,
                    open_fn=opened.append,
                )
                self.assertTrue(res["ok"], msg=bad_name)
                self.assertFalse(res["opened"], msg=bad_name)
                self.assertTrue(res.get("open_blocked"), msg=bad_name)
                self.assertEqual(opened, [], msg=bad_name)

            opened = []
            res_ok = _make_mgr("clean.pdf").pull_doc(
                query="clean.pdf",
                destination="downloads",
                open_after=True,
                downloads_dir=dl_dir,
                open_fn=opened.append,
            )
            self.assertTrue(res_ok["ok"])
            self.assertTrue(res_ok["opened"])
            self.assertFalse(res_ok.get("open_blocked", False))
            self.assertEqual(len(opened), 1)


if __name__ == "__main__":
    unittest.main()
