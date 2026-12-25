#!/usr/bin/env python3
"""A prop is dated today() in Mountain time, so it may only be generated for a game played today in Mountain time.  Found 2026-12-24: ESPN's slate is the US-Eastern day, so from 10 PM MT it
holds tomorrow's games; all 19 NBA props ever locked then were dated a day early and sat pending forever beside the next morning's correctly dated copies."""
import functools, http.server, socketserver, threading, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
MT = ZoneInfo("America/Denver")
STATS = {n: {"name": n, "team": t, "gp": 30, "ppg": 24.0 + i, "rpg": 7.0, "apg": 6.5, "status": ""} for i, (n, t) in enumerate(
    [("A One", "UTAH"), ("A Two", "UTAH"), ("D One", "DEN"), ("D Two", "DEN"), ("B One", "BOS"), ("B Two", "BOS"), ("N One", "NYK"), ("N Two", "NYK")])}


def tip(days: int) -> str:
    """7:00 PM Mountain, `days` from today, as the feed writes it (UTC)."""
    t = datetime.now(MT).replace(hour=19, minute=0, second=0, microsecond=0) + timedelta(days=days)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


class LateNightProps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start(); cls.browser = cls.pw.chromium.launch()
        cls.pg = cls.browser.new_page()
        cls.pg.goto(f"http://127.0.0.1:{cls.srv.server_address[1]}/app.html?nosb=1")
        cls.pg.wait_for_function("typeof _generateNBAProps==='function'"); cls.pg.wait_for_timeout(800)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close(); cls.pw.stop(); cls.srv.shutdown()

    def teams(self, games):
        props = self.pg.evaluate("([g,s])=>_generateNBAProps(g,s).map(p=>[p.hA,p.awA])", [games, STATS])
        return {(p[0], p[1]) for p in props}

    def test_only_games_played_today_get_props(self):
        got = self.teams([{"h": "DEN", "a": "UTAH", "date": tip(1)}, {"h": "BOS", "a": "NYK", "date": tip(0)}])
        self.assertEqual(got, {("BOS", "NYK")})
        self.assertEqual(self.teams([{"h": "DEN", "a": "UTAH", "date": tip(-1)}]), set())

    def test_the_slate_keeps_each_games_date(self):
        kept = self.pg.evaluate("g=>{patchNBATonight(g);return NBA_TONIGHT.map(x=>x.date);}", [{"home": "DEN", "away": "UTAH", "date": tip(1), "state": "pre"}])
        self.assertEqual(kept, [tip(1)])
        self.assertEqual(self.pg.evaluate("s=>_generateNBAProps(NBA_TONIGHT,s).length", STATS), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
