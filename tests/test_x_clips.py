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


if __name__ == "__main__":
    unittest.main()
