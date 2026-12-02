#!/usr/bin/env python3
"""SIM + LINES on the SCORES tab's UPCOMING cards (owner requests 2026-12-01: "show the sims info for games that haven't started yet ..."; then "make it uniform so total and spread lines [are] on same spot,
and also indicate best adjusted lines ... regardless of if they are included on the locked locks for game").

Every upcoming card carries the same rows in the same order -- PROJ, SPREAD, TOTAL, ADJ SPR, ADJ TOT (soccer adds DRAW) -- so a line is always in the same place; "—" where a league has none.  The numbers are the
league card's own (_simEngine calls each ensemble exactly as the game card does; test_sim_card_parity.py checks every upcoming game against the real card builders) and the adjusted lines the league cards
register (window._altReg, the same registry TOP ADJUSTED LINES reads), whether or not anything was locked.
Same fixtures as test_scores_tab.py (ESPN stubbed, Date.now() pinned to 2026-10-14 12:00 MDT).  _simEngine / _simPosted / _simEnsureData / computeTopPicksToday are stubbed here so the numbers are known; this file
tests the rows, the layout and the wiring, the parity test the numbers.

    python3 scripts/test_scores_sim.py
"""
import json, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_scores_tab as T  # noqa: E402

STUB = """(()=>{
  window.__calls=[];window.__adjCalls=[];
  window._simEnsureData=async()=>null;
  window._simPosted=function(){return null;};
  window._simEngine=function(k,h,a,flags,posted,whenMs){                   // what the league card states: win %, projection, the posted total and spread with their chances
    window.__calls.push([k,h,a,flags,whenMs]);
    if(a==='MTL'||h==='MTL')return{ok:false,card:null};                   // a matchup the engine has no team model for
    var soc=k==='pl',pts=k==='nba'||k==='cfb',posted=k==='nba'||(k==='nhl'&&h!=='SEA');
    return{ok:true,card:{hP:soc?.52:.6,aP:soc?.25:.4,dP:soc?.23:0,hM:pts?110.2:2.6,aM:pts?104.7:1.9,tM:pts?214.9:4.5,
      line:k==='nba'?214.5:posted?5.5:null,overP:k==='nba'?.55:posted?.4:null,sp:k==='nba'?{fav:'h',pts:5.5,p:.6}:null,soccer:soc,goals:!pts}};
  };
  window.computeTopPicksToday=async function(day){                          // what the league card builders do: register each game's adjusted lines
    window.__adjCalls.push(day===undefined?null:day);
    window._altReg=window._altReg||{};
    window._altReg['NBA|2026-10-14|BOS|LAL|SPREAD']={sport:'NBA',hA:'BOS',awA:'LAL',date:'2026-10-14',alt:{mkt:'SPREAD',label:'LAL +11.5',prob:.68}};
    window._altReg['NBA|2026-10-14|BOS|LAL|OU']={sport:'NBA',hA:'BOS',awA:'LAL',date:'2026-10-14',alt:{mkt:'OU',label:'OVER 205.5',prob:.67}};
    window._altReg['NBA|2026-10-14|BOS|LAL|OU|opp']={sport:'NBA',hA:'BOS',awA:'LAL',date:'2026-10-14',alt:{mkt:'OU',label:'UNDER 230.5',prob:.61}};     // a weaker option: never shown
    window._altReg['SOC_PL|2026-10-15|Liverpool|Man City|OU']={sport:'SOC_PL',hA:'Liverpool',awA:'Man City',date:'2026-10-15',alt:{mkt:'OU',label:'OVER 1.5',prob:.74}};
    return[];
  };
})()"""

ROWS = ["PROJ", "SPREAD", "TOTAL", "ADJ SPR", "ADJ TOT"]


class SimCards(unittest.TestCase):
    setUpClass = T.Scores.__dict__["setUpClass"]
    tearDownClass = T.Scores.__dict__["tearDownClass"]
    page = T.Scores.page
    open_tab = T.Scores.open_tab
    settle = T.Scores.settle
    cards = T.Scores.cards

    def tab(self):
        pg = self.page()
        pg.evaluate(STUB)
        self.open_tab(pg)
        self.wait_done(pg)
        return pg

    def wait_done(self, pg):
        pg.wait_for_function("!_SC.simBusy&&!_SC.adjBusy&&![...document.querySelectorAll('#sc-root .sc-lv')].some(x=>x.textContent==='…')")

    def card(self, pg, text):
        return pg.locator(f"#sc-root .sc-card:has-text('{text}')")

    def rows(self, loc):
        return {r.split("\t")[0]: r.split("\t")[1] for r in loc.evaluate("c=>[...c.querySelectorAll('.sc-ln')].map(r=>r.children[0].textContent+'\\t'+r.children[1].innerText.replace(/\\s+/g,' ').trim())")}

    def test_win_percent_sits_on_each_team_row_and_the_likelier_winner_is_lit(self):
        pg = self.tab()
        nba = self.card(pg, "LAL")                                              # LAL at BOS, upcoming
        self.assertEqual(nba.locator(".sc-sw").all_inner_texts(), ["40%", "60%"])           # away on top, home below
        self.assertIn("fav", nba.locator(".sc-sw").nth(1).get_attribute("class"))
        self.assertNotIn("fav", nba.locator(".sc-sw").nth(0).get_attribute("class"))
        pg.close()

    def test_every_upcoming_card_has_the_same_rows_in_the_same_places(self):
        pg = self.tab()
        cards = pg.locator("#sc-root .sc-card.st-pre")
        self.assertEqual(cards.count(), 2)                                      # NHL TOR at MTL (no model), NBA LAL at BOS
        pos = []
        for i in range(cards.count()):
            c = cards.nth(i)
            self.assertEqual(list(self.rows(c).keys()), ROWS)
            pos.append(c.evaluate("c=>{const t=c.getBoundingClientRect().top;return [...c.querySelectorAll('.sc-ln')].map(r=>Math.round(r.getBoundingClientRect().top-t))}"))
        self.assertEqual(pos[0], pos[1])                                        # the rows start at the same offset from the card's top, card to card
        pg.close()

    def test_spread_and_total_show_the_posted_lines_with_the_simulations_chance(self):
        pg = self.tab()
        r = self.rows(self.card(pg, "LAL"))
        self.assertEqual(r["PROJ"], "105–110 · 215")
        self.assertEqual(r["SPREAD"], "BOS -5.5 · 60%")                         # the favourite and the chance it covers 5.5, as the card states it
        self.assertEqual(r["TOTAL"], "214.5 · O 55%")                           # posted O/U + the lean and its chance
        pg.close()

    def test_best_adjusted_lines_show_whether_or_not_they_are_locked(self):
        pg = self.page()
        pg.evaluate(STUB)
        pg.evaluate("saveP([{id:'x1',date:'2026-10-14',hA:'BOS',awA:'LAL',sport:'NBA',league:'NBA',betType:'ML',betOn:'BOS ML',outcome:'pending',lockedAt:1,winProb:.6,decOdds:1.7}])")   # a lock that is NOT the adjusted line
        self.open_tab(pg); self.wait_done(pg)
        c = self.card(pg, "LAL")
        r = self.rows(c)
        self.assertEqual(r["ADJ SPR"], "LAL +11.5 · 68%★")                     # the game's best adjusted line: starred ...
        self.assertEqual(r["ADJ TOT"], "O 205.5 · 67%")                         # ... the best adjusted total is the strongest total, never the weaker UNDER option
        self.assertEqual(c.locator(".sc-ln.best").count(), 1)
        self.assertIn("LOCKED BOS ML", c.inner_text())                          # the lock chip is still there, the adjusted lines do not depend on it
        pg.close()

    def test_a_league_with_no_line_shows_a_dash_in_the_same_row(self):
        pg = self.tab()
        r = self.rows(self.card(pg, "MTL"))
        self.assertEqual(r, {"PROJ": "NO TEAM MODEL", "SPREAD": "—", "TOTAL": "—", "ADJ SPR": "—", "ADJ TOT": "—"})
        c = self.card(pg, "MTL")
        self.assertEqual(c.locator(".sc-sw").count(), 0)                        # no made-up win %, the start-time dash stays
        self.assertEqual(c.locator(".sc-sc").all_inner_texts(), ["–", "–"])
        pg.close()

    def test_live_and_final_cards_never_carry_the_rows(self):
        pg = self.tab()
        for x in pg.evaluate("[...document.querySelectorAll('#sc-root .sc-card.st-in,#sc-root .sc-card.st-post')].map(c=>({n:c.querySelectorAll('.sc-lines,.sc-sw').length,t:c.innerText}))"):
            self.assertEqual(x["n"], 0, x["t"])
        self.assertEqual([c for c in pg.evaluate("__calls") if c[1] == "BOS" and c[2] == "NYR"], [])      # the live game was never simulated
        pg.close()

    def test_the_engine_gets_the_cards_teams_start_time_and_the_cards_own_switches_once_each(self):
        pg = self.tab()
        calls = pg.evaluate("__calls")
        self.assertEqual(sorted((c[0], c[1], c[2]) for c in calls), [("nba", "BOS", "LAL"), ("nhl", "MTL", "TOR")])
        self.assertTrue(all(isinstance(c[4], (int, float)) and c[4] > 0 for c in calls))                  # the card's own start time picks the right fixture of a rematch
        self.assertEqual(calls[0][3], {"injury": True, "home": True, "neutral": False, "playoff": False, "form": True, "weather": True})   # weather on like the card (the forecast is used when it is loaded)
        pg.evaluate("_scPaint(true);_scPaint(true)")                                              # repaints reuse the cached results
        pg.wait_for_timeout(400)
        self.assertEqual(len(pg.evaluate("__calls")), len(calls))
        self.assertEqual(pg.evaluate("__adjCalls"), [None])                                      # today: the shared Top Picks model run, once
        pg.close()

    def test_another_day_runs_the_card_builders_for_that_day_and_soccer_gets_a_draw_row(self):
        pg = self.tab()
        pg.click("#sc-root [aria-label='Next day']")
        pg.wait_for_function("document.querySelector('#sc-date').value==='2026-10-15'&&document.querySelectorAll('#sc-root .sc-card').length>0")
        self.wait_done(pg)
        self.assertEqual(pg.evaluate("__adjCalls"), [None, "2026-10-15"])
        c = self.card(pg, "Liverpool")
        self.assertEqual(c.locator(".sc-sw").all_inner_texts(), ["25%", "52%"])
        r = self.rows(c)
        self.assertEqual(list(r.keys()), ROWS + ["DRAW"])
        self.assertEqual(r["DRAW"], "23%"); self.assertEqual(r["SPREAD"], "—"); self.assertEqual(r["ADJ TOT"], "O 1.5 · 74%★")      # soccer's adjusted total, starred as the only option
        self.assertIn(["pl", "Liverpool", "Man City"], [[x[0], x[1], x[2]] for x in pg.evaluate("__calls")])
        sea = self.rows(self.card(pg, "SEA"))                                                        # hockey: goals keep one decimal; only the model's own total: no posted total -> a dash
        self.assertEqual(sea["PROJ"], "1.9–2.6 · 4.5"); self.assertEqual(sea["TOTAL"], "—")
        pg.close()

    def test_a_real_run_for_another_day_leaves_the_lock_legs_alone(self):
        pg = self.page()
        out = pg.evaluate("""async()=>{const legs=[{keep:1}];window._autoLockLegs=legs;const r=await computeTopPicksToday('2027-01-05');return[r.length,window._autoLockLegs===legs,legs.length];}""")
        self.assertEqual(out, [0, True, 1])                                                          # nothing is scheduled that day, and the lock pass's own legs were never replaced
        legs = pg.evaluate("async()=>{const r=await computeTopPicksToday();return Array.isArray(r);}")
        self.assertTrue(legs)                                                                        # called with no day it still returns the lock legs array
        pg.close()

    def test_on_an_iphone_the_rows_stay_in_place_and_a_long_name_never_hides_the_chance(self):
        pg = self.page(width=402)                                                                       # iPhone 17 Pro width: two columns
        pg.evaluate(STUB)
        self.open_tab(pg); self.wait_done(pg)
        pg.evaluate("window._altReg['NBA|2026-10-14|BOS|LAL|SPREAD'].alt.label='Washington Commanders +11.5';_scPaint()")
        self.wait_done(pg)
        self.assertEqual(pg.evaluate("document.querySelectorAll('#sc-root .sc-grid').length"), 1)
        self.assertEqual(pg.evaluate("getComputedStyle(document.querySelector('#sc-root .sc-grid')).gridTemplateColumns.split(' ').length"), 2)
        r = pg.evaluate("""()=>{const c=[...document.querySelectorAll('#sc-root .sc-card.st-pre')].find(x=>x.innerText.includes('LAL'));
          const row=[...c.querySelectorAll('.sc-ln')].find(x=>x.innerText.includes('ADJ SPR')),lv=row.querySelector('.sc-lv'),vt=lv.querySelector('.vt'),vp=lv.querySelector('.vp');
          return{name:vt.scrollWidth>vt.clientWidth,tailInside:vp.getBoundingClientRect().right<=lv.getBoundingClientRect().right+1,tail:vp.innerText.trim(),
                 pageX:document.documentElement.scrollWidth>document.documentElement.clientWidth+1,tz:[...c.querySelectorAll('.sc-tz')].every(e=>getComputedStyle(e).display==='none')};}""")
        self.assertTrue(r["name"]); self.assertTrue(r["tailInside"]); self.assertEqual(r["tail"], "· 68%★")   # the long name gives way, the chance never does
        self.assertFalse(r["pageX"]); self.assertTrue(r["tz"])                                         # no sideways scroll; the time-zone name is dropped so a header never wraps
        tops = pg.evaluate("[...document.querySelectorAll('#sc-root .sc-card.st-pre')].map(c=>[...c.querySelectorAll('.sc-ln')].map(r=>Math.round(r.getBoundingClientRect().top-c.getBoundingClientRect().top)).join(','))")
        self.assertEqual(len(set(tops)), 1, tops)                                                       # every card's rows start at the same offsets
        pg.close()

    def test_a_filtered_out_league_is_not_simulated(self):
        pg = self.page(); pg.evaluate(STUB)
        self.open_tab(pg); self.wait_done(pg)
        pg.evaluate("window.__calls=[];_SC.sim={}")                                                   # forget what the first paint simulated
        pg.click("#sc-root [data-sc=lg][data-v=NBA]")
        pg.wait_for_function("__calls.length>=1"); self.wait_done(pg)
        self.assertEqual([c[0] for c in pg.evaluate("__calls")], ["nba"])
        pg.close()

    def test_football_cards_resolve_espns_abbreviation_to_the_club_name_the_simulator_expects(self):
        pg = self.page()
        names = pg.evaluate("""()=>{
          const keep=[typeof _NFL_DATA!=='undefined'?_NFL_DATA:null,typeof _CFB_DATA!=='undefined'?_CFB_DATA:null];
          _NFL_DATA={teams:{WAS:{name:'Washington Commanders'},KC:{name:'Kansas City Chiefs'}}};
          _CFB_DATA={conferences:{SEC:[{abbr:'UGA',name:'Georgia'},{abbr:'AUB',name:'Auburn'}]}};
          const r=[_scSimName({k:'nfl',home:'KC',away:'WSH'},'h'),_scSimName({k:'nfl',home:'KC',away:'WSH'},'a'),_scSimName({k:'cfb',home:'AUB',away:'UGA'},'h'),_scSimName({k:'cfb',home:'ZZZ',away:'UGA'},'h'),
                   _scSimName({k:'nba',home:'BOS',away:'LAL'},'h')];
          _NFL_DATA=keep[0];_CFB_DATA=keep[1];return r;}""")
        self.assertEqual(names, ["Kansas City Chiefs", "Washington Commanders", "Auburn", None, "BOS"])   # WSH -> WAS; an unknown abbreviation -> no sim; NBA / NHL / soccer / European hockey pass the card's own label
        pg.close()

    def test_the_posted_spread_reads_each_leagues_own_fields(self):
        pg = self.page()
        r = pg.evaluate("""()=>[
          _scSpreadOf({home:'CLE',away:'IND',spread:-1.5,spreadFav:'CLE'},'nba'),
          _scSpreadOf({home:'LAR',away:'KC',spread:2.5,spreadDetails:'KC -2.5'},'nfl'),
          _scSpreadOf({home:'LIB',away:'JXST',spread:-12.5,spreadDetails:'LIB -12.5'},'cfb'),
          _scSpreadOf({home:'COL',away:'BOS',spread:-1.5,homeML:130,awayML:-150},'nhl'),
          _scSpreadOf({home:'DET',away:'CGY',spread:-1.5,homeML:-148,awayML:124},'nhl'),
          _scSpreadOf({home:'A',away:'B',spread:null},'nba'),_scSpreadOf({home:'A',away:'B',spread:0},'nba')]""")
        self.assertEqual(r, [{"fav": "h", "pts": 1.5}, {"fav": "a", "pts": 2.5}, {"fav": "h", "pts": 12.5}, {"fav": "a", "pts": 1.5}, {"fav": "h", "pts": 1.5}, None, None])
        pg.close()

    # ---- FULL VIEW (owner 2026-12-02): click an upcoming card -> everything on it, full screen ----
    def fv_rows(self, pg):
        return {r.split("\t")[0]: r.split("\t")[1] for r in pg.evaluate("[...document.querySelectorAll('#sc-ov .so-row')].map(r=>r.querySelector('.so-l').textContent+'\\t'+r.querySelector('.so-v').innerText.replace(/\\s+/g,' ').trim())")}

    def test_clicking_an_upcoming_card_opens_every_line_full_screen(self):
        pg = self.tab()
        self.card(pg, "LAL").click()
        pg.wait_for_selector("#sc-ov .so-row")
        self.assertEqual(pg.evaluate("getComputedStyle(document.getElementById('sc-ov')).display"), "flex")
        self.assertEqual(pg.evaluate("(()=>{const r=document.getElementById('sc-ov').getBoundingClientRect();return[r.width,r.height]===[innerWidth,innerHeight]||(Math.round(r.width)===innerWidth&&Math.round(r.height)===innerHeight)})()"), True)
        r = self.fv_rows(pg)
        self.assertEqual(list(r.keys()), ["PROJECTION", "SPREAD", "TOTAL", "ADJ SPREAD", "ADJ TOTAL"])      # no DRAW row outside soccer
        self.assertEqual(r["PROJECTION"], "LAL 105 – BOS 110 215 total")
        self.assertEqual(r["SPREAD"], "BOS -5.5 covers 60%")
        self.assertEqual(r["TOTAL"], "214.5 OVER 55%")
        self.assertEqual(r["ADJ SPREAD"], "LAL +11.5 68% ★")                                              # the game's best adjusted line is lit and starred, like on the card
        self.assertEqual(r["ADJ TOTAL"], "OVER 205.5 67%")
        self.assertEqual(pg.locator("#sc-ov .so-row.best").count(), 1)
        self.assertEqual(pg.locator("#sc-ov .so-wp").all_inner_texts(), ["40%", "60%"])
        self.assertIn("LAL", pg.inner_text("#sc-ov .so-ttl")); self.assertIn("BOS", pg.inner_text("#sc-ov .so-ttl"))
        pg.close()

    def test_soccer_full_view_adds_the_draw_and_the_three_way_bar(self):
        pg = self.tab()
        pg.click("#sc-root [aria-label='Next day']")
        pg.wait_for_function("document.querySelector('#sc-date').value==='2026-10-15'&&document.querySelectorAll('#sc-root .sc-card').length>0")
        self.wait_done(pg)
        self.card(pg, "Liverpool").click()
        pg.wait_for_selector("#sc-ov .so-row")
        r = self.fv_rows(pg)
        self.assertEqual(list(r.keys()), ["PROJECTION", "DRAW", "SPREAD", "TOTAL", "ADJ SPREAD", "ADJ TOTAL"])
        self.assertEqual(r["DRAW"], "23%"); self.assertEqual(r["SPREAD"], "not offered"); self.assertEqual(r["ADJ TOTAL"], "OVER 1.5 74% ★")
        self.assertEqual(pg.locator("#sc-ov .so-wp").all_inner_texts(), ["25%", "23%", "52%"])            # away, draw, home
        self.assertEqual(pg.locator("#sc-ov .so-bar3 i").count(), 3)
        pg.close()

    def test_a_matchup_with_no_model_says_so_and_closing_works_three_ways(self):
        pg = self.tab()
        self.card(pg, "MTL").click()
        pg.wait_for_selector("#sc-ov .so-row")
        self.assertIn("NO TEAM MODEL", self.fv_rows(pg)["PROJECTION"])
        pg.click("#sc-ov .so-x")                                                                       # the button
        self.assertEqual(pg.evaluate("getComputedStyle(document.getElementById('sc-ov')).display"), "none")
        self.assertFalse(pg.evaluate("document.body.classList.contains('sc-ov-open')"))
        self.card(pg, "LAL").click(); pg.wait_for_selector("#sc-ov .so-row")
        pg.keyboard.press("Escape")                                                                    # the Escape key
        self.assertEqual(pg.evaluate("getComputedStyle(document.getElementById('sc-ov')).display"), "none")
        self.card(pg, "LAL").focus(); pg.keyboard.press("Enter")                                       # the keyboard opens it too
        pg.wait_for_selector("#sc-ov .so-row")
        self.assertEqual(pg.evaluate("getComputedStyle(document.getElementById('sc-ov')).display"), "flex")
        pg.close()

    def test_live_and_final_cards_do_not_open_the_full_view_and_no_dead_button(self):
        pg = self.tab()
        for x in pg.evaluate("[...document.querySelectorAll('#sc-root .sc-card.st-in,#sc-root .sc-card.st-post')].map(c=>({sk:c.hasAttribute('data-sk'),sv:!!c.querySelector('.sc-fv[data-sv]'),t:c.innerText}))"):
            self.assertFalse(x["sk"], x["t"]); self.assertFalse(x["sv"], x["t"])
        self.assertTrue(all(pg.evaluate("[...document.querySelectorAll('#sc-root .sc-card.st-pre[data-sk]')].map(c=>!!c.querySelector('.sc-fv[data-sv]'))")))
        pg.close()

    def test_the_full_view_fills_in_when_the_numbers_arrive_and_fits_an_iphone(self):
        pg = self.page(width=402)
        pg.evaluate(STUB)
        self.open_tab(pg); self.wait_done(pg)
        self.card(pg, "LAL").click()
        pg.wait_for_selector("#sc-ov .so-row")
        pg.evaluate("window._altReg['NBA|2026-10-14|BOS|LAL|SPREAD'].alt.label='Washington Commanders +11.5';_scPaint();_scDetailPaint()")
        self.assertIn("Washington Commanders +11.5", self.fv_rows(pg)["ADJ SPREAD"])                     # a long label wraps instead of hiding the chance
        self.assertIn("68%", self.fv_rows(pg)["ADJ SPREAD"])
        r = pg.evaluate("(()=>{const o=document.getElementById('sc-ov');return{x:o.scrollWidth>o.clientWidth+1,page:document.documentElement.scrollWidth>document.documentElement.clientWidth+1,bar:o.querySelector('.so-bar').getBoundingClientRect().height}})()")
        self.assertFalse(r["x"]); self.assertFalse(r["page"])
        pg.close()


if __name__ == "__main__":
    unittest.main()
