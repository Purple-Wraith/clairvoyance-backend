"""NHL special teams (PP% / PK%) and offensive-zone time, built from api-web.nhle.com.

Why this exists: from about 2026-12-16 the NHL's stats REST API (api.nhle.com/stats/rest/en/team/summary, goalie/summary, team/percentages)
answers HTTP 400 "Unsupported request" to this pipeline, so nhl.edge came back empty and the model/cards lost their power-play,
penalty-kill, goalie and zone numbers.  Goalie rates and goals for/against now come from MoneyPuck (clairvoyance_update._nhl_fetch_*);
MoneyPuck has no PP%/PK% (it has no power-play opportunities), so those two are rebuilt here from the box-score line every finished
game already carries on api-web (gamecenter/{id}/right-rail -> teamGameStats "powerPlay": "goals/opportunities" per side).

PP%  = own power-play goals / own power-play opportunities
PK%  = 1 - opponents' power-play goals / opponents' power-play opportunities      (both over regular-season games, fractions 0-1)

State is a small JSON file (docs/nhl_team_games.json) with one compact row per finished regular-season game, so a run only fetches games
it has not seen (about 15 a day), never the whole season.  Zone time is the NHL Edge offensive-zone share of ALL game time (about 41%
league-wide) -- NOT the old zone-START share (about 50%): the two are different measures and must never be mixed or shown under one label.

Pure functions take `fetch_json` (url -> parsed JSON or None) so tests run on recorded responses with no network.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

WEB = "https://api-web.nhle.com/v1"
FINAL_STATES = {"OFF", "FINAL"}
KEEP_SEASONS = 2           # current + prior: the prior season's rates feed next October's fade, then it is dropped
MAX_NEW_PER_RUN = 250      # a bounded first run; the rest lands on the next run
# Row layout (kept as a list so 1,300 games stay under ~150 KB):
#   [date, away, home, awayScore, homeScore, awayPPG, awayPPO, homePPG, homePPO]     (PP fields are None when the box score had none)
ROW_FIELDS = ("date", "away", "home", "aScore", "hScore", "aPPG", "aPPO", "hPPG", "hPPO")


def empty_cache() -> dict:
    # "through": every final regular-season game dated on or before this day is in "games" (the watermark finished_games starts from)
    return {"version": 1, "games": {}, "zone": {}, "through": None}


def load_cache(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
        if isinstance(data, dict) and isinstance(data.get("games"), dict):
            data.setdefault("zone", {})
            return data
    except Exception:
        pass
    return empty_cache()


def save_cache(path: Path, cache: dict) -> None:
    from _nhl_core import atomic_write_text
    atomic_write_text(Path(path), json.dumps(cache, separators=(",", ":"), sort_keys=True))


def _season_year(season: str) -> int:
    return int(str(season)[:4])


def _game_year(game_id) -> int:
    return int(str(game_id)[:4])


def _parse_pp(value) -> tuple[int, int] | None:
    """"2/5" -> (2, 5).  Anything else -> None."""
    try:
        g, o = str(value).split("/")
        return int(g), int(o)
    except Exception:
        return None


def _powerplay(right_rail: dict) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    for cat in (right_rail or {}).get("teamGameStats") or []:
        if cat.get("category") == "powerPlay":
            return _parse_pp(cat.get("awayValue")), _parse_pp(cat.get("homeValue"))
    return None, None


def finished_games(season: str, cache: dict, fetch_json, today: str, max_pages: int = 60) -> list[dict]:
    """Final regular-season games of `season` that the cache has not seen.  Pages api-web's league schedule a week at a time, starting two days
    before the cache's `through` watermark (a late final can flip after its page was read; a game that failed to fetch last run sits after the
    watermark and is found again) or on 15 September when there is no watermark yet (the 2026-27 season opened on 29 September; preseason games are not gameType 2)."""
    import datetime as _dt
    year = _season_year(season)
    through = cache.get("through")
    if through and through[:4] >= str(year):
        start = max((_dt.date.fromisoformat(through) - _dt.timedelta(days=2)).isoformat(), f"{year}-09-15")
    else:
        start = f"{year}-09-15"
    out, seen, d = [], set(), start
    for _ in range(max_pages):
        page = fetch_json(f"{WEB}/schedule/{d}")
        if not isinstance(page, dict):
            break
        for day in page.get("gameWeek") or []:
            for g in day.get("games") or []:
                gid = g.get("id")
                if (g.get("gameType") == 2 and g.get("gameState") in FINAL_STATES and gid is not None
                        and _game_year(gid) == year and str(gid) not in cache["games"] and gid not in seen):
                    seen.add(gid)
                    out.append({"id": gid, "date": day.get("date"), "away": ((g.get("awayTeam") or {}).get("abbrev")),
                                "home": ((g.get("homeTeam") or {}).get("abbrev")),
                                "aScore": (g.get("awayTeam") or {}).get("score"), "hScore": (g.get("homeTeam") or {}).get("score")})
        nxt = page.get("nextStartDate")
        if not nxt or nxt <= d or nxt > today:
            break
        d = nxt
    return out


def update_games(season: str, cache: dict, fetch_json, today: str, max_new: int = MAX_NEW_PER_RUN, pause: float = 0.2,
                 max_failures: int = 3) -> int:
    """Fetch the box-score power-play line of every unseen final game (up to `max_new`), add it to the cache, and drop seasons older than the
    previous one.  Returns how many games were added.  A game whose box score has no powerPlay line is stored with None so it is not refetched."""
    year = _season_year(season)
    import datetime as _dt
    added = failures = 0
    todo = finished_games(season, cache, fetch_json, today)
    left = [g["date"] for g in todo[max_new:] if g.get("date")]       # past this run's cap: still to fetch
    for i, g in enumerate(todo[:max_new]):
        if not (g["away"] and g["home"] and g["date"]):
            continue
        rr = fetch_json(f"{WEB}/gamecenter/{g['id']}/right-rail")
        if not isinstance(rr, dict):
            failures += 1                  # not stored: retried next run.  api-web rate-limits (HTTP 429) a fast first backfill: stop instead of hammering it
            left.append(g["date"])
            if failures >= max_failures:
                left += [x["date"] for x in todo[i + 1:max_new] if x.get("date")]
                break
            continue
        failures = 0
        a, h = _powerplay(rr)
        cache["games"][str(g["id"])] = [g["date"], g["away"], g["home"], g["aScore"], g["hScore"],
                                        a[0] if a else None, a[1] if a else None, h[0] if h else None, h[1] if h else None]
        added += 1
        if pause:
            time.sleep(pause)
    if left:      # something is still missing: the watermark stops the day before the earliest missing game
        before = (_dt.date.fromisoformat(min(left)) - _dt.timedelta(days=1)).isoformat()
        cache["through"] = max(cache.get("through") or "", before) or None
    else:
        cache["through"] = today
    for gid in [k for k in cache["games"] if _game_year(k) <= year - KEEP_SEASONS]:
        del cache["games"][gid]
    return added


def special_teams(season: str, cache: dict) -> dict:
    """{abbr: {"pp": fraction, "pk": fraction, "gp": games, "ppo": own opportunities}} for one season's cached games.  A team with no
    opportunities on a side gets None for that side (never a made-up 0 or league average)."""
    year = _season_year(season)
    acc: dict[str, dict] = {}
    for gid, r in cache["games"].items():
        if _game_year(gid) != year or not r or len(r) < 9:
            continue
        _d, away, home, _as, _hs, apg, apo, hpg, hpo = r[:9]
        for team, own_g, own_o, opp_g, opp_o in ((away, apg, apo, hpg, hpo), (home, hpg, hpo, apg, apo)):
            t = acc.setdefault(team, {"gp": 0, "g": 0, "o": 0, "ag": 0, "ao": 0})
            t["gp"] += 1
            if own_o is not None and own_g is not None:
                t["g"] += own_g; t["o"] += own_o
            if opp_o is not None and opp_g is not None:
                t["ag"] += opp_g; t["ao"] += opp_o
    out = {}
    for team, t in acc.items():
        out[team] = {"pp": round(t["g"] / t["o"], 4) if t["o"] else None,
                     "pk": round(1 - t["ag"] / t["ao"], 4) if t["ao"] else None,
                     "gp": t["gp"], "ppo": t["o"]}
    return out


def zone_time(season: str, cache: dict, fetch_json, team_ids: dict, today: str) -> dict:
    """{abbr: offensive-zone time % of all game time (0-100)}, refreshed at most once per calendar day (it moves slowly) and kept from the
    cache when the NHL Edge pages fail.  team_ids is {NHL numeric id: abbr}."""
    z = cache.setdefault("zone", {})
    if z.get("season") == str(season) and z.get("asOf") == today and z.get("pct"):
        return dict(z["pct"])
    pct = {}
    for tid, abbr in team_ids.items():
        page = fetch_json(f"{WEB}/edge/team-zone-time-details/{tid}/{season}/2")
        for row in (page or {}).get("zoneTimeDetails") or []:
            if row.get("strengthCode") == "all" and row.get("offensiveZonePctg") is not None:
                pct[abbr] = round(float(row["offensiveZonePctg"]) * 100, 1)
    if len(pct) >= 28:                     # a real league-wide read: replace the stored one
        cache["zone"] = {"season": str(season), "asOf": today, "pct": pct}
        return pct
    return dict(z.get("pct") or {}) if z.get("season") == str(season) else {}

