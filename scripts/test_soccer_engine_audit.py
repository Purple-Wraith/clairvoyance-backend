#!/usr/bin/env python3
"""Soccer engine audit fixes (2026-12-01), real engine in a real browser against the repo's own data:

  A1  the model gives the SAME number whichever tabs were opened (SOC_OPTA_ENABLED=false makes every path ignore Opta even when loaded; the code behind the switch still works)
  A2  with the switch on, the Opta blend keeps the league's scoring level (it used to pull mean goals down .13-.31 per game)
  A4  home / draw / away always add to 100% and every side that can qualify keeps exactly the stated probability it had (so the 65% floor and the tier bars need no retune)
  A5  club-name matching: aliases and accents resolve, whole words only ('Villarreal' is not 'Villa')
  A6  injuries: neutral for soccer; the dead weight / threshold controls are gone
  A7  no first-word fallback in the static table; the Scores simulator has no team model when EITHER club is unknown; CL-only clubs are shrunk toward the competition mean

    python3 scripts/test_soccer_engine_audit.py
"""
from __future__ import annotations

import functools, http.server, json, os, re, socketserver, threading, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("CV_ROOT") or HERE.parent)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


class Engine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()
        cls.pg = cls.browser.new_page()
        cls.errors = []
        cls.pg.on("pageerror", lambda e: cls.errors.append(str(e)))
        for pat in ("**/*espn*/**", "**/*workers.dev*", "**/*open-meteo*/**", "**/*nominatim*/**"):
            cls.pg.route(pat, lambda r: r.abort())
        cls.pg.goto(f"http://127.0.0.1:{cls.srv.server_address[1]}/app.html?nosb=1&nosw=1")
        cls.pg.wait_for_function("typeof _socXG==='function'&&typeof _simRun==='function'&&typeof _socMarketBlend==='function'&&window.__CV_FBREF!=null", timeout=90000)
        cls.pg.evaluate("loadSoccerStandingsSnapshot()")
        cls.pg.wait_for_timeout(1500)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close(); cls.pw.stop(); cls.srv.shutdown()

    def ev(self, js, arg=None):
        return self.pg.evaluate(js, arg) if arg is not None else self.pg.evaluate(js)

    # ------------------------------------------------------------------------------------------------------------ A1 / A2
    SNAP = """async([load,limit])=>{
      if(load){await Promise.all(['pl','liga','ita','bl','cl'].map(k=>loadLeagueOptaStats(k)));}
      const out=[];
      for(const lk of ['pl','liga','ita','cl']){
        const names=Object.keys(window.__CV_FBREF[lk].teams).slice(0,limit);
        for(const a of names)for(const b of names){ if(a===b)continue;
          const A=_leagueStandCache[lk]?(_leagueStandCache[lk].find(r=>r.name.toLowerCase()===a)||{}).name||a:a, B=_leagueStandCache[lk]?(_leagueStandCache[lk].find(r=>r.name.toLowerCase()===b)||{}).name||b:b;
          const hX=_socXG(A,lk),aX=_socXG(B,lk),eg=_socExpectedGoals(hX,aX,lk,A,B),mc=_soccerMC(eg.hxg,eg.axg),bl=_socMarketBlend(mc.hWin,mc.draw,mc.aWin,null,null,null);
          out.push([lk,A,B,eg.hxg,eg.axg,mc.hWin,mc.draw,mc.aWin,bl.hP,bl.dP,bl.aP,JSON.stringify(eg.factors)]);
        }
      }
      return out;}"""

    def test_a1_switch_is_off_and_tab_history_changes_nothing(self):
        self.assertIs(self.ev("window.SOC_OPTA_ENABLED"), False)
        before = self.ev(self.SNAP, [False, 8])
        self.assertGreater(len(before), 100)
        loaded = self.ev("()=>['pl','liga','ita','bl','cl'].filter(k=>window.__CV_OPTA&&window.__CV_OPTA[k]).length")
        after = self.ev(self.SNAP, [True, 8])          # opens every league's Opta file, like a user visiting each MATCHES tab
        self.assertGreaterEqual(self.ev("()=>['pl','liga','ita','bl','cl'].filter(k=>window.__CV_OPTA&&window.__CV_OPTA[k]).length"), 4, "Opta data should be loaded for this check to mean anything")
        self.assertEqual(before, after, "Opta loaded or not must not change a single number while the switch is off")
        for row in after:
            f = json.loads(row[11])
            for k in ("style", "power", "advanced"):
                self.assertEqual((f[k]["home"], f[k]["away"]), (1, 1), (row[:3], k))
            self.assertEqual(self.ev("([a,b,l])=>_optaPowerRankFactors(a,b,l)", [row[1], row[2], row[0]]), {"home": 1, "away": 1})
            break

    def test_a1_a2_code_behind_the_switch_still_works_and_keeps_the_scoring_level(self):
        self.ev(self.SNAP, [True, 1])
        off = self.ev(self.SNAP, [False, 40])           # every club of each league (20 / 20 / 20), all ordered pairs
        self.pg.evaluate("window.SOC_OPTA_ENABLED=true")
        try:
            on = self.ev(self.SNAP, [False, 40])
        finally:
            self.pg.evaluate("window.SOC_OPTA_ENABLED=false")
        self.assertNotEqual(off, on, "turning the switch on must actually bring Opta in")
        for lk in ("pl", "liga", "ita"):
            t0 = [r[3] + r[4] for r in off if r[0] == lk]
            t1 = [r[3] + r[4] for r in on if r[0] == lk]
            m0, m1 = sum(t0) / len(t0), sum(t1) / len(t1)
            self.assertLess(abs(m1 / m0 - 1), 0.03, "%s: mean projected goals %.2f off vs %.2f on (the blend used to deflate scoring 5-10%%)" % (lk, m0, m1))
        sample = next(r for r in on if r[0] == "pl")
        self.assertTrue(any(abs(json.loads(sample[11])[k]["home"] - 1) > 1e-9 for k in ("style", "power", "advanced")))

    # ------------------------------------------------------------------------------------------------------------ A5 / A7
    def test_a5_aliases_accents_and_whole_words(self):
        pairs = [("Manchester City", "Man City", True), ("Manchester United", "Man Utd", True), ("Tottenham Hotspur", "Spurs", True), ("Paris Saint-Germain", "Paris SG", True),
                 ("Bayern Munich", "FC Bayern", True), ("Fenerbahce", "Fenerbahçe", True), ("Bodo/Glimt", "Bodø/Glimt", True), ("Bayer Leverkusen", "Bayer 04", True),
                 ("FC Cologne", "Köln", True), ("Borussia Monchengladbach", "M'gladbach", True), ("Atletico Madrid", "Atlético", True), ("Inter Milan", "Inter", True),
                 ("Aston Villa", "Villa", True), ("Real Betis", "Betis", True), ("Newcastle United", "Newcastle", True),
                 ("Villarreal", "Villa", False), ("Real Oviedo", "Real Madrid", False), ("Manchester City", "Manchester United", False), ("Sporting CP", "Sporting Gijon", False),
                 ("Real Madrid", "Real Sociedad", False), ("Sheffield United", "Sheffield Wednesday", False)]
        got = self.ev("(ps)=>ps.map(p=>_socNameEq(p[0],p[1]))", pairs)
        for (a, b, want), g in zip(pairs, got):
            self.assertEqual(g, want, "%s vs %s" % (a, b))

    def test_a5_every_club_in_the_data_resolves_to_its_own_opta_row_and_no_two_share_one(self):
        res = self.ev("""async()=>{
          await Promise.all(['pl','liga','ita','bl','cl'].map(k=>loadLeagueOptaStats(k)));
          const out={};
          for(const lk of ['pl','liga','ita','bl','cl']){
            const rows=window.__CV_OPTA[lk].attacking.map(r=>r.team),clubs=Object.keys(window.__CV_FBREF[lk].teams),hit={},miss=[];
            for(const c of clubs){const i=_socFindIdx(c,rows);if(i<0)miss.push(c);else hit[i]=(hit[i]||0)+1;}
            out[lk]={miss,dup:Object.keys(hit).filter(i=>hit[i]>1).length,n:clubs.length};
          }
          return out;}""")
        for lk, r in res.items():
            self.assertEqual(r["miss"], [], lk)
            self.assertEqual(r["dup"], 0, lk)

    def test_a7_static_table_never_falls_back_to_the_first_word(self):
        res = self.ev("""()=>{
          const f=n=>{const x=_socXGRaw(n,'zz-no-live-data');return x?(x.xg||0):null;};
          return {oviedo:f('Real Oviedo'),gijon:f('Sporting Gijon'),usg:f('Union Saint-Gilloise'),girona:f('Girona'),celtic:f('Celtic'),
                  newcastle:f('Newcastle United'),spurs:f('Tottenham Hotspur'),atm:f('Atletico Madrid'),madrid:f('Real Madrid'),mci:f('Manchester City')};}""")
        for k in ("oviedo", "gijon", "usg", "girona", "celtic"):
            self.assertIsNone(res[k], k)
        for k in ("newcastle", "spurs", "atm", "madrid", "mci"):          # real static entries still resolve (short keys like 'newcastle' / 'tottenham')
            self.assertIsNotNone(res[k], k)

    def test_a7_simulator_needs_both_clubs(self):
        res = self.ev("""()=>{
          const F={injury:true,home:true,neutral:false,playoff:false,form:true,weather:false};
          const names=_leagueStandCache.pl.map(r=>r.name);
          const ok=_simRun('pl',names[0],names[1],2000,F), one=_simRun('pl',names[0],'Nonexistent Rovers',2000,F), other=_simRun('pl','Nonexistent Rovers',names[1],2000,F), none=_simRun('pl','Nonexistent Rovers','Imaginary Town',2000,F);
          return {ok:ok.hasModel,one:one.hasModel,other:other.hasModel,none:none.hasModel,badge:one.badge};}""")
        self.assertTrue(res["ok"])
        self.assertFalse(res["one"]); self.assertFalse(res["other"]); self.assertFalse(res["none"])
        self.assertIn("NO TEAM MODEL", res["badge"])

    def test_a7_cl_only_clubs_are_shrunk_toward_the_competition_mean(self):
        res = self.ev("""()=>{
          const fb=window.__CV_FBREF.cl.teams;
          const raw=n=>{const t=fb[n];return t.gf/t.mp;};
          const names=Object.keys(fb);
          const only=names.filter(n=>!_clDomesticContext(n));
          const rows=only.map(n=>{const x=_socXG(n,'cl'),g=fb[n];const r=x.xg;return {n,own:raw(n),used:r,games:_socCurSeasonGames(_socXGFromFBref(n,'cl')),src:x.src};});
          const withDom=names.filter(n=>_clDomesticContext(n)).slice(0,3).map(n=>[n,_socXG(n,'cl').src]);
          const mean=names.reduce((s,n)=>s+raw(n),0)/names.length;
          return {rows,mean,withDom,K:_CL_ONLY_PRIOR_K};}""")
        self.assertGreaterEqual(len(res["rows"]), 10)
        pulled = 0
        for r in res["rows"]:
            self.assertIn("cl-prior", r["src"], r["n"])
            lo, hi = sorted((r["own"], res["mean"]))
            self.assertTrue(lo - 1e-6 <= r["used"] <= hi + 1e-6, "%s: used %.2f must sit between its own %.2f and the CL mean %.2f" % (r["n"], r["used"], r["own"], res["mean"]))
            pulled += abs(r["used"] - res["mean"]) < abs(r["own"] - res["mean"]) - 1e-9
        self.assertGreaterEqual(pulled, len(res["rows"]) - 1)
        for _, src in res["withDom"]:
            self.assertNotIn("cl-prior", src)

    # ------------------------------------------------------------------------------------------------------------ A4
    def test_a4_three_way_sums_to_one_and_qualifying_sides_keep_their_probability(self):
        res = self.ev("""()=>{
          const rows=[];let seed=11;const rnd=()=>{seed=(seed*1664525+1013904223)%4294967296;return seed/4294967296;};
          for(let i=0;i<4000;i++){
            let h=.05+rnd()*.85,d=.08+rnd()*.30,a=.03+rnd()*.7;const s=h+d+a;h/=s;d/=s;a/=s;
            const t=_socCal3(h,d,a),old=[_socCal(h),_socCal(d),_socCal(a)];
            rows.push({raw:[h,d,a],t,old});
          }
          return rows;}""")
        bad_sum = [r for r in res if abs(sum(r["t"]) - 1) > 1e-9 or min(r["t"]) < 0]
        self.assertEqual(bad_sum, [])
        top_moved = 0
        for r in res:
            i = 0 if r["old"][0] >= r["old"][2] else 2
            if r["old"][i] >= 0.62:                          # every qualifying side: the 62% OPTIMAL bar, the 65% floor, the 75% high-hit rule all sit above this
                self.assertAlmostEqual(r["t"][i], min(0.96, r["old"][i]), places=9)
            elif r["t"][i] < r["old"][i] - 1e-12:
                top_moved += 1
        self.assertGreater(top_moved, 100)                  # weaker leads do come down toward the plain renormalisation
        mean_draw_old = sum(r["old"][1] for r in res) / len(res)
        mean_draw_new = sum(r["t"][1] for r in res) / len(res)
        self.assertLess(mean_draw_new, mean_draw_old - 0.04)

    def test_a4_card_shows_a_coherent_3way_with_and_without_market_prices(self):
        res = self.ev("""()=>{
          const names=_leagueStandCache.pl.map(r=>r.name);const out=[];
          for(const withMkt of [false,true]){
            window._autoLockLegs=[];
            const g={id:'t',home:names[0],away:names[3],hAbbr:'AAA',aAbbr:'BBB',hScore:0,aScore:0,status:'pre',clock:'',date:new Date(Date.now()+6*3600e3).toISOString(),ou:2.5,hML:withMkt?-150:null,dML:withMkt?280:null,aML:withMkt?380:null};
            const html=_renderSocMatchCardRaw(g,'pl');const m=html.match(/3-way: Home (\\d+)% \\/ Draw (\\d+)% \\/ Away (\\d+)%/);
            const l=window._autoLockLegs[0];const by={};(l.markets||[]).forEach(x=>by[x.side]=x.prob);
            out.push({pct:m?[+m[1],+m[2],+m[3]]:null,probs:[by.home,by.draw,by.away]});
          }
          return out;}""")
        for r in res:
            self.assertIsNotNone(r["pct"])
            self.assertLessEqual(abs(sum(r["pct"]) - 100), 1)           # printed whole percents may be off by one from rounding
            self.assertAlmostEqual(sum(r["probs"]), 1.0, places=6)

    # ------------------------------------------------------------------------------------------------------------ A6
    def test_a6_injuries_are_neutral_for_soccer_even_if_a_list_appears(self):
        res = self.ev("""()=>{
          window.__CV_DATA=window.__CV_DATA||{};window.__CV_DATA.injuries=Object.assign({},window.__CV_DATA.injuries||{},{pl:[{name:'Test Striker',status:'Out',team:'ARS',pos:'F'}]});
          return ['cl','pl','liga','ita'].map(k=>computeInjuryImpact('ARS',k));}""")
        for r in res:
            self.assertEqual(r, {"penalty": 0, "flag": False, "players": []})

    def test_a6_dead_controls_and_false_claims_are_gone(self):
        html = (ROOT / "docs" / "app.html").read_text(encoding="utf-8")
        for dead in ("function applySoccerWeights", "window.SOCCER_ENS", "_SOC_MC_N", 'id="pl-w-mc"', 'id="cl-ev-thresh"', 'id="ita-min-p"', "Bivariate Poisson", "25K sims", "PROGRESSIVE PASSES", "FBref calibration"):
            self.assertNotIn(dead, html, dead)
        self.assertNotIn("(25k sims)", html)
        for lg in ("cl", "pl", "liga", "ita"):
            self.assertIn('id="%s-model-weights-b"' % lg, html)
        cfg = self.ev("""()=>{renderSoccerLeagueConfig('pl');renderSoccerLeagueConfig('cl');return [document.getElementById('pl-model-weights-b').innerText,document.getElementById('cl-model-weights-b').innerText];}""")
        self.assertIn("65%", cfg[0]); self.assertIn("UNDER capped at 64%", cfg[0]); self.assertIn("OFF", cfg[0])
        self.assertIn("none (Champions League is exempt)", cfg[1])

    def test_no_page_errors(self):
        self.assertEqual([e for e in self.errors if "soc" in e.lower() or "opta" in e.lower()], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
