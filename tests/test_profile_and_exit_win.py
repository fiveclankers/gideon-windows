import unittest
from unittest.mock import patch

import gideon_win as g
import win_tools as w


class VerificationTests(unittest.TestCase):
    def test_closed_profile_wins_over_unrelated_task(self):
        saved = dict(saved=True, profileName="AF Enterprises", profileId="Profile 4")
        task = dict(name="AF Enterprises", profileName="Personal")
        self.assertIs(w._match_ego_space([task, saved], "AF Enterprises"), saved)
        self.assertIsNone(w._match_ego_space([saved], "Enterprises"))
        self.assertIsNone(w._match_ego_space([saved, saved], "AF Enterprises"))

    def test_exit_requires_observation(self):
        for observations, expected in [([True] * 31, False), ([None], False), ([True, False], True)]:
            with (
                patch.object(g.music_win, "quit_mpv", return_value=True),
                patch.object(g.music_win, "_bump_playback_gen"),
                patch.object(g.music_win, "_cleanup_online_cache"),
                patch.object(g, "_has_mpv_process", side_effect=observations),
                patch.object(g.time, "sleep"),
            ):
                result = g._exec_music_control_inprocess("quit_mpv")
                self.assertEqual(result["ok"], expected)
