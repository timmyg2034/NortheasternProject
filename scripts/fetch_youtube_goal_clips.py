#!/usr/bin/env python3
"""YouTube Goal Clip Timestamp Extractor for Northeastern Men's Ice Hockey.

Uses Gemini's native YouTube video understanding (visual scorebug, jerseys,
lower-third graphics, and broadcast commentary) to locate exact timestamps for
Northeastern goals inside full-game YouTube highlight videos indexed in
`backend/game_highlights.json`.

Writes matched goal clips to `backend/youtube_goal_clips.json` so they fill in
goals that do not already have an X/Twitter clip in `backend/moment_clips.json`.

Usage examples:
  python3 scripts/fetch_youtube_goal_clips.py --dry-run --backfill
  GEMINI_API_KEY=... python3 scripts/fetch_youtube_goal_clips.py --since-days 21
  GEMINI_API_KEY=... python3 scripts/fetch_youtube_goal_clips.py --backfill --max-games 30
  GEMINI_API_KEY=... python3 scripts/fetch_youtube_goal_clips.py --season 2025-26,2024-25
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
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GAMES_CSV = REPO_ROOT / "northeastern_game_results.csv"
DEFAULT_GOALS_CSV = REPO_ROOT / "northeastern_goal_events.csv"
DEFAULT_ROSTERS_CSV = REPO_ROOT / "northeastern_rosters.csv"
DEFAULT_HIGHLIGHTS_JSON = REPO_ROOT / "backend" / "game_highlights.json"
DEFAULT_MOMENT_CLIPS_JSON = REPO_ROOT / "backend" / "moment_clips.json"
DEFAULT_OUTPUT_JSON = REPO_ROOT / "backend" / "youtube_goal_clips.json"

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_MODEL = os.getenv("GEMINI_VIDEO_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
USER_AGENT = "NortheasternHockeyStats/1.0 (+https://northeasternhockeystats.com)"


class FatalGeminiError(RuntimeError):
    """Raised on fatal API key / model errors so we abort instead of recording per-game errors."""

CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "goals": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "goal_index": {"type": "INTEGER"},
                    "found": {"type": "BOOLEAN"},
                    "start_time": {"type": "STRING"},
                    "end_time": {"type": "STRING"},
                    "confidence": {
                        "type": "STRING",
                        "enum": ["high", "medium", "low"],
                    },
                    "evidence": {"type": "STRING"},
                },
                "required": [
                    "goal_index",
                    "found",
                    "start_time",
                    "end_time",
                    "confidence",
                    "evidence",
                ],
            },
        }
    },
    "required": ["goals"],
}


def parse_timestamp_to_seconds(val: Any) -> int | None:
    """Parse 'MM:SS', 'H:MM:SS', or numeric seconds into integer seconds."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val).strip()
    if not s:
        return None
    m = re.match(r"^(?:(\d+):)?(\d{1,2}):(\d{2})(?:\.\d+)?$", s)
    if m:
        hrs = int(m.group(1) or 0)
        mins = int(m.group(2))
        secs = int(m.group(3))
        if secs < 60 and (hrs == 0 or mins < 60):
            return hrs * 3600 + mins * 60 + secs
        return None
    if re.match(r"^\d+s?$", s, re.IGNORECASE):
        return int(s.rstrip("sS"))
    return None


def _is_northeastern_team(team: str) -> bool:
    low = (team or "").strip().lower()
    return "northeastern" in low or low in ("nu", "neu", "huskies")


def make_goal_key(date_str: str, period: str, time_str: str, scorer: str) -> str:
    return f"{date_str.strip()}|{period.strip()}|{time_str.strip()}|{scorer.strip()}"


def load_games(games_csv: Path) -> dict[str, dict[str, str]]:
    games: dict[str, dict[str, str]] = {}
    if not games_csv.is_file():
        return games
    with games_csv.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            d = (row.get("date") or "").strip()
            if d:
                games[d] = row
    return games


def load_nu_goals_by_date(goals_csv: Path) -> dict[str, list[dict[str, str]]]:
    by_date: dict[str, list[dict[str, str]]] = {}
    if not goals_csv.is_file():
        return by_date
    with goals_csv.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if not _is_northeastern_team(row.get("team", "")):
                continue
            d = (row.get("date") or "").strip()
            if not d:
                continue
            by_date.setdefault(d, []).append(row)
    return by_date


def load_roster_jerseys(rosters_csv: Path) -> dict[tuple[str, str], str]:
    """Return (season, player_name_lower) -> jersey_number string."""
    jerseys: dict[tuple[str, str], str] = {}
    if not rosters_csv.is_file():
        return jerseys
    with rosters_csv.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            season = (row.get("season") or "").strip()
            name = (row.get("player_name") or "").strip().lower()
            num = (row.get("jersey_number") or "").strip()
            if season and name and num:
                jerseys[(season, name)] = num
    return jerseys


def load_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def build_gemini_prompt(
    date_str: str,
    game_row: dict[str, str],
    highlight: dict[str, Any],
    nu_goals: list[dict[str, str]],
    jerseys: dict[tuple[str, str], str],
) -> str:
    season = (game_row.get("season") or highlight.get("season") or "").strip()
    opponent = (game_row.get("opponent") or highlight.get("opponent") or "Opponent").strip()
    nu_score = (game_row.get("nu_goals") or "").strip()
    opp_score = (game_row.get("opp_goals") or "").strip()
    duration = highlight.get("duration_seconds")
    dur_note = f"Video length: {int(duration)} seconds.\n" if isinstance(duration, (int, float)) and duration > 0 else ""

    lines = [
        "You are an expert NCAA Men's Ice Hockey video analyst.",
        f"Watch this YouTube highlight video for Northeastern vs. {opponent} on {date_str} (Final: Northeastern {nu_score} - {opponent} {opp_score}).",
        dur_note.rstrip(),
        "",
        "Locate the EXACT timestamp window in this video for each of the following Northeastern goals (listed in chronological game order):",
    ]

    for idx, g in enumerate(nu_goals, start=1):
        scorer = (g.get("scorer") or "").strip()
        num = jerseys.get((season, scorer.lower()), "")
        num_str = f" (#{num})" if num else ""
        a1 = (g.get("primary_assist") or "").strip()
        a2 = (g.get("secondary_assist") or "").strip()
        assists = ", ".join(a for a in (a1, a2) if a) or "Unassisted"
        strength = (g.get("strength") or "EV").strip()
        gwg = " [GWG]" if str(g.get("is_gwg") or "0").strip() == "1" else ""
        score_after = f"NU {g.get('nu_score_after', '?')}-{g.get('opp_score_after', '?')} {opponent}"
        lines.append(
            f"{idx}. Period: {g.get('period', '')} | Game Clock: {g.get('time', '')} | "
            f"Scorer: {scorer}{num_str} | Assists: {assists} | Strength: {strength}{gwg} | Score after goal: {score_after}"
        )

    lines.extend([
        "",
        "STRICT RULES:",
        "- Use BOTH visual cues (on-screen scorebug changes, jersey numbers, period/clock overlay, goal celebration, lower-third scorer graphic) AND audio play-by-play commentary when available.",
        "- Set `start_time` (in exact `MM:SS` video timestamp format, e.g. `01:42`) to 3 to 5 seconds BEFORE the puck enters the net (showing the setup/shot).",
        "- Set `end_time` (in exact `MM:SS` video timestamp format, e.g. `02:00`) to 10 to 18 seconds AFTER the goal (including celebration/replay, max 35 seconds total).",
        "- Do NOT guess. If a goal is NOT shown in this highlight video (e.g., skipped in a short recap), set `found: false`, `start_time: \"00:00\"`, `end_time: \"00:00\"`, `confidence: \"low\"`.",
        "- Do NOT confuse opponent goals with Northeastern goals. Verify the scorebug or commentary confirms Northeastern scored.",
        "- Do NOT map two different goals to the same video timestamp.",
        "- Return JSON matching the schema with one entry per `goal_index` (1..N).",
    ])
    return "\n".join(line for line in lines if line is not None)


def call_gemini_for_video(
    api_key: str,
    model: str,
    video_url: str,
    prompt: str,
    max_retries: int = 3,
    timeout: int = 180,
) -> dict[str, Any]:
    endpoint = f"{GEMINI_API_BASE}/{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(api_key, safe='')}"
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"fileData": {"fileUri": video_url}},
                    {"text": prompt},
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
        },
    }
    body = json.dumps(payload).encode("utf-8")

    last_err: Exception | None = None
    for attempt in range(max_retries):
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            candidates = raw.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"Gemini returned no candidates: {str(raw)[:300]}")
            parts = candidates[0].get("content", {}).get("parts") or []
            text = "".join(str(p.get("text") or "") for p in parts).strip()
            if not text:
                raise RuntimeError("Gemini returned empty response text")
            # Strip markdown fences if any slipped through
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
            return json.loads(text)
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")[:400]
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {e.code}: {err_body}")
            if e.code in (401, 403) or (e.code == 404 and "models/" in err_body):
                raise FatalGeminiError(f"HTTP {e.code}: {err_body}") from e
            if e.code in (429, 500, 502, 503, 504) and attempt + 1 < max_retries:
                backoff = min(60.0, 5.0 * (2 ** attempt))
                print(f"  [retry] Gemini HTTP {e.code}, waiting {backoff:.0f}s...", flush=True)
                time.sleep(backoff)
                continue
            raise last_err from e
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last_err = e
            if attempt + 1 < max_retries:
                backoff = min(30.0, 4.0 * (2 ** attempt))
                print(f"  [retry] {type(e).__name__}: {e}, waiting {backoff:.0f}s...", flush=True)
                time.sleep(backoff)
                continue
            raise

    raise RuntimeError(f"Gemini request failed: {last_err}")


def validate_and_build_goal_clips(
    date_str: str,
    highlight: dict[str, Any],
    nu_goals: list[dict[str, str]],
    gemini_result: dict[str, Any],
    min_confidence: str = "medium",
) -> dict[str, dict[str, Any]]:
    """Validate Gemini goal timestamps and return {goal_key: clip_dict}."""
    min_rank = CONFIDENCE_RANK.get(min_confidence.lower(), 2)
    video_id = str(highlight.get("video_id") or "").strip()
    channel = str(highlight.get("channel") or "").strip()
    video_title = str(highlight.get("video_title") or highlight.get("title") or "").strip()
    embeddable = bool(highlight.get("embeddable", True))
    raw_duration = highlight.get("duration_seconds")
    duration = int(raw_duration) if isinstance(raw_duration, (int, float)) and raw_duration > 0 else None

    raw_items = gemini_result.get("goals") if isinstance(gemini_result, dict) else None
    if not isinstance(raw_items, list):
        return {}

    candidates: list[tuple[int, str, dict[str, Any]]] = []
    for item in raw_items:
        if not isinstance(item, dict) or not item.get("found"):
            continue
        idx = item.get("goal_index")
        if not isinstance(idx, int) or idx < 1 or idx > len(nu_goals):
            continue
        conf = str(item.get("confidence") or "low").strip().lower()
        if CONFIDENCE_RANK.get(conf, 0) < min_rank:
            continue

        start_s = parse_timestamp_to_seconds(
            item.get("start_time") if item.get("start_time") is not None else item.get("start_seconds")
        )
        end_s = parse_timestamp_to_seconds(
            item.get("end_time") if item.get("end_time") is not None else item.get("end_seconds")
        )
        if start_s is None or end_s is None:
            continue

        if start_s < 0:
            start_s = 0
        if duration is not None and start_s >= duration:
            continue
        if end_s <= start_s:
            end_s = start_s + 18
        if end_s - start_s < 5:
            end_s = start_s + 15
        if end_s - start_s > 60:
            end_s = start_s + 28
        if duration is not None and end_s > duration:
            end_s = duration
        if end_s <= start_s:
            continue

        g = nu_goals[idx - 1]
        g_key = make_goal_key(
            date_str,
            str(g.get("period") or ""),
            str(g.get("time") or ""),
            str(g.get("scorer") or ""),
        )
        clip_url = f"https://www.youtube.com/watch?v={video_id}&t={start_s}s&end={end_s}"
        evidence = str(item.get("evidence") or "").strip()[:240]

        clip_entry = {
            "source": "youtube",
            "video_id": video_id,
            "clip_url": clip_url,
            "start_seconds": start_s,
            "end_seconds": end_s,
            "channel": channel,
            "video_title": video_title,
            "embeddable": embeddable,
            "confidence": conf,
            "evidence": evidence,
            "matched_scorer": str(g.get("scorer") or "").strip(),
            "matched_period": str(g.get("period") or "").strip(),
            "matched_time": str(g.get("time") or "").strip(),
        }
        candidates.append((idx, g_key, clip_entry))

    # Deduplicate overlapping timestamps (two different goals mapped within <= 3s of each other)
    candidates.sort(key=lambda x: (-CONFIDENCE_RANK.get(x[2]["confidence"], 0), x[0]))
    accepted: dict[str, dict[str, Any]] = {}
    used_starts: list[int] = []
    for _idx, g_key, clip_entry in candidates:
        if g_key in accepted:
            continue
        s = clip_entry["start_seconds"]
        if any(abs(s - prev) <= 3 for prev in used_starts):
            continue
        accepted[g_key] = clip_entry
        used_starts.append(s)

    return accepted


def select_target_games(
    highlights: dict[str, dict[str, Any]],
    games_map: dict[str, dict[str, str]],
    nu_goals_by_date: dict[str, list[dict[str, str]]],
    x_goals_map: dict[str, Any],
    processed_games: dict[str, Any],
    *,
    since_days: int | None = None,
    seasons: set[str] | None = None,
    force: bool = False,
    retry_errors: bool = False,
    include_already_x_covered: bool = False,
) -> list[str]:
    """Return sorted (most recent first) list of game dates to process."""
    cutoff_date: str | None = None
    if since_days is not None and since_days > 0:
        cutoff = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=since_days)
        cutoff_date = cutoff.isoformat()

    targets: list[str] = []
    for date_str in sorted(highlights.keys(), reverse=True):
        if cutoff_date and date_str < cutoff_date:
            continue
        hl = highlights.get(date_str)
        if not isinstance(hl, dict) or not hl.get("video_id"):
            continue

        gm = games_map.get(date_str, {})
        season = (gm.get("season") or hl.get("season") or "").strip()
        if seasons and season not in seasons:
            continue

        nu_goals = nu_goals_by_date.get(date_str) or []
        if not nu_goals:
            continue

        if not include_already_x_covered:
            missing_x = [
                g for g in nu_goals
                if make_goal_key(date_str, g.get("period", ""), g.get("time", ""), g.get("scorer", "")) not in x_goals_map
            ]
            if not missing_x:
                continue

        if not force:
            prev = processed_games.get(date_str)
            if isinstance(prev, dict) and prev.get("video_id") == hl.get("video_id"):
                if prev.get("status") == "ok":
                    continue
                if prev.get("status") == "error" and not retry_errors:
                    continue

        targets.append(date_str)
    return targets


def build_manifest(
    processed_games: dict[str, Any],
    goals_map: dict[str, dict[str, Any]],
    model: str,
) -> dict[str, Any]:
    games_with_clips = {k.split("|")[0] for k in goals_map.keys() if "|" in k}
    sorted_processed = dict(sorted(processed_games.items(), reverse=True))
    sorted_goals = dict(sorted(goals_map.items(), reverse=True))
    return {
        "schema_version": 1,
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": model,
        "stats": {
            "games_processed": sum(1 for v in sorted_processed.values() if isinstance(v, dict) and v.get("status") == "ok"),
            "games_with_goal_clips": len(games_with_clips),
            "matched_goal_clips": len(sorted_goals),
        },
        "processed_games": sorted_processed,
        "goals": sorted_goals,
    }


def save_manifest(path: Path, manifest: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Extract timestamped NU goal clips from YouTube highlight videos via Gemini.")
    p.add_argument("--backfill", action="store_true", help="Process all historical games with YouTube highlights and missing X goal clips.")
    p.add_argument("--since-days", type=int, default=21, help="Incremental lookback window in days (ignored when --backfill or --season is set).")
    p.add_argument("--season", type=str, default="", help="Comma-separated season filter, e.g. 2025-26,2024-25.")
    p.add_argument("--max-games", type=int, default=0, help="Maximum number of games to query in this run (0 = unlimited).")
    p.add_argument("--model", type=str, default=DEFAULT_MODEL, help=f"Gemini model ID (default: {DEFAULT_MODEL}).")
    p.add_argument("--min-confidence", choices=("high", "medium", "low"), default="medium", help="Minimum confidence to accept a goal clip.")
    p.add_argument("--delay", type=float, default=3.0, help="Seconds to sleep between Gemini API requests.")
    p.add_argument("--force", action="store_true", help="Re-process games even if already processed.")
    p.add_argument("--retry-errors", action="store_true", help="Retry games that previously ended with status=error.")
    p.add_argument("--all-goals", action="store_true", help="Include games even if all NU goals already have X clips.")
    p.add_argument("--dry-run", action="store_true", help="Show candidate games and missing goal counts without calling Gemini.")
    p.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_JSON, help="Output manifest path.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    seasons = {s.strip() for s in args.season.split(",") if s.strip()} or None
    since_days = None if (args.backfill or seasons) else args.since_days

    games_map = load_games(DEFAULT_GAMES_CSV)
    nu_goals_by_date = load_nu_goals_by_date(DEFAULT_GOALS_CSV)
    jerseys = load_roster_jerseys(DEFAULT_ROSTERS_CSV)
    highlights_data = load_json_safe(DEFAULT_HIGHLIGHTS_JSON)
    highlights = highlights_data.get("games") if isinstance(highlights_data.get("games"), dict) else {}
    moment_data = load_json_safe(DEFAULT_MOMENT_CLIPS_JSON)
    x_goals_map = moment_data.get("goals") if isinstance(moment_data.get("goals"), dict) else {}

    existing = load_json_safe(args.output)
    processed_games: dict[str, Any] = dict(existing.get("processed_games") or {})
    goals_map: dict[str, dict[str, Any]] = dict(existing.get("goals") or {})

    targets = select_target_games(
        highlights,
        games_map,
        nu_goals_by_date,
        x_goals_map,
        processed_games,
        since_days=since_days,
        seasons=seasons,
        force=args.force,
        retry_errors=args.retry_errors,
        include_already_x_covered=args.all_goals,
    )

    if args.max_games and args.max_games > 0:
        targets = targets[: args.max_games]

    total_missing = sum(
        sum(
            1
            for g in nu_goals_by_date.get(d, [])
            if make_goal_key(d, g.get("period", ""), g.get("time", ""), g.get("scorer", "")) not in x_goals_map
        )
        for d in targets
    )
    print(f"Found {len(targets)} candidate YouTube game(s) covering {total_missing} NU goal(s) without X clips.")

    if args.dry_run:
        for d in targets[:25]:
            gm = games_map.get(d, {})
            hl = highlights[d]
            n_all = len(nu_goals_by_date.get(d, []))
            n_miss = sum(
                1
                for g in nu_goals_by_date.get(d, [])
                if make_goal_key(d, g.get("period", ""), g.get("time", ""), g.get("scorer", "")) not in x_goals_map
            )
            print(f"  {d} ({gm.get('season', '')}) vs {gm.get('opponent', '')}: {n_miss}/{n_all} missing X | {hl.get('video_id')} ({hl.get('channel', '')})")
        if len(targets) > 25:
            print(f"  ... and {len(targets) - 25} more game(s).")
        return 0

    if not targets:
        if not args.output.is_file():
            save_manifest(args.output, build_manifest(processed_games, goals_map, args.model))
        return 0

    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        print("ERROR: GEMINI_API_KEY (or GOOGLE_API_KEY) environment variable is not set.", file=sys.stderr)
        return 1

    matched_total = 0
    for i, date_str in enumerate(targets, start=1):
        hl = highlights[date_str]
        gm = games_map.get(date_str, {})
        nu_goals = nu_goals_by_date.get(date_str, [])
        vid = str(hl.get("video_id") or "").strip()
        vurl = f"https://www.youtube.com/watch?v={vid}"
        print(f"[{i}/{len(targets)}] {date_str} vs {gm.get('opponent', '')} ({vid}, {len(nu_goals)} NU goal(s))...", flush=True)

        prompt = build_gemini_prompt(date_str, gm, hl, nu_goals, jerseys)
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            raw_res = call_gemini_for_video(api_key, args.model, vurl, prompt)
            new_clips = validate_and_build_goal_clips(
                date_str,
                hl,
                nu_goals,
                raw_res,
                min_confidence=args.min_confidence,
            )
            # Replace any stale clips from this same date before writing fresh results
            for existing_key in [k for k in goals_map if k.startswith(f"{date_str}|")]:
                goals_map.pop(existing_key, None)
            goals_map.update(new_clips)
            matched_total += len(new_clips)
            processed_games[date_str] = {
                "video_id": vid,
                "processed_at": now_iso,
                "goals_requested": len(nu_goals),
                "goals_matched": len(new_clips),
                "status": "ok",
            }
            print(f"  -> matched {len(new_clips)}/{len(nu_goals)} goal clip(s)", flush=True)
        except FatalGeminiError as e:
            print(f"  -> FATAL GEMINI ERROR (aborting run): {e}", file=sys.stderr, flush=True)
            return 1
        except Exception as e:
            print(f"  -> ERROR: {e}", file=sys.stderr, flush=True)
            processed_games[date_str] = {
                "video_id": vid,
                "processed_at": now_iso,
                "goals_requested": len(nu_goals),
                "goals_matched": 0,
                "status": "error",
                "error": str(e)[:200],
            }

        # Checkpoint after every game so partial runs are 100% resumable
        save_manifest(args.output, build_manifest(processed_games, goals_map, args.model))

        if i < len(targets) and args.delay > 0:
            time.sleep(args.delay)

    print(f"Done. Newly matched {matched_total} goal clip(s). Total in manifest: {len(goals_map)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
