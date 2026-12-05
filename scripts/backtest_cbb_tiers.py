"""Backtest: would a college-basketball (CBB) engine have an edge, and in which conference tier?  RESEARCH ONLY -- nothing here is wired into the engine.

Data (all free, ESPN public APIs; cached on disk so a re-run is instant):
  * results:  site.api scoreboard (groups=50 = Division I) for two seasons -- the prior season (2024-25) seeds the ratings, the test season (2025-26) is scored.
  * lines:    core API `.../events/{id}/competitions/{id}/odds` keeps the DraftKings OPEN and CLOSE spread / total / moneyline for finished games (the scoreboard does not).

Model (walk-forward, no look-ahead): ridge regression of points scored on team offence + opponent defence + home court, refit before every game day using only
earlier games, shrunk toward last season's final ratings (x PRIOR_KEEP, rosters churn).  Predicts a home margin and a total, which are turned into cover / over / win
probabilities with a normal curve whose width is measured on the same games.  A blend weight W mixes the model with the market line (W=1 pure model).

Tiers (ESPN conferenceId):  A both teams high-major (ACC SEC Big12 BigTen BigEast) | B both in the 10 top conferences, not A (adds A-10 MWC WCC AAC MVC) |
                            C one side in the 10, the other not (mismatch / "buy games") | D neither in the 10.

Run:  python3 scripts/backtest_cbb_tiers.py fetch [--cache DIR]      (slow the first time: ~6k odds calls)
      /usr/bin/python3 scripts/backtest_cbb_tiers.py run [--cache DIR]   (needs numpy)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import math
import sys
import time
import urllib.request
from pathlib import Path

BOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?limit=400&groups=50&dates={d}"
ODDS = "https://sports.core.api.espn.com/v2/sports/basketball/leagues/mens-college-basketball/events/{0}/competitions/{0}/odds"
SEASONS = {"2025": ("2024-11-04", "2025-04-08"), "2026": ("2025-11-03", "2026-04-08")}
HM = {"2", "23", "8", "7", "4"}                     # ACC SEC Big 12 Big Ten Big East
UM = {"3", "44", "29", "62", "18"}                  # A-10 Mountain West WCC AAC Missouri Valley
LAMBDA = 10.0                                       # ridge strength, in "games" of prior evidence per rating
PRIOR_KEEP = 0.6                                    # share of last season's rating carried into this one
PRIOR_LAMBDA = 3.0                                  # ridge used to fit last season's final ratings
MIN_GP = 8                                          # games each team must already have played before a game is scored ("mature")
DEFAULT_CACHE = Path.home() / ".cache" / "clairvoyance_cbb"


def _get(url, tries=4):
    for i in range(tries):
        try:
            return json.load(urllib.request.urlopen(url, timeout=30))
        except Exception:
            time.sleep(1.5 * (i + 1))
    return None


def _days(a, b):
    d, e = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
    while d <= e:
        yield d
        d += dt.timedelta(days=1)


def _game(e, day):
    c = e["competitions"][0]
    t = {x["homeAway"]: x for x in c["competitors"]}
    if "home" not in t or "away" not in t:
        return None
    try:
        hs, as_ = int(t["home"]["score"]), int(t["away"]["score"])
    except (KeyError, ValueError, TypeError):
        return None
    return {"id": e["id"], "day": day, "final": e["status"]["type"]["name"] == "STATUS_FINAL", "neutral": bool(c.get("neutralSite")), "conf_game": bool(c.get("conferenceCompetition")),
            "h": t["home"]["team"]["id"], "a": t["away"]["team"]["id"], "hc": t["home"]["team"].get("conferenceId"), "ac": t["away"]["team"].get("conferenceId"),
            "hn": t["home"]["team"]["displayName"], "an": t["away"]["team"]["displayName"], "hs": hs, "as": as_}


def fetch_boards(cache: Path, season: str):
    f = cache / f"boards_{season}.json"
    have = json.loads(f.read_text()) if f.exists() else {}
    todo = [d.isoformat() for d in _days(*SEASONS[season]) if d.isoformat() not in have]

    def one(day):
        j = _get(BOARD.format(d=day.replace("-", "")))
        return day, None if j is None else [g for g in (_game(e, day) for e in j.get("events", [])) if g]
    with cf.ThreadPoolExecutor(6) as ex:
        for day, games in ex.map(one, todo):
            if games is not None:
                have[day] = games
    f.write_text(json.dumps(have))
    print(f"boards {season}: {sum(len(v) for v in have.values())} games over {len(have)} days ({len(todo)} fetched)")


def _blk(item, which):
    try:
        hb, ab = item["homeTeamOdds"][which], item["awayTeamOdds"][which]
        ps = hb["pointSpread"]["american"]
        ps = 0.0 if ps in ("PK", "EVEN", "pk") else float(ps)
        return {"ps": ps, "sh": float(hb["spread"]["decimal"]), "sa": float(ab["spread"]["decimal"]), "mh": float(hb["moneyLine"]["decimal"]), "ma": float(ab["moneyLine"]["decimal"]),
                "tot": float(item[which]["total"]["american"]), "ov": float(item[which]["over"]["decimal"]), "un": float(item[which]["under"]["decimal"])}
    except (KeyError, TypeError, ValueError):
        return None


def fetch_odds(cache: Path):
    games = [g for day in json.loads((cache / "boards_2026.json").read_text()).values() for g in day if g["final"] and g["hc"] and g["ac"]]
    f = cache / "odds_2026.jsonl"
    have = {json.loads(l)["id"] for l in f.read_text().splitlines()} if f.exists() else set()
    todo = [g["id"] for g in games if g["id"] not in have]
    print(f"odds: {len(todo)} to fetch of {len(games)} D1-vs-D1 finals")

    def one(eid):
        j = _get(ODDS.format(eid))
        items = (j or {}).get("items") or []
        if not items:
            return {"id": eid, "none": True} if j is not None else None
        return {"id": eid, "open": _blk(items[0], "open"), "close": _blk(items[0], "close")}
    n = 0
    with cf.ThreadPoolExecutor(8) as ex, f.open("a") as out:
        for r in ex.map(one, todo):
            if r is not None:
                out.write(json.dumps(r) + "\n")
                n += 1
                if n % 500 == 0:
                    out.flush()
                    print(f"  ... {n}/{len(todo)}", flush=True)
    print("odds done")


# ── model ─────────────────────────────────────────────────────────────────────────────────────────────────
def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def tier(g):
    h, a = g["hc"], g["ac"]
    if h in HM and a in HM:
        return "A_HM"
    if h in HM | UM and a in HM | UM:
        return "B_TOP10"
    if h in HM | UM or a in HM | UM:
        return "C_MIXED"
    return "D_LOW"


class Ridge:
    def __init__(self, np, n, mu):
        self.np, self.n, self.mu = np, n, mu
        self.xtx = np.zeros((2 * n + 1, 2 * n + 1))
        self.xty = np.zeros(2 * n + 1)

    def add(self, g, idx):
        np, n = self.np, self.n
        h, a = idx[g["h"]], idx[g["a"]]
        hc = 0.0 if g["neutral"] else 0.5
        for off, dfn, pts, hca in ((h, a, g["hs"], hc), (a, h, g["as"], -hc)):
            cols = [off, n + dfn, 2 * n]
            vals = [1.0, 1.0, hca]
            for i, vi in zip(cols, vals):
                self.xty[i] += vi * (pts - self.mu)
                for j, vj in zip(cols, vals):
                    self.xtx[i, j] += vi * vj

    def solve(self, lam, prior=None):
        np, n = self.np, self.n
        L = np.full(2 * n + 1, lam)
        L[2 * n] = 0.01
        th0 = np.zeros(2 * n + 1) if prior is None else prior
        return np.linalg.solve(self.xtx + np.diag(L), self.xty + L * th0)


def run(cache: Path, report_it: bool = True):
    import numpy as np
    b25 = json.loads((cache / "boards_2025.json").read_text())
    b26 = json.loads((cache / "boards_2026.json").read_text())
    ok = lambda g: g["final"] and g["hc"] and g["ac"]
    g25 = [g for d in sorted(b25) for g in b25[d] if ok(g)]
    teams = sorted({g[k] for g in g25 for k in ("h", "a")} | {g[k] for d in b26 for g in b26[d] if ok(g) for k in ("h", "a")})
    idx = {t: i for i, t in enumerate(teams)}
    n = len(teams)
    mu = sum(g["hs"] + g["as"] for g in g25) / (2 * len(g25))
    prev = Ridge(np, n, mu)
    for g in g25:
        prev.add(g, idx)
    th_prev = prev.solve(PRIOR_LAMBDA)
    prior = th_prev * PRIOR_KEEP
    prior[2 * n] = th_prev[2 * n]
    print(f"teams {n}, prior-season games {len(g25)}, mu {mu:.1f}, fitted home court {th_prev[2 * n]:.2f} pts")

    odds = {}
    for l in (cache / "odds_2026.jsonl").read_text().splitlines():
        r = json.loads(l)
        if not r.get("none") and r.get("open") and r.get("close"):
            odds[r["id"]] = r
    cur = Ridge(np, n, mu)
    gp = dict.fromkeys(teams, 0)
    rows = []
    for day in sorted(b26):
        games = [g for g in b26[day] if ok(g)]
        th = cur.solve(LAMBDA, prior)
        for g in games:
            if g["id"] not in odds:
                continue
            h, a = idx[g["h"]], idx[g["a"]]
            hca = 0.0 if g["neutral"] else th[2 * n]
            hp = mu + th[h] + th[n + a] + hca / 2
            ap = mu + th[a] + th[n + h] - hca / 2
            rows.append({"g": g, "m": hp - ap, "t": hp + ap, "o": odds[g["id"]], "gp": min(gp[g["h"]], gp[g["a"]]), "tier": tier(g)})
        for g in games:
            cur.add(g, idx)
            gp[g["h"]] += 1
            gp[g["a"]] += 1
    print(f"scored games with lines: {len(rows)}")
    if report_it:
        report(rows)
    return rows


# ── evaluation ────────────────────────────────────────────────────────────────────────────────────────────
def _sd(xs):
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


def picks(rows, which, w, sig_m, sig_t):
    """one candidate pick per game per market: the side the (blended) model likes, at the line/price of `which` (open|close)"""
    out = []
    for r in rows:
        g, o = r["g"], r["o"][which]
        L = -o["ps"]                                         # market's expected home margin
        mb = w * r["m"] + (1 - w) * L
        tb = w * r["t"] + (1 - w) * o["tot"]
        am, at = g["hs"] - g["as"], g["hs"] + g["as"]
        base = {"tier": r["tier"], "gp": r["gp"], "neutral": g["neutral"], "spread": abs(o["ps"]), "day": g["day"]}
        # spread
        p = phi((mb - L) / sig_m)
        side, pr, price = ("home", p, o["sh"]) if p >= 0.5 else ("away", 1 - p, o["sa"])
        edge = am + o["ps"]
        if edge != 0:
            out.append({**base, "mkt": "SPREAD", "p": pr, "price": price, "win": (edge > 0) == (side == "home"), "gap": abs(r["m"] - L)})
        # total
        p = phi((tb - o["tot"]) / sig_t)
        side, pr, price = ("over", p, o["ov"]) if p >= 0.5 else ("under", 1 - p, o["un"])
        if at != o["tot"]:
            out.append({**base, "mkt": "TOTAL", "p": pr, "price": price, "win": (at > o["tot"]) == (side == "over"), "gap": abs(r["t"] - o["tot"])})
        # moneyline
        p = phi(mb / sig_m)
        side, pr, price = ("home", p, o["mh"]) if p >= 0.5 else ("away", 1 - p, o["ma"])
        if am != 0:
            out.append({**base, "mkt": "ML", "p": pr, "price": price, "win": (am > 0) == (side == "home"), "gap": abs(r["m"] - L)})
    return out


BUCKETS = [(0.50, 0.55), (0.55, 0.60), (0.60, 0.65), (0.65, 0.70), (0.70, 0.80), (0.80, 1.01)]


def table(ps, title):
    print(f"\n{title}")
    print(f"{'':10s}{'bucket':>11s}{'n':>6s}{'win%':>7s}{'avg p':>7s}{'ROI%':>8s}")
    for mk in ("SPREAD", "TOTAL", "ML"):
        for lo, hi in BUCKETS:
            s = [x for x in ps if x["mkt"] == mk and lo <= x["p"] < hi]
            if len(s) < 15:
                continue
            wr = sum(x["win"] for x in s) / len(s)
            roi = sum((x["price"] - 1) if x["win"] else -1 for x in s) / len(s)
            print(f"{mk:10s}{lo:.2f}-{min(hi, 1):.2f}{len(s):6d}{100 * wr:7.1f}{100 * sum(x['p'] for x in s) / len(s):7.1f}{100 * roi:8.1f}")


def report(rows):
    am = [r["g"]["hs"] - r["g"]["as"] for r in rows]
    sig_m = _sd([a + r["o"]["close"]["ps"] for a, r in zip(am, rows)])
    sig_t = _sd([r["g"]["hs"] + r["g"]["as"] - r["o"]["close"]["tot"] for r in rows])
    mae = lambda xs: sum(abs(x) for x in xs) / len(xs)
    print(f"\nsigma (market-relative, measured): margin {sig_m:.2f}  total {sig_t:.2f}")
    print("\nACCURACY of the predicted margin vs the real result (mean absolute error, points; lower is better)")
    print(f"{'tier':10s}{'games':>7s}{'model':>8s}{'mkt open':>10s}{'mkt close':>10s}{'model-vs-close corr':>22s}")
    for t in ("ALL", "A_HM", "B_TOP10", "C_MIXED", "D_LOW"):
        s = [(a, r) for a, r in zip(am, rows) if (t == "ALL" or r["tier"] == t) and r["gp"] >= MIN_GP]
        mm = mae([a - r["m"] for a, r in s]); mo = mae([a + r["o"]["open"]["ps"] for a, r in s]); mc = mae([a + r["o"]["close"]["ps"] for a, r in s])
        xs, ys = [r["m"] for _, r in s], [-r["o"]["close"]["ps"] for _, r in s]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        corr = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
        print(f"{t:10s}{len(s):7d}{mm:8.2f}{mo:10.2f}{mc:10.2f}{corr:22.3f}")
    mature = [r for r in rows if r["gp"] >= MIN_GP]
    print(f"\nscored games {len(rows)}; mature (both teams >= {MIN_GP} games played) {len(mature)}; tiers: " + ", ".join(f"{t} {sum(1 for r in mature if r['tier'] == t)}" for t in ("A_HM", "B_TOP10", "C_MIXED", "D_LOW")))
    for which in ("open", "close"):
        for w in (1.0, 0.5):
            ps = [x for x in picks(mature, which, w, sig_m, sig_t)]
            for t in ("A_HM", "B_TOP10", "C_MIXED", "D_LOW"):
                table([x for x in ps if x["tier"] == t], f"=== tier {t} | bet at {which.upper()} line | model weight {w} ===")
            comb = [x for x in ps if x["tier"] in ("A_HM", "B_TOP10") and x["spread"] <= 14]
            table(comb, f"=== A+B combined, spread <= 14 | bet at {which.upper()} line | model weight {w} ===")
    # does the model disagreeing with the market pay?  (pure model, open line, spread + total)
    print("\nDISAGREEMENT test (pure model, bet the model's side at the OPEN line): ATS / over-under win% when |model - market| is large")
    ps = picks(mature, "open", 1.0, sig_m, sig_t)
    print(f"{'tier':10s}{'market':8s}" + "".join(f"{'gap>=' + str(g):>12s}" for g in (0, 2, 3, 4, 6)))
    for t in ("A_HM", "B_TOP10", "C_MIXED", "D_LOW"):
        for mk in ("SPREAD", "TOTAL"):
            cells = []
            for gap in (0, 2, 3, 4, 6):
                s = [x for x in ps if x["tier"] == t and x["mkt"] == mk and x["gap"] >= gap]
                cells.append(f"{100 * sum(x['win'] for x in s) / len(s):5.1f}% n{len(s):<4d}" if len(s) >= 20 else "      -     ")
            print(f"{t:10s}{mk:8s}" + "".join(f"{c:>12s}" for c in cells))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("fetch", "run"))
    ap.add_argument("--cache", default=str(DEFAULT_CACHE))
    a = ap.parse_args()
    cache = Path(a.cache)
    cache.mkdir(parents=True, exist_ok=True)
    if a.cmd == "fetch":
        for s in SEASONS:
            fetch_boards(cache, s)
        fetch_odds(cache)
    else:
        run(cache)
