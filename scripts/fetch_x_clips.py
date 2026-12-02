#!/usr/bin/env python3
"""X (Twitter) Highlight & Goal Clips Indexer using Bright Data (Phase 2).

Matches X video posts from curated college hockey accounts (@GoNUmhockey,
@hockey_east, @GoNUathletics, @NESN, @NCAAIceHockey) to games in
`northeastern_game_results.csv` and specific goal events in
`northeastern_goal_events.csv`, writing `backend/moment_clips.json`.

Modes:
  - profile : Calls Bright Data `Profiles - Collect by URL` (`gd_lwxmeb2u1cniijd7t4`)
              for each curated account (1 record per profile; returns recent posts).
  - discover: Calls Bright Data `Posts` (`gd_lwxkxvnf1cynvib9co`) with
              `type=discover_new&discover_by=profile_url` and `[game_date, game_date+1]`
              windows (for historical backfill if enabled on your Bright Data account).
  - file    : Parses a locally downloaded Bright Data JSON / NDJSON snapshot file
              (`--input-file path/to/snapshot.json`) with zero API calls.

Usage:
  BRIGHTDATA_API_KEY=... python3 scripts/fetch_x_clips.py --mode profile
  BRIGHTDATA_API_KEY=... python3 scripts/fetch_x_clips.py --mode discover --season 2025-26
  python3 scripts/fetch_x_clips.py --mode file --input-file snapshot.json
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GAMES_CSV = REPO_ROOT / "northeastern_game_results.csv"
DEFAULT_GOALS_CSV = REPO_ROOT / "northeastern_goal_events.csv"
DEFAULT_ROSTERS_CSV = REPO_ROOT / "northeastern_rosters.csv"
DEFAULT_OUTPUT_JSON = REPO_ROOT / "backend" / "moment_clips.json"

BRIGHTDATA_API_BASE = "https://api.brightdata.com/datasets/v3"
DATASET_X_PROFILES = "gd_lwxmeb2u1cniijd7t4"
DATASET_X_POSTS = "gd_lwxkxvnf1cynvib9co"
USER_AGENT = "NortheasternHockeyStats/1.0 (+https://northeasternhockeystats.com)"


@dataclass(frozen=True)
class XAccount:
    handle: str
    label: str
    nu_account: bool
    priority: int

    @property
    def profile_url(self) -> str:
        return f"https://x.com/{self.handle.lstrip('@')}"


CURATED_X_ACCOUNTS: tuple[XAccount, ...] = (
    XAccount(handle="GoNUmhockey", label="Northeastern Men's Hockey", nu_account=True, priority=100),
    XAccount(handle="GoNUathletics", label="Northeastern Athletics", nu_account=True, priority=90),
    XAccount(handle="hockey_east", label="Hockey East", nu_account=False, priority=85),
    XAccount(handle="NESN", label="NESN", nu_account=False, priority=75),
    XAccount(handle="NCAAIceHockey", label="NCAA Ice Hockey", nu_account=False, priority=70),
)

_NORTHEASTERN_MENTION_RE = re.compile(
    r"\b(?:northeastern|gonumhockey|gonuathletics|nu\s+huskies)\b",
    re.IGNORECASE,
)
_EXCLUDE_WOMEN_RE = re.compile(
    r"\b(?:women'?s?|whky|whea|wih|\w*whockey|lady)\b",
    re.IGNORECASE,
)
_EXCLUDE_PROMO_RE = re.compile(
    r"\b(?:spectators|vaccination|booster|tickets?|parking|merch|giveaway|auction|"
    r"podcast|presser|press\s+conference|puck\s+drop\s+in|starting\s+lineup|tonight'?s\s+lines|"
    r"spoke\s+following|hear\s+(?:from|what|his|her|their)|head\s+hockey\s+coach|associate\s+head\s+coach|"
    r"underway|goal\s+predictions?|media\s+break|intermission\s+interview|\binterview\b|"
    r"preview\s+(?:our|the|tonight'?s)|checking\s+in\s+ahead|now\s+in\s+goal|"
    r"recaps|had\s+to\s+say|has\s+to\s+say|stopped\s+by|visited\s+with|to\s+discuss|"
    r"post[\s-]?game|caught\s+up\s+with|chatted\s+with|coach\s+(?:madigan|keefe|cronin))\b",
    re.IGNORECASE,
)
_NON_GOAL_EVENT_RE = re.compile(
    r"\b(?:penalty\s+kill|kill(?:s|ing)?\s+the\s+penalty|shootout|"
    r"heads?\s+to\s+the\s+(?:penalty\s+)?box|no\s+goal|but\s+\w+\s+is\s+there)\b",
    re.IGNORECASE,
)
_GOAL_SIGNAL_RE = re.compile(
    r"\b(?:goal|scores?|scored|ppg|shg|gwg|ot\s+winner|power[\s-]?play|\bpp\b|short[\s-]?handed|"
    r"empty\s+net(?:ter)?|hat\s+trick|ties\s+it|takes\s+the\s+lead|on\s+the\s+board|buries|pots|nets|"
    r"first\s+(?:career|collegiate|as\s+(?:a\s+)?husky|of\s+the\s+(?:year|season))|one[\s-]?timer|snipe|"
    r"backhand(?:ed|er)?|bar\s+down|top\s+shelf|extra\s+point|celly|ripper|tacks\s+on|"
    r"gets\s+us\s+started|punches\s+this\s+one\s+home|fin-?ishes|two-goal\s+lead|one-goal\s+game)\b",
    re.IGNORECASE,
)
_PERIOD_PREFIX_RE = re.compile(r"^\s*(?:1st|2nd|3rd|ot|1ot|2ot|so)\s*[|:•\-]", re.IGNORECASE | re.MULTILINE)
_SCORE_CHANGE_RE = re.compile(
    r"\b(?:makes\s+it|cuts\s+it|ties\s+it|extends|leads?|up|puts\s+(?:nu|us|the\s+huskies)\s+up)\s+\d+-\d+\b|"
    r"\b\d+-\d+\s+(?:lead|huskies|northeastern|nu)\b",
    re.IGNORECASE,
)
_PLAYER_NICKNAMES: dict[str, tuple[str, ...]] = {
    "jacob mathieu": ("chewy",),
    "giacomo martino": ("marty",),
    "justin hryckowian": ("ritz", "ritzy"),
    "dylan hryckowian": ("ritz", "ritzy"),
    "james fisher": ("fish",),
    "joaquim lemay": ("jo",),
    "cristophe tellier": ("telly",),
    "gunnarwolfe fontaine": ("wolfe",),
    "matt choupani": ("choups",),
    "sam colangelo": ("sammy", "goal-angelo"),
    "jakov novak": ("novy",),
    "michael outzen": ("outy",),
    "jordan harris": ("jordo",),
    "jack williams": ("willy",),
    "eric williams": ("willy",),
    "adam gaudette": ("gauds",),
    "dylan sikura": ("sikky",),
    "alex campbell": ("soupy",),
}
_GOALIE_NICKNAMES_RE = re.compile(
    r"\b(?:lz|whitey|murph|semp|dev)\b",
    re.IGNORECASE,
)
_SAVE_SIGNAL_RE = re.compile(
    r"\b(?:saves?|robbery|robbed|pad\s+save|glove\s+save|shutout|denies|stones|"
    r"brick\s+wall|no\s+stick|penalty\s+shot|netminder|'tender|"
    r"(?:big|huge|great|nice|massive|incredible|breakaway|pad|glove|key|clutch|another)\s+stop|"
    r"stopped\s+it|stops\s+the)\b",
    re.IGNORECASE,
)
_HIGHLIGHT_SIGNAL_RE = re.compile(
    r"\b(?:highlights?|recap|condensed|re-?watch|"
    r"(?:two|three|four|five)-point\s+game|"
    r"(?:two|three|four|\d+)\s+goals?\s+and\s+(?:\d+|an?|two|three|four)\s+assists?)\b",
    re.IGNORECASE,
)
_FIRST_CAREER_RE = re.compile(
    r"\bfirst\s+(?:career|collegiate)\s+goal\b|\bfirst\s+as\s+(?:a\s+)?husky\b|"
    r"\bgoal\s+#?1\s+(?:in\s+the\s+books|of\s+his\s+career)\b",
    re.IGNORECASE,
)
_OPENS_SCORING_RE = re.compile(
    r"\b(?:on\s+the\s+board|opens\s+the\s+scoring|gets\s+us\s+started)\b",
    re.IGNORECASE,
)
_PP_SIGNAL_RE = re.compile(r"\b(?:power[\s-]?play|ppg|pp)\b", re.IGNORECASE)
_SH_SIGNAL_RE = re.compile(r"\b(?:short[\s-]?handed|shg|shorthanded)\b", re.IGNORECASE)
_EN_SIGNAL_RE = re.compile(r"\b(?:empty\s+net(?:ter)?|eng)\b", re.IGNORECASE)
_TIES_RE = re.compile(r"\b(?:ties\s+(?:it|this\s+one|things)|tied\s+it|even\s+it|levels\s+it)\b", re.IGNORECASE)
_TWO_GOAL_LEAD_RE = re.compile(r"\btwo[\s-]goal\s+lead\b", re.IGNORECASE)
_HANDLE_RE = re.compile(r"@([A-Za-z0-9_]{3,})")
_JERSEY_RE = re.compile(r"(?:\bno\.?\s*|#)(\d{1,2})\b", re.IGNORECASE)
_CAPTAIN_RE = re.compile(r"\b(?:cap|captain)(?:['’]?s)?\b", re.IGNORECASE)
_COMMON_2LETTER_WORDS = frozenset({
    "NU", "PP", "SH", "OT", "SO", "EN", "BU", "BC", "PC", "ME", "VT", "TV", "US",
    "NO", "IN", "ON", "TO", "UP", "IT", "IS", "AT", "OF", "OR", "GO", "WE", "HE",
    "MY", "BY", "DO", "AM", "PM", "VS", "PK", "GW", "IF", "AS", "AN", "BE", "SO",
    "OH", "OK", "HI", "NH", "MA", "CT", "RI", "NY", "NJ", "PA", "MI", "MN", "WI",
    "ND", "OH", "AK", "CO", "AZ", "CA", "FL", "TX", "NC", "VA", "MD", "DE",
})


@dataclass
class GoalEvent:
    date: str
    season: str
    opponent: str
    period: str
    time: str
    team: str
    scorer: str
    primary_assist: str
    secondary_assist: str
    strength: str
    is_gwg: bool
    nu_score_after: int | None
    opp_score_after: int | None


@dataclass
class XPost:
    post_id: str
    post_url: str
    handle: str
    text: str
    date_posted: str  # ISO-8601
    has_video: bool
    thumbnail_url: str
    likes: int
    views: int


def load_games(csv_path: Path) -> dict[dt.date, list[dict[str, str]]]:
    by_date: dict[dt.date, list[dict[str, str]]] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            d_str = (row.get("date") or "").strip()
            if not d_str:
                continue
            try:
                d = dt.date.fromisoformat(d_str)
            except ValueError:
                continue
            by_date.setdefault(d, []).append(row)
    return by_date


def load_goals(csv_path: Path) -> dict[str, list[GoalEvent]]:
    by_date: dict[str, list[GoalEvent]] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            d_str = (row.get("date") or "").strip()
            if not d_str:
                continue

            def _to_int(v: Any) -> int | None:
                try:
                    return int(float(v))
                except (TypeError, ValueError):
                    return None

            ev = GoalEvent(
                date=d_str,
                season=(row.get("season") or "").strip(),
                opponent=(row.get("opponent") or "").strip(),
                period=(row.get("period") or "").strip(),
                time=(row.get("time") or "").strip(),
                team=(row.get("team") or "").strip(),
                scorer=(row.get("scorer") or "").strip(),
                primary_assist=(row.get("primary_assist") or "").strip(),
                secondary_assist=(row.get("secondary_assist") or "").strip(),
                strength=(row.get("strength") or "").strip(),
                is_gwg=str(row.get("is_gwg") or "0").strip() == "1",
                nu_score_after=_to_int(row.get("nu_score_after")),
                opp_score_after=_to_int(row.get("opp_score_after")),
            )
            by_date.setdefault(d_str, []).append(ev)
    return by_date


def _fold_ascii(text: str) -> str:
    if not text:
        return ""
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


@dataclass
class RosterMeta:
    jersey_to_players: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    captains_by_season: dict[str, set[str]] = field(default_factory=dict)
    goalie_lasts_by_season: dict[str, set[str]] = field(default_factory=dict)


def load_roster_meta(csv_path: Path | None = None) -> RosterMeta:
    path = csv_path or DEFAULT_ROSTERS_CSV
    meta = RosterMeta()
    if not path.exists():
        return meta
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            season = (row.get("season") or "").strip()
            name = _fold_ascii((row.get("player_name") or "").strip()).lower()
            if not season or not name:
                continue
            jersey = (row.get("jersey_number") or "").strip().lstrip("#")
            if jersey.isdigit():
                meta.jersey_to_players.setdefault((season, str(int(jersey))), set()).add(name)
            if str(row.get("is_captain") or "0").strip() == "1":
                meta.captains_by_season.setdefault(season, set()).add(name)
            pos = (row.get("position") or "").strip().upper()
            if pos == "G":
                parts = [p for p in re.split(r"[\s\-]+", name) if p]
                if parts:
                    meta.goalie_lasts_by_season.setdefault(season, set()).add(parts[-1])
    return meta


def _period_sort_key(period: str) -> int:
    p = (period or "").strip().lower()
    if p in ("1st", "1"):
        return 1
    if p in ("2nd", "2"):
        return 2
    if p in ("3rd", "3"):
        return 3
    if p in ("ot", "1ot", "ot1", "4"):
        return 4
    if p in ("2ot", "ot2", "5"):
        return 5
    return 6


def _time_sort_key(t: str) -> tuple[int, float]:
    m = re.match(r"^\s*(\d+):(\d+(?:\.\d+)?)", t or "")
    if not m:
        return (99, 99.0)
    return (int(m.group(1)), float(m.group(2)))


def _compute_first_career_goals(goals_by_date: dict[str, list[GoalEvent]]) -> set[str]:
    first_keys: set[str] = set()
    seen_scorers: set[str] = set()
    for d_str in sorted(goals_by_date.keys()):
        nu_gls = [g for g in goals_by_date[d_str] if g.team == "Northeastern"]
        nu_gls.sort(key=lambda g: (_period_sort_key(g.period), _time_sort_key(g.time)))
        for g in nu_gls:
            sc = _fold_ascii(g.scorer).strip().lower()
            if not sc or sc in seen_scorers:
                continue
            seen_scorers.add(sc)
            first_keys.add(f"{g.date}|{g.period}|{g.time}|{g.scorer}")
    return first_keys


def _parse_post_datetime(date_str: str) -> dt.datetime | None:
    s = (date_str or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        parsed = parsedate_to_datetime(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except Exception:
        pass
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m:
        d = dt.date.fromisoformat(m.group(1))
        return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
    return None


def _extract_handle_from_url(url: str) -> str:
    m = re.search(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/status/\d+", url or "", re.IGNORECASE)
    return m.group(1) if m else ""


def _record_has_video(raw: dict[str, Any]) -> bool:
    for key in ("videos", "video", "media", "attachments"):
        val = raw.get(key)
        if isinstance(val, list) and len(val) > 0:
            if key in ("videos", "video"):
                return True
            for item in val:
                if isinstance(item, dict) and str(item.get("type", "")).lower() == "video":
                    return True
        elif isinstance(val, dict) and val:
            return True
    # TwitterAPI.io schema: extendedEntities.media / entities.media
    for ent_key in ("extendedEntities", "entities"):
        ent = raw.get(ent_key)
        if isinstance(ent, dict) and isinstance(ent.get("media"), list):
            for m in ent["media"]:
                if isinstance(m, dict) and str(m.get("type", "")).lower() == "video":
                    return True
    if raw.get("video_url") or raw.get("has_video"):
        return True
    ext = str(raw.get("external_url") or "")
    if "video.twimg.com" in ext:
        return True
    return False


def _extract_thumbnail(raw: dict[str, Any]) -> str:
    for key in ("thumbnail", "preview_image", "video_poster"):
        v = raw.get(key)
        if isinstance(v, str) and v.startswith("https://"):
            return v
    photos = raw.get("photos")
    if isinstance(photos, list) and photos and isinstance(photos[0], str) and photos[0].startswith("https://"):
        return photos[0]
    videos = raw.get("videos")
    if isinstance(videos, list) and videos and isinstance(videos[0], dict):
        for k in ("thumbnail", "poster", "preview_image"):
            v = videos[0].get(k)
            if isinstance(v, str) and v.startswith("https://"):
                return v
    for ent_key in ("extendedEntities", "entities"):
        ent = raw.get(ent_key)
        if isinstance(ent, dict) and isinstance(ent.get("media"), list):
            for m in ent["media"]:
                if isinstance(m, dict):
                    v = m.get("media_url_https") or m.get("media_url")
                    if isinstance(v, str) and v.startswith("https://"):
                        return v
    return ""


def normalize_brightdata_records(raw_records: list[dict[str, Any]]) -> list[XPost]:
    """Flatten Bright Data & TwitterAPI.io tweet records into XPost objects."""
    posts: list[XPost] = []
    seen_ids: set[str] = set()

    def _add_post(rec: dict[str, Any], fallback_handle: str = "") -> None:
        post_url = str(rec.get("post_url") or rec.get("url") or "").strip()
        post_id = str(rec.get("post_id") or rec.get("id") or "").strip()
        if not post_id and post_url:
            m = re.search(r"/status/(\d+)", post_url)
            if m:
                post_id = m.group(1)
        if not post_id or not re.match(r"^\d{5,25}$", post_id):
            return
        if post_id in seen_ids:
            return
        seen_ids.add(post_id)

        author_obj = rec.get("author") if isinstance(rec.get("author"), dict) else {}
        handle = str(
            rec.get("user_posted")
            or rec.get("author_handle")
            or author_obj.get("userName")
            or _extract_handle_from_url(post_url)
            or fallback_handle
        ).lstrip("@")
        if not post_url:
            post_url = f"https://x.com/{handle or 'i'}/status/{post_id}"
        else:
            post_url = post_url.replace("https://twitter.com/", "https://x.com/")

        text = str(rec.get("description") or rec.get("text") or rec.get("full_text") or "").strip()
        date_posted = str(rec.get("date_posted") or rec.get("created_at") or rec.get("createdAt") or "").strip()

        def _num(v: Any) -> int:
            try:
                return int(v or 0)
            except (TypeError, ValueError):
                return 0

        posts.append(
            XPost(
                post_id=post_id,
                post_url=post_url,
                handle=handle,
                text=text,
                date_posted=date_posted,
                has_video=_record_has_video(rec),
                thumbnail_url=_extract_thumbnail(rec),
                likes=_num(rec.get("likes") if rec.get("likes") is not None else rec.get("likeCount")),
                views=_num(rec.get("views") if rec.get("views") is not None else rec.get("viewCount")),
            )
        )

    for item in raw_records:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("posts"), list):
            prof_url = str(item.get("url") or "").strip()
            m_prof = re.search(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)(?:[/?#]|$)", prof_url, re.IGNORECASE)
            raw_id = str(item.get("id") or "").lstrip("@")
            prof_handle = m_prof.group(1) if m_prof else ("" if raw_id.isdigit() else raw_id)
            for sub in item["posts"]:
                if isinstance(sub, dict):
                    _add_post(sub, fallback_handle=prof_handle)
        else:
            _add_post(item)

    return posts


def _account_for_handle(handle: str) -> XAccount | None:
    low = handle.lstrip("@").lower()
    for acc in CURATED_X_ACCOUNTS:
        if acc.handle.lower() == low:
            return acc
    return None


def _game_date_from_post_dt(post_dt: dt.datetime) -> dt.date:
    """Convert UTC timestamp to US/Eastern calendar date (evening games stay on game date)."""
    eastern_dt = post_dt.astimezone(dt.timezone(dt.timedelta(hours=-5)))
    # Late-night postgame highlights posted between midnight and 3 AM ET belong to the prior evening's game
    if eastern_dt.hour < 4:
        return eastern_dt.date() - dt.timedelta(days=1)
    return eastern_dt.date()


def _scorer_last_name(scorer: str) -> str:
    parts = [p for p in re.split(r"\s+", (scorer or "").strip()) if p]
    if not parts:
        return ""
    last = re.sub(r"[^a-zA-Z'-]", "", parts[-1])
    return last


def _scorer_first_name(name: str) -> str:
    parts = [p for p in re.split(r"\s+", _fold_ascii(name).strip()) if p]
    if len(parts) < 2:
        return ""
    return re.sub(r"[^a-zA-Z'-]", "", parts[0])


def _extract_period_token(text: str) -> str | None:
    m = _PERIOD_PREFIX_RE.search(text or "")
    if m:
        tok = m.group(0).strip().rstrip("|:•-").strip().lower()
        return "ot" if tok in ("1ot", "2ot") else tok
    m2 = re.search(
        r"\b(?:in\s+the\s+(1st|2nd|3rd|first|second|third)|(1st|2nd|3rd|first|second|third)\s+period)\b",
        text or "",
        re.IGNORECASE,
    )
    if m2:
        w = (m2.group(1) or m2.group(2) or "").lower()
        return {"first": "1st", "second": "2nd", "third": "3rd"}.get(w, w)
    if re.search(r"\b(?:in\s+)?(?:overtime|ot\s+winner)\b", text or "", re.IGNORECASE):
        return "ot"
    return None


def _scorer_match_score(
    post_text: str,
    text_low: str,
    handles_alpha: list[str],
    jerseys: list[str],
    has_captain_ref: bool,
    g: GoalEvent,
    roster_meta: RosterMeta,
    first_career_goal_keys: set[str],
) -> tuple[int, bool]:
    """Return (score, has_direct_identity_or_milestone_match) for a candidate goal."""
    scorer_fold = _fold_ascii(g.scorer).strip().lower()
    last = _fold_ascii(_scorer_last_name(g.scorer)).lower()
    first = _scorer_first_name(g.scorer).lower()
    direct = False
    score = 0

    text_squeezed = re.sub(r"([a-z])\1{2,}", r"\1", text_low)

    # 1. Last name (exact, plural/possessive, stretched, or automatic hockey -y suffix like Jones -> Jonesy)
    if last and len(last) >= 3:
        if re.search(rf"\b{re.escape(last)}(?:['’]?s)?\b", text_low) or re.search(
            rf"\b{re.escape(last)}(?:['’]?s)?\b", text_squeezed
        ):
            score += 10
            direct = True
        elif len(last) >= 4 and not last.endswith("y") and re.search(rf"\b{re.escape(last)}y\b", text_low):
            score += 10
            direct = True

    # 2. Curated player nicknames (Chewy, Marty, Ritz, Fish, Jo, Telly, Wolfe, Choups, etc.)
    for nick in _PLAYER_NICKNAMES.get(scorer_fold, ()):
        if re.search(rf"\b{re.escape(nick)}(?:['’]?s)?\b", text_low) or re.search(
            rf"\b{re.escape(nick)}(?:['’]?s)?\b", text_squeezed
        ):
            score += 10
            direct = True
            break

    # 3. @handle matching (@j91williams, @amcdonough10, @Gunnarwolfe4, @mattchoups9, @scolangelo16)
    if not direct and handles_alpha:
        for h in handles_alpha:
            if last and len(last) >= 4 and last in h:
                score += 10
                direct = True
                break
            if first and len(first) >= 5 and first in h:
                score += 10
                direct = True
                break
            if first and last and len(first) >= 3 and len(last) >= 5 and (first[:4] + last[:5]) in h:
                score += 10
                direct = True
                break

    # 4. Uppercase 2-letter player initials in original text (e.g. "DC", "JC")
    if not direct and first and last:
        initials = (first[0] + last[0]).upper()
        if initials not in _COMMON_2LETTER_WORDS and re.search(rf"\b{re.escape(initials)}\b", post_text):
            score += 10
            direct = True

    # 5. Roster jersey number ("No. 11", "#11")
    if not direct and jerseys and g.season:
        for num in jerseys:
            if scorer_fold in roster_meta.jersey_to_players.get((g.season, num), set()):
                score += 10
                direct = True
                break

    # 6. Roster captain ("Cap", "Captain")
    if not direct and has_captain_ref and g.season:
        if scorer_fold in roster_meta.captains_by_season.get(g.season, set()):
            score += 10
            direct = True

    # 7. First career / collegiate goal milestone
    goal_key = f"{g.date}|{g.period}|{g.time}|{g.scorer}"
    if _FIRST_CAREER_RE.search(text_low) and goal_key in first_career_goal_keys:
        score += 10
        direct = True

    # Secondary disambiguating bonuses
    if scorer_fold and scorer_fold in text_low:
        score += 5
    if g.nu_score_after is not None and g.opp_score_after is not None:
        sc1 = f"{g.nu_score_after}-{g.opp_score_after}"
        sc2 = f"{g.opp_score_after}-{g.nu_score_after}"
        if sc1 in post_text or sc2 in post_text:
            score += 4
        if _TIES_RE.search(text_low) and g.nu_score_after == g.opp_score_after:
            score += 3
        if _TWO_GOAL_LEAD_RE.search(text_low) and (g.nu_score_after - g.opp_score_after) == 2:
            score += 3
    per_tok = _extract_period_token(post_text)
    if per_tok and g.period and g.period.lower() == per_tok:
        score += 3
    elif g.period and re.search(rf"\b{re.escape(g.period.lower())}\b", text_low):
        score += 2
    g_str = (g.strength or "").upper()
    if _PP_SIGNAL_RE.search(text_low) and "PP" in g_str:
        score += 3
    if _SH_SIGNAL_RE.search(text_low) and "SH" in g_str:
        score += 3
    if _EN_SIGNAL_RE.search(text_low) and ("EN" in g_str or "EN" in (g.period or "").upper()):
        score += 3

    return score, direct


def match_posts_to_games_and_goals(
    posts: list[XPost],
    games_by_date: dict[dt.date, list[dict[str, str]]],
    goals_by_date: dict[str, list[GoalEvent]],
    *,
    require_video: bool = True,
    roster_meta: RosterMeta | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Match X posts to games and individual goal rows.

    Returns:
      - game_clips: {date_str: [clip_dict, ...]}
      - goal_clips: {"YYYY-MM-DD|period|time|scorer": clip_dict}
    """
    if roster_meta is None:
        roster_meta = load_roster_meta()
    first_career_goal_keys = _compute_first_career_goals(goals_by_date)

    game_clips: dict[str, list[dict[str, Any]]] = {}
    goal_clips: dict[str, dict[str, Any]] = {}

    # Pre-filter posts and pair each with its matched game + parsed datetime
    candidates_by_game: dict[str, list[tuple[dt.datetime, XPost, XAccount | None, dict[str, str]]]] = {}
    for post in posts:
        if require_video and not post.has_video:
            continue
        if _EXCLUDE_WOMEN_RE.search(post.text) or _EXCLUDE_PROMO_RE.search(post.text):
            continue

        acc = _account_for_handle(post.handle)
        is_nu = bool(acc and acc.nu_account)
        if not is_nu and not _NORTHEASTERN_MENTION_RE.search(post.text):
            continue

        post_dt = _parse_post_datetime(post.date_posted)
        if not post_dt:
            continue

        est_game_date = _game_date_from_post_dt(post_dt)
        matched_game: dict[str, str] | None = None
        for delta in (0, -1, 1):
            cand = games_by_date.get(est_game_date + dt.timedelta(days=delta), [])
            if cand:
                matched_game = cand[0]
                break
        if not matched_game:
            continue

        game_date_str = str(matched_game["date"])
        candidates_by_game.setdefault(game_date_str, []).append((post_dt, post, acc, matched_game))

    # Process each game in chronological post order so multi-goal scorers assign 1st -> 2nd cleanly
    for game_date_str, cand_list in candidates_by_game.items():
        cand_list.sort(key=lambda item: item[0])
        nu_goals = [g for g in goals_by_date.get(game_date_str, []) if g.team == "Northeastern"]
        nu_goals.sort(key=lambda g: (_period_sort_key(g.period), _time_sort_key(g.time)))
        season = str(cand_list[0][3].get("season") or (nu_goals[0].season if nu_goals else ""))
        season_goalies = roster_meta.goalie_lasts_by_season.get(season, set())
        used_goal_keys: set[str] = set()

        for _post_dt, post, acc, _matched_game in cand_list:
            is_nu = bool(acc and acc.nu_account)
            text_fold = _fold_ascii(post.text)
            text_low = text_fold.lower()
            handles_alpha = [
                re.sub(r"[^a-z]", "", m.group(1).lower())
                for m in _HANDLE_RE.finditer(text_fold)
            ]
            jerseys = [str(int(m.group(1))) for m in _JERSEY_RE.finditer(text_fold)]
            has_captain_ref = bool(_CAPTAIN_RE.search(text_low))
            is_non_goal = bool(_NON_GOAL_EVENT_RE.search(text_low))

            mentions_goalie = bool(_GOALIE_NICKNAMES_RE.search(text_low)) or any(
                len(gl) >= 4 and re.search(rf"\b{re.escape(gl)}(?:['’]?s)?\b", text_low)
                for gl in season_goalies
            )
            is_save = bool(_SAVE_SIGNAL_RE.search(text_low) or (mentions_goalie and not _GOAL_SIGNAL_RE.search(text_low)))

            # Score against all NU goals in this game
            scored_goals: list[tuple[int, bool, int, GoalEvent]] = []
            for idx, g in enumerate(nu_goals):
                sc, direct = _scorer_match_score(
                    post.text,
                    text_low,
                    handles_alpha,
                    jerseys,
                    has_captain_ref,
                    g,
                    roster_meta,
                    first_career_goal_keys,
                )
                scored_goals.append((sc, direct, idx, g))

            mentions_scorer = any(direct for _, direct, _, _ in scored_goals)
            explicit_goal = bool(_GOAL_SIGNAL_RE.search(text_low) or _SCORE_CHANGE_RE.search(text_low))
            is_hl = bool(_HIGHLIGHT_SIGNAL_RE.search(text_low))
            is_postgame_reel = bool(is_hl and not _PERIOD_PREFIX_RE.search(post.text))
            is_goal = bool(
                not is_non_goal
                and not is_postgame_reel
                and (
                    (explicit_goal and not is_save)
                    or (is_nu and post.has_video and mentions_scorer and not is_save)
                    or (is_nu and post.has_video and _PERIOD_PREFIX_RE.search(post.text) and not is_save)
                )
            )
            if not (is_goal or is_save or is_hl):
                continue

            clip_type = "goal" if is_goal else ("save" if is_save else "highlights")
            clip_entry: dict[str, Any] = {
                "post_id": post.post_id,
                "clip_url": post.post_url,
                "handle": post.handle,
                "text": post.text[:280],
                "date_posted": post.date_posted,
                "clip_type": clip_type,
                "thumbnail_url": post.thumbnail_url,
                "likes": post.likes,
                "views": post.views,
                "priority": acc.priority if acc else 50,
            }

            if is_goal and nu_goals:
                # Prefer unmatched goals with direct score >= 10; tie-break chronologically (lowest idx)
                best_goal: GoalEvent | None = None
                best_rank: tuple[int, int, int] = (-1, -1, 0)
                for sc, direct, idx, g in scored_goals:
                    if not direct or sc < 10:
                        continue
                    gk = f"{g.date}|{g.period}|{g.time}|{g.scorer}"
                    prev = goal_clips.get(gk)
                    if prev is not None and clip_entry["priority"] <= prev.get("priority", 0):
                        continue
                    unmatched_bonus = 1 if gk not in used_goal_keys else 0
                    rank = (unmatched_bonus, sc, -idx)
                    if rank > best_rank:
                        best_rank = rank
                        best_goal = g

                if best_goal is not None:
                    goal_key = f"{best_goal.date}|{best_goal.period}|{best_goal.time}|{best_goal.scorer}"
                    prev = goal_clips.get(goal_key)
                    if prev is not None and clip_entry["priority"] > prev.get("priority", 0):
                        prev.pop("matched_scorer", None)
                        prev.pop("matched_period", None)
                        prev.pop("matched_time", None)
                    clip_entry["matched_scorer"] = best_goal.scorer
                    clip_entry["matched_period"] = best_goal.period
                    clip_entry["matched_time"] = best_goal.time
                    used_goal_keys.add(goal_key)
                    goal_clips[goal_key] = clip_entry

            game_clips.setdefault(game_date_str, []).append(clip_entry)

        # Second pass: constraint-based matching for remaining unmatched goal clips
        game_list = game_clips.get(game_date_str, [])
        if nu_goals and game_list:
            for clip_entry in game_list:
                if clip_entry.get("clip_type") != "goal" or clip_entry.get("matched_scorer"):
                    continue
                txt = str(clip_entry.get("text") or "")
                txt_low = _fold_ascii(txt).lower()
                if _NON_GOAL_EVENT_RE.search(txt_low):
                    continue

                rem = [
                    g for g in nu_goals
                    if f"{g.date}|{g.period}|{g.time}|{g.scorer}" not in goal_clips
                ]
                if not rem:
                    break

                filtered = list(rem)
                constrained = False

                per_tok = _extract_period_token(txt)
                if per_tok:
                    c = [g for g in filtered if g.period.lower() == per_tok]
                    if c:
                        filtered = c
                        constrained = True

                if _PP_SIGNAL_RE.search(txt_low):
                    c = [g for g in filtered if "PP" in (g.strength or "").upper()]
                    if c:
                        filtered = c
                        constrained = True
                if _SH_SIGNAL_RE.search(txt_low):
                    c = [g for g in filtered if "SH" in (g.strength or "").upper()]
                    if c:
                        filtered = c
                        constrained = True
                if _EN_SIGNAL_RE.search(txt_low):
                    c = [g for g in filtered if "EN" in (g.strength or "").upper()]
                    if c:
                        filtered = c
                        constrained = True
                if _TIES_RE.search(txt_low):
                    c = [
                        g for g in filtered
                        if g.nu_score_after is not None
                        and g.opp_score_after is not None
                        and g.nu_score_after == g.opp_score_after
                    ]
                    if c:
                        filtered = c
                        constrained = True
                if _TWO_GOAL_LEAD_RE.search(txt_low):
                    c = [
                        g for g in filtered
                        if g.nu_score_after is not None
                        and g.opp_score_after is not None
                        and (g.nu_score_after - g.opp_score_after) == 2
                    ]
                    if c:
                        filtered = c
                        constrained = True

                score_matches = re.findall(r"\b(\d+)-(\d+)\b", txt)
                if score_matches:
                    score_pairs = {(int(a), int(b)) for a, b in score_matches}
                    c = [
                        g for g in filtered
                        if g.nu_score_after is not None
                        and g.opp_score_after is not None
                        and (
                            (g.nu_score_after, g.opp_score_after) in score_pairs
                            or (g.opp_score_after, g.nu_score_after) in score_pairs
                        )
                    ]
                    if c:
                        filtered = c
                        constrained = True

                if _OPENS_SCORING_RE.search(txt_low):
                    c = [g for g in filtered if g.nu_score_after == 1]
                    if c:
                        filtered = c
                        constrained = True

                # Match if constraints narrow to 1 goal, OR if explicit goal clip & only 1 unmatched goal left in game
                if len(filtered) == 1 and (constrained or bool(_GOAL_SIGNAL_RE.search(txt_low))):
                    g = filtered[0]
                    goal_key = f"{g.date}|{g.period}|{g.time}|{g.scorer}"
                    clip_entry["matched_scorer"] = g.scorer
                    clip_entry["matched_period"] = g.period
                    clip_entry["matched_time"] = g.time
                    goal_clips[goal_key] = clip_entry

    # Sort each game's clips by priority then likes
    for d_str, lst in game_clips.items():
        lst.sort(key=lambda c: (c.get("priority", 0), c.get("likes", 0)), reverse=True)

    return game_clips, goal_clips


def _brightdata_request(
    method: str,
    url: str,
    api_key: str,
    payload: Any | None = None,
    timeout: int = 90,
) -> Any:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": USER_AGENT,
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else None


def poll_and_download_snapshot(snapshot_id: str, api_key: str, timeout_sec: int = 300) -> list[dict[str, Any]]:
    deadline = time.time() + timeout_sec
    progress_url = f"{BRIGHTDATA_API_BASE}/progress/{urllib.parse.quote(snapshot_id)}"
    while time.time() < deadline:
        prog = _brightdata_request("GET", progress_url, api_key, timeout=30)
        status = (prog or {}).get("status", "")
        if status == "ready":
            dl_url = f"{BRIGHTDATA_API_BASE}/snapshot/{urllib.parse.quote(snapshot_id)}?format=json"
            data = _brightdata_request("GET", dl_url, api_key, timeout=120)
            return data if isinstance(data, list) else []
        if status in ("failed", "canceled"):
            raise RuntimeError(f"Bright Data snapshot {snapshot_id} ended with status={status}: {prog}")
        time.sleep(5)
    raise TimeoutError(f"Timed out waiting for Bright Data snapshot {snapshot_id}")


def fetch_brightdata_profiles(api_key: str, accounts: tuple[XAccount, ...]) -> list[dict[str, Any]]:
    """Fetch recent posts for curated accounts via Profiles - Collect by URL (1 record/profile)."""
    url = f"{BRIGHTDATA_API_BASE}/trigger?dataset_id={DATASET_X_PROFILES}&format=json&include_errors=true"
    payload = [{"url": acc.profile_url} for acc in accounts]
    res = _brightdata_request("POST", url, api_key, payload=payload)
    if isinstance(res, list):
        return res
    snapshot_id = (res or {}).get("snapshot_id")
    if not snapshot_id:
        raise RuntimeError(f"Unexpected Bright Data trigger response: {res}")
    print(f"Triggered Bright Data Profiles snapshot {snapshot_id}; polling...")
    return poll_and_download_snapshot(snapshot_id, api_key)


def fetch_brightdata_discover(
    api_key: str,
    games_by_date: dict[dt.date, list[dict[str, str]]],
    *,
    season: str | None,
    since_days: int | None,
    max_windows: int,
) -> list[dict[str, Any]]:
    """Trigger Posts discovery by profile URL + [game_date, game_date+1] windows."""
    windows: list[dict[str, str]] = []
    today = dt.date.today()
    cutoff = (today - dt.timedelta(days=since_days)) if since_days else None

    for g_date in sorted(games_by_date.keys(), reverse=True):
        if cutoff and g_date < cutoff:
            continue
        rows = games_by_date[g_date]
        if season and not any(r.get("season") == season for r in rows):
            continue
        start_iso = f"{g_date.isoformat()}T00:00:00.000Z"
        end_iso = f"{(g_date + dt.timedelta(days=1)).isoformat()}T23:59:59.000Z"
        windows.append(
            {
                "url": CURATED_X_ACCOUNTS[0].profile_url,
                "start_date": start_iso,
                "end_date": end_iso,
            }
        )
        if len(windows) >= max_windows:
            break

    if not windows:
        return []

    url = (
        f"{BRIGHTDATA_API_BASE}/trigger?dataset_id={DATASET_X_POSTS}"
        "&type=discover_new&discover_by=profile_url&format=json&include_errors=true"
    )
    res = _brightdata_request("POST", url, api_key, payload=windows)
    snapshot_id = (res or {}).get("snapshot_id")
    if not snapshot_id:
        return res if isinstance(res, list) else []
    print(f"Triggered Bright Data Posts discovery snapshot {snapshot_id} ({len(windows)} game windows); polling...")
    return poll_and_download_snapshot(snapshot_id, api_key, timeout_sec=600)


TWITTERAPI_IO_BASE = "https://api.twitterapi.io/twitter/tweet/advanced_search"


def _twitterapi_get(url: str, api_key: str, timeout: int = 30) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"X-API-Key": api_key, "User-Agent": USER_AGENT},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _build_time_slices(
    games_by_date: dict[dt.date, list[dict[str, str]]],
    *,
    season: str | None,
    since_days: int | None,
) -> list[tuple[dt.date, dt.date]]:
    """Group target game dates into compact monthly [start, end] slices to minimize API calls."""
    today = dt.date.today()
    cutoff = (today - dt.timedelta(days=since_days)) if since_days else None
    season_raw = (season or "").strip()
    is_all = season_raw.lower() == "all"
    season_set = (
        {s.strip() for s in season_raw.split(",") if s.strip()}
        if (season_raw and not is_all)
        else set()
    )
    target_dates: list[dt.date] = []
    for g_date in sorted(games_by_date.keys()):
        if cutoff and g_date < cutoff:
            continue
        if is_all and g_date < dt.date(2016, 10, 1):
            continue
        rows = games_by_date[g_date]
        if season_set and not any(r.get("season") in season_set for r in rows):
            continue
        target_dates.append(g_date)

    if not target_dates:
        return []

    if since_days is not None:
        return [(max(min(target_dates) - dt.timedelta(days=1), cutoff or min(target_dates)), today + dt.timedelta(days=1))]

    # Group into calendar months covering only months that actually have NU games
    by_ym: dict[tuple[int, int], list[dt.date]] = {}
    for d in target_dates:
        by_ym.setdefault((d.year, d.month), []).append(d)

    slices: list[tuple[dt.date, dt.date]] = []
    for (_, _), ds in sorted(by_ym.items(), reverse=True):
        slices.append((min(ds) - dt.timedelta(days=1), max(ds) + dt.timedelta(days=2)))
    return slices


def fetch_twitterapi_io(
    api_key: str,
    games_by_date: dict[dt.date, list[dict[str, str]]],
    *,
    season: str | None,
    since_days: int | None,
    max_pages_per_slice: int = 10,
) -> list[dict[str, Any]]:
    """Fetch X video tweets via TwitterAPI.io `/twitter/tweet/advanced_search`."""
    slices = _build_time_slices(games_by_date, season=season, since_days=since_days)
    if not slices:
        return []

    all_tweets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    total_pages = 0

    for start_d, end_d in slices:
        since_ts = int(dt.datetime(start_d.year, start_d.month, start_d.day, tzinfo=dt.timezone.utc).timestamp())
        until_ts = int(dt.datetime(end_d.year, end_d.month, end_d.day, 23, 59, 59, tzinfo=dt.timezone.utc).timestamp())
        query = (
            f"(from:GoNUmhockey OR (from:hockey_east Northeastern)) "
            f"filter:media since_time:{since_ts} until_time:{until_ts}"
        )

        cursor = ""
        slice_max_pages = max(max_pages_per_slice, 15)
        for _ in range(slice_max_pages):
            params: dict[str, str] = {"query": query, "queryType": "Latest"}
            if cursor:
                params["cursor"] = cursor
            url = f"{TWITTERAPI_IO_BASE}?{urllib.parse.urlencode(params)}"

            # Retry once on transient 429/503
            data: dict[str, Any] = {}
            for attempt in range(2):
                try:
                    data = _twitterapi_get(url, api_key)
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code in (429, 503) and attempt == 0:
                        time.sleep(3)
                        continue
                    raise

            total_pages += 1
            page_tweets = data.get("tweets") or []
            if isinstance(page_tweets, list):
                for tw in page_tweets:
                    if isinstance(tw, dict):
                        tid = str(tw.get("id") or "")
                        if tid and tid not in seen_ids:
                            seen_ids.add(tid)
                            all_tweets.append(tw)

            if not data.get("has_next_page") or not data.get("next_cursor"):
                break
            cursor = str(data["next_cursor"])

    print(
        f"TwitterAPI.io queried {len(slices)} time slice(s), {total_pages} page(s) "
        f"-> {len(all_tweets)} unique video tweets"
    )
    return all_tweets


def load_snapshot_file(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        return data if isinstance(data, list) else []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _is_valid_clip_text(text: str, *, has_matched_scorer: bool = False) -> bool:
    if not text or _EXCLUDE_PROMO_RE.search(text) or _EXCLUDE_WOMEN_RE.search(text):
        return False
    if has_matched_scorer:
        return True
    return bool(
        _GOAL_SIGNAL_RE.search(text)
        or _SAVE_SIGNAL_RE.search(text)
        or _HIGHLIGHT_SIGNAL_RE.search(text)
        or _PERIOD_PREFIX_RE.search(text)
        or _SCORE_CHANGE_RE.search(text)
    )


def merge_moment_clips(
    existing: dict[str, Any] | None,
    new_game_clips: dict[str, list[dict[str, Any]]],
    new_goal_clips: dict[str, dict[str, Any]],
    *,
    mode: str,
) -> dict[str, Any]:
    merged_games: dict[str, list[dict[str, Any]]] = {}
    pruned_post_ids: set[str] = set()
    if existing and isinstance(existing.get("games"), dict):
        for d_str, lst in existing["games"].items():
            if not isinstance(lst, list):
                continue
            kept: list[dict[str, Any]] = []
            for c in lst:
                thumb = str(c.get("thumbnail_url") or "") if isinstance(c, dict) else ""
                if (
                    isinstance(c, dict)
                    and "tweet_video_thumb" not in thumb
                    and _is_valid_clip_text(
                        str(c.get("text") or ""),
                        has_matched_scorer=bool(c.get("matched_scorer")),
                    )
                ):
                    kept.append(c)
                elif isinstance(c, dict) and c.get("post_id"):
                    pruned_post_ids.add(str(c["post_id"]))
            if kept:
                merged_games[d_str] = kept

    touched_post_ids: set[str] = set()
    for d_str, lst in new_game_clips.items():
        by_id = {c["post_id"]: c for c in merged_games.get(d_str, []) if c.get("post_id")}
        for c in lst:
            pid = str(c.get("post_id") or "")
            if pid:
                touched_post_ids.add(pid)
                by_id[pid] = c
        merged_list = list(by_id.values())
        merged_list.sort(key=lambda c: (c.get("priority", 0), c.get("likes", 0)), reverse=True)
        merged_games[d_str] = merged_list

    new_goal_post_ids = {
        str(v.get("post_id") or "")
        for v in new_goal_clips.values()
        if isinstance(v, dict) and v.get("post_id")
    }

    merged_goals: dict[str, dict[str, Any]] = {}
    seen_goal_post_ids: set[str] = set()
    # Add freshly matched goals first so they win any post_id deduplication
    for k, v in new_goal_clips.items():
        if not isinstance(v, dict) or not v.get("clip_url"):
            continue
        pid = str(v.get("post_id") or "")
        if pid and pid in seen_goal_post_ids:
            continue
        if pid:
            seen_goal_post_ids.add(pid)
        merged_goals[k] = dict(v)

    if existing and isinstance(existing.get("goals"), dict):
        for k, v in existing["goals"].items():
            if k in merged_goals or not isinstance(v, dict) or not v.get("clip_url"):
                continue
            pid = str(v.get("post_id") or "")
            txt = str(v.get("text") or "")
            thumb = str(v.get("thumbnail_url") or "")
            if (
                (pid and (pid in pruned_post_ids or pid in touched_post_ids or pid in new_goal_post_ids or pid in seen_goal_post_ids))
                or "tweet_video_thumb" in thumb
                or _EXCLUDE_PROMO_RE.search(txt)
                or _EXCLUDE_WOMEN_RE.search(txt)
                or _NON_GOAL_EVENT_RE.search(txt)
            ):
                continue
            if pid:
                seen_goal_post_ids.add(pid)
            merged_goals[k] = dict(v)

    sorted_games = dict(sorted(merged_games.items(), key=lambda kv: kv[0], reverse=True))
    sorted_goals = dict(sorted(merged_goals.items(), key=lambda kv: kv[0], reverse=True))

    unchanged = (
        isinstance(existing, dict)
        and existing.get("games") == sorted_games
        and existing.get("goals") == sorted_goals
        and bool(existing.get("generated_at"))
    )
    gen_at = (
        existing["generated_at"]
        if unchanged
        else dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    return {
        "schema_version": 1,
        "generated_at": gen_at,
        "last_run_mode": existing.get("last_run_mode", mode) if unchanged else mode,
        "stats": {
            "games_with_x_clips": len(sorted_games),
            "total_x_game_clips": sum(len(v) for v in sorted_games.values()),
            "matched_goal_clips": len(sorted_goals),
        },
        "games": sorted_games,
        "goals": sorted_goals,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Index X/Twitter highlight & goal clips.")
    parser.add_argument("--mode", choices=("twitterapi", "profile", "discover", "file"), default="twitterapi")
    parser.add_argument("--games-csv", type=Path, default=DEFAULT_GAMES_CSV)
    parser.add_argument("--goals-csv", type=Path, default=DEFAULT_GOALS_CSV)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_JSON)
    parser.add_argument("--input-file", type=Path, default=None, help="Snapshot JSON/NDJSON file for --mode file")
    parser.add_argument("--season", type=str, default=None, help="Filter to season e.g. 2025-26")
    parser.add_argument("--since-days", type=int, default=None, help="Only recent N days")
    parser.add_argument("--max-windows", type=int, default=45, help="(discover mode) Max game windows per run")
    parser.add_argument("--include-text-posts", action="store_true", help="Do not require video attachment")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    games_by_date = load_games(args.games_csv)
    goals_by_date = load_goals(args.goals_csv)

    raw_records: list[dict[str, Any]]
    if args.mode == "file":
        if not args.input_file or not args.input_file.is_file():
            print("ERROR: --mode file requires a valid --input-file path.", file=sys.stderr)
            return 2
        raw_records = load_snapshot_file(args.input_file)
    elif args.mode == "twitterapi":
        api_key = (os.environ.get("TWITTERAPI_IO_API_KEY") or "").strip()
        if not api_key:
            print("ERROR: TWITTERAPI_IO_API_KEY is not set in the environment.", file=sys.stderr)
            return 2
        try:
            raw_records = fetch_twitterapi_io(
                api_key,
                games_by_date,
                season=args.season,
                since_days=args.since_days,
            )
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")[:500]
            print(f"TwitterAPI.io HTTP {exc.code}: {err_body}", file=sys.stderr)
            return 1
    else:
        api_key = (os.environ.get("BRIGHTDATA_API_KEY") or "").strip()
        if not api_key:
            print("ERROR: BRIGHTDATA_API_KEY is not set in the environment.", file=sys.stderr)
            return 2
        try:
            if args.mode == "profile":
                raw_records = fetch_brightdata_profiles(api_key, CURATED_X_ACCOUNTS)
            else:
                raw_records = fetch_brightdata_discover(
                    api_key,
                    games_by_date,
                    season=args.season,
                    since_days=args.since_days,
                    max_windows=args.max_windows,
                )
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")[:500]
            print(f"Bright Data HTTP {exc.code}: {err_body}", file=sys.stderr)
            return 1

    posts = normalize_brightdata_records(raw_records)
    # Note: Bright Data profile-level `posts` array omits media metadata, so allow those in profile mode
    require_video = not args.include_text_posts and args.mode != "profile"
    game_clips, goal_clips = match_posts_to_games_and_goals(
        posts, games_by_date, goals_by_date, require_video=require_video
    )

    existing: dict[str, Any] | None = None
    if args.output.is_file():
        try:
            existing = json.loads(args.output.read_text(encoding="utf-8"))
        except Exception:
            existing = None

    manifest = merge_moment_clips(existing, game_clips, goal_clips, mode=args.mode)
    print(
        f"Normalized {len(posts)} X posts -> {len(game_clips)} games, "
        f"{len(goal_clips)} goal-level matches "
        f"(total manifest: {manifest['stats']['games_with_x_clips']} games, "
        f"{manifest['stats']['matched_goal_clips']} goals)"
    )

    if args.dry_run:
        print("[dry-run] Skipping write to", args.output)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print("Wrote", args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
