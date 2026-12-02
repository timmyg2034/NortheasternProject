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


if __name__ == "__main__":
    unittest.main()
