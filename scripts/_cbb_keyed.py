"""The two keyed providers.  Both are OFF unless a key is in the environment AND docs/cbb_config.json gives them an allocation.
Neither is wired into any workflow.  Everything goes through the account-wide budget in _api_quota.py.

  ODDS_API_KEY   The Odds API: one slate pull (basketball_ncaab, region us, h2h+spreads+totals = 3 credits), only for games ESPN
                 left unpriced.  Never the paid historical endpoints.
  CBBD_API_KEY   CollegeBasketballData: box scores for finished games the bulk files are missing.  NOT verified against the live
                 service (no key has been configured); a box is used only if its points equal the known final score.
"""
from __future__ import annotations

import os
import re
import unicodedata
from datetime import datetime, timedelta

from _api_quota import requests_transport
from _cbb_common import iso_now, parse_iso

ODDS_URL = "https://api.the-odds-api.com/v4/sports/basketball_ncaab/odds"
CBBD_URL = "https://api.collegebasketballdata.com/games/teams"
SLATE_COST = 3


def norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\bstate\b", "st", s.replace("&", "and"))
    return re.sub(r"[^a-z0-9]", "", s)


def match_game(event_home: str, event_away: str, tip: str, games: list[dict], names: dict):
    """The one game with these two teams tipping within 3 hours, else None.  `names`: team id -> iterable of known names."""
    t = parse_iso(tip)
    hits = []
    for g in games:
        gt = parse_iso(g["date"])
        if not t or not gt or abs((gt - t).total_seconds()) > 3 * 3600:
            continue
        home = {norm(n) for n in names.get(g["home"], ())}
        away = {norm(n) for n in names.get(g["away"], ())}
        if norm(event_home) in home and norm(event_away) in away:
            hits.append(g)
    return hits[0] if len(hits) == 1 else None


def parse_event(ev: dict, at: str, book_order=("draftkings", "fanduel", "betmgm", "caesars")) -> dict | None:
    books = {b.get("key"): b for b in ev.get("bookmakers") or []}
    book = next((books[k] for k in book_order if k in books), next(iter(books.values()), None))
    if not book:
        return None
    o = {"homeML": None, "awayML": None, "spread": None, "spreadHomeOdds": None, "spreadAwayOdds": None,
         "total": None, "overOdds": None, "underOdds": None, "provider": book.get("title") or book.get("key"), "at": book.get("last_update") or at}
    for m in book.get("markets") or []:
        rows = {x.get("name"): x for x in m.get("outcomes") or []}
        h, a = rows.get(ev.get("home_team")), rows.get(ev.get("away_team"))
        if m.get("key") == "h2h" and h and a:
            o["homeML"], o["awayML"] = h.get("price"), a.get("price")
        elif m.get("key") == "spreads" and h and a:
            o["spread"], o["spreadHomeOdds"], o["spreadAwayOdds"] = h.get("point"), h.get("price"), a.get("price")
        elif m.get("key") == "totals" and rows.get("Over") and rows.get("Under"):
            o["total"], o["overOdds"], o["underOdds"] = rows["Over"].get("point"), rows["Over"].get("price"), rows["Under"].get("price")
    return o


def fill_odds(schedule_games: list[dict], names: dict, quota, now: datetime, *, transport=requests_transport) -> dict:
    """Price unpriced games tipping within 36 hours.  -> {pulled, priced, unmatched, error}."""
    out = {"pulled": False, "priced": 0, "unmatched": 0, "error": None}
    key = os.environ.get("ODDS_API_KEY")
    if not quota.limits("oddsApi")["allocation"]:
        return {**out, "error": "no allocation"}
    if not key:
        return {**out, "error": "ODDS_API_KEY not set"}
    soon = [g for g in schedule_games if g["state"] == "pre" and not g.get("odds") and parse_iso(g["date"])
            and timedelta(0) < parse_iso(g["date"]) - now < timedelta(hours=36)]
    if not soon:
        return {**out, "error": "nothing to price"}                    # an empty date never spends a credit
    r = quota.get("oddsApi", ODDS_URL, params={"apiKey": key, "regions": "us", "markets": "h2h,spreads,totals", "oddsFormat": "american"},
                  cost=SLATE_COST, ttl=6 * 3600, transport=transport)
    out["pulled"], out["error"] = not r["cached"] and r["error"] is None, r["error"]
    for ev in r["data"] or []:
        g = match_game(ev.get("home_team", ""), ev.get("away_team", ""), ev.get("commence_time", ""), soon, names)
        o = parse_event(ev, r["at"] or iso_now(now)) if g else None
        if g and o:
            g["odds"] = o
            g.setdefault("firstOdds", o)
            out["priced"] += 1
        elif not g:
            out["unmatched"] += 1                                       # quarantined: never guessed
    return out


def parse_cbbd_box(row: dict) -> dict | None:
    st = row.get("teamStats") or {}
    def made(k):
        v = st.get(k) or {}
        return v.get("made"), v.get("attempted")
    fgm, fga = made("fieldGoals")
    fg3m, fg3a = made("threePointFieldGoals")
    ftm, fta = made("freeThrows")
    reb, tov, pts = st.get("rebounds") or {}, st.get("turnovers") or {}, st.get("points") or {}
    box = {"fgm": fgm, "fga": fga, "fg3m": fg3m, "fg3a": fg3a, "ftm": ftm, "fta": fta, "orb": reb.get("offensive"),
           "drb": reb.get("defensive"), "tov": tov.get("total"), "ast": st.get("assists"), "stl": st.get("steals"), "blk": st.get("blocks"),
           "pts": pts.get("total")}
    need = ("fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "orb", "drb", "tov", "pts")
    return box if all(isinstance(box[k], (int, float)) for k in need) else None


def fill_boxes(missing: list[dict], names: dict, quota, season: int, *, transport=requests_transport) -> dict:
    """missing = finished games without a box score.  -> {(game_id, team_id): box}.  One call per calendar week that has a gap."""
    key = os.environ.get("CBBD_API_KEY")
    if not missing or not key or not quota.limits("cbbd")["allocation"]:
        return {}
    weeks = {}
    for g in missing:
        d = datetime.strptime(g["day"], "%Y-%m-%d")
        weeks.setdefault((d - timedelta(days=d.weekday())).strftime("%Y-%m-%d"), []).append(g)
    found = {}
    for start, games in sorted(weeks.items()):
        end = (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=7)).strftime("%Y-%m-%d")
        for row in _window(quota, key, season, start, end, transport):
            box = parse_cbbd_box(row)
            if not box:
                continue
            for g in games:
                for side, other in (("home", "away"), ("away", "home")):
                    if (norm(row.get("team", "")) in {norm(n) for n in names.get(g[side]["id"], ())}
                            and norm(row.get("opponent", "")) in {norm(n) for n in names.get(g[other]["id"], ())}
                            and str(row.get("startDate", ""))[:10] == g["date"][:10] and box["pts"] == g[side]["pts"]):
                        found[(g["id"], g[side]["id"])] = box
    return found


CBBD_PAGE_CAP = 3000


def _window(quota, key, season, start, end, transport, depth=0):
    """A response at the provider's row cap is incomplete: split the date window and ask again."""
    r = quota.get("cbbd", CBBD_URL, params={"season": season, "startDateRange": start, "endDateRange": end},
                  headers={"Authorization": f"Bearer {key}"}, cost=1, ttl=24 * 3600, transport=transport)
    rows = r["data"] or []
    a, b = datetime.strptime(start, "%Y-%m-%d"), datetime.strptime(end, "%Y-%m-%d")
    if len(rows) >= CBBD_PAGE_CAP and (b - a).days > 1 and depth < 4:
        mid = (a + (b - a) / 2).strftime("%Y-%m-%d")
        return _window(quota, key, season, start, mid, transport, depth + 1) + _window(quota, key, season, mid, end, transport, depth + 1)
    return rows
