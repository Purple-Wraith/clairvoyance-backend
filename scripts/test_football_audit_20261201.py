#!/usr/bin/env python3
"""Football (NFL + CFB) engine audit fixes of 2026-12-01 (docs/app.html):
  * _cfbBuildElo counts FINAL games only (0-0 placeholders and in-progress scores used to count as ties);
  * CFB home field is one flat league figure (_CFB_HFA_DEFAULT), the same for every team, 0 at a neutral site; it is added once to the finished blend;
  * the CFB market fallback (no FPI) starts from the posted margin as posted -- home field is not added on top of a number that already has it;
  * the CFB box-score margin works on a common game pace (season totals no longer grow with games played) and carries CFB_BOX_WEIGHT (0);
  * the 2025-history weight fades to 0 over CFB_HIST_FADE_GAMES games;
  * cfbEns: the Elo probability has a home edge and the Bayesian home nudge is skipped at a neutral site (also nflEns);
  * nflMC: the (sign-inverted, redundant) yards term is gone;
  * the CFB MODEL tab's slider defaults match the code; the monthly roster workflow has fallback crons.

    python3 scripts/test_football_audit_20261201.py
"""
import functools, http.server, re, socketserver, threading, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


class Football(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start(); cls.b = cls.pw.chromium.launch()
        cls.pg = cls.b.new_page()
        cls.pg.goto(f"http://127.0.0.1:{cls.srv.server_address[1]}/app.html?nosb=1&nosw=1")
        cls.pg.wait_for_function("typeof cfbMC==='function'&&typeof nflMC==='function'&&typeof loadCFBData==='function'")
        cls.pg.evaluate("Promise.all([loadCFBData(),loadNFLData()]).then(()=>true)")
        cls.pg.wait_for_function("typeof _CFB_DATA!=='undefined'&&_CFB_DATA&&typeof _NFL_DATA!=='undefined'&&_NFL_DATA")
        cls.pg.evaluate("window._calAdjProb=undefined")

    @classmethod
    def tearDownClass(cls):
        cls.b.close(); cls.pw.stop(); cls.srv.shutdown()

    def ev(self, js, arg=None):
        return self.pg.evaluate(js, arg) if arg is not None else self.pg.evaluate(js)

    # ── CFB Elo builder ─────────────────────────────────────────────────────────────────
    def test_elo_ignores_placeholders_and_in_progress_games(self):
        r = self.ev("""()=>{
          const mk=(id,h,a,hs,as,state,date)=>({id,home:h,away:a,homeScore:hs,awayScore:as,state,date,neutralSite:false});
          const finals={w:[mk(1,'AAA','BBB',30,10,'post','2026-09-05T20:00Z')]};
          const base=_cfbBuildElo(finals);
          const dirty={w:[mk(1,'AAA','BBB',30,10,'post','2026-09-05T20:00Z'),mk(2,'AAA','CCC',0,0,'pre','2026-09-12T20:00Z'),mk(3,'BBB','CCC',7,3,'in','2026-09-12T23:00Z')]};
          const d=_cfbBuildElo(dirty);
          return{base,d}}""")
        self.assertEqual(r["base"]["ratings"], r["d"]["ratings"])
        self.assertEqual(r["base"]["gamesPlayed"], r["d"]["gamesPlayed"])
        self.assertEqual(r["base"]["records"], r["d"]["records"])
        self.assertNotIn("CCC", r["d"]["gamesPlayed"])
        self.assertNotIn("homeAway", r["d"])                       # the per-team home/away split is gone with the per-team HFA

    def test_live_elo_has_no_phantom_ties(self):
        r = self.ev("""()=>{const D=_CFB_DATA;let finals=0,placeholders=0;Object.values(D.weeks).forEach(l=>l.forEach(g=>{if(g.state==='post'&&g.homeScore!=null)finals++;else if(g.homeScore!=null&&g.awayScore!=null)placeholders++;}));
          const tot=Object.values(D.elo.gamesPlayed).reduce((s,n)=>s+n,0)/2;return{finals,placeholders,tot}}""")
        self.assertEqual(r["tot"], r["finals"])                    # every counted game is a final one (0 phantom games)

    # ── CFB home field ──────────────────────────────────────────────────────────────────
    def test_hfa_is_one_flat_figure_and_neutral_sites_get_zero(self):
        r = self.ev("""()=>{const D=_CFB_DATA;const abbrs=Object.keys(D.fpi).slice(0,40);
          const vals=new Set(abbrs.map(a=>_cfbTeamHFA(a)));
          const [h,a]=abbrs;const home=cfbMC(h,a,0,null,{neutralSite:false}),neu=cfbMC(h,a,0,null,{neutralSite:true});
          return{n:vals.size,v:[...vals][0],def:_CFB_HFA_DEFAULT,diff:home.avgMargin-neu.avgMargin,mcHfa:home.hfa,neuHfa:neu.hfa,cap:D.venueCapacity,ha:D.elo.homeAway}}""")
        self.assertEqual(r["n"], 1)
        self.assertEqual(r["v"], r["def"])
        self.assertAlmostEqual(r["diff"], r["def"], delta=0.06)    # the FULL figure is added once to the finished margin (rounded to 0.1 for display)
        self.assertEqual(r["neuHfa"], 0)
        self.assertIsNone(r["cap"]); self.assertIsNone(r["ha"])    # dead plumbing removed

    def test_market_fallback_does_not_double_count_home_field(self):
        r = self.ev("""()=>{const g={neutralSite:false,spread:-7.5,date:'2026-12-05T20:00Z'},gn={neutralSite:true,spread:-7.5,date:'2026-12-05T20:00Z'};
          const a=cfbMC('ZZH','ZZA',0,null,g),b=cfbMC('ZZH','ZZA',0,null,gn);
          return{hasFpi:a.hasFpi,m:a.avgMargin,mN:b.avgMargin,prim:a.primaryMargin}}""")
        self.assertFalse(r["hasFpi"])
        self.assertAlmostEqual(r["m"], 7.5, delta=0.06)            # the posted margin as posted (it was 7.5 + HFA, then blended)
        self.assertAlmostEqual(r["prim"], 7.5, delta=0.06)
        self.assertAlmostEqual(r["mN"], 7.5, delta=0.06)           # a neutral-site line has no home field in it either way

    # ── CFB box-score pace and history fade ─────────────────────────────────────────────
    def test_box_score_margin_does_not_grow_with_games_played(self):
        r = self.ev("""()=>{const D=_CFB_DATA;
          const off=(gp)=>({rushingYards:150*gp,rushingYardsPerGame:150,passingYards:200*gp,passingYardsPerGame:200,passingTouchdowns:1.5*gp,interceptions:0.5*gp,rushingTouchdowns:1.5*gp,rushingFirstDowns:8*gp,firstDowns:21*gp,
            possessionTimeSeconds:1860*gp,turnOverDifferential:0.5*gp,totalPointsPerGame:30,completionPct:60,yardsPerRushAttempt:4.5});
          const offB=(gp)=>({rushingYards:120*gp,rushingYardsPerGame:120,passingYards:180*gp,passingYardsPerGame:180,passingTouchdowns:1*gp,interceptions:0.9*gp,rushingTouchdowns:1*gp,rushingFirstDowns:6*gp,firstDowns:17*gp,
            possessionTimeSeconds:1740*gp,turnOverDifferential:-0.4*gp,totalPointsPerGame:22,completionPct:55,yardsPerRushAttempt:4.0});
          const def=(gp)=>({totalPointsPerGame:20,passingTouchdowns:1*gp,rushingTouchdowns:0.8*gp,rushingYardsPerGame:110,yardsPerGame:340,passingYardsPerGame:230,yardsPerRushAttempt:4});
          const defB=(gp)=>({totalPointsPerGame:27,passingTouchdowns:1.6*gp,rushingTouchdowns:1.4*gp,rushingYardsPerGame:160,yardsPerGame:400,passingYardsPerGame:240,yardsPerRushAttempt:4.8});
          const run=(gp)=>{D.stats.ZZH={offense:off(gp),defenseAllowed:def(gp),specialTeams:{totalKickingPoints:7*gp,puntsInside20:1.5*gp,fieldGoalPct:80}};
            D.stats.ZZA={offense:offB(gp),defenseAllowed:defB(gp),specialTeams:{totalKickingPoints:5*gp,puntsInside20:1.0*gp,fieldGoalPct:70}};
            D.fpi.ZZH={fpi:'5.0'};D.fpi.ZZA={fpi:'0.0'};
            const mc=cfbMC('ZZH','ZZA',0,null,{neutralSite:true});return{box:mc.boxScoreMargin,st:mc.stMargin}};
          const a=run(4),b=run(12);delete D.stats.ZZH;delete D.stats.ZZA;delete D.fpi.ZZH;delete D.fpi.ZZA;return{a,b}}""")
        self.assertIsNotNone(r["a"]["box"])
        self.assertAlmostEqual(r["a"]["box"], r["b"]["box"], delta=0.06)   # same per-game rates -> same margin at 4 or 12 games (the season totals tripled)
        self.assertAlmostEqual(r["a"]["st"], r["b"]["st"], delta=0.06)

    def test_history_fades_and_box_weight_is_small(self):
        r = self.ev("""()=>{const D=_CFB_DATA;
          const set=(gp)=>{D.elo.gamesPlayed.ZZH=gp;D.elo.gamesPlayed.ZZA=gp;};
          const mk=(pf,pa)=>({offense:{totalPointsPerGame:pf},defenseAllowed:{totalPointsPerGame:pa},specialTeams:{}});
          D.stats.ZZH=mk(30,20);D.stats.ZZA=mk(20,30);D.stats2025.ZZH=mk(40,10);D.stats2025.ZZA=mk(10,40);D.fpi.ZZH={fpi:'3.0'};D.fpi.ZZA={fpi:'0.0'};
          const out={};for(const gp of [0,4,8,12]){set(gp);const mc=cfbMC('ZZH','ZZA',0,null,{neutralSite:true});out[gp]={m:mc.avgMargin,w:mc.histW};}
          const boxW=CFB_BOX_WEIGHT,hW=CFB_HIST_WEIGHT,fade=CFB_HIST_FADE_GAMES;
          for(const k of ['ZZH','ZZA']){delete D.stats[k];delete D.stats2025[k];delete D.fpi[k];delete D.elo.gamesPlayed[k];}
          return{out,boxW,hW,fade}}""")
        self.assertLessEqual(r["boxW"], 0.15)
        self.assertEqual(r["fade"], 8)
        o = r["out"]
        self.assertAlmostEqual(o["0"]["w"], r["hW"], places=6)
        self.assertAlmostEqual(o["4"]["w"], r["hW"] / 2, places=6)
        self.assertEqual(o["8"]["w"], 0); self.assertEqual(o["12"]["w"], 0)
        self.assertGreater(o["0"]["m"], o["8"]["m"])               # last season's (huge) gap pulls the early margin up; by game 8 it is gone
        self.assertAlmostEqual(o["8"]["m"], o["12"]["m"], delta=0.06)

    # ── ensemble home edge ───────────────────────────────────────────────────────────────
    def test_cfb_elo_has_a_home_edge_and_bayes_nudge_skips_neutral(self):
        r = self.ev("""()=>{const D=_CFB_DATA;D.fpi.ZZH={fpi:'0'};D.fpi.ZZA={fpi:'0'};D.stats.ZZH=D.stats.ZZA=undefined;delete D.stats.ZZH;delete D.stats.ZZA;
          const h=cfbEns('ZZH','ZZA',null,{neutralSite:false}),n=cfbEns('ZZH','ZZA',null,{neutralSite:true});
          delete D.fpi.ZZH;delete D.fpi.ZZA;return{hElo:h.elo,nElo:n.elo,hBay:h.bay,nBay:n.bay,hp:h.p,np:n.p,ehfa:_CFB_ELO_HFA}}""")
        self.assertAlmostEqual(r["nElo"], 0.5, places=6)                                      # equal ratings, neutral: a coin flip
        self.assertAlmostEqual(r["hElo"], 1 / (1 + 10 ** (-r["ehfa"] / 400)), places=6)       # at home: +65 Elo
        self.assertAlmostEqual(r["nBay"], 0.5, places=6); self.assertAlmostEqual(r["hBay"], 0.52, places=6)
        self.assertGreater(r["hp"], r["np"])

    def test_nfl_bayes_nudge_skips_neutral(self):
        r = self.ev("""()=>{const D=_NFL_DATA;const t=Object.keys(D.standings).slice(0,2);
          const h=nflEns(t[0],t[1],null,{neutralSite:false,home:t[0],away:t[1]}),n=nflEns(t[0],t[1],null,{neutralSite:true,home:t[0],away:t[1]});
          return{d:h.bay-n.bay}}""")
        self.assertAlmostEqual(r["d"], 0.015, places=6)

    # ── NFL yards term ───────────────────────────────────────────────────────────────────
    def test_nfl_margin_ignores_yardage(self):
        r = self.ev("""()=>{const D=_NFL_DATA;const mk=(o,d)=>({offense:{netPassingYardsPerGame:o,rushingYardsPerGame:o/2,totalPointsPerGame:24},defenseAllowed:{yardsPerGame:d,totalPointsPerGame:22,totalTakeaways:10}});
          D.standings.ZZH={wins:5,losses:5,ties:0,differential:20};D.standings.ZZA={wins:5,losses:5,ties:0,differential:-10};
          const g={neutralSite:true,home:'ZZH',away:'ZZA',date:'2026-12-20T18:00Z'};
          D.stats.ZZH=mk(250,380);D.stats.ZZA=mk(250,380);const a=nflMC('ZZH','ZZA',0,null,g).margin0;
          D.stats.ZZH=mk(330,300);D.stats.ZZA=mk(210,420);const b=nflMC('ZZH','ZZA',0,null,g).margin0;
          delete D.standings.ZZH;delete D.standings.ZZA;delete D.stats.ZZH;delete D.stats.ZZA;return{a,b}}""")
        self.assertAlmostEqual(r["a"], 3.0, delta=0.01)             # (20 - -10) / 10 games, neutral site, equal takeaways
        self.assertEqual(r["a"], r["b"])

    # ── UI text vs code ───────────────────────────────────────────────────────────────────
    def test_model_tab_defaults_match_the_code(self):
        r = self.ev("""()=>{const v=id=>document.getElementById(id);
          return{mc:v('cfb-w-mc').value,bay:v('cfb-w-bay').value,elo:v('cfb-w-elo').value,hfa:v('cfb-w-hfa').value,lbl:[v('cfb-wmc').textContent,v('cfb-wbay').textContent,v('cfb-welo').textContent,v('cfb-whfa').textContent],
            ens:window.CFB_ENS,def:_CFB_HFA_DEFAULT}}""")
        self.assertEqual([int(r["mc"]), int(r["bay"]), int(r["elo"])], [round(r["ens"]["mc"] * 100), round(r["ens"]["bay"] * 100), round(r["ens"]["elo"] * 100)])
        self.assertEqual(r["lbl"], [r["mc"] + "%", r["bay"] + "%", r["elo"] + "%", r["hfa"]])
        self.assertEqual(float(r["hfa"]), r["def"])

    def test_model_text_describes_the_flat_hfa(self):
        txt = self.ev("()=>{renderCFBConfig();renderCFBModelHFA();return document.getElementById('cfb-config-content').innerText+' '+document.getElementById('cfb-model-hfa').innerText}")
        self.assertNotIn("team-specific", txt); self.assertNotIn("capacity", txt); self.assertNotIn("yardage, turnover", txt)
        self.assertIn("flat", txt)

    # ── workflow ──────────────────────────────────────────────────────────────────────────
    def test_roster_workflow_has_fallback_crons_with_a_month_guard(self):
        t = (ROOT / ".github" / "workflows" / "cfb-roster-monthly.yml").read_text()
        self.assertIn("cron: '23 11 1 * *'", t)
        self.assertIn("cron: '41 11 2,3 * *'", t)
        self.assertIn("github.event.schedule == '41 11 2,3 * *'", t)                       # only the fallback attempts can skip
        self.assertIn("steps.guard.outputs.done != '1'", t)
        self.assertEqual(len(re.findall(r"steps\.guard\.outputs\.done != '1'", t)), 4)    # python, pip, refresh and publish all honour it


if __name__ == "__main__":
    unittest.main()
