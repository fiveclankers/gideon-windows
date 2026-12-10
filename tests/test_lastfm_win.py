import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import lastfm_win


class TestLastFmConfigAndOptIn(unittest.TestCase):
    def test_disabled_by_default_and_start_scrobbler_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_path = Path(tmp) / "gideon-win" / "lastfm_session.json"
            with mock.patch.dict(
                os.environ,
                {
                    "LOCALAPPDATA": tmp,
                    "GIDEON_LASTFM_ENABLED": "",
                    "GIDEON_LASTFM_API_KEY": "",
                    "GIDEON_LASTFM_API_SECRET": "",
                    "GIDEON_LASTFM_SESSION_KEY": "",
                },
                clear=False,
            ):
                cfg = lastfm_win.resolve_config(session_path=session_path)
                self.assertFalse(cfg.enabled)
                self.assertFalse(cfg.is_ready)

                with mock.patch.object(lastfm_win, "load_env_file"), mock.patch.object(
                    lastfm_win.LastFmClient, "call", side_effect=AssertionError("must not call Last.fm")
                ):
                    self.assertIsNone(lastfm_win.start_scrobbler(threading.Event()))

    def test_explicit_disable_overrides_stored_session_and_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_path = Path(tmp) / "lastfm_session.json"
            lastfm_win.write_session_file(
                {"enabled": True, "username": "cat", "session_key": "sk_123"},
                path=session_path,
            )
            env = {
                "GIDEON_LASTFM_ENABLED": "0",
                "GIDEON_LASTFM_API_KEY": "key_123",
                "GIDEON_LASTFM_API_SECRET": "sec_123",
            }
            cfg = lastfm_win.resolve_config(env=env, session_path=session_path)
            self.assertFalse(cfg.enabled)
            self.assertTrue(cfg.has_credentials)
            self.assertFalse(cfg.is_ready)

    def test_opted_in_with_session_and_env_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_path = Path(tmp) / "lastfm_session.json"
            lastfm_win.write_session_file(
                {"enabled": True, "username": "alice", "session_key": "sk_stored"},
                path=session_path,
            )
            env = {
                "GIDEON_LASTFM_API_KEY": "key_123",
                "GIDEON_LASTFM_API_SECRET": "sec_123",
            }
            cfg = lastfm_win.resolve_config(env=env, session_path=session_path)
            self.assertTrue(cfg.enabled)
            self.assertTrue(cfg.is_ready)
            self.assertEqual(cfg.username, "alice")
            self.assertEqual(cfg.session_key, "sk_stored")


class TestLastFmSignatureAndAuth(unittest.TestCase):
    def test_api_sig_excludes_format_callback_and_sorts_keys(self):
        params = {
            "track[0]": "505",
            "artist[0]": "Arctic Monkeys",
            "timestamp[0]": "1700000000",
            "method": "track.scrobble",
            "api_key": "mykey",
            "sk": "mysk",
            "format": "json",
            "callback": "cb",
            "api_sig": "ignored",
        }
        import hashlib

        expected_raw = (
            "api_keymykey"
            "artist[0]Arctic Monkeys"
            "methodtrack.scrobble"
            "skmysk"
            "timestamp[0]1700000000"
            "track[0]505"
            "mysecret"
        )
        expected = hashlib.md5(expected_raw.encode("utf-8")).hexdigest()
        self.assertEqual(lastfm_win.sign_params(params, "mysecret"), expected)

    def test_desktop_auth_flow_get_token_and_get_session(self):
        calls = []

        def fake_transport(url, http_method, form_params, timeout_s):
            calls.append((url, http_method, dict(form_params), timeout_s))
            if form_params["method"] == "auth.getToken":
                return 200, json.dumps({"token": "tok_abc"})
            if form_params["method"] == "auth.getSession":
                return 200, json.dumps({"session": {"name": "cat", "key": "sk_xyz", "subscriber": 0}})
            raise AssertionError(f"Unexpected method: {form_params['method']}")

        client = lastfm_win.LastFmClient("key_1", "sec_1", transport=fake_transport)
        token = client.get_token()
        self.assertEqual(token, "tok_abc")
        auth_url = client.build_auth_url(token)
        self.assertEqual(auth_url, "https://www.last.fm/api/auth/?api_key=key_1&token=tok_abc")
        session = client.get_session(token)
        self.assertEqual(session, {"username": "cat", "session_key": "sk_xyz", "subscriber": 0})
        self.assertEqual(calls[0][1], "GET")
        self.assertEqual(calls[1][1], "GET")
        self.assertTrue(calls[0][0].startswith("https://"))
        self.assertEqual(calls[1][2]["api_sig"], lastfm_win.sign_params(calls[1][2], "sec_1"))

    def test_scrobble_payload_verification_and_bounded_retry(self):
        calls = []

        def flaky_transport(url, http_method, form_params, timeout_s):
            calls.append((url, http_method, dict(form_params), timeout_s))
            if len(calls) == 1:
                return 503, json.dumps({"error": 16, "message": "Temporary error"})
            return 200, json.dumps({"scrobbles": {"@attr": {"accepted": 1, "ignored": 0}}})

        stop_ev = threading.Event()
        with mock.patch.object(stop_ev, "wait", return_value=False):
            client = lastfm_win.LastFmClient(
                "key_1",
                "sec_1",
                "sk_1",
                max_attempts=2,
                transport=flaky_transport,
                stop_event=stop_ev,
            )
            track = lastfm_win.TrackInfo(
                path=r"C:\Music\505.flac",
                artist="Arctic Monkeys",
                title="505",
                album="Favourite Worst Nightmare",
                duration=253.6,
            )
            resp = client.scrobble(track, timestamp=1700000123)

        self.assertEqual(resp["scrobbles"]["@attr"]["accepted"], 1)
        self.assertEqual(len(calls), 2)
        _, http_method, payload, _ = calls[1]
        self.assertEqual(http_method, "POST")
        self.assertEqual(payload["method"], "track.scrobble")
        self.assertEqual(payload["artist[0]"], "Arctic Monkeys")
        self.assertEqual(payload["track[0]"], "505")
        self.assertEqual(payload["album[0]"], "Favourite Worst Nightmare")
        self.assertEqual(payload["duration[0]"], "254")
        self.assertEqual(payload["timestamp[0]"], "1700000123")
        self.assertEqual(payload["format"], "json")
        self.assertEqual(payload["api_sig"], lastfm_win.sign_params(payload, "sec_1"))

    def test_auth_error_not_retried_and_secrets_redacted(self):
        calls = []

        def auth_fail_transport(url, http_method, form_params, timeout_s):
            calls.append(form_params["method"])
            return 403, json.dumps({"error": 9, "message": "Invalid session key sk_secret_val"})

        client = lastfm_win.LastFmClient(
            "api_key_secret",
            "shared_secret_val",
            "sk_secret_val",
            max_attempts=3,
            transport=auth_fail_transport,
        )
        track = lastfm_win.TrackInfo(path="a.flac", artist="Artist", title="Title", duration=120.0)
        with self.assertRaises(lastfm_win.LastFmError) as ctx:
            client.scrobble(track, 1700000000)

        self.assertEqual(len(calls), 1)
        self.assertTrue(ctx.exception.auth_fatal)
        self.assertFalse(ctx.exception.retryable)
        self.assertNotIn("sk_secret_val", str(ctx.exception))
        self.assertNotIn("api_key_secret", str(ctx.exception))
        self.assertNotIn("shared_secret_val", str(ctx.exception))


class TestMetadataResolver(unittest.TestCase):
    def test_local_index_read_without_dir_scan_and_cached_across_polls(self):
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "Music"
            meta_dir = music_dir / ".music-meta"
            meta_dir.mkdir(parents=True)
            idx_path = meta_dir / "tracks.json"
            track_path = str(music_dir / "Lossless" / "Kensuke Ushio" / "09 in the pool.flac")
            idx_path.write_text(
                json.dumps({
                    "tracks": [
                        {
                            "artist": "Kensuke Ushio",
                            "title": "in the pool",
                            "album": "Chainsaw Man",
                            "path": "/home/cat/Music/Lossless/Kensuke Ushio/09 in the pool.flac",
                            "length_sec": 132.4,
                        }
                    ]
                }),
                encoding="utf-8",
            )
            with mock.patch.object(lastfm_win.music_win, "MUSIC_DIR", music_dir), mock.patch.object(
                lastfm_win.music_win, "load_library", side_effect=AssertionError("must not call load_library")
            ):
                resolver = lastfm_win.TrackMetadataResolver(
                    index_path=idx_path,
                    online_cache_dir=Path(tmp) / "online-cache",
                )
                orig_read_text = idx_path.__class__.read_text
                read_calls = []

                def tracked_read_text(self_path, *args, **kwargs):
                    read_calls.append(self_path)
                    return orig_read_text(self_path, *args, **kwargs)

                with mock.patch.object(idx_path.__class__, "read_text", tracked_read_text):
                    info1 = resolver.resolve(track_path, mpv_duration=132.4)
                    info2 = resolver.resolve(track_path, mpv_duration=132.4)
                self.assertEqual(read_calls, [idx_path])
                self.assertEqual(info1.artist, "Kensuke Ushio")
                self.assertEqual(info1.title, "in the pool")
                self.assertEqual(info1.album, "Chainsaw Man")
                self.assertTrue(info1.is_valid())
                self.assertEqual(info1, info2)

    def test_online_stream_and_cache_metadata_ignores_videoplayback(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "online-cache"
            cache_dir.mkdir()
            resolver = lastfm_win.TrackMetadataResolver(
                index_path=Path(tmp) / "missing.json",
                online_cache_dir=cache_dir,
            )

            # Remote stream where mpv container reports title="videoplayback" but force-media-title has "Artist — Title"
            remote = resolver.resolve(
                "https://rr1.googlevideo.com/videoplayback?id=123",
                metadata={"title": "videoplayback"},
                media_title="Daft Punk — Instant Crush",
                mpv_duration=337.0,
            )
            self.assertTrue(remote.is_online)
            self.assertEqual(remote.artist, "Daft Punk")
            self.assertEqual(remote.title, "Instant Crush")
            self.assertTrue(remote.is_valid())

            # Unparseable online track with no artist must NOT be valid for scrobbling
            bad = resolver.resolve(
                str(cache_dir / "dQw4w9WgXcQ.webm"),
                metadata={"title": "videoplayback"},
                media_title="dQw4w9WgXcQ",
                mpv_duration=212.0,
            )
            self.assertFalse(bad.is_valid())

    def test_late_stream_tags_replace_incomplete_metadata(self):
        resolver = lastfm_win.TrackMetadataResolver()
        path = "https://stream/late-metadata"
        self.assertFalse(resolver.resolve(path, mpv_duration=120).is_valid())
        info = resolver.resolve(path, metadata={"artist": "Artist", "title": "Track"}, mpv_duration=120)
        self.assertEqual((info.artist, info.title), ("Artist", "Track"))


class TestScrobbleTrackerTiming(unittest.TestCase):
    def _make_tracker(self, send_now_playing=False):
        resolver = lastfm_win.TrackMetadataResolver(
            index_path=Path("nonexistent_tracks.json"),
            online_cache_dir=Path("nonexistent_cache"),
        )
        return lastfm_win.ScrobbleTracker(resolver=resolver, send_now_playing=send_now_playing)

    def _sample(self, path="https://stream/1", *, pos=0.0, dur=100.0, pause=False, media_title="Artist — Song"):
        return lastfm_win.PlaybackSample(
            connected=True,
            idle=False,
            path=path,
            pause=pause,
            position=pos,
            duration=dur,
            metadata={},
            media_title=media_title,
        )

    def test_submits_once_at_half_duration_for_tracks_over_30s(self):
        tracker = self._make_tracker(send_now_playing=True)
        scrobbles = []
        now_playing = []
        for sec in range(0, 80):
            actions = tracker.process_sample(
                self._sample(pos=float(sec), dur=100.0),
                now_mono=float(sec),
                now_utc=1700000000 + sec,
            )
            for a in actions:
                if a.kind == "scrobble":
                    scrobbles.append(a)
                elif a.kind == "now_playing":
                    now_playing.append(a)

        self.assertEqual(len(now_playing), 1)
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].timestamp, 1700000000)

    def test_caps_threshold_at_four_minutes_for_long_tracks(self):
        tracker = self._make_tracker()
        scrobbles_at = []
        for sec in range(0, 300):
            actions = tracker.process_sample(
                self._sample(pos=float(sec), dur=600.0),
                now_mono=float(sec),
                now_utc=1700000000 + sec,
            )
            for a in actions:
                if a.kind == "scrobble":
                    scrobbles_at.append(sec)
        self.assertEqual(scrobbles_at, [240])

    def test_short_tracks_30s_or_less_never_scrobble(self):
        tracker = self._make_tracker(send_now_playing=True)
        actions_all = []
        for sec in range(0, 31):
            actions_all.extend(
                tracker.process_sample(
                    self._sample(pos=float(sec), dur=30.0),
                    now_mono=float(sec),
                    now_utc=1700000000 + sec,
                )
            )
        self.assertEqual(actions_all, [])

    def test_pauses_and_seeks_do_not_count_toward_listening(self):
        tracker = self._make_tracker()
        scrobbles = []
        t = 0.0
        pos = 0.0

        def step(dt, dpos, pause=False):
            nonlocal t, pos
            t += dt
            pos += dpos
            actions = tracker.process_sample(
                self._sample(pos=pos, dur=100.0, pause=pause),
                now_mono=t,
                now_utc=1700000000 + int(t),
            )
            scrobbles.extend(actions)

        # Initial start
        scrobbles.extend(tracker.process_sample(self._sample(pos=0.0, dur=100.0), now_mono=0.0, now_utc=1700000000))
        # Listen for 20s
        for _ in range(20):
            step(1.0, 1.0, pause=False)
        self.assertAlmostEqual(tracker.current_listened_s, 20.0)
        self.assertEqual(len(scrobbles), 0)

        # Pause for 40s (must not count)
        for _ in range(40):
            step(1.0, 0.0, pause=True)
        # Resume transition
        step(1.0, 0.5, pause=False)
        self.assertAlmostEqual(tracker.current_listened_s, 20.0)

        # Seek forward +40s in 1s wall time (must not count)
        step(1.0, 40.0, pause=False)
        self.assertAlmostEqual(tracker.current_listened_s, 20.0)

        # Seek backward -10s in 1s wall time (must not count)
        step(1.0, -10.0, pause=False)
        self.assertAlmostEqual(tracker.current_listened_s, 20.0)

        # Listen 29 more seconds -> total 49s (< 50s threshold)
        for _ in range(29):
            step(1.0, 1.0, pause=False)
        self.assertAlmostEqual(tracker.current_listened_s, 49.0)
        self.assertEqual(len(scrobbles), 0)

        # 1 more second -> hits 50s -> scrobbles once
        step(1.0, 1.0, pause=False)
        self.assertAlmostEqual(tracker.current_listened_s, 50.0)
        self.assertEqual(len(scrobbles), 1)

    def test_reconnect_keeps_play_but_new_playlist_entry_restarts_it(self):
        from dataclasses import replace

        tracker = self._make_tracker()
        first = replace(self._sample(), entry_id=1)
        tracker.process_sample(first, now_mono=0)
        tracker.process_sample(replace(first, position=1), now_mono=1)
        tracker.process_sample(lastfm_win.PlaybackSample(connected=False), now_mono=2)
        tracker.process_sample(replace(first, position=3), now_mono=3)
        self.assertEqual(tracker.current_listened_s, 1)
        tracker.process_sample(replace(first, entry_id=2), now_mono=4)
        self.assertEqual(tracker.current_listened_s, 0)

    def test_track_switch_before_threshold_and_loop_restart(self):
        tracker = self._make_tracker()
        scrobbles = []
        # Track A: 80s duration (40s threshold), switch to Track B after 15s -> no scrobble for A
        for sec in range(0, 16):
            scrobbles.extend(
                tracker.process_sample(
                    self._sample(path="A.flac", pos=float(sec), dur=80.0, media_title="Artist A — Track A"),
                    now_mono=float(sec),
                    now_utc=1700000000 + sec,
                )
            )
        self.assertEqual(scrobbles, [])

        # Track B: 40s duration (20s threshold), play through 38s -> 1 scrobble, then loop back to 1s -> 2nd scrobble after 20s
        for sec in range(0, 39):
            scrobbles.extend(
                tracker.process_sample(
                    self._sample(path="B.flac", pos=float(sec), dur=40.0, media_title="Artist B — Track B"),
                    now_mono=float(20 + sec),
                    now_utc=1700000020 + sec,
                )
            )
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].track.title, "Track B")

        # Loop restart back to 1s
        for sec in range(0, 22):
            scrobbles.extend(
                tracker.process_sample(
                    self._sample(path="B.flac", pos=float(1 + sec), dur=40.0, media_title="Artist B — Track B"),
                    now_mono=float(59 + sec),
                    now_utc=1700000059 + sec,
                )
            )
        self.assertEqual(len(scrobbles), 2)


class TestScrobblerLifecycle(unittest.TestCase):
    def test_scrobbler_background_lifecycle_and_stop_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = lastfm_win.LastFmConfig(
                enabled=True,
                api_key="key",
                api_secret="sec",
                session_key="sk",
                poll_interval_s=0.02,
                now_playing=True,
                session_path=Path(tmp) / "lastfm_session.json",
            )
            sent = []
            scrobble_done = threading.Event()

            def fake_transport(url, http_method, form_params, timeout_s):
                sent.append(dict(form_params))
                if form_params["method"] == "track.scrobble":
                    scrobble_done.set()
                    return 200, json.dumps({"scrobbles": {"@attr": {"accepted": 1, "ignored": 0}}})
                return 200, json.dumps({"nowplaying": {}})

            stop_ev = threading.Event()
            client = lastfm_win.LastFmClient("key", "sec", "sk", transport=fake_transport, stop_event=stop_ev)

            # Simulate real-time ticks advancing position on a 40s track (threshold = 20s, scaled via mock clock)
            ticks = iter([0.0, 1.0, 10.0, 20.0, 21.0])
            base_mono = [0.0]

            def fake_sampler(_last_path, _resolved):
                try:
                    pos = next(ticks)
                except StopIteration:
                    pos = 21.0
                return lastfm_win.PlaybackSample(
                    connected=True,
                    idle=False,
                    path="https://stream/abc",
                    pause=False,
                    position=pos,
                    duration=40.0,
                    media_title="Nujabes — Feather",
                )

            resolver = lastfm_win.TrackMetadataResolver(
                index_path=Path(tmp) / "missing.json",
                online_cache_dir=Path(tmp) / "cache",
            )
            scrobbler = lastfm_win.LastFmScrobbler(
                cfg,
                stop_event=stop_ev,
                client=client,
                sampler=fake_sampler,
                resolver=resolver,
            )
            # Bypass max_tick_s for fast synthetic clock steps in this lifecycle test
            scrobbler.tracker.max_tick_s = 100.0
            scrobbler.tracker.seek_tolerance_s = 100.0

            orig_process = scrobbler.tracker.process_sample

            def stepped_process(sample, **kwargs):
                base_mono[0] = sample.position or 0.0
                return orig_process(sample, now_mono=base_mono[0], now_utc=1700000000)

            scrobbler.tracker.process_sample = stepped_process
            scrobbler.start()
            try:
                self.assertTrue(scrobble_done.wait(timeout=2.0), f"Sent payloads: {sent}")
            finally:
                stop_ev.set()
                scrobbler.stop(timeout_s=2.0)

            methods = [p["method"] for p in sent]
            self.assertIn("track.updateNowPlaying", methods)
            self.assertEqual(methods.count("track.scrobble"), 1)

    def test_cli_status_enable_disable_logout_with_temp_localappdata(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {
                    "LOCALAPPDATA": tmp,
                    "GIDEON_LASTFM_ENABLED": "",
                    "GIDEON_LASTFM_API_KEY": "",
                    "GIDEON_LASTFM_API_SECRET": "",
                    "GIDEON_LASTFM_SESSION_KEY": "",
                },
                clear=False,
            ), mock.patch.object(lastfm_win, "load_env_file"):
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    self.assertEqual(lastfm_win.main(["enable", "--json"]), 0)
                    self.assertEqual(lastfm_win.main(["status", "--json"]), 0)
                    self.assertEqual(lastfm_win.main(["disable", "--json"]), 0)
                    self.assertEqual(lastfm_win.main(["logout", "--json"]), 0)
                lines = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
                self.assertTrue(lines[0]["enabled"])
                self.assertTrue(lines[1]["enabled"])
                self.assertFalse(lines[1]["ready"])
                self.assertFalse(lines[2]["enabled"])
                self.assertTrue(lines[3]["cleared"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
