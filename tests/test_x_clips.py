"""Unit tests for scripts/fetch_x_clips.py."""

from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import fetch_x_clips as fxc  # noqa: E402


class TestBrightDataNormalizationAndMatching(unittest.TestCase):
    def setUp(self) -> None:
        self.games_by_date = {
            dt.date(2026, 11, 24): [
                {"date": "2026-11-24", "season": "2026-27", "opponent": "Brown"}
            ]
        }
        self.goals_by_date = {
            "2026-11-24": [
                fxc.GoalEvent(
                    date="2026-11-24",
                    season="2026-27",
                    opponent="Brown",
                    period="2nd",
                    time="14:22",
                    team="Northeastern",
                    scorer="Joe Connor",
                    primary_assist="Dylan Hryckowian",
                    secondary_assist="",
                    strength="PP",
                    is_gwg=True,
                    nu_score_after=4,
                    opp_score_after=2,
                )
            ]
        }

    def test_flattens_profile_and_post_records(self) -> None:
        raw = [
            {
                "id": "GoNUmhockey",
                "posts": [
                    {
                        "post_id": "2000000000000000001",
                        "post_url": "https://x.com/GoNUmhockey/status/2000000000000000001",
                        "date_posted": "2026-11-25T01:15:00.000Z",
                        "description": "🚨 GOAL! Joe Connor buries the PPG to make it 4-2 in the 2nd!",
                        "likes": 42,
                        "views": 1800,
                    }
                ],
            },
            {
                "url": "https://twitter.com/hockey_east/status/2000000000000000002",
                "user_posted": "hockey_east",
                "date_posted": "2026-11-25T02:10:00.000Z",
                "description": "Highlights from Northeastern's 5-3 win at Brown!",
                "videos": [{"url": "https://video.twimg.com/ext_tw_video/123.mp4"}],
            },
        ]
        posts = fxc.normalize_brightdata_records(raw)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0].handle, "GoNUmhockey")
        self.assertFalse(posts[0].has_video)
        self.assertTrue(posts[1].has_video)
        self.assertEqual(posts[1].post_url, "https://x.com/hockey_east/status/2000000000000000002")

        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, self.games_by_date, self.goals_by_date, require_video=False
        )
        self.assertIn("2026-11-24", game_clips)
        self.assertEqual(len(game_clips["2026-11-24"]), 2)
        self.assertIn("2026-11-24|2nd|14:22|Joe Connor", goal_clips)
        self.assertEqual(
            goal_clips["2026-11-24|2nd|14:22|Joe Connor"]["clip_url"],
            "https://x.com/GoNUmhockey/status/2000000000000000001",
        )

    def test_rejects_womens_and_non_nu_posts(self) -> None:
        posts = [
            fxc.XPost(
                post_id="2000000000000000003",
                post_url="https://x.com/hockey_east/status/2000000000000000003",
                handle="hockey_east",
                text="🚨 GOAL! Boston College scores in the 2nd!",
                date_posted="2026-11-25T01:00:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=100,
            ),
            fxc.XPost(
                post_id="2000000000000000004",
                post_url="https://x.com/GoNUathletics/status/2000000000000000004",
                handle="GoNUathletics",
                text="Northeastern Women's Hockey goal highlights vs Brown!",
                date_posted="2026-11-25T01:00:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=100,
            ),
        ]
        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, self.games_by_date, self.goals_by_date, require_video=True
        )
        self.assertEqual(game_clips, {})
        self.assertEqual(goal_clips, {})

    def test_normalizes_twitterapi_io_tweet_and_matches_goal(self) -> None:
        raw = [
            {
                "id": "2000000000000000099",
                "url": "https://x.com/GoNUmhockey/status/2000000000000000099",
                "text": "GOAL! Joe Connor on the power play in the 2nd makes it 4-2!",
                "createdAt": "Wed Nov 25 01:15:00 +0000 2026",
                "likeCount": 88,
                "viewCount": 4200,
                "author": {"userName": "GoNUmhockey"},
                "extendedEntities": {
                    "media": [
                        {
                            "type": "video",
                            "media_url_https": "https://pbs.twimg.com/ext_tw_video_thumb/abc.jpg",
                        }
                    ]
                },
            }
        ]
        posts = fxc.normalize_brightdata_records(raw)
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0].has_video)
        self.assertEqual(posts[0].handle, "GoNUmhockey")
        self.assertEqual(posts[0].likes, 88)
        self.assertEqual(posts[0].thumbnail_url, "https://pbs.twimg.com/ext_tw_video_thumb/abc.jpg")

        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, self.games_by_date, self.goals_by_date, require_video=True
        )
        self.assertIn("2026-11-24", game_clips)
        self.assertIn("2026-11-24|2nd|14:22|Joe Connor", goal_clips)

    def test_matches_period_prefix_and_player_nickname_without_goal_word(self) -> None:
        games_by_date = {
            dt.date(2026, 11, 20): [
                {"date": "2026-11-20", "season": "2026-27", "opponent": "Maine"}
            ]
        }
        goals_by_date = {
            "2026-11-20": [
                fxc.GoalEvent(
                    date="2026-11-20",
                    season="2026-27",
                    opponent="Maine",
                    period="1st",
                    time="05:10",
                    team="Northeastern",
                    scorer="Jacob Mathieu",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=0,
                )
            ]
        }
        posts = [
            fxc.XPost(
                post_id="2000000000000000101",
                post_url="https://x.com/GoNUmhockey/status/2000000000000000101",
                handle="GoNUmhockey",
                text="1st | Chewy makes it 1-0!",
                date_posted="2026-11-21T00:25:00Z",
                has_video=True,
                thumbnail_url="",
                likes=55,
                views=2100,
            )
        ]
        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True
        )
        self.assertIn("2026-11-20", game_clips)
        self.assertEqual(game_clips["2026-11-20"][0]["clip_type"], "goal")
        self.assertIn("2026-11-20|1st|05:10|Jacob Mathieu", goal_clips)

    def test_merge_moment_clips_prunes_promo_entries(self) -> None:
        existing = {
            "schema_version": 1,
            "generated_at": "2026-12-01T00:00:00Z",
            "games": {
                "2022-01-22": [
                    {
                        "post_id": "1484999999999999999",
                        "clip_url": "https://x.com/GoNUmhockey/status/1484999999999999999",
                        "text": "🚨YOU ARE BACK🚨 Spectators welcome at Matthews Arena!",
                    }
                ],
                "2026-11-19": [
                    {
                        "post_id": "2123580511436042243",
                        "clip_url": "https://x.com/GoNUmhockey/status/2123580511436042243",
                        "text": "2nd | Dawson Sharkey FIN-ishes this one off!",
                    }
                ],
            },
            "goals": {},
        }
        merged = fxc.merge_moment_clips(existing, {}, {}, mode="twitterapi")
        self.assertNotIn("2022-01-22", merged["games"])
        self.assertIn("2026-11-19", merged["games"])

    def test_build_time_slices_supports_all_and_comma_separated_seasons(self) -> None:
        games_by_date = {
            dt.date(2015, 11, 1): [{"date": "2015-11-01", "season": "2015-16", "opponent": "BU"}],
            dt.date(2016, 10, 7): [{"date": "2016-10-07", "season": "2016-17", "opponent": "Quinnipiac"}],
            dt.date(2024, 10, 12): [{"date": "2024-10-12", "season": "2024-25", "opponent": "Stonehill"}],
            dt.date(2025, 11, 14): [{"date": "2025-11-14", "season": "2025-26", "opponent": "BC"}],
            dt.date(2026, 10, 10): [{"date": "2026-10-10", "season": "2026-27", "opponent": "UNH"}],
        }
        all_slices = fxc._build_time_slices(games_by_date, season="all", since_days=None)
        self.assertEqual(len(all_slices), 4)
        self.assertTrue(all(s >= dt.date(2016, 10, 1) for s, _ in all_slices))

        multi_slices = fxc._build_time_slices(games_by_date, season="2024-25, 2025-26", since_days=None)
        self.assertEqual(len(multi_slices), 2)
        self.assertEqual([s.year for s, _ in multi_slices], [2025, 2024])

    def test_matches_plural_surname_and_period_fallback_while_excluding_saves(self) -> None:
        games_by_date = {
            dt.date(2026, 10, 31): [
                {"date": "2026-10-31", "season": "2026-27", "opponent": "Boston College"}
            ]
        }
        goals_by_date = {
            "2026-10-31": [
                fxc.GoalEvent(
                    date="2026-10-31",
                    season="2026-27",
                    opponent="Boston College",
                    period="2nd",
                    time="08:29",
                    team="Northeastern",
                    scorer="Jacob Mathieu",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=1,
                ),
                fxc.GoalEvent(
                    date="2026-10-31",
                    season="2026-27",
                    opponent="Boston College",
                    period="2nd",
                    time="13:20",
                    team="Northeastern",
                    scorer="Amine Hajibi",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=2,
                    opp_score_after=1,
                ),
            ]
        }
        posts = [
            fxc.XPost(
                post_id="2116687510352875662",
                post_url="https://x.com/GoNUmhockey/status/2116687510352875662",
                handle="GoNUmhockey",
                text="2nd | There's a case of the heebie-Hajibis going around this weekend.",
                date_posted="2026-11-01T00:15:00Z",
                has_video=True,
                thumbnail_url="",
                likes=50,
                views=2000,
            ),
            fxc.XPost(
                post_id="2116685760573157551",
                post_url="https://x.com/GoNUmhockey/status/2116685760573157551",
                handle="GoNUmhockey",
                text="2nd | LZ's going as a brick wall for Halloween.",
                date_posted="2026-11-01T00:10:00Z",
                has_video=True,
                thumbnail_url="",
                likes=40,
                views=1500,
            ),
            fxc.XPost(
                post_id="2116684331686973474",
                post_url="https://x.com/GoNUmhockey/status/2116684331686973474",
                handle="GoNUmhockey",
                text="2nd | Put that one where mom keeps the extra candy.",
                date_posted="2026-11-01T00:05:00Z",
                has_video=True,
                thumbnail_url="",
                likes=60,
                views=2500,
            ),
        ]
        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True
        )
        self.assertIn("2026-10-31|2nd|13:20|Amine Hajibi", goal_clips)
        self.assertIn("2026-10-31|2nd|08:29|Jacob Mathieu", goal_clips)
        by_id = {c["post_id"]: c for c in game_clips["2026-10-31"]}
        self.assertEqual(by_id["2116685760573157551"]["clip_type"], "save")

    def test_matches_handles_initials_captain_jersey_and_multi_goal_chronologically(self) -> None:
        games_by_date = {
            dt.date(2024, 11, 25): [
                {"date": "2024-11-25", "season": "2024-25", "opponent": "Boston University"}
            ]
        }
        goals_by_date = {
            "2024-11-25": [
                fxc.GoalEvent(
                    date="2024-11-25",
                    season="2024-25",
                    opponent="Boston University",
                    period="1st",
                    time="04:10",
                    team="Northeastern",
                    scorer="Jack Williams",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2024-11-25",
                    season="2024-25",
                    opponent="Boston University",
                    period="2nd",
                    time="11:00",
                    team="Northeastern",
                    scorer="Jack Williams",
                    primary_assist="",
                    secondary_assist="",
                    strength="PP",
                    is_gwg=False,
                    nu_score_after=2,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2024-11-25",
                    season="2024-25",
                    opponent="Boston University",
                    period="3rd",
                    time="02:30",
                    team="Northeastern",
                    scorer="Dylan Compton",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=3,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2024-11-25",
                    season="2024-25",
                    opponent="Boston University",
                    period="3rd",
                    time="10:15",
                    team="Northeastern",
                    scorer="Noah Jones",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=4,
                    opp_score_after=0,
                ),
            ]
        }
        meta = fxc.RosterMeta(
            jersey_to_players={("2024-25", "11"): {"dylan compton"}},
            captains_by_season={"2024-25": {"jack williams"}},
            goalie_lasts_by_season={"2024-25": {"whitehead"}},
        )
        posts = [
            fxc.XPost(
                post_id="1",
                post_url="https://x.com/GoNUmhockey/status/1",
                handle="GoNUmhockey",
                text="@j91williams puts NU on the board!",
                date_posted="2024-11-26T00:15:00Z",
                has_video=True,
                thumbnail_url="",
                likes=50,
                views=1000,
            ),
            fxc.XPost(
                post_id="2",
                post_url="https://x.com/GoNUmhockey/status/2",
                handle="GoNUmhockey",
                text="CAP on the power play!",
                date_posted="2024-11-26T01:05:00Z",
                has_video=True,
                thumbnail_url="",
                likes=60,
                views=1200,
            ),
            fxc.XPost(
                post_id="3",
                post_url="https://x.com/GoNUmhockey/status/3",
                handle="GoNUmhockey",
                text="DC buries the one-timer!",
                date_posted="2024-11-26T01:40:00Z",
                has_video=True,
                thumbnail_url="",
                likes=40,
                views=900,
            ),
            fxc.XPost(
                post_id="4",
                post_url="https://x.com/GoNUmhockey/status/4",
                handle="GoNUmhockey",
                text="Electric finish from Jonesy!",
                date_posted="2024-11-26T01:55:00Z",
                has_video=True,
                thumbnail_url="",
                likes=45,
                views=950,
            ),
            fxc.XPost(
                post_id="5",
                post_url="https://x.com/hockey_east/status/5",
                handle="hockey_east",
                text="Incredible save for @UVMwhockey over Northeastern!",
                date_posted="2024-11-26T02:00:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=200,
            ),
        ]
        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True, roster_meta=meta
        )
        self.assertEqual(len(game_clips["2024-11-25"]), 4)  # @UVMwhockey excluded
        self.assertEqual(goal_clips["2024-11-25|1st|04:10|Jack Williams"]["post_id"], "1")
        self.assertEqual(goal_clips["2024-11-25|2nd|11:00|Jack Williams"]["post_id"], "2")
        self.assertEqual(goal_clips["2024-11-25|3rd|02:30|Dylan Compton"]["post_id"], "3")
        self.assertEqual(goal_clips["2024-11-25|3rd|10:15|Noah Jones"]["post_id"], "4")

    def test_twitterapi_query_uses_media_filter_across_all_slices(self) -> None:
        from unittest import mock

        games_by_date = {
            dt.date(2019, 11, 23): [{"date": "2019-11-23", "season": "2019-20", "opponent": "Maine"}],
            dt.date(2021, 1, 15): [{"date": "2021-01-15", "season": "2020-21", "opponent": "UNH"}],
        }
        seen_urls: list[str] = []

        def fake_get(url: str, api_key: str, timeout: int = 30) -> dict:
            seen_urls.append(url)
            return {"tweets": [], "has_next_page": False}

        with mock.patch.object(fxc, "_twitterapi_get", side_effect=fake_get):
            fxc.fetch_twitterapi_io("test-key", games_by_date, season="all", since_days=None)

        self.assertEqual(len(seen_urls), 2)
        self.assertIn("filter%3Amedia", seen_urls[0])
        self.assertIn("filter%3Amedia", seen_urls[1])
        self.assertNotIn("native_video", seen_urls[0])
        self.assertNotIn("native_video", seen_urls[1])

    def test_excludes_animated_gif_from_videos_and_prunes_gif_thumbs(self) -> None:
        raw = [
            {
                "id": "9001",
                "url": "https://x.com/GoNUmhockey/status/9001",
                "text": "GOAL! Joe Connor scores!",
                "createdAt": "Wed Nov 25 01:15:00 +0000 2026",
                "author": {"userName": "GoNUmhockey"},
                "extendedEntities": {
                    "media": [
                        {
                            "type": "animated_gif",
                            "media_url_https": "https://pbs.twimg.com/tweet_video_thumb/abc.jpg",
                        }
                    ]
                },
            }
        ]
        posts = fxc.normalize_brightdata_records(raw)
        self.assertTrue(len(posts) == 0 or not posts[0].has_video)

        existing = {
            "schema_version": 1,
            "generated_at": "2026-12-01T00:00:00Z",
            "games": {
                "2026-11-24": [
                    {
                        "post_id": "9001",
                        "clip_url": "https://x.com/GoNUmhockey/status/9001",
                        "text": "GOAL! Joe Connor scores!",
                        "thumbnail_url": "https://pbs.twimg.com/tweet_video_thumb/abc.jpg",
                    }
                ]
            },
            "goals": {
                "2026-11-24|2nd|14:22|Joe Connor": {
                    "post_id": "9001",
                    "clip_url": "https://x.com/GoNUmhockey/status/9001",
                }
            },
        }
        merged = fxc.merge_moment_clips(existing, {}, {}, mode="twitterapi")
        self.assertNotIn("2026-11-24", merged["games"])
        self.assertEqual(merged["goals"], {})

    def test_excludes_postgame_reel_and_enforces_one_to_one_goal_matching(self) -> None:
        games_by_date = {
            dt.date(2026, 11, 19): [
                {"date": "2026-11-19", "season": "2026-27", "opponent": "Stonehill"}
            ]
        }
        goals_by_date = {
            "2026-11-19": [
                fxc.GoalEvent(
                    date="2026-11-19",
                    season="2026-27",
                    opponent="Stonehill",
                    period="2nd",
                    time="02:06",
                    team="Northeastern",
                    scorer="Dawson Sharkey",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=4,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2026-11-19",
                    season="2026-27",
                    opponent="Stonehill",
                    period="2nd",
                    time="11:56",
                    team="Northeastern",
                    scorer="Miguel Marques",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=7,
                    opp_score_after=0,
                ),
            ]
        }
        posts = [
            fxc.XPost(
                post_id="1",
                post_url="https://x.com/GoNUmhockey/status/1",
                handle="GoNUmhockey",
                text="2nd | Dawson Sharkey FIN-ishes this one off!",
                date_posted="2026-11-20T00:53:42Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=100,
            ),
            fxc.XPost(
                post_id="2",
                post_url="https://x.com/GoNUmhockey/status/2",
                handle="GoNUmhockey",
                text="2nd | Sharkey's second of the night tacks on the extra point!",
                date_posted="2026-11-20T01:12:59Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=100,
            ),
            fxc.XPost(
                post_id="3",
                post_url="https://x.com/GoNUmhockey/status/3",
                handle="GoNUmhockey",
                text="All Amine, all night. He notched two goals and two assists for his first career four-point game tonight!",
                date_posted="2026-11-20T03:17:02Z",
                has_video=True,
                thumbnail_url="",
                likes=20,
                views=200,
            ),
        ]
        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True
        )
        self.assertEqual(goal_clips["2026-11-19|2nd|02:06|Dawson Sharkey"]["post_id"], "1")
        self.assertEqual(goal_clips["2026-11-19|2nd|11:56|Miguel Marques"]["post_id"], "2")
        by_id = {c["post_id"]: c for c in game_clips["2026-11-19"]}
        self.assertEqual(by_id["3"]["clip_type"], "highlights")
        self.assertNotIn("matched_scorer", by_id["3"])

    def test_stretched_nicknames_non_goal_exclusions_and_goal_dedupe(self) -> None:
        games_by_date = {
            dt.date(2022, 10, 8): [
                {"date": "2022-10-08", "season": "2022-23", "opponent": "Vermont"}
            ]
        }
        goals_by_date = {
            "2022-10-08": [
                fxc.GoalEvent(
                    date="2022-10-08",
                    season="2022-23",
                    opponent="Vermont",
                    period="2nd",
                    time="08:00",
                    team="Northeastern",
                    scorer="Justin Hryckowian",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2022-10-08",
                    season="2022-23",
                    opponent="Vermont",
                    period="3rd",
                    time="03:12",
                    team="Northeastern",
                    scorer="Aidan McDonough",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=True,
                    nu_score_after=2,
                    opp_score_after=0,
                ),
            ]
        }
        posts = [
            fxc.XPost(
                post_id="10",
                post_url="https://x.com/GoNUmhockey/status/10",
                handle="GoNUmhockey",
                text="RITZYYY BABYYY! His first of the season!",
                date_posted="2022-10-09T00:30:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=100,
            ),
            fxc.XPost(
                post_id="11",
                post_url="https://x.com/GoNUmhockey/status/11",
                handle="GoNUmhockey",
                text="After review: NO GOAL! The officials rule it was kicked in.",
                date_posted="2022-10-09T00:40:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=100,
            ),
            fxc.XPost(
                post_id="12",
                post_url="https://x.com/GoNUmhockey/status/12",
                handle="GoNUmhockey",
                text="First period intermission interview with Aidan McDonough on @NESN",
                date_posted="2022-10-09T00:50:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=100,
            ),
        ]
        _, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True
        )
        self.assertIn("2022-10-08|2nd|08:00|Justin Hryckowian", goal_clips)
        self.assertEqual(len(goal_clips), 1)

        # Verify merge_moment_clips evicts stale key sharing same post_id
        existing = {
            "schema_version": 1,
            "generated_at": "2026-12-01T00:00:00Z",
            "games": {},
            "goals": {
                "2022-10-08|3rd|03:12|Aidan McDonough": {
                    "post_id": "10",
                    "clip_url": "https://x.com/GoNUmhockey/status/10",
                    "text": "RITZYYY BABYYY!",
                }
            },
        }
        merged = fxc.merge_moment_clips(existing, {}, goal_clips, mode="twitterapi")
        self.assertEqual(list(merged["goals"].keys()), ["2022-10-08|2nd|08:00|Justin Hryckowian"])

    def test_excludes_recap_and_postgame_interviews(self) -> None:
        games_by_date = {
            dt.date(2018, 2, 12): [
                {"date": "2018-02-12", "season": "2017-18", "opponent": "Boston University"}
            ]
        }
        goals_by_date = {
            "2018-02-12": [
                fxc.GoalEvent(
                    date="2018-02-12",
                    season="2017-18",
                    opponent="Boston University",
                    period="1st",
                    time="17:32",
                    team="Northeastern",
                    scorer="Adam Gaudette",
                    primary_assist="",
                    secondary_assist="",
                    strength="PP",
                    is_gwg=False,
                    nu_score_after=2,
                    opp_score_after=1,
                )
            ]
        }
        posts = [
            fxc.XPost(
                post_id="963222701543448577",
                post_url="https://x.com/GoNUmhockey/status/963222701543448577",
                handle="GoNUmhockey",
                text="Gauds recaps the first period and his PPG that gave us the 2-1 lead #Beanpot | #GoNU",
                date_posted="2018-02-13T01:30:00Z",
                has_video=True,
                thumbnail_url="",
                likes=50,
                views=1000,
            ),
            fxc.XPost(
                post_id="963222701543448578",
                post_url="https://x.com/GoNUmhockey/status/963222701543448578",
                handle="GoNUmhockey",
                text="Hear what Coach Madigan and Adam Gaudette had to say after tonight's win!",
                date_posted="2018-02-13T03:00:00Z",
                has_video=True,
                thumbnail_url="",
                likes=50,
                views=1000,
            ),
        ]
        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True
        )
        self.assertEqual(game_clips, {})
        self.assertEqual(goal_clips, {})

    def test_2019_01_19_umass_defensive_play_davies_and_madden_ot_winner(self) -> None:
        games_by_date = {
            dt.date(2019, 1, 19): [
                {"date": "2019-01-19", "season": "2018-19", "opponent": "UMass"}
            ]
        }
        goals_by_date = {
            "2019-01-19": [
                fxc.GoalEvent(
                    date="2019-01-19",
                    season="2018-19",
                    opponent="UMass",
                    period="2nd",
                    time="11:04",
                    team="Northeastern",
                    scorer="Jeremy Davies",
                    primary_assist="Unassisted",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2019-01-19",
                    season="2018-19",
                    opponent="UMass",
                    period="OT",
                    time="01:12",
                    team="Northeastern",
                    scorer="Tyler Madden",
                    primary_assist="Jordan Harris",
                    secondary_assist="Brandon Hawkins",
                    strength="EV",
                    is_gwg=True,
                    nu_score_after=2,
                    opp_score_after=1,
                ),
            ]
        }
        posts = [
            fxc.XPost(
                post_id="1086792612630024192",
                post_url="https://x.com/GoNUmhockey/status/1086792612630024192",
                handle="GoNUmhockey",
                text="Big defensive play from Davies to break up Makar on a Minuteman rush. We're still scoreless with 12 minutes left in the 2nd.",
                date_posted="Sun Jan 20 01:08:45 +0000 2019",
                has_video=True,
                thumbnail_url="",
                likes=40,
                views=0,
            ),
            fxc.XPost(
                post_id="1086795002276020224",
                post_url="https://x.com/GoNUmhockey/status/1086795002276020224",
                handle="GoNUmhockey",
                text="The pick. The speed. The move. The finish. The celly.\n\n#SCtop10 | #HowlinHuskies",
                date_posted="Sun Jan 20 01:18:14 +0000 2019",
                has_video=True,
                thumbnail_url="",
                likes=120,
                views=0,
            ),
            fxc.XPost(
                post_id="1086809908404572160",
                post_url="https://x.com/GoNUmhockey/status/1086809908404572160",
                handle="GoNUmhockey",
                text="What a sequence. Huge stop from Primeau springs Hawkins for a chance before Madden looks for the rebound.",
                date_posted="Sun Jan 20 02:17:28 +0000 2019",
                has_video=True,
                thumbnail_url="",
                likes=60,
                views=0,
            ),
            fxc.XPost(
                post_id="1086812236541087744",
                post_url="https://x.com/GoNUmhockey/status/1086812236541087744",
                handle="GoNUmhockey",
                text="Makar on Primeau. Power on Power. What a save by Cayden in the final seconds to send this one to overtime!",
                date_posted="Sun Jan 20 02:26:43 +0000 2019",
                has_video=True,
                thumbnail_url="",
                likes=200,
                views=0,
            ),
            fxc.XPost(
                post_id="1086813669579603969",
                post_url="https://x.com/GoNUmhockey/status/1086813669579603969",
                handle="GoNUmhockey",
                text="No words.....\n\n#SCtop10 | #HowlinHuskies",
                date_posted="Sun Jan 20 02:32:25 +0000 2019",
                has_video=True,
                thumbnail_url="https://pbs.twimg.com/media/DxUjRJsVYAE_YpM.jpg",
                likes=326,
                views=0,
            ),
        ]
        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True
        )
        self.assertEqual(
            goal_clips["2019-01-19|2nd|11:04|Jeremy Davies"]["post_id"],
            "1086795002276020224",
        )
        self.assertEqual(
            goal_clips["2019-01-19|OT|01:12|Tyler Madden"]["post_id"],
            "1086813669579603969",
        )
        kept_ids = {c["post_id"] for c in game_clips["2019-01-19"]}
        self.assertNotIn("1086792612630024192", kept_ids)

    def test_assister_vs_scorer_disambiguation(self) -> None:
        games_by_date = {
            dt.date(2016, 12, 30): [
                {"date": "2016-12-30", "season": "2016-17", "opponent": "Clarkson"}
            ],
            dt.date(2022, 2, 4): [
                {"date": "2022-02-04", "season": "2021-22", "opponent": "Providence"}
            ],
        }
        goals_by_date = {
            "2016-12-30": [
                fxc.GoalEvent(
                    date="2016-12-30",
                    season="2016-17",
                    opponent="Clarkson",
                    period="1st",
                    time="00:47",
                    team="Northeastern",
                    scorer="Lincoln Griffin",
                    primary_assist="Unassisted",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2016-12-30",
                    season="2016-17",
                    opponent="Clarkson",
                    period="2nd",
                    time="08:19",
                    team="Northeastern",
                    scorer="Adam Gaudette",
                    primary_assist="Lincoln Griffin",
                    secondary_assist="Dylan Sikura",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=4,
                    opp_score_after=2,
                ),
                fxc.GoalEvent(
                    date="2016-12-30",
                    season="2016-17",
                    opponent="Clarkson",
                    period="2nd",
                    time="13:59",
                    team="Northeastern",
                    scorer="Zach Aston-Reese",
                    primary_assist="Nolan Stevens",
                    secondary_assist="Adam Gaudette",
                    strength="PP",
                    is_gwg=False,
                    nu_score_after=5,
                    opp_score_after=2,
                ),
            ],
            "2022-02-04": [
                fxc.GoalEvent(
                    date="2022-02-04",
                    season="2021-22",
                    opponent="Providence",
                    period="1st",
                    time="18:41",
                    team="Northeastern",
                    scorer="Aidan McDonough",
                    primary_assist="Justin Hryckowian",
                    secondary_assist="Sam Colangelo",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2022-02-04",
                    season="2021-22",
                    opponent="Providence",
                    period="3rd",
                    time="18:07",
                    team="Northeastern",
                    scorer="Sam Colangelo",
                    primary_assist="Aidan McDonough",
                    secondary_assist="",
                    strength="EN",
                    is_gwg=False,
                    nu_score_after=4,
                    opp_score_after=1,
                ),
            ],
        }
        posts = [
            fxc.XPost(
                post_id="814986547980169216",
                post_url="https://x.com/GoNUmhockey/status/814986547980169216",
                handle="GoNUmhockey",
                text="WATCH: Huskies cause a turnover, and Grififn pots his fifth of the year #GoNU",
                date_posted="2016-12-31T00:08:00Z",
                has_video=True,
                thumbnail_url="",
                likes=25,
                views=0,
            ),
            fxc.XPost(
                post_id="815002360787308544",
                post_url="https://x.com/GoNUmhockey/status/815002360787308544",
                handle="GoNUmhockey",
                text="WATCH: Sikura tosses it into a dangerous area, and Griffin's rebound pops out to Gaudette for his 10th of the season #GoNU",
                date_posted="2016-12-31T01:10:00Z",
                has_video=True,
                thumbnail_url="",
                likes=30,
                views=0,
            ),
            fxc.XPost(
                post_id="815005121088090112",
                post_url="https://x.com/GoNUmhockey/status/815005121088090112",
                handle="GoNUmhockey",
                text="WATCH: Sikura. Gaudette. Stevens. Aston-Reese. Goal. #GoNU",
                date_posted="2016-12-31T01:21:00Z",
                has_video=True,
                thumbnail_url="",
                likes=45,
                views=0,
            ),
            fxc.XPost(
                post_id="1489759546205609986",
                post_url="https://x.com/GoNUmhockey/status/1489759546205609986",
                handle="GoNUmhockey",
                text="SAMMY &gt; RITZY &gt; DUNZO\n\n#HowlinHuskies",
                date_posted="2022-02-05T00:35:00Z",
                has_video=True,
                thumbnail_url="",
                likes=90,
                views=0,
            ),
        ]
        _, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True
        )
        self.assertEqual(goal_clips["2016-12-30|1st|00:47|Lincoln Griffin"]["post_id"], "814986547980169216")
        self.assertEqual(goal_clips["2016-12-30|2nd|08:19|Adam Gaudette"]["post_id"], "815002360787308544")
        self.assertEqual(goal_clips["2016-12-30|2nd|13:59|Zach Aston-Reese"]["post_id"], "815005121088090112")
        self.assertEqual(goal_clips["2022-02-04|1st|18:41|Aidan McDonough"]["post_id"], "1489759546205609986")
        self.assertNotIn("2022-02-04|3rd|18:07|Sam Colangelo", goal_clips)

    def test_excludes_non_goals_opponent_saves_and_promos(self) -> None:
        games_by_date = {
            dt.date(2019, 3, 22): [
                {"date": "2019-03-22", "season": "2018-19", "opponent": "Boston University"}
            ],
            dt.date(2024, 2, 2): [
                {"date": "2024-02-02", "season": "2023-24", "opponent": "Maine"}
            ],
            dt.date(2023, 10, 7): [
                {"date": "2023-10-07", "season": "2023-24", "opponent": "Stonehill"}
            ],
        }
        goals_by_date = {
            "2019-03-22": [
                fxc.GoalEvent(
                    date="2019-03-22",
                    season="2018-19",
                    opponent="Boston University",
                    period="3rd",
                    time="00:16",
                    team="Northeastern",
                    scorer="Tyler Madden",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=1,
                ),
                fxc.GoalEvent(
                    date="2019-03-22",
                    season="2018-19",
                    opponent="Boston University",
                    period="OT",
                    time="15:44",
                    team="Northeastern",
                    scorer="Zach Solow",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=True,
                    nu_score_after=2,
                    opp_score_after=1,
                ),
            ],
            "2024-02-02": [
                fxc.GoalEvent(
                    date="2024-02-02",
                    season="2023-24",
                    opponent="Maine",
                    period="1st",
                    time="11:10",
                    team="Northeastern",
                    scorer="Dylan Hryckowian",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=0,
                )
            ],
            "2023-10-07": [
                fxc.GoalEvent(
                    date="2023-10-07",
                    season="2023-24",
                    opponent="Stonehill",
                    period="2nd",
                    time="09:38",
                    team="Northeastern",
                    scorer="Vinny Borgesi",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=3,
                    opp_score_after=0,
                )
            ],
        }
        posts = [
            fxc.XPost(
                post_id="1",
                post_url="https://x.com/GoNUmhockey/status/1",
                handle="GoNUmhockey",
                text="Madden wheeeeeels and whips - that didn't miss by much. #HowlinHuskies",
                date_posted="2019-03-23T01:00:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=0,
            ),
            fxc.XPost(
                post_id="2",
                post_url="https://x.com/GoNUmhockey/status/2",
                handle="GoNUmhockey",
                text="Oettinger with his best of the night, robbing Solow #HowlinHuskies",
                date_posted="2019-03-23T01:10:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=0,
            ),
            fxc.XPost(
                post_id="3",
                post_url="https://x.com/GoNUmhockey/status/3",
                handle="GoNUmhockey",
                text="Look at this sequence by Madden. First the big shot block on the PK to draw a call.",
                date_posted="2019-03-23T01:15:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=0,
            ),
            fxc.XPost(
                post_id="4",
                post_url="https://x.com/GoNUmhockey/status/4",
                handle="GoNUmhockey",
                text="Let Tyler Madden's teammates tell you why you should vote for him for the @HobeyBakerAward. Voting closes Sunday!",
                date_posted="2019-03-23T01:20:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=0,
            ),
            fxc.XPost(
                post_id="5",
                post_url="https://x.com/GoNUmhockey/status/5",
                handle="GoNUmhockey",
                text="Tyler Madden had a monster game for the #HowlinHuskies, finishing with a goal and three assists.",
                date_posted="2019-03-23T02:20:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=0,
            ),
            fxc.XPost(
                post_id="6",
                post_url="https://x.com/GoNUmhockey/status/6",
                handle="GoNUmhockey",
                text="Step right up and try your hand at the Hryckowian Brothers' spelling bee 🐝",
                date_posted="2024-02-02T20:00:00Z",
                has_video=True,
                thumbnail_url="",
                likes=10,
                views=0,
            ),
            # "in the first game" must NOT trigger a 1st-period constraint against Borgesi's 2nd-period goal
            fxc.XPost(
                post_id="7",
                post_url="https://x.com/GoNUmhockey/status/7",
                handle="GoNUmhockey",
                text="A Borgesi goal in the first game of the season!",
                date_posted="2023-10-08T00:15:00Z",
                has_video=True,
                thumbnail_url="",
                likes=50,
                views=0,
            ),
        ]
        game_clips, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True
        )
        self.assertNotIn("2019-03-22", game_clips)
        self.assertNotIn("2024-02-02", game_clips)
        self.assertEqual(goal_clips["2023-10-07|2nd|09:38|Vinny Borgesi"]["post_id"], "7")

    def test_multi_goal_ordinals_and_hat_trick(self) -> None:
        games_by_date = {
            dt.date(2018, 11, 10): [
                {"date": "2018-11-10", "season": "2018-19", "opponent": "UConn"}
            ],
            dt.date(2019, 11, 22): [
                {"date": "2019-11-22", "season": "2019-20", "opponent": "Maine"}
            ],
        }
        goals_by_date = {
            "2018-11-10": [
                fxc.GoalEvent(
                    date="2018-11-10",
                    season="2018-19",
                    opponent="UConn",
                    period="3rd",
                    time="01:40",
                    team="Northeastern",
                    scorer="Grant Jozefek",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=2,
                    opp_score_after=3,
                ),
                fxc.GoalEvent(
                    date="2018-11-10",
                    season="2018-19",
                    opponent="UConn",
                    period="3rd",
                    time="03:57",
                    team="Northeastern",
                    scorer="Grant Jozefek",
                    primary_assist="Brandon Hawkins",
                    secondary_assist="Ryan Shea",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=3,
                    opp_score_after=4,
                ),
            ],
            "2019-11-22": [
                fxc.GoalEvent(
                    date="2019-11-22",
                    season="2019-20",
                    opponent="Maine",
                    period="1st",
                    time="04:00",
                    team="Northeastern",
                    scorer="Tyler Madden",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=1,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2019-11-22",
                    season="2019-20",
                    opponent="Maine",
                    period="1st",
                    time="12:00",
                    team="Northeastern",
                    scorer="Tyler Madden",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=2,
                    opp_score_after=0,
                ),
                fxc.GoalEvent(
                    date="2019-11-22",
                    season="2019-20",
                    opponent="Maine",
                    period="2nd",
                    time="07:52",
                    team="Northeastern",
                    scorer="Tyler Madden",
                    primary_assist="",
                    secondary_assist="",
                    strength="EV",
                    is_gwg=False,
                    nu_score_after=4,
                    opp_score_after=1,
                ),
            ],
        }
        posts = [
            fxc.XPost(
                post_id="jozy1",
                post_url="https://x.com/GoNUmhockey/status/jozy1",
                handle="GoNUmhockey",
                text="Have a look at that first goal from Jozy early in the third period #HowlinHuskies",
                date_posted="2018-11-11T02:18:00Z",
                has_video=True,
                thumbnail_url="",
                likes=20,
                views=0,
            ),
            fxc.XPost(
                post_id="jozy2",
                post_url="https://x.com/GoNUmhockey/status/jozy2",
                handle="GoNUmhockey",
                text="And here's a free lesson on how to transition from defense to offense, courtesy of Ryan Shea, Brandon Hawkins and Grant Jozefek",
                date_posted="2018-11-11T02:21:00Z",
                has_video=True,
                thumbnail_url="",
                likes=25,
                views=0,
            ),
            fxc.XPost(
                post_id="mad2a",
                post_url="https://x.com/GoNUmhockey/status/mad2a",
                handle="GoNUmhockey",
                text="🚨ITS TYLER MADDEN! (AGAIN!)🚨 With this second of the night, Tyler Madden gives NU a 2-0 lead",
                date_posted="2019-11-23T00:35:00Z",
                has_video=True,
                thumbnail_url="",
                likes=40,
                views=0,
            ),
            fxc.XPost(
                post_id="mad2b",
                post_url="https://x.com/GoNUmhockey/status/mad2b",
                handle="GoNUmhockey",
                text="Knock, Knock! 🚨ITS TYLER MADDEN! (AGAIN!)🚨 With this second of the night, Tyler Madden makes it 2-0",
                date_posted="2019-11-23T00:36:00Z",
                has_video=True,
                thumbnail_url="",
                likes=50,
                views=0,
            ),
            fxc.XPost(
                post_id="mad3",
                post_url="https://x.com/GoNUmhockey/status/mad3",
                handle="GoNUmhockey",
                text="🎩🎩🎩HAT TRICK 🎩🎩🎩 With his THIRD of the night, Tyler Madden makes it 4-1!",
                date_posted="2019-11-23T01:33:00Z",
                has_video=True,
                thumbnail_url="",
                likes=100,
                views=0,
            ),
        ]
        _, goal_clips = fxc.match_posts_to_games_and_goals(
            posts, games_by_date, goals_by_date, require_video=True
        )
        self.assertEqual(goal_clips["2018-11-10|3rd|01:40|Grant Jozefek"]["post_id"], "jozy1")
        self.assertEqual(goal_clips["2018-11-10|3rd|03:57|Grant Jozefek"]["post_id"], "jozy2")
        self.assertEqual(goal_clips["2019-11-22|1st|12:00|Tyler Madden"]["post_id"], "mad2a")
        self.assertEqual(goal_clips["2019-11-22|2nd|07:52|Tyler Madden"]["post_id"], "mad3")

    def test_merge_rematch_drops_stale_entries_and_preserves_curated(self) -> None:
        existing = {
            "games": {
                "2019-01-19": [
                    {
                        "post_id": "stale_def",
                        "clip_url": "https://x.com/GoNUmhockey/status/stale_def",
                        "handle": "GoNUmhockey",
                        "text": "Big defensive play from Davies",
                        "date_posted": "Sun Jan 20 01:08:45 +0000 2019",
                        "clip_type": "goal",
                        "matched_scorer": "Jeremy Davies",
                        "priority": 100,
                        "likes": 10,
                    },
                    {
                        "post_id": "curated_1",
                        "clip_url": "https://x.com/GoNUmhockey/status/curated_1",
                        "handle": "GoNUmhockey",
                        "text": "Curated override clip",
                        "date_posted": "Sun Jan 20 02:32:25 +0000 2019",
                        "clip_type": "goal",
                        "curated": True,
                        "priority": 100,
                        "likes": 500,
                    },
                ]
            },
            "goals": {
                "2019-01-19|2nd|11:04|Jeremy Davies": {
                    "post_id": "stale_def",
                    "clip_url": "https://x.com/GoNUmhockey/status/stale_def",
                    "text": "Big defensive play from Davies",
                },
                "2019-01-19|OT|01:12|Tyler Madden": {
                    "post_id": "curated_1",
                    "clip_url": "https://x.com/GoNUmhockey/status/curated_1",
                    "text": "Curated override clip",
                    "curated": True,
                },
            },
        }
        # Only non-curated posts are converted for rematch
        rematch_posts = fxc.existing_manifest_to_posts(existing)
        self.assertEqual([p.post_id for p in rematch_posts], ["stale_def"])

        merged = fxc.merge_moment_clips(
            existing,
            new_game_clips={},
            new_goal_clips={},
            mode="twitterapi",
            rematched_post_ids={"stale_def"},
        )
        self.assertNotIn("2019-01-19|2nd|11:04|Jeremy Davies", merged["goals"])
        self.assertIn("2019-01-19|OT|01:12|Tyler Madden", merged["goals"])
        self.assertEqual(
            [c["post_id"] for c in merged["games"]["2019-01-19"]],
            ["curated_1"],
        )


if __name__ == "__main__":
    unittest.main()
