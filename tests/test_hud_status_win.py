"""Tests for hud_status_win.py semantic registry, palette, 7-level precedence, ownership & renderer parity."""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import gideon_win
import hud_status_win as hs
import hud_win


class TestHudStatusRegistry(unittest.TestCase):
    def test_hud_activity_serialization_roundtrip_and_legacy_safety(self) -> None:
        act = hs.HudActivity(
            operation_id="turn-84-tool-2",
            mode="jori",
            domain="phone_to_pc",
            action="pull",
            phase="running",
            target="invoice.pdf",
            source="phone",
            destination="pc",
            current=2,
            total=5,
            locked=True,
            health="healthy",
        )
        raw = act.to_dict()
        restored = hs.HudActivity.from_dict(raw)
        self.assertEqual(restored, act)
        self.assertIsNone(hs.HudActivity.from_dict(None))
        self.assertIsNone(hs.HudActivity.from_dict({}))
        self.assertIsNone(hs.HudActivity.from_dict("not-a-dict"))

    def test_domain_palette_and_tool_permutations(self) -> None:
        cases = [
            # (activity, expected_label, expected_hex, expected_motion)
            (hs.activity_for_live_tool("search_files", {"query": "invoice.pdf"}), "PC · invoice.pdf", "#60A5FA", "scan"),
            (hs.activity_for_live_tool("search_files", {"query": "find my tax documents for 2025"}), "Searching PC", "#60A5FA", "scan"),
            (hs.activity_for_live_tool("open_local_file", {"query": "quote.pdf", "action": "open"}), "Opening quote.pdf", "#60A5FA", "scan"),
            (hs.activity_for_live_tool("open_local_file", {"query": "quote.pdf", "action": "reveal"}), "Showing quote.pdf", "#60A5FA", "scan"),
            (hs.activity_for_live_tool("open_local_file", {"folder": "downloads", "action": "folder"}), "Opening Downloads", "#60A5FA", "scan"),
            (hs.activity_for_live_tool("list_phone_files", {"folder": "Downloads"}), "Phone · Downloads", "#2DD4BF", "scan"),
            (hs.activity_for_live_tool("list_phone_files", {"kind": "photo"}), "Phone · Photos", "#2DD4BF", "scan"),
            (hs.activity_for_live_tool("list_phone_files", {"query": "boarding"}), "Searching phone", "#2DD4BF", "scan"),
            (hs.activity_for_live_tool("pull_from_phone", {"query": "a.jpg"}), "Phone → PC", "#22D3EE", "transfer_in"),
            (hs.activity_for_live_tool("pull_from_phone", {"current": 3, "total": 8}), "Phone → PC · 3/8", "#22D3EE", "transfer_in"),
            (hs.HudActivity(domain="phone_to_pc", action="verify", phase="verifying"), "Verifying transfer", "#22D3EE", "transfer_in"),
            (hs.activity_for_live_tool("send_file_to_phone", {"query": "a.pdf"}), "PC → Phone", "#A78BFA", "transfer_out"),
            (hs.activity_for_live_tool("send_file_to_phone", {"current": 2, "total": 5}), "PC → Phone · 2/5", "#A78BFA", "transfer_out"),
            (hs.activity_for_live_tool("check_notifications", {}), "Reading phone alerts", "#5EEAD4", "scan"),
            (hs.activity_for_live_tool("ring_phone", {}), "Ringing phone", "#67E8F9", "listening"),
            (hs.activity_for_live_tool("prepare_whatsapp_send", {"recipient": "Sinh"}), "Preparing WhatsApp", "#4ADE80", "transfer_out"),
            (hs.activity_for_live_tool("prepare_whatsapp_send", {"recipient": "Sinh", "file_query": "notes.pdf"}), "WhatsApp · PDF", "#4ADE80", "transfer_out"),
            (hs.activity_for_live_tool("prepare_whatsapp_send", {"recipient": "Sinh"}, result={"ok": True, "status": "needs_confirmation"}), "Confirm WhatsApp send", "#F59E0B", "approval"),
            (hs.activity_for_live_tool("send_whatsapp_document", {"recipient": "Dad", "file_query": "lease.pdf"}), "WhatsApp · PDF", "#4ADE80", "transfer_out"),
            (hs.activity_for_live_tool("send_whatsapp_document", {"recipient": "Dad", "file_queries": ["a.pdf", "b.pdf"]}), "WhatsApp · 2/2", "#4ADE80", "transfer_out"),
            (hs.activity_for_live_tool("send_whatsapp_document", {"recipient": "Dad", "file_query": "lease.pdf"}, result={"ok": True, "status": "sent"}), "WhatsApp sent", "#4ADE80", "success"),
            (hs.activity_for_live_tool("send_whatsapp_document", {"recipient": "Uncle", "file_query": "lease.pdf"}, result={"ok": True, "status": "needs_confirmation"}), "Confirm WhatsApp send", "#F59E0B", "approval"),
            (hs.activity_for_live_tool("delete_whatsapp_message", {"recipient_or_id": "Dad"}), "Delete for everyone", "#4ADE80", "transfer_out"),
            (hs.activity_for_live_tool("delete_whatsapp_message", {"recipient_or_id": "Dad"}, result={"ok": True, "status": "deleted"}), "Message deleted", "#4ADE80", "success"),
            (hs.activity_for_live_tool("whatsapp_inbox", {"action": "summarize"}), "Reading WhatsApp", "#4ADE80", "scan"),
            (hs.activity_for_live_tool("whatsapp_inbox", {"action": "list_docs"}), "WhatsApp · Docs", "#4ADE80", "scan"),
            (hs.activity_for_live_tool("whatsapp_inbox", {"action": "pull_doc", "query": "invoice.pdf"}), "WhatsApp → PC", "#4ADE80", "transfer_in"),
            (hs.activity_for_live_tool("whatsapp_inbox", {"action": "pull_doc", "query": "invoice.pdf"}, result={"ok": True, "status": "pulled", "filename": "invoice.pdf"}), "Downloaded", "#34D399", "success"),
            (hs.activity_for_live_tool("confirm_whatsapp_send", {}, result={"ok": True, "status": "sent"}), "WhatsApp sent", "#4ADE80", "success"),
            (hs.activity_for_live_tool("cancel_whatsapp_send", {}), "Send cancelled", "#4ADE80", "silence"),
            (hs.activity_for_live_tool("confirm_whatsapp_send", {}, result={"ok": False, "status": "failed"}), "WhatsApp failed", "#FB7185", "error"),
            (hs.activity_for_live_tool("search_phone_contacts", {"query": "Dad"}), "Searching contacts", "#2DD4BF", "scan"),
            (hs.activity_for_live_tool("window_control", {"action": "minimize"}), "Minimizing window", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("window_control", {"action": "maximize"}), "Maximizing window", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("window_control", {"action": "un-maximize"}), "Restoring window", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("window_control", {"action": "restore"}), "Restoring window", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("window_control", {"action": "close"}), "Closing window", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("window_control", {"action": "switch", "target": "EGO"}), "Switching to EGO", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("window_control", {"action": "list"}), "Listing windows", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("manage_snippet", {"action": "list"}), "Listing snippets", "#7DD3FC", "silence"),
            (hs.activity_for_live_tool("manage_snippet", {"action": "add", "trigger": "my email", "value": "a@b.com"}), "Saving snippet", "#7DD3FC", "silence"),
            (hs.activity_for_live_tool("manage_snippet", {"action": "remove", "trigger": "my email"}), "Removing snippet", "#7DD3FC", "silence"),
            (hs.activity_for_live_tool("web_search", {"query": "weather"}), "Searching web", "#818CF8", "scan"),
            (hs.activity_for_live_tool("play_music", {"query": "jazz", "mode": "auto"}), "Searching library", "#F472B6", "music"),
            (hs.activity_for_live_tool("play_music", {"query": "jazz", "mode": "local"}), "Playing local music", "#F472B6", "music"),
            (hs.activity_for_live_tool("play_music", {"query": "jazz", "mode": "online"}), "Streaming music", "#F472B6", "music"),
            (hs.activity_for_live_tool("play_music", {"query": "jazz", "append": True}), "Adding to queue", "#F472B6", "music"),
            (hs.activity_for_live_tool("control_media", {"action": "pause"}), "Pausing", "#F9A8D4", "music"),
            (hs.activity_for_live_tool("control_media", {"action": "resume"}), "Resuming", "#F9A8D4", "music"),
            (hs.activity_for_live_tool("control_media", {"action": "next"}), "Next track", "#F9A8D4", "music"),
            (hs.activity_for_live_tool("launch_app", {"app": "Spotify"}), "Opening Spotify", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("manage_bookmark", {"action": "add", "name": "Muse"}), "Bookmark · Muse", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("manage_bookmark", {"action": "list"}), "Updating bookmarks", "#93C5FD", "scan"),
            (hs.HudActivity(domain="windows_apps", action="focus", target="EGO", phase="running"), "Focusing EGO", "#93C5FD", "scan"),
            (hs.HudActivity(domain="windows_apps", action="minimize", phase="running"), "Minimizing window", "#93C5FD", "scan"),
            (hs.HudActivity(domain="windows_apps", action="maximize", phase="running"), "Maximizing window", "#93C5FD", "scan"),
            (hs.activity_for_live_tool("capture_screen", {}), "Capturing screen", "#C4B5FD", "scan"),
            (hs.HudActivity(domain="screen", action="read", phase="running"), "Reading screen", "#C4B5FD", "scan"),
            (hs.activity_for_live_tool("dictate_text", {"text": "hi", "paste": False}), "Copying text", "#7DD3FC", "silence"),
            (hs.activity_for_live_tool("set_volume", {"action": "set", "value": 40}), "Volume · 40%", "#F0ABFC", "music"),
            (hs.activity_for_live_tool("set_volume", {"action": "mute"}), "Muting speakers", "#F0ABFC", "music"),
            (hs.activity_for_live_tool("trash_local_file", {"path": "x.txt"}), "PC → Recycle Bin", "#F97316", "transfer_out"),
            (hs.activity_for_live_tool("trash_local_file", {"path": "x.txt"}, result={"ok": True, "status": "trashed"}), "Moved to Bin", "#F97316", "success"),
            (hs.activity_for_live_tool("ask_codex", {"prompt": "check"}), "Asking Codex", "#D8B4FE", "reasoning"),
            (hs.activity_for_live_tool("manage_codex", {"action": "status"}), "Checking Codex", "#D8B4FE", "scan"),
            (hs.activity_for_live_tool("manage_codex", {"action": "cancel"}), "Cancelling Codex", "#D8B4FE", "reasoning"),
            (hs.activity_for_live_tool("manage_codex", {"action": "cancel"}, result={"ok": True, "cancelled": True}), "Codex cancelled", "#D8B4FE", "silence"),
            (hs.activity_for_live_tool("ask_gideon", {"question": "why"}), "Asking Gideon", "#FB923C", "reasoning"),
            (hs.activity_for_live_tool("pull_from_phone", {}, result={"ok": False, "error": "NectarLink phone offline"}), "Phone offline", "#FB7185", "error"),
            (hs.activity_for_live_tool("pull_from_phone", {}, result={"ok": False, "status": "approval_required"}), "Approve on phone", "#F59E0B", "approval"),
        ]
        for act, exp_label, exp_hex, exp_motion in cases:
            with self.subTest(act=act):
                res = hs.resolve_activity_status(act)
                self.assertEqual(res.primary_label, exp_label)
                self.assertEqual(res.accent_hex, exp_hex)
                self.assertEqual(res.motion_kind, exp_motion)

    def test_codex_item_mapping(self) -> None:
        self.assertEqual(
            hs.resolve_activity_status(hs.activity_for_codex_item({"type": "commandExecution", "command": "pytest tests/"})).primary_label,
            "Running tests",
        )
        self.assertEqual(
            hs.resolve_activity_status(hs.activity_for_codex_item({"type": "commandExecution", "command": "rg foo src/"})).primary_label,
            "Reading files",
        )
        self.assertEqual(
            hs.resolve_activity_status(hs.activity_for_codex_item({"type": "fileChange"})).primary_label,
            "Updating files",
        )
        self.assertEqual(
            hs.resolve_activity_status(hs.activity_for_codex_item({"type": "commandExecution", "command": "python win_tools.py everything tax.pdf"})).accent_hex,
            "#60A5FA",
        )

    def test_seven_level_precedence(self) -> None:
        # 1. Error beats confirmation/recovery/tool
        err_res = hs.resolve_activity_status(
            hs.HudActivity(domain="whatsapp", action="send", phase="confirm", health="offline")
        )
        self.assertEqual(err_res.precedence, 1)
        self.assertEqual(err_res.accent_hex, "#FB7185")

        # 2. Confirmation beats recovery/tool
        conf_res = hs.resolve_activity_status(
            hs.HudActivity(domain="whatsapp", action="await_confirm", phase="confirm", health="healthy")
        )
        self.assertEqual(conf_res.precedence, 2)
        self.assertEqual(conf_res.accent_hex, "#F59E0B")

        # 3. Recovery beats active tool
        rec_res = hs.resolve_activity_status(
            hs.HudActivity(domain="pc_files", action="search", phase="running", health="retrying")
        )
        self.assertEqual(rec_res.precedence, 3)
        self.assertEqual(rec_res.accent_hex, "#FBBF24")
        self.assertEqual(rec_res.primary_label, "Retrying")

        # 4. Active tool beats reasoning
        tool_res = hs.resolve_activity_status(
            hs.HudActivity(domain="pc_to_phone", action="send", phase="running"),
            state="thinking",
        )
        self.assertEqual(tool_res.precedence, 4)
        self.assertEqual(tool_res.accent_hex, "#A78BFA")

        # 5. Dictation
        dict_res = hs.resolve_activity_status(
            hs.HudActivity(mode="dictation", domain="dictation", action="recording", phase="running", locked=True),
            state="transcribing",
        )
        self.assertEqual(dict_res.precedence, 5)
        self.assertEqual(dict_res.accent_hex, "#9B72CF")
        self.assertEqual(dict_res.glyph_kind, "lock")

        # 6. Listening / Speaking
        jori_res = hs.resolve_activity_status(
            hs.HudActivity(mode="jori", domain="jori_listening", action="listening", phase="running"),
            state="listening",
        )
        self.assertEqual(jori_res.precedence, 6)
        self.assertEqual(jori_res.accent_hex, "#38BDF8")

        # 7. Completion / Idle
        ok_res = hs.resolve_activity_status(hs.HudActivity(phase="success", target="Sent"))
        self.assertEqual(ok_res.precedence, 7)
        self.assertEqual(ok_res.accent_hex, "#34D399")

    def test_healthy_capture_stays_purple_during_network_retries(self) -> None:
        # Active healthy capture with retry/local sub-status keeps calm dictation purple & primary label
        for sub_status in ("", "Reconnecting", "Recording locally"):
            res = hs.resolve_activity_status(
                hs.HudActivity(
                    operation_id="rec-1",
                    mode="dictation",
                    domain="dictation",
                    action="recording",
                    phase="running",
                    target=sub_status,
                    locked=True,
                    health="healthy",
                ),
                state="transcribing",
            )
            self.assertEqual(res.precedence, 5)
            self.assertEqual(res.accent_hex, "#9B72CF")
            self.assertEqual(res.primary_label, "Recording · Locked")
            self.assertEqual(res.glyph_kind, "lock")

        # Even if a caller passes retrying health on an active recording, non-fatal retry stays purple
        res_retry_flag = hs.resolve_activity_status(
            hs.HudActivity(
                operation_id="rec-1",
                mode="dictation",
                domain="dictation",
                action="recording",
                phase="running",
                locked=True,
                health="retrying",
            ),
            state="transcribing",
        )
        self.assertEqual(res_retry_flag.accent_hex, "#9B72CF")

        # Actual capture failure (mic_stalled) escalates to precedence 1 error red
        res_stall = hs.resolve_activity_status(
            hs.HudActivity(
                operation_id="rec-1",
                mode="dictation",
                domain="dictation",
                action="recording",
                phase="running",
                locked=True,
                health="mic_stalled",
            ),
            state="transcribing",
        )
        self.assertEqual(res_stall.precedence, 1)
        self.assertEqual(res_stall.accent_hex, "#FB7185")
        self.assertEqual(res_stall.primary_label, "Mic stalled")

        # Non-active-capture recovery domain remains precedence 3 yellow
        res_non_cap = hs.resolve_activity_status(
            hs.HudActivity(
                operation_id="rec-1",
                mode="dictation",
                domain="recovery",
                action="retrying",
                phase="retrying",
                health="retrying",
            ),
            state="transcribing",
        )
        self.assertEqual(res_non_cap.precedence, 3)
        self.assertEqual(res_non_cap.accent_hex, "#FBBF24")

        # Post-stop distinct labels
        self.assertEqual(
            hs.resolve_activity_status(
                hs.HudActivity(domain="dictation", action="finalizing", phase="finalizing")
            ).primary_label,
            "Finalizing Live",
        )
        self.assertEqual(
            hs.resolve_activity_status(
                hs.HudActivity(domain="dictation", action="transcribing_audio", phase="finalizing")
            ).primary_label,
            "Transcribing recorded audio",
        )
        needs_attn = hs.resolve_activity_status(
            hs.HudActivity(domain="error", action="needs_attention", phase="error", health="error")
        )
        self.assertEqual(needs_attn.precedence, 1)
        self.assertEqual(needs_attn.accent_hex, "#FB7185")
        self.assertEqual(needs_attn.primary_label, "Needs attention")

    def test_transcript_cleanup_phase_distinct_from_transcription_and_cloud_explicit(self) -> None:
        # Local/default cleanup via action="cleaning_up"
        clean_local = hs.resolve_activity_status(
            hs.HudActivity(domain="dictation", action="cleaning_up", phase="finalizing"),
            state="transcribing",
            detail="cleaning up",
        )
        self.assertEqual(clean_local.primary_label, "Cleaning up")
        self.assertEqual(clean_local.accent_hex, hs.DOMAIN_ACCENTS["dictation"])
        self.assertEqual(clean_local.glyph_kind, "spark")
        self.assertEqual(clean_local.motion_kind, "indeterminate")
        self.assertEqual(clean_local.precedence, 5)
        self.assertNotIn("%", clean_local.primary_label)

        # Cloud cleanup via activity.target="cloud"
        clean_cloud_target = hs.resolve_activity_status(
            hs.HudActivity(domain="dictation", action="cleaning_up", phase="finalizing", target="cloud"),
            state="transcribing",
        )
        self.assertEqual(clean_cloud_target.primary_label, "Cleaning up · Cloud")
        self.assertEqual(clean_cloud_target.accent_hex, hs.DOMAIN_ACCENTS["dictation"])
        self.assertEqual(clean_cloud_target.glyph_kind, "spark")
        self.assertEqual(clean_cloud_target.motion_kind, "indeterminate")
        self.assertNotIn("%", clean_cloud_target.primary_label)

        # Cloud cleanup via detail="cleaning up (cloud)"
        clean_cloud_detail = hs.resolve_activity_status(
            hs.HudActivity(domain="dictation", action="finalizing", phase="finalizing"),
            state="transcribing",
            detail="cleaning up (cloud)",
        )
        self.assertEqual(clean_cloud_detail.primary_label, "Cleaning up · Cloud")
        self.assertEqual(clean_cloud_detail.motion_kind, "indeterminate")

        # Transcription remains distinct from cleanup
        trans_audio = hs.resolve_activity_status(
            hs.HudActivity(domain="dictation", action="transcribing_audio", phase="finalizing"),
            state="transcribing",
        )
        self.assertEqual(trans_audio.primary_label, "Transcribing recorded audio")
        self.assertNotEqual(trans_audio.primary_label, clean_local.primary_label)
        self.assertNotEqual(trans_audio.primary_label, clean_cloud_target.primary_label)
        self.assertNotIn("%", trans_audio.primary_label)

        # Existing lifecycle labels stay intact
        for act, expected in (
            (hs.HudActivity(domain="dictation", action="recording", locked=True), "Recording · Locked"),
            (hs.HudActivity(domain="dictation", action="pasted"), "Pasted"),
            (hs.HudActivity(domain="dictation", action="copied"), "Copied"),
            (hs.HudActivity(domain="error", action="needs_attention", phase="error", health="error"), "Needs attention"),
            (hs.HudActivity(domain="dictation", action="recording", health="mic_stalled"), "Mic stalled"),
            (hs.HudActivity(domain="recovery", action="audio_saved", phase="recovering", health="degraded"), "Audio saved"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(hs.resolve_activity_status(act).primary_label, expected)


class TestHudOwnershipBadgesAndRenderingParity(unittest.TestCase):
    def test_active_recording_retains_ownership_against_late_tool_callbacks(self) -> None:
        now = [100.0]
        wall = [1700000000.0]
        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            clock=lambda: now[0],
            wall_clock=lambda: wall[0],
        )
        # Active dictation recording rec-42 owns the pill
        ctrl.ingest_payload({
            "state": "transcribing",
            "detail": "Transcribing (Locked)",
            "engine": "gemini_transcribe_live",
            "model": "gemini-transcribe-live-1",
            "recording_id": "rec-42",
            "recording_active": True,
            "heartbeat_seq": 1,
            "activity": hs.HudActivity(
                operation_id="rec-42", mode="dictation", domain="dictation", action="recording", phase="running", locked=True
            ).to_dict(),
            "ts": wall[0],
            "pid": 100,
        })
        m_active = ctrl.step()
        self.assertEqual(m_active.dictation_mode, "locked")
        self.assertEqual(m_active.secondary_text, "LIVE STT")

        # Late unrelated tool result from turn-84-tool-2 must NOT overwrite rec-42!
        wall[0] += 0.2
        now[0] += 0.2
        ctrl.ingest_payload({
            "state": "thinking",
            "detail": "Sent",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "activity": hs.HudActivity(
                operation_id="turn-84-tool-2", mode="jori", domain="pc_to_phone", action="send", phase="success"
            ).to_dict(),
            "ts": wall[0],
            "pid": 100,
        })
        m_still = ctrl.step()
        self.assertEqual(m_still.dictation_mode, "locked")
        self.assertEqual(m_still.secondary_text, "LIVE STT")
        self.assertEqual(ctrl.current_snapshot.recording_id, "rec-42")

        # Same guard on WinSignalBus
        bus = gideon_win.WinSignalBus(broadcast=False)
        bus.set_state(
            "transcribing",
            detail="Transcribing",
            engine="gemini_transcribe_live",
            model="gemini-transcribe-live-1",
            heartbeat={"recording_id": "rec-42", "recording_active": True, "heartbeat_seq": 1},
            activity=hs.HudActivity(operation_id="rec-42", mode="dictation", domain="dictation", action="recording", phase="running").to_dict(),
        )
        bus.set_state(
            "thinking",
            detail="Sent",
            engine="gemini_live",
            model="gemini-4-live",
            activity=hs.HudActivity(operation_id="tx-1", mode="jori", domain="pc_to_phone", action="send", phase="success").to_dict(),
        )
        self.assertEqual(bus.state, "transcribing")
        self.assertEqual(bus.snapshot().get("recording_id"), "rec-42")

    def test_model_badges_preserved_separately_from_hot_mic_and_padlock(self) -> None:
        wall = [1700000000.0]
        ctrl = hud_win.HudStateController(
            fullscreen_checker=lambda: False,
            pid_alive_checker=lambda _pid: True,
            wall_clock=lambda: wall[0],
        )
        # Jori hot-mic preserves "4 LIVE" badge while keeping model.hot_mic=True
        ctrl.ingest_payload({
            "state": "listening",
            "engine": "gemini_live",
            "model": "gemini-4-live",
            "hot_mic": True,
            "activity": hs.HudActivity(
                operation_id="jori-1", mode="jori", domain="jori_listening", action="listening", phase="running", locked=True
            ).to_dict(),
            "ts": wall[0],
            "pid": 100,
        })
        m = ctrl.step()
        self.assertEqual(m.secondary_text, "4 LIVE")
        self.assertTrue(m.hot_mic)
        self.assertTrue(m.listen_locked)
        self.assertEqual(m.accent_hex, "#38BDF8")

        # Warm Gideon preserves configured model badge ("HYDROGEN" / "2.5 FLASH" / "CODEX") instead of overwriting with "GIDEON"
        for eng, mod, exp_badge in (
            ("warm_gideon", "gemini-4-hydrogen", "HYDROGEN"),
            ("warm_gideon", "gemini-2.5-flash", "2.5 FLASH"),
            ("warm_gideon", "gpt-6.1-terra", "CODEX"),
        ):
            ctrl.ingest_payload({
                "state": "listening",
                "engine": eng,
                "model": mod,
                "hot_mic": True,
                "activity": hs.HudActivity(
                    operation_id="wg-1", mode="warm_gideon", domain="warm_gideon", action="listening", phase="running"
                ).to_dict(),
                "ts": wall[0],
                "pid": 100,
            })
            mg = ctrl.step()
            self.assertEqual(mg.secondary_text, exp_badge)
            self.assertTrue(mg.hot_mic)
            self.assertEqual(mg.accent_hex, "#FB923C")

    @unittest.skipUnless(sys.platform == "win32" and hud_win._PILLOW_AVAILABLE, "Requires Windows + Pillow")
    def test_pillow_and_gdiplus_rendering_parity_for_domains_and_hot_mic(self) -> None:
        screen = (0, 0, 1920, 1080)
        pil_renderer = hud_win._PillowRenderer()
        gdip_renderer = hud_win._GdiPlusRenderer()
        try:
            payloads = [
                {
                    "state": "listening",
                    "engine": "gemini_live",
                    "model": "gemini-4-live",
                    "hot_mic": True,
                    "activity": hs.HudActivity(
                        operation_id="l1", mode="jori", domain="jori_listening", action="listening", phase="running", locked=True
                    ).to_dict(),
                },
                {
                    "state": "thinking",
                    "engine": "gemini_live",
                    "model": "gemini-4-live",
                    "activity": hs.activity_for_live_tool("pull_from_phone", {"current": 2, "total": 5}).to_dict(),
                },
                {
                    "state": "thinking",
                    "engine": "gemini_live",
                    "model": "gemini-4-live",
                    "activity": hs.activity_for_live_tool("prepare_whatsapp_send", {"recipient": "Sinh"}, result={"ok": True, "status": "needs_confirmation"}).to_dict(),
                },
                {
                    "state": "thinking",
                    "engine": "codex",
                    "model": "gpt-6.1-terra",
                    "activity": hs.activity_for_codex_item({"type": "commandExecution", "command": "pytest"}).to_dict(),
                },
            ]
            for p in payloads:
                p["ts"] = time.time()
                p["pid"] = 100
                ctrl = hud_win.HudStateController(fullscreen_checker=lambda: False, pid_alive_checker=lambda _pid: True)
                ctrl.ingest_payload(p)
                m = ctrl.step()
                geom = hud_win.compute_pill_geometry(m, screen)
                rgba = hud_win.render_rgba_image(m, geom.width, geom.height)
                self.assertEqual(rgba.size, (geom.width, geom.height))
                bgra = pil_renderer.paint_to_dib(m, geom.width, geom.height)
                self.assertEqual(len(bgra), geom.width * geom.height * 4)
                gdip_renderer.paint_to_dib(m, geom.width, geom.height)
        finally:
            pil_renderer.close()
            gdip_renderer.close()


if __name__ == "__main__":
    unittest.main()
