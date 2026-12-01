"""Unit tests for scripts/fetch_youtube_highlights.py."""

from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import fetch_youtube_highlights as fyh  # noqa: E402


def _source(key: str) -> fyh.SourceFeed:
    for s in fyh.CURATED_SOURCES:
        if s.key == key:
            return s
    raise KeyError(key)


class TestOpponentNormalization(unittest.TestCase):
    def test_strips_rankings_and_annotations(self) -> None:
        cases = {
            "#1 [1] Boston College": "Boston College",
            "#11/10 Providence": "Providence",
            "No. 9/9 Providence": "Providence",
            "#9/10 Harvard (Championship Game)": "Harvard",
            "#2/3 Quinnipiac (exh.)": "Quinnipiac",
            "#6 University of Maine": "Maine",
            "U. of New Hampshire": "New Hampshire",
            "University of Massachusetts Lowell": "UMass Lowell",
            "UMass-Lowell": "UMass Lowell",
            "UMass-Amherst": "Massachusetts",
            "UMass": "Massachusetts",
            "Connecticut": "UConn",
            "Rensselaer": "RPI",
            "Army": "Army West Point",
            "[8] Merrimack College": "Merrimack",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(fyh.normalize_opponent_name(raw), expected)

    def test_umass_vs_umass_lowell_disambiguation(self) -> None:
        self.assertTrue(fyh.opponent_mentioned_in_text("UMass Lowell", "Highlights vs. UMass-Lowell"))
        self.assertFalse(fyh.opponent_mentioned_in_text("Massachusetts", "Highlights vs. UMass-Lowell"))
        self.assertTrue(fyh.opponent_mentioned_in_text("Massachusetts", "Highlights vs. UMass (2/25/23)"))

    def test_michigan_disambiguation(self) -> None:
        self.assertTrue(fyh.opponent_mentioned_in_text("Western Michigan", "NU vs Western Michigan Highlights"))
        self.assertFalse(fyh.opponent_mentioned_in_text("Michigan", "NU vs Western Michigan Highlights"))


class TestDateAndDurationParsing(unittest.TestCase):
    def test_extract_dates_common_formats(self) -> None:
        self.assertEqual(
            fyh.extract_dates_from_text("Highlights | Northeastern Men's Hockey vs. BU | Nov. 21, 2025"),
            [dt.date(2025, 11, 21)],
        )
        self.assertEqual(
            fyh.extract_dates_from_text("NORTHEASTERN at Stonehill | Men's Game Highlights | 11.19.2026"),
            [dt.date(2026, 11, 19)],
        )
        self.assertEqual(
            fyh.extract_dates_from_text("Highlights: Men's Ice Hockey vs. Northeastern (11/22/25)"),
            [dt.date(2025, 11, 22)],
        )
        self.assertEqual(
            fyh.extract_dates_from_text("Highlights | Northeastern Men's Hockey vs. UMass | February 25th, 2023"),
            [dt.date(2023, 2, 25)],
        )
        self.assertEqual(
            fyh.extract_dates_from_text("UNH Men's Hockey vs Northeastern Highlights 11-7-26"),
            [dt.date(2026, 11, 7)],
        )
        self.assertEqual(
            fyh.extract_dates_from_text("Highlights | Northeastern Men's Hockey vs. Arizona State | Jan.11, 2022"),
            [dt.date(2022, 1, 11)],
        )

    def test_parse_iso8601_duration(self) -> None:
        self.assertEqual(fyh.parse_iso8601_duration("PT4M32S"), 272)
        self.assertEqual(fyh.parse_iso8601_duration("PT1H2M5S"), 3725)
        self.assertEqual(fyh.parse_iso8601_duration("PT58S"), 58)
        self.assertIsNone(fyh.parse_iso8601_duration("invalid"))


class TestEligibilityAndMatching(unittest.TestCase):
    def setUp(self) -> None:
        self.games = [
            fyh.GameRecord("2025-11-21", "2025-26", "Boston University", "Boston University", "Home", "W", "4", "2"),
            fyh.GameRecord("2025-11-22", "2025-26", "Boston University", "Boston University", "Away", "L", "2", "3"),
            fyh.GameRecord("2026-11-19", "2026-27", "Stonehill", "Stonehill", "Away", "W", "8", "2"),
            fyh.GameRecord("2026-02-13", "2025-26", "#7/6 Providence", "Providence", "Home", "L", "1", "4"),
        ]
        self.games_by_date: dict[dt.date, list[fyh.GameRecord]] = {}
        for g in self.games:
            self.games_by_date.setdefault(dt.date.fromisoformat(g.date), []).append(g)

    def test_rejects_womens_other_sports_and_pressers(self) -> None:
        gonu = _source("gonu_mhky_playlist")
        he = _source("hockeyeast_highlights")
        uconn = _source("uconn_uploads")
        uvm = _source("uvm_mhky_playlist")
        uml = _source("uml_mhky_playlist")
        unh = _source("unh_mhky_playlist")
        mc = _source("merrimack_mhky_playlist")

        rejected = [
            fyh.VideoItem("v1", "Highlights | Northeastern Women's Hockey vs. BU | Nov. 21, 2025", "", "2025-11-22", "GoNU", gonu),
            fyh.VideoItem("v2", "Postgame Press Conference | Northeastern Men's Hockey vs. BU | Nov. 21, 2025", "", "2025-11-22", "GoNU", gonu),
            fyh.VideoItem("v3", "Field Hockey Highlights | Northeastern vs. BU | Nov. 21, 2025", "", "2025-11-22", "GoNU", gonu),
            # UConn Huskies playing Maine (NOT Northeastern!)
            fyh.VideoItem("v4", "HIGHLIGHTS | UConn Huskies Men's Hockey vs. Maine (11/21/25)", "", "2025-11-22", "UConn", uconn),
            # Too short / full broadcast stream
            fyh.VideoItem("v5", "NORTHEASTERN at Stonehill | Men's Game Highlights | 11.19.2026", "", "2026-11-20", "HE", he, duration_seconds=12),
            fyh.VideoItem("v6", "NORTHEASTERN at Stonehill | Men's Game Highlights | 11.19.2026", "", "2026-11-20", "HE", he, duration_seconds=7200),
            # Standalone postgame coach interviews & pregame previews
            fyh.VideoItem("v7", "Postgame: Steve Wiedler - #16 Northeastern vs. Vermont (1/10/26)", "", "2026-01-11", "UVM", uvm),
            fyh.VideoItem("v8", "Head Coach Norm Bazin Postgame vs Northeastern (02/16/24)", "", "2024-02-17", "UML", uml),
            fyh.VideoItem("v9", "MIH: Scott Borek Postgame vs Northeastern 11/8/19", "", "2019-11-09", "MC", mc),
            fyh.VideoItem("v10", "UNH Men's Hockey Looks to Defend Home Ice vs. Northeastern (1.10.20)", "", "2020-01-10", "UNH", unh),
        ]
        for v in rejected:
            with self.subTest(title=v.title):
                ok, _ = fyh.is_eligible_highlight_video(v)
                self.assertFalse(ok)

        # Postgame Recap is a real recap and should remain eligible
        recap = fyh.VideoItem("v11", "Men's Hockey Postgame Recap vs Northeastern (1-15-16)", "", "2016-01-16", "UNH", unh)
        ok, _ = fyh.is_eligible_highlight_video(recap)
        self.assertTrue(ok)

    def test_matches_opponent_channel_implicitly(self) -> None:
        bu = _source("bu_uploads")
        v = fyh.VideoItem(
            "w97hg48jPrA",
            "Highlights: Men's Ice Hockey vs. Northeastern (11/22/25)",
            "",
            "2025-11-23T04:00:00Z",
            "Boston University Athletics",
            bu,
        )
        cand = fyh.match_video_to_game(v, self.games_by_date)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand.game.date, "2025-11-22")
        self.assertEqual(cand.matched_by, "title_date+opponent")

    def test_matches_published_window_without_date_in_title(self) -> None:
        prov = _source("providence_2526_playlist")
        v = fyh.VideoItem(
            "abc12345678",
            "Men's Ice Hockey vs. Northeastern - HIGHLIGHTS",
            "",
            "2026-02-14T15:00:00Z",
            "Providence College Athletics",
            prov,
        )
        cand = fyh.match_video_to_game(v, self.games_by_date)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand.game.date, "2026-02-13")
        self.assertEqual(cand.matched_by, "published_window+opponent")

    def test_manifest_preserves_curated_and_prunes_excluded_existing(self) -> None:
        bp_game = fyh.GameRecord("2020-02-10", "2019-20", "Boston University", "Boston University", "Neutral", "T", "4", "4")
        bu = _source("bu_uploads")
        auto_vid = fyh.VideoItem(
            "othervideo1",
            "Highlights: Men's Ice Hockey vs. Northeastern (2/10/2020)",
            "",
            "2020-02-11T04:00:00Z",
            "BU",
            bu,
        )
        cand = fyh.match_video_to_game(auto_vid, {dt.date(2020, 2, 10): [bp_game]})
        self.assertIsNotNone(cand)
        stale_existing = {
            "games": {
                "2024-02-16": {
                    "video_id": "stale123456",
                    "video_title": "Head Coach Norm Bazin Postgame vs Northeastern (02/16/24)",
                    "curated": False,
                },
            }
        }
        manifest = fyh.build_manifest([bp_game], stale_existing, [cand], mode="rss")
        # Curated Beanpot seed (9KsztqO2_jo) must NOT be overwritten by auto-match
        self.assertEqual(manifest["games"]["2020-02-10"]["video_id"], "9KsztqO2_jo")
        self.assertTrue(manifest["games"]["2020-02-10"]["curated"])
        # Previously saved false positive must be pruned automatically
        self.assertNotIn("2024-02-16", manifest["games"])


if __name__ == "__main__":
    unittest.main()
