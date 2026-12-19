"""Free data sources for NCAAB and the parsers that turn each into the pipeline's own shapes.

  hoopR (sportsdataverse) bulk files -- schedule, team box, play-by-play for the season.  Free GitHub release assets, no key.
  ESPN public scoreboard            -- upcoming games, live status and DraftKings lines.  No key.  Same source the NBA/CFB fetchers use.

Nothing here is called from the app: the app only reads the JSON this pipeline writes.
"""
from __future__ import annotations

import csv
import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

from _cbb_common import ET, et_date, iso_now, log

HOOPR = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download"
FILES = {
    "schedule": ("espn_mens_college_basketball_schedules", "mbb_schedule_{y}.csv"),
    "team_box": ("espn_mens_college_basketball_team_boxscores", "team_box_{y}.csv"),
    "player_box": ("espn_mens_college_basketball_player_boxscores", "player_box_{y}.parquet"),
    "pbp": ("espn_mens_college_basketball_pbp", "play_by_play_{y}.parquet"),
}
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard"
CORE_ODDS = "https://sports.core.api.espn.com/v2/sports/basketball/leagues/mens-college-basketball/events/{eid}/competitions/{eid}/odds"
TIMEOUT = 60


def download(kind: str, season: int, cache: Path, *, session=None, sleep=time.sleep, retries: int = 3) -> dict:
    """Fetch one bulk file into `cache`, only when it changed (ETag / Last-Modified).  Returns
    {path, changed, lastModified, error}.  A failed refresh keeps the cached copy and says so."""
    tag, name = FILES[kind]
    name = name.format(y=season)
    url = f"{HOOPR}/{tag}/{name}"
    dest, meta_path = cache / name, cache / (name + ".meta.json")
    cache.mkdir(parents=True, exist_ok=True)
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    headers = {}
    if dest.exists():
        if meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        elif meta.get("lastModified"):
            headers["If-Modified-Since"] = meta["lastModified"]
    get = (session or requests).get
    err = None
    for attempt in range(retries):
        try:
            r = get(url, headers=headers, timeout=TIMEOUT)
            if r.status_code == 304:
                return {"path": dest, "changed": False, "lastModified": meta.get("lastModified"), "error": None}
            if r.status_code == 200 and r.content:
                tmp = dest.with_name(dest.name + ".part")
                tmp.write_bytes(r.content)
                tmp.replace(dest)
                meta = {"etag": r.headers.get("ETag"), "lastModified": r.headers.get("Last-Modified"), "fetchedAt": iso_now()}
                meta_path.write_text(json.dumps(meta))
                return {"path": dest, "changed": True, "lastModified": meta["lastModified"], "error": None}
            err = f"HTTP {r.status_code}"
            if r.status_code not in (429, 500, 502, 503, 504):
                break
        except Exception as exc:  # network
            err = str(exc)[:160]
        if attempt + 1 < retries:
            sleep(2 ** attempt)
    return {"path": dest if dest.exists() else None, "changed": False, "lastModified": meta.get("lastModified"), "error": err}


def _int(x):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return None


def _true(x) -> bool:
    return str(x).strip().lower() == "true"


def parse_linescores(text) -> list[int]:
    """hoopR stores ESPN's per-period list as printed text ("[{'value': 35.0, ... 'period': 1.0} ...]")."""
    pairs = re.findall(r"'value':\s*([\d.]+).*?'period':\s*([\d.]+)", str(text or ""), flags=re.S)
    return [int(float(v)) for v, _p in sorted(pairs, key=lambda p: float(p[1]))]


def load_schedule(path: Path) -> list[dict]:
    """hoopR schedule CSV -> normalized games."""
    out = []
    with open(path, newline="") as fh:
        for r in csv.DictReader(fh):
            date = str(r.get("date") or "").replace("Z", ":00Z") if len(str(r.get("date") or "")) == 17 else str(r.get("date") or "")
            done = _true(r.get("status_type_completed"))
            g = {
                "id": str(r.get("game_id") or r.get("id")),
                "date": date,
                "day": r.get("game_date") or et_date(date),
                "season": str(r.get("season")),
                "seasonType": str(r.get("season_type")),
                "tournamentId": str(r.get("tournament_id") or ""),
                "note": r.get("notes_headline") or "",
                "neutral": _true(r.get("neutral_site")),
                "confGame": _true(r.get("conference_competition")),
                "venue": r.get("venue_full_name") or "",
                "status": r.get("status_type_name") or "",
                "state": "post" if done else "pre",
            }
            for side in ("home", "away"):
                lines = parse_linescores(r.get(f"{side}_linescores"))
                g[side] = {
                    "id": str(r.get(f"{side}_id") or ""),
                    "name": r.get(f"{side}_location") or r.get(f"{side}_display_name") or "",
                    "full": r.get(f"{side}_display_name") or "",
                    "abbr": r.get(f"{side}_abbreviation") or "",
                    "conf": str(r.get(f"{side}_conference_id") or ""),
                    "score": _int(r.get(f"{side}_score")) if done else None,
                    "periods": lines if done else [],
                }
            out.append(g)
    return out


BOX_FIELDS = {
    "fgm": "field_goals_made", "fga": "field_goals_attempted", "fg3m": "three_point_field_goals_made",
    "fg3a": "three_point_field_goals_attempted", "ftm": "free_throws_made", "fta": "free_throws_attempted",
    "orb": "offensive_rebounds", "drb": "defensive_rebounds", "ast": "assists", "stl": "steals", "blk": "blocks", "pf": "fouls",
    "pts": "team_score", "paint": "points_in_paint", "fastbreak": "fast_break_points",
}


def load_team_box(path: Path) -> dict[tuple[str, str], dict]:
    """(game_id, team_id) -> counting stats.  A missing count stays None -- never zero.  Turnovers use `total_turnovers` (player
    turnovers plus team turnovers); `turnovers` is the fallback."""
    out = {}
    with open(path, newline="") as fh:
        for r in csv.DictReader(fh):
            row = {k: _int(r.get(src)) for k, src in BOX_FIELDS.items()}
            tov = _int(r.get("total_turnovers"))
            row["tov"] = tov if tov is not None else _int(r.get("turnovers"))
            row["season"] = str(r.get("season"))
            out[(str(r.get("game_id")), str(r.get("team_id")))] = row
    return out


# ── ESPN scoreboard and odds ────────────────────────────────────────────────────────────────────────────────────────────────
def get_json(url: str, params: dict | None = None, *, session=None, sleep=time.sleep, retries: int = 3, timeout: float = 25):
    get = (session or requests).get
    last = None
    for attempt in range(retries):
        try:
            r = get(url, params=params, timeout=timeout)   # no custom User-Agent: site.api answers 403 to some
            if r.status_code == 200:
                return r.json()
            last = RuntimeError(f"HTTP {r.status_code}")
            if r.status_code not in (429, 500, 502, 503, 504):
                break
        except Exception as exc:
            last = exc
        if attempt + 1 < retries:
            sleep(2 ** attempt)
    raise last or RuntimeError("request failed")


def american(x):
    if x is None or isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return int(round(x)) if x == x and x != 0 else None
    s = str(x).strip().upper()
    if s in ("EVEN", "EV"):
        return 100
    try:
        v = int(float(s.lstrip("+")))
    except ValueError:
        return None
    return v or None


def line(x):
    if x is None or isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = re.sub(r"^[ou]", "", str(x).strip(), flags=re.I)
    if s.upper() in ("PK", "PICK"):
        return 0.0
    try:
        return float(s.lstrip("+"))
    except ValueError:
        return None


def parse_odds(o: dict, which: str = "close") -> dict:
    """One ESPN odds object -> flat prices.  Handles both shapes: the scoreboard's moneyline/pointSpread/total blocks and the core
    API's homeTeamOdds.{open,close,current}.  `which` picks "open" or "close" (ESPN labels the CURRENT pre-game price "close").
    `spread` is the HOME line (negative = home favoured).  Only real values are returned; a missing price stays None."""
    if not isinstance(o, dict) or not o:
        return {}
    ht, at = o.get("homeTeamOdds") or {}, o.get("awayTeamOdds") or {}

    def sb(market, side):
        return (((o.get(market) or {}).get(side) or {}).get(which)) or {}

    def core(team, key):
        v = (team.get(which) or {}).get(key)
        if v is None and which == "close":
            v = (team.get("current") or {}).get(key)
        return v.get("american") if isinstance(v, dict) else v

    out = {
        "homeML": american(sb("moneyline", "home").get("odds") or core(ht, "moneyLine")),
        "awayML": american(sb("moneyline", "away").get("odds") or core(at, "moneyLine")),
        "spread": line(sb("pointSpread", "home").get("line") if sb("pointSpread", "home") else core(ht, "pointSpread")),
        "spreadHomeOdds": american(sb("pointSpread", "home").get("odds") or core(ht, "spread")),
        "spreadAwayOdds": american(sb("pointSpread", "away").get("odds") or core(at, "spread")),
        "total": line(sb("total", "over").get("line")),
        "overOdds": american(sb("total", "over").get("odds")),
        "underOdds": american(sb("total", "under").get("odds")),
    }
    top = o.get(which) or {}                                   # core API keeps totals in a top-level open/close block
    if out["total"] is None and isinstance(top.get("total"), dict):
        out["total"] = line(top["total"].get("american"))
    if out["overOdds"] is None and isinstance(top.get("over"), dict):
        out["overOdds"] = american(top["over"].get("american"))
    if out["underOdds"] is None and isinstance(top.get("under"), dict):
        out["underOdds"] = american(top["under"].get("american"))
    if which == "close":                                       # flat fallbacks describe the current line only
        out["spread"] = out["spread"] if out["spread"] is not None else line(o.get("spread"))
        out["total"] = out["total"] if out["total"] is not None else line(o.get("overUnder"))
        out["overOdds"] = out["overOdds"] or american(o.get("overOdds"))
        out["underOdds"] = out["underOdds"] or american(o.get("underOdds"))
    if all(out[k] is None for k in ("homeML", "awayML", "spread", "total")):
        return {}
    out["provider"] = (o.get("provider") or {}).get("name")
    return out


def event_to_game(ev: dict, season: int, now: datetime) -> dict | None:
    """One scoreboard event -> normalized game, with lines when ESPN lists them."""
    comp = (ev.get("competitions") or [None])[0]
    if not comp:
        return None
    teams = {c.get("homeAway"): c for c in comp.get("competitors") or []}
    if "home" not in teams or "away" not in teams:
        return None
    st = (ev.get("status") or comp.get("status") or {}).get("type") or {}
    state = st.get("state") or "pre"
    date = ev.get("date") or comp.get("date") or ""
    if len(date) == 17:
        date = date.replace("Z", ":00Z")
    notes = [n.get("headline") for n in comp.get("notes") or [] if n.get("headline")]
    g = {
        "id": str(ev.get("id")), "date": date, "day": et_date(date),
        "season": str((ev.get("season") or {}).get("year") or season), "seasonType": str((ev.get("season") or {}).get("type") or ""),
        "tournamentId": str(comp.get("tournamentId") or ""), "note": notes[0] if notes else "",
        "neutral": bool(comp.get("neutralSite")), "confGame": bool(comp.get("conferenceCompetition")),
        "venue": (comp.get("venue") or {}).get("fullName") or "", "status": st.get("name") or "",
        "state": "post" if st.get("completed") else state,
    }
    for side in ("home", "away"):
        c = teams[side]
        t = c.get("team") or {}
        done = bool(st.get("completed"))
        g[side] = {
            "id": str(c.get("id") or t.get("id") or ""), "name": t.get("location") or t.get("displayName") or "",
            "full": t.get("displayName") or "", "abbr": t.get("abbreviation") or "", "conf": str(t.get("conferenceId") or ""),
            "score": _int(c.get("score")) if done else None,
            "periods": [_int(p.get("value")) for p in c.get("linescores") or []] if done else [],
        }
    if g["state"] == "pre":
        raw = (comp.get("odds") or [None])[0]
        cur, opn = parse_odds(raw, "close"), parse_odds(raw, "open")
        if cur:
            g["odds"] = {**cur, "at": iso_now(now), "open": opn or None}
    return g


def fetch_upcoming(days: int, season: int, now: datetime, *, get=None) -> tuple[list[dict], list[str]]:
    """Scoreboard pulls for today and the next `days` Eastern-time days.  -> (games, days that failed).  groups=50 = all of Division I."""
    get = get or get_json
    games, failed, seen = [], [], set()
    today = now.astimezone(ET).date()
    for i in range(days + 1):
        day = (today + timedelta(days=i)).strftime("%Y%m%d")
        try:
            data = get(SCOREBOARD, {"dates": day, "groups": 50, "limit": 400})
            events = data["events"]
        except Exception as exc:
            log(f"scoreboard {day} failed: {exc}")
            failed.append(f"{day[:4]}-{day[4:6]}-{day[6:]}")
            continue
        for ev in events:
            g = event_to_game(ev, season, now)
            if g and g["id"] not in seen:
                seen.add(g["id"])
                games.append(g)
    return games, failed


def fetch_core_odds(game_id: str, *, get=None) -> dict:
    """Historical DraftKings open/close for one finished game -> {"open": {...}, "close": {...}} (either may be empty)."""
    get = get or get_json
    data = get(CORE_ODDS.format(eid=game_id), None)
    items = (data or {}).get("items") or []
    item = next((x for x in items if "live" not in str((x.get("provider") or {}).get("name", "")).lower()), None)
    if not item:
        return {"open": {}, "close": {}}
    return {"open": parse_odds(item, "open"), "close": parse_odds(item, "close")}
