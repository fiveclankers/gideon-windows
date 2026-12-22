import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import music_win


class _FakeMPV:
    def __init__(self, *, loop_file="no", loop_playlist="no", path=None):
        self.props: dict = {
            "loop-file": loop_file,
            "loop-playlist": loop_playlist,
            "idle-active": path is None,
            "path": path,
            "pause": False,
            "time-pos": 0.2,
            "playlist-count": 1 if path else 0,
            "playlist": [{"filename": path}] if path else [],
        }
        self.calls: list[tuple] = []
        self.closed = False

    def connect(self):
        return True

    def close(self):
        self.closed = True

    def command(self, cmd, *args):
        self.calls.append((cmd, *args))
        if cmd == "loadfile" and args:
            target = args[0]
            self.props["path"] = target
            self.props["idle-active"] = False
            self.props["playlist-count"] = self.props.get("playlist-count", 0) + 1
            self.props["playlist"].append({"filename": target})
        elif cmd == "loadlist" and args:
            qpath = Path(args[0])
            lines = [ln.strip() for ln in qpath.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
            if lines:
                self.props["path"] = lines[0]
                self.props["idle-active"] = False
                self.props["playlist-count"] = len(lines)
                self.props["playlist"] = [{"filename": ln} for ln in lines]
        return None

    def get(self, name, default=None):
        return self.props.get(name, default)

    def set(self, name, value):
        self.calls.append(("set_property", name, value))
        self.props[name] = value
        return None


def _reset_lib_caches():
    with music_win._LIB_CACHE_LOCK:
        music_win._LIB_CACHE.update(
            {
                "idx_sig": None,
                "dir_sig": None,
                "dir_checked_at": 0.0,
                "data": None,
                "tracks": None,
                "find_rows": None,
                "find_index": None,
            }
        )
        music_win._FALLBACK_SCAN_CACHE.update(
            {
                "key": None,
                "checked_at": 0.0,
                "dir_sig": None,
                "tracks": None,
            }
        )


class TestLibraryCacheAndSearchPerf(unittest.TestCase):
    def setUp(self):
        _reset_lib_caches()

    def tearDown(self):
        _reset_lib_caches()

    def test_load_library_warm_ttl_skips_dir_walk_and_force_refresh_reloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "Music"
            meta_dir = music_dir / ".music-meta"
            meta_dir.mkdir(parents=True)
            song = music_dir / "Kensuke Ushio" / "OST" / "01 in the pool.flac"
            song.parent.mkdir(parents=True)
            song.write_bytes(b"fLaC")
            idx_path = meta_dir / "tracks.json"
            idx_path.write_text(
                json.dumps(
                    {
                        "tracks": [
                            {
                                "artist": "Kensuke Ushio",
                                "title": "in the pool",
                                "album": "Chainsaw Man",
                                "path": str(song),
                                "moods": ["melancholy"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            with (
                patch.object(music_win, "MUSIC_DIR", music_dir),
                patch.object(music_win, "INDEX_PATH", idx_path),
                patch.dict(os.environ, {"GIDEON_MUSIC_RESCAN_TTL_S": "60"}),
            ):
                _, tracks1 = music_win.load_library()
                self.assertEqual(len(tracks1), 1)

                # Warm call inside TTL must NOT call _dir_tree_signature.
                with patch.object(music_win, "_dir_tree_signature", side_effect=AssertionError("must not walk dirs when warm")):
                    _, tracks2 = music_win.load_library()
                    self.assertEqual(len(tracks2), 1)

                # Adding a file on disk is ignored within TTL, then picked up with force_refresh=True.
                extra = music_dir / "Artist" / "Album" / "02 Extra Track.flac"
                extra.parent.mkdir(parents=True)
                extra.write_bytes(b"fLaC")
                _, tracks3 = music_win.load_library()
                self.assertEqual(len(tracks3), 1)

                _, tracks4 = music_win.load_library(force_refresh=True)
                self.assertEqual(len(tracks4), 2)

                # Changing tracks.json invalidates idx_sig immediately.
                idx_path.write_text(
                    json.dumps(
                        {
                            "tracks": [
                                {
                                    "artist": "Kensuke Ushio",
                                    "title": "in the pool",
                                    "album": "Chainsaw Man",
                                    "path": str(song),
                                },
                                {
                                    "artist": "Artist",
                                    "title": "Extra Track",
                                    "album": "Album",
                                    "path": str(extra),
                                },
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                _, tracks5 = music_win.load_library()
                self.assertEqual(len(tracks5), 2)

    def test_find_tracks_accuracy_and_speed_on_400_tracks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "Music"
            meta_dir = music_dir / ".music-meta"
            meta_dir.mkdir(parents=True)
            tracks = []
            for i in range(400):
                p = music_dir / f"Artist{i}" / f"Album{i}" / f"{i:03d} Song{i}.flac"
                tracks.append(
                    {
                        "artist": f"Artist {i}",
                        "title": f"Generic Track Number {i}",
                        "album": f"Album {i}",
                        "path": str(p),
                    }
                )
            tracks[175] = {
                "artist": "Kensuke Ushio",
                "title": "in the pool",
                "album": "Chainsaw Man Reze Arc",
                "path": str(music_dir / "Kensuke Ushio" / "01 in the pool.flac"),
            }
            tracks[250] = {
                "artist": "AC/DC",
                "title": "Back In Black",
                "album": "Back in Black",
                "path": str(music_dir / "AC_DC" / "06 Back In Black.flac"),
            }
            idx_path = meta_dir / "tracks.json"
            idx_path.write_text(json.dumps({"tracks": tracks}), encoding="utf-8")

            with (
                patch.object(music_win, "MUSIC_DIR", music_dir),
                patch.object(music_win, "INDEX_PATH", idx_path),
            ):
                music_win.load_library()
                t0 = time.perf_counter()
                res_exact = music_win.analyze_local_music_query("Play in the pool.")
                res_typo = music_win.find_tracks("Back in Blak", limit=3)
                res_miss = music_win.analyze_local_music_query("I'm in the mood for something subtle")
                res_long_miss = music_win.find_tracks("alpha beta gamma delta epsilon zeta eta", limit=3)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0

            self.assertEqual(res_exact["kind"], "track")
            self.assertEqual(res_exact["track"]["title"], "in the pool")
            self.assertEqual(res_exact["matches"][0]["score"], 1.0)
            self.assertEqual(res_typo[0]["title"], "Back In Black")
            self.assertIsNone(res_miss["kind"])
            self.assertEqual(res_long_miss, [])
            self.assertLess(elapsed_ms, 100.0)


class TestLoopAndInprocessHelpers(unittest.TestCase):
    def test_control_loop_inprocess_modes_and_toggle(self):
        fake = _FakeMPV(loop_file="no", loop_playlist="no", path="song.flac")
        with patch.object(music_win, "mpv_client", return_value=fake):
            res_track = music_win.control_loop_inprocess("track")
            self.assertEqual(res_track["mode"], "track")
            self.assertTrue(res_track["loop_file"])
            self.assertFalse(res_track["loop_playlist"])
            self.assertEqual(fake.props["loop-file"], "inf")
            self.assertEqual(fake.props["loop-playlist"], "no")

            # Toggle while track loop is active -> turns off
            res_toggle_off = music_win.control_loop_inprocess("toggle")
            self.assertEqual(res_toggle_off["mode"], "off")
            self.assertFalse(res_toggle_off["loop_file"])
            self.assertFalse(res_toggle_off["loop_playlist"])

            # Toggle while off -> turns track loop on
            res_toggle_on = music_win.control_loop_inprocess("toggle")
            self.assertEqual(res_toggle_on["mode"], "track")
            self.assertTrue(res_toggle_on["loop_file"])

            res_pl = music_win.control_loop_inprocess("playlist")
            self.assertEqual(res_pl["mode"], "playlist")
            self.assertFalse(res_pl["loop_file"])
            self.assertTrue(res_pl["loop_playlist"])

            res_off = music_win.control_loop_inprocess("off")
            self.assertEqual(res_off["mode"], "off")

    def test_loop_cli_and_repeat_alias_json_and_error(self):
        fake = _FakeMPV(loop_file="no", loop_playlist="no", path="song.flac")
        out_buf = io.BytesIO()
        out_w = io.TextIOWrapper(out_buf, encoding="utf-8")
        with (
            patch.object(music_win, "mpv_client", return_value=fake),
            patch.object(sys, "stdout", out_w),
        ):
            rc1 = music_win.main(["loop", "playlist", "--json"])
            rc2 = music_win.main(["repeat", "off", "--json"])
            rc3 = music_win.main(["loop", "--json"])
            rc_bad = music_win.main(["loop", "bogus-mode", "--json"])
            out_w.flush()

        self.assertEqual((rc1, rc2, rc3, rc_bad), (0, 0, 0, 2))
        lines = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines()]
        self.assertEqual(lines[0]["mode"], "playlist")
        self.assertTrue(lines[0]["loop_playlist"])
        self.assertEqual(lines[1]["mode"], "off")
        self.assertEqual(lines[2]["mode"], "track")
        self.assertFalse(lines[3]["ok"])

    def test_play_local_inprocess_and_cli_lyrics_sync_scope(self):
        _reset_lib_caches()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                music_dir = root / "Music"
                meta_dir = music_dir / ".music-meta"
                meta_dir.mkdir(parents=True)
                s1 = music_dir / "Artist" / "01 First.flac"
                s2 = music_dir / "Artist" / "02 Second.flac"
                s1.parent.mkdir(parents=True)
                s1.write_bytes(b"fLaC")
                s2.write_bytes(b"fLaC")
                (meta_dir / "tracks.json").write_text(
                    json.dumps(
                        {
                            "tracks": [
                                {"artist": "Artist", "title": "First", "album": "Alb", "moods": ["chill"], "path": str(s1)},
                                {"artist": "Artist", "title": "Second", "album": "Alb", "moods": ["chill"], "path": str(s2)},
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                runtime_dir = root / "runtime"
                cache_dir = root / "lyrics_cache"
                cache_dir.mkdir(parents=True)
                sync_calls: list[list[str]] = []

                def _fake_sync(tracks, **kwargs):
                    sync_calls.append([t["title"] for t in tracks])
                    return {"written": len(tracks)}

                fake_mpv = _FakeMPV()
                with (
                    patch.object(music_win, "MUSIC_DIR", music_dir),
                    patch.object(music_win, "INDEX_PATH", meta_dir / "tracks.json"),
                    patch.object(music_win, "RUNTIME_DIR", runtime_dir),
                    patch.object(music_win, "QUEUE_FILE", runtime_dir / "music-queue.m3u"),
                    patch.object(music_win, "_PLAYBACK_GEN_PATH", runtime_dir / "music-mpv.gen"),
                    patch.object(music_win, "mpv_client", return_value=fake_mpv),
                    patch("lyrics_sync_win.resolve_cache_dir", return_value=cache_dir),
                    patch("lyrics_sync_win.sync_tracks_lyrics", side_effect=_fake_sync),
                ):
                    res = music_win.play_local_inprocess(mood="chill", shuffle=False)
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["queue_count"], 2)
                    self.assertEqual(res["active_track"]["title"], "First")
                    # Wait briefly for daemon background sync thread of remaining track
                    deadline = time.monotonic() + 2.0
                    while len(sync_calls) < 2 and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertEqual(sync_calls[0], ["First"])
                    self.assertEqual(sync_calls[1], ["Second"])

                    # CLI mode must only sync the active track synchronously (never scan rest of queue)
                    sync_calls.clear()
                    buf = io.BytesIO()
                    out_w = io.TextIOWrapper(buf, encoding="utf-8")
                    with patch.object(sys, "stdout", out_w):
                        rc = music_win.main(["play", "--mood", "chill", "--no-shuffle", "--json"])
                        out_w.flush()
                    self.assertEqual(rc, 0)
                    time.sleep(0.05)
                    self.assertEqual(sync_calls, [["First"]])
        finally:
            _reset_lib_caches()

    def test_active_track_lyrics_sync_runs_before_loadlist(self):
        _reset_lib_caches()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                music_dir = root / "Music"
                meta_dir = music_dir / ".music-meta"
                meta_dir.mkdir(parents=True)
                s1 = music_dir / "Artist" / "01 First.flac"
                s2 = music_dir / "Artist" / "02 Second.flac"
                s1.parent.mkdir(parents=True)
                s1.write_bytes(b"fLaC")
                s2.write_bytes(b"fLaC")
                (meta_dir / "tracks.json").write_text(
                    json.dumps(
                        {
                            "tracks": [
                                {"artist": "Artist", "title": "First", "album": "Alb", "moods": ["chill"], "path": str(s1)},
                                {"artist": "Artist", "title": "Second", "album": "Alb", "moods": ["chill"], "path": str(s2)},
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                runtime_dir = root / "runtime"
                cache_dir = root / "lyrics_cache"
                cache_dir.mkdir(parents=True)
                events: list[tuple[str, object]] = []

                class _OrderedMPV(_FakeMPV):
                    def command(self, cmd, *args):
                        events.append(("mpv", cmd))
                        return super().command(cmd, *args)

                    def set(self, name, value):
                        events.append(("mpv_set", (name, value)))
                        return super().set(name, value)

                def _fake_sync(tracks, **kwargs):
                    events.append(("sync", [t["title"] for t in tracks]))
                    return {"written": len(tracks)}

                fake_mpv = _OrderedMPV()
                with (
                    patch.object(music_win, "MUSIC_DIR", music_dir),
                    patch.object(music_win, "INDEX_PATH", meta_dir / "tracks.json"),
                    patch.object(music_win, "RUNTIME_DIR", runtime_dir),
                    patch.object(music_win, "QUEUE_FILE", runtime_dir / "music-queue.m3u"),
                    patch.object(music_win, "_PLAYBACK_GEN_PATH", runtime_dir / "music-mpv.gen"),
                    patch.object(music_win, "mpv_client", return_value=fake_mpv),
                    patch("lyrics_sync_win.resolve_cache_dir", return_value=cache_dir),
                    patch("lyrics_sync_win.sync_tracks_lyrics", side_effect=_fake_sync),
                ):
                    res = music_win.play_local_inprocess(mood="chill", shuffle=False)
                    self.assertTrue(res["ok"])
                    deadline = time.monotonic() + 2.0
                    while sum(1 for k, _ in events if k == "sync") < 2 and time.monotonic() < deadline:
                        time.sleep(0.02)

                sync_first_idx = events.index(("sync", ["First"]))
                loadlist_idx = events.index(("mpv", "loadlist"))
                unpause_idx = events.index(("mpv_set", ("pause", False)))
                sync_second_idx = events.index(("sync", ["Second"]))
                self.assertLess(sync_first_idx, loadlist_idx)
                self.assertLess(sync_first_idx, unpause_idx)
                self.assertGreater(sync_second_idx, loadlist_idx)

                # Lyrics sync failure must never block or break playback.
                events.clear()
                fake_mpv2 = _OrderedMPV()
                with (
                    patch.object(music_win, "MUSIC_DIR", music_dir),
                    patch.object(music_win, "INDEX_PATH", meta_dir / "tracks.json"),
                    patch.object(music_win, "RUNTIME_DIR", runtime_dir),
                    patch.object(music_win, "QUEUE_FILE", runtime_dir / "music-queue.m3u"),
                    patch.object(music_win, "_PLAYBACK_GEN_PATH", runtime_dir / "music-mpv.gen"),
                    patch.object(music_win, "mpv_client", return_value=fake_mpv2),
                    patch("lyrics_sync_win.resolve_cache_dir", return_value=cache_dir),
                    patch("lyrics_sync_win.sync_tracks_lyrics", side_effect=OSError("disk full")),
                ):
                    res2 = music_win.play_local_inprocess(mood="chill", shuffle=False)
                    self.assertTrue(res2["ok"])
                    self.assertIn(("mpv", "loadlist"), events)
        finally:
            _reset_lib_caches()


class TestOnlinePerfCapsAndStructuredSmtc(unittest.TestCase):
    def test_download_fallback_audio_caps_duration_and_filesize(self):
        item = {"id": "longmix123", "watch_url": "https://www.youtube.com/watch?v=longmix123", "title": "3 Hour Mix"}
        download_calls: list[bool] = []

        class _MockYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                download_calls.append(download)
                if not download:
                    return {"id": "longmix123", "duration": 3600, "filesize": 200_000_000}
                raise AssertionError("download=True must not be called when cap exceeded")

        fake_ytdlp = types.SimpleNamespace(YoutubeDL=_MockYDL)
        with patch.dict(sys.modules, {"yt_dlp": fake_ytdlp}):
            with self.assertRaises(music_win.MusicError) as ctx:
                music_win._download_fallback_audio(item)
        self.assertIn("duration", ctx.exception.message.lower())
        self.assertEqual(download_calls, [False])

        # Also verify filesize cap even when duration is short/missing
        download_calls.clear()

        class _MockBigFileYDL(_MockYDL):
            def extract_info(self, url, download=False):
                download_calls.append(download)
                if not download:
                    return {"id": "big123", "duration": 300, "filesize_approx": 90 * 1024 * 1024}
                raise AssertionError("download=True must not be called when filesize cap exceeded")

        with patch.dict(sys.modules, {"yt_dlp": types.SimpleNamespace(YoutubeDL=_MockBigFileYDL)}):
            with self.assertRaises(music_win.MusicError) as ctx2:
                music_win._download_fallback_audio(item)
        self.assertIn("size", ctx2.exception.message.lower())
        self.assertEqual(download_calls, [False])

    def test_load_and_verify_online_tries_fallback_clients_before_download(self):
        tried_clients: list = []

        def _fake_extract(item, *, client_list=None):
            tried_clients.append(client_list)
            if client_list == ["android"]:
                raise music_win.MusicError("android failed")
            if client_list == ["ios", "tv"]:
                return {
                    "id": "v1",
                    "watch_url": item["watch_url"],
                    "stream_url": "https://audio.example/ios_ok",
                    "artist": "Vaundy",
                    "title": "東京フラッシュ",
                    "display": "Vaundy — 東京フラッシュ",
                    "duration": 250,
                }
            raise AssertionError("unexpected client")

        fake_mpv = _FakeMPV()
        item = {"id": "v1", "watch_url": "https://www.youtube.com/watch?v=v1", "title": "東京フラッシュ", "artist": "Vaundy"}
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(music_win, "RUNTIME_DIR", Path(tmp)),
                patch.object(music_win, "_PLAYBACK_GEN_PATH", Path(tmp) / "music-mpv.gen"),
                patch.object(music_win, "mpv_client", return_value=fake_mpv),
                patch.object(music_win, "_extract_online_stream", side_effect=_fake_extract),
                patch.object(music_win, "_download_fallback_audio", side_effect=AssertionError("must not download when fallback client works")),
                patch.object(music_win, "_verify_mpv_online_playback", return_value="ok"),
            ):
                res = music_win._load_and_verify_online(item)

        self.assertEqual(tried_clients, [["android"], ["ios", "tv"]])
        self.assertEqual(res["stream_url"], "https://audio.example/ios_ok")
        load_call = [c for c in fake_mpv.calls if c[0] == "loadfile"][0]
        opts = load_call[4]
        self.assertIn("gideon_online_artist_hex=", opts["script-opts"])
        self.assertIn("gideon_online_title_hex=", opts["script-opts"])

    def test_ytm_post_search_uses_persistent_httpx_and_falls_back_to_urllib(self):
        sample_resp = {"contents": {"tabbedSearchResultsRenderer": {}}}

        class _FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return sample_resp

        class _FakeHttpClient:
            def __init__(self):
                self.posts = []

            def post(self, url, json=None):
                self.posts.append((url, json))
                return _FakeResp()

        fake_client = _FakeHttpClient()
        with patch.object(music_win, "_get_ytm_http_client", return_value=fake_client):
            out = music_win._ytm_post_search("test query", None)
        self.assertEqual(out, [])
        self.assertEqual(len(fake_client.posts), 1)

        # Fallback to urllib when httpx client unavailable
        class _FakeUrlResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(sample_resp).encode("utf-8")

        with (
            patch.object(music_win, "_get_ytm_http_client", return_value=False),
            patch("urllib.request.urlopen", return_value=_FakeUrlResp()) as m_urlopen,
        ):
            out2 = music_win._ytm_post_search("test query", None)
        self.assertEqual(out2, [])
        m_urlopen.assert_called_once()

    def test_live_mpv_lua_applies_structured_online_artist_and_title(self):
        mpv_bin = music_win.find_mpv_bin()
        track1 = Path(r"C:\Users\cat\Music\Lossless\AC_DC\Back in Black\06 Back In Black.flac")
        if not mpv_bin or not track1.is_file():
            self.skipTest("Bundled mpv or sample FLAC not present on disk")

        pipe = rf"\\.\pipe\gideon-mpv-smtc-online-{os.getpid()}"
        proc = subprocess.Popen(
            [
                mpv_bin,
                "--idle=yes",
                "--no-video",
                "--cover-art-auto=no",
                "--force-window=no",
                "--no-terminal",
                "--ao=null",
                "--pause=yes",
                f"--input-ipc-server={pipe}",
                f"--script={music_win.MPV_SMTC_SCRIPT}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        client = music_win.MPVClient(pipe_name=pipe, timeout=2.0)
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not client.connect():
                time.sleep(0.05)
            self.assertIsNotNone(client.handle, "Test mpv IPC pipe did not come up")

            opts = music_win._build_online_loadfile_options(
                {
                    "artist": "Tyler, The Creator",
                    "title": "東京フラッシュ ♪",
                    "display": "Tyler, The Creator — 東京フラッシュ ♪",
                }
            )
            client.command("loadfile", str(track1), "replace", -1, opts)
            t_end = time.monotonic() + 2.0
            while time.monotonic() < t_end and client.get("metadata/by-key/artist", "") != "Tyler, The Creator":
                time.sleep(0.05)
            self.assertEqual(client.get("metadata/by-key/artist", ""), "Tyler, The Creator")
            self.assertEqual(client.get("metadata/by-key/title", ""), "東京フラッシュ ♪")
            self.assertEqual(client.get("media-title", ""), "東京フラッシュ ♪")

            # Subsequent local track without online script-opts must still fix Deezer service_name cleanly
            client.command("loadfile", str(track1), "replace")
            t_end = time.monotonic() + 2.0
            while time.monotonic() < t_end and client.get("media-title", "") != "Back In Black":
                time.sleep(0.05)
            self.assertEqual(client.get("media-title", ""), "Back In Black")
            self.assertEqual(client.get("metadata/by-key/artist", ""), "AC/DC")

            client.command("quit")
        finally:
            client.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_fuzzy_local_matcher_catches_misheard_kenshiko_and_skips_online_songs(self):
        _reset_lib_caches()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                music_dir = root / "Music"
                meta_dir = music_dir / ".music-meta"
                meta_dir.mkdir(parents=True)
                tracks = [
                    {
                        "artist": "Kensuke Ushio",
                        "title": "in the pool",
                        "album": "Chainsaw Man Reze Arc",
                        "path": str(music_dir / "Kensuke Ushio" / "09 in the pool.flac"),
                    },
                    {
                        "artist": "Frank Sinatra",
                        "title": "Fly Me To The Moon",
                        "album": "It Might as Well Be Swing",
                        "path": str(music_dir / "Frank Sinatra" / "01 Fly Me To The Moon.flac"),
                    },
                    {
                        "artist": "Daft Punk",
                        "title": "Get Lucky",
                        "album": "Random Access Memories",
                        "path": str(music_dir / "Daft Punk" / "08 Get Lucky.flac"),
                    },
                    {
                        "artist": "The Weeknd",
                        "title": "After Hours",
                        "album": "After Hours",
                        "path": str(music_dir / "The Weeknd" / "13 After Hours.flac"),
                    },
                ]
                idx_path = meta_dir / "tracks.json"
                idx_path.write_text(json.dumps({"tracks": tracks}), encoding="utf-8")

                with (
                    patch.object(music_win, "MUSIC_DIR", music_dir),
                    patch.object(music_win, "INDEX_PATH", idx_path),
                ):
                    music_win.load_library()
                    for hit_query in (
                        "In the Moon by Kenshiko",
                        "I want you to play In the Moon by Kenshiko.",
                        "In the Moon Kenshiko",
                        "Play In the Pool by Kensuke Ushio.",
                    ):
                        with self.subTest(hit_query=hit_query):
                            m = music_win.match_local_music_request(hit_query)
                            self.assertIsNotNone(m)
                            assert m is not None
                            self.assertEqual(m["kind"], "track")
                            self.assertEqual(m["track"]["title"], "in the pool")
                            self.assertEqual(m["track"]["artist"], "Kensuke Ushio")

                    for online_query in (
                        "Taylor Swift Cruel Summer",
                        "Cruel Summer by Taylor Swift",
                        "Veridis Quo by Daft Punk",
                        "Blinding Lights by The Weeknd",
                    ):
                        with self.subTest(online_query=online_query):
                            self.assertIsNone(music_win.match_local_music_request(online_query))
        finally:
            _reset_lib_caches()

    def test_get_status_reports_elevated_access_denied_cleanly(self):
        class _ElevatedFakeMPV:
            def __init__(self, **_kwargs):
                self.last_error = music_win._ERROR_ACCESS_DENIED

            def connect(self):
                self.last_error = music_win._ERROR_ACCESS_DENIED
                return False

            def close(self):
                pass

        with patch.object(music_win, "MPVClient", _ElevatedFakeMPV):
            status = music_win.get_status()
        self.assertTrue(status["ok"])
        self.assertTrue(status["mpv"])
        self.assertIsNone(status["playing"])
        self.assertTrue(status.get("elevated"))
        self.assertIn("elevated", music_win.status_line(status).lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
