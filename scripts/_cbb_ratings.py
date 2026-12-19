"""Possessions, opponent-adjusted ratings and team features, computed only from this season's games.

No prior-season ratings, preseason priors or outside power numbers enter here.  The only regularization is toward the league average
of the same season (ridge strength expressed in "pseudo games"), so early-season teams sit near average instead of at extremes.
"""
from __future__ import annotations

import math

FT_POSS = 0.475          # free-throw weight in the possession estimate (specified approximation)


# ── game table ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def team_possessions(box: dict) -> float | None:
    """FGA - ORB + TOV + 0.475 x FTA.  None when any input is missing (missing is unknown, never zero)."""
    vals = [box.get(k) for k in ("fga", "orb", "tov", "fta")]
    if any(v is None for v in vals):
        return None
    fga, orb, tov, fta = vals
    return fga - orb + tov + FT_POSS * fta


def build_games(schedule: list[dict], boxes: dict, season_ok, cfg: dict) -> list[dict]:
    """Finished, in-season games between two Division I teams, with both box scores when available."""
    out, seen = [], set()
    for g in schedule:
        if g["state"] != "post" or g["id"] in seen or not season_ok(g, cfg):
            continue
        if not (g["home"]["conf"] and g["away"]["conf"]):
            continue
        hs, as_ = g["home"]["score"], g["away"]["score"]
        if hs is None or as_ is None or hs == as_:
            continue
        seen.add(g["id"])
        n_ot = max(0, len(g["home"]["periods"]) - 2)
        row = {"id": g["id"], "date": g["date"], "day": g["day"], "neutral": g["neutral"], "confGame": g["confGame"],
               "seasonType": g["seasonType"], "ot": n_ot, "minutes": 40 + 5 * n_ot}
        for side in ("home", "away"):
            t = g[side]
            row[side] = {"id": t["id"], "name": t["name"], "abbr": t["abbr"], "conf": t["conf"], "pts": t["score"],
                         "periods": t["periods"], "box": boxes.get((g["id"], t["id"]))}
        # a box score whose points disagree with the final score belongs to something else (or is half loaded): quarantine it
        row["quarantined"] = [side for side in ("home", "away")
                              if (row[side]["box"] or {}).get("pts") is not None and row[side]["box"]["pts"] != row[side]["pts"]]
        for side in row["quarantined"]:
            row[side]["box"] = None
        hp = team_possessions(row["home"]["box"] or {})
        ap = team_possessions(row["away"]["box"] or {})
        if hp and ap and hp > 0 and ap > 0:
            row["poss"] = (hp + ap) / 2                                   # both estimates describe the same game: reconcile them
            row["possGap"] = abs(hp - ap)
        else:
            row["poss"] = None
        out.append(row)
    out.sort(key=lambda r: (r["date"], r["id"]))
    return out


def _components(games: list[dict]) -> dict[str, int]:
    parent: dict[str, str] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for g in games:
        parent[find(g["home"]["id"])] = find(g["away"]["id"])
    size: dict[str, int] = {}
    for x in list(parent):
        size[find(x)] = size.get(find(x), 0) + 1
    order = {root: i for i, (root, _n) in enumerate(sorted(size.items(), key=lambda kv: -kv[1]))}
    return {x: order[find(x)] for x in parent}


def fit_ratings(games: list[dict], cfg: dict, *, before_day: str | None = None, iterations: int = 200) -> dict:
    """Ridge fit on the results graph:  points per 100 = mu + Off[offense] + Def[defense] + hca x site   (site +1 home, -1 away, 0 neutral)
    and  possessions per 40 = muT + Tempo[home] + Tempo[away].  `before_day` restricts the fit to games before that day (walk-forward)."""
    used = [g for g in games if g.get("poss") and (before_day is None or g["day"] < before_day)]
    if not used:
        return {"teams": {}, "mu": None, "hca": 0.0, "muT": None, "games": 0, "residSdEff": None, "residSdPoss": None}
    obs = []          # (offense, defense, points per 100, site, weight)
    for g in used:
        h, a = g["home"], g["away"]
        site = 0 if g["neutral"] else 1
        w = g["poss"] / 70.0
        obs.append((h["id"], a["id"], 100 * h["pts"] / g["poss"], site, w))
        obs.append((a["id"], h["id"], 100 * a["pts"] / g["poss"], -site, w))
    ids = sorted({o[0] for o in obs})
    by_off = {i: [] for i in ids}
    by_def = {i: [] for i in ids}
    for o in obs:
        by_off[o[0]].append(o)
        by_def[o[1]].append(o)
    rc = cfg["ratings"]
    lam, lam_t, lam_h = rc["ridgeGames"], rc["tempoRidgeGames"], rc["hcaRidgeGames"]
    off = dict.fromkeys(ids, 0.0)
    dfn = dict.fromkeys(ids, 0.0)
    wsum = sum(o[4] for o in obs)
    mu = sum(o[2] * o[4] for o in obs) / wsum
    hca = 0.0
    tempo_obs = [(g["home"]["id"], g["away"]["id"], g["poss"] * 40 / g["minutes"]) for g in used]
    muT = sum(t for _h, _a, t in tempo_obs) / len(tempo_obs)
    tempo = dict.fromkeys(ids, 0.0)
    by_t = {i: [] for i in ids}
    for h, a, t in tempo_obs:
        by_t[h].append((a, t))
        by_t[a].append((h, t))

    for _ in range(iterations):
        moved = 0.0
        for i in ids:
            rows = by_off[i]
            new = sum(w * (y - mu - hca * s - dfn[d]) for _o, d, y, s, w in rows) / (sum(r[4] for r in rows) + lam)
            moved = max(moved, abs(new - off[i]))
            off[i] = new
        for i in ids:
            rows = by_def[i]
            new = sum(w * (y - mu - hca * s - off[o]) for o, _d, y, s, w in rows) / (sum(r[4] for r in rows) + lam) if rows else 0.0
            moved = max(moved, abs(new - dfn[i]))
            dfn[i] = new
        for d in (off, dfn):                                              # keep each scale centred on the league average
            shift = sum(d.values()) / len(d)
            for k in d:
                d[k] -= shift
            mu += shift
        mu = sum(w * (y - off[o] - dfn[d] - hca * s) for o, d, y, s, w in obs) / wsum
        hca = (sum(w * s * (y - mu - off[o] - dfn[d]) for o, d, y, s, w in obs)
               / (sum(w * s * s for _o, _d, _y, s, w in obs) + lam_h))
        for i in ids:
            rows = by_t[i]
            tempo[i] = sum(t - muT - tempo[o] for o, t in rows) / (len(rows) + lam_t)
        shift = sum(tempo.values()) / len(tempo)
        for k in tempo:
            tempo[k] -= shift
        muT += 2 * shift
        muT = sum(t - tempo[h] - tempo[a] for h, a, t in tempo_obs) / len(tempo_obs)
        if moved < 1e-4:
            break

    res = [(y - mu - off[o] - dfn[d] - hca * s, w) for o, d, y, s, w in obs]
    sd_eff = math.sqrt(sum(w * r * r for r, w in res) / sum(w for _r, w in res))
    res_t = [t - muT - tempo[h] - tempo[a] for h, a, t in tempo_obs]
    sd_poss = math.sqrt(sum(r * r for r in res_t) / len(res_t))
    comp = _components(used)

    teams = {}
    for i in ids:
        n = len(by_off[i])
        teams[i] = {
            "adjO": mu + off[i], "adjD": mu + dfn[i], "net": off[i] - dfn[i], "adjT": muT + tempo[i], "n": n,
            "seO": sd_eff / math.sqrt(n + lam), "seD": sd_eff / math.sqrt(n + lam),
            "connected": comp.get(i, 1) == 0,
        }
    for i in ids:
        opp = [teams[o[1]]["net"] for o in by_off[i]]
        teams[i]["sos"] = sum(opp) / len(opp) if opp else 0.0
    return {"teams": teams, "mu": mu, "hca": hca, "muT": muT, "games": len(used), "residSdEff": sd_eff, "residSdPoss": sd_poss}


def matchup_expectation(fit: dict, home_id: str, away_id: str, neutral: bool) -> dict | None:
    """Expected points per 100 for each side and expected possessions, from one fit."""
    h, a = fit["teams"].get(home_id), fit["teams"].get(away_id)
    if not h or not a:
        return None
    mu, hca = fit["mu"], 0.0 if neutral else fit["hca"]
    eh = h["adjO"] + a["adjD"] - mu + hca
    ea = a["adjO"] + h["adjD"] - mu - hca
    tempo = h["adjT"] + a["adjT"] - fit["muT"]
    return {"effHome": eh, "effAway": ea, "tempo": tempo, "ptsHome": eh * tempo / 100, "ptsAway": ea * tempo / 100}


# ── team features ───────────────────────────────────────────────────────────────────────────────────────────────────────────
SUM_KEYS = ("fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "orb", "drb", "tov", "ast", "stl", "blk", "pf", "pts", "paint", "fastbreak")


def ratio(num, den, digits: int = 4):
    return round(num / den, digits) if den else None


def rates(own: dict, opp: dict, poss: float) -> dict:
    """Rates from AGGREGATED counts (never averages of per-game rates)."""
    two_a, two_m = own["fga"] - own["fg3a"], own["fgm"] - own["fg3m"]
    return {
        "efg": ratio(own["fgm"] + 0.5 * own["fg3m"], own["fga"]),
        "tov": ratio(own["tov"], own["fga"] + FT_POSS * own["fta"] + own["tov"]),
        "orb": ratio(own["orb"], own["orb"] + opp["drb"]),
        "drb": ratio(own["drb"], own["drb"] + opp["orb"]),
        "ftr": ratio(own["fta"], own["fga"]),
        "fg2": ratio(two_m, two_a),
        "fg3": ratio(own["fg3m"], own["fg3a"]),
        "fg3r": ratio(own["fg3a"], own["fga"]),
        "ft": ratio(own["ftm"], own["fta"]),
        "ppp": ratio(own["pts"], poss),
    }


def aggregate(rows: list[tuple[dict, dict]]) -> dict | None:
    """rows = [(game, side)] -> {n, w, l, off:{rates}, def:{rates of opponents}, tempo, counts}.  Games without a box score are
    counted in the record but not in the rates."""
    if not rows:
        return None
    own, opp = dict.fromkeys(SUM_KEYS, 0), dict.fromkeys(SUM_KEYS, 0)
    poss = minutes = 0.0
    w = l = boxed = 0
    for g, side in rows:
        me, them = g[side], g["away" if side == "home" else "home"]
        if me["pts"] > them["pts"]:
            w += 1
        else:
            l += 1
        if not (g.get("poss") and me["box"] and them["box"]):
            continue
        boxed += 1
        poss += g["poss"]
        minutes += g["minutes"]
        for k in SUM_KEYS:
            own[k] += me["box"].get(k) or 0
            opp[k] += them["box"].get(k) or 0
    out = {"n": len(rows), "boxed": boxed, "w": w, "l": l}
    if boxed:
        out["off"] = rates(own, opp, poss)
        out["def"] = rates(opp, own, poss)
        out["offEff"] = ratio(100 * own["pts"], poss, 1)
        out["defEff"] = ratio(100 * opp["pts"], poss, 1)
        out["netEff"] = ratio(100 * (own["pts"] - opp["pts"]), poss, 1)
        out["tempo"] = ratio(poss * 40, minutes, 1)
        out["counts"] = {"own": own, "opp": opp, "poss": round(poss, 1)}
    return out


def team_splits(games: list[dict], team_id: str) -> dict:
    mine = []
    for g in games:
        for side in ("home", "away"):
            if g[side]["id"] == team_id:
                mine.append((g, side))
    mine.sort(key=lambda r: r[0]["date"])
    pick = {
        "season": mine, "last3": mine[-3:], "last5": mine[-5:], "last10": mine[-10:],
        "home": [r for r in mine if not r[0]["neutral"] and r[1] == "home"],
        "away": [r for r in mine if not r[0]["neutral"] and r[1] == "away"],
        "neutral": [r for r in mine if r[0]["neutral"]],
        "conf": [r for r in mine if r[0]["confGame"]],
        "nonconf": [r for r in mine if not r[0]["confGame"]],
    }
    out = {}
    for name, rows in pick.items():
        a = aggregate(rows)
        if a:
            if name != "season":
                a.pop("counts", None)
            out[name] = a
    return out


def recent_results(games: list[dict], team_id: str, n: int = 6) -> list[dict]:
    out = []
    for g in games:
        for side, other in (("home", "away"), ("away", "home")):
            if g[side]["id"] == team_id:
                out.append({"day": g["day"], "opp": g[other]["abbr"] or g[other]["name"], "for": g[side]["pts"], "against": g[other]["pts"],
                            "site": "N" if g["neutral"] else ("H" if side == "home" else "A")})
    return out[-n:]
