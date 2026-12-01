#!/usr/bin/env python3
"""YouTube Game Highlights Indexer for Northeastern Men's Ice Hockey (Phase 1).

Matches official YouTube highlight videos from Northeastern Athletics, Hockey East,
opponent athletics departments, and broadcast partners against games in
`northeastern_game_results.csv`, writing a lightweight manifest to
`backend/game_highlights.json`.

Modes:
  - api  : Official YouTube Data API v3 (`playlistItems.list` = 1 quota unit / 50 videos;
           `videos.list` = 1 quota unit / 50 matched videos). Requires YOUTUBE_API_KEY.
           Supports both full historical backfill (`--backfill`) and fast incremental
           daily checks (`--since-days N`).
  - rss  : Official YouTube public Atom RSS feeds (`feeds/videos.xml`). Requires zero
           API key and returns the 15 most recent items per playlist/channel.
  - auto : Uses `api` when YOUTUBE_API_KEY is set, otherwise `rss`.

Usage examples:
  python3 scripts/fetch_youtube_highlights.py --dry-run
  YOUTUBE_API_KEY=... python3 scripts/fetch_youtube_highlights.py --mode api --backfill
  YOUTUBE_API_KEY=... python3 scripts/fetch_youtube_highlights.py --mode api --since-days 21
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GAMES_CSV = REPO_ROOT / "northeastern_game_results.csv"
DEFAULT_OUTPUT_JSON = REPO_ROOT / "backend" / "game_highlights.json"

YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
YOUTUBE_RSS_BASE = "https://www.youtube.com/feeds/videos.xml"
USER_AGENT = "NortheasternHockeyStats/1.0 (+https://northeasternhockeystats.com)"

ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


@dataclass(frozen=True)
class SourceFeed:
    """A curated official YouTube playlist or channel uploads feed."""

    key: str
    label: str
    channel_handle: str
    channel_id: str
    playlist_id: str | None  # Prefer dedicated Men's Ice Hockey playlist when available
    priority: int  # Higher wins when multiple sources cover the same game
    nu_channel: bool = False  # True only for Northeastern's own channel
    highlights_only_playlist: bool = False  # True if playlist contains exclusively game highlights
    mens_hockey_only_playlist: bool = False  # True if playlist is dedicated to men's hockey
    opponent_canonical: str | None = None  # Implied opponent when video is on an opponent's channel
    backfill_max_pages: int = 20  # 20 pages * 50 = 1,000 videos max per source during backfill


# Curated official sources (verified channel IDs and dedicated playlists).
# In YouTube Data API v3, a channel's uploads playlist ID is its channel_id with "UC" -> "UU".
CURATED_SOURCES: tuple[SourceFeed, ...] = (
    SourceFeed(
        key="gonu_mhky_playlist",
        label="Northeastern Athletics (Men's Ice Hockey Playlist)",
        channel_handle="@gonuathletics",
        channel_id="UCFecX1hWDwmAiGsngi1cZ5Q",
        playlist_id="PLnr4ElGvzS88Juf1E3dugY_lyGJ1Z2bTZ",
        priority=100,
        nu_channel=True,
        mens_hockey_only_playlist=True,
        backfill_max_pages=40,
    ),
    SourceFeed(
        key="gonu_uploads",
        label="Northeastern Athletics (Channel Uploads)",
        channel_handle="@gonuathletics",
        channel_id="UCFecX1hWDwmAiGsngi1cZ5Q",
        playlist_id=None,
        priority=98,
        nu_channel=True,
        backfill_max_pages=100,
    ),
    SourceFeed(
        key="hockeyeast_highlights",
        label="Hockey East (Men's Game Highlights Playlist)",
        channel_handle="@hockeyeastonline",
        channel_id="UCXqkjF-LjZ7RuO7uESar_7g",
        playlist_id="PLUOpzMVXVTwo",
        priority=90,
        highlights_only_playlist=True,
        mens_hockey_only_playlist=True,
        backfill_max_pages=40,
    ),
    SourceFeed(
        key="hockeyeast_uploads",
        label="Hockey East (Channel Uploads)",
        channel_handle="@hockeyeastonline",
        channel_id="UCXqkjF-LjZ7RuO7uESar_7g",
        playlist_id=None,
        priority=86,
        backfill_max_pages=60,
    ),
    SourceFeed(
        key="bu_uploads",
        label="Boston University Athletics",
        channel_handle="@BUAthletics",
        channel_id="UCzRI3eTxhj3qoEq14KprI2A",
        playlist_id=None,
        priority=78,
        opponent_canonical="Boston University",
        backfill_max_pages=80,
    ),
    SourceFeed(
        key="bc_mhky_playlist",
        label="Boston College Athletics (Men's Hockey)",
        channel_handle="@bceagles",
        channel_id="UCBXeTZz7p9zI5-E2nd89FrQ",
        playlist_id="PLW-qER2qanToFigJzXsCW-kWRAHKFr8NZ",
        priority=78,
        mens_hockey_only_playlist=True,
        opponent_canonical="Boston College",
        backfill_max_pages=30,
    ),
    SourceFeed(
        key="umass_mhky_playlist",
        label="UMass Athletics (Massachusetts Hockey)",
        channel_handle="@MassachusettsAthletics",
        channel_id="UCTmJzvpNk8GeueSpBttmb2g",
        playlist_id="PLzNOxUOkapwMB8L4PMZ01GHeVHGgNBX03",
        priority=76,
        mens_hockey_only_playlist=True,
        opponent_canonical="Massachusetts",
        backfill_max_pages=30,
    ),
    SourceFeed(
        key="uml_mhky_playlist",
        label="UMass Lowell Athletics (Ice Hockey)",
        channel_handle="@umlriverhawks",
        channel_id="UCtYbWVfQqsGQoWxVwOz9n6A",
        playlist_id="PLMEMpnZLz8DgY6ge87JbEO5yW5rt6jr0r",
        priority=76,
        mens_hockey_only_playlist=True,
        opponent_canonical="UMass Lowell",
        backfill_max_pages=30,
    ),
    SourceFeed(
        key="unh_mhky_playlist",
        label="New Hampshire Athletics (Men's Ice Hockey)",
        channel_handle="@UNHAthletics",
        channel_id="UCxhP-8XqDHP02oTXUWDDKWg",
        playlist_id="PLHsGPP-XKU2wjm-eVDiyGLiFwaMfoseQe",
        priority=76,
        mens_hockey_only_playlist=True,
        opponent_canonical="New Hampshire",
        backfill_max_pages=30,
    ),
    SourceFeed(
        key="uvm_mhky_playlist",
        label="Vermont Athletics (Men's Hockey)",
        channel_handle="@uvmathletics",
        channel_id="UCZ74RGZGWoC3X4CPbepSx9Q",
        playlist_id="PLQj5EJtD_X8CEv28VzyrTC5kEdv53iaRr",
        priority=76,
        mens_hockey_only_playlist=True,
        opponent_canonical="Vermont",
        backfill_max_pages=30,
    ),
    SourceFeed(
        key="maine_mhky_playlist",
        label="Maine Black Bears (Men's Ice Hockey)",
        channel_handle="@MaineBlackBears",
        channel_id="UCudlpMDeX7KIIWYkLF9T-gA",
        playlist_id="PLDAFF681598FA7E95",
        priority=76,
        mens_hockey_only_playlist=True,
        opponent_canonical="Maine",
        backfill_max_pages=30,
    ),
    SourceFeed(
        key="merrimack_mhky_playlist",
        label="Merrimack Athletics (Men's Ice Hockey)",
        channel_handle="@MerrimackAthletics",
        channel_id="UCcx6V1qYrBdTgq5iYk_NYmw",
        playlist_id="PLPbU4zb7ToUU5vHtoF_GJc72NWrZUmkZi",
        priority=76,
        mens_hockey_only_playlist=True,
        opponent_canonical="Merrimack",
        backfill_max_pages=30,
    ),
    SourceFeed(
        key="providence_2627_playlist",
        label="Providence Athletics (2026-27 Men's Ice Hockey)",
        channel_handle="@ProvidenceCollegeAthletics",
        channel_id="UClXRnfrJwrNSZixEQgb4wug",
        playlist_id="PLG5jUtE9XHvw",
        priority=76,
        mens_hockey_only_playlist=True,
        opponent_canonical="Providence",
        backfill_max_pages=5,
    ),
    SourceFeed(
        key="providence_2526_playlist",
        label="Providence Athletics (2025-26 Men's Ice Hockey)",
        channel_handle="@ProvidenceCollegeAthletics",
        channel_id="UClXRnfrJwrNSZixEQgb4wug",
        playlist_id="PLD-sPIyFzzk08Lqg_JXCvD9z0GvKh6Ubs",
        priority=76,
        mens_hockey_only_playlist=True,
        opponent_canonical="Providence",
        backfill_max_pages=5,
    ),
    SourceFeed(
        key="providence_uploads",
        label="Providence Athletics (Channel Uploads)",
        channel_handle="@ProvidenceCollegeAthletics",
        channel_id="UClXRnfrJwrNSZixEQgb4wug",
        playlist_id=None,
        priority=72,
        opponent_canonical="Providence",
        backfill_max_pages=60,
    ),
    SourceFeed(
        key="uconn_uploads",
        label="UConn Huskies Athletics",
        channel_handle="@uconnhuskies",
        channel_id="UCCpTipFQZJNTTpIFx-j-aSg",
        playlist_id=None,
        priority=74,
        opponent_canonical="UConn",
        backfill_max_pages=80,
    ),
    # Conference partners (ECAC Hockey & Atlantic Hockey America)
    SourceFeed(
        key="ecac_uploads",
        label="ECAC Hockey",
        channel_handle="@ECACHockeyLeague",
        channel_id="UCjUTtbKNR2Gf2GziiKf74TQ",
        playlist_id=None,
        priority=80,
        backfill_max_pages=75,
    ),
    SourceFeed(
        key="aha_uploads",
        label="Atlantic Hockey America",
        channel_handle="@atlantichockeyamerica",
        channel_id="UC0x7S4TIeXr86mei-ni-kYQ",
        playlist_id=None,
        priority=78,
        backfill_max_pages=15,
    ),
    # Non-conference & former Hockey East opponent official channels/playlists
    SourceFeed(
        key="harvard_uploads",
        label="Harvard Athletics",
        channel_handle="@HarvardCrimson",
        channel_id="UCEJceKWs3qO-VgQnaVZ-MRw",
        playlist_id=None,
        priority=74,
        opponent_canonical="Harvard",
        backfill_max_pages=40,
    ),
    SourceFeed(
        key="brown_mhky_playlist",
        label="Brown Athletics (Men's Ice Hockey)",
        channel_handle="@BrownUBears",
        channel_id="UC2rojUBuSBTrf6HJ7_cHbBg",
        playlist_id="PLRyHYw8xTYDAHlULFKjGBEJXhYK0SXqG8",
        priority=74,
        mens_hockey_only_playlist=True,
        opponent_canonical="Brown",
        backfill_max_pages=15,
    ),
    SourceFeed(
        key="dartmouth_mhky_playlist",
        label="Dartmouth Athletics (Men's Ice Hockey)",
        channel_handle="@DartmouthSports",
        channel_id="UCoYzGP4230LE-8wRHk5Z6Ug",
        playlist_id="PLUnq1OmxzwFlnUuTMlaG1VjFj8g1GebBx",
        priority=74,
        mens_hockey_only_playlist=True,
        opponent_canonical="Dartmouth",
        backfill_max_pages=15,
    ),
    SourceFeed(
        key="stonehill_mhky_playlist",
        label="Stonehill Athletics (Men's Ice Hockey)",
        channel_handle="@StonehillSkyhawks",
        channel_id="UCPBikIAIyTKshklK-15LZMw",
        playlist_id="PL3UbiEwCP42N1Q_caRnToqGBsXc28h2wU",
        priority=74,
        mens_hockey_only_playlist=True,
        opponent_canonical="Stonehill",
        backfill_max_pages=10,
    ),
    SourceFeed(
        key="quinnipiac_mhky_playlist",
        label="Quinnipiac Athletics (Men's Ice Hockey)",
        channel_handle="@QuinnipiacAthletics",
        channel_id="UCrkTUsbmhFOLRo8RGLp1hEw",
        playlist_id="PLFAD9489253E07A51",
        priority=74,
        mens_hockey_only_playlist=True,
        opponent_canonical="Quinnipiac",
        backfill_max_pages=20,
    ),
    SourceFeed(
        key="stlawrence_mhky_playlist",
        label="St. Lawrence Athletics (Men's Hockey)",
        channel_handle="@StLawrenceSaints",
        channel_id="UCM3m_7FQKnxzIYJ5_uE-8qA",
        playlist_id="PL2mX6iD5hO6U8vzMCTyf37-918dpAqOPU",
        priority=74,
        mens_hockey_only_playlist=True,
        opponent_canonical="St. Lawrence",
        backfill_max_pages=15,
    ),
    SourceFeed(
        key="colgate_mhky_playlist",
        label="Colgate Athletics (Men's Hockey)",
        channel_handle="@ColgateAthletics",
        channel_id="UCzsw72te1FaTo6ieP4hUakg",
        playlist_id="PLHnEuqorRDyf99F4DwxcgGEmYx4Bo71TW",
        priority=74,
        mens_hockey_only_playlist=True,
        opponent_canonical="Colgate",
        backfill_max_pages=15,
    ),
    SourceFeed(
        key="holycross_uploads",
        label="Holy Cross Athletics",
        channel_handle="@GoHolyCross",
        channel_id="UCOuX0hmd9xHZ08GIcORndOA",
        playlist_id=None,
        priority=72,
        opponent_canonical="Holy Cross",
        backfill_max_pages=30,
    ),
    SourceFeed(
        key="bentley_uploads",
        label="Bentley Athletics",
        channel_handle="@bentleyfalcons5449",
        channel_id="UCVQ6Jz9Cd2Ye5C564jsngHQ",
        playlist_id=None,
        priority=72,
        opponent_canonical="Bentley",
        backfill_max_pages=25,
    ),
    SourceFeed(
        key="notredame_uploads",
        label="Notre Dame Fighting Irish",
        channel_handle="@FightingIrish",
        channel_id="UCAMR05qSc5mfhVx20fDyAoQ",
        playlist_id=None,
        priority=72,
        opponent_canonical="Notre Dame",
        backfill_max_pages=30,
    ),
    # Regional broadcast & college hockey highlight aggregators (lower priority than official school/league channels)
    SourceFeed(
        key="nesn_uploads",
        label="NESN",
        channel_handle="@NESN",
        channel_id="UC8wGYEdL3bv1ZaN8l8xC_pQ",
        playlist_id=None,
        priority=70,
        backfill_max_pages=40,
    ),
    SourceFeed(
        key="ncaa_hockey_highlights",
        label="NCAA Hockey Highlights",
        channel_handle="@NCAAHockeyHighlights",
        channel_id="UCPj2UHeB7pt90_RBTqYNJJA",
        playlist_id=None,
        priority=62,
        highlights_only_playlist=True,
        mens_hockey_only_playlist=True,
        backfill_max_pages=40,
    ),
)

# Existing curated Beanpot highlight videos (kept as protected defaults so automated
# runs never overwrite hand-verified picks).
CURATED_BEANPOT_SEEDS: dict[str, dict[str, Any]] = {
    "2013-02-04": {
        "video_id": "pNXWBtkSGzg",
        "video_url": "https://www.youtube.com/watch?v=pNXWBtkSGzg",
        "video_title": "Northeastern vs. Boston University Beanpot Highlights - 02/04/2013",
    },
    "2013-02-11": {
        "video_id": "S1LuweVZo70",
        "video_url": "https://www.youtube.com/watch?v=S1LuweVZo70",
        "video_title": "Boston College vs. Northeastern Beanpot Highlights - 02/11/2013",
    },
    "2014-02-03": {
        "video_id": "5UO8qAg6sMo",
        "video_url": "https://www.youtube.com/watch?v=5UO8qAg6sMo",
        "video_title": "Northeastern vs. Harvard Beanpot Highlights - 02/03/2014",
    },
    "2015-02-03": {
        "video_id": "BJ6fs330P9Q",
        "video_url": "https://www.youtube.com/watch?v=BJ6fs330P9Q",
        "video_title": "Northeastern vs. Boston College Beanpot Highlights - 02/03/2015",
    },
    "2015-02-23": {
        "video_id": "B-LRM0rTDLk",
        "video_url": "https://www.youtube.com/watch?v=B-LRM0rTDLk",
        "video_title": "Boston University vs. Northeastern - Beanpot Championship Highlights - 02/23/2015",
    },
    "2016-02-01": {
        "video_id": "__09m5bUwDU",
        "video_url": "https://www.youtube.com/watch?v=__09m5bUwDU",
        "video_title": "Boston University vs. Northeastern - Beanpot Highlights - 02/01/2016",
    },
    "2017-02-06": {
        "video_id": "XgDWAuguLdQ",
        "video_url": "https://www.youtube.com/watch?v=XgDWAuguLdQ",
        "video_title": "Northeastern vs. Harvard - Beanpot Goal Highlights - 02/06/2017",
    },
    "2018-02-05": {
        "video_id": "-ZEpdXLPW7o",
        "video_url": "https://www.youtube.com/watch?v=-ZEpdXLPW7o",
        "video_title": "Northeastern vs. Boston College - Beanpot Highlights - 02/05/2018",
    },
    "2018-02-12": {
        "video_id": "zfKzBpqvZo8",
        "video_url": "https://www.youtube.com/watch?v=zfKzBpqvZo8",
        "video_title": "Northeastern vs. Boston University - Beanpot Highlights - 02/12/2018",
    },
    "2019-02-04": {
        "video_id": "HBgOyWHmbNo",
        "video_url": "https://www.youtube.com/watch?v=HBgOyWHmbNo",
        "video_title": "2019 Beanpot Highlights: Northeastern 2, Boston University 1 (OT)",
    },
    "2019-02-11": {
        "video_id": "txIzG2mFG9M",
        "video_url": "https://www.youtube.com/watch?v=txIzG2mFG9M",
        "video_title": "Men's Hockey: Beanpot Championship Highlights (Feb. 11, 2019)",
    },
    "2020-02-03": {
        "video_id": "BPIrvwnoFrE",
        "video_url": "https://www.youtube.com/watch?v=BPIrvwnoFrE",
        "video_title": "2020 Beanpot Semifinals: Northeastern vs. Harvard Highlights",
    },
    "2020-02-10": {
        "video_id": "9KsztqO2_jo",
        "video_url": "https://www.youtube.com/watch?v=9KsztqO2_jo",
        "video_title": "2020 Beanpot Finals: Northeastern vs. Boston University Highlights",
    },
    "2022-02-14": {
        "video_id": "0VIccBUGo9o",
        "video_url": "https://www.youtube.com/watch?v=0VIccBUGo9o",
        "video_title": "Boston University vs. Northeastern Beanpot Highlights - 02/14/2022",
    },
    "2023-02-13": {
        "video_id": "eE_Fdv2DzjQ",
        "video_url": "https://www.youtube.com/watch?v=eE_Fdv2DzjQ",
        "video_title": "Northeastern vs. Harvard Beanpot Highlights - 02/13/2023",
    },
    "2024-02-05": {
        "video_id": "Cef_PX98IYI",
        "video_url": "https://www.youtube.com/watch?v=Cef_PX98IYI",
        "video_title": "2024 Beanpot - Northeastern vs. Harvard Highlights",
    },
    "2024-02-12": {
        "video_id": "-yT83Ns1cAo",
        "video_url": "https://www.youtube.com/watch?v=-yT83Ns1cAo",
        "video_title": "2024 Beanpot - Northeastern vs. Boston University Highlights",
    },
    "2025-02-03": {
        "video_id": "US5k69E3Iu8",
        "video_url": "https://www.youtube.com/watch?v=US5k69E3Iu8",
        "video_title": "Boston College vs. Northeastern - 2025 Beanpot Semifinal Goal Highlights",
    },
    "2026-02-02": {
        "video_id": "Ku6mj7-JvUM",
        "video_url": "https://www.youtube.com/watch?v=Ku6mj7-JvUM",
        "video_title": "Boston University vs. Northeastern - 2026 Beanpot Semifinal Highlights",
    },
}


# Canonical opponent name -> list of recognizable aliases (lowercase, matched on word boundaries).
OPPONENT_ALIASES: dict[str, tuple[str, ...]] = {
    "Boston College": ("boston college", "bc", "bc eagles"),
    "Boston University": ("boston university", "boston u", "bu", "bu terriers"),
    "Massachusetts": ("massachusetts", "umass", "umass amherst", "umass-amherst", "minutemen"),
    "UMass Lowell": ("umass lowell", "umass-lowell", "massachusetts lowell", "uml", "river hawks"),
    "New Hampshire": ("new hampshire", "unh", "u of new hampshire"),
    "Vermont": ("vermont", "uvm", "catamounts"),
    "Maine": ("maine", "black bears"),
    "Providence": ("providence", "providence college", "pc", "friars"),
    "Merrimack": ("merrimack", "merrimack college", "warriors"),
    "UConn": ("uconn", "connecticut", "u of connecticut"),
    "Harvard": ("harvard", "crimson"),
    "Notre Dame": ("notre dame", "fighting irish"),
    "Bentley": ("bentley", "bentley university", "falcons"),
    "Quinnipiac": ("quinnipiac", "bobcats"),
    "Holy Cross": ("holy cross", "crusaders"),
    "St. Lawrence": ("st lawrence", "st. lawrence", "saint lawrence", "slu"),
    "Sacred Heart": ("sacred heart", "shu", "pioneers"),
    "Union": ("union", "union college", "garnet chargers", "dutchmen"),
    "RPI": ("rpi", "rensselaer", "r.p.i."),
    "Stonehill": ("stonehill", "skyhawks"),
    "Colgate": ("colgate", "raiders"),
    "Minnesota": ("minnesota", "gophers"),
    "Minnesota Duluth": ("minnesota duluth", "minnesota-duluth", "umd", "bulldogs"),
    "Long Island": ("long island", "liu", "sharks"),
    "Dartmouth": ("dartmouth", "big green"),
    "Arizona State": ("arizona state", "asu", "sun devils"),
    "Brown": ("brown", "brown university"),
    "Denver": ("denver", "du"),
    "Cornell": ("cornell", "big red"),
    "Princeton": ("princeton", "tigers"),
    "Yale": ("yale", "bulldogs"),
    "Clarkson": ("clarkson", "golden knights"),
    "AIC": ("aic", "american international"),
    "Air Force": ("air force",),
    "Alabama-Huntsville": ("alabama huntsville", "alabama-huntsville", "uah"),
    "Alaska Anchorage": ("alaska anchorage", "alaska-anchorage", "uaa"),
    "Alaska Fairbanks": ("alaska fairbanks", "alaska-fairbanks", "uaf"),
    "Army West Point": ("army west point", "army"),
    "Bowling Green": ("bowling green", "bgsu"),
    "Colorado College": ("colorado college",),
    "Ferris State": ("ferris state",),
    "Iona": ("iona",),
    "Mercyhurst": ("mercyhurst",),
    "Miami University": ("miami university", "miami ohio", "miami (oh)"),
    "Michigan": ("michigan", "wolverines"),
    "Michigan State": ("michigan state", "spartans"),
    "Niagara": ("niagara",),
    "North Dakota": ("north dakota", "und"),
    "RIT": ("rit", "rochester institute"),
    "St. Cloud State": ("st cloud state", "st. cloud state", "scsu"),
    "Western Michigan": ("western michigan", "wmu"),
    "Wisconsin": ("wisconsin", "badgers"),
    "Acadia": ("acadia",),
    "Dalhousie": ("dalhousie",),
    "Prince Edward Island": ("prince edward island", "upei"),
    "Simon Fraser": ("simon fraser",),
}

# Build reverse lookup from normalized raw CSV opponent name -> canonical name.
_CSV_OPPONENT_EXACT: dict[str, str] = {}
for _canon, _aliases in OPPONENT_ALIASES.items():
    _CSV_OPPONENT_EXACT[_canon.lower()] = _canon
    for _a in _aliases:
        _CSV_OPPONENT_EXACT[_a.lower()] = _canon


MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

# Negative filters — reject videos that are clearly another sport, women's hockey,
# or non-highlight media (pressers, interviews, previews, etc.).
_EXCLUDE_WOMEN_RE = re.compile(
    r"\b(?:women'?s?|wih|whky|whea|w-hockey|women\s+ice\s+hockey|lady)\b",
    re.IGNORECASE,
)
_EXCLUDE_OTHER_SPORT_RE = re.compile(
    r"\b(?:field\s+hockey|basketball|mbb|wbb|soccer|baseball|softball|volleyball|"
    r"lacrosse|rowing|track\s*&\s*field|cross\s+country|swimming|diving|football|"
    r"tennis|golf|gymnastics|wrestling|rugby)\b",
    re.IGNORECASE,
)
_EXCLUDE_NON_HIGHLIGHT_RE = re.compile(
    r"\b(?:press\s+conference|presser|post[\s-]?game(?!\s+(?:recap|highlights?))|"
    r"pre[\s-]?game|head\s+coach|looks\s+to\b|media\s+availability|media\s+day|"
    r"interview|mic'?d\s+up|hall\s+of\s+fame|podcast|preview|hype\s+video|"
    r"intro\s+video|promo|senior\s+day\s+ceremony|commemorative|locker\s+room|"
    r"plays\s+of\s+the\s+week|this\s+week\s+in\s+hockey\s+east|sights\s*(?:&|and)\s*sounds|"
    r"hot\s+takes|coaches?\s+show|coach\s+.*\s+talks|full\s+game|full\s+replay|live\s+stream)\b",
    re.IGNORECASE,
)


def is_excluded_title(title: str) -> str | None:
    """Return exclusion reason if `title` is women's hockey, another sport, or non-highlight media."""
    if _EXCLUDE_WOMEN_RE.search(title):
        return "women_hockey"
    if _EXCLUDE_OTHER_SPORT_RE.search(title):
        return "other_sport"
    if _EXCLUDE_NON_HIGHLIGHT_RE.search(title):
        return "non_highlight"
    return None

# Positive signal patterns
_HIGHLIGHT_SIGNAL_RE = re.compile(
    r"\b(?:highlights?|condensed\s+game|game\s+recap|recap|goal\s+highlights?)\b",
    re.IGNORECASE,
)
_HOCKEY_SIGNAL_RE = re.compile(
    r"\b(?:hockey|mhky|mih|beanpot|hockey\s+east|ice\s+hockey)\b",
    re.IGNORECASE,
)
_NORTHEASTERN_RE = re.compile(r"\bnortheastern\b", re.IGNORECASE)


@dataclass
class GameRecord:
    date: str  # YYYY-MM-DD
    season: str
    opponent_raw: str
    opponent_canonical: str
    location: str
    outcome: str
    nu_goals: str
    opp_goals: str


@dataclass
class VideoItem:
    video_id: str
    title: str
    description: str
    published_at: str  # ISO-8601 timestamp or YYYY-MM-DD
    channel_title: str
    source: SourceFeed
    embeddable: bool | None = None
    duration_seconds: int | None = None


@dataclass
class MatchCandidate:
    game: GameRecord
    video: VideoItem
    score: int
    confidence: str  # "high" | "medium"
    matched_by: str  # "title_date+opponent" | "published_window+opponent"


def normalize_opponent_name(raw: str) -> str:
    """Normalize dirty opponent strings from northeastern_game_results.csv."""
    s = (raw or "").strip()
    # Remove leading rankings like "#1 ", "#11/10 ", "#20/RV ", "No. 9/9 ", "[10] "
    s = re.sub(r"^(?:no\.?\s*\d+(?:/(?:rv|\d+))?|#\d+(?:/(?:rv|\d+))?)\s+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^\[\d+\]\s*", "", s)
    s = re.sub(r"\s*\[\d+\]\s*", " ", s)
    # Remove trailing exhibition / tournament annotations
    s = re.sub(r"\s*\((?:exh\.?|championship\s+game)\)\s*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()

    low = s.lower()
    if low in _CSV_OPPONENT_EXACT:
        return _CSV_OPPONENT_EXACT[low]

    # Strip "University of " / "Univ. of " / "U. of " / trailing " University" or " College"
    stripped = re.sub(r"^(?:university|univ\.?|u\.?)\s+of\s+", "", low)
    if stripped in _CSV_OPPONENT_EXACT:
        return _CSV_OPPONENT_EXACT[stripped]
    stripped2 = re.sub(r"\s+(?:university|college)$", "", stripped)
    if stripped2 in _CSV_OPPONENT_EXACT:
        return _CSV_OPPONENT_EXACT[stripped2]

    # Handle "Massachusetts Lowell" vs "Massachusetts"
    if "lowell" in low:
        return "UMass Lowell"
    if low.startswith("umass"):
        return "Massachusetts"

    return s


def load_games(csv_path: Path) -> list[GameRecord]:
    games: list[GameRecord] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            d = (row.get("date") or "").strip()
            opp = (row.get("opponent") or "").strip()
            if not d or not opp:
                continue
            games.append(
                GameRecord(
                    date=d,
                    season=(row.get("season") or "").strip(),
                    opponent_raw=opp,
                    opponent_canonical=normalize_opponent_name(opp),
                    location=(row.get("location") or "").strip(),
                    outcome=(row.get("outcome") or "").strip(),
                    nu_goals=(row.get("nu_goals") or "").strip(),
                    opp_goals=(row.get("opp_goals") or "").strip(),
                )
            )
    return games


def _expand_year(y: int) -> int:
    if y < 100:
        return 2000 + y if y <= 79 else 1900 + y
    return y


def _safe_date(y: int, m: int, d: int) -> dt.date | None:
    try:
        y = _expand_year(y)
        if not (1995 <= y <= 2035):
            return None
        return dt.date(y, m, d)
    except ValueError:
        return None


def extract_dates_from_text(text: str) -> list[dt.date]:
    """Extract all plausible game dates from a video title or description."""
    if not text:
        return []
    found: list[dt.date] = []
    seen: set[dt.date] = set()

    def _add(cand: dt.date | None) -> None:
        if cand and cand not in seen:
            seen.add(cand)
            found.append(cand)

    # 1. ISO YYYY-MM-DD
    for m in re.finditer(r"\b((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})\b", text):
        _add(_safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3))))

    # 2. Month name: "Nov. 21, 2025", "Jan.11, 2022", "February 25th, 2023", "Oct  4, 2025"
    month_pat = "|".join(sorted(MONTH_MAP.keys(), key=len, reverse=True))
    for m in re.finditer(
        rf"\b({month_pat})(?:\.\s*|\s+)(\d{{1,2}})(?:st|nd|rd|th)?(?:\s*,?\s*|\s+)((?:19|20)\d{{2}})\b",
        text,
        flags=re.IGNORECASE,
    ):
        mon = MONTH_MAP[m.group(1).lower()]
        _add(_safe_date(int(m.group(3)), mon, int(m.group(2))))

    # 3. Numeric M/D/YYYY, M.D.YYYY, M-D-YYYY, M/D/YY, M.D.YY, M-D-YY
    for m in re.finditer(r"(?<!\d)(\d{1,2})([./-])(\d{1,2})\2(\d{2}|\d{4})(?!\d)", text):
        mon, day, yr = int(m.group(1)), int(m.group(3)), int(m.group(4))
        _add(_safe_date(yr, mon, day))

    return found


def parse_published_date(published_at: str) -> dt.date | None:
    if not published_at:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", published_at.strip())
    if not m:
        return None
    return _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _alias_matches_text(alias: str, text_lower: str) -> bool:
    """Match an opponent alias on word boundaries (avoiding 'UMass' matching 'UMass Lowell')."""
    if alias in ("umass", "massachusetts") and re.search(
        r"\b(?:umass|massachusetts)[\s-]+lowell\b", text_lower
    ):
        # Remove "umass lowell" / "massachusetts lowell" occurrences before checking plain UMass
        cleaned = re.sub(r"\b(?:umass|massachusetts)[\s-]+lowell\b", " ", text_lower)
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", cleaned))
    if alias == "minnesota" and re.search(r"\bminnesota[\s-]+duluth\b", text_lower):
        cleaned = re.sub(r"\bminnesota[\s-]+duluth\b", " ", text_lower)
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", cleaned))
    if alias == "michigan" and re.search(r"\b(?:michigan\s+state|western\s+michigan)\b", text_lower):
        cleaned = re.sub(r"\b(?:michigan\s+state|western\s+michigan)\b", " ", text_lower)
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", cleaned))
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", text_lower))


def opponent_mentioned_in_text(opponent_canonical: str, text: str) -> bool:
    """Check whether `opponent_canonical` (or one of its aliases) appears in `text`."""
    if not text:
        return False
    text_lower = text.lower()
    aliases = OPPONENT_ALIASES.get(opponent_canonical, (opponent_canonical.lower(),))
    for alias in aliases:
        # Short 2-letter acronyms (BU, BC, PC, DU) require exact uppercase or clear sports context
        # to avoid accidental hits inside random words/descriptions.
        if len(alias) <= 2:
            if re.search(rf"\b{re.escape(alias.upper())}\b", text):
                return True
        else:
            if _alias_matches_text(alias, text_lower):
                return True
    return False


def is_eligible_highlight_video(video: VideoItem) -> tuple[bool, str]:
    """Return (eligible, reason) filtering out women's hockey, other sports, and pressers."""
    title = video.title or ""
    desc = video.description or ""

    # 1. Hard negative filters on title (always enforced)
    excl = is_excluded_title(title)
    if excl:
        return False, excl

    # Reject very short teaser clips (< 25s) or full game broadcasts (> 45 min) when duration is known
    if video.duration_seconds is not None:
        if video.duration_seconds < 25:
            return False, "too_short"
        if video.duration_seconds > 2700:
            return False, "full_game_stream"

    # 2. Must involve Northeastern
    if not video.source.nu_channel:
        # Note: Do NOT match "Huskies" alone on non-NU channels because UConn is also the Huskies!
        if not (_NORTHEASTERN_RE.search(title) or _NORTHEASTERN_RE.search(desc[:400])):
            return False, "no_northeastern"

    # 3. Must be men's hockey context
    if not video.source.mens_hockey_only_playlist:
        if not (_HOCKEY_SIGNAL_RE.search(title) or _HOCKEY_SIGNAL_RE.search(desc[:300])):
            return False, "no_hockey_signal"

    # 4. Must have highlight/recap signal (unless inside Hockey East's dedicated Highlights playlist)
    if not video.source.highlights_only_playlist:
        has_hl = bool(_HIGHLIGHT_SIGNAL_RE.search(title)) or (
            video.source.mens_hockey_only_playlist and bool(_HIGHLIGHT_SIGNAL_RE.search(desc[:300]))
        )
        # Also accept title patterns like "Men's Hockey: Northeastern vs. Vermont (2/14/26)"
        # on dedicated men's hockey playlists if there's a vs/@/at matchup + date
        has_matchup_title = bool(
            video.source.mens_hockey_only_playlist
            and re.search(r"\b(?:vs\.?|at|@)\b", title, re.IGNORECASE)
            and bool(extract_dates_from_text(title))
        )
        if not (has_hl or has_matchup_title):
            return False, "no_highlight_signal"

    return True, "ok"


def match_video_to_game(
    video: VideoItem,
    games_by_date: dict[dt.date, list[GameRecord]],
) -> MatchCandidate | None:
    """Attempt to match a single eligible highlight video to a game in the CSV."""
    eligible, _ = is_eligible_highlight_video(video)
    if not eligible:
        return None

    title = video.title or ""
    title_and_desc = f"{title}\n{(video.description or '')[:500]}"
    title_dates = extract_dates_from_text(title)
    pub_date = parse_published_date(video.published_at)

    def _game_matches_opponent(game: GameRecord) -> bool:
        # If video is from an opponent's own channel (e.g. @BUAthletics), that channel
        # already identifies the opponent as Boston University even if the title says
        # "Highlights: Men's Ice Hockey vs. Northeastern (11/22/25)".
        if video.source.opponent_canonical and game.opponent_canonical == video.source.opponent_canonical:
            return True
        if opponent_mentioned_in_text(game.opponent_canonical, title):
            return True
        # Fall back to first 500 chars of description only if title explicitly has a date
        if title_dates and opponent_mentioned_in_text(game.opponent_canonical, title_and_desc):
            return True
        return False

    matched_game: GameRecord | None = None
    matched_by = ""
    confidence = "medium"

    # Strategy 1: Explicit date parsed from video title (exact date, then ±1 day tolerance)
    if title_dates:
        for td in title_dates:
            # Guard against bogus dates far from upload date (e.g., throwback anniversary videos)
            if pub_date and abs((pub_date - td).days) > 45:
                # Allow archived re-uploads only when opponent explicitly matches title
                pass
            for delta in (0, -1, 1):
                cand_date = td + dt.timedelta(days=delta)
                for g in games_by_date.get(cand_date, []):
                    if _game_matches_opponent(g):
                        matched_game = g
                        matched_by = "title_date+opponent" if delta == 0 else "title_date_fuzzy+opponent"
                        confidence = "high" if delta == 0 else "medium"
                        break
                if matched_game:
                    break
            if matched_game:
                break

    # Strategy 2: No explicit date in title -> match via publishedAt window [game_date, game_date + 4 days]
    if not matched_game and pub_date:
        window_matches: list[GameRecord] = []
        for offset in range(0, 5):
            cand_date = pub_date - dt.timedelta(days=offset)
            for g in games_by_date.get(cand_date, []):
                if _game_matches_opponent(g):
                    window_matches.append(g)
        if len(window_matches) == 1:
            matched_game = window_matches[0]
            matched_by = "published_window+opponent"
            confidence = "high" if (pub_date - dt.date.fromisoformat(matched_game.date)).days <= 2 else "medium"

    if not matched_game:
        return None

    # Compute candidate ranking score
    score = video.source.priority
    if re.search(r"\bhighlights?\b", title, re.IGNORECASE):
        score += 10
    elif re.search(r"\brecap\b", title, re.IGNORECASE):
        score += 3
    if matched_by == "title_date+opponent":
        score += 8
    elif matched_by == "published_window+opponent":
        score += 4
    if video.embeddable is False:
        score -= 15

    return MatchCandidate(
        game=matched_game,
        video=video,
        score=score,
        confidence=confidence,
        matched_by=matched_by,
    )


def parse_iso8601_duration(duration: str) -> int | None:
    """Parse YouTube ISO-8601 duration strings like PT4M32S into total seconds."""
    if not duration:
        return None
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", duration.strip())
    if not m:
        return None
    hours = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = int(m.group(3) or 0)
    return hours * 3600 + mins * 60 + secs


def _http_get(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_source_rss(source: SourceFeed) -> list[VideoItem]:
    """Fetch latest ~15 videos from YouTube's official public Atom RSS feed."""
    if source.playlist_id:
        url = f"{YOUTUBE_RSS_BASE}?playlist_id={urllib.parse.quote(source.playlist_id)}"
    else:
        url = f"{YOUTUBE_RSS_BASE}?channel_id={urllib.parse.quote(source.channel_id)}"

    raw = _http_get(url)
    root = ET.fromstring(raw)
    channel_title = (root.findtext("atom:title", default="", namespaces=ATOM_NS) or source.label).strip()
    items: list[VideoItem] = []

    for entry in root.findall("atom:entry", ATOM_NS):
        vid = (entry.findtext("yt:videoId", default="", namespaces=ATOM_NS) or "").strip()
        title = (entry.findtext("atom:title", default="", namespaces=ATOM_NS) or "").strip()
        published = (entry.findtext("atom:published", default="", namespaces=ATOM_NS) or "").strip()
        author = (entry.findtext("atom:author/atom:name", default="", namespaces=ATOM_NS) or "").strip()
        desc = (
            entry.findtext("media:group/media:description", default="", namespaces=ATOM_NS) or ""
        ).strip()
        if not vid or not title:
            continue
        items.append(
            VideoItem(
                video_id=vid,
                title=title,
                description=desc,
                published_at=published,
                channel_title=author or channel_title,
                source=source,
            )
        )
    return items


def _uploads_playlist_id(channel_id: str) -> str:
    if channel_id.startswith("UC"):
        return "UU" + channel_id[2:]
    return channel_id


def fetch_source_api(
    source: SourceFeed,
    api_key: str,
    *,
    max_pages: int,
    since_date: dt.date | None,
    quota_counter: dict[str, int],
) -> list[VideoItem]:
    """Fetch videos via official YouTube Data API v3 `playlistItems.list` (1 unit/call)."""
    pid = source.playlist_id or _uploads_playlist_id(source.channel_id)
    items: list[VideoItem] = []
    page_token: str | None = None

    for _ in range(max_pages):
        params = {
            "part": "snippet,contentDetails",
            "playlistId": pid,
            "maxResults": "50",
            "key": api_key,
        }
        if page_token:
            params["pageToken"] = page_token
        url = f"{YOUTUBE_API_BASE}/playlistItems?{urllib.parse.urlencode(params)}"
        raw = _http_get(url)
        quota_counter["units"] += 1
        data = json.loads(raw.decode("utf-8"))

        reached_cutoff = False
        for entry in data.get("items", []):
            snip = entry.get("snippet") or {}
            cdet = entry.get("contentDetails") or {}
            vid = (cdet.get("videoId") or snip.get("resourceId", {}).get("videoId") or "").strip()
            title = (snip.get("title") or "").strip()
            if not vid or not title or title in ("Private video", "Deleted video"):
                continue
            published = (cdet.get("videoPublishedAt") or snip.get("publishedAt") or "").strip()
            pub_d = parse_published_date(published)
            if since_date and pub_d and pub_d < since_date:
                reached_cutoff = True
                continue
            items.append(
                VideoItem(
                    video_id=vid,
                    title=title,
                    description=(snip.get("description") or "").strip(),
                    published_at=published,
                    channel_title=(snip.get("videoOwnerChannelTitle") or snip.get("channelTitle") or source.label).strip(),
                    source=source,
                )
            )

        page_token = data.get("nextPageToken")
        # Channel uploads playlists (UU...) are strictly reverse-chronological, so we can stop early
        # on incremental runs. Curated playlists (PL...) may have custom order, so only stop if
        # not a curated PL playlist or if we already hit the page cap.
        if not page_token or (reached_cutoff and not source.playlist_id):
            break

    return items


def enrich_videos_metadata_api(
    video_ids: list[str],
    api_key: str,
    quota_counter: dict[str, int],
) -> dict[str, dict[str, Any]]:
    """Batch-fetch status.embeddable and contentDetails.duration via `videos.list` (1 unit / 50 videos)."""
    out: dict[str, dict[str, Any]] = {}
    unique_ids = list(dict.fromkeys(v for v in video_ids if v))
    for i in range(0, len(unique_ids), 50):
        batch = unique_ids[i : i + 50]
        params = {
            "part": "status,contentDetails",
            "id": ",".join(batch),
            "key": api_key,
        }
        url = f"{YOUTUBE_API_BASE}/videos?{urllib.parse.urlencode(params)}"
        raw = _http_get(url)
        quota_counter["units"] += 1
        data = json.loads(raw.decode("utf-8"))
        for item in data.get("items", []):
            vid = item.get("id")
            if not vid:
                continue
            status = item.get("status") or {}
            cdet = item.get("contentDetails") or {}
            out[vid] = {
                "available": status.get("privacyStatus") in ("public", "unlisted"),
                "embeddable": bool(status.get("embeddable", True)),
                "duration_seconds": parse_iso8601_duration(cdet.get("duration", "")),
            }
    return out


def build_manifest(
    games: list[GameRecord],
    existing_manifest: dict[str, Any] | None,
    candidates: list[MatchCandidate],
    *,
    mode: str,
    overwrite_curated: bool = False,
) -> dict[str, Any]:
    """Merge curated Beanpot seeds, existing entries, and newly matched candidates."""
    games_by_date_str = {g.date: g for g in games}
    merged: dict[str, dict[str, Any]] = {}

    # 1. Start with existing manifest entries (preserves prior backfills on incremental runs,
    #    while pruning any non-curated entries that violate updated negative title filters)
    if existing_manifest and isinstance(existing_manifest.get("games"), dict):
        for date_str, rec in existing_manifest["games"].items():
            if not (isinstance(rec, dict) and rec.get("video_id")):
                continue
            if not rec.get("curated") and is_excluded_title(str(rec.get("video_title") or "")):
                continue
            merged[date_str] = dict(rec)

    # 2. Ensure curated Beanpot seeds are always present
    for date_str, seed in CURATED_BEANPOT_SEEDS.items():
        if date_str not in merged or not merged[date_str].get("curated"):
            g = games_by_date_str.get(date_str)
            merged[date_str] = {
                "video_id": seed["video_id"],
                "video_url": seed["video_url"],
                "video_title": seed["video_title"],
                "channel": "Curated Beanpot Archive",
                "source_key": "curated_beanpot",
                "opponent": g.opponent_canonical if g else "",
                "season": g.season if g else "",
                "embeddable": True,
                "confidence": "curated",
                "matched_by": "curated_seed",
                "score": 1000,
                "curated": True,
            }

    # 3. Group newly discovered candidates by game date and pick highest-scoring candidate
    best_by_date: dict[str, MatchCandidate] = {}
    for cand in candidates:
        d = cand.game.date
        prev = best_by_date.get(d)
        if prev is None or cand.score > prev.score:
            best_by_date[d] = cand

    for date_str, cand in best_by_date.items():
        existing = merged.get(date_str)
        if existing and existing.get("curated") and not overwrite_curated:
            continue
        if existing and int(existing.get("score", 0) or 0) > cand.score:
            continue

        merged[date_str] = {
            "video_id": cand.video.video_id,
            "video_url": f"https://www.youtube.com/watch?v={cand.video.video_id}",
            "video_title": cand.video.title,
            "channel": cand.video.channel_title,
            "channel_handle": cand.video.source.channel_handle,
            "source_key": cand.video.source.key,
            "published_at": cand.video.published_at,
            "opponent": cand.game.opponent_canonical,
            "season": cand.game.season,
            "embeddable": cand.video.embeddable if cand.video.embeddable is not None else True,
            "duration_seconds": cand.video.duration_seconds,
            "confidence": cand.confidence,
            "matched_by": cand.matched_by,
            "score": cand.score,
            "curated": False,
        }

    # Sort newest game first for clean diffs
    sorted_games = dict(sorted(merged.items(), key=lambda kv: kv[0], reverse=True))

    games_since_2013 = [g for g in games if g.date >= "2013-01-01"]
    matched_since_2013 = sum(1 for g in games_since_2013 if g.date in sorted_games)

    unchanged = (
        isinstance(existing_manifest, dict)
        and existing_manifest.get("games") == sorted_games
        and bool(existing_manifest.get("generated_at"))
    )
    gen_at = (
        existing_manifest["generated_at"]
        if unchanged
        else dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    return {
        "schema_version": 1,
        "generated_at": gen_at,
        "last_run_mode": existing_manifest.get("last_run_mode", mode) if unchanged else mode,
        "stats": {
            "total_indexed_games": len(sorted_games),
            "curated_games": sum(1 for v in sorted_games.values() if v.get("curated")),
            "auto_matched_games": sum(1 for v in sorted_games.values() if not v.get("curated")),
            "games_since_2013_total": len(games_since_2013),
            "games_since_2013_matched": matched_since_2013,
            "games_since_2013_coverage_pct": round(
                100.0 * matched_since_2013 / len(games_since_2013), 1
            )
            if games_since_2013
            else 0.0,
        },
        "games": sorted_games,
    }


def print_coverage_report(manifest: dict[str, Any], games: list[GameRecord]) -> None:
    indexed = manifest.get("games", {})
    stats = manifest.get("stats", {})
    print("\n=== YouTube Highlights Coverage Report ===")
    print(
        f"Total indexed games : {stats.get('total_indexed_games', 0)} "
        f"(curated: {stats.get('curated_games', 0)}, auto: {stats.get('auto_matched_games', 0)})"
    )
    print(
        f"2013–present coverage: {stats.get('games_since_2013_matched', 0)}/"
        f"{stats.get('games_since_2013_total', 0)} "
        f"({stats.get('games_since_2013_coverage_pct', 0.0)}%)"
    )

    by_season_total: dict[str, int] = {}
    by_season_hit: dict[str, int] = {}
    for g in games:
        if g.date < "2012-10-01":
            continue
        by_season_total[g.season] = by_season_total.get(g.season, 0) + 1
        if g.date in indexed:
            by_season_hit[g.season] = by_season_hit.get(g.season, 0) + 1

    print("\nBy season (2012-13+):")
    for season in sorted(by_season_total.keys(), reverse=True):
        tot = by_season_total[season]
        hit = by_season_hit.get(season, 0)
        pct = 100.0 * hit / tot if tot else 0.0
        print(f"  {season}: {hit:2d}/{tot:2d} ({pct:5.1f}%)")

    recent_auto = [
        (d, rec)
        for d, rec in indexed.items()
        if not rec.get("curated")
    ][:12]
    if recent_auto:
        print("\nSample auto-matched games:")
        for d, rec in recent_auto:
            print(
                f"  {d} vs {rec.get('opponent', '?'):18s} | {rec['video_id']} | "
                f"{rec.get('channel_handle', '')} | {rec['video_title']}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Index official YouTube highlight videos for NU Men's Hockey.")
    parser.add_argument("--games-csv", type=Path, default=DEFAULT_GAMES_CSV)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_JSON)
    parser.add_argument(
        "--mode",
        choices=("auto", "api", "rss"),
        default="auto",
        help="Fetch mode: official YouTube Data API v3 (`api`), public Atom RSS (`rss`), or `auto`.",
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="(API mode) Paginate through full playlist history instead of incremental recent window.",
    )
    parser.add_argument(
        "--since-days",
        type=int,
        default=30,
        help="(API incremental mode) Only keep videos published within the last N days (default: 30).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="(API mode) Override max pages (50 videos/page) per source feed.",
    )
    parser.add_argument(
        "--sources",
        type=str,
        default="",
        help="Optional comma-separated subset of source keys (e.g. gonu_mhky_playlist,hockeyeast_highlights).",
    )
    parser.add_argument(
        "--skip-video-details",
        action="store_true",
        help="(API mode) Skip `videos.list` enrichment for embeddable/duration.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Do not write output JSON file.")
    parser.add_argument("--overwrite-curated", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    api_key = (os.environ.get("YOUTUBE_API_KEY") or "").strip()
    mode = args.mode
    if mode == "auto":
        mode = "api" if api_key else "rss"
    if mode == "api" and not api_key:
        print("ERROR: --mode api requires YOUTUBE_API_KEY in the environment.", file=sys.stderr)
        return 2

    games = load_games(args.games_csv)
    games_by_date: dict[dt.date, list[GameRecord]] = {}
    for g in games:
        try:
            d = dt.date.fromisoformat(g.date)
            games_by_date.setdefault(d, []).append(g)
        except ValueError:
            continue

    existing_manifest: dict[str, Any] | None = None
    if args.output.is_file():
        try:
            existing_manifest = json.loads(args.output.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"WARNING: Could not parse existing {args.output}: {exc}", file=sys.stderr)

    selected_keys = {k.strip() for k in args.sources.split(",") if k.strip()}
    sources = [s for s in CURATED_SOURCES if not selected_keys or s.key in selected_keys]

    quota_counter = {"units": 0}
    since_date = None if args.backfill else (dt.date.today() - dt.timedelta(days=max(1, args.since_days)))

    print(f"Mode: {mode.upper()} | Games loaded: {len(games)} | Sources: {len(sources)}")
    all_videos: list[VideoItem] = []

    for src in sources:
        try:
            if mode == "api":
                mp = args.max_pages if args.max_pages is not None else (
                    src.backfill_max_pages if args.backfill else 2
                )
                vids = fetch_source_api(
                    src,
                    api_key,
                    max_pages=mp,
                    since_date=since_date,
                    quota_counter=quota_counter,
                )
            else:
                vids = fetch_source_rss(src)
            all_videos.extend(vids)
            if args.verbose:
                print(f"  [{src.key}] fetched {len(vids)} videos")
        except (urllib.error.URLError, urllib.error.HTTPError, ET.ParseError, TimeoutError, json.JSONDecodeError) as exc:
            print(f"  WARNING: [{src.key}] fetch failed: {exc}", file=sys.stderr)

    # First-pass match
    candidates: list[MatchCandidate] = []
    for vid in all_videos:
        cand = match_video_to_game(vid, games_by_date)
        if cand:
            candidates.append(cand)

    # Optional API metadata enrichment (embeddable + duration) ONLY for matched videos (very cheap!)
    if mode == "api" and not args.skip_video_details and candidates:
        try:
            meta = enrich_videos_metadata_api(
                [c.video.video_id for c in candidates],
                api_key,
                quota_counter,
            )
            filtered: list[MatchCandidate] = []
            for c in candidates:
                m = meta.get(c.video.video_id)
                if m:
                    if not m["available"]:
                        continue
                    c.video.embeddable = m["embeddable"]
                    c.video.duration_seconds = m["duration_seconds"]
                    # Re-check duration bounds & embeddable penalty
                    ok, _ = is_eligible_highlight_video(c.video)
                    if not ok:
                        continue
                    if c.video.embeddable is False:
                        c.score -= 15
                filtered.append(c)
            candidates = filtered
        except Exception as exc:
            print(f"  WARNING: videos.list enrichment failed: {exc}", file=sys.stderr)

    print(
        f"Fetched {len(all_videos)} videos -> {len(candidates)} matched candidates"
        + (f" (YouTube API quota used: {quota_counter['units']} units)" if mode == "api" else "")
    )

    manifest = build_manifest(
        games,
        existing_manifest,
        candidates,
        mode=mode,
        overwrite_curated=args.overwrite_curated,
    )
    print_coverage_report(manifest, games)

    if args.dry_run:
        print("\n[dry-run] Skipping write to", args.output)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"\nWrote manifest to {args.output}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
