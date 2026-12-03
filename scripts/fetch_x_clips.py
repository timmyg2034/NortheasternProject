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
_OPPONENT_GOAL_AGAINST_NU_RE = re.compile(
    r"\b(?:nets|scores|scored|tallies|buries|pots|finds\s+the\s+back\s+of\s+the\s+net|"
    r"onto\s+the\s+board|takes?\s+the\s+lead)[\s\S]{0,80}\b(?:against|over|past)\s+northeastern\b",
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
    r"post[\s-]?game|caught\s+up\s+with|chatted\s+with|coach\s+(?:madigan|keefe|cronin)|"
    r"voted\s+for|vote\s+for\s+(?:him|her|them)|voting\s+closes|why\s+you\s+should\s+vote|"
    r"spelling\s+bee|mic['’]?d\s+up|appeared\s+in\s+over\s+\d+\s+games|rounds\s+us\s+off|"
    r"ways\s+to\s+wake\s+up|spot\s+on\s+sportscenter|lands\s+the\s+no\.?\s*\d+|"
    r"accounted\s+for\s+both|settling\s+for\s+the\s+\d+-\d+\s+tie|caps\s+off\s+a\s+great|"
    r"finishing\s+with\s+(?:a\s+goal|\d+\s+goals?)\s+and\s+(?:an?\s+assist|\d+|two|three|four)\s+assists?|"
    r"back-to-back\s+third\s+period\s+goals\s+to\s+earn|"
    r"extends\s+the\s+credit\s+to\s+the\s+help|gets\s+(?:his\s+)?first\s+career\s+start|"
    r"climb\s+two\s+spots\s+in\s+the\s+standings|(?:tied\s+for\s+)?(?:the\s+)?most\s+in\s+the\s+nation|leads\s+the\s+nation)\b"
    r"|led\s+the\s+way[\s\S]{0,90}\bdespite\b",
    re.IGNORECASE,
)
_OPPONENT_SAVE_RE = re.compile(
    r"\b(?:gobbles\s+up|able\s+to\s+cover)\b"
    r"|\.{2,}\s*saved\b"
    r"|\b(?:oettinger|tirone|lekkas|huska|hawkey|swayman|hernberg|drackett|(?<!brick\s)wall)\b"
    r"(?![\s\S]{0,40}\b(?:beats?|past|over|under|through|chase[ds]?)\b)"
    r"[\s\S]{0,70}\b(?:save[ds]?|stop(?:s|ped)?|cover[s]?|pounces|robs?|robbing|best\s+of\s+the\s+night|is\s+there|'s\s+there|pads)\b"
    r"|\b\d+\s+saves\s+for\s+(?:danny\s+)?(?:tirone|oettinger|lekkas|huska|hawkey|swayman)\b"
    r"|\b(?:danny\s+tirone|adam\s+huska|hayden\s+hawkey|jeremy\s+swayman|jake\s+oettinger|stefanos\s+lekkas)\s+(?:came\s+to\s+play|is\s+up\s+to|'s\s+up\s+to)\b",
    re.IGNORECASE,
)
_NON_GOAL_EVENT_RE = re.compile(
    r"\b(?:penalty\s+kill|kill(?:s|ing)?\s+the\s+penalty|shootout|"
    r"heads?\s+to\s+the\s+(?:penalty\s+)?box|\bno\s+goal\b|but\s+\w+(?:'s|\s+is)\s+there|"
    r"defensive\s+play|break(?:s|ing)?\s+up\b|blocking\s+shots|shot\s+block\s+on\s+the\s+pk|"
    r"(?:back|return(?:s|ed)?)\s+to\s+full\s+strength|\bon\s+the\s+pk\b|maintain\s+the\s+\d+-\d+\s+lead|"
    r"power\s+play'?s?\s+over|still\s+up\s+\d+-\d+|still\s+(?:scoreless|tied|down)\b|"
    r"scoreless\s+(?:first|second|third|opening|midway|with|through|after|heading|\w+\s+minutes\s+into)|"
    r"0-0\s+with\s+\w+\s+minutes|"
    r"didn'?t\s+miss\s+by\s+much|jus+t\s+misses\b|loses\s+his\s+footing|"
    r"(?:nearly|almost)\s+(?:puts|buries|finds|scores|gets|nets|tallies)|"
    r"inches\s+away\s+from|trying\s+to\s+(?:bury|score|pot|net|keep)|tries\s+to\s+keep\s+his\s+hot\s+streak|"
    r"(?:in\s+search\s+of|looking\s+for)\s+(?:the|that)\s+(?:tying|equalizing|2nd|second|first|go-ahead)\s+goal|"
    r"catches\s+the\s+pipe|rings\s+off\s+the\s+iron|penalty\s+shot\s+coming\s+up|"
    r"(?:grade-a|good|bang-bang)\s+chance\b|chance\s+on\s+[a-z]+|bid\s+on\s+the\s+rebound|"
    r"best\s+look\s+on\s+the\s+pp|the\s+looks\s+on\s+that\s+pp|dodge\s+a\s+bullet|"
    r"officials\s+(?:originally\s+called|taking\s+a\s+second\s+look|will\s+take\s+another\s+look)|"
    r"call\s+on\s+the\s+ice\s+is\s+overturned|"
    r"get\s+a\s+stick\s+in\s+the\s+shooting\s+lane|great\s+defense\s+to\s+help\s+us\s+get\s+the\s+clear)\b"
    r"|starting\s+to\s+open\s+up\s+a\s+bit[\s\S]{0,80}one-timer",
    re.IGNORECASE,
)
_GOAL_SIGNAL_RE = re.compile(
    r"\b(?:goal|scores?|scored|ppg|shg|gwg|gtg|ot\s+winner|\bwinner\b|power[\s-]?play|\bpp\b|short[\s-]?handed|"
    r"empty\s+net(?:ter)?|hat\s+trick|ties\s+(?:it|the\s+game|things|us)|takes\s+the\s+lead|take\s+back\s+the\s+game|"
    r"on\s+the\s+board|buries|buried\s+home|pots|nets|tally|tallies|"
    r"first\s+(?:career|collegiate|as\s+(?:a\s+)?husky|of\s+the\s+(?:year|season)|last\s+goal)|"
    r"one[\s-]?timer|snipe|backhand(?:ed|er)?|bar\s+down|top\s+shelf|extra\s+point|celly|ripper|tacks\s+on|"
    r"gets\s+us\s+started|punches\s+this\s+one\s+home|fin-?ishes|two-goal\s+lead|one-goal\s+game|"
    r"rips\s+(?:this\s+one|it)\s+home|ripped\s+it\s+home|puts\s+home|forces\s+overtime|sends\s+us\s+to\s+overtime|"
    r"sctop10|sportscentertop10|tipped\s+(?:in|inside|home)|tip-in|"
    r"beat(?:s|ing)?\s+[a-z]+\s+(?:five-hole|glove\s+side|blocker\s+side|short\s+side|far\s+side|top\s+shelf)|"
    r"\d+(?:st|nd|rd|th)\s+(?:goal\s+)?of\s+the\s+(?:year|season))\b",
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
    "aidan mcdonough": ("dunzo",),
    "ryan mcguire": ("magoo", "mister magoo"),
    "matt filipe": ("matty",),
    "grant jozefek": ("jozy",),
    "patrick schule": ("paddy",),
    "john picking": ("picks",),
    "lincoln griffin": ("griff", "grififn"),
    "austin plevy": ("plevs",),
    "tommy miller": ("millsy",),
    "tyler madden": ("mads",),
    "brandon hawkins": ("hawk",),
    "steven agriogianis": ("agro",),
}
_GOALIE_NICKNAMES_RE = re.compile(
    r"\b(?:lz|whitey|murph|semp|dev|ruck|preems|clutch\s+craig)\b",
    re.IGNORECASE,
)
_SAVE_SIGNAL_RE = re.compile(
    r"\b(?:saves?|robbery|robbed|pad\s+save|glove\s+save|stick\s+save|shutout|denies|denying|denied\s+by|stones|"
    r"brick\s+wall|no\s+stick|netminder|'tender|post-to-post|no\s+rebound|"
    r"(?:big|huge|great|nice|massive|incredible|breakaway|pad|glove|key|clutch|another|best)\s+stop|"
    r"stopped\s+it|stops\s+the)\b"
    r"|❌\s+on\s+that\s+penalty\s+shot",
    re.IGNORECASE,
)
_HIGHLIGHT_SIGNAL_RE = re.compile(
    r"(?:\bhighlights\b(?!\s+coming\s+your\s+way\.\s+here'?s\s+[a-z]+(?:['’]s|s['’]))|"
    r"\b(?:recap|condensed|re-?watch)\b|"
    r"\b(?:two|three|four|five)-point\s+game\b|"
    r"\b(?:two|three|four|\d+)\s+goals?\s+and\s+(?:\d+|an?|two|three|four)\s+assists?\b)",
    re.IGNORECASE,
)
_FIRST_CAREER_RE = re.compile(
    r"\bfirst\s+(?:career|collegiate)\s+goal\b|\bfirst\s+as\s+(?:a\s+)?husky\b|"
    r"\bgoal\s+#?1\s+(?:in\s+the\s+books|of\s+his\s+career)\b",
    re.IGNORECASE,
)
_OPENS_SCORING_RE = re.compile(
    r"\b(?:on\s+the\s+board|opens\s+the\s+scoring|opening\s+goal|gets\s+us\s+started|first\s+last\s+goal)\b",
    re.IGNORECASE,
)
_GWG_SIGNAL_RE = re.compile(
    r"\b(?:game[\s-]winning\s+goal|gwg|ot\s+winner|overtime\s+winner|overtime\s+hero|calls\s+game|see\s+the\s+winner)\b",
    re.IGNORECASE,
)
_PP_SIGNAL_RE = re.compile(r"\b(?:power[\s-]?play|ppg|pp)\b", re.IGNORECASE)
_SH_SIGNAL_RE = re.compile(r"\b(?:short[\s-]?handed|shg|shorthanded|shorty)\b", re.IGNORECASE)
_EN_SIGNAL_RE = re.compile(r"\b(?:empty\s+net(?:ter)?|eng)\b", re.IGNORECASE)
_TIES_RE = re.compile(
    r"\b(?:ties\s+(?:it|this\s+one|things|the\s+game|us)|tied\s+(?:it|game|up)|tie\s+game|for\s+the\s+tie|even\s+it|levels\s+(?:it|the\s+game)|knot\s+it\s+up|lock\s+things\s+up)\b",
    re.IGNORECASE,
)
_TWO_GOAL_LEAD_RE = re.compile(r"\btwo[\s-]goal\s+(?:lead|edge)\b", re.IGNORECASE)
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
        # Exhibition games don't count toward career totals ("first as a Husky" = first official goal)
        nu_gls = [
            g for g in goals_by_date[d_str]
            if g.team == "Northeastern" and not re.search(r"\(exh\.?\)|exhibition", g.opponent or "", re.IGNORECASE)
        ]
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
        r"\b(?:(?:in|into|through|of)\s+the\s+(1st|2nd|3rd|first|second|third|opening\s+frame|middle\s+frame|final\s+frame)|"
        r"(1st|2nd|3rd|first|second|third)\s+(?:period|frame))\b"
        r"(?!\s+(?:game|games|season|year|weekend|half|line|round|time|career|of\s+the\s+(?:season|year|weekend)))",
        text or "",
        re.IGNORECASE,
    )
    if m2:
        w = (m2.group(1) or m2.group(2) or "").lower()
        return {
            "first": "1st",
            "opening frame": "1st",
            "second": "2nd",
            "middle frame": "2nd",
            "third": "3rd",
            "final frame": "3rd",
        }.get(w, w)
    if re.search(r"\b(?:in\s+)?(?:overtime|ot\s+winner|overtime\s+hero)\b", text or "", re.IGNORECASE):
        return "ot"
    return None


def _extract_goal_ordinal(post_text: str, text_low: str) -> int | None:
    """Extract explicit within-game goal ordinal (1, 2, or 3) if stated in tweet text."""
    if re.search(r"\bhatty\s+watch\b", text_low):
        return 2
    if (
        re.search(r"\bhat\s*trick\b|\bthird\s+(?:goal\s+)?of\s+the\s+(?:night|game|evening|period)\b", text_low)
        or "🎩" in post_text
    ):
        return 3
    if (
        re.search(
            r"\b(?:second|2nd)\s+of\s+the\s+(?:night|game|evening|period)\b|"
            r"\b(?:second|2nd)\s+goal\b(?!\s+of\s+the\s+(?:season|year|weekend))|"
            r"\bgoal\s+no\.?\s*2\b|\bx2\b|\btwo\s+goals\s+tonight\b",
            text_low,
        )
        or re.search(r"✌️\s*goals\b", post_text, re.IGNORECASE)
    ):
        return 2
    if re.search(
        r"\bfirst\s+goal\s+(?:from|for|of\s+the\s+(?:night|game|evening))\b",
        text_low,
    ):
        return 1
    return None


def _goal_elapsed_seconds(g: GoalEvent) -> float:
    p = _period_sort_key(g.period)
    mins, secs = _time_sort_key(g.time)
    if mins == 99:
        mins, secs = 10, 0.0
    return (p - 1) * 1200.0 + mins * 60.0 + secs


def _filter_goals_by_text_constraints(
    candidates: list[GoalEvent],
    txt: str,
    txt_low: str,
    first_career_goal_keys: set[str] | None = None,
) -> tuple[list[GoalEvent], bool, bool]:
    """Apply explicit period/strength/score/first-career constraints.

    Returns (filtered_goals, was_constrained, violated_hard_constraint).
    """
    filtered = list(candidates)
    constrained = False

    if first_career_goal_keys is not None and _FIRST_CAREER_RE.search(txt_low):
        c = [g for g in filtered if f"{g.date}|{g.period}|{g.time}|{g.scorer}" in first_career_goal_keys]
        if not c:
            return [], True, True
        filtered = c
        constrained = True

    per_tok = _extract_period_token(txt)
    if per_tok:
        c = [
            g for g in filtered
            if (("ot" if g.period.lower() in ("ot", "1ot", "2ot") else g.period.lower()) == per_tok)
        ]
        if not c:
            return [], True, True
        filtered = c
        constrained = True

    if _PP_SIGNAL_RE.search(txt_low):
        c = [g for g in filtered if "PP" in (g.strength or "").upper()]
        if not c:
            return [], True, True
        filtered = c
        constrained = True

    if _SH_SIGNAL_RE.search(txt_low):
        c = [g for g in filtered if "SH" in (g.strength or "").upper()]
        if not c:
            return [], True, True
        filtered = c
        constrained = True

    if _EN_SIGNAL_RE.search(txt_low):
        c = [g for g in filtered if "EN" in (g.strength or "").upper()]
        if not c:
            return [], True, True
        filtered = c
        constrained = True

    if _GWG_SIGNAL_RE.search(txt_low):
        c = [g for g in filtered if g.is_gwg or _period_sort_key(g.period) >= 4]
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
        if not c:
            return [], True, True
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

    score_matches = [
        (int(a), int(b))
        for a, b in re.findall(r"(?<![\d\-])(\d+)-(\d+)(?![\d\-])", txt)
        if int(a) + int(b) <= 16 and f"{a}-on-{b}" not in txt_low
    ]
    if score_matches and not _TIES_RE.search(txt_low):
        score_pairs = set(score_matches)
        has_scores = any(g.nu_score_after is not None and g.opp_score_after is not None for g in filtered)
        if has_scores:
            c = [
                g for g in filtered
                if g.nu_score_after is not None
                and g.opp_score_after is not None
                and (
                    (g.nu_score_after, g.opp_score_after) in score_pairs
                    or (g.opp_score_after, g.nu_score_after) in score_pairs
                )
            ]
            if not c:
                return [], True, True
            filtered = c
            constrained = True

    if _OPENS_SCORING_RE.search(txt_low):
        c = [g for g in filtered if g.nu_score_after == 1]
        if not c:
            return [], True, True
        filtered = c
        constrained = True

    return filtered, constrained, False


def _scorer_match_score(
    post_text: str,
    text_low: str,
    handles_alpha: list[str],
    jerseys: list[str],
    has_captain_ref: bool,
    g: GoalEvent,
    roster_meta: RosterMeta,
    first_career_goal_keys: set[str],
    *,
    explicit_goal: bool = False,
    unique_first_names: set[str] | None = None,
    player_goal_num: int = 1,
    player_goal_total: int = 1,
) -> tuple[int, bool]:
    """Return (score, has_direct_identity_or_milestone_match) for a candidate goal."""
    scorer_fold = _fold_ascii(g.scorer).strip().lower()
    last = _fold_ascii(_scorer_last_name(g.scorer)).lower()
    first = _scorer_first_name(g.scorer).lower()
    direct = False
    score = 0
    matched_tokens: list[str] = []

    text_norm = text_low.replace("&gt;", ">").replace("&amp;", "&")
    text_squeezed = re.sub(r"([a-z])\1{2,}", r"\1", text_norm)

    # 1. Last name (exact, plural/possessive, stretched, or automatic hockey -y suffix like Jones -> Jonesy)
    if last and len(last) >= 3:
        if re.search(rf"\b{re.escape(last)}(?:['’]?s)?\b", text_norm) or re.search(
            rf"\b{re.escape(last)}(?:['’]?s)?\b", text_squeezed
        ):
            score += 10
            direct = True
            matched_tokens.append(last)
        elif len(last) >= 4 and not last.endswith("y") and re.search(rf"\b{re.escape(last)}y\b", text_norm):
            score += 10
            direct = True
            matched_tokens.append(f"{last}y")

    # 2. Curated player nicknames (Chewy, Marty, Ritz, Fish, Jo, Telly, Wolfe, Choups, Dunzo, Magoo, etc.)
    for nick in _PLAYER_NICKNAMES.get(scorer_fold, ()):
        if re.search(rf"\b{re.escape(nick)}(?:['’]?s)?\b", text_norm) or re.search(
            rf"\b{re.escape(nick)}(?:['’]?s)?\b", text_squeezed
        ):
            if not direct:
                score += 10
                direct = True
            matched_tokens.append(nick)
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

    # 4b. Unique first-name reference when explicit goal signal exists (e.g. "Nolan buries it", "TJ with No. 3")
    if not direct and explicit_goal and first and unique_first_names and first in unique_first_names:
        if len(first) >= 4 and re.search(rf"\b{re.escape(first)}(?:['’]?s)?\b", text_norm):
            score += 10
            direct = True
            matched_tokens.append(first)
        elif first == "tj" and re.search(r"\bTJ\b", post_text):
            score += 10
            direct = True
            matched_tokens.append("tj")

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
    if _FIRST_CAREER_RE.search(text_norm) and goal_key in first_career_goal_keys:
        score += 10
        direct = True

    # 8. Scorer vs. Assister role disambiguation when player name/nickname was matched
    if direct and matched_tokens:
        has_scorer_cue = False
        has_assister_cue = False

        # Check 🚨 BANNER 🚨
        for banner in re.findall(r"🚨([^🚨\n]{2,50})🚨", post_text):
            b_low = _fold_ascii(banner).lower()
            if any(re.search(rf"\b{re.escape(tok)}\b", b_low) for tok in matched_tokens):
                score += 8
                has_scorer_cue = True
                break

        # Check arrow chains: "A > B > C" or "A ➡️ B ➡️ C"
        if ">" in text_norm or "➡" in post_text:
            arrow_txt = re.sub(r"➡️?", ">", post_text)
            for line in arrow_txt.splitlines():
                if ">" not in line:
                    continue
                seg_list = [_fold_ascii(s).lower() for s in line.split(">") if s.strip()]
                if len(seg_list) >= 2:
                    last_seg = seg_list[-1]
                    earlier_segs = " ".join(seg_list[:-1])
                    if any(re.search(rf"\b{re.escape(tok)}\b", last_seg) for tok in matched_tokens):
                        score += 8
                        has_scorer_cue = True
                    elif any(re.search(rf"\b{re.escape(tok)}\b", earlier_segs) for tok in matched_tokens):
                        score -= 6
                        has_assister_cue = True

        # Check period-separated passing sequence ending in ". Goal" ("Sikura. Gaudette. Stevens. Aston-Reese. Goal.")
        m_seq = re.search(r"([a-z][a-z'\-\s]+(?:\.\s+[a-z][a-z'\-\s]+){2,})\.\s+goal\b", text_norm)
        if m_seq:
            parts = [p.strip() for p in m_seq.group(1).split(".") if p.strip()]
            if len(parts) >= 2:
                if any(re.search(rf"\b{re.escape(tok)}\b", parts[-1]) for tok in matched_tokens):
                    score += 8
                    has_scorer_cue = True
                elif any(re.search(rf"\b{re.escape(tok)}\b", " ".join(parts[:-1])) for tok in matched_tokens):
                    score -= 6
                    has_assister_cue = True

        # "from A and B" closing a clause (e.g. "goal from Harris and Kesselring  1-0") lists assisters
        clause_end = r"\s*(?=$|[\n.!?#\d]|\s+with\b)"
        list_tail = rf"\s*(?:and|&)\s+[a-z'\-]+(?:\s+[a-z'\-]+)?{clause_end}"
        for tok in matched_tokens:
            et = re.escape(tok)
            if re.search(
                rf"\b{et}\s+(?:scores?|buries|pots|nets|tallies|strikes|fin-?ishes|puts|rips|ripped|fires|"
                rf"redirects|tips|cleans\s+up|cashes\s+in|makes\s+no\s+mistake|does\s+the\s+rest|ties|gives|"
                rf"extends|tacks\s+on|knocks|goes\s+five[\s-]hole|finds\s+the\s+(?:twine|net|back|mesh|top|corner)|"
                rf"with\s+his\s+(?:first|second|third|\d+))|"
                rf"\bpops\s+out\s+to\s+{et}\b|"
                rf"\b(?:finish|goal(?:\s+there)?|bury|laser|rocket|snipe|tip|shot|wrister|one-timer|blast|beauty|treat|"
                rf"insurance|tally|first|second|third|\d+(?:st|nd|rd|th))\s+(?:from|by)\s+"
                rf"(?:[a-z'\-]+\s+)?{et}\b(?!{list_tail})",
                text_norm,
            ):
                score += 6
                has_scorer_cue = True
            if re.search(
                rf"\b{et}['’]?s\s+(?:rebound\s+pops\s+out|initial\s+shot|shot\s+from)|"
                rf"\b{et}\s+(?:sends\s+the\s+puck|dishes|passes|feeds|tosses|shovels|threads|cycles|springs|"
                rf"finds(?!\s+the\s+(?:twine|net|back|mesh|top|corner)))\b|"
                rf"\b(?:courtesy\s+of|assisted\s+by|helpers?\s+from|help\s+from|"
                rf"(?:feed|pass|dish|look|setup|helper|assist)s?\s+from)\s+(?:[a-z'\-]+\s+)?{et}\b|"
                rf"\bfrom\s+(?:[a-z'\-]+\s+)?{et}{list_tail}|"
                rf"\bfrom\s+[a-z'\-]+(?:\s+[a-z'\-]+)?\s*(?:and|&)\s+(?:[a-z'\-]+\s+)?{et}{clause_end}|"
                rf"\b{et}\b[^.!?\n]{{0,25}}\bwith\s+the\s+(?:helpers?|assists?)\b",
                text_norm,
            ):
                has_assister_cue = True

        if has_assister_cue and not has_scorer_cue:
            score -= 8
            if score < 10:
                direct = False

    # 9. Multi-goal ordinal disambiguation when scorer actually has 2+ goals in this game
    if direct and player_goal_total >= 2:
        target_ord = _extract_goal_ordinal(post_text, text_norm)
        if target_ord is not None and target_ord <= player_goal_total:
            if player_goal_num == target_ord:
                score += 12
            else:
                return 0, False

    # Secondary disambiguating bonuses
    if scorer_fold and scorer_fold in text_norm:
        score += 5
    if direct:
        assisters = [
            a for a in (g.primary_assist, g.secondary_assist)
            if a and _fold_ascii(a).strip().lower() not in ("", "unassisted")
        ]
        credited: set[str] = set()
        for ast in assisters:
            ast_fold = _fold_ascii(ast).strip().lower()
            a_last = _fold_ascii(_scorer_last_name(ast)).lower()
            shared_last = a_last == last or any(
                _fold_ascii(_scorer_last_name(o)).lower() == a_last for o in assisters if o != ast
            )
            a_toks = [ast_fold]
            if a_last and len(a_last) >= 3 and not shared_last:
                a_toks.append(a_last)
            if not shared_last:
                a_toks.extend(n for n in _PLAYER_NICKNAMES.get(ast_fold, ()) if n not in matched_tokens)
            hit = next(
                (t for t in a_toks if t not in credited and re.search(rf"\b{re.escape(t)}(?:['’]?s)?\b", text_squeezed)),
                None,
            )
            if hit:
                credited.add(hit)
                credited.add(a_last)
                score += 2
    if g.nu_score_after is not None and g.opp_score_after is not None:
        sc1 = f"{g.nu_score_after}-{g.opp_score_after}"
        sc2 = f"{g.opp_score_after}-{g.nu_score_after}"
        if sc1 in post_text or sc2 in post_text:
            score += 4
        if _TIES_RE.search(text_norm) and g.nu_score_after == g.opp_score_after:
            score += 3
        if _TWO_GOAL_LEAD_RE.search(text_norm) and (g.nu_score_after - g.opp_score_after) == 2:
            score += 3
    per_tok = _extract_period_token(post_text)
    if per_tok and g.period and g.period.lower() == per_tok:
        score += 3
    elif g.period and re.search(rf"\b{re.escape(g.period.lower())}\b", text_norm):
        score += 2
    g_str = (g.strength or "").upper()
    if _PP_SIGNAL_RE.search(text_norm) and "PP" in g_str:
        score += 3
    if _SH_SIGNAL_RE.search(text_norm) and "SH" in g_str:
        score += 3
    if _EN_SIGNAL_RE.search(text_norm) and ("EN" in g_str or "EN" in (g.period or "").upper()):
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
        if not is_nu:
            if not _NORTHEASTERN_MENTION_RE.search(post.text):
                continue
            if _OPPONENT_GOAL_AGAINST_NU_RE.search(post.text):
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

        # Precompute per-scorer goal counts/ordinals and unique first names in this game
        scorer_totals: dict[str, int] = {}
        goal_ordinals: list[int] = []
        first_name_counts: dict[str, int] = {}
        scorer_last_names: set[str] = set()
        for g in nu_goals:
            sf = _fold_ascii(g.scorer).strip().lower()
            scorer_totals[sf] = scorer_totals.get(sf, 0) + 1
            goal_ordinals.append(scorer_totals[sf])
            if scorer_totals[sf] == 1:
                fn = _scorer_first_name(g.scorer).lower()
                if fn:
                    first_name_counts[fn] = first_name_counts.get(fn, 0) + 1
                ln = _fold_ascii(_scorer_last_name(g.scorer)).lower()
                if ln:
                    scorer_last_names.add(ln)
        unique_first_names = {
            fn for fn, cnt in first_name_counts.items() if cnt == 1 and fn not in scorer_last_names
        }

        # Detect OT boundary timestamp if a clip explicitly announces regulation ending / heading to OT
        ot_start_dt: dt.datetime | None = None
        for c_dt, c_post, _, _ in cand_list:
            if re.search(r"\bsend\s+(?:this\s+one|us|it)\s+to\s+(?:overtime|ot)\b", c_post.text, re.IGNORECASE):
                ot_start_dt = c_dt
                break

        first_clip_dt = cand_list[0][0]
        live_goal_dts: dict[str, dt.datetime] = {}

        # Live anchors: period-prefixed clips ("3rd | Mister Magoo") that identify exactly one goal pin
        # roughly when that goal happened, even before the anchor clip itself is processed.
        anchor_dts: dict[str, dt.datetime] = {}
        for c_dt, c_post, _, _ in cand_list:
            if (c_dt - first_clip_dt).total_seconds() > 4 * 3600:
                continue
            per_tok = _extract_period_token(c_post.text) if _PERIOD_PREFIX_RE.search(c_post.text) else None
            if not per_tok:
                continue
            c_fold = _fold_ascii(c_post.text)
            c_low = c_fold.lower()
            if _NON_GOAL_EVENT_RE.search(c_low) or _OPPONENT_SAVE_RE.search(c_low) or _SAVE_SIGNAL_RE.search(c_low):
                continue
            c_handles = [re.sub(r"[^a-z]", "", m.group(1).lower()) for m in _HANDLE_RE.finditer(c_fold)]
            c_jerseys = [str(int(m.group(1))) for m in _JERSEY_RE.finditer(c_fold)]
            c_cap = bool(_CAPTAIN_RE.search(c_low))
            hits = []
            for idx, g in enumerate(nu_goals):
                g_per_tok = "ot" if g.period.lower() in ("ot", "1ot", "2ot") else g.period.lower()
                if g_per_tok != per_tok:
                    continue
                sc, direct = _scorer_match_score(
                    c_post.text, c_low, c_handles, c_jerseys, c_cap, g, roster_meta, first_career_goal_keys,
                    explicit_goal=True, unique_first_names=unique_first_names,
                    player_goal_num=goal_ordinals[idx],
                    player_goal_total=scorer_totals.get(_fold_ascii(g.scorer).strip().lower(), 1),
                )
                if direct and sc >= 10:
                    hits.append(g)
            if len(hits) == 1:
                hk = f"{hits[0].date}|{hits[0].period}|{hits[0].time}|{hits[0].scorer}"
                if hk not in anchor_dts or c_dt < anchor_dts[hk]:
                    anchor_dts[hk] = c_dt

        def _is_goal_chronologically_plausible(post_dt: dt.datetime, g: GoalEvent, text: str = "") -> bool:
            is_icymi = bool(re.search(r"\bicymi\b", text or "", re.IGNORECASE)) or (
                (post_dt - first_clip_dt).total_seconds() > 4 * 3600
            )
            if is_icymi:
                return True
            g_per = _period_sort_key(g.period)
            if ot_start_dt is not None:
                if g_per >= 4 and post_dt < ot_start_dt - dt.timedelta(seconds=90):
                    return False
                if g_per < 4 and post_dt >= ot_start_dt + dt.timedelta(seconds=60):
                    return False
            g_sec = _goal_elapsed_seconds(g)
            for other_g in nu_goals:
                other_gk = f"{other_g.date}|{other_g.period}|{other_g.time}|{other_g.scorer}"
                other_sec = _goal_elapsed_seconds(other_g)
                # A goal at/after an anchored live goal can't be shown well before that anchor was posted
                a_dt = anchor_dts.get(other_gk)
                if a_dt is not None and g_sec >= other_sec and post_dt < a_dt - dt.timedelta(minutes=25):
                    return False
                other_dt = live_goal_dts.get(other_gk)
                if other_dt is None:
                    continue
                # If candidate goal happened after other_g, post_dt cannot be >15m before other_g's live clip
                if g_sec > other_sec + 30 and post_dt < other_dt - dt.timedelta(minutes=15):
                    return False
                # Also enforce minimum physical wall-clock gap from an earlier live goal
                if g_sec > other_sec + 600:
                    per_diff = max(0, g_per - _period_sort_key(other_g.period))
                    min_wall_gap = (g_sec - other_sec) + per_diff * 600.0 - 1200.0  # allow 20m delay on other_dt
                    if min_wall_gap > 0 and (post_dt - other_dt).total_seconds() < min_wall_gap:
                        return False
            return True

        clip_dts_by_id: dict[str, dt.datetime] = {}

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
            is_hl = bool(_HIGHLIGHT_SIGNAL_RE.search(text_low))
            is_opponent_save = bool(_OPPONENT_SAVE_RE.search(text_low) and not is_hl)
            is_non_goal = bool(_NON_GOAL_EVENT_RE.search(text_low) or is_opponent_save)

            mentions_goalie = bool(_GOALIE_NICKNAMES_RE.search(text_low)) or any(
                len(gl) >= 4 and re.search(rf"\b{re.escape(gl)}(?:['’]?s)?\b", text_low)
                for gl in season_goalies
            )
            is_save = bool(
                not is_opponent_save
                and not _NON_GOAL_EVENT_RE.search(text_low)
                and (_SAVE_SIGNAL_RE.search(text_low) or (mentions_goalie and not _GOAL_SIGNAL_RE.search(text_low)))
            )
            # Note: PK / full-strength goalie saves ARE valid NU save clips
            if not is_save and not is_opponent_save and (_SAVE_SIGNAL_RE.search(text_low) or mentions_goalie):
                if not re.search(r"\b(?:shootout|penalty\s+shot\s+coming\s+up|rings\s+off\s+the\s+iron)\b", text_low):
                    if not (_GOAL_SIGNAL_RE.search(text_low) and not _SAVE_SIGNAL_RE.search(text_low)):
                        is_save = True

            explicit_goal = bool(_GOAL_SIGNAL_RE.search(text_low) or _SCORE_CHANGE_RE.search(text_low))

            # Score against all NU goals in this game
            scored_goals: list[tuple[int, bool, int, GoalEvent]] = []
            for idx, g in enumerate(nu_goals):
                sf = _fold_ascii(g.scorer).strip().lower()
                sc, direct = _scorer_match_score(
                    post.text,
                    text_low,
                    handles_alpha,
                    jerseys,
                    has_captain_ref,
                    g,
                    roster_meta,
                    first_career_goal_keys,
                    explicit_goal=explicit_goal,
                    unique_first_names=unique_first_names,
                    player_goal_num=goal_ordinals[idx],
                    player_goal_total=scorer_totals.get(sf, 1),
                )
                scored_goals.append((sc, direct, idx, g))

            mentions_scorer = any(direct for _, direct, _, _ in scored_goals)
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
            clip_dts_by_id[post.post_id] = _post_dt

            if is_goal and nu_goals:
                best_goal: GoalEvent | None = None
                best_rank: tuple[int, int, int, int] = (-1, -1, -1, 0)
                for sc, direct, idx, g in scored_goals:
                    if not direct or sc < 10:
                        continue
                    if not _is_goal_chronologically_plausible(_post_dt, g, post.text):
                        continue
                    gk = f"{g.date}|{g.period}|{g.time}|{g.scorer}"
                    prev = goal_clips.get(gk)
                    if prev is not None and clip_entry["priority"] <= prev.get("priority", 0):
                        continue
                    unmatched_bonus = 1 if gk not in used_goal_keys else 0
                    # If an earlier-or-intermediate goal already has a live clip right before _post_dt,
                    # prefer the goal that just occurred over an hour-old 1st-period goal
                    recency_bonus = 0
                    g_sec = _goal_elapsed_seconds(g)
                    for ogk, odt in live_goal_dts.items():
                        op_parts = ogk.split("|")
                        if len(op_parts) >= 3:
                            osec = (_period_sort_key(op_parts[1]) - 1) * 1200.0 + _time_sort_key(op_parts[2])[0] * 60.0
                            if osec < g_sec and 0 <= (_post_dt - odt).total_seconds() <= 1800:
                                recency_bonus = 1
                                break
                    rank = (unmatched_bonus, sc, recency_bonus, -idx)
                    if rank > best_rank:
                        best_rank = rank
                        best_goal = g

                # If unnamed explicit goal clip uniquely satisfies a game-wide constraint (e.g. sole PP goal,
                # sole 2nd-period goal, opening goal, or OT winner), claim it chronologically in Pass 1
                if best_goal is None and not mentions_scorer and (explicit_goal or _PERIOD_PREFIX_RE.search(post.text)):
                    plausible_all = [g for g in nu_goals if _is_goal_chronologically_plausible(_post_dt, g, post.text)]
                    c_unique, was_constr, bad_constr = _filter_goals_by_text_constraints(
                        plausible_all, post.text, text_low, first_career_goal_keys
                    )
                    if was_constr and not bad_constr and len(c_unique) == 1:
                        cand_g = c_unique[0]
                        cand_gk = f"{cand_g.date}|{cand_g.period}|{cand_g.time}|{cand_g.scorer}"
                        if cand_gk not in goal_clips:
                            best_goal = cand_g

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
                    if (_post_dt - first_clip_dt).total_seconds() <= 4 * 3600 and not re.search(
                        r"\bicymi\b", post.text, re.IGNORECASE
                    ):
                        live_goal_dts[goal_key] = _post_dt

            game_clips.setdefault(game_date_str, []).append(clip_entry)

        # Second pass: constraint-based & chronological matching for remaining unmatched goal clips
        game_list = game_clips.get(game_date_str, [])
        if nu_goals and game_list:
            unmatched_clips = [
                c for c in game_list if c.get("clip_type") == "goal" and not c.get("matched_scorer")
            ]
            for u_idx, clip_entry in enumerate(unmatched_clips):
                txt = str(clip_entry.get("text") or "")
                txt_low = _fold_ascii(txt).lower()
                if _NON_GOAL_EVENT_RE.search(txt_low) or _OPPONENT_SAVE_RE.search(txt_low):
                    continue
                c_dt = clip_dts_by_id.get(str(clip_entry.get("post_id") or ""))

                rem = [
                    g for g in nu_goals
                    if f"{g.date}|{g.period}|{g.time}|{g.scorer}" not in goal_clips
                ]
                if not rem:
                    break

                plausible_rem = (
                    [g for g in rem if _is_goal_chronologically_plausible(c_dt, g, txt)]
                    if c_dt is not None
                    else list(rem)
                )
                if not plausible_rem:
                    continue

                filtered, constrained, violated = _filter_goals_by_text_constraints(
                    plausible_rem, txt, txt_low, first_career_goal_keys
                )
                if violated or not filtered:
                    continue

                # Live-clip "sandwich": the goal must have happened before any goal whose live clip was posted
                # >=5 min later, and after any goal whose live clip was posted >=5 min earlier.
                is_live = (
                    c_dt is not None
                    and (c_dt - first_clip_dt).total_seconds() <= 4 * 3600
                    and not re.search(r"\bicymi\b", txt_low)
                )
                if is_live and len(filtered) > 1 and live_goal_dts:
                    lo_sec, hi_sec = -1.0, float("inf")
                    for og in nu_goals:
                        odt = live_goal_dts.get(f"{og.date}|{og.period}|{og.time}|{og.scorer}")
                        if odt is None:
                            continue
                        delta_s = (odt - c_dt).total_seconds()
                        if delta_s >= 300:
                            hi_sec = min(hi_sec, _goal_elapsed_seconds(og))
                        elif delta_s <= -300:
                            lo_sec = max(lo_sec, _goal_elapsed_seconds(og))
                    sandwiched = [g for g in filtered if lo_sec < _goal_elapsed_seconds(g) < hi_sec]
                    if sandwiched:
                        filtered = sandwiched

                # If multiple chronological explicit goal clips remain separated by >=25m and match count of rem,
                # align earliest clip to earliest remaining goal
                if (
                    len(filtered) > 1
                    and c_dt is not None
                    and bool(_GOAL_SIGNAL_RE.search(txt_low))
                    and len(unmatched_clips) - u_idx == len(rem)
                ):
                    later_dts = [
                        clip_dts_by_id.get(str(uc.get("post_id") or ""))
                        for uc in unmatched_clips[u_idx + 1 :]
                    ]
                    if all(ldt is not None and (ldt - c_dt).total_seconds() >= 1500 for ldt in later_dts):
                        filtered = [filtered[0]]
                        constrained = True

                if len(filtered) == 1 and (constrained or bool(_GOAL_SIGNAL_RE.search(txt_low))):
                    g = filtered[0]
                    goal_key = f"{g.date}|{g.period}|{g.time}|{g.scorer}"
                    clip_entry["matched_scorer"] = g.scorer
                    clip_entry["matched_period"] = g.period
                    clip_entry["matched_time"] = g.time
                    goal_clips[goal_key] = clip_entry
                    if c_dt is not None and (c_dt - first_clip_dt).total_seconds() <= 4 * 3600:
                        live_goal_dts[goal_key] = c_dt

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


def existing_manifest_to_posts(existing: dict[str, Any] | None) -> list[XPost]:
    """Convert previously indexed (non-curated) manifest clips back into XPost objects.

    This lets every run re-evaluate historical clips with the current matching rules, so
    fixes to false positives / scorer disambiguation apply retroactively instead of only to
    newly fetched posts.
    """
    if not existing:
        return []
    out: dict[str, XPost] = {}
    sources: list[dict[str, Any]] = []
    if isinstance(existing.get("games"), dict):
        for lst in existing["games"].values():
            if isinstance(lst, list):
                sources.extend(c for c in lst if isinstance(c, dict))
    if isinstance(existing.get("goals"), dict):
        sources.extend(v for v in existing["goals"].values() if isinstance(v, dict))
    for c in sources:
        pid = str(c.get("post_id") or "")
        if not pid or pid in out or c.get("curated"):
            continue
        handle = str(c.get("handle") or "")
        url = str(c.get("clip_url") or "") or (f"https://x.com/{handle}/status/{pid}" if handle else "")
        if not url or not c.get("date_posted"):
            continue
        out[pid] = XPost(
            post_id=pid,
            post_url=url,
            handle=handle or _extract_handle_from_url(url),
            text=str(c.get("text") or ""),
            date_posted=str(c.get("date_posted") or ""),
            has_video=True,
            thumbnail_url=str(c.get("thumbnail_url") or ""),
            likes=int(c.get("likes") or 0),
            views=int(c.get("views") or 0),
        )
    return list(out.values())


def combine_posts_for_rematch(new_posts: list[XPost], existing: dict[str, Any] | None) -> list[XPost]:
    """Union freshly fetched posts with historical manifest posts (fresh data wins per post_id)."""
    by_id: dict[str, XPost] = {p.post_id: p for p in existing_manifest_to_posts(existing)}
    for p in new_posts:
        by_id[p.post_id] = p
    return list(by_id.values())


def merge_moment_clips(
    existing: dict[str, Any] | None,
    new_game_clips: dict[str, list[dict[str, Any]]],
    new_goal_clips: dict[str, dict[str, Any]],
    *,
    mode: str,
    rematched_post_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Merge newly matched clips into the existing manifest.

    ``rematched_post_ids``: post ids that were re-evaluated by the matcher in this run. Any
    existing (non-curated) game or goal entry for such a post is replaced by the new result,
    or dropped entirely if the post no longer qualifies as a clip.
    """
    rematched = set(rematched_post_ids or ())
    merged_games: dict[str, list[dict[str, Any]]] = {}
    pruned_post_ids: set[str] = set()
    if existing and isinstance(existing.get("games"), dict):
        for d_str, lst in existing["games"].items():
            if not isinstance(lst, list):
                continue
            kept: list[dict[str, Any]] = []
            for c in lst:
                if not isinstance(c, dict):
                    continue
                if c.get("curated"):
                    kept.append(c)
                    continue
                if c.get("post_id") and str(c["post_id"]) in rematched:
                    pruned_post_ids.add(str(c["post_id"]))
                    continue
                thumb = str(c.get("thumbnail_url") or "")
                if (
                    "tweet_video_thumb" not in thumb
                    and _is_valid_clip_text(
                        str(c.get("text") or ""),
                        has_matched_scorer=bool(c.get("matched_scorer")),
                    )
                ):
                    kept.append(c)
                elif c.get("post_id"):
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
                if by_id.get(pid, {}).get("curated"):
                    continue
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
    # Curated overrides always win (both on goal key and post_id)
    if existing and isinstance(existing.get("goals"), dict):
        for k, v in existing["goals"].items():
            if isinstance(v, dict) and v.get("curated") and v.get("clip_url"):
                merged_goals[k] = dict(v)
                if v.get("post_id"):
                    seen_goal_post_ids.add(str(v["post_id"]))
    # Add freshly matched goals next so they win any post_id deduplication
    for k, v in new_goal_clips.items():
        if k in merged_goals or not isinstance(v, dict) or not v.get("clip_url"):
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

    existing: dict[str, Any] | None = None
    if args.output.is_file():
        try:
            existing = json.loads(args.output.read_text(encoding="utf-8"))
        except Exception:
            existing = None

    # Re-evaluate historical clips alongside fresh posts so rule fixes apply retroactively and
    # per-game context (multi-goal ordering, chronology) sees every known clip for the game.
    all_posts = combine_posts_for_rematch(posts, existing)
    game_clips, goal_clips = match_posts_to_games_and_goals(
        all_posts, games_by_date, goals_by_date, require_video=require_video
    )

    manifest = merge_moment_clips(
        existing,
        game_clips,
        goal_clips,
        mode=args.mode,
        rematched_post_ids={p.post_id for p in all_posts},
    )
    print(
        f"Normalized {len(posts)} X posts (+{len(all_posts) - len(posts)} historical re-evaluated) -> "
        f"{len(game_clips)} games, {len(goal_clips)} goal-level matches "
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
