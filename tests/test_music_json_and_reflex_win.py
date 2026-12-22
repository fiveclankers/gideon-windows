import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import music_win
import reflex_win
import gideon_win


class TestReflexWinLeadingAckNormalization(unittest.TestCase):
    def test_listening_cue_before_unambiguous_shuffle_phrases_hits_tier0(self):
        hits = [
            "Yes? Play something.",
            "Yes, play something",
            "yes. play some music!",
            "Yes! Put on some music.",
            "Yes, put on something.",
            "Yes play music",
            "Hey Gideon, yes? Play something.",
            "Yes? Hey Gideon, play something.",
            "Ready. Play something.",
            "Yeah, go. Play something.",
            "Yeah? Play something.",
        ]
        for phrase in hits:
            with self.subTest(phrase=phrase):
                res = reflex_win.parse_tier0(phrase)
                self.assertEqual(
                    res,
                    {"intent": "music_play_local_shuffle", "summary": "playing local library"},
                )

    def test_listening_cue_does_not_broaden_other_intents_or_non_shuffle_phrases(self):
        non_hits = [
            "Yes",
            "Yes?",
            "Yes.",
            "Yes, pause",
            "Yes, resume",
            "Yes, skip",
            "Yes, mute",
            "Yes, stop music",
            "Yes, bye",
            "Yes, bye bye",
            "Yes? Play something moody and late night.",
            "Yes, play Taylor Swift",
            "Yes, play arctic monkeys",
            "Yes, ask antigravity to check my disk",
            "Yesterday, play something",
            "Ready. Play Something In The Way.",
            "Not ready. Play something.",
            "Yeah, go. Pause music.",
        ]
        for phrase in non_hits:
            with self.subTest(phrase=phrase):
                self.assertIsNone(reflex_win.parse_tier0(phrase))
        self.assertFalse(reflex_win.is_dismissal("Yes, bye"))

    def test_prefixed_voice_command_confirms_verified_local_shuffle(self):
        daemon = gideon_win.GideonWindows(speak_enabled=False)
        started = {"ok": True, "queue_count": 50, "active_track": {"title": "A Track"}}
        try:
            with (
                patch.object(daemon, "_run_music", new=AsyncMock(return_value=started)) as play,
                patch.object(daemon, "_record_turn_diag") as record,
                patch.object(daemon.decision, "classify", side_effect=AssertionError("must bypass Decision 1")),
            ):
                result = asyncio.run(daemon.handle_utterance("Yeah, go. Play something.", source="voice"))
                play.assert_awaited_once_with("play", "--shuffle")
                self.assertEqual(result["reply"], "Shuffling 50 local tracks.")
                self.assertIn("Playing: A Track", record.call_args.args[0]["execution_status"])
        finally:
            asyncio.run(daemon.close())

    def test_parse_fast_media_control_matches_imperatives_and_rejects_chatter(self):
        matches = [
            ("Pause the music.", {"action": "pause"}),
            ("Hey Gideon, pause the music please.", {"action": "pause"}),
            ("Resume the music", {"action": "resume"}),
            ("Unpause playback", {"action": "resume"}),
            ("Toggle music", {"action": "toggle"}),
            ("Play/pause", {"action": "toggle"}),
            ("Stop the music.", {"action": "stop"}),
            ("Turn off the music", {"action": "stop"}),
            ("Skip this song", {"action": "next"}),
            ("Next track", {"action": "next"}),
            ("Previous song", {"action": "previous"}),
            ("Go back a track", {"action": "previous"}),
        ]
        for phrase, expected in matches:
            with self.subTest(phrase=phrase):
                self.assertEqual(reflex_win.parse_fast_media_control(phrase), expected)

        non_matches = [
            "I love pausing to listen to music",
            "Can you pause the music when I leave?",
            "Did you pause the music?",
            "What song is playing?",
            "Hold on, let me think",
            "Play something",
            "Turn it off",
        ]
        for phrase in non_matches:
            with self.subTest(phrase=phrase):
                self.assertIsNone(reflex_win.parse_fast_media_control(phrase))


class TestMusicWinJsonAndExceptions(unittest.TestCase):
    def test_as_json_cp1252_stdout_preserves_unicode_losslessly(self):
        buf = io.BytesIO()
        cp1252_out = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
        payload = {
            "ok": True,
            "source": "online",
            "playing": True,
            "artist": "tofubeats",
            "title": "水星 ♪",
            "display": "tofubeats — 水星 ♪",
        }
        with patch.object(sys, "stdout", cp1252_out):
            music_win.as_json(payload)
            cp1252_out.flush()

        raw_bytes = buf.getvalue()
        decoded_cp1252 = raw_bytes.decode("cp1252")
        decoded_utf8 = raw_bytes.decode("utf-8")
        self.assertEqual(json.loads(decoded_cp1252), payload)
        self.assertEqual(json.loads(decoded_utf8), payload)

    def test_as_json_utf8_stdout_handles_unpaired_surrogate(self):
        buf = io.BytesIO()
        utf8_out = io.TextIOWrapper(buf, encoding="utf-8", errors="strict")
        payload = {"ok": True, "title": "bad\ud800title"}
        with patch.object(sys, "stdout", utf8_out):
            music_win.as_json(payload)
            utf8_out.flush()
        parsed = json.loads(buf.getvalue().decode("utf-8"))
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["title"], "bad\ud800title")

    def test_cmd_online_cp1252_stdout_after_simulated_mpv_playback(self):
        buf = io.BytesIO()
        cp1252_out = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
        mpv_calls: list[tuple] = []

        class _FakeMPV:
            def connect(self):
                return True

            def close(self):
                pass

            def command(self, cmd, *args):
                mpv_calls.append((cmd, *args))
                return None

            def get(self, name, default=None):
                if name == "idle-active":
                    return False
                if name == "path":
                    return "https://audio.example/stream"
                if name == "pause":
                    return False
                if name == "time-pos":
                    return 0.25
                return default

            def set(self, name, value):
                mpv_calls.append(("set_property", name, value))
                return None

        fake_item = {
            "id": "vid12345678",
            "watch_url": "https://www.youtube.com/watch?v=vid12345678",
            "title": "東京フラッシュ ♪",
            "artist": "Vaundy",
        }
        fake_extracted = {
            "id": "vid12345678",
            "watch_url": fake_item["watch_url"],
            "stream_url": "https://audio.example/stream",
            "artist": "Vaundy",
            "title": "東京フラッシュ ♪",
            "display": "Vaundy — 東京フラッシュ ♪",
            "duration": 250,
        }

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(music_win, "RUNTIME_DIR", Path(tmp)),
                patch.object(music_win, "_PLAYBACK_GEN_PATH", Path(tmp) / "music-mpv.gen"),
                patch.object(music_win, "_online_search", return_value=[fake_item]),
                patch.object(music_win, "_extract_online_stream", return_value=fake_extracted),
                patch.object(music_win, "mpv_client", return_value=_FakeMPV()),
                patch.object(sys, "stdout", cp1252_out),
            ):
                rc = music_win.main(["online", "Vaundy Tokyo Flash", "--json"])
                cp1252_out.flush()

        self.assertEqual(rc, 0)
        self.assertTrue(any(c[0] == "loadfile" for c in mpv_calls))
        parsed = json.loads(buf.getvalue().decode("cp1252"))
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["display"], "Vaundy — 東京フラッシュ ♪")
        self.assertEqual(parsed["title"], "東京フラッシュ ♪")

    def test_parser_errors_emit_valid_json_on_cp1252_including_unicode_args(self):
        for bad_argv in (
            ["play", "--unknown-flag", "--json"],
            ["play", "--unknown-東京", "--json"],
            ["play", "--limit", "-5", "--json"],
            ["--json", "play", "--limit", "-5"],
        ):
            with self.subTest(bad_argv=bad_argv):
                buf = io.BytesIO()
                cp1252_out = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
                err_buf = io.BytesIO()
                cp1252_err = io.TextIOWrapper(err_buf, encoding="cp1252", errors="strict")
                with patch.object(sys, "stdout", cp1252_out), patch.object(sys, "stderr", cp1252_err):
                    with self.assertRaises(SystemExit) as ctx:
                        music_win.main(bad_argv)
                    cp1252_out.flush()
                    cp1252_err.flush()
                self.assertEqual(ctx.exception.code, 1)
                parsed = json.loads(buf.getvalue().decode("cp1252"))
                self.assertFalse(parsed["ok"])
                self.assertTrue(parsed["error"])

    def test_subprocess_cli_parser_error_and_unicode_find_under_cp1252_pipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "Music"
            meta_dir = music_dir / ".music-meta"
            meta_dir.mkdir(parents=True)
            song = music_dir / "Vaundy" / "strobo" / "01 Tokyo.flac"
            song.parent.mkdir(parents=True)
            song.write_bytes(b"fLaC")
            (meta_dir / "tracks.json").write_text(
                json.dumps(
                    {
                        "tracks": [
                            {
                                "artist": "Vaundy",
                                "title": "東京フラッシュ ♪",
                                "album": "strobo",
                                "path": str(song),
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "cp1252"
            env.pop("PYTHONUTF8", None)
            env["GIDEON_MUSIC_DIR"] = str(music_dir)
            env["LOCALAPPDATA"] = str(root / "LocalAppData")

            proc_find = subprocess.run(
                [sys.executable, str(ROOT / "music_win.py"), "find", "Vaundy", "--json"],
                capture_output=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(proc_find.returncode, 0, msg=proc_find.stderr)
            parsed_find = json.loads(proc_find.stdout.decode("cp1252"))
            self.assertTrue(parsed_find["ok"])
            self.assertEqual(parsed_find["matches"][0]["title"], "東京フラッシュ ♪")

            proc_err = subprocess.run(
                [sys.executable, str(ROOT / "music_win.py"), "play", "--bogus-arg", "--json"],
                capture_output=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(proc_err.returncode, 1)
            parsed_err = json.loads(proc_err.stdout.decode("cp1252"))
            self.assertFalse(parsed_err["ok"])
            self.assertIn("bogus-arg", parsed_err["error"])

    def test_music_error_and_unexpected_exception_semantics_and_logging(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime_dir = Path(tmp)
            # 1. Known MusicError preserves exit code & error format
            out_buf = io.BytesIO()
            err_buf = io.BytesIO()
            out_w = io.TextIOWrapper(out_buf, encoding="cp1252")
            err_w = io.TextIOWrapper(err_buf, encoding="cp1252")
            with (
                patch.object(music_win, "RUNTIME_DIR", runtime_dir),
                patch.object(music_win, "cmd_status", side_effect=music_win.MusicError("bad 水", code=2)),
                patch.object(sys, "stdout", out_w),
                patch.object(sys, "stderr", err_w),
            ):
                rc_json = music_win.main(["status", "--json"])
                rc_human = music_win.main(["status"])
                out_w.flush()
                err_w.flush()
            self.assertEqual(rc_json, 2)
            self.assertEqual(rc_human, 2)
            self.assertEqual(json.loads(out_buf.getvalue().decode("cp1252")), {"ok": False, "error": "bad 水"})
            self.assertIn("music_win: bad", err_buf.getvalue().decode("cp1252"))

            # 2. Unexpected Exception emits concise message without traceback and logs full diagnostic locally
            out_buf2 = io.BytesIO()
            err_buf2 = io.BytesIO()
            out_w2 = io.TextIOWrapper(out_buf2, encoding="cp1252")
            err_w2 = io.TextIOWrapper(err_buf2, encoding="cp1252")
            with (
                patch.object(music_win, "RUNTIME_DIR", runtime_dir),
                patch.object(music_win, "cmd_status", side_effect=RuntimeError("pipe broke\nline two")),
                patch.object(sys, "stdout", out_w2),
                patch.object(sys, "stderr", err_w2),
            ):
                rc_u_json = music_win.main(["status", "--json"])
                rc_u_human = music_win.main(["status"])
                out_w2.flush()
                err_w2.flush()
            self.assertEqual(rc_u_json, 1)
            self.assertEqual(rc_u_human, 1)
            parsed_u = json.loads(out_buf2.getvalue().decode("cp1252"))
            self.assertEqual(parsed_u, {"ok": False, "error": "The music command could not finish."})
            err_txt = err_buf2.getvalue().decode("cp1252")
            self.assertIn("music_win: The music command could not finish.", err_txt)
            self.assertNotIn("Traceback", err_txt)

            log_text = (runtime_dir / "music-win.log").read_text(encoding="utf-8")
            self.assertIn("Traceback (most recent call last):", log_text)
            self.assertIn("RuntimeError: pipe broke", log_text)

    def test_cmd_play_local_unicode_cp1252_stdout_and_human_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "Music"
            song = music_dir / "Vaundy" / "strobo" / "01 Tokyo.flac"
            song.parent.mkdir(parents=True)
            song.write_bytes(b"fLaC")
            meta_dir = music_dir / ".music-meta"
            meta_dir.mkdir(parents=True)
            (meta_dir / "tracks.json").write_text(
                json.dumps(
                    {
                        "tracks": [
                            {
                                "artist": "Vaundy",
                                "title": "東京フラッシュ ♪",
                                "album": "strobo",
                                "path": str(song),
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            class _FakeMPV:
                def connect(self):
                    return True
                def close(self):
                    pass
                def command(self, *args):
                    return None
                def set(self, *args):
                    return None
                def get(self, name, default=None):
                    if name == "playlist-count":
                        return 1
                    if name == "path":
                        return str(song)
                    if name == "idle-active":
                        return False
                    if name == "pause":
                        return False
                    if name == "time-pos":
                        return 0.1
                    return default

            runtime_dir = root / "runtime"
            out_buf = io.BytesIO()
            out_w = io.TextIOWrapper(out_buf, encoding="cp1252", errors="strict")
            with (
                patch.object(music_win, "MUSIC_DIR", music_dir),
                patch.object(music_win, "INDEX_PATH", meta_dir / "tracks.json"),
                patch.object(music_win, "RUNTIME_DIR", runtime_dir),
                patch.object(music_win, "QUEUE_FILE", runtime_dir / "music-queue.m3u"),
                patch.object(music_win, "_PLAYBACK_GEN_PATH", runtime_dir / "music-mpv.gen"),
                patch.object(music_win, "mpv_client", return_value=_FakeMPV()),
                patch.object(sys, "stdout", out_w),
            ):
                rc_json = music_win.main(["play", "--path", str(song), "--json"])
                rc_human = music_win.main(["play", "--path", str(song)])
                out_w.flush()

            self.assertEqual(rc_json, 0)
            self.assertEqual(rc_human, 0)
            lines = out_buf.getvalue().decode("cp1252").splitlines()
            self.assertEqual(len(lines), 2)
            parsed = json.loads(lines[0])
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["tracks"][0]["title"], "東京フラッシュ ♪")
            self.assertIn("Playing 1 track", lines[1])


class TestPlaySomethingInstantShuffleAllModes(unittest.TestCase):
    def test_reflex_matches_all_generic_shuffle_phrases_and_rejects_specific_ones(self):
        hits = [
            "play something",
            "Play something.",
            "play something locally",
            "play some music",
            "put on some music",
            "put something on",
            "put some music on",
            "play music",
            "shuffle",
            "shuffle music",
            "shuffle my library",
            "shuffle local music",
            "play local music",
            "play random music",
            "play a song",
            "play a random song",
            "play a track",
            "play a random track",
            "play something for me",
            "play something please",
            "play something now",
            "play something locally please",
            "Can you play something?",
            "Could you put on some music please?",
            "Just play something.",
            "Hey Gideon, play something",
            "Gideon, play something",
            "Hey Jori, play something",
            "Jori, shuffle my library please",
            "Yes? Play something.",
            "Yeah, go. Play something.",
        ]
        for phrase in hits:
            with self.subTest(phrase=phrase):
                expected = {"intent": "music_play_local_shuffle", "summary": "playing local library"}
                self.assertEqual(reflex_win.parse_fast_local_shuffle(phrase), expected)
                self.assertEqual(reflex_win.parse_tier0(phrase), expected)

        non_hits = [
            "play something by Radiohead",
            "play something by Daft Punk",
            "play something by the beatles",
            "play something chill",
            "play something upbeat",
            "play something moody and late night",
            "play chill music",
            "play some jazz",
            "play arctic monkeys",
            "play Stranger",
            "Ready. Play Something In The Way.",
            "Not ready. Play something.",
            "shuffle the queue",
            "play the next song",
            "What did you play?",
        ]
        for phrase in non_hits:
            with self.subTest(phrase=phrase):
                self.assertIsNone(reflex_win.parse_fast_local_shuffle(phrase))
                self.assertIsNone(reflex_win.parse_tier0(phrase))

    def test_shuffle_limit_is_50_to_100_and_caps_at_library_size(self):
        self.assertGreaterEqual(music_win.DEFAULT_SHUFFLE_LIMIT, 50)
        self.assertLessEqual(music_win.DEFAULT_SHUFFLE_LIMIT, 100)

        fake_tracks_120 = [
            {"id": i, "artist": f"Artist {i}", "title": f"Track {i}", "path": f"C:/Music/t{i}.flac"}
            for i in range(120)
        ]
        ns = music_win.argparse.Namespace(
            path=None, search=None, artist=None, genre=None, mood=None,
            playlist=None, track=None, album=None, shuffle=True, limit=None,
        )
        with patch.object(music_win, "load_library", return_value=({"tracks": fake_tracks_120}, fake_tracks_120)):
            selected, meta = music_win.select_tracks(ns)
        self.assertTrue(meta["shuffle"])
        self.assertEqual(len(selected), music_win.DEFAULT_SHUFFLE_LIMIT)

        fake_tracks_30 = fake_tracks_120[:30]
        with patch.object(music_win, "load_library", return_value=({"tracks": fake_tracks_30}, fake_tracks_30)):
            selected_small, _ = music_win.select_tracks(ns)
        self.assertEqual(len(selected_small), 30)

    def test_normalize_play_music_request_handles_generic_and_preserves_specific(self):
        for query, mode, utt in (
            ("a song", "auto", "Play a song."),
            ("a random song", "auto", "Play a random song."),
            ("put something on", "auto", "Put something on."),
            ("some tunes", "auto", "Play some tunes."),
            ("something to listen to", "auto", "Play something to listen to."),
            ("popular music", "online", "Play something."),
            ("", "shuffle", "Play something."),
        ):
            with self.subTest(query=query, mode=mode):
                self.assertEqual(
                    music_win.normalize_play_music_request(query, mode, user_utterance=utt),
                    ("shuffle", ""),
                )

        self.assertEqual(
            music_win.normalize_play_music_request("something by Daft Punk", "auto", user_utterance="Play something by Daft Punk."),
            ("auto", "something by Daft Punk"),
        )
        self.assertEqual(
            music_win.normalize_play_music_request("chill", "auto", user_utterance="Play something chill."),
            ("auto", "chill"),
        )
        self.assertEqual(
            music_win.normalize_play_music_request("anything", "online", user_utterance="Play anything"),
            ("online", "anything"),
        )

    def test_live_tool_and_zero_tool_safety_net_shuffle_50_to_100_without_online(self):
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        fake_res = {
            "ok": True,
            "queue_count": music_win.DEFAULT_SHUFFLE_LIMIT,
            "active_track": {"title": "Track A", "artist": "Artist A"},
        }
        try:
            with (
                patch.object(music_win, "play_local_inprocess", return_value=fake_res) as m_local,
                patch.object(music_win, "_play_online", side_effect=AssertionError("Must never search online")) as m_online,
            ):
                daemon.live._turn_input_parts = ["Play a random song."]
                res_tool = asyncio.run(daemon._execute_live_tool("play_music", {"mode": "auto", "query": "a random song", "count": 1}))
                self.assertTrue(res_tool["ok"])
                self.assertEqual(res_tool["source"], "local")
                self.assertEqual(res_tool["queue_count"], music_win.DEFAULT_SHUFFLE_LIMIT)
                m_local.assert_called_with(shuffle=True, limit=music_win.DEFAULT_SHUFFLE_LIMIT)

                # 0-tool Live turn safety net catches generic shuffle
                m_local.reset_mock()
                res_turn = asyncio.run(
                    daemon.handle_live_voice_turn(
                        {"outcome": "ok", "transcript": "Hey Jori, play something.", "reply": "", "tool_calls": []}
                    )
                )
                self.assertIsNotNone(res_turn["safety_net"])
                self.assertEqual(res_turn["safety_net"]["kind"], "music_shuffle")
                self.assertTrue(res_turn["safety_net"]["ok"])
                self.assertTrue(res_turn["refresh_mpv"])
                m_local.assert_called_once_with(shuffle=True, limit=music_win.DEFAULT_SHUFFLE_LIMIT)

                # 0-tool Live turn safety net must NOT trigger on specific artist request
                m_local.reset_mock()
                res_specific = asyncio.run(
                    daemon.handle_live_voice_turn(
                        {"outcome": "ok", "transcript": "Play something by Radiohead.", "reply": "", "tool_calls": []}
                    )
                )
                self.assertIsNone(res_specific["safety_net"])
                m_local.assert_not_called()
                m_online.assert_not_called()
        finally:
            asyncio.run(daemon.close())

    def test_warm_gideon_and_classic_mode_instant_shuffle_bypass_codex_and_subprocess(self):
        daemon = gideon_win.GideonWindows(speak_enabled=False, track_pids=False)
        fake_res = {
            "ok": True,
            "queue_count": music_win.DEFAULT_SHUFFLE_LIMIT,
            "active_track": {"title": "Track B", "artist": "Artist B"},
        }
        try:
            with (
                patch.object(music_win, "play_local_inprocess", return_value=fake_res) as m_local,
                patch.object(music_win, "_play_online", side_effect=AssertionError("Must never search online")),
                patch.object(daemon, "run_gideon_handoff", new=AsyncMock(side_effect=AssertionError("Must bypass Codex/Hydrogen"))) as m_handoff,
                patch.object(daemon.decision, "classify", side_effect=AssertionError("Must bypass Decision 1")),
                patch.object(asyncio, "create_subprocess_exec", side_effect=AssertionError("Must run in-process without subprocess")),
                patch.object(daemon, "_record_turn_diag"),
            ):
                # Warm Gideon follow-up hits warm_gideon_reflex immediately
                for phrase in ("play something", "Hey Gideon, shuffle my library please", "play a random song"):
                    res_warm = asyncio.run(daemon._handle_warm_gideon_transcript_impl(phrase))
                    self.assertEqual(res_warm["handled_by"], "warm_gideon_reflex")
                    self.assertEqual(res_warm["intent"], "music_play_local_shuffle")
                    self.assertTrue(res_warm["refresh_mpv"])
                    self.assertEqual(res_warm["reply"], f"Shuffling {music_win.DEFAULT_SHUFFLE_LIMIT} local tracks.")

                # Classic Tier-0 hits in-process shuffle directly
                res_classic = asyncio.run(daemon.handle_utterance("Jori, play something locally please", source="voice"))
                self.assertEqual(res_classic["handled_by"], "tier0")
                self.assertEqual(res_classic["intent"], "music_play_local_shuffle")
                self.assertEqual(res_classic["reply"], f"Shuffling {music_win.DEFAULT_SHUFFLE_LIMIT} local tracks.")

                self.assertEqual(m_local.call_count, 4)
                for c in m_local.call_args_list:
                    self.assertTrue(c.kwargs["shuffle"])
                    self.assertEqual(c.kwargs["limit"], music_win.DEFAULT_SHUFFLE_LIMIT)
                    for filter_key in ("path", "search", "artist", "genre", "mood", "playlist"):
                        self.assertIsNone(c.kwargs.get(filter_key))
                    self.assertFalse(c.kwargs.get("append", False))
                m_handoff.assert_not_awaited()
        finally:
            asyncio.run(daemon.close())


if __name__ == "__main__":
    unittest.main(verbosity=2)
