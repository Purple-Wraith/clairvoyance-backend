#!/usr/bin/env python3
"""NBA engine audit fixes (2026-12-01) -- docs/app.html nbaMC / nbaEns / computeInjuryImpact('nba') / _nbaSchedLine / _nbaGameCard and scripts/clairvoyance_update.py calculate_best_bets.

  A1 the ensemble weights are normalised (scale-invariant), A4 injuries (Day-To-Day .30, tiers from current scoring, games already missed are not counted twice, injuries move the
  margin and the total), A5 the schedule-file market line is the UPCOMING game's, A6 the reasoning text prints real team values and favourite-signed numbers, A7 the Home-page hero
  picks are no-vig and do not add team strength twice, A8 symmetric spread pricing / aliases / unknown teams, B3 one set of constants, and the model-tab text.

    python3 scripts/test_nba_audit_fixes.py
"""
import functools, http.server, json, math, re, socketserver, sys, tempfile, threading, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


def event(h, a, details=None, ou=None, hml=None, aml=None, date="2026-12-05T01:30Z"):
    odds = {}
    if details: odds["details"] = details
    if ou: odds["overUnder"] = ou
    if hml is not None: odds["homeTeamOdds"] = {"moneyLine": hml}
    if aml is not None: odds["awayTeamOdds"] = {"moneyLine": aml}
    return {"id": "t1", "date": date, "season": {"type": 2},
            "competitions": [{"competitors": [{"homeAway": "home", "team": {"abbreviation": h, "displayName": h}, "score": "0"},
                                              {"homeAway": "away", "team": {"abbreviation": a, "displayName": a}, "score": "0"}],
                              "status": {"type": {"state": "pre"}}, "odds": [odds] if odds else []}]}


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
        cls.pg.wait_for_function("typeof nbaEns==='function'&&typeof _nbaGameCard==='function'&&window.__CV_DATA&&window.__CV_DATA.nba&&window.__CV_DATA.nba.teamAdv&&Object.keys(window.__CV_DATA.nba.teamAdv).length>=30")
        cls.pg.wait_for_function("window._NBA_SCHED&&window._NBA_SCHED.games", timeout=60000)
        cls.pg.wait_for_timeout(1500)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close(); cls.pw.stop(); cls.srv.shutdown()

    def ev(self, js, arg=None):
        return self.pg.evaluate(js, arg) if arg is not None else self.pg.evaluate(js)


class Constants(Page):
    def test_one_set_of_constants(self):
        r = self.ev("()=>({m:NBA_SIGMA_MARGIN,t:NBA_SIGMA_TOTAL,h:NBA_HCA,k:NBA_TOTAL_SHRINK,cap:NBA_MKT_CAP,sim:_simCfg('nba'),simRaw:SIM_CFG.nba})")
        self.assertEqual((r["m"], r["t"], r["h"], r["k"]), (13.0, 19.3, 2.9, 0.7))
        self.assertEqual((r["sim"]["sdM"], r["sim"]["sdT"], r["sim"]["hfa"]), (r["m"], r["t"], r["h"]))
        self.assertEqual((r["simRaw"]["sdM"], r["simRaw"]["sdT"], r["simRaw"]["hfa"]), (r["m"], r["t"], r["h"]))

    def test_python_hero_pick_constants_match_the_page(self):
        import clairvoyance_update as cu
        r = self.ev("()=>({m:NBA_SIGMA_MARGIN,h:NBA_HCA,cap:NBA_MKT_CAP})")
        self.assertEqual((cu.NBA_SIGMA_MARGIN, cu.NBA_HCA, cu.NBA_MKT_CAP), (r["m"], r["h"], r["cap"]))

    def test_total_is_pulled_toward_the_league_average_by_the_shrink(self):
        r = self.ev("""()=>{const A=window.__CV_DATA.nba.teamAdv,T=Object.keys(A),sh=Math.max(-6,Math.min(6,Number(window.__CV_DATA.nba.teamRatings.totalShift&&window.__CV_DATA.nba.teamRatings.totalShift.shift)||0));
          const vals=T.map(t=>A[t]),lgD=vals.reduce((x,t)=>x+t.drtg,0)/vals.length,lgO=vals.reduce((x,t)=>x+t.ortg,0)/vals.length,lgP=vals.reduce((x,t)=>x+t.pace,0)/vals.length;
          const C=2*lgO*lgP/100+sh,out=[];
          for(const [h,a] of [['HOU','TOR'],['BOS','NY'],['OKC','UTAH'],['MIA','CLE']]){if(!A[h]||!A[a])continue;
            const poss=(A[h].pace+A[a].pace)/2/100,raw=(A[h].ortg*A[a].drtg+A[a].ortg*A[h].drtg)/lgD*poss+sh;
            const m=nbaMC(h,a,1,225.5,{noInj:true});out.push({raw,want:C+NBA_TOTAL_SHRINK*(raw-C),got:m.avgT});}
          return out}""")
        self.assertGreaterEqual(len(r), 3)
        for x in r:
            self.assertAlmostEqual(x["got"], x["want"], delta=0.12, msg=x)


class Ensemble(Page):
    def test_weights_are_normalised_scale_invariant_and_a_weighted_average(self):
        r = self.ev("""()=>{const keep=NBA_ENS,inj=window.computeInjuryImpact,cal=window._calAdjProb;window.computeInjuryImpact=()=>({penalty:0,flag:false,players:[]});window._calAdjProb=p=>p;
          const out={};try{
            NBA_ENS={mc:.5,bay:.2,elo:.3};out.a=nbaEns('BOS','NY',null).p;
            NBA_ENS={mc:1,bay:.4,elo:.6};out.b=nbaEns('BOS','NY',null).p;
            NBA_ENS={mc:.6,bay:.3,elo:.3};const e=nbaEns('BOS','NY',null);out.c=e.p;
            const cm=.9*.6,cb=1.5*.3,ce=(.25/.3)*.3;out.want=(e.mc*cm+e.bay*cb+e.elo*ce)/(cm+cb+ce);
          }finally{NBA_ENS=keep;window.computeInjuryImpact=inj;window._calAdjProb=cal;}return out}""")
        self.assertAlmostEqual(r["a"], r["b"], places=9)
        self.assertAlmostEqual(r["c"], r["want"], places=9)

    def test_market_blend_uses_the_no_vig_price(self):
        r = self.ev("""()=>{const inj=window.computeInjuryImpact,cal=window._calAdjProb;window.computeInjuryImpact=()=>({penalty:0,flag:false,players:[]});window._calAdjProb=p=>p;const out=[];
          try{for(const [h,a] of [['BOS','NY'],['HOU','TOR'],['MIA','CHI'],['DEN','POR']]){const e0=nbaEns(h,a,null).p;const e1=nbaEns(h,a,{hL:-110,aL:-110});
            out.push({e0,p:e1.p,mkt:e1.mkt,want:Math.min(.5+NBA_MKT_CAP,Math.max(.5-NBA_MKT_CAP,e0*.75+.25*.5))});}
          }finally{window.computeInjuryImpact=inj;window._calAdjProb=cal;}return out}""")
        for x in r:
            self.assertAlmostEqual(x["mkt"], 0.5, places=9)
            self.assertAlmostEqual(x["p"], x["want"], places=9, msg=x)      # vig-included implied (52.4%) would give e0*.75+.131

    def test_alias_and_unknown_team(self):
        r = self.ev("""()=>{const a=nbaEns('NYK','CHI',null),b=nbaEns('NY','CHI',null),u=nbaEns('XYZ','CHI',null),u2=nbaEns('CHI','XYZ',null),m=nbaMC('XYZ','CHI',1,220.5);
          const s1=_simRun('nba','XYZ','CHI',500,{injury:true,home:true,form:true}),s2=_simRun('nba','NYK','CHI',500,{injury:true,home:true,form:true});
          return {a:a.p,b:b.p,aT:a.mcD&&a.mcD.avgT,bT:b.mcD&&b.mcD.avgT,u:{p:u.p,mcD:u.mcD},u2:{p:u2.p,mcD:u2.mcD},m,sim:{has:s1.hasModel,badge:s1.badge},sim2:{has:s2.hasModel,badge:s2.badge}}}""")
        self.assertEqual(r["a"], r["b"])
        self.assertEqual(r["aT"], r["bT"])
        self.assertEqual((r["u"]["p"], r["u"]["mcD"]), (0.5, None))
        self.assertEqual((r["u2"]["p"], r["u2"]["mcD"]), (0.5, None))          # one real team + one unknown is NOT 'league average vs the real team' any more
        self.assertIsNone(r["m"])
        self.assertFalse(r["sim"]["has"]); self.assertIn("NO TEAM MODEL", r["sim"]["badge"])
        self.assertTrue(r["sim2"]["has"]); self.assertEqual(r["sim2"]["badge"], "")


class Injuries(Page):
    SETUP = """(cfg)=>{const D=window.__CV_DATA;window.__sv={inj:D.injuries.nba,pl:D.nba.players,ro:window._injRoster,gp:D.nba.teamAdv.BOS.gp};
      D.nba.teamAdv.BOS.gp=20;
      const fill=[];for(let i=0;i<150;i++)fill.push({name:'Filler '+i,team:'ZZZ',gp:20,ppg:11});
      D.nba.players=cfg.noList?[]:fill.concat(cfg.players||[]);
      window._injRoster={};for(const r of cfg.roster)window._injRoster[r.name.toLowerCase()]={team:'BOS',sport:'nba',rating:r.rating,pos:'F'};
      D.injuries.nba=cfg.inj.map(i=>({team:'BOS',name:i[0],pos:'F',status:i[1]}));
      const r=computeInjuryImpact('BOS','nba');return r}"""
    RESTORE = """()=>{const D=window.__CV_DATA,s=window.__sv;D.injuries.nba=s.inj;D.nba.players=s.pl;window._injRoster=s.ro;D.nba.teamAdv.BOS.gp=s.gp;}"""

    def run_case(self, cfg):
        try:
            return self.ev(self.SETUP, cfg)
        finally:
            self.ev(self.RESTORE)

    def test_out_star_with_every_game_played_is_full_weight(self):
        r = self.run_case({"roster": [{"name": "Star A", "rating": "PREMIUM"}], "players": [{"name": "Star A", "team": "BOS", "gp": 20, "ppg": 28}], "inj": [["Star A", "Out"]]})
        self.assertAlmostEqual(r["penalty"], 0.07, places=9)

    def test_day_to_day_counts_thirty_percent_not_a_full_absence(self):
        r = self.run_case({"roster": [{"name": "Star A", "rating": "OPTIMAL"}], "players": [{"name": "Star A", "team": "BOS", "gp": 20, "ppg": 20}], "inj": [["Star A", "Day-To-Day"]]})
        self.assertAlmostEqual(r["penalty"], 0.045 * 0.30, places=9)
        r = self.run_case({"roster": [{"name": "Star A", "rating": "OPTIMAL"}], "players": [{"name": "Star A", "team": "BOS", "gp": 20, "ppg": 20}], "inj": [["Star A", "Questionable"]]})
        self.assertAlmostEqual(r["penalty"], 0.045 * 0.30, places=9)

    def test_unrated_player_is_tiered_from_current_scoring_even_with_under_15_games(self):
        r = self.run_case({"roster": [{"name": "Star B", "rating": None}], "players": [{"name": "Star B", "team": "BOS", "gp": 14, "ppg": 21}], "inj": [["Star B", "Out"]]})
        self.assertAlmostEqual(r["penalty"], 0.045 * 14 / 20, places=9)               # OPTIMAL by 21 ppg, share 14/20
        self.assertEqual(r["players"][0]["tier"], "OPTIMAL")

    def test_games_already_missed_are_not_counted_twice(self):
        listed = self.run_case({"roster": [{"name": "Star A", "rating": "PREMIUM"}], "players": [{"name": "Star A", "team": "BOS", "gp": 5, "ppg": 28}], "inj": [["Star A", "Out"]]})
        self.assertAlmostEqual(listed["penalty"], 0.07 * 5 / 20, places=9)             # played 5 of 20: ratings already contain 15 games without him
        absent = self.run_case({"roster": [{"name": "Star A", "rating": "PREMIUM"}], "inj": [["Star A", "Out"]]})
        self.assertAlmostEqual(absent["penalty"], 0.07 * 0.35, places=9)               # not in the top-150 feed (needs ~70% of the team's games)

    def test_no_player_feed_keeps_the_old_full_share_with_the_median_weight_for_unrated(self):
        r = self.run_case({"noList": True, "roster": [{"name": "Nobody", "rating": None}, {"name": "Star A", "rating": "PREMIUM"}], "inj": [["Nobody", "Out"], ["Star A", "Out"]]})
        self.assertAlmostEqual(r["penalty"], 0.025 + 0.07, places=9)                    # unrated = GOOD (the median rated weight), not the old 1.2%

    def test_status_text(self):
        want = {"Out": 1.0, "Out For Season": 1.0, "Day-To-Day": 0.3, "day to day": 0.3, "Questionable": 0.3, "Doubtful": 0.75, "Probable": 0, "Suspension": 1.0, "Active": 0}
        for status, sev in want.items():
            r = self.run_case({"roster": [{"name": "Star A", "rating": "PREMIUM"}], "players": [{"name": "Star A", "team": "BOS", "gp": 20, "ppg": 28}], "inj": [["Star A", status]]})
            self.assertAlmostEqual(r["penalty"], 0.07 * sev, places=9, msg=status)

    def test_total_penalty_cap(self):
        r = self.run_case({"roster": [{"name": f"S{i}", "rating": "PREMIUM"} for i in range(4)], "players": [{"name": f"S{i}", "team": "BOS", "gp": 20, "ppg": 28} for i in range(4)], "inj": [[f"S{i}", "Out"] for i in range(4)]})
        self.assertAlmostEqual(r["penalty"], 0.12, places=9)

    def test_injuries_move_margin_and_total_in_the_mc_and_leave_the_ml_blend_alone(self):
        r = self.ev("""()=>{const D=window.__CV_DATA,inj=window.computeInjuryImpact;const out={};
          try{window.computeInjuryImpact=(t)=>t==='HOU'?{penalty:.07,flag:true,players:[]}:{penalty:0,flag:false,players:[]};
            out.h=nbaMC('HOU','TOR',1,225.5);out.h0=nbaMC('HOU','TOR',1,225.5,{noInj:true});
            window.computeInjuryImpact=(t)=>t==='TOR'?{penalty:.07,flag:true,players:[]}:{penalty:0,flag:false,players:[]};
            out.a=nbaMC('HOU','TOR',1,225.5);
            out.sig=NBA_SIGMA_MARGIN;
          }finally{window.computeInjuryImpact=inj;}return out}""")
        L = 0.07 * r["sig"] / 0.39894
        self.assertAlmostEqual(r["h"]["spread"], r["h0"]["spread"] - L, delta=0.11)       # home star out: home margin down by the full amount
        self.assertAlmostEqual(r["a"]["spread"], r["h0"]["spread"] + L, delta=0.11)       # away star out: up
        self.assertAlmostEqual(r["h"]["avgT"], r["h0"]["avgT"] - 0.3 * L, delta=0.16)      # total moves by (2 x .65 - 1) of it
        self.assertAlmostEqual(r["a"]["avgT"], r["h0"]["avgT"] - 0.3 * L, delta=0.16)
        self.assertAlmostEqual(r["h"]["hwP0"], r["h0"]["hwP0"], places=12)                 # the ensemble blends the pre-injury MC probability (and, since 2026-12-03, the UNSHRUNK margin's: only the spread is shrunk)
        self.assertLess(r["h"]["hwP"], r["h0"]["hwP"])

    def test_ensemble_penalty_still_applied_once(self):
        r = self.ev("""()=>{const inj=window.computeInjuryImpact,cal=window._calAdjProb;window._calAdjProb=p=>p;const out={};
          try{window.computeInjuryImpact=()=>({penalty:0,flag:false,players:[]});out.p0=nbaEns('HOU','TOR',null).p;
            window.computeInjuryImpact=(t)=>t==='HOU'?{penalty:.05,flag:true,players:[]}:{penalty:0,flag:false,players:[]};out.p1=nbaEns('HOU','TOR',null).p;
          }finally{window.computeInjuryImpact=inj;window._calAdjProb=cal;}return out}""")
        self.assertAlmostEqual(r["p0"] - r["p1"], 0.05, places=9)


class SchedLine(Page):
    def test_upcoming_meeting_is_used_not_the_finished_one(self):
        r = self.ev("""()=>{const keep=window._NBA_SCHED;window._NBA_SCHED={games:[
            {home:'CLE',away:'IND',state:'post',date:'2026-11-10T00:00Z',homeML:null,awayML:null,ou:null,spread:null},
            {home:'CLE',away:'IND',state:'pre',date:'2026-12-02T00:00Z',homeML:-122,awayML:103,ou:234.5,spread:-1.5},
            {home:'CLE',away:'IND',state:'pre',date:'2027-02-02T00:00Z',homeML:-300,awayML:240,ou:230.5,spread:-7.5}]};
          try{return {byDate:_nbaSchedLine('CLE','IND','2026-12-02T00:00Z'),later:_nbaSchedLine('CLE','IND','2027-02-02T00:00Z'),noDate:_nbaSchedLine('CLE','IND'),finished:_nbaSchedLine('CLE','IND','2026-11-10T00:00Z'),other:_nbaSchedLine('CLE','IND','2026-12-20T00:00Z'),none:_nbaSchedLine('BOS','NY')};}
          finally{window._NBA_SCHED=keep;}}""")
        self.assertEqual(r["byDate"]["homeML"], -122)
        self.assertEqual(r["later"]["homeML"], -300)
        self.assertEqual(r["noDate"]["homeML"], -122)                      # earliest not-yet-played meeting
        self.assertIsNone(r["finished"])
        self.assertIsNone(r["other"])                                      # a date matching no meeting never borrows another meeting's line
        self.assertIsNone(r["none"])

    def test_card_picks_up_the_schedule_line_for_the_right_game(self):
        r = self.ev("""()=>{const keep=window._NBA_SCHED;window._NBA_SCHED={games:[
            {home:'BOS',away:'NY',state:'post',date:'2026-11-10T00:00Z',homeML:null,awayML:null,ou:null,spread:null},
            {home:'BOS',away:'NY',state:'pre',date:'2026-12-05T01:30Z',homeML:-210,awayML:175,ou:221.5,spread:-5.5}]};
          try{const html=_nbaGameCard(%s);return {html}}finally{window._NBA_SCHED=keep;}}""" % json.dumps(event("BOS", "NY")))
        self.assertIn("221.5", r["html"])
        self.assertIn("-210", r["html"])


class Card(Page):
    def cap(self, ev):
        return self.pg.evaluate("""(e)=>{let cap=null;const o=window._autoLockCapture;window._autoLockCapture=function(s,h,a,nm){cap=nm;};
          try{const html=_nbaGameCard(e);const d=document.createElement('div');d.innerHTML=html;
            const ex=d.querySelector('[style*="line-height:1.7"]');return {text:(ex?ex.innerText:'').replace(/\\s+/g,' '),mkts:cap?cap.mkts.map(m=>({label:m.label,side:m.side,prob:m.prob,ev:m.evVal})):[]};}
          finally{window._autoLockCapture=o;}}""", ev)

    def test_spread_sides_are_priced_symmetrically_and_sum_to_one(self):
        r = self.cap(event("BOS", "NY", "BOS -4.5", 224.5, -190, 160))
        f = [m for m in r["mkts"] if m["side"] == "sprdFav"][0]
        d = [m for m in r["mkts"] if m["side"] == "sprdDog"][0]
        self.assertAlmostEqual(f["prob"] + d["prob"], 1.0, places=9)
        dec = 1 + 100 / 110
        self.assertAlmostEqual(f["ev"], f["prob"] * dec - 1, places=3)
        self.assertAlmostEqual(d["ev"], d["prob"] * dec - 1, places=3)            # the dog used to be priced at 2.05 (+105) and the favourite at 1.87 (-115)

    def test_spread_probability_has_no_stray_offset(self):
        html = (ROOT / "docs" / "app.html").read_text()
        self.assertNotIn("/_nbaSigma+0.015", html)
        self.assertNotIn("ev(sprdP,1.87)", html)
        self.assertNotIn("ev(_nbaDogSprdP,2.05)", html)
        self.assertNotIn("Math.max(0.28,1-sprdP)", html)

    def test_reasoning_text_prints_real_values_and_favourite_signed_numbers(self):
        teams = ["BOS", "NY", "HOU", "TOR", "OKC", "UTAH", "MIA", "CHI"]
        adv = self.ev("()=>window.__CV_DATA.nba.teamAdv")
        ff = self.ev("()=>window.__CV_DATA.nba.fourFactors")
        seen_ctx = seen_dog = 0
        for i in range(0, len(teams), 2):
            for h, a in ((teams[i], teams[i + 1]), (teams[i + 1], teams[i])):
                for odds in ((f"{h} -3.5", -170, 145), (f"{a} -6.5", 190, -230), (f"{h} -9.5", -450, 340)):
                    r = self.cap(event(h, a, odds[0], 224.5, odds[1], odds[2]))
                    t = r["text"]
                    self.assertNotIn("Net: 0.0 vs 0.0", t, t)
                    self.assertNotRegex(t, r"by -\d", t)                                   # 'fav falls short by -0.8'
                    m = re.search(r"Pace avg (\d+\.\d)", t)
                    if m: self.assertTrue(90 < float(m.group(1)) < 108, t)                # was 148.2
                    m = re.search(r"ORtg: (\d+\.\d) vs (\d+\.\d) \| DRtg: (\d+\.\d) vs (\d+\.\d) \| Net: (-?\d+\.\d) vs (-?\d+\.\d) \| eFG%: (\d+\.\d) vs (\d+\.\d) \| TS%: (\d+\.\d) vs (\d+\.\d) \| TOV%: (\d+\.\d) vs (\d+\.\d) \| Opp eFG%: (\d+\.\d) vs (\d+\.\d)", t)
                    if m:
                        seen_ctx += 1
                        g = [float(x) for x in m.groups()]
                        # which side is the favourite depends on the capped probability, so only check the pair as a set
                        pair = {(round(adv[h]["ortg"], 1), round(adv[a]["ortg"], 1)), (round(adv[a]["ortg"], 1), round(adv[h]["ortg"], 1))}
                        self.assertIn((g[0], g[1]), pair, t)
                        self.assertIn((round(g[6] / 100, 3), round(g[7] / 100, 3)), {(round(adv[h]["efg_pct"], 3), round(adv[a]["efg_pct"], 3)), (round(adv[a]["efg_pct"], 3), round(adv[h]["efg_pct"], 3))}, t)
                        self.assertIn((g[10], g[11]), {(round(ff[h]["tov_pct"], 1), round(ff[a]["tov_pct"], 1)), (round(ff[a]["tov_pct"], 1), round(ff[h]["tov_pct"], 1))}, t)
                    if "falls short of the number by" in t:
                        seen_dog += 1
        self.assertGreater(seen_ctx, 6)
        self.assertEqual(self.errors, [])

    def test_unknown_team_card_says_no_team_model(self):
        r = self.cap(event("XYZ", "BOS", None, None, None, None))
        self.assertIn("NO TEAM MODEL", r["text"])
        self.assertEqual(self.errors, [])

    def test_model_tab_describes_only_what_the_code_does(self):
        html = (ROOT / "docs" / "app.html").read_text()
        a = html.index("NBA MODEL ARCHITECTURE"); b = html.index('id="nba-tab-config"')
        panel = html[a:b]
        for dead in ("5K sims", "K=20", "Series + rest day", "BBRef advanced stats", "PACE-ADJ eFG%", "TO%</div>", "FT RATE"):
            self.assertNotIn(dead, panel)
        self.assertIn("NOT modelled", panel)
        self.assertNotIn('id="nba-ev-thresh"', html)
        self.assertNotIn('id="nba-min-p"', html)
        self.assertNotIn("function updateNBAElo", html)
        self.assertNotIn("renderModelWeights('nba'", html)


class HeroPicks(unittest.TestCase):
    """scripts/clairvoyance_update.py calculate_best_bets (Home-page hero picks)."""
    @classmethod
    def setUpClass(cls):
        import clairvoyance_update as cu
        cls.cu = cu

    def picks(self, hml, aml, adv):
        g = {"state": "pre", "home": "AAA", "away": "BBB", "homeML": hml, "awayML": aml, "seasonType": 2}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(self.cu, "DATA", Path(tmp)), mock.patch.object(self.cu, "log", lambda *a, **k: None):
            out = self.cu.calculate_best_bets([g], [], [], {}, best_odds={}, nba_adv=adv)
        return [p for p in out if p["sport"] == "NBA" and p["grade"] != "INFO"]

    @staticmethod
    def adv(h_net, a_net):
        base = {f"T{i}": {"ortg": 115.0, "drtg": 115.0, "pace": 99.0, "net_rtg": 0.0} for i in range(12)}
        base["AAA"] = {"ortg": 115.0 + h_net / 2, "drtg": 115.0 - h_net / 2, "pace": 99.0, "net_rtg": h_net}
        base["BBB"] = {"ortg": 115.0 + a_net / 2, "drtg": 115.0 - a_net / 2, "pace": 99.0, "net_rtg": a_net}
        return base

    def test_probability_is_the_no_vig_market_held_to_the_cap_not_vig_plus_strength(self):
        # -300 / +240: raw implied 75.0% (vig included), no-vig 71.9%.  Even a team 12 net-rating points better cannot move the pick more than the card's cap above the market.
        p = self.picks(-300, 240, self.adv(12.0, 0.0))
        self.assertEqual(len(p), 1)
        nv = (300 / 400) / ((300 / 400) + (100 / 340))
        self.assertLessEqual(p[0]["prob"] / 100, nv + self.cu.NBA_MKT_CAP + 1e-9)
        self.assertLess(p[0]["prob"], 80.5)                                                 # the old model said 80.5% LOCK for a game like this

    def test_equal_teams_stay_near_the_market(self):
        p = self.picks(-300, 240, self.adv(0.0, 0.0))
        self.assertEqual(len(p), 1)
        nv = (300 / 400) / ((300 / 400) + (100 / 340))
        self.assertGreaterEqual(p[0]["prob"] / 100, nv - self.cu.NBA_MKT_CAP - 1e-3)

    def test_missing_ratings_fall_back_to_the_no_vig_market(self):
        p = self.picks(-300, 240, {})
        nv = (300 / 400) / ((300 / 400) + (100 / 340))
        self.assertEqual(len(p), 1)
        self.assertAlmostEqual(p[0]["prob"], round(nv * 100, 1), places=1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
