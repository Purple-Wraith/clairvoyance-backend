#!/usr/bin/env python3
"""NBA model fixes of 2026-12-03 (owner: "do the NBA model fixes") -- docs/app.html nbaMC / nbaEns / _nbaHeroSync.

  1. NBA_MARGIN_SHRINK: the projected SPREAD (and the projected scores) is pulled toward 0 by 0.8; the win probability is NOT shrunk.
  2. NBA_TOTAL_ANCHOR: half of the gap to a REAL posted total is closed (total only; margin untouched); no posted total, the card's own made-up line, or the 220.5 default never anchor.
  3. _nbaHeroSync: the Home page's NBA moneyline hero picks are re-priced with nbaEns from the schedule's moneylines, re-gated at 62%.

    python3 scripts/test_nba_model_fixes.py
"""
import functools, http.server, json, socketserver, sys, threading, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


class Page(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()
        cls.pg = cls.browser.new_page(viewport={"width": 1300, "height": 900})
        cls.errors = []
        cls.pg.on("pageerror", lambda e: cls.errors.append(str(e)))
        cls.pg.goto(f"http://127.0.0.1:{cls.srv.server_address[1]}/app.html?nosb=1&nosw=1")
        cls.pg.wait_for_function("typeof nbaEns==='function'&&typeof _nbaHeroSync==='function'&&window.__CV_DATA&&window.__CV_DATA.nba&&window.__CV_DATA.nba.teamAdv&&Object.keys(window.__CV_DATA.nba.teamAdv).length>=30")
        cls.pg.wait_for_function("window._NBA_SCHED&&window._NBA_SCHED.games", timeout=60000)
        cls.pg.wait_for_timeout(1500)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close(); cls.pw.stop(); cls.srv.shutdown()

    def ev(self, js, arg=None):
        return self.pg.evaluate(js, arg) if arg is not None else self.pg.evaluate(js)


PAIRS = "[['BOS','NY'],['HOU','TOR'],['MIA','CHI'],['DEN','LAL'],['OKC','UTAH'],['SA','DAL']]"


class Margin(Page):
    def test_constants(self):
        self.assertEqual(self.ev("[NBA_MARGIN_SHRINK,NBA_TOTAL_ANCHOR]"), [0.8, 0.5])

    def test_spread_is_the_unshrunk_margin_times_the_shrink_and_win_probability_is_not_shrunk(self):
        r = self.ev("""()=>{const inv=p=>{let lo=-60,hi=60;for(let i=0;i<80;i++){const m=(lo+hi)/2;if(normalCDF(m/NBA_SIGMA_MARGIN)<p)lo=m;else hi=m;}return(lo+hi)/2;};
          return %s.map(([h,a])=>{const m=nbaMC(h,a,1,225.5,{noInj:true});return{h,a,spread:m.spread,raw:inv(m.hwP0),hwP0:m.hwP0};});}""" % PAIRS)
        for x in r:
            self.assertAlmostEqual(x["spread"], 0.8 * x["raw"], delta=0.15, msg=x)            # spread = 0.8 x the margin the win probability still uses
        self.assertTrue(any(abs(x["raw"]) > 2 for x in r))

    def test_total_and_scores_stay_consistent_after_the_shrink(self):
        r = self.ev("""()=>{const m=nbaMC('BOS','NY',1,225.5,{noInj:true});return{t:m.avgT,h:m.avgH,a:m.avgA,s:m.spread};}""")
        self.assertAlmostEqual(r["h"] + r["a"], r["t"], delta=0.11)
        self.assertAlmostEqual(r["h"] - r["a"], r["s"], delta=0.11)

    def test_win_probability_keeps_the_full_margin_while_the_spread_is_shrunk(self):
        r = self.ev("""()=>%s.map(([h,a])=>{const m=nbaMC(h,a,1,225.5,{noInj:true});return{hwP0:m.hwP0,hwP:m.hwP,s:m.spread};})""" % PAIRS)
        for x in r:
            if abs(x["s"]) > 1:                                                                  # hwP is the probability from the SHRUNK margin, hwP0 the one the ensemble uses
                self.assertGreater(abs(x["hwP0"] - 0.5), abs(x["hwP"] - 0.5), x)


class Anchor(Page):
    def test_a_posted_total_closes_half_the_gap_and_leaves_the_margin_alone(self):
        r = self.ev("""()=>%s.map(([h,a])=>{const b=nbaMC(h,a,1,225.5,{noInj:true}),L=b.avgT+12,c=nbaMC(h,a,1,L,{noInj:true,mktTotal:L});
          return{want:b.avgT+.5*12,got:c.avgT,s0:b.spread,s1:c.spread};})""" % PAIRS)
        for x in r:
            self.assertAlmostEqual(x["got"], x["want"], delta=0.15, msg=x)
            self.assertAlmostEqual(x["s0"], x["s1"], delta=0.11, msg=x)

    def test_only_a_real_posted_total_anchors(self):
        # The anchor closes the gap to the posted total BEFORE the injury adjustment, so live injuries would shift "base + 5" by half their total effect: take them out for this check, then put them back.
        r = self.ev("""()=>{const keep=window.computeInjuryImpact;window.computeInjuryImpact=()=>({penalty:0,flag:false,players:[]});
          try{const base=nbaEns('BOS','NY',null).mcD.avgT;
          return{base,real:nbaEns('BOS','NY',{ou:base+10}).mcD.avgT,synth:nbaEns('BOS','NY',{ou:base+10,synth:true}).mcD.avgT,alt:nbaEns('BOS','NY',{overUnder:base+10}).mcD.avgT};}
          finally{window.computeInjuryImpact=keep;}}""")
        self.assertAlmostEqual(r["real"], r["base"] + 5, delta=0.2)
        self.assertAlmostEqual(r["alt"], r["base"] + 5, delta=0.2)                              # ESPN's own field name counts too
        self.assertAlmostEqual(r["synth"], r["base"], delta=0.05)                               # the card's made-up line (its own projection) never anchors

    def test_moneyline_probability_does_not_depend_on_the_posted_total(self):
        r = self.ev("""()=>({a:nbaEns('HOU','TOR',{hL:'-150',aL:'+130'}).p,b:nbaEns('HOU','TOR',{hL:'-150',aL:'+130',ou:240}).p})""")
        self.assertAlmostEqual(r["a"], r["b"], places=9)

    def test_over_probability_at_the_posted_line_is_pulled_toward_50(self):
        r = self.ev("""()=>{const base=nbaEns('BOS','NY',null).mcD,L=base.avgT-9,raw=1-normalCDF((L-base.avgT)/NBA_SIGMA_TOTAL),got=nbaEns('BOS','NY',{ou:L}).mcD.overP;return{raw,got};}""")
        self.assertGreater(r["raw"], r["got"]); self.assertGreater(r["got"], 0.5)


class Hero(Page):
    def home_rows(self, rows, games):
        return self.ev("""([rows,games])=>{
          const D=window.__CV_DATA;D.heroPicksForDay=rows;window._NBA_SCHED={games};
          const el=document.getElementById('home-best-bets');renderHomeBestBets();
          return{html:el?el.innerText:null,card:rows.map(r=>_nbaHeroSync(r))};}""", [rows, games])

    def game(self, h, a, hml, aml):
        return {"home": h, "away": a, "state": "pre", "date": "2026-12-05T01:30Z", "homeML": hml, "awayML": aml, "seasonType": 2}

    def row(self, pick, game, prob=80.0):
        return {"sport": "NBA", "game": game, "pick": pick, "prob": prob, "ev": 5.0, "evGrade": "B", "confidence": 70, "ml": "-300", "grade": "LOCK", "note": "NetRtg: x"}

    def test_row_is_repriced_with_the_cards_own_probability(self):
        out = self.ev("""()=>{window._NBA_SCHED={games:[%s]};
          const e=nbaEns('HOU','TOR',{hL:'-400',aL:'+320'});return{p:e.p,rows:_nbaHeroSync(%s)};}""" % (
            json.dumps(self.game("HOU", "TOR", -400, 320)), json.dumps(self.row("HOU ML -400", "TOR @ HOU", 99.0))))
        e_p, r = out["p"], out["rows"]
        if e_p > 0.62:
            self.assertAlmostEqual(r["prob"], round(e_p * 100, 1), places=1)
            self.assertTrue(r["pick"].startswith("HOU ML"))
            self.assertEqual(r["grade"], "LOCK" if e_p > 0.67 else "GOOD")
        elif 1 - e_p > 0.62:
            self.assertTrue(r["pick"].startswith("TOR ML"))
        else:
            self.assertIsNone(r)

    def test_row_the_card_no_longer_rates_above_62_is_dropped(self):
        out = self.ev("""()=>{window._NBA_SCHED={games:[%s]};const e=nbaEns('MIA','CHI',{hL:'-110',aL:'-110'});return{p:e.p,r:_nbaHeroSync(%s)};}""" % (
            json.dumps(self.game("MIA", "CHI", -110, -110)), json.dumps(self.row("MIA ML -110", "CHI @ MIA", 70.0))))
        if 0.38 <= out["p"] <= 0.62:
            self.assertIsNone(out["r"])

    def test_unknown_game_missing_lines_props_and_other_sports_are_left_alone(self):
        rows = [self.row("HOU ML -400", "TOR @ HOU"), dict(self.row("HOU ML -400", "TOR @ HOU"), sport="NHL"),
                dict(self.row("OVER 22.5 pts", "TOR @ HOU"), propPlayer="X"), self.row("ZZZ ML -200", "YYY @ ZZZ")]
        out = self.ev("""([rows])=>{window._NBA_SCHED={games:[{home:'HOU',away:'TOR',state:'pre',date:'2026-12-05T01:30Z',homeML:null,awayML:null}]};return rows.map(r=>_nbaHeroSync(r));}""", [rows])
        for src, got in zip(rows, out):
            self.assertEqual(got, src)

    def test_home_page_renders_the_repriced_rows(self):
        h = self.home_rows([self.row("HOU ML -400", "TOR @ HOU")], [self.game("HOU", "TOR", -400, 320)])
        self.assertIsNotNone(h["html"])
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
