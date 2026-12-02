import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import fetch_youtube_goal_clips as ytgc  # noqa: E402


class TestYouTubeGoalClips(unittest.TestCase):
    def setUp(self):
        self.game_row = {
            "date": "2026-10-31",
            "season": "2026-27",
            "opponent": "Boston College",
            "nu_goals": "4",
            "opp_goals": "2",
        }
        self.highlight = {
            "video_id": "IudqJU_hWUA",
            "channel": "Hockey East",
            "video_title": "BC at NU Highlights",
            "duration_seconds": 300,
            "embeddable": True,
            "season": "2026-27",
        }
        self.nu_goals = [
            {
                "date": "2026-10-31",
                "season": "2026-27",
                "period": "1st",
                "time": "05:12",
                "team": "Northeastern",
                "scorer": "Alex Pineau",
                "primary_assist": "Amine Hajibi",
                "secondary_assist": "",
                "strength": "EV",
                "is_gwg": "0",
                "nu_score_after": "1",
                "opp_score_after": "0",
            },
            {
                "date": "2026-10-31",
                "season": "2026-27",
                "period": "3rd",
                "time": "14:20",
                "team": "Northeastern",
                "scorer": "Miguel Marques",
                "primary_assist": "",
                "secondary_assist": "",
                "strength": "PP",
                "is_gwg": "1",
                "nu_score_after": "3",
                "opp_score_after": "2",
            },
        ]
        self.jerseys = {("2026-27", "alex pineau"): "4", ("2026-27", "miguel marques"): "19"}

    def test_prompt_includes_jerseys_and_context(self):
        prompt = ytgc.build_gemini_prompt(
            "2026-10-31", self.game_row, self.highlight, self.nu_goals, self.jerseys
        )
        self.assertIn("Alex Pineau (#4)", prompt)
        self.assertIn("Miguel Marques (#19)", prompt)
        self.assertIn("[GWG]", prompt)
        self.assertIn("Video length: 300 seconds.", prompt)

    def test_parse_mmss_timestamps(self):
        self.assertEqual(ytgc.parse_timestamp_to_seconds("01:56"), 116)
        self.assertEqual(ytgc.parse_timestamp_to_seconds("0:49"), 49)
        self.assertEqual(ytgc.parse_timestamp_to_seconds("1:02:05"), 3725)
        self.assertEqual(ytgc.parse_timestamp_to_seconds("42s"), 42)
        self.assertEqual(ytgc.parse_timestamp_to_seconds(95), 95)
        self.assertIsNone(ytgc.parse_timestamp_to_seconds("01:75"))

    def test_validate_accepts_high_and_medium_and_rejects_low(self):
        gemini_res = {
            "goals": [
                {
                    "goal_index": 1,
                    "found": True,
                    "start_time": "00:25",
                    "end_time": "00:45",
                    "confidence": "high",
                    "evidence": "Scorebug 0-0 -> 1-0, #4 scores",
                },
                {
                    "goal_index": 2,
                    "found": True,
                    "start_time": "03:30",
                    "end_time": "03:50",
                    "confidence": "low",
                    "evidence": "Unclear clip",
                },
            ]
        }
        clips = ytgc.validate_and_build_goal_clips(
            "2026-10-31", self.highlight, self.nu_goals, gemini_res, min_confidence="medium"
        )
        self.assertEqual(len(clips), 1)
        k1 = "2026-10-31|1st|05:12|Alex Pineau"
        self.assertIn(k1, clips)
        self.assertEqual(clips[k1]["clip_url"], "https://www.youtube.com/watch?v=IudqJU_hWUA&t=25s&end=45")
        self.assertEqual(clips[k1]["start_seconds"], 25)
        self.assertEqual(clips[k1]["end_seconds"], 45)

    def test_validate_deduplicates_overlapping_timestamps(self):
        gemini_res = {
            "goals": [
                {
                    "goal_index": 1,
                    "found": True,
                    "start_seconds": 100,
                    "end_seconds": 120,
                    "confidence": "medium",
                    "evidence": "First",
                },
                {
                    "goal_index": 2,
                    "found": True,
                    "start_seconds": 102,
                    "end_seconds": 125,
                    "confidence": "high",
                    "evidence": "Second (higher confidence)",
                },
            ]
        }
        clips = ytgc.validate_and_build_goal_clips(
            "2026-10-31", self.highlight, self.nu_goals, gemini_res
        )
        self.assertEqual(len(clips), 1)
        self.assertIn("2026-10-31|3rd|14:20|Miguel Marques", clips)

    def test_validate_clamps_excessive_duration_and_bounds(self):
        gemini_res = {
            "goals": [
                {
                    "goal_index": 1,
                    "found": True,
                    "start_seconds": 20,
                    "end_seconds": 150,
                    "confidence": "high",
                    "evidence": "Too long window",
                },
                {
                    "goal_index": 2,
                    "found": True,
                    "start_seconds": 350,
                    "end_seconds": 370,
                    "confidence": "high",
                    "evidence": "Past video end",
                },
            ]
        }
        clips = ytgc.validate_and_build_goal_clips(
            "2026-10-31", self.highlight, self.nu_goals, gemini_res
        )
        self.assertEqual(len(clips), 1)
        k1 = "2026-10-31|1st|05:12|Alex Pineau"
        self.assertEqual(clips[k1]["end_seconds"] - clips[k1]["start_seconds"], 28)

    def test_select_target_games_skips_covered_and_processed(self):
        highlights = {"2026-10-31": self.highlight}
        games_map = {"2026-10-31": self.game_row}
        nu_goals_by_date = {"2026-10-31": self.nu_goals}

        # Both goals covered by X -> skip
        all_x = {
            "2026-10-31|1st|05:12|Alex Pineau": {"clip_url": "https://x.com/a/status/1"},
            "2026-10-31|3rd|14:20|Miguel Marques": {"clip_url": "https://x.com/a/status/2"},
        }
        self.assertEqual(
            ytgc.select_target_games(highlights, games_map, nu_goals_by_date, all_x, {}),
            [],
        )

        # Only 1 goal covered by X -> selected
        partial_x = {"2026-10-31|1st|05:12|Alex Pineau": {"clip_url": "https://x.com/a/status/1"}}
        self.assertEqual(
            ytgc.select_target_games(highlights, games_map, nu_goals_by_date, partial_x, {}),
            ["2026-10-31"],
        )

        # Already processed with same video_id -> skip unless force
        processed = {"2026-10-31": {"video_id": "IudqJU_hWUA", "status": "ok"}}
        self.assertEqual(
            ytgc.select_target_games(highlights, games_map, nu_goals_by_date, partial_x, processed),
            [],
        )
        self.assertEqual(
            ytgc.select_target_games(highlights, games_map, nu_goals_by_date, partial_x, processed, force=True),
            ["2026-10-31"],
        )

        # Previous error -> skip unless retry_errors
        errored = {"2026-10-31": {"video_id": "IudqJU_hWUA", "status": "error"}}
        self.assertEqual(
            ytgc.select_target_games(highlights, games_map, nu_goals_by_date, partial_x, errored),
            [],
        )
        self.assertEqual(
            ytgc.select_target_games(highlights, games_map, nu_goals_by_date, partial_x, errored, retry_errors=True),
            ["2026-10-31"],
        )


if __name__ == "__main__":
    unittest.main()
