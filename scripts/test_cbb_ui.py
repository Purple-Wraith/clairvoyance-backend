#!/usr/bin/env python3
"""NCAAB tab in the real app: renders, suppresses what it should, locks once, settles from the site's own schedule file, never calls
a sports-data provider, and disappears when switched off.  Fixture data only.

    python3 scripts/test_cbb_ui.py
"""
from __future__ import annotations

import functools
import http.server
import json
import socketserver
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from _cbb_build import teams_doc                                                                    # noqa: E402
from _cbb_common import load_config, season_ok                                                      # noqa: E402
from _cbb_fixtures import CONF, NAMES, PBP_LEAGUE, season                                           # noqa: E402
from _cbb_ratings import build_games, recent_results, team_splits                                   # noqa: E402

PROVIDERS = ("mens-college-basketball", "the-odds-api", "collegebasketballdata", "sportsdataverse", "barttorvik", "kenpom")


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def fixtures():
    cfg = load_config()
    schedule, boxes = season(rounds=4)
    games = build_games(schedule, boxes, season_ok, cfg)
    doc = teams_doc(games, cfg, PBP_LEAGUE)
    for tid, t in doc["teams"].items():
        t.update(name=NAMES[tid], full=f"{NAMES[tid]} Owls", abbr=NAMES[tid][:3].upper(), conf=CONF[tid], covered=CONF[tid] == "23" or CONF[tid] in ("7", "2"),
                 record=[10, 4], confRecord=[2, 1], recent=recent_results(games, tid),
                 splits={k: {x: v.get(x) for x in ("n", "w", "l", "offEff", "defEff", "netEff", "tempo")} for k, v in team_splits(games, tid).items()})
    now = datetime.now(timezone.utc).replace(microsecond=0)
    tip = now + timedelta(hours=26)
    odds = {"homeML": -160, "awayML": 140, "spread": -3.5, "spreadHomeOdds": -110, "spreadAwayOdds": -110, "total": 144.5, "overOdds": -110,
            "underOdds": -110, "provider": "DraftKings", "at": iso(now)}
    g = lambda gid, h, a, **kw: {"id": gid, "date": iso(tip), "day": tip.strftime("%Y-%m-%d"), "state": "pre", "neutral": False, "confGame": False,
                                 "elig": "full", "home": h, "away": a, **kw}
    sched = {"generated_at": iso(now), "season": "2026-27", "status": {"sources": [], "stale": [], "skipped": [], "upcoming": 3, "priced": 2},
             "games": [g("A", "1", "2", odds=odds, firstOdds=odds), g("B", "3", "4"),
                       g("C", "5", "6", odds={**odds, "at": iso(now - timedelta(hours=20))})]}
    wide = {**cfg, "firstDate": "2020-01-01", "lastDate": "2040-01-01"}
    teams = {"generated_at": iso(now), "season": "2026-27", "throughDay": "2026-11-28", "conferences": {}, "fitted": {}, **doc}
    return {"cbb_config.json": wide, "cbb_schedule.json": sched, "cbb_teams.json": teams, "cbb_shadow.json": {"games": {}},
            "cbb_validation.json": None, "cbb_analytics.json": {"teams": {}, "players": {}}, "cbb_trial.json": {"start": None, "games": {}}}


class Tab(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.srv.shutdown()

    def open(self, files=None):
        self.files = files or fixtures()
        self.requests, self.errors = [], []
        ctx = self.browser.new_context(viewport={"width": 420, "height": 900}, service_workers="block")
        self.addCleanup(ctx.close)
        pg = ctx.new_page()

        def serve(route):
            name = route.request.url.split("?")[0].rsplit("/", 1)[-1]
            body = self.files.get(name)
            route.fulfill(status=200 if body is not None else 404, content_type="application/json", body=json.dumps(body))

        pg.route("**/cbb_*.json*", serve)
        pg.route(lambda u: not u.startswith("http://127.0.0.1"), lambda r: r.abort())
        pg.on("request", lambda r: self.requests.append(r.url))
        pg.on("pageerror", lambda e: self.errors.append(str(e)))
        pg.goto(f"http://127.0.0.1:{self.srv.server_address[1]}/app.html?nosb=1&nosw=1")
        pg.wait_for_function("window.cbbUI && typeof lockPick==='function'")
        pg.wait_for_timeout(600)
        pg.evaluate("window.__toasts=[];window.toast=m=>window.__toasts.push(m);window.confirm=()=>true;saveP([])")
        self.pg = pg
        return pg

    def tab(self, files=None):
        pg = self.open(files)
        pg.evaluate("SS('nba');setSub('nba','cbb')")
        pg.wait_for_function("document.querySelectorAll('#cbb-root .gc').length===3", timeout=20000)
        self.settled()
        return pg

    def settled(self):
        self.pg.wait_for_function("(()=>{const s=cbbUI._state;return !s.job&&!s.queue.length})()", timeout=90000)
        self.pg.wait_for_timeout(100)

    def card(self, gid):
        return self.pg.inner_text(f"#cbbg-{gid}")

    def picks(self):
        return self.pg.evaluate("getP().filter(p=>_normSport(p)==='CBB')")

    def price_to_model(self):
        """A home line the model likes by a moderate, market-consistent amount (so it should be actionable)."""
        return self.pg.evaluate("""()=>{const st=cbbUI._state,E=CBBEngine,g=st.sched.games[0];
          const d=st.dists[Object.keys(st.dists).find(k=>k.startsWith(E.snapshotHash(E.buildSnapshot(st.teams,st.cfg,g))))].dist;
          for(let line=-30.5;line<30;line+=1){const r=E.price(d.final,d.trials,'spread','home',line);if(r.win>=.68){
            const am=x=>x>=2?Math.round((x-1)*100):-Math.round(100/(x-1));
            const mine=1.045/r.win, m=r.win-.04, other=1/((1/mine)*(1-m)/m);
            return {line,home:am(mine),away:am(other),p:r.win};}}}""")

    def enter_line(self, gid, **fields):
        self.pg.evaluate(f"cbbUI._state.open!=='{gid}'&&cbbUI.open('{gid}')")
        self.pg.wait_for_selector("#cbbm-provider", timeout=60000)
        for k, v in fields.items():
            self.pg.fill(f"#cbbm-{k}", str(v))
        self.pg.click(f"#cbbg-{gid} button:has-text('USE THIS LINE')")
        self.settled()

    def test_renders_projections_and_holds_back_what_it_should(self):
        self.tab()
        a, b, c = self.card("A"), self.card("B"), self.card("C")
        self.assertIn("Projected", a)
        self.assertIn("10,000 simulated games", a)
        self.assertIn("No market line posted yet", b)
        self.assertIn("no price", b)
        self.assertIn("price is older than", c)
        for gid, key in (("B", "mlH"), ("C", "spH"), ("C", "ov")):
            self.pg.evaluate(f"cbbUI.lock('{gid}','{key}')")
        self.assertEqual(self.picks(), [])
        text = self.pg.inner_text("#cbb-root")
        self.assertIn("has not been validated", text)
        for bad in ("NaN", "undefined", "Infinity", "null"):
            self.assertNotIn(bad, text)
        self.assertNotRegex(text.lower(), r"\bunits?\b")
        self.assertEqual(self.errors, [])

    def test_card_is_built_from_the_same_parts_as_the_other_basketball_cards(self):
        self.tab()
        parts = self.pg.evaluate("""()=>{const c=document.getElementById('cbbg-A'),n=s=>c.querySelectorAll(s).length;
          return {card:c.classList.contains('gc'),head:n('.gch'),teams:n('.gch .gtm'),time:n('.gch .np'),chips:n('.brow .chip'),spread:n('.brow .gbox:not(.gbox2)'),
                  total:n('.brow .gbox2'),info:n('.nhlgk'),underSport:!!document.querySelector('#sp-nba [data-cbb]'),tabs:[...document.querySelectorAll('#cbb-in .nb')].map(b=>b.textContent)}}""")
        self.assertEqual(parts, {"card": True, "head": 1, "teams": 2, "time": 1, "chips": 2, "spread": 1, "total": 1, "info": 1, "underSport": True,
                                 "tabs": ["MATCHES", "TRIAL", "MODEL", "LOCKED"]})
        for text in ("ENGINE REASONING", "MARKET SCAN"):
            self.assertIn(text, self.card("A"))
        self.pg.click("#cbbg-A button:has-text('COMPARE')")
        self.pg.wait_for_selector("#radar_cbb_A svg")
        panel = self.pg.inner_text("#radar_cbb_A")
        for tab in ("MATCHUP", "OFFENSE", "DEFENSE", "STATS", "FORM"):
            self.assertIn(tab, panel)
        self.assertEqual(self.errors, [])

    def test_adjusted_line_reprices_and_says_the_price_is_assumed(self):
        self.tab()
        before = self.pg.input_value("#cbbou-A")
        self.pg.click("#cbbg-A .gbox2 button:has-text('+')")
        self.assertEqual(float(self.pg.input_value("#cbbou-A")), float(before) + .5)
        self.assertIn("PRICE ASSUMED -110", self.card("A"))
        self.assertEqual(self.errors, [])

    def test_another_leagues_score_or_pick_never_lands_on_an_ncaab_card(self):
        self.tab()
        out = self.pg.evaluate("""()=>{const c=document.getElementById('cbbg-A'),t=[...c.querySelectorAll('.gch .gtm')].map(x=>x.textContent);
          _LV.games=[{k:'nba',id:'1',state:'in',away:t[0],home:t[1],awayScore:51,homeScore:49,note:'Q3'}];
          _cvPaintCardScores();
          saveP([{id:'x',sport:'CFB',league:'CFB',betType:'ML',betOn:c.dataset.lkHome,hA:c.dataset.lkHome,awA:c.dataset.lkAway,date:c.dataset.lkDate,outcome:'pending'}]);
          c.removeAttribute('data-lk');_lkEnhanceCards(document);
          return {score:c.querySelectorAll('.cvscore,.gt-btn').length,strip:c.querySelectorAll('.gc-lk').length}}""")
        self.assertEqual(out, {"score": 0, "strip": 0})

    def test_grade_rules_match_the_app(self):
        self.tab()
        bad = self.pg.evaluate("""()=>{const out=[];for(let p=.3;p<.9;p+=.005){
          if(Math.abs(CBBEngine.capLine(p)-_capMktP(p,'SPREAD','CBB'))>1e-9||Math.abs(CBBEngine.capLine(p)-_capMktP(p,'OU','CBB','over'))>1e-9)out.push(['cap',p]);
          for(let e=-.02;e<.1;e+=.005)if(CBBEngine.grade(p,e)!==tier(p,e,'ML'))out.push(['tier',p,e]);}
          return out.slice(0,5)}""")
        self.assertEqual(bad, [])

    def test_trial_tab_reports_the_record_without_touching_the_ledger(self):
        files = fixtures()
        row = lambda market, side, line, **kw: {"market": market, "side": side, "line": line, "price": -110, "p": .6, "marketProb": .52, "grade": 1, **kw}
        files["cbb_trial.json"] = {"start": "2026-12-15", "end": "2026-12-24", "games": {"g1": {
            "day": "2026-12-15", "homeName": "ALD", "awayName": "BIR", "final": [80, 70],
            "picks": {"spread": row("spread", "home", -3.5, result="win", profit=.9091, clv=.02)},
            "leans": {"total": row("total", "over", 160.5, result="loss", profit=-1.0, blocked=["x"])}}}}
        self.tab(files)
        self.pg.evaluate("T('cbb','trial')")
        self.pg.wait_for_function("document.getElementById('cbb-trial').innerText.includes('RECOMMENDED')")
        text = self.pg.inner_text("#cbb-trial")
        for want in ("2026-12-15", "1-0-0", "0-1-0", "EVERY MODEL SIDE", "ALD -3.5", "OVER 160.5"):
            self.assertIn(want, text)
        self.assertNotRegex(text.lower(), r"\bunits?\b")
        self.assertEqual(self.pg.evaluate("getP().length"), 0)
        self.assertEqual(self.errors, [])

    def test_matchup_view_has_the_full_picture_without_any_provider_request(self):
        self.tab()
        before = len(self.requests)
        self.pg.evaluate("cbbUI.open('A')")
        self.pg.wait_for_selector("#cbbm-provider", timeout=60000)
        self.pg.wait_for_timeout(500)
        text = self.card("A")
        for section in ("PROJECTION", "MARKETS", "WHAT MOVES IT", "YOUR OWN LINE", "RATINGS", "KENPOM", "FOUR FACTORS", "SPLITS", "GAPS", "no-vig book"):
            self.assertIn(section.lower(), text.lower())
        self.assertNotRegex(text.lower(), r"\bunits?\b")
        self.enter_line("A", provider="Test", spread="-6.5", spreadHomeOdds="-105", spreadAwayOdds="-115")
        self.pg.evaluate("cbbUI.trials(50000)")
        self.settled()
        self.assertIn("50,000 simulated games", self.card("A"))
        self.assertIn("-6.5", self.card("A"))
        later = self.requests[before:]
        self.assertFalse([u for u in later if any(p in u for p in PROVIDERS)])
        self.assertFalse([u for u in self.requests if any(p in u for p in PROVIDERS)])
        self.assertEqual(self.errors, [])

    def test_cancel_stops_a_long_run(self):
        self.tab()
        self.pg.evaluate("cbbUI.open('A')")
        self.pg.wait_for_selector("#cbbm-provider", timeout=60000)
        self.settled()
        self.pg.evaluate("cbbUI.trials(500000);cbbUI.cancel()")
        self.assertTrue(self.pg.evaluate("(()=>{const s=cbbUI._state;return !s.job&&!s.queue.length&&!s.worker})()"))
        self.assertIn("Simulation cancelled", self.pg.evaluate("window.__toasts"))

    def test_lock_once_then_settle_from_our_own_schedule_file(self):
        self.tab()
        q = self.price_to_model()
        self.enter_line("A", provider="Test", spread=q["line"], spreadHomeOdds=q["home"], spreadAwayOdds=q["away"])
        side = "#cbbg-A .brow button[onclick*=\"'spH'\"]"
        self.pg.click(side)
        self.pg.wait_for_timeout(500)
        self.pg.click(side)
        self.pg.wait_for_timeout(500)
        picks = self.picks()
        self.assertEqual(len(picks), 1)
        p = picks[0]
        self.assertEqual((p["sport"], p["league"], p["betType"], p["cbbGameId"], p["outcome"], p["lockTiming"]), ("CBB", "CBB", "SPREAD", "A", "pending", "pre"))
        self.assertEqual(p["cbb"]["book"], "Test")
        self.assertEqual(self.pg.evaluate("getP().filter(_cvScoped).length"), 0)      # never in the headline figures
        self.assertIn("LOCKED", self.pg.inner_text("#cbbg-A .gc-lk"))
        # final score: home wins by exactly enough to cover
        g = self.files["cbb_schedule.json"]["games"][0]
        margin = int(-q["line"] + 1.5)
        g.update(state="post", hs=80 + margin, **{"as": 80})
        self.pg.evaluate("autoSettleCBB()")
        self.pg.wait_for_timeout(300)
        self.assertEqual(self.picks()[0]["outcome"], "win")
        self.pg.evaluate("T('cbb','trial')")
        self.pg.wait_for_function("document.getElementById('cbb-trial').innerText.includes('1-0-0')")
        record = self.pg.inner_text("#cbb-trial")
        self.assertIn("1-0-0", record)
        self.assertNotRegex(record.lower(), r"\bunits?\b")
        self.assertFalse([u for u in self.requests if any(x in u for x in PROVIDERS)])
        self.assertEqual(self.errors, [])

    def test_grading_rules(self):
        self.tab()
        out = self.pg.evaluate("""()=>{const g={home:'1',away:'2',hs:74,as:70},f=(betOn)=>cbbUI._gradePick({betOn,hA:'Alder',awA:'Birch'},g);
          return [f('Alder ML'),f('Birch'),f('Alder -3.5'),f('Alder -4.0'),f('Alder -4.5'),f('Birch +4.5'),f('OVER 143.5'),f('UNDER 144.0'),f('OVER 144.5'),f('Nobody -1.5')]}""")
        self.assertEqual(out, ["win", "loss", "win", "push", "loss", "win", "win", "push", "loss", None])

    def test_small_samples_cannot_be_locked(self):
        files = fixtures()
        for t in files["cbb_teams.json"]["teams"].values():
            t["n"] = 5
        self.tab(files)
        self.assertIn("EXPERIMENTAL", self.card("A"))
        self.pg.evaluate("cbbUI.lock('A','spH')")
        self.assertEqual(self.picks(), [])
        files = fixtures()
        for t in files["cbb_teams.json"]["teams"].values():
            t["n"] = 2
        self.tab(files)
        self.assertIn("collecting data", self.card("A"))
        self.assertNotIn("Projected", self.card("A"))

    def test_nothing_pending_means_no_request(self):
        pg = self.open()
        before = len([u for u in self.requests if "cbb_schedule" in u])
        pg.evaluate("autoSettleCBB()")
        pg.wait_for_timeout(300)
        self.assertEqual(len([u for u in self.requests if "cbb_schedule" in u]), before)

    def test_switched_off_leaves_no_trace(self):
        files = fixtures()
        files["cbb_config.json"] = {**files["cbb_config.json"], "enabled": False}
        pg = self.open(files)
        pg.evaluate("SS('nba')")
        pg.wait_for_timeout(300)
        self.assertEqual(pg.evaluate("[...document.querySelectorAll('[data-cbb]')].filter(n=>n.style.display!=='none').length"), 0)
        self.assertGreater(pg.evaluate("document.querySelectorAll('[data-cbb]').length"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=1)
