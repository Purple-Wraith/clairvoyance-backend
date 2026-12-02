#!/usr/bin/env python3
"""Backtest behind the 2026-12-01 nhlMC expected-goals change (docs/app.html NHL_GF_EXP / NHL_GA_EXP / _NHL_LAM_NORM, `fin` removed).

    python3 scripts/backtest_nhl_lambda.py            # needs numpy + playwright (CV_CHROME_CHANNEL=chrome to use the installed Chrome)

What it does.  The real page is loaded (docs/app.html?nosb=1), every FINISHED 2026-27 NHL game in docs/nhl_schedule.json becomes two team-games, and for each one the log of every
multiplier in nhlMC's lambda is recorded (own scoring rate gf, opponent goals-against ga, hv xG ratings, goalie composite glv, special teams st, zone z, shot quality sq, the old
`fin`).  A candidate formula is then  lambda = exp(sum_k e_k * log factor_k) * home factor * norm  and is scored by the Brier score of the Poisson win probability, the Poisson
log-likelihood of the goals, and the slope of actual total on projected total (1.0 = right amount of spread).  `norm` is solved so the BOOK-basis projected total (regulation mean +
.57 x P(tie), the OT goal) equals the real mean total minus the shootout goal (.43 x P(tie)).

Two honest regimes (the leave-one-game-out variant was dropped: removing a game from a team's own season mean makes that mean mechanically anti-correlated with the game, which biases every
rate coefficient LOW):
  in    -- the page's season-to-date inputs as they are today.  Leaks: gf60 / ga60 / gsax contain the game being predicted, so goal-rate terms look better than they are.
  pit   -- gf and ga rebuilt from the schedule file with ONLY the games played before each game (>= PIT_MIN prior games for both teams); hv / st / glv stay the season-to-date snapshot
           (process stats, not outcomes of the game itself, but they know the rest of the season).  Goal-rate terms are fully out of sample here.
"""
from __future__ import annotations

import functools
import http.server
import json
import math
import os
import sys
import threading
from pathlib import Path

import numpy as np
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
HFA = .055
PIT_MIN = 10

JS = r"""
() => {
 const G=_NHL_SCHEDULE_DATA.games.filter(g=>g.state==='post'&&g.homeScore!=null);
 const finRaw={};for(const k of Object.keys(NHL)){const m=MONEYPUCK.teams&&MONEYPUCK.teams[k]&&MONEYPUCK.teams[k]['5on5'];if(m&&m.xgf60!=null&&NHL[k].gf60!=null)finRaw[k]=NHL[k].gf60-m.xgf60;}
 const fv=Object.values(finRaw),fm=fv.reduce((a,b)=>a+b,0)/fv.length,fsd=Math.sqrt(fv.reduce((a,b)=>a+(b-fm)**2,0)/fv.length);
 const sqAdj=v=>Math.max(.95,Math.min(1.05,1+v)),stAdj=v=>Math.max(.94,Math.min(1.06,1+v)),hvTerm=(o,d)=>Math.max(-.08,Math.min(.08,(o-d)*.055));
 const cs=T=>T._syntheticEntry?Math.max(0,Math.min(1,1-(T.priorW||0))):1;
 const gcv=(T,c)=>(T.gsax??0)*.7*c+(T.sv!=null?(T.sv-.91)*100*.18:0)+(T.hdsv!=null?(T.hdsv-.90)*100*.12*c:0);
 const comp=(t,o,y)=>{const T=NHL[t],O=NHL[o],c=cs(T),co=cs(O),L=_nhlLiveCf(t);
   const pp=((T.pp??_NHL_LG_PP)-_NHL_LG_PP)*.5-((O.pk??_NHL_LG_PK)-_NHL_LG_PK)*.5;
   const cf=L?.cfPct!=null?L.cfPct*100:50,hd=L?.hdcfPct!=null?L.hdcfPct*100:50;
   const m=MONEYPUCK.teams&&MONEYPUCK.teams[t]&&MONEYPUCK.teams[t]['5on5'];
   return{y,gf60:T.gf60,ga60opp:O.ga60,gf:Math.log(T.gf60),ga:Math.log(Math.max(.9,Math.min(1.1,Math.sqrt(O.ga60/_NHL_LG_GA60)))),
     hv:Math.log(1+hvTerm(T.hv.off*c,O.hv.def*co)),fin:Math.log(1+T.hv.fin*c*.04),glv:Math.log(Math.max(.87,Math.min(1.13,1-gcv(O,co)/80))),
     z:Math.log(1+((T.edge?.zone_off||50)-50)*.006),st:Math.log(stAdj(pp)),sq:Math.log(sqAdj(((cf-50)+(hd-50))/2*.002*c)),
     xgf60:m?m.xgf60:null,finmeta:[fm,fsd],c};};
 return G.filter(g=>NHL[g.home]&&NHL[g.away]).map(g=>({id:g.id,date:g.date,home:g.home,away:g.away,hs:g.homeScore,as:g.awayScore,H:comp(g.home,g.away,g.homeScore),A:comp(g.away,g.home,g.awayScore)}));
}
"""


def extract():
    class Q(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Q, directory=str(DOCS)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    with sync_playwright() as pw:
        kw = {"channel": os.environ["CV_CHROME_CHANNEL"]} if os.environ.get("CV_CHROME_CHANNEL") else {}
        b = pw.chromium.launch(**kw)
        pg = b.new_page()
        pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith("http://127.0.0.1") else r.abort())
        pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/app.html?nosb=1&nosw=1", wait_until="domcontentloaded")
        pg.wait_for_function("typeof nhlMC==='function'&&typeof NHL!=='undefined'&&Object.keys(NHL).length>20&&typeof MONEYPUCK!=='undefined'&&MONEYPUCK.teams&&Object.keys(MONEYPUCK.teams).length>20", timeout=90000)
        pg.wait_for_timeout(5000)
        rows = pg.evaluate(JS)
        b.close()
    srv.shutdown()
    return rows


def pit_rows(rows):
    """Replace gf / ga / fin with versions built ONLY from games played before each game; drop games where either team has < PIT_MIN prior games."""
    hist: dict = {}
    out = []
    for r in sorted(rows, key=lambda r: r["date"]):
        h, a = hist.get(r["home"], []), hist.get(r["away"], [])
        if min(len(h), len(a)) >= PIT_MIN:
            x = json.loads(json.dumps(r))
            for side, mine, opp_hist in (("H", h, a), ("A", a, h)):
                c = x[side]
                gf = sum(g[0] for g in mine) / len(mine)
                ga_opp = sum(g[1] for g in opp_hist) / len(opp_hist)
                c["gf"] = math.log(gf)
                c["ga"] = math.log(max(.9, min(1.1, math.sqrt(ga_opp / 3.0))))
                fm, fsd = c["finmeta"]
                z = max(-2, min(2.5, (gf - c["xgf60"] - fm) / fsd)) if c["xgf60"] is not None else 0
                c["fin"] = math.log(1 + z * c["c"] * .04)
            out.append(x)
        hist.setdefault(r["home"], []).append((r["hs"], r["as"]))
        hist.setdefault(r["away"], []).append((r["as"], r["hs"]))
    return out


K = 24
LG = [math.lgamma(i + 1) for i in range(K + 1)]


def pois(l):
    k = np.arange(K + 1)
    return np.exp(-l[:, None] + k[None, :] * np.log(l[:, None]) - np.array(LG)[None, :])


def win_tie(lh, la):
    ph, pa = pois(lh), pois(la)
    cum = np.cumsum(pa, 1) - pa
    t = (ph * pa).sum(1)
    return (ph * cum).sum(1) + t / 2, t


def evaluate(R, exps, norm=None, label=""):
    n = len(R)
    lg = {s: np.zeros(n) for s in ("H", "A")}
    for s in lg:
        for k, e in exps.items():
            lg[s] += e * np.array([r[s][k] for r in R])
    lg["H"] += math.log(1 + HFA)
    lg["A"] += math.log(1 - HFA * .5)
    lh, la = np.exp(lg["H"]), np.exp(lg["A"])
    hs = np.array([r["hs"] for r in R], float)
    as_ = np.array([r["as"] for r in R], float)
    tot = hs + as_
    if norm is None:
        lo, hi = .3, 4.0
        for _ in range(40):
            mid = (lo + hi) / 2
            _, t = win_tie(lh * mid, la * mid)
            if (lh + la).mean() * mid + .57 * t.mean() < tot.mean() - .43 * t.mean():
                lo = mid
            else:
                hi = mid
        norm = (lo + hi) / 2
    lh, la = lh * norm, la * norm
    p, t = win_tie(lh, la)
    y = (hs > as_).astype(float)
    br = (p - y) ** 2
    T = lh + la
    slope = ((T - T.mean()) * (tot - tot.mean())).sum() / ((T - T.mean()) ** 2).sum()
    ll = (hs * np.log(lh) - lh).sum() + (as_ * np.log(la) - la).sum()
    print(f"  {label:44s} norm {norm:6.3f}  proj total {T.mean():.2f} (sd {T.std():.2f})  slope {slope:4.2f}  Brier {br.mean():.4f}  logL {ll:7.1f}")
    return br, ll


def boot(d, n=4000):
    rng = np.random.default_rng(1)
    b = [d[rng.integers(0, len(d), len(d))].mean() for _ in range(n)]
    return d.mean(), np.percentile(b, 2.5), np.percentile(b, 97.5)


def main():
    rows = extract()
    print(f"{len(rows)} finished games")
    full = {"gf": 1, "hv": 1, "fin": 1, "glv": 1, "z": 1, "st": 1, "sq": 1, "ga": 1}
    no_fin = {k: v for k, v in full.items() if k != "fin"}
    cands = {
        "drop fin": no_fin,
        "drop fin + gf .5 ga .5": {**no_fin, "gf": .5, "ga": .5},
        "SHIPPED: drop fin + gf .4 ga .6": {**no_fin, "gf": .4, "ga": .6},
        "ship + goalie x.5": {**no_fin, "gf": .4, "ga": .6, "glv": .5},
        "audit candidate (ga hv glv gf)": {"gf": 1, "hv": 1, "glv": 1, "ga": 1},
    }
    for regime, R in (("in-sample (inputs as of today)", rows), (f"point-in-time (gf/ga from prior games only, >= {PIT_MIN} each; n={len(pit_rows(rows))})", pit_rows(rows))):
        print(f"\n== {regime}")
        cur_br, cur_ll = evaluate(R, full, norm=.977, label="CURRENT (as shipped before, norm .977)")
        for name, e in cands.items():
            br, ll = evaluate(R, e, label=name)
            d, lo, hi = boot(br - cur_br)
            print(f"      dBrier vs current {d:+.4f} [{lo:+.4f},{hi:+.4f}]   d logL {ll - cur_ll:+.1f}")


if __name__ == "__main__":
    main()
