"""The teams document the simulator reads.  One builder for the daily pipeline and for walk-forward validation, so a validation run
sees exactly what the app would have seen -- only with every game on or after the prediction day removed."""
from __future__ import annotations

from _cbb_ratings import SUM_KEYS, fit_ratings, rates, team_splits


def league_rates(games: list[dict]) -> dict:
    """Division I averages from aggregated counts."""
    own, opp, poss = dict.fromkeys(SUM_KEYS, 0), dict.fromkeys(SUM_KEYS, 0), 0.0
    for g in games:
        if not g.get("poss") or not g["home"]["box"] or not g["away"]["box"]:
            continue
        for side, other in (("home", "away"), ("away", "home")):
            for k in SUM_KEYS:
                own[k] += g[side]["box"].get(k) or 0
                opp[k] += g[other]["box"].get(k) or 0
        poss += 2 * g["poss"]
    return rates(own, opp, poss) if poss else {}


def teams_doc(games: list[dict], cfg: dict, pbp_league: dict, *, team_ids=None, before_day: str | None = None) -> dict:
    """{league, teams:{id: ratings + season rates}} from games strictly before `before_day` (all games when None)."""
    past = games if before_day is None else [g for g in games if g["day"] < before_day]
    fit = fit_ratings(past, cfg)
    teams = {}
    for tid, t in fit["teams"].items():
        if team_ids is not None and tid not in team_ids:
            continue
        season = team_splits(past, tid).get("season") or {}
        if not season.get("off"):
            continue
        teams[tid] = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in t.items()}
        teams[tid]["rates"] = {"off": season["off"], "def": season["def"]}
    league = {"mu": fit["mu"], "hca": fit["hca"], "muT": fit["muT"], "residSdPoss": fit["residSdPoss"], "residSdEff": fit["residSdEff"],
              "games": fit["games"], "rates": league_rates(past), "pbp": pbp_league}
    return {"league": league, "teams": teams}
