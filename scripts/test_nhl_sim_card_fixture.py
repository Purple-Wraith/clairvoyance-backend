#!/usr/bin/env python3
"""NHL: the card on the page, the Scores tab and the Simulations tab read the same total line and the same prices -- on FIXED data (clock, schedule, team numbers), so no day's schedule/odds can move it.

2026-12-07: test_sim_card_parity.py reported "NSH at STL: OVER Scores .3651 vs card .4448".  The schedule file was older than the 18 h price cap, so the schedule card, Scores and Simulations all (rightly) used
no market prices; the "card" the test built was the retired ESPN-scoreboard one (_nhlGameCard, no longer on the page), handed the day-old prices as live ones.  This pins the rule on the card the page renders
(renderNHLUpcoming): fresh ESPN prices, a stale file, and a Flashscore main line that differs from ESPN's.

Every docs/*.json is withheld and every other host is blocked (?nosb=1 keeps Supabase untouched):

    python3 scripts/test_nhl_sim_card_fixture.py
"""
import functools, http.server, threading, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NOW = "2026-12-07T16:23:00Z"
GAME = "2026-12-07T23:00Z"
FRESH, STALE = "2026-12-07 14:00 UTC", "2026-12-06 21:18 UTC"      # 2 h and 19 h before NOW (the cap is 18 h)

# Fixed clubs, one schedule per case; returns what the rendered card stated, what Scores states and what a Simulations run samples.
RUN = r"""async([generated,withFlashscore,game])=>{
  const club={gp:25,gf60:3.0,ga60:3.0,gsax:0,hdsv:null,sv:.905,pp:_NHL_LG_PP,pk:_NHL_LG_PK,hv:{off:0,fin:0,def:0,pp:0,pk:0},edge:{},priorW:0,series:'',_syntheticEntry:true};
  NHL.STL=Object.assign({},club);NHL.NSH=Object.assign({},club,{gf60:2.8});
  MONEYPUCK.teams={};MONEYPUCK.goalies=[];
  const g={id:'fx1',date:game,home:'STL',away:'NSH',state:'pre',homeML:-142,awayML:120,spread:-1.5,overUnder:6.5,ouOver:-250,ouUnder:200};   // lopsided O/U prices: a blend is unmistakable
  if(withFlashscore){g.ou=5.5;g.odds={at:generated.replace(' UTC',':00Z').replace(' ','T'),ml:{home:1.70,away:2.20},ou:[{line:5.5,over:1.45,under:2.75},{line:6.5,over:1.95,under:1.86}],pl:{'-1.5':{home:2.6,away:1.5},'+1.5':{home:1.27,away:3.6}}};}
  const rematch={id:'fx2',date:'2027-03-10T01:00Z',home:'STL',away:'NSH',state:'pre'};                                     // no prices: must never be borrowed from or lend to the first meeting
  _NHL_SCHEDULE_DATA={generated_at:generated,games:[g,rematch]};
  // the page's own NHL schedule view (not a hand-picked card builder)
  const day=new Date(game).toLocaleDateString('sv-SE',{timeZone:'America/Denver'}),sel=document.getElementById('nhl-filter-day');
  sel.innerHTML='<option value="'+day+'">'+day+'</option>';sel.value=day;
  const saved=window._autoLockLegs;window._autoLockLegs=[];
  await renderNHLUpcoming();
  const legs=window._autoLockLegs.filter(l=>l.sport==='NHL'&&l.hA==='STL');window._autoLockLegs=saved;
  const m=side=>legs[0].markets.find(x=>x.side===side),lab=s=>legs[0].markets.find(x=>x.label===s);
  const card={n:legs.length,hP:lab('STL ML').prob,over:m('over').prob,line:parseFloat(m('over').label.replace('OVER ',''))};
  const s=_scSimCompute({k:'nhl',tag:'NHL',home:'STL',away:'NSH',startMs:Date.parse(game)});
  const scores={hP:s.hP,over:s.lean==='O'?s.leanP:1-s.leanP,line:s.line};
  const r=_simRun('nhl','STL','NSH',20000,{injury:true,home:true,neutral:false,playoff:false,form:true,weather:false});
  const sim={hP:r.hP,over:r.overP,line:r.line,src:r.lineSrc};
  const model=nhlEns('STL','NSH',card.line,null);                            // no market at all
  return{card,scores,sim,model:{hP:model.p,over:model.ouP}};
}"""


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        H = type("Q", (http.server.SimpleHTTPRequestHandler,), {"log_message": lambda *a: None})
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(H, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{cls.srv.server_address[1]}/"
        cls.pw = sync_playwright().start()
        cls.b = cls.pw.chromium.launch()
        cls.pg = cls.b.new_context(timezone_id="America/Denver", locale="en-US").new_page()
        cls.pg.set_default_timeout(90000)
        cls.errors = []
        cls.pg.on("pageerror", lambda e: cls.errors.append(str(e)))

        def handle(route):
            url = route.request.url
            if not url.startswith(base):
                return route.abort()
            if url.split("?")[0].endswith(".json"):
                return route.fulfill(status=404, body="")
            return route.continue_()
        cls.pg.route("**/*", handle)
        cls.pg.clock.set_fixed_time(NOW)
        cls.pg.goto(base + "app.html?nosb=1", wait_until="domcontentloaded")
        cls.pg.wait_for_function("typeof renderNHLUpcoming==='function'&&typeof _scSimCompute==='function'&&typeof _simRun==='function'&&typeof _NHL_LG_PP!=='undefined'")
        cls.pg.wait_for_timeout(3000)    # let boot-time patches land before the fixture overwrites the clubs

    @classmethod
    def tearDownClass(cls):
        cls.b.close(); cls.pw.stop(); cls.srv.shutdown()

    def run_case(self, generated, flashscore=False):
        r = self.pg.evaluate(RUN, [generated, flashscore, GAME])
        c, s, m = r["card"], r["scores"], r["sim"]
        self.assertEqual(c["n"], 1)
        self.assertEqual(m["src"], "posted")
        self.assertEqual([s["line"], m["line"]], [c["line"], c["line"]], r)
        self.assertAlmostEqual(s["hP"], c["hP"], delta=0.002, msg=r)
        self.assertAlmostEqual(s["over"], c["over"], delta=0.002, msg=r)
        self.assertAlmostEqual(m["hP"], c["hP"], delta=0.015, msg=r)        # 20,000 seeded games
        self.assertAlmostEqual(m["over"], c["over"], delta=0.015, msg=r)
        self.assertEqual(self.errors, [])
        return r

    def test_fresh_schedule_prices_move_all_three_together(self):
        r = self.run_case(FRESH)
        self.assertEqual(r["card"]["line"], 6.5)
        self.assertGreater(r["card"]["over"] - r["model"]["over"], 0.05, "the posted over price should pull the card well above the pure model")

    def test_a_stale_schedule_file_drops_the_prices_from_all_three(self):
        r = self.run_case(STALE)
        self.assertEqual(r["card"]["line"], 6.5)
        self.assertAlmostEqual(r["card"]["over"], r["model"]["over"], delta=1e-9)
        self.assertAlmostEqual(r["card"]["hP"], r["model"]["hP"], delta=1e-9)

    def test_stale_flashscore_odds_are_dropped_with_it(self):
        r = self.run_case(STALE, flashscore=True)
        self.assertEqual(r["card"]["line"], 6.5)                           # ESPN's line, not the day-old Flashscore main line
        self.assertAlmostEqual(r["card"]["over"], r["model"]["over"], delta=1e-9)

    def test_a_fresh_flashscore_main_line_is_the_line_everywhere(self):
        r = self.run_case(FRESH, flashscore=True)
        self.assertEqual(r["card"]["line"], 5.5)
        self.assertNotAlmostEqual(r["card"]["over"], r["model"]["over"], delta=0.01)


if __name__ == "__main__":
    unittest.main()
