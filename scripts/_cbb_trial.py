"""The NCAAB trial record (owner, 2026-12-14: watch it before it goes on the landing page or into any email; asked for 10 days, extended to 21 on 2026-12-18 because ten overlapped the holiday break).

On each refresh, every game on today's slate with a fresh line is put through the same rules the card uses (docs/cbb_engine.js
`assess`, run by cbb_node_runner.js).  Two lists are kept, each market written down once at the price seen then:
  picks  what the card would have recommended (passes every rule);
  leans  the side the model likes in every market priced on both sides, recommended or not (with the reasons it was blocked).
Recommendations are rare, so the leans are what give the trial enough results to judge the model.  Nothing is a ledger pick: it lives only in docs/cbb_trial.json, so no email, landing page figure or record can see it.

The trial starts on the day its first entry is recorded and runs `trial.days` calendar days.  Pure except for the two callables
passed in (the engine and the closing-line lookup).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from _cbb_common import ET, iso_now, parse_iso, sample_gate
from cbb_walkforward import clv_of

MARKETS = ("ml", "spread", "total")


def grade(pick: dict, hs: int, as_: int) -> str:
    """win / loss / push at the line the pick was recorded at (spread lines are the HOME spread; finals include overtime)."""
    side = pick["side"]
    if pick["market"] == "ml":
        d = (hs - as_) * (1 if side == "home" else -1)
    elif pick["market"] == "spread":
        d = (hs - as_ + pick["line"]) * (1 if side == "home" else -1)
    else:
        d = (hs + as_ - pick["line"]) * (1 if side == "over" else -1)
    return "win" if d > 0 else "loss" if d < 0 else "push"


def profit(result: str, price: int) -> float:
    """Return on one flat stake."""
    if result == "win":
        return round(price / 100 if price > 0 else 100 / -price, 4)
    return -1.0 if result == "loss" else 0.0


def _end(start: str, days: int) -> str:
    return (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=days - 1)).strftime("%Y-%m-%d")


def due(doc: dict, sched_games: list[dict], teams: dict, cfg: dict, now: datetime) -> list[tuple[dict, dict]]:
    """(game, engine request) for today's games that can still gain a pick."""
    today = now.astimezone(ET).strftime("%Y-%m-%d")
    if doc.get("end") and today > doc["end"]:
        return []
    out = []
    for g in sched_games:
        tip, odds = parse_iso(g.get("date") or ""), g.get("odds")
        if g.get("state") != "pre" or not tip or tip <= now or g.get("day") != today or not odds or odds.get("carried"):
            continue
        if g.get("status") in ("STATUS_POSTPONED", "STATUS_CANCELED"):
            continue
        seen = parse_iso(odds.get("at") or "")
        if not seen or (now - seen).total_seconds() > 3600:
            continue
        h, a = teams["teams"].get(g["home"]), teams["teams"].get(g["away"])
        if not h or not a or len((doc.get("games") or {}).get(g["id"], {}).get("picks", {})) >= len(MARKETS):
            continue
        gate = sample_gate(h["n"], a["n"], cfg)
        if gate not in ("review", "evaluate"):
            continue
        out.append((g, {"odds": odds, "gate": {"name": gate, "n": min(h["n"], a["n"])}}))
    return out


def trial_update(doc: dict, sched_games: list[dict], teams: dict, cfg: dict, now: datetime, run_engine, closing=None) -> dict:
    tc = cfg.get("trial") or {}
    doc = {"season": cfg["seasonLabel"], "days": tc.get("days", 21), "start": None, "end": None, "games": {}, **(doc or {})}
    if not tc.get("enabled"):
        return doc
    games = doc["games"]

    todo = due(doc, sched_games, teams, cfg, now)
    if todo:
        results = run_engine(cfg, teams, [{**g, "trial": req} for g, req in todo])
        for g, req in todo:
            r = results.get(g["id"]) or {}
            entry = games.get(g["id"]) or {"day": g["day"], "tip": g["date"], "home": g["home"], "away": g["away"],
                                           "homeName": teams["teams"][g["home"]].get("abbr"),
                                           "awayName": teams["teams"][g["away"]].get("abbr"), "picks": {}, "leans": {}}
            for kind in ("picks", "leans"):
                for p in r.get(kind) or []:
                    if p["market"] in entry[kind]:
                        continue                                  # the first price stands; never swap sides later
                    entry[kind][p["market"]] = {**p, "p": round(p["p"], 4), "ev": round(p["ev"], 4), "at": iso_now(now),
                                                "gate": req["gate"]["name"], "model": cfg["model"]["version"],
                                                "book": req["odds"].get("provider"),
                                                "odds": {k: v for k, v in req["odds"].items() if k not in ("open", "provider", "at", "carried")}}
            if entry["picks"] or entry["leans"]:
                games[g["id"]] = entry
                if not doc["start"]:
                    doc["start"], doc["end"] = g["day"], _end(g["day"], doc["days"])

    by_id = {g["id"]: g for g in sched_games}
    for gid, entry in games.items():
        g = by_id.get(gid)
        if not g or g.get("state") != "post" or g.get("hs") is None or g.get("as") is None or g["hs"] == g["as"]:
            continue
        entry["final"] = [g["hs"], g["as"]]
        rows = [*entry["picks"].values(), *entry["leans"].values()]
        for p in rows:
            p["result"] = grade(p, g["hs"], g["as"])
            p["profit"] = profit(p["result"], p["price"])
        if closing and not entry.get("closeChecked"):
            close = closing(gid)
            if close:
                entry["closeChecked"] = True
                for p in rows:
                    c = clv_of({"ml": "ML", "spread": "SPREAD", "total": "TOTAL"}[p["market"]], p["side"], p["odds"], close)
                    p["clv"] = None if c["clv"] is None else round(c["clv"], 4)
                    p["linePts"] = c["linePts"]
    doc["generated_at"] = iso_now(now)
    return doc
