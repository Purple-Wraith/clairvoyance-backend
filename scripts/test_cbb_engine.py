#!/usr/bin/env python3
"""NCAAB simulator (docs/cbb_engine.js), run in node: repeatable, symmetric, correct market arithmetic, basketball rules.

    python3 scripts/test_cbb_engine.py
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cbb_walkforward                                                                              # noqa: E402
from _cbb_build import teams_doc                                                                    # noqa: E402
from _cbb_common import load_config, season_ok                                                      # noqa: E402
from _cbb_fixtures import PBP_LEAGUE, season                                                        # noqa: E402
from _cbb_ratings import build_games                                                                # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CFG = load_config()

JS = r"""
const E = require(process.argv[1]), q = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const { doc, cfg } = q, out = {};
const snap = (h, a, neutral, d) => E.buildSnapshot(d || doc, cfg, { home: h, away: a, neutral });
const sum = o => Object.values(o).reduce((s, v) => s + v, 0);
const base = snap('1', '2', false);

const a = E.simulate(base, 20000), b = E.simulate(base, 20000);
out.repeat = JSON.stringify(a) === JSON.stringify(b);
const p = E.prepare(base), part = E.runChunk(p, a.seed, E.emptyDist(), 0, 7000);
E.runChunk(p, a.seed, part, 7000, 20000);
out.chunked = JSON.stringify(part.final) === JSON.stringify(a.final);
out.otherSeed = JSON.stringify(E.simulate(base, 20000, { seed: 99 }).final) !== JSON.stringify(a.final);

const twin = JSON.parse(JSON.stringify(doc)); twin.teams['2'] = JSON.parse(JSON.stringify(twin.teams['1']));
const t = E.summarize(E.simulate(snap('1', '2', true, twin), 40000));
out.twin = [t.pHome, t.margin.mean];
const ab = E.summarize(E.simulate(snap('1', '2', true), 40000)), ba = E.summarize(E.simulate(snap('2', '1', true), 40000));
out.swap = [ab.pHome, ba.pAway, ab.margin.mean, -ba.margin.mean];
const home = E.summarize(E.simulate(snap('1', '2', false), 40000));
out.homeEdge = home.margin.mean - ab.margin.mean;

const n = a.trials, margins = {};
for (const k in a.final) { const m = Math.floor(k / E.KEY) - (k % E.KEY); margins[m] = (margins[m] || 0) + a.final[k]; }
const share = f => Object.keys(margins).reduce((s, m) => s + (f(+m) ? margins[m] : 0), 0) / n;
const half = E.price(a.final, n, 'spread', 'home', -7.5), whole = E.price(a.final, n, 'spread', 'home', -7);
const away = E.price(a.final, n, 'spread', 'away', -7.5);
out.spread = { half: [half.win, share(m => m > 7.5), half.push], whole: [whole.push, share(m => m === 7), whole.win, share(m => m > 7)], away: [away.win, half.loss] };
out.sums = [];
for (const [m, s, l] of [['ml', 'home', 0], ['spread', 'away', 3], ['total', 'over', 140], ['total', 'under', 140.5]]) {
  const r = E.price(a.final, n, m, s, l); out.sums.push(r.win + r.push + r.loss);
}
out.ties = share(m => m === 0);
out.ot = [a.otGames, a.ot, sum(a.final), sum(a.h1), sum(a.h2)];
const s = E.summarize(a);
out.halves = [s.h1.home.mean + s.h2.home.mean, s.home.mean];
out.intervals = [s.margin.pi80, s.margin.pi90, s.margin.pi95];
out.ev = E.expectedReturn({ win: .45, loss: .45, push: .10 }, 2.0);
out.novig = E.noVig(-110, -110);
out.nullNovig = E.noVig(-110, null);
out.dec = [E.americanToDecimal(150), E.americanToDecimal(-200)];

/* basketball rules on the possession model */
const rates = o => Object.assign({ tov: 0, orb: 0, fg2: .5, fg3: .33, ft: 1, fg3r: 0, pShoot: 0, pNsf: 0, andOne: 0, orbFt: 0 }, o);
const run = (r, fouls, n) => { r.l2 = Math.log(r.fg2 / (1 - r.fg2)); r.l3 = Math.log(r.fg3 / (1 - r.fg3)); const rng = E.mulberry32(5); let pts = 0;
  for (let i = 0; i < n; i++) pts += E.possession(rng, r, 0, r.fg3r, { fouls }); return pts / n; };
out.orb = [run(rates({ orb: .02 }), 0, 40000), run(rates({ orb: .5 }), 0, 40000)];
out.bonus = [run(rates({ pNsf: 1, fg2: .0001 }), 5, 1), run(rates({ pNsf: 1 }), 6, 200), run(rates({ pNsf: 1 }), 9, 200)];
out.turnover = run(rates({ tov: 1 }), 0, 1000);

/* clock: fixed 20-second possessions in a 20-minute half */
const fixed = Object.assign({}, p, { durations: [20, 20], durMean: 20, h: Object.assign({}, p.h, { pNsf: 0 }), a: Object.assign({}, p.a, { pNsf: 0 }) });
const g = { h: 0, a: 0, poss: 0, defH: { fouls: 0 }, defA: { fouls: 0 }, shiftH: 0, shiftA: 0, durScale: 1 };
E.period(E.mulberry32(1), fixed, g, 1200, 0, true);
out.possInHalf = g.poss * 2;

out.hashSame = E.snapshotHash(base);
const extra = JSON.parse(JSON.stringify(doc)); extra.teams['1'].kenpom = { rank: 1, net: 40 }; extra.teams['1'].torvik = .99; extra.teams['1'].splits = { x: 1 };
out.hashExtra = E.snapshotHash(snap('1', '2', false, extra));
const moved = JSON.parse(JSON.stringify(doc)); moved.teams['1'].adjO += 1;
out.hashMoved = E.snapshotHash(snap('1', '2', false, moved));
out.missing = [snap('1', 'zzz', false), E.buildSnapshot({ league: {}, teams: doc.teams }, cfg, { home: '1', away: '2' })];

const mk = [{ market: 'spread', side: 'home', line: -2.5 }, { market: 'total', side: 'over', line: 141.5 }];
const s1 = E.sensitivity(base, mk, 3000), s2 = E.sensitivity(base, mk, 3000);
out.sens = { same: JSON.stringify(s1) === JSON.stringify(s2), rows: s1.rows.length, flips: s1.flips.length,
             pace: s1.rows.filter(r => /pace/.test(r.name)).map(r => r.delta[1]), shoot: s1.rows.filter(r => r.name === 'Home shoots cold')[0].delta[0] };
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Engine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schedule, boxes = season(rounds=3)
        doc = teams_doc(build_games(schedule, boxes, season_ok, CFG), CFG, PBP_LEAGUE)
        r = subprocess.run(["node", "-e", JS, str(ROOT / "docs" / "cbb_engine.js")], input=json.dumps({"doc": doc, "cfg": CFG}), capture_output=True,
                           text=True, timeout=200)
        if r.returncode:
            raise AssertionError(r.stderr[-2000:])
        cls.o = json.loads(r.stdout)

    def test_same_inputs_same_result_however_it_is_batched(self):
        self.assertTrue(self.o["repeat"])
        self.assertTrue(self.o["chunked"])
        self.assertTrue(self.o["otherSeed"])

    def test_identical_and_swapped_teams_on_a_neutral_floor_mirror_each_other(self):
        self.assertAlmostEqual(self.o["twin"][0], .5, delta=.012)
        self.assertAlmostEqual(self.o["twin"][1], 0, delta=.25)
        p_ab, p_ba, m_ab, m_ba = self.o["swap"]
        self.assertAlmostEqual(p_ab, p_ba, delta=.015)
        self.assertAlmostEqual(m_ab, m_ba, delta=.35)
        self.assertNotAlmostEqual(self.o["homeEdge"], 0, delta=.5)

    def test_spread_signs_pushes_and_half_lines(self):
        s = self.o["spread"]
        self.assertAlmostEqual(s["half"][0], s["half"][1])
        self.assertEqual(s["half"][2], 0)
        self.assertGreater(s["whole"][0], 0)
        self.assertAlmostEqual(s["whole"][0], s["whole"][1])
        self.assertAlmostEqual(s["whole"][2], s["whole"][3])
        self.assertAlmostEqual(s["away"][0], s["away"][1])

    def test_probabilities_and_money_arithmetic(self):
        for total in self.o["sums"]:
            self.assertAlmostEqual(total, 1.0)
        self.assertAlmostEqual(self.o["ev"], 0.0)
        self.assertAlmostEqual(self.o["novig"]["a"], .5)
        self.assertAlmostEqual(self.o["novig"]["a"] + self.o["novig"]["b"], 1)
        self.assertIsNone(self.o["nullNovig"])
        self.assertEqual(self.o["dec"], [2.5, 1.5])

    def test_no_ties_and_overtime_can_repeat(self):
        ot_games, ot_periods, *totals = self.o["ot"]
        self.assertEqual(self.o["ties"], 0)
        self.assertEqual(totals, [20000, 20000, 20000])
        self.assertGreater(ot_games, 0)
        self.assertGreater(ot_periods, ot_games)          # at least one game needed a second overtime

    def test_halves_and_intervals_are_consistent(self):
        a, b = self.o["halves"]
        self.assertLess(a, b + .001)                       # halves exclude overtime points
        self.assertAlmostEqual(a, b, delta=1.0)
        (l8, h8), (l9, h9), (l95, h95) = self.o["intervals"]
        self.assertTrue(l95 <= l9 <= l8 < h8 <= h9 <= h95)

    def test_offensive_rebounds_bonus_turnovers_and_clock(self):
        self.assertGreater(self.o["orb"][1], self.o["orb"][0] + .15)
        under, one_and_one, double = self.o["bonus"]
        self.assertEqual(under, 0)                         # sixth team foul: no free throws
        self.assertEqual((one_and_one, double), (2, 2))    # seventh: one-and-one; tenth: two shots (both made at 100%)
        self.assertEqual(self.o["turnover"], 0)
        self.assertIn(self.o["possInHalf"], (59, 60))      # 1200s at 20s a possession

    def test_only_model_inputs_change_the_snapshot(self):
        self.assertEqual(self.o["hashSame"], self.o["hashExtra"])     # comparison-only ratings cannot move a prediction
        self.assertNotEqual(self.o["hashSame"], self.o["hashMoved"])
        self.assertEqual(self.o["missing"], [None, None])

    def test_sensitivity_is_deterministic_and_directional(self):
        s = self.o["sens"]
        self.assertTrue(s["same"])
        self.assertEqual((s["rows"], s["flips"]), (12, 2))
        self.assertLess(s["pace"][0], 0)                    # slower pace -> fewer overs
        self.assertGreater(s["pace"][1], 0)
        self.assertLess(s["shoot"], 0)                      # home shoots cold -> home covers less


class GradeThresholds(unittest.TestCase):
    def test_validation_grades_match_the_app(self):
        app = (ROOT / "docs" / "app.html").read_text()
        rows = re.findall(r"if\(p>=(\.\d+)&&e>=(\.\d+)\)return (\d)", app[app.index("function tier(p,e,"):][:2500])
        self.assertEqual(len(rows), 3)
        names = {"3": "PREMIUM", "2": "OPTIMAL", "1": "LEAN"}
        for p, e, n in rows:
            self.assertEqual(cbb_walkforward.tier(float(p), float(e)), names[n])
            self.assertNotEqual(cbb_walkforward.tier(float(p) - .001, float(e)), names[n])

    def test_closing_line_value_signs(self):
        taken = {"spread": -3.5, "spreadHomeOdds": -110, "spreadAwayOdds": -110, "total": 140.5, "overOdds": -110, "underOdds": -110}
        close = {"spread": -5.5, "spreadHomeOdds": -110, "spreadAwayOdds": -110, "total": 143.5, "overOdds": -110, "underOdds": -110}
        self.assertEqual(cbb_walkforward.clv_of("SPREAD", "home", taken, close)["linePts"], 2.0)     # laid 3.5, closed 5.5: good
        self.assertEqual(cbb_walkforward.clv_of("SPREAD", "away", taken, close)["linePts"], -2.0)
        self.assertEqual(cbb_walkforward.clv_of("TOTAL", "over", taken, close)["linePts"], 3.0)
        self.assertEqual(cbb_walkforward.clv_of("TOTAL", "under", taken, close)["linePts"], -3.0)
        same = cbb_walkforward.clv_of("SPREAD", "home", taken, taken)
        self.assertLess(same["clv"], 0)                     # unmoved line: you still paid the vig


if __name__ == "__main__":
    unittest.main(verbosity=1)
