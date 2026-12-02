#!/usr/bin/env python3
"""A game that moves date must not leave a second, stranded set of picks (owner 2026-12-01: Oklahoma v Ole Miss was locked for Sat 11-14, played Sun 11-15 and locked again under 11-15 (the tests use other teams so the real, wipe-listed ids are not in play);
settlement finds a game on the pick's own date, so the 11-14 set never graded and the game was counted twice).

docs/app.html pruneMovedGamePicks(): a PENDING football / soccer game pick is removed when the same two teams have a pick dated 1-3 days later. Never touched: graded picks, props, NBA / NHL /
hockey-league picks (a playoff series meets every other day), a rematch a week later, a pick with no later copy.

    python3 scripts/test_moved_game_prune.py
"""
import functools, http.server, json, socketserver, threading, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


def pick(date, h, a, sport="CFB", bet="UNDER 56.5", outcome="pending", bt="OU", **x):
    return {"id": f"{date}_{h}_{a}_{sport}_{bet.replace(' ', '')}", "date": date, "hA": h, "awA": a, "sport": sport, "league": sport, "betType": bt, "betOn": bet, "outcome": outcome,
            "lockedAt": 1790000000000, "winProb": .65, "decOdds": 1.7, **x}


class Prune(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start(); cls.b = cls.pw.chromium.launch()
        cls.pg = cls.b.new_page()
        cls.pg.goto(f"http://127.0.0.1:{cls.srv.server_address[1]}/app.html?nosb=1")
        cls.pg.wait_for_function("typeof pruneMovedGamePicks==='function'"); cls.pg.wait_for_timeout(1000)

    @classmethod
    def tearDownClass(cls):
        cls.b.close(); cls.pw.stop(); cls.srv.shutdown()

    def run_prune(self, picks):
        self.pg.evaluate("localStorage.removeItem('cv_wiped_ids')")                       # ids repeat from test to test; a wiped id is dropped on load
        self.pg.evaluate("(p)=>saveP(p)", picks)
        n = self.pg.evaluate("pruneMovedGamePicks()")
        return n, {p["id"] for p in self.pg.evaluate("getP()")}

    def test_the_stale_pending_pick_goes_and_the_real_date_stays(self):
        old, new = pick("2026-11-14", "TEX", "OKST"), pick("2026-11-15", "TEX", "OKST")
        other = pick("2026-11-14", "ALA", "AUB", bet="ALA -3.5", bt="SPREAD")
        n, ids = self.run_prune([old, new, other])
        self.assertEqual(n, 1)
        self.assertEqual(ids, {new["id"], other["id"]})
        self.assertTrue(self.pg.evaluate("i=>_getWipedIds().has(i)", old["id"]))             # stays gone on every device

    def test_every_pending_pick_of_the_old_date_goes_whatever_the_bet(self):
        old = [pick("2026-11-14", "TEX", "OKST", bet="OKST +8.5", bt="SPREAD"), pick("2026-11-14", "TEX", "OKST")]
        new = [pick("2026-11-15", "TEX", "OKST", bet="OKST +9.5", bt="SPREAD")]
        n, ids = self.run_prune(old + new)
        self.assertEqual((n, ids), (2, {new[0]["id"]}))

    def test_the_teams_may_be_listed_the_other_way_round(self):
        old, new = pick("2026-11-14", "TEX", "OKST"), pick("2026-11-15", "OKST", "TEX")
        self.assertEqual(self.run_prune([old, new])[0], 1)

    def test_a_graded_pick_is_never_touched(self):
        old, new = pick("2026-11-14", "TEX", "OKST", outcome="win"), pick("2026-11-15", "TEX", "OKST")
        n, ids = self.run_prune([old, new])
        self.assertEqual((n, ids), (0, {old["id"], new["id"]}))

    def test_a_rematch_a_week_later_is_a_different_game(self):
        a, b = pick("2026-11-28", "UGA", "TECH"), pick("2026-12-05", "UGA", "TECH")
        self.assertEqual(self.run_prune([a, b])[0], 0)

    def test_nba_and_nhl_series_games_two_days_apart_are_never_touched(self):
        picks = [pick("2026-04-20", "DEN", "OKC", sport="NBA", bet="DEN -2.5", bt="SPREAD"), pick("2026-04-22", "DEN", "OKC", sport="NBA", bet="DEN -2.5", bt="SPREAD"),
                 pick("2026-04-20", "BOS", "NYR", sport="NHL", bet="OVER 5.5"), pick("2026-04-22", "BOS", "NYR", sport="NHL", bet="OVER 5.5")]
        self.assertEqual(self.run_prune(picks)[0], 0)

    def test_a_soccer_pick_moved_a_day_is_handled_the_same_way(self):
        old, new = pick("2026-11-28", "ARS", "CHE", sport="PL", bet="ARS ML", bt="ML"), pick("2026-11-29", "ARS", "CHE", sport="PL", bet="ARS ML", bt="ML")
        self.assertEqual(self.run_prune([old, new])[0], 1)

    def test_props_and_a_pick_with_no_later_copy_are_left_alone(self):
        prop = {"id": "prop_x", "betType": "PROP", "sport": "NBA", "league": "NBA", "date": "2026-11-14", "hA": "TEX", "awA": "OKST", "outcome": "pending", "player": "A B", "betOn": "A B OVER PTS 10.5"}
        lone, later_other_game = pick("2026-11-14", "TEX", "OKST"), pick("2026-11-15", "ALA", "AUB")
        self.assertEqual(self.run_prune([prop, lone, later_other_game])[0], 0)

    def test_a_second_run_finds_nothing_more(self):
        self.run_prune([pick("2026-11-14", "TEX", "OKST"), pick("2026-11-15", "TEX", "OKST")])
        self.assertEqual(self.pg.evaluate("pruneMovedGamePicks()"), 0)

    def test_the_settle_pass_runs_it(self):
        src = (ROOT / "scripts" / "auto_lock_settle.py").read_text()
        self.assertIn("pruneMovedGamePicks", src)
        self.assertLess(src.index("results.movedPruned = await pruneMovedGamePicks()"), src.index("for (const targetDate of pendingDates)"))


if __name__ == "__main__":
    unittest.main()
