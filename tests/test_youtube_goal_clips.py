import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import fetch_youtube_goal_clips as ytgc  # noqa: E402


class TestYouTubeGoalClips(unittest.TestCase):
    def setUp(self):
        self.game_row = {
            "date": "2025-11-29",
            "season": "2025-26",
            "opponent": "Brown",
            "nu_goals": "4",
            "opp_goals": "1",
        }
        self.highlight = {
            "video_id": "l0kjHjBMVhM",
            "channel": "gonuathletics",
            "video_title": "Northeastern vs Brown Highlights",
            "duration_seconds": 232,
            "embeddable": True,
            "season": "2025-26",
        }
        self.all_goals = [
            {
                "date": "2025-11-29",
                "season": "2025-26",
                "period": "1st",
                "time": "04:09",
                "team": "Northeastern",
                "scorer": "Amine Hajibi",
                "primary_assist": "Alex Pineau",
                "secondary_assist": "",
                "strength": "EV",
                "is_gwg": "0",
                "nu_score_after": "1",
                "opp_score_after": "0",
            },
            {
                "date": "2025-11-29",
                "season": "2025-26",
                "period": "2nd",
                "time": "04:06",
                "team": "Northeastern",
                "scorer": "Dylan Hryckowian",
                "primary_assist": "",
                "secondary_assist": "",
                "strength": "PP",
                "is_gwg": "1",
                "nu_score_after": "2",
                "opp_score_after": "0",
            },
            {
                "date": "2025-11-29",
                "season": "2025-26",
                "period": "2nd",
                "time": "18:10",
                "team": "Brown",
                "scorer": "Matthew Desiderio",
                "primary_assist": "",
                "secondary_assist": "",
                "strength": "EV",
                "is_gwg": "0",
                "nu_score_after": "2",
                "opp_score_after": "1",
            },
        ]
        self.jerseys = {
            ("2025-26", "amine hajibi"): "33",
            ("2025-26", "dylan hryckowian"): "13",
        }

    def test_tv_clock_remaining_and_prompt_timeline(self):
        self.assertEqual(ytgc.format_tv_clock_remaining("2nd", "04:06"), "15:54 left")
        self.assertEqual(ytgc.format_tv_clock_remaining("OT", "01:39"), "")

        prompt = ytgc.build_gemini_prompt(
            "2025-11-29", self.game_row, self.highlight, self.all_goals, self.jerseys
        )
        self.assertIn("Amine Hajibi (#33)", prompt)
        self.assertIn("Dylan Hryckowian (#13)", prompt)
        self.assertIn("OPPONENT (Brown)", prompt)
        self.assertIn("TV clock ~15:54 left", prompt)
        self.assertIn("NU 1-0 -> NU 2-0", prompt)
        self.assertIn("FIRST LIVE-ACTION BROADCAST ANGLE", prompt)

    def test_parse_mmss_timestamps(self):
        self.assertEqual(ytgc.parse_timestamp_to_seconds("01:56"), 116)
        self.assertEqual(ytgc.parse_timestamp_to_seconds("0:49"), 49)
        self.assertEqual(ytgc.parse_timestamp_to_seconds("1:02:05"), 3725)
        self.assertEqual(ytgc.parse_timestamp_to_seconds("42s"), 42)
        self.assertEqual(ytgc.parse_timestamp_to_seconds(95), 95)
        self.assertIsNone(ytgc.parse_timestamp_to_seconds("01:75"))

    def test_validate_live_goal_anchor_and_deterministic_lead_in(self):
        gemini_res = {
            "goals": [
                {
                    "goal_index": 1,
                    "found": True,
                    "scoring_team": "Northeastern",
                    "play_start_time": "00:12",
                    "live_goal_time": "00:20",
                    "is_live_angle": True,
                    "scorebug_after": "NU 1-0",
                    "confidence": "high",
                    "evidence": "Live shot enters top corner at 00:20",
                },
                {
                    "goal_index": 2,
                    "found": True,
                    "scoring_team": "Northeastern",
                    "play_start_time": "01:41",  # gap 2s < MIN_PLAY_START_GAP -> use default -8s lead-in
                    "live_goal_time": "01:43",
                    "is_live_angle": True,
                    "scorebug_after": "NU 2-0",
                    "confidence": "high",
                    "evidence": "Tip-in at 01:43",
                },
                {
                    "goal_index": 3,
                    "found": True,
                    "scoring_team": "Brown",
                    "play_start_time": "02:15",
                    "live_goal_time": "02:23",
                    "is_live_angle": True,
                    "scorebug_after": "NU 2-1",
                    "confidence": "high",
                    "evidence": "Brown goal (excluded from NU clips)",
                },
            ]
        }
        clips = ytgc.validate_and_build_goal_clips(
            "2025-11-29", self.highlight, self.all_goals, gemini_res
        )
        # Only NU goals are returned (opponent goal excluded)
        self.assertEqual(len(clips), 2)
        k1 = "2025-11-29|1st|04:09|Amine Hajibi"
        k2 = "2025-11-29|2nd|04:06|Dylan Hryckowian"
        # Goal 1: play_start_time=12 is 8s before goal=20 -> start = 12 - 1 = 11, end = 20 + 15 = 35
        self.assertEqual(clips[k1]["goal_seconds"], 20)
        self.assertEqual(clips[k1]["start_seconds"], 11)
        self.assertEqual(clips[k1]["end_seconds"], 35)
        # Goal 2: play_start_time too close (2s) -> deterministic lead-in 103 - 8 = 95, end = 103 + 15 = 118
        self.assertEqual(clips[k2]["goal_seconds"], 103)
        self.assertEqual(clips[k2]["start_seconds"], 95)
        self.assertEqual(clips[k2]["end_seconds"], 118)

    def test_validate_rejects_replay_wrong_team_and_out_of_order(self):
        gemini_res = {
            "goals": [
                {
                    "goal_index": 1,
                    "found": True,
                    "scoring_team": "Northeastern",
                    "play_start_time": "01:30",
                    "live_goal_time": "01:40",
                    "is_live_angle": True,
                    "scorebug_after": "NU 1-0",
                    "confidence": "high",
                    "evidence": "First goal",
                },
                {
                    "goal_index": 2,
                    "found": True,
                    "scoring_team": "Northeastern",
                    "play_start_time": "00:50",
                    "live_goal_time": "01:00",  # out of chronological order (< 01:40) with lower conf
                    "is_live_angle": True,
                    "scorebug_after": "NU 2-0",
                    "confidence": "medium",
                    "evidence": "Earlier timestamp",
                },
            ]
        }
        clips = ytgc.validate_and_build_goal_clips(
            "2025-11-29", self.highlight, self.all_goals, gemini_res
        )
        self.assertEqual(list(clips.keys()), ["2025-11-29|1st|04:09|Amine Hajibi"])

        # Replay-only or wrong team rejected
        bad_res = {
            "goals": [
                {
                    "goal_index": 1,
                    "found": True,
                    "scoring_team": "Northeastern",
                    "play_start_time": "00:10",
                    "live_goal_time": "00:18",
                    "is_live_angle": False,  # replay only -> reject
                    "scorebug_after": "NU 1-0",
                    "confidence": "high",
                    "evidence": "Slow-mo replay only",
                },
                {
                    "goal_index": 2,
                    "found": True,
                    "scoring_team": "Brown",  # wrong team for NU goal -> reject
                    "play_start_time": "01:30",
                    "live_goal_time": "01:40",
                    "is_live_angle": True,
                    "scorebug_after": "NU 2-1",
                    "confidence": "high",
                    "evidence": "Brown scored",
                },
            ]
        }
        self.assertEqual(
            ytgc.validate_and_build_goal_clips("2025-11-29", self.highlight, self.all_goals, bad_res),
            {},
        )

    def test_select_target_games_supports_dates_and_skips_covered(self):
        highlights = {"2025-11-29": self.highlight}
        games_map = {"2025-11-29": self.game_row}
        nu_goals_by_date = {"2025-11-29": [g for g in self.all_goals if g["team"] == "Northeastern"]}

        all_x = {
            "2025-11-29|1st|04:09|Amine Hajibi": {"clip_url": "https://x.com/a/status/1"},
            "2025-11-29|2nd|04:06|Dylan Hryckowian": {"clip_url": "https://x.com/a/status/2"},
        }
        self.assertEqual(
            ytgc.select_target_games(highlights, games_map, nu_goals_by_date, all_x, {}),
            [],
        )
        # Explicit --dates selects game even if X already covers goals
        self.assertEqual(
            ytgc.select_target_games(
                highlights, games_map, nu_goals_by_date, all_x, {}, dates={"2025-11-29"}, force=True
            ),
            ["2025-11-29"],
        )


if __name__ == "__main__":
    unittest.main()
