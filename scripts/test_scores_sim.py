#!/usr/bin/env python3
"""SIM on the SCORES tab's UPCOMING cards (owner request 2026-12-01: "show the sims info for games that haven't started yet so I can just go in scores tab and see sim information on game cards").

Every upcoming card carries the seeded simulation the SIMULATIONS tab runs (_simRun): win % on each team row, then projected score, projected total, the posted O/U with OVER % and (soccer) the draw %.
Same fixtures as test_scores_tab.py (ESPN stubbed, Date.now() pinned to 2026-10-14 12:00 MDT).  _simRun / _simEnsureData are replaced by stubs so the numbers are known; the real simulator is covered by
the simulator's own tests, and the real engines were checked against the live schedules by hand (every NBA / NHL / CFB / soccer / European-hockey game on a real slate got a simulation).

    python3 scripts/test_scores_sim.py
"""
import json, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_scores_tab as T  # noqa: E402

STUB = """()=>{
  window.__calls=[];
  window._simEnsureData=async()=>null;
  window._simRun=function(k,h,a,N,flags){
    window.__calls.push([k,h,a,N,flags]);
    if(a==='MTL'||h==='MTL')return{hasModel:false};                       // a matchup the engine has no team model for
    var soc=k==='pl',pts=k==='nba'||k==='cfb';
    return{hasModel:true,hP:soc?.52:.6,aP:soc?.25:.4,dP:soc?.23:0,hMean:pts?110.2:2.6,aMean:pts?104.7:1.9,totMean:pts?214.9:4.5,line:pts?214.5:5.5,lineSrc:k==='nhl'&&h==='SEA'?'model':'posted',overP:.55,cfg:{soccer:soc,unit:pts?'pts':'goals'}};
  };
}"""


class SimCards(unittest.TestCase):
    setUpClass = T.Scores.__dict__["setUpClass"]
    tearDownClass = T.Scores.__dict__["tearDownClass"]
    page = T.Scores.page
    open_tab = T.Scores.open_tab
    cards = T.Scores.cards

    def tab(self):
        pg = self.page()
        pg.evaluate(STUB)
        self.open_tab(pg)
        return pg

    def wait_sims(self, pg):
        pg.wait_for_function("!_SC.simBusy&&!document.querySelector('.sc-sim.wait')")

    def card(self, pg, text):
        return pg.locator(f"#sc-root .sc-card:has-text('{text}')")

    def test_upcoming_cards_show_win_percent_on_each_row_and_the_sim_line(self):
        pg = self.tab(); self.wait_sims(pg)
        nba = self.card(pg, "LAL")                                              # LAL at BOS, upcoming
        self.assertEqual(nba.locator(".sc-sw").all_inner_texts(), ["40%", "60%"])           # away on top, home below
        self.assertIn("fav", nba.locator(".sc-sw").nth(1).get_attribute("class"))       # the likelier winner is lit
        self.assertNotIn("fav", nba.locator(".sc-sw").nth(0).get_attribute("class"))
        line = nba.locator(".sc-sim").inner_text()
        self.assertIn("PROJ 105–110", line); self.assertIn("TOTAL 215", line); self.assertIn("O/U 214.5 OVER 55%", line)
        pg.close()

    def test_live_and_final_cards_never_carry_a_sim(self):
        pg = self.tab(); self.wait_sims(pg)
        for x in pg.evaluate("[...document.querySelectorAll('#sc-root .sc-card.st-in,#sc-root .sc-card.st-post')].map(c=>({sim:c.querySelectorAll('.sc-sim,.sc-sw').length,t:c.innerText}))"):
            self.assertEqual(x["sim"], 0, x["t"])
        self.assertEqual(len([c for c in pg.evaluate("__calls") if c[1] in ("BOS",) and c[2] == "NYR"]), 0)      # the live game was never simulated
        pg.close()

    def test_the_simulator_gets_the_cards_teams_and_the_default_switches_once_each(self):
        pg = self.tab(); self.wait_sims(pg)
        calls = pg.evaluate("__calls")
        self.assertEqual(sorted((c[0], c[1], c[2]) for c in calls), [("nba", "BOS", "LAL"), ("nhl", "MTL", "TOR")])
        self.assertTrue(all(c[3] == 4000 for c in calls))
        self.assertEqual(calls[0][4], {"injury": True, "home": True, "neutral": False, "playoff": False, "form": True, "weather": False})
        pg.evaluate("_scPaint(true);_scPaint(true)")                                              # repaints reuse the cached result
        pg.wait_for_timeout(400)
        self.assertEqual(len(pg.evaluate("__calls")), len(calls))
        pg.close()

    def test_a_matchup_without_a_team_model_says_so_instead_of_showing_league_averages(self):
        pg = self.tab(); self.wait_sims(pg)
        self.assertEqual(pg.evaluate("[...document.querySelectorAll('.sc-sim.na')].length"), 1)       # MTL: the stub has no model
        c = self.card(pg, "MTL")
        self.assertIn("NO TEAM MODEL YET", c.locator(".sc-sim").inner_text())
        self.assertEqual(c.locator(".sc-sw").count(), 0)                                             # no made-up win %, the start-time dash stays
        self.assertEqual(c.locator(".sc-sc").all_inner_texts(), ["–", "–"])
        pg.close()

    def test_soccer_shows_the_draw_chance_and_the_simulator_gets_espns_team_names(self):
        pg = self.tab()
        pg.click("#sc-root [aria-label='Next day']")
        pg.wait_for_function("document.querySelector('#sc-date').value==='2026-10-15'&&document.querySelectorAll('#sc-root .sc-card').length>0")
        self.wait_sims(pg)
        c = self.card(pg, "Liverpool")
        self.assertEqual(c.locator(".sc-sw").all_inner_texts(), ["25%", "52%"])
        self.assertIn("DRAW 23%", c.locator(".sc-sim").inner_text())
        self.assertIn(["pl", "Liverpool", "Man City"], [[x[0], x[1], x[2]] for x in pg.evaluate("__calls")])
        sea = self.card(pg, "SEA").locator(".sc-sim").inner_text()                                   # hockey: goals keep one decimal; only the model's own total: no O/U / OVER claim
        self.assertIn("PROJ 1.9–2.6", sea); self.assertIn("TOTAL 4.5", sea); self.assertNotIn("OVER", sea)
        pg.close()

    def test_a_filtered_out_league_is_not_simulated(self):
        pg = self.page(); pg.evaluate(STUB)
        self.open_tab(pg); self.wait_sims(pg)
        pg.evaluate("window.__calls=[];_SC.sim={}")                                                   # forget what the first paint simulated
        pg.click("#sc-root [data-sc=lg][data-v=NBA]")
        pg.wait_for_function("__calls.length>=1"); self.wait_sims(pg)
        self.assertEqual([c[0] for c in pg.evaluate("__calls")], ["nba"])
        pg.close()

    def test_football_cards_resolve_espns_abbreviation_to_the_club_name_the_simulator_expects(self):
        pg = self.page()
        pg.evaluate("""()=>{window._NFL_DATA=window._NFL_DATA||{};}""")
        names = pg.evaluate("""()=>{
          const keep=[typeof _NFL_DATA!=='undefined'?_NFL_DATA:null,typeof _CFB_DATA!=='undefined'?_CFB_DATA:null];
          _NFL_DATA={teams:{WAS:{name:'Washington Commanders'},KC:{name:'Kansas City Chiefs'}}};
          _CFB_DATA={conferences:{SEC:[{abbr:'UGA',name:'Georgia'},{abbr:'AUB',name:'Auburn'}]}};
          const r=[_scSimName({k:'nfl',home:'KC',away:'WSH'},'h'),_scSimName({k:'nfl',home:'KC',away:'WSH'},'a'),_scSimName({k:'cfb',home:'AUB',away:'UGA'},'h'),_scSimName({k:'cfb',home:'ZZZ',away:'UGA'},'h'),
                   _scSimName({k:'nba',home:'BOS',away:'LAL'},'h')];
          _NFL_DATA=keep[0];_CFB_DATA=keep[1];return r;}""")
        self.assertEqual(names, ["Kansas City Chiefs", "Washington Commanders", "Auburn", None, "BOS"])   # WSH -> WAS; an unknown abbreviation -> no sim; NBA / NHL / soccer / European hockey pass the card's own label
        pg.close()


if __name__ == "__main__":
    unittest.main()
