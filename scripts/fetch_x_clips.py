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
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GAMES_CSV = REPO_ROOT / "northeastern_game_results.csv"
DEFAULT_GOALS_CSV = REPO_ROOT / "northeastern_goal_events.csv"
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
    r"\b(?:women'?s?|whky|whea|wih|gonuwhockey|lady)\b",
    re.IGNORECASE,
)
_EXCLUDE_ANNOUNCEMENT_RE = re.compile(
    r"\b(?:spectators|vaccination|booster|tickets?|parking|merch|giveaway|auction|podcast|presser|press\s+conference)\b",
    re.IGNORECASE,
)
_GOAL_SIGNAL_RE = re.compile(
    r"\b(?:goal|scores?|scored|ppg|shg|gwg|ot\s+winner|power\s+play|short[\s-]?handed|"
    r"empty\s+net|hat\s+trick|ties\s+it|takes\s+the\s+lead|on\s+the\s+board)\b",
    re.IGNORECASE,
)
_SAVE_SIGNAL_RE = re.compile(
    r"\b(?:save|saves|robbery|robbed|pad\s+save|glove\s+save|shutout|denies|stops?)\b",
    re.IGNORECASE,
)
_HIGHLIGHT_SIGNAL_RE = re.compile(
    r"\b(?:highlights?|recap|condensed|re-?watch)\b",
    re.IGNORECASE,
)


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
                if isinstance(item, dict) and str(item.get("type", "")).lower() in ("video", "animated_gif"):
                    return True
        elif isinstance(val, dict) and val:
            return True
    if raw.get("video_url") or raw.get("has_video"):
        return True
    # Bright Data profile-level posts sometimes omit media arrays; accept if post has video URL in external_url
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
    return ""


def normalize_brightdata_records(raw_records: list[dict[str, Any]]) -> list[XPost]:
    """Flatten both Post records and Profile-with-posts records into XPost objects."""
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

        handle = str(
            rec.get("user_posted")
            or rec.get("author_handle")
            or _extract_handle_from_url(post_url)
            or fallback_handle
        ).lstrip("@")
        if not post_url:
            post_url = f"https://x.com/{handle or 'i'}/status/{post_id}"
        else:
            post_url = post_url.replace("https://twitter.com/", "https://x.com/")

        text = str(rec.get("description") or rec.get("text") or rec.get("full_text") or "").strip()
        date_posted = str(rec.get("date_posted") or rec.get("created_at") or "").strip()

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
                likes=_num(rec.get("likes")),
                views=_num(rec.get("views")),
            )
        )

    for item in raw_records:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("posts"), list):
            prof_url = str(item.get("url") or "").strip()
            m_prof = re.search(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)(?:[/?#]|$)", prof_url, re.IGNORECASE)
            raw_id = str(item.get("id") or "").lstrip("@")
            prof_handle = (
                m_prof.group(1)
                if m_prof
                else ("" if raw_id.isdigit() else raw_id)
            )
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


def match_posts_to_games_and_goals(
    posts: list[XPost],
    games_by_date: dict[dt.date, list[dict[str, str]]],
    goals_by_date: dict[str, list[GoalEvent]],
    *,
    require_video: bool = True,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Match X posts to games and individual goal rows.

    Returns:
      - game_clips: {date_str: [clip_dict, ...]}
      - goal_clips: {"YYYY-MM-DD|period|time|scorer": clip_dict}
    """
    game_clips: dict[str, list[dict[str, Any]]] = {}
    goal_clips: dict[str, dict[str, Any]] = {}

    for post in posts:
        if require_video and not post.has_video:
            continue
        if _EXCLUDE_WOMEN_RE.search(post.text) or _EXCLUDE_ANNOUNCEMENT_RE.search(post.text):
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
        is_goal = bool(_GOAL_SIGNAL_RE.search(post.text))
        is_save = bool(_SAVE_SIGNAL_RE.search(post.text))
        is_hl = bool(_HIGHLIGHT_SIGNAL_RE.search(post.text))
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

        # Try matching to a specific Northeastern goal row in northeastern_goal_events.csv
        if is_goal:
            nu_goals = [g for g in goals_by_date.get(game_date_str, []) if g.team == "Northeastern"]
            best_goal: GoalEvent | None = None
            best_score = 0
            text_low = post.text.lower()

            for g in nu_goals:
                score = 0
                last = _scorer_last_name(g.scorer)
                if last and len(last) >= 3 and re.search(rf"\b{re.escape(last.lower())}\b", text_low):
                    score += 10
                if g.scorer and g.scorer.lower() in text_low:
                    score += 5
                if g.nu_score_after is not None and g.opp_score_after is not None:
                    sc1 = f"{g.nu_score_after}-{g.opp_score_after}"
                    sc2 = f"{g.opp_score_after}-{g.nu_score_after}"
                    if sc1 in post.text or sc2 in post.text:
                        score += 4
                if g.period and re.search(rf"\b{re.escape(g.period.lower())}\b", text_low):
                    score += 2
                if score >= 10 and score > best_score:
                    best_score = score
                    best_goal = g

            if best_goal:
                goal_key = f"{best_goal.date}|{best_goal.period}|{best_goal.time}|{best_goal.scorer}"
                clip_entry["matched_scorer"] = best_goal.scorer
                clip_entry["matched_period"] = best_goal.period
                clip_entry["matched_time"] = best_goal.time
                prev = goal_clips.get(goal_key)
                if prev is None or clip_entry["priority"] > prev.get("priority", 0):
                    goal_clips[goal_key] = clip_entry

        game_clips.setdefault(game_date_str, []).append(clip_entry)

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


_X_STATUS_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/status/(\d{5,25})",
    re.IGNORECASE,
)


def extract_x_status_urls_from_serp(serp_payload: Any, allowed_handles: set[str] | None = None) -> list[str]:
    """Extract canonical https://x.com/<user>/status/<id> URLs from Bright Data SERP JSON."""
    urls: list[str] = []
    seen: set[str] = set()

    def _walk(obj: Any) -> None:
        if isinstance(obj, str):
            for m in _X_STATUS_URL_RE.finditer(obj):
                handle, sid = m.group(1), m.group(2)
                if allowed_handles and handle.lower() not in allowed_handles:
                    continue
                canon = f"https://x.com/{handle}/status/{sid}"
                if canon not in seen:
                    seen.add(canon)
                    urls.append(canon)
        elif isinstance(obj, dict):
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(serp_payload)
    return urls


def detect_serp_zone(api_key: str, explicit_zone: str | None = None) -> str:
    """Return explicit SERP zone or auto-detect an active `serp` zone on the Bright Data account."""
    if explicit_zone and explicit_zone.strip():
        return explicit_zone.strip()
    zones = _brightdata_request("GET", "https://api.brightdata.com/zone/get_active_zones", api_key, timeout=30)
    if isinstance(zones, list):
        for z in zones:
            if isinstance(z, dict) and str(z.get("type", "")).lower() == "serp" and z.get("name"):
                return str(z["name"])
        for z in zones:
            if isinstance(z, dict) and "serp" in str(z.get("name", "")).lower():
                return str(z["name"])
    raise RuntimeError(
        "No active Bright Data SERP zone found. Create a SERP API zone in Bright Data "
        "(or pass --serp-zone / set BRIGHTDATA_SERP_ZONE)."
    )


def fetch_brightdata_serp_and_posts(
    api_key: str,
    games_by_date: dict[dt.date, list[dict[str, str]]],
    *,
    serp_zone: str | None,
    season: str | None,
    since_days: int | None,
    max_windows: int,
) -> list[dict[str, Any]]:
    """Step 1: Discover X post URLs via Bright Data SERP API. Step 2: Scrape via Posts Collect by URL."""
    zone = detect_serp_zone(api_key, serp_zone)
    print(f"Using Bright Data SERP zone: {zone}")

    today = dt.date.today()
    cutoff = (today - dt.timedelta(days=since_days)) if since_days else None
    target_dates: list[dt.date] = []
    for g_date in sorted(games_by_date.keys(), reverse=True):
        if cutoff and g_date < cutoff:
            continue
        rows = games_by_date[g_date]
        if season and not any(r.get("season") == season for r in rows):
            continue
        target_dates.append(g_date)
        if len(target_dates) >= max_windows:
            break

    if not target_dates:
        return []

    allowed_handles = {acc.handle.lower() for acc in CURATED_X_ACCOUNTS}
    discovered_urls: list[str] = []
    seen_urls: set[str] = set()

    for g_date in target_dates:
        after_d = (g_date - dt.timedelta(days=1)).isoformat()
        before_d = (g_date + dt.timedelta(days=2)).isoformat()
        q = (
            f"(site:x.com/GoNUmhockey/status OR site:x.com/hockey_east/status) "
            f"after:{after_d} before:{before_d}"
        )
        google_url = f"https://www.google.com/search?{urllib.parse.urlencode({'q': q, 'num': '20', 'brd_json': 'parsed_light'})}"
        payload = {
            "zone": zone,
            "url": google_url,
            "format": "raw",
            "data_format": "parsed_light",
        }
        try:
            serp_res = _brightdata_request("POST", "https://api.brightdata.com/request", api_key, payload=payload, timeout=60)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")[:300]
            print(f"  WARNING: SERP query failed for {g_date} (HTTP {exc.code}): {err_body}", file=sys.stderr)
            continue

        found = extract_x_status_urls_from_serp(serp_res, allowed_handles=allowed_handles)
        for u in found:
            if u not in seen_urls:
                seen_urls.add(u)
                discovered_urls.append(u)

    print(f"SERP discovered {len(discovered_urls)} X status URLs across {len(target_dates)} game windows")
    if not discovered_urls:
        return []

    trigger_url = f"{BRIGHTDATA_API_BASE}/trigger?dataset_id={DATASET_X_POSTS}&format=json&include_errors=true"
    post_inputs = [{"url": u} for u in discovered_urls]
    res = _brightdata_request("POST", trigger_url, api_key, payload=post_inputs)
    if isinstance(res, list):
        return res
    snapshot_id = (res or {}).get("snapshot_id")
    if not snapshot_id:
        raise RuntimeError(f"Unexpected Bright Data Posts trigger response: {res}")
    print(f"Triggered Bright Data Posts Collect-by-URL snapshot {snapshot_id} ({len(post_inputs)} URLs); polling...")
    return poll_and_download_snapshot(snapshot_id, api_key, timeout_sec=600)


def load_snapshot_file(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        return data if isinstance(data, list) else []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def merge_moment_clips(
    existing: dict[str, Any] | None,
    new_game_clips: dict[str, list[dict[str, Any]]],
    new_goal_clips: dict[str, dict[str, Any]],
    *,
    mode: str,
) -> dict[str, Any]:
    merged_games: dict[str, list[dict[str, Any]]] = {}
    if existing and isinstance(existing.get("games"), dict):
        for d_str, lst in existing["games"].items():
            if isinstance(lst, list):
                clean_lst = [
                    c for c in lst
                    if isinstance(c, dict)
                    and c.get("post_id")
                    and not _EXCLUDE_ANNOUNCEMENT_RE.search(str(c.get("text") or ""))
                    and (
                        _GOAL_SIGNAL_RE.search(str(c.get("text") or ""))
                        or _SAVE_SIGNAL_RE.search(str(c.get("text") or ""))
                        or _HIGHLIGHT_SIGNAL_RE.search(str(c.get("text") or ""))
                    )
                ]
                if clean_lst:
                    merged_games[d_str] = clean_lst

    for d_str, lst in new_game_clips.items():
        by_id = {c["post_id"]: c for c in merged_games.get(d_str, []) if c.get("post_id")}
        for c in lst:
            by_id[c["post_id"]] = c
        merged_list = list(by_id.values())
        merged_list.sort(key=lambda c: (c.get("priority", 0), c.get("likes", 0)), reverse=True)
        merged_games[d_str] = merged_list

    merged_goals: dict[str, dict[str, Any]] = {}
    if existing and isinstance(existing.get("goals"), dict):
        for k, v in existing["goals"].items():
            if isinstance(v, dict) and v.get("clip_url") and not _EXCLUDE_ANNOUNCEMENT_RE.search(str(v.get("text") or "")):
                merged_goals[k] = dict(v)
    merged_goals.update(new_goal_clips)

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
    parser = argparse.ArgumentParser(description="Index X/Twitter highlight & goal clips via Bright Data.")
    parser.add_argument("--mode", choices=("profile", "discover", "serp", "file"), default="profile")
    parser.add_argument("--games-csv", type=Path, default=DEFAULT_GAMES_CSV)
    parser.add_argument("--goals-csv", type=Path, default=DEFAULT_GOALS_CSV)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_JSON)
    parser.add_argument("--input-file", type=Path, default=None, help="Snapshot JSON/NDJSON file for --mode file")
    parser.add_argument("--serp-zone", type=str, default=None, help="Bright Data SERP API zone name (auto-detected if omitted)")
    parser.add_argument("--season", type=str, default=None, help="(discover/serp mode) Filter to season e.g. 2025-26")
    parser.add_argument("--since-days", type=int, default=None, help="(discover/serp mode) Only recent N days")
    parser.add_argument("--max-windows", type=int, default=45, help="(discover/serp mode) Max game windows per run")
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
    else:
        api_key = (os.environ.get("BRIGHTDATA_API_KEY") or "").strip()
        if not api_key:
            print("ERROR: BRIGHTDATA_API_KEY is not set in the environment.", file=sys.stderr)
            return 2
        try:
            if args.mode == "profile":
                raw_records = fetch_brightdata_profiles(api_key, CURATED_X_ACCOUNTS)
            elif args.mode == "serp":
                raw_records = fetch_brightdata_serp_and_posts(
                    api_key,
                    games_by_date,
                    serp_zone=args.serp_zone or os.environ.get("BRIGHTDATA_SERP_ZONE"),
                    season=args.season,
                    since_days=args.since_days,
                    max_windows=args.max_windows,
                )
            else:
                raw_records = fetch_brightdata_discover(
                    api_key,
                    games_by_date,
                    season=args.season,
                    since_days=args.since_days,
                    max_windows=args.max_windows,
                )
        except (urllib.error.HTTPError, RuntimeError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                err_body = exc.read().decode("utf-8", errors="ignore")[:500]
                print(f"Bright Data HTTP {exc.code}: {err_body}", file=sys.stderr)
            else:
                print(f"Bright Data error: {exc}", file=sys.stderr)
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
