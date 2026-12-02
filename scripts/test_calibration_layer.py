#!/usr/bin/env python3
"""The ONE calibration layer (docs/app.html SPORT_CAL / sportCalibrate / _calAdjProb / calFitSport) and its Python reference (scripts/calibration_gate.py).

Pins: symmetry (f(1-p) = 1-f(p): home/away label and neutral flag cannot matter), monotonicity over a fine grid, identity for every sport the evidence gate has not switched on (today: all),
the gate itself (>= 100 clean picks + walk-forward Brier gain), JS == Python, ONE definition shared by the lock page and the browser page, and tier() grading the probability it is given.

    python3 scripts/test_calibration_layer.py
"""
import functools
import http.server
import json
import math
import random
import re
import socketserver
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import calibration_gate as cg  # noqa: E402

APP = (ROOT / "docs" / "app.html").read_text()
SPORTS = ["NHL", "NBA", "NFL", "CFB", "SHL", "LIIGA", "NLA", "EXTRALIGA"]
GRID = [i / 2000 for i in range(1, 2000)]      # .0005 .. .9995


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}/app.html?nosb=1"
        cls.pg = cls.browser.new_page()
        cls.errs = []
        cls.pg.on("pageerror", lambda e: cls.errs.append(str(e)[:200]))
        cls.pg.goto(cls.url)
        cls.pg.wait_for_function("typeof sportCalibrate==='function'&&typeof nbaEns==='function'&&window.__CV_CAL_V2!==undefined&&typeof tier==='function'")
        cls.pg.wait_for_timeout(1000)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close(); cls.pw.stop(); cls.srv.shutdown()

    def ev(self, js, arg=None):
        return self.pg.evaluate(js, arg) if arg is not None else self.pg.evaluate(js)


# a table that is ON with deliberately violent shifts (+12 pts in the lowest band, -12 in the highest): the curve must still be symmetric and monotone
FORCE_ON = """(shifts)=>{
  const sh=shifts.map(s=>({shift:s[0],n:s[1]}));
  window.__CV_CAL_V2={version:2,sports:{NHL:{on:true,knots:calKnots(sh)},NBA:{on:true,knots:calKnots(sh)},NFL:{on:true,knots:calKnots(sh)},CFB:{on:true,knots:calKnots(sh)},
    SHL:{on:true,knots:calKnots(sh)},LIIGA:{on:true,knots:calKnots(sh)},NLA:{on:true,knots:calKnots(sh)},EXTRALIGA:{on:true,knots:calKnots(sh)},SOC:{on:true,knots:calKnots(sh)}}};
  return true;}"""


class Identity(Base):
    def test_shipped_snapshot_has_every_sport_off(self):
        """docs/adaptive_weights.json cal_v2 (what the page and the lock run both boot from): no sport has enough clean post-epoch picks, so none is on."""
        v2 = json.loads((ROOT / "docs" / "adaptive_weights.json").read_text())["cal_v2"]
        self.assertEqual(v2["version"], 2)
        for s in cg.SPORTS:
            self.assertFalse(v2["sports"][s]["on"], s)
        self.assertNotIn("cal_adj_by_sport", json.loads((ROOT / "docs" / "adaptive_weights.json").read_text()))

    def test_every_gated_sport_is_the_exact_identity(self):
        out = self.ev("""(g)=>{const bad=[];for(const s of ['NHL','NBA','NFL','CFB','SHL','LIIGA','NLA','EXTRALIGA'])for(const p of g){
            if(sportCalibrate(p,s)!==p)bad.push([s,p,sportCalibrate(p,s)]);
            for(const t of ['ML','OU','SPREAD','PROP',undefined])if(_calAdjProbByType(p,t,s)!==p)bad.push([s,t,p]);}
          return bad.slice(0,5);}""", GRID[::7])
        self.assertEqual(out, [], "a sport whose gate is off must not move any probability")

    def test_old_home_only_lift_is_gone(self):
        """NHL +0.41 logit and the per-sport band tables used to push mean p(home) to .67 vs .52 actual: no sport outside soccer moves p now."""
        self.assertEqual(self.ev("[sportCalibrate(.5,'NHL'),sportCalibrate(.62,'NHL'),sportCalibrate(.52,'NFL'),sportCalibrate(.57,'NFL'),sportCalibrate(.7499,'NBA'),sportCalibrate(.75,'NBA')]"),
                         [.5, .62, .52, .57, .7499, .75])

    def test_legacy_browser_storage_cannot_change_a_probability(self):
        """The old layer read per-sport bands from localStorage (cv_cal_adj_by_sport_v1 / cv_cal_adj_v2) in the browser but from adaptive_weights.json headless: the two could differ by 16 pts."""
        pg = self.browser.new_page()
        pg.add_init_script("""try{localStorage.setItem('cv_cal_adj_by_sport_v1',JSON.stringify({NFL:{'0.5':.12,'0.7':-.12},NHL:{'0.5':.12},CFB:{'0.5':.12}}));
          localStorage.setItem('cv_cal_adj_v2',JSON.stringify({'0.5':.12,'0.55':.12,'0.6':.12,'0.65':.12,'0.7':.12,'0.75':.12}));}catch(e){}""")
        pg.goto(self.url)
        pg.wait_for_function("typeof sportCalibrate==='function'&&window.__CV_CAL_V2!==undefined")
        pg.wait_for_timeout(800)
        got = pg.evaluate("[sportCalibrate(.52,'NFL'),sportCalibrate(.7,'NFL'),sportCalibrate(.6,'NHL'),sportCalibrate(.55,'CFB'),_calAdjProb(.6),_calAdjProbByType(.6,'OU')]")
        pg.close()
        self.assertEqual(got, [.52, .7, .6, .55, .6, .6])


class Shape(Base):
    SHIFT_SETS = [
        [[0.12, 40], [0.12, 40], [0, 40], [-0.05, 40], [-0.12, 40], [-0.12, 40]],     # violent, would be non-monotone as raw steps
        [[-0.12, 40], [0.12, 40], [-0.12, 40], [0.12, 40], [-0.12, 40], [0.12, 40]],  # zig-zag
        [[0, 3], [0, 3], [0, 3], [0, 3], [0, 3], [0, 3]],                              # untrusted bands: no knots, identity
        [[0.083, 60], [0, 5], [0, 5], [0.02, 30], [-0.05, 30], [-0.055, 60]],          # like the retired CFB table
    ]

    def test_symmetric_for_every_sport_and_market_type(self):
        for sh in self.SHIFT_SETS:
            self.ev(FORCE_ON, sh)
            worst = self.ev("""(g)=>{let w=0;for(const s of ['NHL','NBA','NFL','CFB','SHL','LIIGA','NLA','EXTRALIGA'])for(const t of ['ML','OU','SPREAD','PROP'])for(const p of g){
                w=Math.max(w,Math.abs(_calAdjProbByType(p,t,s)+_calAdjProbByType(1-p,t,s)-1));}return w;}""", GRID[::5])
            self.assertLess(worst, 1e-9, f"f(p)+f(1-p) must be 1 for {sh}")

    def test_monotone_on_a_fine_grid(self):
        for sh in self.SHIFT_SETS:
            self.ev(FORCE_ON, sh)
            bad = self.ev("""(g)=>{const bad=[];for(const t of ['ML','OU','SPREAD','PROP']){let prev=-1;for(const p of g){const v=_calAdjProbByType(p,t,'NBA');if(v<prev-1e-12)bad.push([t,p,prev,v]);prev=v;}}
                              let prev=-1;for(const p of g){const v=sportCalibrate(p,'NBA');if(v<prev-1e-12)bad.push(['sc',p,prev,v]);prev=v;}return bad.slice(0,5);}""", GRID)
            self.assertEqual(bad, [], f"non-decreasing for {sh}")

    def test_no_step_at_a_band_edge(self):
        """The old table jumped .7499 -> .8155 / .7500 -> .702.  The curve is continuous: a 0.0001 move in p moves the output by at most a few 0.0001."""
        for sh in self.SHIFT_SETS:
            self.ev(FORCE_ON, sh)
            jump = self.ev("""()=>{let w=0;for(const e of [.5,.55,.6,.65,.7,.75]){for(const d of [-1,1]){const a=_calAdjProb(e-0.00005,'NBA'),b=_calAdjProb(e+0.00005,'NBA');w=Math.max(w,Math.abs(b-a));}}return w;}""")
            self.assertLess(jump, 0.001, sh)

    def test_matchup_does_not_depend_on_which_side_is_home(self):
        """Same matchup, either label: the favourite's probability is the same number (the old layer gave DET .734 at home vs .780 away)."""
        self.ev(FORCE_ON, self.SHIFT_SETS[3])
        pairs = self.ev("""()=>{const o=[];for(const s of ['NFL','CFB','NBA','NHL']){for(const pFav of [.52,.58,.63,.7,.74,.8,.9]){
            const asHome=sportCalibrate(pFav,s);                 // favourite is the home side
            const asAway=1-sportCalibrate(1-pFav,s);             // same favourite listed as the away side (home p = 1-pFav)
            o.push(Math.abs(asHome-asAway));}}return Math.max(...o);}""")
        self.assertLess(pairs, 1e-9)

    def test_p_half_is_a_fixed_point(self):
        self.ev(FORCE_ON, self.SHIFT_SETS[0])
        self.assertAlmostEqual(self.ev("sportCalibrate(.5,'CFB')"), .5, places=12)
        self.assertAlmostEqual(self.ev("_calAdjProb(.5,'NFL')"), .5, places=12)


class OneDefinition(Base):
    def test_defined_once_in_the_source(self):
        """The lock-page copy, the renderOverall copy and the boot copy are gone: one definition each."""
        self.assertEqual(len(re.findall(r"function _calAdjProb\(", APP)), 1)
        self.assertEqual(len(re.findall(r"function _calAdjProbByType\(", APP)), 1)
        self.assertEqual(len(re.findall(r"window\._calAdjProb\s*=(?!=)", APP)), 1)
        self.assertEqual(len(re.findall(r"window\._calAdjProbByType\s*=(?!=)", APP)), 1)
        self.assertEqual(len(re.findall(r"function sportCalibrate\(", APP)), 1)

    def test_nothing_replaces_the_function_after_overall_renders(self):
        """Headless lock runs never open the Overall tab; browsers do.  Running renderOverall()/calRefreshV2() must change neither the function nor any engine probability."""
        res = self.ev("""()=>{
          const f0=window._calAdjProb,g0=window._calAdjProbByType;
          const probe=()=>[nbaEns('BOS','NYK',null).p,nhlEns('BOS','NYR',null,null).p,sportCalibrate(.6,'NFL'),sportCalibrate(.66,'CFB'),_calAdjProbByType(.7,'OU','CFB')];
          const before=probe();
          try{renderOverall();}catch(e){}
          try{calRefreshV2();}catch(e){}
          const after=probe();
          return{same:f0===window._calAdjProb&&g0===window._calAdjProbByType,before,after};}""")
        self.assertTrue(res["same"])
        self.assertEqual(res["before"], res["after"])

    def test_engines_return_the_uncalibrated_model_probability(self):
        """With every gate off an engine's p is exactly its pre-calibration blend: sportCalibrate adds nothing.  NHL/NBA old layer lifted p(home) by 5-10 points."""
        res = self.ev("""()=>{const real=sportCalibrate;let calls=0,moved=0;
          window.sportCalibrate=function(p,s){calls++;const o=real(p,s);if(o!==p)moved++;return o;};
          try{nbaEns('BOS','NYK',null);nhlEns('BOS','NYR',null,null);}catch(e){}
          window.sportCalibrate=real;return{calls,moved};}""")
        self.assertEqual(res["moved"], 0)


class TierUsesTheDisplayedProbability(Base):
    def test_tier_ignores_any_installed_band_layer(self):
        """tier() used to apply _calAdjProbByType a second time: a card showing 60% / EV +5% graded as if it were 70%.  Now the grade is a function of (p, e) only."""
        res = self.ev("""()=>{const real=window._calAdjProbByType;
          const cases=[[.60,.05],[.60,.03],[.64,.04],[.56,.02],[.52,.05],[.68,.06],[.70,.04]];
          const base=cases.map(([p,e])=>[tier(p,e,'ML'),tier(p,e,'OU'),tier(p,e,'SPREAD'),tier(p,e,'ML',true)]);
          window._calAdjProbByType=(p)=>Math.min(.97,p+.11);                    // the old pooled lift (+5..+11 pts)
          const lifted=cases.map(([p,e])=>[tier(p,e,'ML'),tier(p,e,'OU'),tier(p,e,'SPREAD'),tier(p,e,'ML',true)]);
          window._calAdjProbByType=real;return{base,lifted};}""")
        self.assertEqual(res["base"], res["lifted"])
        self.assertEqual(res["base"][0], [1, 1, 1, 1])      # .60 / +5% is LEAN (.55 / .01) -- not OPTIMAL (.62)
        self.assertEqual(res["base"][5], [3, 3, 3, 3])      # .68 / +6% is PREMIUM

    def test_tier_source_does_not_call_a_calibration(self):
        m = re.search(r"function tier\(p,e,mktType,marketAnchored,floors,capC\)\{(.*?)\n\}\n", APP, re.S)
        self.assertIsNotNone(m)
        body = re.sub(r"//[^\n]*", "", m.group(1))
        self.assertNotIn("_calAdj", body)
        self.assertNotIn("sportCalibrate", body)

    def test_grade_label_of_a_stored_pick_is_its_stored_probability(self):
        got = self.ev("""()=>[_gradeLabel({winProb:.60,decOdds:1.75,betType:'ML',sport:'NFL'}),_gradeLabel({winProb:.64,decOdds:1.70,betType:'ML',sport:'NFL'}),_gradeLabel({winProb:.70,decOdds:1.78,betType:'ML',sport:'NFL'})]""")
        self.assertEqual(got, ["LEAN", "OPTIMAL", "PREMIUM"])


class Gate(Base):
    @staticmethod
    def rows(n, seed, pred, truth):
        """n picks, stated p uniform in [.50,.88] (rounded), win probability truth(p)."""
        r = random.Random(seed)
        out = []
        for _ in range(n):
            x = round(r.uniform(.5, .88), 3)
            out.append({"x": x, "y": 1 if r.random() < truth(x) else 0})
        return out

    def test_js_equals_python_on_random_rows(self):
        r = random.Random(11)
        for k in range(6):
            n = [30, 60, 100, 140, 220, 300][k]
            rows = self.rows(n, k, None, lambda x, k=k: x + [0.0, 0.1, -0.1, 0.05, -0.05, 0.0][k])
            py = cg.evaluate([(a["x"], a["y"]) for a in rows])
            js = self.ev("(rows)=>calFitSport(rows)", rows)
            self.assertEqual(js["n"], py["n"])
            self.assertEqual(js["m"], py["m"])
            for key in ("brierId", "brierCal", "gain", "z"):
                if py[key] is None:
                    self.assertIsNone(js[key])
                else:
                    self.assertAlmostEqual(js[key], py[key], places=9, msg=f"{key} n={n}")
            self.assertEqual(js["on"], py["on"], f"gate n={n}")
            kn = cg.knots_from(cg.band_shifts([(a["x"], a["y"]) for a in rows]))
            for (q1, v1), (q2, v2) in zip(js["knots"], kn):
                self.assertAlmostEqual(q1, q2, places=4)
                self.assertAlmostEqual(v1, v2, places=4)

    def test_curve_js_equals_python(self):
        shifts = [(0.083, 60), (0, 5), (0, 5), (0.02, 30), (-0.05, 30), (-0.055, 60)]
        kn = cg.knots_from(shifts)
        got = self.ev("""([sh,g])=>{const kn=calKnots(sh.map(s=>({shift:s[0],n:s[1]})));return g.map(p=>calCurve(p,kn));}""", [[list(s) for s in shifts], GRID[::9]])
        for p, v in zip(GRID[::9], got):
            self.assertAlmostEqual(v, cg.curve(p, kn), places=12)

    def test_fewer_than_100_picks_never_switches_on(self):
        """A violently miscalibrated sport with 99 picks stays the identity."""
        rows = self.rows(99, 1, None, lambda x: x - 0.25)
        res = self.ev("(rows)=>calFitSport(rows)", rows)
        self.assertFalse(res["on"])
        res = self.ev("(rows)=>calFitSport(rows)", self.rows(100, 1, None, lambda x: x - 0.25))
        self.assertTrue(res["on"], "100 picks whose win rate is 25 points under the stated one DO pass: Brier improves out of sample")

    def test_well_calibrated_sport_stays_off_even_with_many_picks(self):
        rows = self.rows(400, 5, None, lambda x: x)
        res = self.ev("(rows)=>calFitSport(rows)", rows)
        self.assertFalse(res["on"])

    def test_gain_must_be_out_of_sample(self):
        """In-sample the shifted bands always look better; the gate scores each pick with a table fitted only on earlier picks (the first 20 only train)."""
        rows = self.rows(150, 9, None, lambda x: x)
        res = self.ev("(rows)=>calFitSport(rows)", rows)
        self.assertEqual(res["m"], 150 - 20)

    def test_a_table_that_is_on_stays_frozen(self):
        res = self.ev("""()=>{
          const mk=(t,x,y)=>({t,x,y});const rows=[];
          for(let i=0;i<150;i++)rows.push(mk(CAL_GATE.epochMs+i*1000,.55+((i*37)%30)/100,(i*7)%10<2?1:0));   // heavily overconfident: win rate ~20% at stated .55-.85
          const first=calLearnV2({NHL:rows.slice(0,120)},{});
          const prev={NHL:first.sports.NHL};
          const second=calLearnV2({NHL:rows},prev);
          return{on1:first.sports.NHL.on,on2:second.sports.NHL.on,ft1:first.sports.NHL.fitThrough,ft2:second.sports.NHL.fitThrough,n2:second.sports.NHL.n,k1:first.sports.NHL.knots,k2:second.sports.NHL.knots};}""")
        self.assertTrue(res["on1"])
        self.assertEqual(res["ft1"], res["ft2"], "later picks were produced BY the table; they must not be fitted again")
        self.assertEqual(res["n2"], 120)
        self.assertEqual(res["k1"], res["k2"])

    def test_only_clean_post_epoch_moneyline_picks_are_learned_from(self):
        res = self.ev("""()=>{
          const E=CAL_GATE.epochMs,base={outcome:'win',sport:'NHL',league:'NHL',winProb:.62,date:'2026-12-10',hA:'BOS',awA:'NYR'};
          const ok={...base,id:'a',betType:'ML',lockedAt:E+1000};
          const picks=[ok,{...ok,id:'b',lockedAt:E-1000},{...ok,id:'c',betType:'SPREAD'},{...ok,id:'d',altLine:{line:5.5}},{...ok,id:'e',outcome:'pending'},{...ok,id:'f',betType:'OU'},{...ok,id:'g',lockedAt:undefined},
                       {...ok,id:'h',modelProb:.58},{...ok,id:'i',outcome:'push'},{...ok,id:'j',sport:'MLB',league:'MLB'}];
          const by=calGatherRows(picks);return{n:by.NHL.length,xs:by.NHL.map(r=>r.x),others:Object.keys(by).filter(k=>k!=='NHL'&&by[k].length)};}""")
        self.assertEqual(res["n"], 2)
        self.assertEqual(sorted(res["xs"]), [.58, .62], "modelProb is used when the pick stored one (market-blended hockey rows)")
        self.assertEqual(res["others"], [])

    def test_python_reference_ledger_gate_is_identity_after_the_epoch(self):
        rows = cg.ledger_rows(cg.EPOCH_MS)
        for sp in cg.SPORTS:
            self.assertFalse(cg.evaluate(rows[sp])["on"], sp)

    def test_gate_constants_match(self):
        js = self.ev("CAL_GATE")
        self.assertEqual((js["minN"], js["minZ"], js["warm"], js["bandMinN"], js["bandGap"], js["bandCap"], js["epochMs"]),
                         (cg.MIN_N, cg.MIN_Z, cg.WARM, cg.BAND_MIN_N, cg.BAND_GAP, cg.BAND_CAP, cg.EPOCH_MS))
        self.assertEqual(self.ev("CAL_BANDS"), [list(b) for b in cg.BANDS])
        self.assertEqual(self.ev("CAL_SPORTS"), list(cg.SPORTS))


class Soccer(Base):
    def test_soccer_outcome_lift_still_works(self):
        """Owned by the soccer engine (_socCal): the per-outcome logit lift is still live and unchanged, with the band curve gated off."""
        got = self.ev("[sportCalibrate(.5,'SOC'),sportCalibrate(.3,'SOC'),_socCal(.62)]")
        for v, p in zip(got, [.5, .3, .62]):
            z = math.log(p / (1 - p)) + 0.3666
            self.assertAlmostEqual(v, 1 / (1 + math.exp(-z)), places=9)


if __name__ == "__main__":
    unittest.main(verbosity=2)
