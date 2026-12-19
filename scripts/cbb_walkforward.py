#!/usr/bin/env python3
"""Chronological walk-forward validation on 2026-27 games only.

For every game day: ratings and team rates are refitted from games BEFORE that day, the app's simulator prices each game, and the
result is scored.  Compared against (a) a plain unadjusted current-season efficiency model and (b) the no-vig market.

  python3 scripts/cbb_walkforward.py --cache data/cbb_cache --push-fitted

Spread settings (how much scores spread out) are fitted on the first part of the window and reported on the later, held-out part.
Historical lines come from ESPN's core odds endpoint (DraftKings open and close).  It does not record what was on screen at any
particular moment, so betting figures below are against the first listed price and the close -- NOT a record of bets placed.
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cbb_build import teams_doc                                                    # noqa: E402
from _cbb_common import (ROOT, atomic_write_json, covered_team_ids, eligibility, iso_now, load_config, log, sample_gate,  # noqa: E402
                         season_ok)
from _cbb_pbp import ASSUMED_LEAGUE, analyze, read_columns                          # noqa: E402
from _cbb_ratings import build_games                                                # noqa: E402
from _cbb_sources import (american, download, fetch_core_odds, load_schedule, load_team_box)  # noqa: E402

FIT_FROM, HOLDOUT_FROM = "2026-11-16", "2026-12-01"
MIN_GAMES = 4


def dec(a):
    return 1 + a / 100 if a > 0 else 1 + 100 / -a


def novig(a, b):
    if not a or not b:
        return None
    x, y = 1 / dec(a), 1 / dec(b)
    return x / (x + y)


def tier(p: float, e: float) -> str:
    """The same thresholds as tier() in docs/app.html (test_cbb_pipeline.py checks they stay equal)."""
    if p >= .67 and e >= .05:
        return "PREMIUM"
    if p >= .62 and e >= .03:
        return "OPTIMAL"
    if p >= .55 and e >= .01:
        return "LEAN"
    return "SKIP"


def run_engine(cfg, docs, games, fitted, trials):
    payload = json.dumps({"cfg": cfg, "fitted": fitted, "trials": trials, "docs": docs, "games": games})
    r = subprocess.run(["node", str(ROOT / "scripts" / "cbb_node_runner.js")], input=payload, capture_output=True, text=True,
                       timeout=3600, check=True)
    return json.loads(r.stdout)["results"]


def mean(v):
    return sum(v) / len(v) if v else None


def rnd(x, n=4):
    return None if x is None else round(x, n)


def prob_metrics(pairs):
    """pairs = [(p_home, home_won)] -> Brier, log loss, calibration by predicted-favourite decile."""
    if not pairs:
        return None
    brier = mean([(p - y) ** 2 for p, y in pairs])
    ll = mean([-math.log(min(max(p if y else 1 - p, 1e-6), 1)) for p, y in pairs])
    bins = {}
    for p, y in pairs:
        fp, fy = (p, y) if p >= .5 else (1 - p, 1 - y)
        k = min(9, int(fp * 10))
        bins.setdefault(k, []).append((fp, fy))
    cal = [{"from": k / 10, "n": len(v), "predicted": rnd(mean([a for a, _ in v]), 3), "won": rnd(mean([b for _, b in v]), 3)}
           for k, v in sorted(bins.items())]
    return {"n": len(pairs), "brier": rnd(brier), "logLoss": rnd(ll), "calibration": cal}


def roi_block(bets):
    """Flat stake per bet.  ROI = profit / amount staked; drawdown = worst peak-to-trough fall as a share of everything staked."""
    if not bets:
        return {"n": 0}
    total = peak = dd = 0.0
    for b in sorted(bets, key=lambda b: (b["day"], b["id"])):
        total += b["ret"]
        peak = max(peak, total)
        dd = max(dd, peak - total)
    w = sum(b["ret"] > 0 for b in bets)
    l = sum(b["ret"] < 0 for b in bets)
    clv = [b["clv"] for b in bets if b.get("clv") is not None]
    pts = [b["linePts"] for b in bets if b.get("linePts") is not None]
    return {"n": len(bets), "w": w, "l": l, "push": len(bets) - w - l, "winPct": rnd(w / max(1, w + l), 3), "roi": rnd(total / len(bets), 4),
            "maxDrawdownPctOfStaked": rnd(dd / len(bets), 4), "avgClv": rnd(mean(clv)), "clvN": len(clv),
            "avgLineMovePts": rnd(mean(pts), 2), "beatCloseShare": rnd(sum(p > 0 for p in pts) / len(pts), 3) if pts else None}


def bets_for(row, res, price_key="open", app_rules=False):
    """The best side of each market that clears the LEAN grade at the given price, refusing large disagreements with the market.
    app_rules = the app's sample gates too: nothing under 7 games a side, and half the allowed disagreement for 7-9."""
    max_gap = row["maxGap"]
    if app_rules:
        if row["gate"] in ("collect", "experimental"):
            return []
        max_gap *= 0.5 if row["gate"] == "review" else 1
    o = row["odds"].get(price_key) or {}
    close = row["odds"].get("close") or {}
    out = []
    margin, total = row["margin"], row["total"]
    markets = {
        "ML": [("home", o.get("homeML"), o.get("awayML"), "mlH", margin), ("away", o.get("awayML"), o.get("homeML"), "mlA", -margin)],
        "SPREAD": ([("home", o.get("spreadHomeOdds"), o.get("spreadAwayOdds"), "spH", margin + o["spread"]),
                    ("away", o.get("spreadAwayOdds"), o.get("spreadHomeOdds"), "spA", -(margin + o["spread"]))] if o.get("spread") is not None else []),
        "TOTAL": ([("over", o.get("overOdds"), o.get("underOdds"), "ov", total - o["total"]),
                   ("under", o.get("underOdds"), o.get("overOdds"), "un", o["total"] - total)] if o.get("total") is not None else []),
    }
    for market, sides in markets.items():
        best = None
        for side, price, other, key, result in sides:
            line = res["lines"].get(f"{price_key}:{key}")
            if not price or line is None:
                continue
            ev = line["win"] * (dec(price) - 1) - line["loss"]
            mkt = novig(price, other)
            share = line["win"] / max(1e-9, line["win"] + line["loss"])
            if tier(share, ev) == "SKIP" or mkt is None or abs(share - mkt) > max_gap:
                continue
            if best is None or ev > best["ev"]:
                ret = dec(price) - 1 if result > 0 else (0 if result == 0 else -1)
                best = {"id": row["id"], "day": row["day"], "market": market, "side": side, "ev": ev, "ret": ret, "gate": row["gate"],
                        "p": share, "price": price}
                if price_key == "open":
                    best.update(clv_of(market, side, o, close))
        if best:
            out.append(best)
    return out


def clv_of(market, side, taken, close):
    """Closing line value against ESPN's DraftKings close.  Price CLV only when the line did not move; otherwise points moved."""
    out = {"clv": None, "linePts": None}
    if market == "ML":
        a, b = (close.get("homeML"), close.get("awayML")) if side == "home" else (close.get("awayML"), close.get("homeML"))
        p = novig(a, b)
        if p is not None:
            out["clv"] = p * dec(taken["homeML" if side == "home" else "awayML"]) - 1
        return out
    key, a_key, b_key = ("spread", "spreadHomeOdds", "spreadAwayOdds") if market == "SPREAD" else ("total", "overOdds", "underOdds")
    if close.get(key) is None:
        return out
    move = close[key] - taken[key]
    out["linePts"] = -move if side in ("home", "over") and market == "SPREAD" else (move if side in ("over", "away") else -move)
    if abs(move) < 1e-9:
        mine, other = (a_key, b_key) if side in ("home", "over") else (b_key, a_key)
        p = novig(close.get(mine), close.get(other))
        if p is not None and taken.get(mine):
            out["clv"] = p * dec(taken[mine]) - 1
    return out


def point_block(rows, key_m, key_t):
    m = [(r["margin"] - r[key_m]) for r in rows if r.get(key_m) is not None]
    t = [(r["total"] - r[key_t]) for r in rows if r.get(key_t) is not None]
    return {"marginN": len(m), "marginMae": rnd(mean([abs(x) for x in m]), 3), "marginRmse": rnd(math.sqrt(mean([x * x for x in m])), 3) if m else None,
            "totalN": len(t), "totalMae": rnd(mean([abs(x) for x in t]), 3), "totalRmse": rnd(math.sqrt(mean([x * x for x in t])), 3) if t else None}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default=str(ROOT / "data" / "cbb_cache"))
    ap.add_argument("--out", default=str(ROOT / "docs" / "cbb_validation.json"))
    ap.add_argument("--trials", type=int, default=10000)
    ap.add_argument("--no-download", action="store_true")
    a = ap.parse_args(argv)
    cfg = load_config()
    cache = Path(a.cache)
    season = cfg["season"]
    if not a.no_download:
        for kind in ("schedule", "team_box", "pbp"):
            r = download(kind, season, cache)
            log(f"{kind}: changed={r['changed']} error={r['error']}")
    sched = load_schedule(cache / f"mbb_schedule_{season}.csv")
    games = build_games(sched, load_team_box(cache / f"team_box_{season}.csv"), season_ok, cfg)
    covered = covered_team_ids(sched, cfg)

    # league constants from games played BEFORE the window opens, so nothing from the scored games feeds the simulator
    pbp_league = dict(ASSUMED_LEAGUE)
    cols = read_columns(cache / f"play_by_play_{season}.parquet") if (cache / f"play_by_play_{season}.parquet").exists() else None
    if cols:
        pbp_league = analyze(cols, {g["id"] for g in games if g["day"] < FIT_FROM})["league"]
    log(f"league constants: {pbp_league['source']}")

    days = sorted({g["day"] for g in games if g["day"] >= FIT_FROM})
    docs, rows = {}, []
    for d in days:
        doc = teams_doc(games, cfg, pbp_league, before_day=d)
        docs[d] = doc
        for g in (x for x in games if x["day"] == d):
            h, v = doc["teams"].get(g["home"]["id"]), doc["teams"].get(g["away"]["id"])
            if not h or not v or min(h["n"], v["n"]) < MIN_GAMES:
                continue
            rows.append({"id": g["id"], "day": d, "home": g["home"]["id"], "away": g["away"]["id"], "neutral": g["neutral"],
                         "margin": g["home"]["pts"] - g["away"]["pts"], "total": g["home"]["pts"] + g["away"]["pts"],
                         "gate": sample_gate(h["n"], v["n"], cfg), "maxGap": cfg["recommend"]["maxModelMarketGap"],
                         "elig": eligibility(g, covered), "odds": {"open": {}, "close": {}}})
    log(f"{len(rows)} games to score over {len(days)} days")

    # ── historical lines for eligible games (cached; one small request per game, once) ──
    odds_path = cache / "odds_history.json"
    hist = json.loads(odds_path.read_text()) if odds_path.exists() else {}
    want = [r for r in rows if r["elig"] != "skip" and r["id"] not in hist]
    log(f"fetching lines for {len(want)} games ({len(hist)} cached)")
    for i, r in enumerate(want):
        try:
            hist[r["id"]] = fetch_core_odds(r["id"])
        except Exception as exc:
            log(f"  lines {r['id']} failed: {exc}")
        if i % 100 == 99:
            odds_path.write_text(json.dumps(hist))
            log(f"  {i + 1}/{len(want)}")
        time.sleep(0.12)
    odds_path.write_text(json.dumps(hist))
    for r in rows:
        r["odds"] = hist.get(r["id"]) or {"open": {}, "close": {}}
        lines = []
        for k in ("open", "close"):
            o = r["odds"].get(k) or {}
            if o.get("spread") is not None:
                lines += [{"key": f"{k}:spH", "market": "spread", "side": "home", "line": o["spread"]},
                          {"key": f"{k}:spA", "market": "spread", "side": "away", "line": o["spread"]}]
            if o.get("total") is not None:
                lines += [{"key": f"{k}:ov", "market": "total", "side": "over", "line": o["total"]},
                          {"key": f"{k}:un", "market": "total", "side": "under", "line": o["total"]}]
            lines += [{"key": f"{k}:mlH", "market": "ml", "side": "home", "line": 0}, {"key": f"{k}:mlA", "market": "ml", "side": "away", "line": 0}]
        r["lines"] = lines

    def game_req(rs):
        return [{k: r[k] for k in ("id", "day", "home", "away", "neutral", "lines")} for r in rs]

    # ── fit the spread settings on the first part of the window only ──
    fit_rows = [r for r in rows if r["day"] < HOLDOUT_FROM]
    base_fit = {"durationScale": 1.017, "scoreStateBeta": 0.1, "tempoSdScale": 1.0, "gameShootingSd": 0.0}
    sample = fit_rows[:: max(1, len(fit_rows) // 160)]
    sample_docs = {d: docs[d] for d in {r["day"] for r in sample}}

    def spread_error(params):
        res = run_engine(cfg, sample_docs, game_req(sample), params, 3000)
        m = mean([(r["margin"] - res[r["id"]]["margin"]) ** 2 for r in sample]) / mean([res[r["id"]]["marginSd"] ** 2 for r in sample])
        t = mean([(r["total"] - res[r["id"]]["total"]) ** 2 for r in sample]) / mean([res[r["id"]]["totalSd"] ** 2 for r in sample])
        pts = mean([res[r["id"]]["total"] for r in sample])
        return m, t, pts, res

    fitted = dict(base_fit)
    trials_log = []
    best = None
    for beta in (0.0, 0.05, 0.1, 0.15, 0.2, 0.25):
        m, t, _p, _r = spread_error({**fitted, "scoreStateBeta": beta})
        trials_log.append({"scoreStateBeta": beta, "marginErrorOverModelVariance": rnd(m, 3)})
        if best is None or abs(math.log(m)) < best[0]:
            best = (abs(math.log(m)), beta)
    fitted["scoreStateBeta"] = best[1]
    best = None
    for ts in (1.0, 0.7, 0.4, 0.2):
        m, t, _p, _r = spread_error({**fitted, "tempoSdScale": ts})
        trials_log.append({"tempoSdScale": ts, "totalErrorOverModelVariance": rnd(t, 3)})
        if best is None or abs(math.log(t)) < best[0]:
            best = (abs(math.log(t)), ts)
    fitted["tempoSdScale"] = best[1]
    log(f"fitted on {len(sample)} games before {HOLDOUT_FROM}: {fitted}")

    res = run_engine(cfg, docs, game_req(rows), fitted, a.trials)
    rows = [r for r in rows if r["id"] in res]

    # ── baselines on the same games ──
    for r in rows:
        x = res[r["id"]]
        r["mMargin"], r["mTotal"] = x["margin"], x["total"]
        doc = docs[r["day"]]
        h, v = doc["teams"][r["home"]], doc["teams"][r["away"]]
        lg = doc["league"]
        sh, sv = h["rates"], v["rates"]
        pace = (h["adjT"] + v["adjT"]) / 2
        e_h = (sh["off"]["ppp"] + sv["def"]["ppp"]) / 2
        e_v = (sv["off"]["ppp"] + sh["def"]["ppp"]) / 2
        home_edge = 0 if r["neutral"] else 2 * lg["hca"] * pace / 100
        r["sMargin"], r["sTotal"] = (e_h - e_v) * pace + home_edge, (e_h + e_v) * pace
        for k in ("open", "close"):
            o = r["odds"].get(k) or {}
            r[f"{k}Margin"] = None if o.get("spread") is None else -o["spread"]
            r[f"{k}Total"] = o.get("total")
            r[f"{k}P"] = novig(o.get("homeML"), o.get("awayML"))
    fit_simple = [r for r in rows if r["day"] < HOLDOUT_FROM]
    simple_sd = math.sqrt(mean([(r["margin"] - r["sMargin"]) ** 2 for r in fit_simple])) if fit_simple else 13.0
    phi = lambda z: 0.5 * (1 + math.erf(z / math.sqrt(2)))

    def block(rs):
        priced = [r for r in rs if r["closeP"] is not None]
        cover = {}
        for i, level in enumerate((80, 90, 95)):
            cover[f"margin{level}"] = rnd(mean([res[r["id"]]["marginPi"][i][0] <= r["margin"] <= res[r["id"]]["marginPi"][i][1] for r in rs]), 3)
            cover[f"total{level}"] = rnd(mean([res[r["id"]]["totalPi"][i][0] <= r["total"] <= res[r["id"]]["totalPi"][i][1] for r in rs]), 3)
        won = lambda r: 1 if r["margin"] > 0 else 0
        bets_open = [b for r in rs if r["elig"] != "skip" for b in bets_for(r, res[r["id"]], "open")]
        bets_close = [b for r in rs if r["elig"] != "skip" for b in bets_for(r, res[r["id"]], "close")]
        bets_app = [b for r in rs if r["elig"] != "skip" for b in bets_for(r, res[r["id"]], "open", app_rules=True)]
        return {
            "games": len(rs), "pricedGames": len(priced),
            "model": {"winProb": prob_metrics([(res[r["id"]]["pHome"], won(r)) for r in rs]), "points": point_block(rs, "mMargin", "mTotal"),
                      "intervalCoverage": cover},
            "baselineSimpleEfficiency": {"winProb": prob_metrics([(phi(r["sMargin"] / simple_sd), won(r)) for r in rs]),
                                         "points": point_block(rs, "sMargin", "sTotal")},
            "onPricedGames": {
                "model": {"winProb": prob_metrics([(res[r["id"]]["pHome"], won(r)) for r in priced]),
                          "points": point_block(priced, "mMargin", "mTotal")},
                "marketOpen": {"winProb": prob_metrics([(r["openP"], won(r)) for r in priced if r["openP"] is not None]),
                               "points": point_block(priced, "openMargin", "openTotal")},
                "marketClose": {"winProb": prob_metrics([(r["closeP"], won(r)) for r in priced]),
                                "points": point_block(priced, "closeMargin", "closeTotal")},
            },
            "atFirstListedPrice": {"all": roi_block(bets_open), **{m: roi_block([b for b in bets_open if b["market"] == m]) for m in ("ML", "SPREAD", "TOTAL")},
                                   "tenPlusGames": roi_block([b for b in bets_open if b["gate"] == "evaluate"])},
            "asTheAppWould": {"all": roi_block(bets_app), **{m: roi_block([b for b in bets_app if b["market"] == m]) for m in ("ML", "SPREAD", "TOTAL")}},
            "atClosingPrice": {"all": roi_block(bets_close), **{m: roi_block([b for b in bets_close if b["market"] == m]) for m in ("ML", "SPREAD", "TOTAL")}},
        }

    out = {
        "generated_at": iso_now(), "season": cfg["seasonLabel"], "modelVersion": cfg["model"]["version"], "trials": a.trials,
        "window": {"fitFrom": FIT_FROM, "holdoutFrom": HOLDOUT_FROM, "to": days[-1] if days else None, "minGamesPerTeam": MIN_GAMES},
        "leagueConstants": pbp_league["source"], "fitted": fitted, "fitTrials": trials_log,
        "all": block(rows), "holdout": block([r for r in rows if r["day"] >= HOLDOUT_FROM]),
        "byGate": {g: block([r for r in rows if r["gate"] == g]) for g in ("experimental", "review", "evaluate") if any(r["gate"] == g for r in rows)},
        "caveats": [
            "2026-27 games only; no prior-season data, priors or parameters.",
            "Ridge strengths were chosen by comparing walk-forward error over this same window, so those figures are not fully out of sample.",
            "Spread settings were fitted on games before the holdout date and are out of sample only in the holdout block.",
            "Lines are ESPN-reported DraftKings open and close. What was on screen at any particular time was not recorded, so ROI here is a "
            "research figure, not a betting record.",
            "The betting figures do not apply the app's sensitivity check or its probability ceiling on spreads and totals.",
            "Bulk files do not record when a box score was corrected; a later correction is treated as if it were known at the time.",
        ],
    }
    atomic_write_json(Path(a.out), out, compact=False)
    h = out["holdout"]
    log(f"holdout games {h['games']} (priced {h['pricedGames']})")
    for name, b in (("model", h["onPricedGames"]["model"]), ("market open", h["onPricedGames"]["marketOpen"]), ("market close", h["onPricedGames"]["marketClose"])):
        log(f"  {name:13} brier {b['winProb']['brier'] if b['winProb'] else None} marginMAE {b['points']['marginMae']} totalMAE {b['points']['totalMae']}")
    log(f"  bets at first price: {h['atFirstListedPrice']['all']}")
    log(f"  bets under the app's gates: {h['asTheAppWould']['all']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
