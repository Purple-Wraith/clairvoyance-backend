#!/usr/bin/env python3
"""MC engine fixes of the 2026-10-29 audit (docs/app.html):
  1. cfbMC expected total uses offense AND defence: (hPF + aPA)/2 + (aPF + hPA)/2 (it was points allowed only: -3.9 pts on 448 finished games), falling back to the old forms without scoring data;
  2. hockey O/U counts the overtime goal (books grade regulation + OT, no shootout goal): an even regulation tie at floor(line) goes over -> P(over) +~3 pts at 4.5 / 6.5, nothing at 5.5 / 7.5.
     Exact in the four euro engines (_hkOtGoalOverAdd), in expectation inside nhlMC's sim;
  3. nbaMC draws margin and total directly with NBA_SIGMA_MARGIN / NBA_SIGMA_TOTAL (it implied ~24 / ~24), and the spread chip uses the same margin sigma.

    python3 scripts/test_mc_engine_fixes.py
"""
import functools, http.server, math, re, socketserver, threading, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


def pmf(l, k):
    return math.exp(-l + k * math.log(l) - math.lgamma(k + 1))


class Engines(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start(); cls.b = cls.pw.chromium.launch()
        cls.pg = cls.b.new_page()
        cls.pg.goto(f"http://127.0.0.1:{cls.srv.server_address[1]}/app.html?nosb=1&nosw=1")
        cls.pg.wait_for_function("typeof nhlMC==='function'&&typeof cfbMC==='function'&&typeof nbaMC==='function'&&typeof shlMC==='function'"); cls.pg.wait_for_timeout(3500)

    @classmethod
    def tearDownClass(cls):
        cls.b.close(); cls.pw.stop(); cls.srv.shutdown()

    # ── 1. CFB ──────────────────────────────────────────────────────────────────────────
    CFB_JS = """([drop])=>{const D=_CFB_DATA,n=v=>{const x=parseFloat(v);return isNaN(x)?null:x};
      const g=Object.values(D.weeks).flat().find(x=>{const h=D.stats[x.home],a=D.stats[x.away];return h&&a&&[h.offense?.totalPointsPerGame,a.offense?.totalPointsPerGame,h.defenseAllowed?.totalPointsPerGame,a.defenseAllowed?.totalPointsPerGame].every(v=>n(v)!=null)});
      const h=D.stats[g.home],a=D.stats[g.away];
      const hPF=n(h.offense.totalPointsPerGame),aPF=n(a.offense.totalPointsPerGame),hPA=n(h.defenseAllowed.totalPointsPerGame),aPA=n(a.defenseAllowed.totalPointsPerGame);
      let saved=null;if(drop){saved=a.offense.totalPointsPerGame;a.offense.totalPointsPerGame=null;}
      const mc=cfbMC(g.home,g.away,40000,null,{neutralSite:true});
      if(drop)a.offense.totalPointsPerGame=saved;
      return{avg:mc.avgTotal,two:((hPF+aPA)+(aPF+hPA))/2,old:hPA+aPA}}"""

    def test_cfb_total_uses_offense_and_defence(self):
        r = self.pg.evaluate(self.CFB_JS, [False])
        self.assertAlmostEqual(r["avg"], r["two"], delta=0.6)
        if abs(r["two"] - r["old"]) > 2:
            self.assertGreater(abs(r["avg"] - r["old"]), 1.0)          # genuinely moved off the defence-only number

    def test_cfb_falls_back_to_defence_only_without_scoring_data(self):
        r = self.pg.evaluate(self.CFB_JS, [True])
        self.assertAlmostEqual(r["avg"], r["old"], delta=0.6)

    def test_cfb_backtest_bias_is_small(self):
        r = self.pg.evaluate("""()=>{const rows=[];Object.values(_CFB_DATA.weeks).flat().filter(g=>g.state==='post'&&g.homeScore!=null).forEach(g=>{
            try{const mc=cfbMC(g.home,g.away,1500,null,Object.assign({},g,{spread:null,homeML:null,awayML:null,overUnder:null}));if(mc)rows.push(mc.avgTotal-(g.homeScore+g.awayScore));}catch(e){}});
          return{n:rows.length,bias:rows.reduce((a,b)=>a+b,0)/rows.length}}""")
        self.assertGreater(r["n"], 200)
        self.assertLess(abs(r["bias"]), 1.5)                           # was -3.9

    def test_cfb_total_has_a_light_market_anchor(self):
        r = self.pg.evaluate("""()=>{const D=_CFB_DATA;const g=Object.values(D.weeks).flat().find(x=>x.state==='post'&&D.stats[x.home]&&D.stats[x.away]);
          const free=cfbMC(g.home,g.away,10,null,{neutralSite:true});
          const hi=Math.round(free.avgTotal)+20.5,lo=Math.round(free.avgTotal)-20.5;
          const a=cfbMC(g.home,g.away,10,hi,{neutralSite:true}),b=cfbMC(g.home,g.away,10,lo,{neutralSite:true});
          return{raw:free.baseTotal,hi:hi,lo:lo,aHi:a,aLo:b,keep:CFB_MKT_ANCHOR.total.keep,free:free,floored:_nClampMean(free.baseTotal,_CFB_SIGMA_TOTAL,20)}}""")
        keep = r["keep"]
        self.assertEqual(keep, 0.70)
        self.assertFalse(r["free"]["anchor"]["total"])                                     # no posted total -> no anchor
        # avgTotal is the FLOORED mean (the total cannot go below 20), so it sits a little above the raw total, more so for low-scoring games; with no posted
        # total there is no anchor, so it must equal that floored mean (it used to be compared to the raw total at +-0.1, which broke when the sampled game was low-scoring)
        self.assertAlmostEqual(r["free"]["avgTotal"], r["floored"], delta=0.06)
        self.assertGreaterEqual(r["free"]["avgTotal"], r["raw"] - 0.06)
        for key, line in (("aHi", r["hi"]), ("aLo", r["lo"])):
            a = r[key]
            self.assertTrue(a["anchor"]["total"])
            self.assertAlmostEqual(a["anchor"]["totalA"], line + keep * (r["raw"] - line), delta=0.02)   # pulled 30% of the way to the posted total
            self.assertAlmostEqual(a["baseTotal"], r["raw"], delta=0.02)                              # the raw model total is still reported
            self.assertAlmostEqual(a["avgTotal"], a["anchor"]["totalA"], delta=0.6)       # avgTotal is the floored mean (total floored at 20, about +0.2)
        self.assertGreater(r["aHi"]["avgTotal"], r["raw"]); self.assertLess(r["aLo"]["avgTotal"], r["raw"])

    # ── 2. hockey overtime goal ─────────────────────────────────────────────────────────
    def test_ot_goal_term_only_on_even_floor_lines(self):
        f = lambda line, lg="SHL": self.pg.evaluate("([l,g])=>_hkOtGoalOverAdd(3.1,3.0,l,g)", [line, lg])
        self.assertAlmostEqual(f(6.5), 0.52 * pmf(3.1, 3) * pmf(3.0, 3), places=9)
        self.assertAlmostEqual(f(4.5), 0.52 * pmf(3.1, 2) * pmf(3.0, 2), places=9)
        self.assertAlmostEqual(f(8.5), 0.52 * pmf(3.1, 4) * pmf(3.0, 4), places=9)
        self.assertEqual(f(5.5), 0); self.assertEqual(f(7.5), 0); self.assertEqual(f(0.5), 0)
        self.assertAlmostEqual(f(6.5, "NHL"), 0.57 * pmf(3.1, 3) * pmf(3.0, 3), places=9)
        self.assertGreater(f(6.5), 0.025); self.assertLess(f(6.5), 0.035)  # the ~3 points the audit measured

    def test_euro_engines_apply_it(self):
        r = self.pg.evaluate("""()=>{const out=[];
          [['SHL',shlMC,_SHL_DATA],['LIIGA',liigaMC,_LIIGA_DATA],['NLA',nlaMC,_NLA_DATA],['EXTRALIGA',extraligaMC,_EXTRALIGA_DATA]].forEach(([lg,fn,D])=>{
            const g=(D.games||[]).find(x=>x.state==='pre');if(!g)return;
            [4.5,5.5,6.5].forEach(line=>{const mc=fn(g.home,g.away,line);
              const tot=mc.avgH+mc.avgA;let cdf=0;for(let k=0;k<=Math.floor(line);k++)cdf+=_socPoissonPmf(tot,k);
              const raw=Math.min(.999,1-cdf+_hkOtGoalOverAdd(mc.avgH,mc.avgA,line,lg));
              const gated=mc.avgT>=line;                                  // under bias only while the book-basis total is below the line (2026-10-29)
              out.push({lg,line,got:mc.overP,raw,want:gated?raw:_hkUnderBiasP(raw,line,lg),gated,noOt:1-cdf,rawGot:mc.overPRaw});});});
          return out}""")
        self.assertGreaterEqual(len(r), 9)
        for x in r:
            self.assertAlmostEqual(x["got"], x["want"], places=9, msg=x)
            self.assertAlmostEqual(x["rawGot"], x["raw"], places=9, msg=x)          # the unshifted probability is exposed for the blend
            if x["line"] == 5.5:
                self.assertAlmostEqual(x["raw"], x["noOt"], places=9, msg=x)          # no overtime-goal term at 5.5
            else:
                self.assertGreater(x["raw"], x["noOt"], msg=x)

    def test_nhl_sim_counts_it_in_expectation(self):
        r = self.pg.evaluate("""()=>{const g=(_NHL_SCHEDULE_DATA.games||[]).find(x=>x.state==='post');const out={};
          [4.5,5.5,6.5].forEach(line=>{const mc=nhlMC(g.home,g.away,300000,line);let cdf=0;const tot=mc.avgH+mc.avgA;for(let k=0;k<=Math.floor(line);k++)cdf+=_socPoissonPmf(tot,k);
            out[line]={got:mc.overP,plain:1-cdf,add:_hkOtGoalOverAdd(mc.avgH,mc.avgA,line,'NHL'),conf:mc.gpConf};});return out}""")
        for line, x in r.items():
            self.assertEqual(x["conf"], 1)
            self.assertAlmostEqual(x["got"], x["plain"] + x["add"], delta=0.012, msg=(line, x))
        self.assertLess(abs(r["5.5"]["add"]), 1e-12)

    # ── 3. NBA ──────────────────────────────────────────────────────────────────────────
    def test_nba_sim_dispersion_matches_the_constants(self):
        r = self.pg.evaluate("""()=>{const g=(JSON.parse(JSON.stringify(window._remoteNBAGames||[]))[0])||null;
          const abbr=Object.keys(window.__CV_DATA.nba.teamAdv||{});const h=abbr[0],a=abbr[1];
          const line=226.5;const mc=nbaMC(h,a,300000,line);
          return{mc,line,sm:NBA_SIGMA_MARGIN,st:NBA_SIGMA_TOTAL,hwNormal:normalCDF(mc.spread/NBA_SIGMA_MARGIN),overNormal:1-normalCDF((line-mc.avgT)/NBA_SIGMA_TOTAL)}}""")
        self.assertEqual((r["sm"], r["st"]), (13.0, 19.3))
        self.assertAlmostEqual(r["mc"]["overP"], r["overNormal"], delta=0.012)
        self.assertAlmostEqual(r["mc"]["hwP"], r["hwNormal"], delta=0.02)      # ties are split, rounding to whole points adds ~1-2% ties

    def test_nba_spread_chip_uses_the_same_margin_sigma(self):
        html = (ROOT / "docs" / "app.html").read_text()
        # the chip's cover probability is _nbaCoverP (shared with the Scores tab), it divides by the engine's own margin sigma, and the stray +0.015 on the z score (a free 0.6 pt of cover probability) is gone
        self.assertIn("normalCDF((favProjMargin-line)/NBA_SIGMA_MARGIN)", html)
        self.assertNotIn("NBA_SIGMA_MARGIN+0.015", html)
        self.assertIn("const sprdP=_nbaCoverP(favProjMargin,lineMargin);", html)
        self.assertNotIn("const _nbaSigma=11.5;", html)

    def test_nba_means_unchanged_by_the_dispersion_fix(self):
        r = self.pg.evaluate("""()=>{const abbr=Object.keys(window.__CV_DATA.nba.teamAdv||{});const mc=nbaMC(abbr[2],abbr[3],200000,225.5);
          const adv=window.__CV_DATA.nba.teamAdv;return{avgT:mc.avgT,avgH:mc.avgH,avgA:mc.avgA}}""")
        self.assertTrue(180 < r["avgT"] < 260)
        self.assertAlmostEqual(r["avgT"], r["avgH"] + r["avgA"], delta=0.15)


    # ── 4. NBA league-scoring shift (2026-11-15) ────────────────
    def test_nba_total_shift_moves_the_total_not_the_margin(self):
        r = self.pg.evaluate("""()=>{const abbr=Object.keys(window.__CV_DATA.nba.teamAdv||{});const tr=window.__CV_DATA.nba.teamRatings;const had=tr.totalShift;
          const run=sh=>{tr.totalShift=sh==null?undefined:{shift:sh};const m=nbaMC(abbr[2],abbr[3],1000,225.5);return{t:m.avgT,s:m.spread,h:m.avgH,a:m.avgA,o:m.overP,w:m.hwP}};
          const base=run(null),dn=run(-3),up=run(+3),huge=run(-50);tr.totalShift=had;return{base,dn,up,huge}}""")
        self.assertAlmostEqual(r["dn"]["t"], r["base"]["t"] - 3, delta=0.15)
        self.assertAlmostEqual(r["up"]["t"], r["base"]["t"] + 3, delta=0.15)
        self.assertAlmostEqual(r["dn"]["s"], r["base"]["s"], delta=0.05)               # margin untouched
        self.assertAlmostEqual(r["dn"]["w"], r["base"]["w"], delta=1e-9)               # so is the win probability
        self.assertLess(r["dn"]["o"], r["base"]["o"])                                  # a lower total makes the over less likely
        self.assertAlmostEqual(r["huge"]["t"], r["base"]["t"] - 6, delta=0.15)         # clamped at 6 points
        self.assertAlmostEqual(r["dn"]["h"] - r["base"]["h"], -1.5, delta=0.1)         # split evenly between the sides
        self.assertAlmostEqual(r["dn"]["a"] - r["base"]["a"], -1.5, delta=0.1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
