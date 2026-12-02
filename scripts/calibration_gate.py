#!/usr/bin/env python3
"""EVIDENCE GATE for the probability-calibration layer (2026-12-02).  READ-ONLY: reads docs/picks_backup.json, writes nothing unless --write-snapshot.

WHY  The old layer (docs/app.html sportCalibrate + _calAdjProb) lifted only the HOME probability, only at p >= .5, in steps, from tables learned on 24-300 PICKED sides.  On unselected games
     it made the model worse (NHL Brier .2278 -> .2527 vs .2496 base rate; NFL .1783 -> .1857; CFB .1577 -> .1622).  The new layer is ONE symmetric, monotone function that is the identity
     for any sport the ledger does not yet support.  This file is the Python REFERENCE of that function and of the gate; docs/app.html (calSym / calFitSport / calGateEval) mirrors it
     and scripts/test_calibration_layer.py fails if the two ever disagree.

THE FUNCTION  f(p) is defined on the favourite side q = max(p, 1-p) by a piecewise-linear curve g through (.5, .5), one knot per trusted band centre (.525 .575 .625 .675 .725 .865) and (1, 1);
     f(p) = g(p) for p >= .5 and 1 - g(1-p) below, so calibrating one side mirrors EXACTLY onto the other (no home/away or neutral-site dependence) and, because the knots are made
     non-decreasing (pool-adjacent-violators), f is non-decreasing.  Knot value = centre + band shift; band shift = the existing rule (trust a band at n >= 5, move 40% (n >= 10) / 20% of the way
     to the observed win rate, only when the gap is >= 4 pts, cap +-12 pts) -- no decay memory, so the table is a pure function of the picks it was fitted on.

THE GATE  A sport's table is switched on only when ALL hold on its clean settled MONEYLINE picks locked on/after EPOCH_MS (the stated probability of an older pick already contains the old layer):
       n >= 100, and the walk-forward (each pick scored with a table fitted ONLY on earlier picks, first WARM skipped) Brier improvement over "no correction" is > 0 with
       z = mean / se >= MIN_Z.   Otherwise f is the identity.  Once on, the fit is frozen (picks locked after the switch-on are produced by the table, so they are not fitted again).

    python3 scripts/calibration_gate.py                       gate table on the picks after EPOCH_MS (what production uses)
    python3 scripts/calibration_gate.py --all-history         same gate on the WHOLE ledger (evidence that the old data would not switch anything on)
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

BANDS = [(.50, .55), (.55, .60), (.60, .65), (.65, .70), (.70, .75), (.75, 1.0)]
BAND_MIN_N = 5            # fewest picks before a band is trusted
BAND_GAP = 0.04           # smallest gap between observed win rate and the band's expected value that triggers a shift
BAND_CAP = 0.12           # largest shift
MIN_N = 100               # clean settled moneyline picks a sport needs before its table may switch on
MIN_Z = 1.0               # one-sided walk-forward Brier improvement z needed
WARM = 20                 # picks used only for training at the start of the walk-forward
EPOCH_MS = 1796367600000  # 2026-12-04 00:00 MT (UTC-7), the planned merge date: picks locked from here on carry a stated probability produced by the new layer (bump at merge)
OUT_CLAMP = (0.06, 0.94)  # what sportCalibrate returns at most
SPORTS = ("NHL", "NBA", "NFL", "CFB", "SHL", "LIIGA", "NLA", "EXTRALIGA", "SOC")
SOC_LEAGUES = frozenset({"PL", "LIGA", "CL", "SERIEA"})   # BUND / MLS are retired


def band_expected(i: int) -> float:
    lo, hi = BANDS[i]
    return (lo + min(hi, .98)) / 2


def band_index(p: float):
    for i, (lo, hi) in enumerate(BANDS):
        if lo <= p < hi:
            return i
    return None


def band_shifts(xs_ys) -> list:
    """[(shift, n)] per band from [(stated p, won 0/1)]."""
    cnt = [[0, 0] for _ in BANDS]
    for x, y in xs_ys:
        i = band_index(x)
        if i is not None:
            cnt[i][0] += 1
            cnt[i][1] += y
    out = []
    for i, (n, w) in enumerate(cnt):
        shift = 0.0
        if n >= BAND_MIN_N:
            gap = w / n - band_expected(i)
            if abs(gap) >= BAND_GAP:
                shift = max(-BAND_CAP, min(BAND_CAP, gap * (0.40 if n >= 10 else 0.20)))
        out.append((shift, n))
    return out


def knots_from(shifts) -> list:
    """[(q, g(q))] for q = .5, the centre of every TRUSTED band (n >= BAND_MIN_N), 1.  Values non-decreasing (weighted pool-adjacent-violators); the two ends are pinned."""
    qs, vals, wts = [0.5], [0.5], [1e9]
    for i in range(len(BANDS)):
        if shifts[i][1] >= BAND_MIN_N:           # a band with too few picks has no knot: the curve interpolates across it
            qs.append(band_expected(i))
            vals.append(min(0.97, max(0.5, band_expected(i) + shifts[i][0])))
            wts.append(shifts[i][1])
    qs.append(1.0)
    vals.append(1.0)
    wts.append(1e9)
    blocks = []           # [value, weight, count]
    for v, w in zip(vals, wts):
        blocks.append([v, w, 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            v2, w2, c2 = blocks.pop()
            v1, w1, c1 = blocks.pop()
            blocks.append([(v1 * w1 + v2 * w2) / (w1 + w2), w1 + w2, c1 + c2])
    out = []
    for v, w, c in blocks:
        out.extend([v] * c)
    return list(zip(qs, out))


def curve(p: float, knots) -> float:
    """f(p): symmetric, non-decreasing.  knots = [(q, g(q))] from knots_from."""
    q = p if p >= 0.5 else 1 - p
    g = q
    for (q0, v0), (q1, v1) in zip(knots, knots[1:]):
        if q <= q1:
            g = v0 + (v1 - v0) * (q - q0) / (q1 - q0)
            break
    return g if p >= 0.5 else 1 - g


def identity_knots() -> list:
    return knots_from([(0.0, 0)] * len(BANDS))


def evaluate(rows) -> dict:
    """rows = [(stated p of the picked side, won 0/1)] in lock order.  -> gate result for ONE sport."""
    n = len(rows)
    res = {"n": n, "m": 0, "brierId": None, "brierCal": None, "gain": None, "z": None, "on": False}
    diffs = []
    for i in range(WARM, n):
        kn = knots_from(band_shifts(rows[:i]))
        x, y = rows[i]
        diffs.append((x - y) ** 2 - (curve(x, kn) - y) ** 2)
    m = len(diffs)
    res["m"] = m
    if m >= 2:
        mean = sum(diffs) / m
        var = sum((d - mean) ** 2 for d in diffs) / (m - 1)
        se = math.sqrt(var / m) if var > 0 else 0.0
        res["gain"] = mean
        res["z"] = (mean / se) if se > 0 else (0.0 if mean == 0 else 99.0)
        res["brierId"] = sum((x - y) ** 2 for x, y in rows[WARM:]) / m
        res["brierCal"] = res["brierId"] - mean
        res["on"] = bool(n >= MIN_N and mean > 0 and res["z"] >= MIN_Z)
    return res


def sport_of(league: str):
    if league in SOC_LEAGUES:
        return "SOC"
    return league if league in SPORTS else None


def ledger_rows(since_ms: float = 0.0):
    """{sport: [(p, y)]} lock-ordered, clean (pre-start / unknown-timing) settled non-alt MONEYLINE picks, from docs/picks_backup.json."""
    import calibration_watch as cw
    import lock_timing as lt
    picks = json.loads((ROOT / "docs" / "picks_backup.json").read_text())
    byid = {p.get("id"): p for p in picks}
    idx = lt.load_index(ROOT)
    out = {s: [] for s in SPORTS}
    tmp = {s: [] for s in SPORTS}
    for r in cw.eligible_picks(picks, idx):
        p = byid.get(r["id"]) or {}
        if r["market"] != "ML" or p.get("altLine"):
            continue
        sp = sport_of(r["league"])
        if sp is None:
            continue
        try:
            lock = float(p.get("lockedAt"))
        except (TypeError, ValueError):
            lock = 0.0
        if lock < since_ms:
            continue
        mp = p.get("modelProb")
        x = float(mp) if mp is not None else r["p"]
        tmp[sp].append((lock, x, r["y"]))
    for sp, v in tmp.items():
        v.sort()
        out[sp] = [(x, y) for _, x, y in v]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--all-history", action="store_true", help="ignore EPOCH_MS: gate on the whole ledger")
    a = ap.parse_args(argv)
    rows = ledger_rows(0.0 if a.all_history else EPOCH_MS)
    print(f"{'sport':10} {'n':>5} {'test':>5} {'BrierId':>8} {'BrierCal':>8} {'gain':>9} {'z':>6}  gate")
    for sp in SPORTS:
        r = evaluate(rows[sp])
        f = lambda v, w, d: (f"{v:{w}.{d}f}" if v is not None else " " * (w - 1) + "-")
        print(f"{sp:10} {r['n']:5d} {r['m']:5d} {f(r['brierId'], 8, 4)} {f(r['brierCal'], 8, 4)} {f(r['gain'], 9, 5)} {f(r['z'], 6, 2)}  {'ON' if r['on'] else 'identity'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
