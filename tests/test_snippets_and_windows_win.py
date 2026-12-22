"""Unit tests for native Win32 window_control, search_phone_contacts, notification filter fix, and snippets_win."""
from __future__ import annotations

import asyncio
import ctypes
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import gideon_win
import snippets_win
import whatsapp_win
import win_tools


def _make_fake_win32(
    windows: list[dict],
    *,
    foreground_hwnd: int = 0,
):
    """Build mocked (user32, kernel32) backed by synthetic window descriptors."""
    by_hwnd = {w["hwnd"]: w for w in windows}
    u32 = MagicMock()
    k32 = MagicMock()

    u32.GetForegroundWindow.return_value = foreground_hwnd
    u32.IsWindowVisible.side_effect = lambda h: bool(by_hwnd.get(h, {}).get("visible", True))
    u32.IsIconic.side_effect = lambda h: bool(by_hwnd.get(h, {}).get("minimized", False))
    u32.GetWindowLongW.side_effect = lambda h, _idx: int(by_hwnd.get(h, {}).get("exstyle", 0))
    u32.GetWindow.side_effect = lambda h, _cmd: int(by_hwnd.get(h, {}).get("owner", 0))
    u32.GetWindowTextLengthW.side_effect = lambda h: len(by_hwnd.get(h, {}).get("title", ""))

    def _get_text(h, buf, _maxlen):
        txt = by_hwnd.get(h, {}).get("title", "")
        buf.value = txt
        return len(txt)

    def _get_cls(h, buf, _maxlen):
        cls = by_hwnd.get(h, {}).get("class", "Chrome_WidgetWin_1")
        buf.value = cls
        return len(cls)

    def _get_pid(h, pid_ptr):
        pid_val = int(by_hwnd.get(h, {}).get("pid", 1000))
        ctypes.cast(pid_ptr, ctypes.POINTER(ctypes.c_uint32))[0] = pid_val
        return 1

    def _enum_windows(cb, lp):
        for w in windows:
            if not cb(w["hwnd"], lp):
                break
        return True

    u32.GetWindowTextW.side_effect = _get_text
    u32.GetClassNameW.side_effect = _get_cls
    u32.GetWindowThreadProcessId.side_effect = _get_pid
    u32.EnumWindows.side_effect = _enum_windows

    k32.OpenProcess.side_effect = lambda _acc, _inh, pid: pid if pid else 0

    def _query_proc(hproc, _flags, pbuf, _psize):
        for w in windows:
            if int(w.get("pid", 1000)) == int(hproc):
                proc = w.get("process", "app.exe")
                pbuf.value = rf"C:\Apps\{proc}"
                return True
        return False

    k32.QueryFullProcessImageNameW.side_effect = _query_proc
    return u32, k32


class TestWindowControlWin32(unittest.TestCase):
    def test_list_and_minimize_maximize_restore_foreground_and_target(self):
        windows = [
            {"hwnd": 101, "title": "Visual Studio Code", "process": "Code.exe", "pid": 2001, "class": "Chrome_WidgetWin_1"},
            {"hwnd": 102, "title": "EGO Browser - Docs", "process": "ego.exe", "pid": 2002, "class": "Chrome_WidgetWin_1"},
            {"hwnd": 103, "title": "T3 Code (Nightly)", "process": "T3 Code (Nightly).exe", "pid": 2003, "class": "Chrome_WidgetWin_1", "minimized": True},
            {"hwnd": 104, "title": "Floating Tool", "process": "tool.exe", "pid": 2004, "class": "ToolCls", "exstyle": win_tools._WS_EX_TOOLWINDOW},
            {"hwnd": 105, "title": "Gideon HUD", "process": "pythonw.exe", "pid": 2005, "class": "GideonHudWindow"},
        ]
        u32, k32 = _make_fake_win32(windows, foreground_hwnd=101)

        with (
            patch.object(win_tools, "_win32", return_value=(u32, k32)),
            patch.object(win_tools, "_is_window_cloaked", return_value=False),
        ):
            listed = win_tools.window_control("list")
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["count"], 3)
            self.assertEqual([w["hwnd"] for w in listed["windows"]], [101, 102, 103])

            res_min = win_tools.window_control("minimize")
            self.assertTrue(res_min["ok"])
            self.assertTrue(res_min["silent"])
            self.assertEqual(res_min["hwnd"], 101)
            u32.ShowWindow.assert_called_with(101, win_tools._SW_MINIMIZE)

            res_max = win_tools.window_control("maximize", target="EGO")
            self.assertTrue(res_max["ok"])
            self.assertTrue(res_max["silent"])
            self.assertEqual(res_max["hwnd"], 102)
            u32.ShowWindow.assert_called_with(102, win_tools._SW_MAXIMIZE)

            res_rst = win_tools.window_control("restore", target="T3 Code")
            self.assertTrue(res_rst["ok"])
            self.assertTrue(res_rst["silent"])
            self.assertEqual(res_rst["hwnd"], 103)
            u32.ShowWindow.assert_called_with(103, win_tools._SW_RESTORE)
            self.assertNotIn("silent", listed)

    def test_switch_next_non_minimized_and_named_target_restores_iconic(self):
        windows = [
            {"hwnd": 101, "title": "Active Win", "process": "Code.exe", "pid": 2001, "minimized": False},
            {"hwnd": 102, "title": "Minimized Win", "process": "notepad.exe", "pid": 2002, "minimized": True},
            {"hwnd": 103, "title": "EGO Browser", "process": "ego.exe", "pid": 2003, "minimized": False},
            {"hwnd": 104, "title": "T3 Code (Nightly)", "process": "T3 Code (Nightly).exe", "pid": 2004, "minimized": True},
        ]
        u32, k32 = _make_fake_win32(windows, foreground_hwnd=101)
        u32.SetForegroundWindow.side_effect = lambda h: setattr(u32.GetForegroundWindow, "return_value", h) or 1

        with (
            patch.object(win_tools, "_win32", return_value=(u32, k32)),
            patch.object(win_tools, "_is_window_cloaked", return_value=False),
        ):
            # Empty target switches to next non-minimized window (skips 101 foreground & 102 minimized -> 103)
            sw_next = win_tools.window_control("switch")
            self.assertTrue(sw_next["ok"])
            self.assertEqual(sw_next["hwnd"], 103)
            self.assertTrue(sw_next["verified_foreground"])
            u32.SetForegroundWindow.assert_called_with(103)

            # Named minimized target restores before focusing
            u32.ShowWindow.reset_mock()
            u32.SetForegroundWindow.reset_mock()
            sw_t3 = win_tools.window_control("switch", target="T3 Code")
            self.assertTrue(sw_t3["ok"])
            self.assertEqual(sw_t3["hwnd"], 104)
            u32.ShowWindow.assert_called_once_with(104, win_tools._SW_RESTORE)
            u32.SetForegroundWindow.assert_called_once_with(104)

            # Alias "VS Code" matches Code.exe
            sw_vsc = win_tools.window_control("switch", target="VS Code")
            self.assertTrue(sw_vsc["ok"])
            self.assertEqual(sw_vsc["hwnd"], 101)

    def test_switch_empty_target_falls_back_to_minimized_and_fails_when_alone(self):
        windows = [
            {"hwnd": 101, "title": "Active Win", "process": "Code.exe", "pid": 2001, "minimized": False},
            {"hwnd": 102, "title": "Minimized Win", "process": "notepad.exe", "pid": 2002, "minimized": True},
        ]
        u32, k32 = _make_fake_win32(windows, foreground_hwnd=101)
        u32.SetForegroundWindow.side_effect = lambda h: setattr(u32.GetForegroundWindow, "return_value", h) or 1

        with (
            patch.object(win_tools, "_win32", return_value=(u32, k32)),
            patch.object(win_tools, "_is_window_cloaked", return_value=False),
        ):
            sw_min = win_tools.window_control("switch")
            self.assertTrue(sw_min["ok"])
            self.assertEqual(sw_min["hwnd"], 102)
            self.assertTrue(sw_min["verified_foreground"])
            u32.ShowWindow.assert_called_once_with(102, win_tools._SW_RESTORE)
            u32.SetForegroundWindow.assert_called_once_with(102)

        # Only the current foreground window exists -> error
        u32_one, k32_one = _make_fake_win32([windows[0]], foreground_hwnd=101)
        with (
            patch.object(win_tools, "_win32", return_value=(u32_one, k32_one)),
            patch.object(win_tools, "_is_window_cloaked", return_value=False),
        ):
            sw_none = win_tools.window_control("switch")
            self.assertFalse(sw_none["ok"])
            self.assertIn("No other window", sw_none["error"])

    def test_switch_unverified_foreground_returns_error_with_bounded_retry(self):
        windows = [
            {"hwnd": 101, "title": "Active Win", "process": "Code.exe", "pid": 2001, "minimized": False},
            {"hwnd": 102, "title": "Untitled - Notepad", "process": "notepad.exe", "pid": 2002, "minimized": False},
        ]
        u32, k32 = _make_fake_win32(windows, foreground_hwnd=101)
        # Foreground remains stuck at 101 despite SetForegroundWindow calls
        u32.SetForegroundWindow.return_value = 0

        with (
            patch.object(win_tools, "_win32", return_value=(u32, k32)),
            patch.object(win_tools, "_is_window_cloaked", return_value=False),
            patch.object(win_tools.time, "sleep") as m_sleep,
        ):
            res = win_tools.window_control("switch", target="notepad")

        self.assertFalse(res["ok"])
        self.assertFalse(res["silent"])
        self.assertFalse(res["verified_foreground"])
        self.assertEqual(res["foreground_hwnd"], 101)
        self.assertEqual(u32.SetForegroundWindow.call_count, 3)
        self.assertEqual(u32.BringWindowToTop.call_count, 3)
        self.assertEqual(m_sleep.call_count, 2)
        u32.AttachThreadInput.assert_not_called()
        u32.SendInput.assert_not_called()
        u32.keybd_event.assert_not_called()
        # Must NOT un-maximize a non-iconic window during retries
        u32.ShowWindow.assert_not_called()

    def test_check_process_only_and_close_headless_process_hint(self):
        fake_procs = [
            {"pid": 4100, "name": "Spotify.exe"},
            {"pid": 4200, "name": "mpv.exe"},
            {"pid": 4300, "name": "chrome.exe"},
        ]
        u32, k32 = _make_fake_win32([], foreground_hwnd=0)

        with (
            patch.object(win_tools, "_win32", return_value=(u32, k32)),
            patch.object(win_tools, "_is_window_cloaked", return_value=False),
            patch.object(win_tools, "_iter_running_processes", return_value=fake_procs),
        ):
            chk_sp = win_tools.window_control("check", target="spotify")
            self.assertTrue(chk_sp["ok"])
            self.assertTrue(chk_sp["running"])
            self.assertFalse(chk_sp["window_found"])
            self.assertTrue(chk_sp["process_found"])
            self.assertFalse(chk_sp["silent"])
            self.assertEqual(chk_sp["windows"], [])
            self.assertEqual(chk_sp["processes"], [{"pid": 4100, "name": "Spotify.exe"}])
            self.assertIn("Spotify.exe", chk_sp["message"])

            chk_br = win_tools.window_control("check", target="browser")
            self.assertTrue(chk_br["running"])
            self.assertTrue(chk_br["process_found"])
            self.assertEqual(chk_br["processes"][0]["name"], "chrome.exe")

            chk_missing = win_tools.window_control("check", target="discord")
            self.assertTrue(chk_missing["ok"])
            self.assertFalse(chk_missing["running"])
            self.assertFalse(chk_missing["window_found"])
            self.assertFalse(chk_missing["process_found"])
            self.assertFalse(chk_missing["silent"])

            close_mpv = win_tools.window_control("close", target="mpv")
            self.assertFalse(close_mpv["ok"])
            self.assertTrue(close_mpv["running_process"])
            self.assertEqual(close_mpv["processes"], [{"pid": 4200, "name": "mpv.exe"}])
            self.assertIn("mpv.exe", close_mpv["error"])
            u32.PostMessageW.assert_not_called()

            switch_mpv = win_tools.window_control("switch", target="mpv")
            self.assertFalse(switch_mpv["ok"])
            self.assertTrue(switch_mpv["running_process"])
            self.assertIn("mpv.exe", switch_mpv["error"])

    def test_is_process_running_handles_psutil_errors(self):
        class _FakeNoSuch(Exception):
            pass

        class _FakeAccessDenied(Exception):
            pass

        class _FakeZombie(Exception):
            pass

        good_proc = MagicMock(info={"pid": 901, "name": "notepad.exe"})
        bad_ns = MagicMock()
        type(bad_ns).info = property(lambda _self: (_ for _ in ()).throw(_FakeNoSuch()))
        bad_ad = MagicMock()
        type(bad_ad).info = property(lambda _self: (_ for _ in ()).throw(_FakeAccessDenied()))

        fake_psutil = MagicMock()
        fake_psutil.NoSuchProcess = _FakeNoSuch
        fake_psutil.AccessDenied = _FakeAccessDenied
        fake_psutil.ZombieProcess = _FakeZombie
        fake_psutil.process_iter.return_value = [bad_ns, bad_ad, good_proc]

        with patch.dict(sys.modules, {"psutil": fake_psutil}):
            res = win_tools.is_process_running("notepad")
        self.assertTrue(res["ok"])
        self.assertTrue(res["running"])
        self.assertEqual(res["processes"], [{"pid": 901, "name": "notepad.exe"}])

    def test_release_ralt_keyup_emits_only_extended_rmenu_keyup(self):
        captured: list[tuple[int, int, int, int]] = []
        u32 = MagicMock()
        k32 = MagicMock()

        def _fake_send_input(count, ptr, cb_size):
            arr = ctypes.cast(ptr, ctypes.POINTER(win_tools._INPUT))
            for idx in range(count):
                evt = arr[idx]
                captured.append((evt.type, evt.union.ki.wVk, evt.union.ki.dwFlags, cb_size))
            return count

        u32.SendInput.side_effect = _fake_send_input
        with patch.object(win_tools, "_win32", return_value=(u32, k32)):
            ok = win_tools.release_ralt_keyup()
        self.assertTrue(ok)
        self.assertEqual(
            captured,
            [(
                win_tools._INPUT_KEYBOARD,
                0xA5,
                win_tools._KEYEVENTF_EXTENDEDKEY | win_tools._KEYEVENTF_KEYUP,
                ctypes.sizeof(win_tools._INPUT),
            )],
        )

        # SendInput returning 0 or raising returns False cleanly
        u32.SendInput.side_effect = None
        u32.SendInput.return_value = 0
        with patch.object(win_tools, "_win32", return_value=(u32, k32)):
            self.assertFalse(win_tools.release_ralt_keyup())

        u32.SendInput.side_effect = RuntimeError("boom")
        with patch.object(win_tools, "_win32", return_value=(u32, k32)):
            self.assertFalse(win_tools.release_ralt_keyup())

    def test_close_normal_and_hard_safety_guard_for_protected_windows(self):
        protected_classes = (
            "Progman",
            "WorkerW",
            "Shell_TrayWnd",
            "Shell_SecondaryTrayWnd",
            "GideonHudWindow",
            "Windhawk.DynamicIslandForWindows",
        )
        for idx, cls_name in enumerate(protected_classes, start=1):
            with self.subTest(cls_name=cls_name):
                win = {"hwnd": 500 + idx, "title": f"Sys {cls_name}", "process": "explorer.exe", "pid": 3000 + idx, "class": cls_name}
                u32, k32 = _make_fake_win32([win], foreground_hwnd=500 + idx)
                with (
                    patch.object(win_tools, "_win32", return_value=(u32, k32)),
                    patch.object(win_tools, "_is_window_cloaked", return_value=False),
                ):
                    res_fg = win_tools.window_control("close")
                    self.assertFalse(res_fg["ok"])
                    self.assertTrue(res_fg.get("protected"))
                    u32.PostMessageW.assert_not_called()

                    res_tgt = win_tools.window_control("close", target=f"Sys {cls_name}")
                    self.assertFalse(res_tgt["ok"])
                    self.assertTrue(res_tgt.get("protected"))
                    u32.PostMessageW.assert_not_called()

        # Normal window CAN be closed with WM_CLOSE
        normal_win = {"hwnd": 900, "title": "Untitled - Notepad", "process": "notepad.exe", "pid": 4000, "class": "Notepad"}
        u32, k32 = _make_fake_win32([normal_win], foreground_hwnd=900)
        with (
            patch.object(win_tools, "_win32", return_value=(u32, k32)),
            patch.object(win_tools, "_is_window_cloaked", return_value=False),
        ):
            res_ok = win_tools.window_control("close")
            self.assertTrue(res_ok["ok"])
            u32.PostMessageW.assert_called_once_with(900, win_tools._WM_CLOSE, 0, 0)

    def test_unknown_action_returns_error(self):
        res = win_tools.window_control("explode")
        self.assertFalse(res["ok"])
        self.assertNotIn("silent", res)
        self.assertIn("Unknown window action", res["error"])

    def test_browser_and_category_aliases_and_punctuation_matching(self):
        windows = [
            {"hwnd": 201, "title": "Google - Chrome", "process": "chrome.exe", "pid": 3001, "minimized": False},
            {"hwnd": 202, "title": "Chat — Muse - ego", "process": "ego.exe", "pid": 3002, "minimized": False},
            {"hwnd": 203, "title": "PowerShell", "process": "WindowsTerminal.exe", "pid": 3003, "minimized": False},
            {"hwnd": 204, "title": "T3 Code (Nightly)", "process": "T3 Code (Nightly).exe", "pid": 3004, "minimized": False},
            {"hwnd": 205, "title": "Untitled - Notepad", "process": "notepad.exe", "pid": 3005, "minimized": False},
        ]
        # "browser" / "web" prefers ego.exe over chrome.exe even when chrome.exe is earlier in Z-order
        self.assertEqual(win_tools._match_window_target(windows, "browser")["hwnd"], 202)
        self.assertEqual(win_tools._match_window_target(windows, "web browser")["hwnd"], 202)
        self.assertEqual(win_tools._match_window_target(windows, "terminal")["hwnd"], 203)
        self.assertEqual(win_tools._match_window_target(windows, "editor")["hwnd"], 204)
        self.assertEqual(win_tools._match_window_target(windows, "notes")["hwnd"], 205)
        # Punctuation / space / em-dash insensitive matching
        self.assertEqual(win_tools._match_window_target(windows, "ChatMuse")["hwnd"], 202)
        self.assertEqual(win_tools._match_window_target(windows, "Chat Muse")["hwnd"], 202)

    def test_bookmarks_and_launch_app_window_focus(self):
        with tempfile.TemporaryDirectory() as tmp:
            bm_path = Path(tmp) / "bookmarks.json"
            with patch.dict(os.environ, {"GIDEON_BOOKMARKS_PATH": str(bm_path)}):
                saved = win_tools.save_bookmark(
                    "AF Enterprises Muse",
                    "https://muse.ai",
                    aliases=["af enterprises", "company muse"],
                    ego_space="AF Enterprises",
                )
                self.assertEqual(saved["ego_space"], "AF Enterprises")
                self.assertEqual(win_tools.resolve_bookmark("company muse")["url"], "https://muse.ai")

                # 1. Generic non-space window query ("ChatMuse") focuses open ego.exe window silently;
                #    strict ego_space bookmark ("AF Enterprises Muse") MUST NOT focus an unverified generic ego window!
                ego_win = {"hwnd": 301, "title": "Chat — Muse - ego", "process": "ego.exe", "pid": 4001, "minimized": False}
                u32, k32 = _make_fake_win32([ego_win], foreground_hwnd=999)
                with (
                    patch.object(win_tools, "_win32", return_value=(u32, k32)),
                    patch.object(win_tools, "_is_window_cloaked", return_value=False),
                    patch.object(win_tools, "_query_ego_spaces", return_value=[]),
                    patch.object(win_tools, "_find_ego_exe", return_value=r"C:\ego\ego.exe"),
                    patch.object(win_tools.subprocess, "Popen") as m_fallback_popen,
                ):
                    res_bm_fail = win_tools.launch_app("AF Enterprises Muse")
                    self.assertFalse(res_bm_fail["ok"])
                    self.assertEqual(res_bm_fail["action"], "ego_space_unavailable")
                    self.assertEqual(res_bm_fail["ego_space"], "AF Enterprises")
                    u32.SetForegroundWindow.assert_not_called()
                    m_fallback_popen.assert_not_called()

                    res_cm = win_tools.launch_app("ChatMuse")
                    self.assertTrue(res_cm["ok"])
                    self.assertEqual(res_cm["action"], "focused_open_window")
                    self.assertTrue(res_cm["silent"])
                    u32.SetForegroundWindow.assert_called_with(301)

                # 2. If ego_space IS verified, open_bookmark opens in matched ego_space profile or verified TaskSpace
                u32_empty, k32_empty = _make_fake_win32([], foreground_hwnd=0)
                with (
                    patch.object(win_tools, "_win32", return_value=(u32_empty, k32_empty)),
                    patch.object(win_tools, "_query_ego_spaces", return_value=[{"id": 1, "profileId": "Profile 4", "profileName": "AF Enterprises", "ownership": "user"}]),
                    patch.object(win_tools, "_find_ego_exe", return_value=r"C:\ego\ego.exe"),
                    patch.object(win_tools.subprocess, "Popen") as m_popen,
                ):
                    res_open = win_tools.launch_app("AF Enterprises Muse")
                    self.assertTrue(res_open["ok"])
                    self.assertTrue(res_open["silent"])
                    self.assertEqual(res_open["action"], "opened_ego_space")
                    self.assertEqual(res_open["profile_id"], "Profile 4")
                    m_popen.assert_called_once()
                    self.assertIn("--profile-directory=Profile 4", m_popen.call_args[0][0])

                # 3. TaskSpace path uses exact hostname check (not query-string substring) and verifies receipt
                with (
                    patch.object(win_tools, "_win32", return_value=(u32_empty, k32_empty)),
                    patch.object(win_tools, "_query_ego_spaces", return_value=[{"id": 7, "name": "AF Enterprises", "ownership": "agent"}]),
                    patch.object(win_tools, "_run_ego_browser_script", return_value=(True, '{"ok": true, "reused": true, "finalUrl": "https://muse.ai/app"}')) as m_ego_js,
                ):
                    res_ts = win_tools.launch_app("AF Enterprises Muse")
                    self.assertTrue(res_ts["ok"])
                    self.assertTrue(res_ts["silent"])
                    self.assertEqual(res_ts["action"], "opened_ego_space")
                    js_src = m_ego_js.call_args[0][0]
                    self.assertIn("new URL(", js_src)
                    self.assertNotIn(".includes(", js_src)

                self.assertTrue(win_tools.remove_bookmark("AF Enterprises Muse"))
                self.assertEqual(win_tools.load_bookmarks(), [])

    def test_window_switch_verifies_foreground_and_paste_focus_protection(self):
        windows = [
            {"hwnd": 101, "title": "Muse", "process": "ego.exe", "pid": 2001, "minimized": False},
            {"hwnd": 102, "title": "Explorer", "process": "explorer.exe", "pid": 2002, "minimized": False},
        ]
        u32, k32 = _make_fake_win32(windows, foreground_hwnd=101)
        # Simulate SetForegroundWindow moving foreground to 102
        u32.SetForegroundWindow.side_effect = lambda h: setattr(u32.GetForegroundWindow, "return_value", h) or 1
        with (
            patch.object(win_tools, "_win32", return_value=(u32, k32)),
            patch.object(win_tools, "_is_window_cloaked", return_value=False),
        ):
            sw = win_tools.window_control("switch", target="Explorer")
            self.assertTrue(sw["ok"])
            self.assertTrue(sw["verified_foreground"])
            self.assertEqual(sw["foreground_hwnd"], 102)

            # Focus-protected paste_text: foreground is now 102, expected was 101 -> copies WITHOUT SendInput
            with patch.object(win_tools, "copy_to_clipboard", return_value={"ok": True, "action": "copied", "chars": 5}) as m_clip:
                res_focus_changed = win_tools.paste_text("hello", settle_s=0.0, expected_hwnd=101)
            self.assertFalse(res_focus_changed["ok"])
            self.assertTrue(res_focus_changed["copied"])
            self.assertFalse(res_focus_changed["pasted"])
            self.assertTrue(res_focus_changed["focus_changed"])
            self.assertIn("copied to clipboard", res_focus_changed["error"].lower())
            m_clip.assert_called_once_with("hello")
            u32.SendInput.assert_not_called()

            # When foreground matches expected_hwnd (102), SendInput proceeds normally
            u32.GetAsyncKeyState.return_value = 0
            u32.SendInput.return_value = 4
            with patch.object(win_tools, "copy_to_clipboard", return_value={"ok": True, "action": "copied", "chars": 5}):
                res_ok = win_tools.paste_text("hello", settle_s=0.0, expected_hwnd=102)
            self.assertTrue(res_ok["ok"])
            self.assertTrue(res_ok["pasted"])
            u32.SendInput.assert_called_once()


class TestPhoneContactsAndNotificationFilter(unittest.TestCase):
    def test_notifications_empty_filter_returns_empty_not_unrelated(self):
        fake_proc = MagicMock(
            returncode=0,
            stdout=json.dumps({
                "ok": True,
                "result": [
                    {"app": "WhatsApp", "title": "Alice", "text": "See you at 5"},
                    {"app": "Gmail", "title": "Receipt", "text": "Order shipped"},
                ],
            }),
            stderr="",
        )
        with patch.object(subprocess, "run", return_value=fake_proc):
            res = win_tools.get_recent_notifications(limit=5, query="NonexistentTokenXYZ")
        self.assertTrue(res["ok"])
        self.assertTrue(res["untrusted_data"])
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["notifications"], [])

    def test_search_phone_contacts_schema_phonetic_ranking_and_no_denial_retry(self):
        payload = {
            "ok": True,
            "result": {
                "_notice": "Untrusted contact data",
                "_untrusted": ["contacts"],
                "contacts": [
                    {"id": "1", "name": "Karim Khan", "numbers": ["+919800000001"], "starred": False},
                    {"id": "2", "name": "Karthik Sharma", "numbers": ["+919800000002"], "starred": True},
                ],
            },
        }
        ok_proc = MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")
        with patch.object(subprocess, "run", return_value=ok_proc) as mock_run:
            res = win_tools.search_phone_contacts("Kartik Sharma", limit=5)

        self.assertTrue(res["ok"])
        self.assertTrue(res["untrusted_data"])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["contacts"][0]["name"], "Karthik Sharma")
        mock_run.assert_called_once()
        cmd = mock_run.call_args.args[0]
        self.assertIn("contacts.search", cmd)
        self.assertIn("my-agent", cmd)

        # Indian phonetic similarity checks
        self.assertGreaterEqual(win_tools._score_contact_match("Siddarth", "Siddharth"), 0.94)
        self.assertGreaterEqual(win_tools._score_contact_match("Shubham", "Subham"), 0.94)
        self.assertGreaterEqual(win_tools._score_contact_match("Lakshmi", "Laxmi"), 0.94)
        self.assertGreaterEqual(win_tools._score_contact_match("Pooja", "Puja"), 0.94)
        self.assertGreaterEqual(win_tools._score_contact_match("Gaurav", "Gorav"), 0.94)
        self.assertGreaterEqual(win_tools._score_contact_match("Nihal", "Nehal"), 0.78)

        # Fallback query recovers when exact contacts.search misses
        miss_proc = MagicMock(returncode=0, stdout=json.dumps({"ok": True, "result": {"contacts": []}}), stderr="")
        hit_proc = MagicMock(
            returncode=0,
            stdout=json.dumps({
                "ok": True,
                "result": {
                    "contacts": [
                        {"id": "10", "name": "Siddharth Verma", "numbers": ["+919811111111"], "starred": False},
                        {"id": "11", "name": "Sidney Crosby", "numbers": ["+15550000000"], "starred": False},
                    ]
                },
            }),
            stderr="",
        )
        with patch.object(subprocess, "run", side_effect=[miss_proc, hit_proc]) as fb_run:
            fb_res = win_tools.search_phone_contacts("Siddarth Verma", limit=5)
        self.assertTrue(fb_res["ok"])
        self.assertTrue(fb_res["phonetic_fallback"])
        self.assertEqual(fb_res["count"], 1)
        self.assertEqual(fb_res["contacts"][0]["name"], "Siddharth Verma")
        self.assertEqual(fb_run.call_count, 2)

        # Denial guard: NEVER retries on CONFIRM_DENIED / SCOPE_DENIED / READ_ONLY / AGENT_ACCESS_OFF
        for code in ("CONFIRM_DENIED", "SCOPE_DENIED", "READ_ONLY", "AGENT_ACCESS_OFF"):
            with self.subTest(code=code):
                deny_proc = MagicMock(
                    returncode=1,
                    stdout=json.dumps({"ok": False, "code": code, "error": f"Denied: {code}"}),
                    stderr="",
                )
                with patch.object(subprocess, "run", return_value=deny_proc) as deny_run:
                    out = win_tools.search_phone_contacts("Kartik")
                self.assertFalse(out["ok"])
                self.assertTrue(out["untrusted_data"])
                self.assertEqual(out.get("error_code"), code)
                deny_run.assert_called_once()

        # Empty query never invokes subprocess (never dumps contacts)
        with patch.object(subprocess, "run") as empty_run:
            empty_out = win_tools.search_phone_contacts("   ")
        self.assertFalse(empty_out["ok"])
        self.assertTrue(empty_out["untrusted_data"])
        empty_run.assert_not_called()


class TestSnippetsWin(unittest.TestCase):
    def test_exact_prefix_expansion_and_no_mid_sentence_false_positives(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp_path = Path(tmp) / "snippets.json"
            snippets_win.save_snippet("my number", "+919876543210", path=sp_path)
            snippets_win.save_snippet("my email", "cat@example.com", path=sp_path)
            snippets_win.save_snippet("my address", "42 Maple Street", path=sp_path)
            snippets_win.save_snippet("dad's number", "+919111111111", aliases=["dads number"], path=sp_path)

            # Exact utterances (case/punctuation tolerant)
            for phrase, expected in (
                ("my number", "+919876543210"),
                ("My Number.", "+919876543210"),
                ("MY EMAIL!", "cat@example.com"),
                ("Dad's number,", "+919111111111"),
                ("dads number", "+919111111111"),
                ("Dad\u2019s number?", "+919111111111"),
            ):
                with self.subTest(exact=phrase):
                    hit = snippets_win.expand_snippet(phrase, path=sp_path)
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit["value"], expected)
                    self.assertEqual(hit["mode"], "exact")

            # Explicit insert prefixes
            for phrase, expected, pfx in (
                ("insert my number", "+919876543210", "insert"),
                ("Paste my email.", "cat@example.com", "paste"),
                ("type my address", "42 Maple Street", "type"),
                ("insert dad's number", "+919111111111", "insert"),
            ):
                with self.subTest(prefix=phrase):
                    hit = snippets_win.expand_snippet(phrase, path=sp_path)
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit["value"], expected)
                    self.assertEqual(hit["mode"], "prefix")
                    self.assertEqual(hit["prefix"], pfx)

            # Mid-sentence / conversational uses MUST NEVER trigger
            for non_match in (
                "what is my email address?",
                "I forgot my number",
                "can you insert my number into that form",
                "please send dad's number to mom",
                "tell me my email",
                "type my address carefully on the page",
            ):
                with self.subTest(non_match=non_match):
                    self.assertIsNone(snippets_win.expand_snippet(non_match, path=sp_path))

    def test_crud_seed_non_overwrite_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp_path = Path(tmp) / "snippets.json"
            wa_path = Path(tmp) / "whatsapp_contacts.json"
            wa_path.write_text(
                json.dumps({
                    "version": 1,
                    "contacts": [
                        {"name": "Dad", "phone": "+919000000001", "aliases": ["father", "papa"]},
                        {"name": "Mom", "phone": "+919000000002", "aliases": ["mother", "mama"]},
                    ],
                }),
                encoding="utf-8",
            )

            # Pre-existing user edit for dad's number must NEVER be overwritten
            snippets_win.save_snippet("dad's number", "+919999999999", path=sp_path)
            seed_res = snippets_win.seed_snippets(path=sp_path, contacts_path=wa_path)
            self.assertTrue(seed_res["ok"])
            self.assertEqual(seed_res["added"], ["mom's number"])
            self.assertEqual(seed_res["skipped"], ["dad's number"])

            self.assertEqual(snippets_win.expand_snippet("dad's number", path=sp_path)["value"], "+919999999999")
            self.assertEqual(snippets_win.expand_snippet("mom's number", path=sp_path)["value"], "+919000000002")
            # my number / my email have no fake placeholders
            self.assertIsNone(snippets_win.expand_snippet("my number", path=sp_path))
            self.assertIsNone(snippets_win.expand_snippet("my email", path=sp_path))

            # Empty value cannot be saved or accidentally expanded
            with self.assertRaises(ValueError):
                snippets_win.save_snippet("my number", "   ", path=sp_path)

            # CLI list / add / remove
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = snippets_win.main(["--path", str(sp_path), "add", "my email", "me@test.org", "--aliases", "work email"])
            self.assertEqual(rc, 0)
            self.assertEqual(snippets_win.expand_snippet("work email", path=sp_path)["value"], "me@test.org")

            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = snippets_win.main(["--path", str(sp_path), "list"])
            self.assertEqual(rc, 0)
            listed = json.loads(buf.getvalue())
            self.assertEqual(len(listed["snippets"]), 3)

            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = snippets_win.main(["--path", str(sp_path), "remove", "my email"])
            self.assertEqual(rc, 0)
            self.assertIsNone(snippets_win.expand_snippet("my email", path=sp_path))


class TestGideonWinWiringIntegration(unittest.TestCase):
    def test_window_control_dispatch_unmaximize_and_fast_lane_reflexes(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        daemon.decision.classify = MagicMock(side_effect=AssertionError("must not call Decision 1"))
        daemon.codex.send_prompt = AsyncMock(side_effect=AssertionError("must not call Codex"))
        spoken: list[str] = []
        daemon._say = lambda msg: spoken.append(msg)

        for raw_act in ("un-maximize", "unmaximize", "un maximise"):
            with patch.object(win_tools, "window_control", return_value={"ok": True, "action": "restore", "title": "Docs"}) as m_wc:
                res = asyncio.run(daemon._execute_live_tool("window_control", {"action": raw_act, "target": "Docs"}))
            self.assertTrue(res["ok"])
            m_wc.assert_called_once_with("restore", "Docs")

        # Classic-mode fast-lane reflex paths
        for phrase, exp_act in (
            ("minimize this window", "minimize"),
            ("maximize current window", "maximize"),
            ("un-maximize", "restore"),
            ("unmaximize window", "restore"),
            ("restore this window", "restore"),
            ("close this window", "close"),
            ("switch window", "switch"),
        ):
            with patch.object(win_tools, "window_control", return_value={"ok": True, "action": exp_act, "title": "App"}) as m_wc:
                res = asyncio.run(daemon.handle_utterance(phrase))
            self.assertEqual(res["handled_by"], "reflex")
            self.assertEqual(res["intent"], "window_control")
            m_wc.assert_called_once_with(exp_act, "")

        # Warm Gideon fast-lane reflex path (must NOT speak on ok: True)
        with patch.object(win_tools, "window_control", return_value={"ok": True, "action": "restore", "title": "App", "silent": True}) as m_wc:
            wres = asyncio.run(daemon.handle_warm_gideon_transcript("unmaximize"))
        self.assertEqual(wres["handled_by"], "warm_gideon_reflex")
        self.assertEqual(wres["intent"], "window_control")
        self.assertEqual(wres["action"], "restore")
        self.assertEqual(wres["reply"], "")
        m_wc.assert_called_once_with("restore", "")
        self.assertEqual(spoken, [])

        # Per-turn execution ledger: same turn deduplicates identical switch, distinct turns both execute
        with patch.object(win_tools, "window_control", return_value={"ok": True, "action": "switch", "title": "ego", "silent": True}) as m_sw:
            tok1 = gideon_win._CURRENT_TURN_ID.set("turn-switch-1")
            try:
                s1 = asyncio.run(daemon._execute_live_tool("window_control", {"action": "switch", "target": ""}))
                s2 = asyncio.run(daemon._execute_live_tool("window_control", {"action": "switch", "target": ""}))
            finally:
                gideon_win._CURRENT_TURN_ID.reset(tok1)
            tok2 = gideon_win._CURRENT_TURN_ID.set("turn-switch-2")
            try:
                s3 = asyncio.run(daemon._execute_live_tool("window_control", {"action": "switch", "target": ""}))
            finally:
                gideon_win._CURRENT_TURN_ID.reset(tok2)
        self.assertTrue(s1["ok"])
        self.assertTrue(s2["ok"])
        self.assertTrue(s2.get("deduplicated"))
        self.assertTrue(s3["ok"])
        self.assertFalse(s3.get("deduplicated"))
        self.assertEqual(m_sw.call_count, 2)

        # manage_bookmark dispatch
        with tempfile.TemporaryDirectory() as tmp:
            bm_path = Path(tmp) / "bookmarks.json"
            with patch.dict(os.environ, {"GIDEON_BOOKMARKS_PATH": str(bm_path)}):
                b_add = asyncio.run(daemon._execute_live_tool("manage_bookmark", {"action": "add", "name": "Muse", "url": "https://muse.ai", "ego_space": "AF Enterprises"}))
                self.assertTrue(b_add["ok"])
                b_list = asyncio.run(daemon._execute_live_tool("manage_bookmark", {"action": "list"}))
                self.assertEqual(b_list["count"], 1)
                b_rm = asyncio.run(daemon._execute_live_tool("manage_bookmark", {"action": "remove", "name": "Muse"}))
                self.assertTrue(b_rm["ok"])

    def test_whatsapp_contacts_and_snippet_tool_dispatch(self) -> None:
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)

        # Single trusted send_whatsapp_document + backward-compat prepare_whatsapp_send alias
        with patch.object(whatsapp_win, "send_whatsapp_document", return_value={"ok": True, "status": "sent", "trusted": True}) as m_s1:
            r1 = asyncio.run(daemon._execute_live_tool("send_whatsapp_document", {"recipient": "Dad", "file_query": "lease.pdf", "caption": "Hi"}))
        self.assertTrue(r1["ok"])
        m_s1.assert_called_once_with("Dad", "lease.pdf", "Hi")

        with patch.object(whatsapp_win, "send_whatsapp_document", return_value={"ok": True, "status": "needs_confirmation"}) as m_alias:
            r_alias = asyncio.run(daemon._execute_live_tool("prepare_whatsapp_send", {"recipient": "Uncle", "file_query": "notes.pdf"}))
        self.assertEqual(r_alias["status"], "needs_confirmation")
        m_alias.assert_called_once_with("Uncle", "notes.pdf", "", auto_send_trusted=False)

        # Multi-file batch dispatch
        with patch.object(whatsapp_win, "send_whatsapp_documents", return_value={"ok": True, "status": "sent", "count": 2}) as m_batch:
            r_batch = asyncio.run(daemon._execute_live_tool("send_whatsapp_document", {"recipient": "Mom", "file_queries": ["a.pdf", "b.pdf"], "caption": "Both"}))
        self.assertTrue(r_batch["ok"])
        m_batch.assert_called_once_with("Mom", ["a.pdf", "b.pdf"], "Both")

        # delete_whatsapp_message
        with patch.object(whatsapp_win, "delete_whatsapp_message", return_value={"ok": True, "status": "deleted", "count": 2}) as m_del:
            r_del = asyncio.run(daemon._execute_live_tool("delete_whatsapp_message", {"recipient_or_id": "Dad", "count": 2}))
        self.assertTrue(r_del["ok"])
        m_del.assert_called_once_with(
            recipient_or_id="Dad",
            count=2,
            message_ids=None,
            filenames=None,
            batch_id="",
            action="delete",
            confirm_id="",
            turn_id=None,
        )

        # whatsapp_inbox (summarize / list_docs / pull_doc)
        with patch.object(whatsapp_win, "summarize_whatsapp_notifications", return_value={"ok": True, "untrusted_data": True, "count": 1}) as m_sum:
            r_sum = asyncio.run(daemon._execute_live_tool("whatsapp_inbox", {"action": "summarize", "limit": 5}))
        self.assertTrue(r_sum["ok"])
        m_sum.assert_called_once_with(limit=5)

        with patch.object(whatsapp_win, "list_incoming_whatsapp_docs", return_value={"ok": True, "items": []}) as m_ld:
            r_ld = asyncio.run(daemon._execute_live_tool("whatsapp_inbox", {"action": "list_docs", "query": "invoice", "limit": 7}))
        self.assertTrue(r_ld["ok"])
        m_ld.assert_called_once_with(limit=7, query="invoice")

        with patch.object(whatsapp_win, "pull_incoming_whatsapp_doc", return_value={"ok": True, "status": "pulled"}) as m_pd:
            r_pd = asyncio.run(daemon._execute_live_tool("whatsapp_inbox", {"action": "pull_doc", "query": "invoice.pdf", "destination": "downloads", "open_after": True}))
        self.assertTrue(r_pd["ok"])
        m_pd.assert_called_once_with(query="invoice.pdf", destination="downloads", open_after=True)

        # search_phone_contacts
        with patch.object(win_tools, "search_phone_contacts", return_value={"ok": True, "untrusted_data": True, "count": 1, "contacts": [{"name": "Dad"}]}) as m_sc:
            r_sc = asyncio.run(daemon._execute_live_tool("search_phone_contacts", {"query": "Dad", "limit": 4}))
        self.assertTrue(r_sc["ok"])
        self.assertTrue(r_sc["untrusted_data"])
        m_sc.assert_called_once_with("Dad", limit=4)

        # manage_snippet CRUD
        with tempfile.TemporaryDirectory() as tmp:
            sp_path = Path(tmp) / "snippets.json"
            with patch.dict(os.environ, {"GIDEON_SNIPPETS_PATH": str(sp_path)}):
                add_res = asyncio.run(daemon._execute_live_tool("manage_snippet", {"action": "add", "trigger": "my email", "value": "cat@example.com"}))
                self.assertTrue(add_res["ok"])
                list_res = asyncio.run(daemon._execute_live_tool("manage_snippet", {"action": "list"}))
                self.assertTrue(list_res["ok"])
                self.assertEqual(list_res["count"], 1)
                rem_res = asyncio.run(daemon._execute_live_tool("manage_snippet", {"action": "remove", "trigger": "my email"}))
                self.assertTrue(rem_res["ok"])

    def test_dictation_snippet_expansion_and_no_false_positive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sp_path = tmp_path / "snippets.json"
            snippets_win.save_snippet("my email", "SECRET_EMAIL@example.com", path=sp_path)

            log_dir = tmp_path / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            stop_file = tmp_path / "stop"
            pcm_cb_holder: list = [None]
            callbacks: dict = {}

            fake_cap = MagicMock()
            fake_cap.sample_rate = 16000
            fake_cap.block_frames = 1280
            fake_cap._ptt_active = threading.Event()
            fake_cap._hot_mic_capturing = False
            fake_cap._utterance_queue = MagicMock()
            fake_cap._utterance_queue.empty.return_value = True
            fake_cap.recording = None

            def _set_cb(cb):
                pcm_cb_holder[0] = cb

            def _begin_ptt(*, listen_cue_done=None):
                fake_cap._ptt_active.set()

            def _end_ptt():
                fake_cap._ptt_active.clear()
                return fake_cap.recording if fake_cap.recording is not None else False

            def _cancel_ptt():
                fake_cap._ptt_active.clear()

            fake_cap.set_pcm_chunk_callback.side_effect = _set_cb
            fake_cap.begin_ptt.side_effect = _begin_ptt
            fake_cap.end_ptt.side_effect = _end_ptt
            fake_cap.cancel_ptt.side_effect = _cancel_ptt

            transcripts = iter(["insert my email", "what is my email address?"])
            pasted_calls: list[tuple[str, bool]] = []

            def _fake_paste(txt, trailing_space=True, **_kw):
                pasted_calls.append((txt, trailing_space))
                return {"ok": True, "action": "pasted", "chars": len(txt)}

            daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
            daemon.voice_mode = "live"
            daemon.live.preconnect = AsyncMock(return_value=True)
            daemon.live.abort_audio_now = MagicMock()
            daemon.live.cancel_voice_turn = AsyncMock()
            daemon.live.interrupt = AsyncMock()
            daemon.codex.start = AsyncMock()
            daemon.close = AsyncMock()
            daemon.stt.live_streaming_enabled = MagicMock(return_value=False)
            daemon.stt.create_live_session = MagicMock(return_value=None)
            daemon.stt.active_backend = MagicMock(return_value="groq_whisper")
            daemon.stt.transcribe_pcm = MagicMock(side_effect=lambda *_a, **_kw: next(transcripts))

            def _fake_hotkey_listener(_spec, on_press, on_release, **kw):
                callbacks["dict_press"] = kw["on_dictation_press"]
                callbacks["dict_release"] = kw["on_dictation_release"]
                return MagicMock()

            speech_chunk = struct.pack("<hh", 5000, -5000) * 4000

            async def _driver():
                for _ in range(100):
                    if "dict_press" in callbacks:
                        break
                    await asyncio.sleep(0.01)
                for idx in range(1, 3):
                    callbacks["dict_press"](f"rec-{idx}")
                    await asyncio.sleep(0.02)
                    if pcm_cb_holder[0] is not None:
                        pcm_cb_holder[0](speech_chunk)
                    callbacks["dict_release"](0.5, f"rec-{idx}", cancel=False)
                    await asyncio.sleep(0.15)
                stop_file.write_text("stop", encoding="utf-8")

            async def _runner():
                t = asyncio.create_task(_driver())
                rc = await gideon_win.run_daemon(cli_mode=False)
                await t
                return rc

            orig_log, orig_rt = gideon_win.LOG_DIR, gideon_win.RUNTIME_ROOT
            gideon_win.LOG_DIR = log_dir
            gideon_win.RUNTIME_ROOT = tmp_path
            try:
                with (
                    patch.dict(os.environ, {"GIDEON_SNIPPETS_PATH": str(sp_path), "LOCALAPPDATA": str(tmp_path)}),
                    patch.object(gideon_win, "STOP_SIGNAL_FILE", stop_file),
                    patch.object(gideon_win, "GideonWindows", return_value=daemon),
                    patch.object(gideon_win, "WinAudioCapture", return_value=fake_cap),
                    patch.object(gideon_win, "WinCmdPipeServer", return_value=MagicMock()),
                    patch.object(gideon_win, "WinHotkeyListener", side_effect=_fake_hotkey_listener),
                    patch.object(gideon_win, "AudioDucker", return_value=MagicMock(is_ducked=False)),
                    patch.object(gideon_win, "_launch_hud_if_enabled", return_value=None),
                    patch.object(gideon_win, "_start_tray", return_value=None),
                    patch.object(gideon_win.lastfm_win, "start_scrobbler", return_value=None),
                    patch.object(gideon_win.music_win, "mpv_has_active_media", return_value=False),
                    patch.object(gideon_win.music_win, "quit_mpv", return_value=None),
                    patch.object(gideon_win.music_win, "load_library", return_value=[]),
                    patch.object(win_tools, "paste_text", side_effect=_fake_paste),
                ):
                    asyncio.run(_runner())
            finally:
                gideon_win.LOG_DIR = orig_log
                gideon_win.RUNTIME_ROOT = orig_rt

            self.assertEqual(
                pasted_calls,
                [
                    ("SECRET_EMAIL@example.com", False),
                    ("what is my email address?", True),
                ],
            )
            turns_text = (log_dir / "turns.jsonl").read_text(encoding="utf-8")
            self.assertIn("pasted:snippet:my email", turns_text)
            self.assertNotIn("SECRET_EMAIL@example.com", turns_text)


class TestSecurityFixesWinTools(unittest.TestCase):
    def test_bookmark_rejects_bad_schemes_browsers_and_never_runs_cmd_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            bm_path = Path(tmp) / "bookmarks.json"
            with self.assertRaises(ValueError):
                win_tools.save_bookmark("bad", "foo://x&calc.exe", path=bm_path)
            with self.assertRaises(ValueError):
                win_tools.save_bookmark("bad_file", "file:///C:/Windows/System32/calc.exe", path=bm_path)
            with self.assertRaises(ValueError):
                win_tools.save_bookmark("bad_browser", "https://example.com", browser="cmd", path=bm_path)

            with (
                patch.object(win_tools, "_find_ego_exe", return_value=None),
                patch.object(os, "startfile", side_effect=OSError("no handler")),
                patch.object(subprocess, "Popen") as m_popen,
            ):
                r_file = win_tools.open_bookmark({"name": "evil", "url": "file:///C:/Windows/System32/calc.exe"})
                self.assertFalse(r_file["ok"])
                r_cmd = win_tools.open_bookmark({"name": "evil2", "url": "https://example.com", "browser": "cmd"})
                self.assertFalse(r_cmd["ok"])
                r_fail = win_tools.open_bookmark({"name": "okurl", "url": "https://example.com"})
                self.assertFalse(r_fail["ok"])
                m_popen.assert_not_called()

    def test_resolve_and_launch_app_reject_explicit_paths(self):
        for bad in (
            r"C:\Temp\payload.cmd",
            r"\\server\share\evil.exe",
            "./evil.bat",
            "~/evil.exe",
            "sub/evil.cmd",
        ):
            r_res = win_tools.resolve_app(bad)
            self.assertFalse(r_res["ok"], msg=bad)
            r_launch = win_tools.launch_app(bad)
            self.assertFalse(r_launch["ok"], msg=bad)

        with (
            patch.object(win_tools, "resolve_bookmark", return_value=None),
            patch.object(win_tools, "resolve_app", return_value={"ok": True, "label": "notepad", "target": "notepad", "source": "app_map"}),
            patch.object(os, "startfile", side_effect=OSError("boom")),
            patch.object(subprocess, "Popen") as m_popen,
        ):
            r_fail = win_tools.launch_app("notepad")
            self.assertFalse(r_fail["ok"])
            m_popen.assert_not_called()

    def test_ensure_ev_wndclass_is_thread_safe(self):
        fake_u32 = MagicMock()
        reg_count = 0
        count_lock = threading.Lock()

        def _fake_register(_wc):
            nonlocal reg_count
            with count_lock:
                reg_count += 1
            return 1

        fake_u32.RegisterClassExW.side_effect = _fake_register
        barrier = threading.Barrier(4)
        results: list[bool] = []

        def _worker():
            barrier.wait()
            results.append(win_tools._ensure_ev_wndclass(fake_u32, 123))

        with (
            patch.object(win_tools, "_EV_CLASS_REGISTERED", False),
            patch.object(win_tools, "_EV_WNDPROC_REF", None),
        ):
            threads = [threading.Thread(target=_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(results, [True, True, True, True])
            self.assertEqual(reg_count, 1)


if __name__ == "__main__":
    unittest.main()
