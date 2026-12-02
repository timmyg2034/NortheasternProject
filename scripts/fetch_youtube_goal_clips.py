#!/usr/bin/env python3
"""YouTube Goal Clip Timestamp Extractor for Northeastern Men's Ice Hockey.

Uses Gemini's native YouTube video understanding (`gemini-3.8-flash` at medium
frame resolution) to locate exact live-action goal timestamps inside full-game
YouTube highlight videos indexed in `backend/game_highlights.json`.

Design for high timestamp accuracy:
  1. Supplies the COMPLETE chronological scoring log for the game (BOTH
     Northeastern and opponent goals) with pre-computed TV scorebug clock
     remaining (`20:00 - elapsed`) and `score_before -> score_after`.
  2. Anchors every goal on `live_goal_time` (exact `MM:SS` when the puck enters
     the net on the FIRST live broadcast angle — never a slow-mo replay) and
     computes deterministic lead-in/trail-out padding in Python.
  3. Validates `MM:SS` parsing, `is_live_angle`, `scoring_team`, and strict
     chronological monotonicity across the entire game before accepting clips.

Writes matched NU goal clips to `backend/youtube_goal_clips.json` so they fill
in goals without an X/Twitter clip in `backend/moment_clips.json`.

Usage examples:
  python3 scripts/fetch_youtube_goal_clips.py --dry-run --backfill
  GEMINI_API_KEY=... python3 scripts/fetch_youtube_goal_clips.py --dates 2025-11-29,2025-11-21,2025-10-04,2025-03-20 --force
  GEMINI_API_KEY=... python3 scripts/fetch_youtube_goal_clips.py --backfill --max-games 35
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
DEFAULT_MODEL_LADDER: tuple[str, ...] = (
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
)
DEFAULT_MODEL = os.getenv("GEMINI_VIDEO_MODEL", DEFAULT_MODEL_LADDER[0]).strip() or DEFAULT_MODEL_LADDER[0]
USER_AGENT = "NortheasternHockeyStats/1.0 (+https://northeasternhockeystats.com)"

# Deterministic clip padding around the live goal moment (seconds)
DEFAULT_LEAD_IN_SECONDS = 8
MIN_PLAY_START_GAP = 5
MAX_PLAY_START_GAP = 14
DEFAULT_TRAIL_OUT_SECONDS = 15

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
                    "scoring_team": {"type": "STRING"},
                    "play_start_time": {"type": "STRING"},
                    "live_goal_time": {"type": "STRING"},
                    "is_live_angle": {"type": "BOOLEAN"},
                    "scorebug_after": {"type": "STRING"},
                    "confidence": {
                        "type": "STRING",
                        "enum": ["high", "medium", "low"],
                    },
                    "evidence": {"type": "STRING"},
                },
                "required": [
                    "goal_index",
                    "found",
                    "scoring_team",
                    "play_start_time",
                    "live_goal_time",
                    "is_live_angle",
                    "scorebug_after",
                    "confidence",
                    "evidence",
                ],
            },
        }
    },
    "required": ["goals"],
}


class FatalGeminiError(RuntimeError):
    """Raised on fatal API key / auth errors so we abort instead of recording per-game errors."""


class ModelUnavailableError(RuntimeError):
    """Raised when a specific model ID is 404/unavailable so the ladder can try the next model."""


class DailyQuotaExhaustedError(RuntimeError):
    """Raised when a model/key has exhausted its PerDay quota."""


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


def format_mmss(seconds: int) -> str:
    s = max(0, int(seconds))
    return f"{s // 60:02d}:{s % 60:02d}"


def format_tv_clock_remaining(period: str, elapsed_time: str) -> str:
    """Convert elapsed period time (e.g. '04:06' in '2nd') to NCAA TV countdown clock ('15:54 left')."""
    per = (period or "").strip().lower()
    if per not in ("1st", "2nd", "3rd"):
        return ""
    m = re.match(r"^(\d{1,2}):(\d{2})(?:\.\d+)?$", (elapsed_time or "").strip())
    if not m:
        return ""
    elapsed_s = int(m.group(1)) * 60 + int(m.group(2))
    rem_s = max(0, 20 * 60 - elapsed_s)
    return f"{rem_s // 60:02d}:{rem_s % 60:02d} left"


def is_northeastern_team(team: str) -> bool:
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


def load_all_goals_by_date(goals_csv: Path) -> dict[str, list[dict[str, str]]]:
    """Load ALL goals (both Northeastern and opponent) per date in chronological boxscore order."""
    by_date: dict[str, list[dict[str, str]]] = {}
    if not goals_csv.is_file():
        return by_date
    with goals_csv.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            d = (row.get("date") or "").strip()
            if d:
                by_date.setdefault(d, []).append(row)
    return by_date


def load_nu_goals_by_date(goals_csv: Path) -> dict[str, list[dict[str, str]]]:
    all_by_date = load_all_goals_by_date(goals_csv)
    return {
        d: [g for g in glist if is_northeastern_team(g.get("team", ""))]
        for d, glist in all_by_date.items()
    }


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
    all_goals: list[dict[str, str]],
    jerseys: dict[tuple[str, str], str],
) -> str:
    season = (game_row.get("season") or highlight.get("season") or "").strip()
    opponent = (game_row.get("opponent") or highlight.get("opponent") or "Opponent").strip()
    nu_score = (game_row.get("nu_goals") or "").strip()
    opp_score = (game_row.get("opp_goals") or "").strip()
    duration = highlight.get("duration_seconds")
    dur_note = (
        f"Video length: {format_mmss(int(duration))} ({int(duration)} seconds)."
        if isinstance(duration, (int, float)) and duration > 0
        else ""
    )

    lines = [
        "You are a precision NCAA Men's Ice Hockey video logger.",
        f"Watch this full YouTube highlight video for Northeastern vs. {opponent} on {date_str} (Final: Northeastern {nu_score} - {opponent} {opp_score}).",
        dur_note,
        "",
        "Below is the COMPLETE chronological scoring timeline of the game (BOTH Northeastern and opponent goals).",
        "Locate EVERY goal that appears in the video in chronological order so the scorebug progression stays 100% aligned:",
    ]

    prev_nu = 0
    prev_opp = 0
    for idx, g in enumerate(all_goals, start=1):
        is_nu = is_northeastern_team(g.get("team", ""))
        team_tag = "NORTHEASTERN" if is_nu else f"OPPONENT ({opponent})"
        scorer = (g.get("scorer") or "").strip()
        num = jerseys.get((season, scorer.lower()), "") if is_nu else ""
        num_str = f" (#{num})" if num else ""
        a1 = (g.get("primary_assist") or "").strip()
        a2 = (g.get("secondary_assist") or "").strip()
        assists = ", ".join(a for a in (a1, a2) if a) or "Unassisted"
        strength = (g.get("strength") or "EV").strip()
        gwg = " [GWG]" if str(g.get("is_gwg") or "0").strip() == "1" else ""
        per = (g.get("period") or "").strip()
        tm = (g.get("time") or "").strip()
        tv_rem = format_tv_clock_remaining(per, tm)
        clock_str = f"{per} {tm} elapsed (TV clock ~{tv_rem})" if tv_rem else f"{per} {tm}"

        try:
            nu_after = int(g.get("nu_score_after") or prev_nu)
            opp_after = int(g.get("opp_score_after") or prev_opp)
        except ValueError:
            nu_after, opp_after = prev_nu, prev_opp

        score_prog = f"NU {prev_nu}-{prev_opp} -> NU {nu_after}-{opp_after}"
        lines.append(
            f"{idx}. [{team_tag}] {clock_str} | {scorer}{num_str} (Assists: {assists}) | {strength}{gwg} | Score: {score_prog}"
        )
        prev_nu, prev_opp = nu_after, opp_after

    lines.extend([
        "",
        "CRITICAL TIMING & ACCURACY RULES:",
        "1. ALL timestamps MUST be exact `MM:SS` video player timestamps (e.g. `01:41`, `04:54`, `07:23`). Never output raw seconds.",
        "2. `live_goal_time`: Report the EXACT `MM:SS` second when the puck crosses the goal line / enters the net on the **FIRST LIVE-ACTION BROADCAST ANGLE**.",
        "   - NEVER report a slow-motion replay angle, a second camera replay, a bench celebration, or a later scoreboard graphic!",
        "   - Highlight videos frequently show the live goal followed 10–25 seconds later by slow-motion replays. You MUST rewind mentally to the FIRST live-action shot where the puck goes in!",
        "3. `play_start_time`: Report the EXACT `MM:SS` when that live highlight clip / offensive rush starts (typically 5–10 seconds BEFORE `live_goal_time`).",
        "4. `is_live_angle`: Set `true` ONLY if you clearly saw the FIRST live-action shot entering the net. Set `false` if only a replay or celebration was shown.",
        "5. `scoring_team`: Must match the team that ACTUALLY scored on screen (`\"Northeastern\"` or the opponent name). Verify via jersey colors, which net the puck enters, scorebug increment, and commentary. NEVER label an opponent goal as Northeastern!",
        "6. `scorebug_after`: Write the exact score visible on the TV scorebug right after the goal (or `\"not visible\"` if no scorebug is on screen).",
        "7. Chronological order: Highlights play chronologically through the game, so `live_goal_time` MUST strictly increase as `goal_index` increases.",
        "8. Do NOT guess. If a goal is skipped in the highlight video, set `found: false`, `play_start_time: \"00:00\"`, `live_goal_time: \"00:00\"`, `is_live_angle: false`, `confidence: \"low\"`.",
        "9. Return JSON matching the schema with one entry for every `goal_index` (1..N).",
    ])
    return "\n".join(line for line in lines if line is not None)


def _parse_retry_delay_seconds(err_body: str, default: float = 62.0) -> float:
    """Extract Gemini retry delay from error JSON/message (e.g. 'retryDelay': '42s' or 'retry in 38.5s')."""
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', err_body)
    if not m:
        m = re.search(r'retry\s+in\s+(\d+(?:\.\d+)?)s', err_body, re.IGNORECASE)
    if m:
        try:
            return min(95.0, max(15.0, float(m.group(1)) + 3.0))
        except ValueError:
            pass
    return default


def call_gemini_for_video(
    api_key: str,
    model: str,
    video_url: str,
    prompt: str,
    *,
    media_resolution: str | None = "MEDIA_RESOLUTION_MEDIUM",
    max_retries: int = 3,
    timeout: int = 240,
) -> dict[str, Any]:
    endpoint = f"{GEMINI_API_BASE}/{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(api_key, safe='')}"

    def _build_body(use_media_res: bool) -> bytes:
        gen_cfg: dict[str, Any] = {
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
        }
        if use_media_res and media_resolution:
            gen_cfg["mediaResolution"] = media_resolution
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
            "generationConfig": gen_cfg,
        }
        return json.dumps(payload).encode("utf-8")

    use_media_res = bool(media_resolution)
    last_err: Exception | None = None
    for attempt in range(max_retries):
        req = urllib.request.Request(
            endpoint,
            data=_build_body(use_media_res),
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
            # Skip thinking parts (thought: true) and concatenate output text parts
            text = "".join(
                str(p.get("text") or "")
                for p in parts
                if not p.get("thought")
            ).strip()
            if not text:
                raise RuntimeError("Gemini returned empty response text")
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
            return json.loads(text)
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")[:800]
            except Exception:
                pass
            if e.code == 400 and use_media_res and "mediaResolution" in err_body:
                print(f"  [fallback] {model} rejected mediaResolution, retrying with default resolution...", flush=True)
                use_media_res = False
                continue
            if e.code in (401, 403):
                raise FatalGeminiError(f"HTTP {e.code}: {err_body}") from e
            if e.code == 404 and "models/" in err_body:
                raise ModelUnavailableError(f"HTTP 404: {err_body}") from e
            last_err = RuntimeError(f"HTTP {e.code}: {err_body[:400]}")
            if e.code == 429:
                if "PerDay" in err_body or "per day" in err_body.lower():
                    raise DailyQuotaExhaustedError(f"HTTP 429 (daily quota): {err_body[:300]}") from e
                if attempt + 1 < max_retries:
                    backoff = _parse_retry_delay_seconds(err_body, default=62.0)
                    print(f"  [retry] {model} HTTP 429 (per-minute quota), waiting {backoff:.0f}s...", flush=True)
                    time.sleep(backoff)
                    continue
            if e.code in (500, 502, 503, 504) and attempt + 1 < max_retries:
                backoff = min(30.0, 8.0 * (2 ** attempt))
                print(f"  [retry] {model} HTTP {e.code}, waiting {backoff:.0f}s...", flush=True)
                time.sleep(backoff)
                continue
            raise last_err from e
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last_err = e
            if attempt + 1 < max_retries:
                backoff = min(30.0, 5.0 * (2 ** attempt))
                print(f"  [retry] {type(e).__name__}: {e}, waiting {backoff:.0f}s...", flush=True)
                time.sleep(backoff)
                continue
            raise

    raise RuntimeError(f"Gemini request failed: {last_err}")


def collect_gemini_api_keys() -> list[str]:
    """Collect deduplicated Gemini API keys from GEMINI_API_KEYS, GEMINI_API_KEY, and GOOGLE_API_KEY."""
    keys: list[str] = []
    seen: set[str] = set()
    for raw in (os.getenv("GEMINI_API_KEYS", ""), os.getenv("GEMINI_API_KEY", ""), os.getenv("GOOGLE_API_KEY", "")):
        for part in re.split(r"[\s,;]+", raw or ""):
            k = part.strip()
            if k and k not in seen:
                seen.add(k)
                keys.append(k)
    return keys


def call_gemini_with_fallback(
    api_keys: list[str] | str,
    model_ladder: list[str],
    video_url: str,
    prompt: str,
    *,
    media_resolution: str | None = "MEDIA_RESOLUTION_MEDIUM",
    timeout: int = 180,
    exhausted_pairs: set[tuple[int, str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Try (key, model) pairs in order; rotate on 404/429/5xx/timeout and track daily-exhausted pairs."""
    keys = [api_keys] if isinstance(api_keys, str) else list(api_keys)
    exhausted = exhausted_pairs if exhausted_pairs is not None else set()
    last_err: Exception | None = None
    saw_non_daily_error = False

    for key_idx, api_key in enumerate(keys):
        for m_idx, model in enumerate(model_ladder):
            if (key_idx, model) in exhausted:
                continue
            try:
                res = call_gemini_for_video(
                    api_key,
                    model,
                    video_url,
                    prompt,
                    media_resolution=media_resolution,
                    max_retries=2,
                    timeout=timeout,
                )
                return model, res
            except FatalGeminiError:
                raise
            except DailyQuotaExhaustedError as e:
                last_err = e
                exhausted.add((key_idx, model))
                print(f"  [daily quota] key #{key_idx + 1} / {model} exhausted for today; trying next...", flush=True)
                continue
            except ModelUnavailableError as e:
                last_err = e
                exhausted.add((key_idx, model))
                print(f"  [model fallback] {model} unavailable: {e}", flush=True)
                continue
            except (RuntimeError, TimeoutError, urllib.error.URLError) as e:
                last_err = e
                saw_non_daily_error = True
                msg = str(e)
                is_transient = (
                    isinstance(e, (TimeoutError, urllib.error.URLError))
                    or any(code in msg for code in ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "timed out"))
                )
                if is_transient and (m_idx + 1 < len(model_ladder) or key_idx + 1 < len(keys)):
                    print(f"  [model fallback] key #{key_idx + 1} / {model} failed ({msg[:90]}), trying next...", flush=True)
                    continue
                raise

    if not saw_non_daily_error and len(exhausted) >= len(keys) * len(model_ladder):
        raise DailyQuotaExhaustedError(f"All Gemini API key(s) ({len(keys)}) and model(s) ({len(model_ladder)}) exhausted their daily quota.")
    raise RuntimeError(f"All models/keys failed: {last_err}")


def compute_clip_window(
    goal_s: int,
    play_start_s: int | None,
    duration: int | None,
    *,
    prev_goal_s: int | None = None,
    next_goal_s: int | None = None,
) -> tuple[int, int]:
    """Compute deterministic [start_s, end_s] around live_goal_time."""
    if play_start_s is not None and MIN_PLAY_START_GAP <= (goal_s - play_start_s) <= MAX_PLAY_START_GAP:
        # Subtract 1 extra second so the viewer never misses the start of the pass/shot
        start_s = max(0, play_start_s - 1)
    else:
        start_s = max(0, goal_s - DEFAULT_LEAD_IN_SECONDS)

    if prev_goal_s is not None:
        # Never bleed back into the previous goal moment
        start_s = max(start_s, prev_goal_s + 2)
        if start_s > goal_s:
            start_s = max(0, goal_s - 3)

    end_s = goal_s + DEFAULT_TRAIL_OUT_SECONDS
    if next_goal_s is not None and next_goal_s > goal_s:
        # Don't run past the next goal's lead-in
        end_s = min(end_s, max(goal_s + 5, next_goal_s - DEFAULT_LEAD_IN_SECONDS))
    if duration is not None and end_s > duration:
        end_s = duration
    if end_s <= start_s:
        end_s = min(duration, start_s + 15) if duration is not None else start_s + 15
    return start_s, end_s


def validate_and_build_goal_clips(
    date_str: str,
    highlight: dict[str, Any],
    all_goals: list[dict[str, str]],
    gemini_result: dict[str, Any],
    min_confidence: str = "medium",
) -> dict[str, dict[str, Any]]:
    """Validate full-game Gemini goal timestamps and return NU-only {goal_key: clip_dict}."""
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

    # 1. Parse all found goals (NU + opponent) for chronological verification
    parsed_all: dict[int, dict[str, Any]] = {}
    for item in raw_items:
        if not isinstance(item, dict) or not item.get("found"):
            continue
        idx = item.get("goal_index")
        if not isinstance(idx, int) or idx < 1 or idx > len(all_goals):
            continue
        conf = str(item.get("confidence") or "low").strip().lower()
        if CONFIDENCE_RANK.get(conf, 0) < min_rank:
            continue

        # Support both new schema (live_goal_time / play_start_time) and legacy fallback
        raw_goal_ts = item.get("live_goal_time")
        raw_play_ts = item.get("play_start_time")
        if raw_goal_ts is None:
            raw_goal_ts = item.get("start_time") if item.get("start_time") is not None else item.get("start_seconds")

        goal_s = parse_timestamp_to_seconds(raw_goal_ts)
        play_s = parse_timestamp_to_seconds(raw_play_ts)
        if goal_s is None or goal_s < 0:
            continue
        if duration is not None and goal_s >= duration:
            continue

        is_live = item.get("is_live_angle")
        if is_live is False:
            continue

        g_row = all_goals[idx - 1]
        is_nu_box = is_northeastern_team(g_row.get("team", ""))
        reported_team = str(item.get("scoring_team") or "").strip()
        if is_nu_box and reported_team and not is_northeastern_team(reported_team):
            # Model itself noticed this clip was an opponent goal -> reject
            continue

        parsed_all[idx] = {
            "idx": idx,
            "is_nu": is_nu_box,
            "goal_row": g_row,
            "goal_s": goal_s,
            "play_s": play_s,
            "conf": conf,
            "scorebug_after": str(item.get("scorebug_after") or "").strip()[:80],
            "evidence": str(item.get("evidence") or "").strip()[:240],
        }

    # 2. Enforce strict chronological ordering across ALL matched goals (longest increasing pass)
    #    Drop any goal whose timestamp goes backwards relative to a higher-confidence earlier goal.
    ordered_indices = sorted(parsed_all.keys())
    monotonic: list[dict[str, Any]] = []
    for idx in ordered_indices:
        cur = parsed_all[idx]
        if monotonic and cur["goal_s"] <= monotonic[-1]["goal_s"] + 2:
            # Conflict with previous goal timestamp: keep the higher-confidence one
            prev = monotonic[-1]
            if CONFIDENCE_RANK.get(cur["conf"], 0) > CONFIDENCE_RANK.get(prev["conf"], 0):
                if len(monotonic) < 2 or cur["goal_s"] > monotonic[-2]["goal_s"] + 2:
                    monotonic[-1] = cur
            continue
        monotonic.append(cur)

    # 3. Build NU-only goal clips using neighbors from full timeline to avoid bleed
    accepted: dict[str, dict[str, Any]] = {}
    for pos, entry in enumerate(monotonic):
        if not entry["is_nu"]:
            continue
        prev_goal_s = monotonic[pos - 1]["goal_s"] if pos > 0 else None
        next_goal_s = monotonic[pos + 1]["goal_s"] if pos + 1 < len(monotonic) else None
        start_s, end_s = compute_clip_window(
            entry["goal_s"],
            entry["play_s"],
            duration,
            prev_goal_s=prev_goal_s,
            next_goal_s=next_goal_s,
        )
        if end_s <= start_s:
            continue

        g = entry["goal_row"]
        g_key = make_goal_key(
            date_str,
            str(g.get("period") or ""),
            str(g.get("time") or ""),
            str(g.get("scorer") or ""),
        )
        clip_url = f"https://www.youtube.com/watch?v={video_id}&t={start_s}s"
        accepted[g_key] = {
            "source": "youtube",
            "video_id": video_id,
            "clip_url": clip_url,
            "goal_seconds": entry["goal_s"],
            "start_seconds": start_s,
            "end_seconds": end_s,
            "channel": channel,
            "video_title": video_title,
            "embeddable": embeddable,
            "confidence": entry["conf"],
            "scorebug_after": entry["scorebug_after"],
            "evidence": entry["evidence"],
            "matched_scorer": str(g.get("scorer") or "").strip(),
            "matched_period": str(g.get("period") or "").strip(),
            "matched_time": str(g.get("time") or "").strip(),
        }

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
    dates: set[str] | None = None,
    force: bool = False,
    retry_errors: bool = False,
    include_already_x_covered: bool = False,
) -> list[str]:
    """Return sorted (most recent first) list of game dates to process."""
    cutoff_date: str | None = None
    if since_days is not None and since_days > 0 and not dates:
        cutoff = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=since_days)
        cutoff_date = cutoff.isoformat()

    targets: list[str] = []
    for date_str in sorted(highlights.keys(), reverse=True):
        if dates and date_str not in dates:
            continue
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

        if not include_already_x_covered and not dates:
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
        "schema_version": 2,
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
    p.add_argument("--since-days", type=int, default=21, help="Incremental lookback window in days (ignored when --backfill, --season, or --dates is set).")
    p.add_argument("--season", type=str, default="", help="Comma-separated season filter, e.g. 2025-26,2024-25.")
    p.add_argument("--dates", type=str, default="", help="Comma-separated exact YYYY-MM-DD game dates to process (e.g. 2025-11-29,2025-11-21).")
    p.add_argument("--max-games", type=int, default=0, help="Maximum number of games to query in this run (0 = unlimited).")
    p.add_argument("--model", type=str, default=DEFAULT_MODEL, help=f"Primary Gemini model ID (default: {DEFAULT_MODEL}).")
    p.add_argument("--media-resolution", type=str, default="MEDIA_RESOLUTION_MEDIUM", help="Gemini mediaResolution enum (MEDIA_RESOLUTION_LOW, MEDIA_RESOLUTION_MEDIUM, MEDIA_RESOLUTION_HIGH, or empty for default).")
    p.add_argument("--min-confidence", choices=("high", "medium", "low"), default="medium", help="Minimum confidence to accept a goal clip.")
    p.add_argument("--delay", type=float, default=15.0, help="Seconds to sleep between Gemini API requests (default 15s to stay within TPM quota).")
    p.add_argument("--force", action="store_true", help="Re-process games even if already processed.")
    p.add_argument("--retry-errors", action="store_true", help="Retry games that previously ended with status=error.")
    p.add_argument("--all-goals", action="store_true", help="Include games even if all NU goals already have X clips.")
    p.add_argument("--dry-run", action="store_true", help="Show candidate games and missing goal counts without calling Gemini.")
    p.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_JSON, help="Output manifest path.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    seasons = {s.strip() for s in args.season.split(",") if s.strip()} or None
    dates = {d.strip() for d in args.dates.split(",") if d.strip()} or None
    since_days = None if (args.backfill or seasons or dates) else args.since_days

    games_map = load_games(DEFAULT_GAMES_CSV)
    all_goals_by_date = load_all_goals_by_date(DEFAULT_GOALS_CSV)
    nu_goals_by_date = {
        d: [g for g in glist if is_northeastern_team(g.get("team", ""))]
        for d, glist in all_goals_by_date.items()
    }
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
        dates=dates,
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
            n_nu = len(nu_goals_by_date.get(d, []))
            n_all = len(all_goals_by_date.get(d, []))
            n_miss = sum(
                1
                for g in nu_goals_by_date.get(d, [])
                if make_goal_key(d, g.get("period", ""), g.get("time", ""), g.get("scorer", "")) not in x_goals_map
            )
            print(f"  {d} ({gm.get('season', '')}) vs {gm.get('opponent', '')}: {n_miss}/{n_nu} missing X ({n_all} total goals) | {hl.get('video_id')} ({hl.get('channel', '')})")
        if len(targets) > 25:
            print(f"  ... and {len(targets) - 25} more game(s).")
        return 0

    if not targets:
        if not args.output.is_file():
            save_manifest(args.output, build_manifest(processed_games, goals_map, args.model))
        return 0

    api_keys = collect_gemini_api_keys()
    if not api_keys:
        print("ERROR: GEMINI_API_KEYS / GEMINI_API_KEY (or GOOGLE_API_KEY) environment variable is not set.", file=sys.stderr)
        return 1

    model_ladder = [args.model] + [m for m in DEFAULT_MODEL_LADDER if m != args.model]
    media_res = args.media_resolution.strip() or None
    last_used_model = args.model
    matched_total = 0
    exhausted_pairs: set[tuple[int, str]] = set()
    print(f"Using {len(api_keys)} Gemini API key(s) with model ladder: {', '.join(model_ladder)}")

    for i, date_str in enumerate(targets, start=1):
        hl = highlights[date_str]
        gm = games_map.get(date_str, {})
        all_goals = all_goals_by_date.get(date_str, [])
        nu_goals = nu_goals_by_date.get(date_str, [])
        vid = str(hl.get("video_id") or "").strip()
        vurl = f"https://www.youtube.com/watch?v={vid}"
        print(
            f"[{i}/{len(targets)}] {date_str} vs {gm.get('opponent', '')} ({vid}, {len(nu_goals)} NU / {len(all_goals)} total goals)...",
            flush=True,
        )

        prompt = build_gemini_prompt(date_str, gm, hl, all_goals, jerseys)
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        dur_s = hl.get("duration_seconds")
        # For very long highlight videos (>10 min), default resolution prevents 200k+ token timeouts
        effective_res = None if (isinstance(dur_s, (int, float)) and dur_s > 600) else media_res
        try:
            used_model, raw_res = call_gemini_with_fallback(
                api_keys,
                model_ladder,
                vurl,
                prompt,
                media_resolution=effective_res,
                exhausted_pairs=exhausted_pairs,
            )
            last_used_model = used_model
            new_clips = validate_and_build_goal_clips(
                date_str,
                hl,
                all_goals,
                raw_res,
                min_confidence=args.min_confidence,
            )
            for existing_key in [
                k for k, v in goals_map.items()
                if k.startswith(f"{date_str}|") and not (isinstance(v, dict) and v.get("curated"))
            ]:
                goals_map.pop(existing_key, None)
            goals_map.update(new_clips)
            matched_total += len(new_clips)
            processed_games[date_str] = {
                "video_id": vid,
                "model": used_model,
                "processed_at": now_iso,
                "goals_requested": len(nu_goals),
                "goals_matched": len(new_clips),
                "status": "ok",
            }
            print(f"  -> [{used_model}] matched {len(new_clips)}/{len(nu_goals)} NU goal clip(s)", flush=True)
            for gk, c in new_clips.items():
                scorer = gk.split("|")[3]
                print(
                    f"     • {scorer}: goal@{format_mmss(c['goal_seconds'])} -> clip {format_mmss(c['start_seconds'])}-{format_mmss(c['end_seconds'])} ({c['confidence']}, scorebug={c.get('scorebug_after') or '?'})",
                    flush=True,
                )
        except DailyQuotaExhaustedError as e:
            print(f"  -> DAILY QUOTA EXHAUSTED ({e}). Saving progress and stopping cleanly for today.", flush=True)
            save_manifest(args.output, build_manifest(processed_games, goals_map, last_used_model))
            break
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

        save_manifest(args.output, build_manifest(processed_games, goals_map, last_used_model))

        if i < len(targets) and args.delay > 0:
            time.sleep(args.delay)

    print(f"Done. Newly matched {matched_total} goal clip(s). Total in manifest: {len(goals_map)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
