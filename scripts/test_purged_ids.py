#!/usr/bin/env python3
"""The 95 NFL player-prop picks purged 2026-10-09 stay gone on every device: the app carries their ids as a built-in wipe list, so a device that still holds them locally drops them on load and
never re-pushes them.  The backup file under data/purged/ is the source of truth for the ids.

    python3 scripts/test_purged_ids.py
"""
import functools, http.server, json, socketserver, threading, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKUP = json.loads((ROOT / "data" / "purged" / "nfl_props_20261009.json").read_text())
IDS = sorted(r["id"] for r in BACKUP["rows"])


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


class Base(unittest.TestCase):
    __test__ = False

    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        cls.b = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.b.close(); cls.pw.stop(); cls.srv.shutdown()

    def page(self):
        pg = self.b.new_page()
        pg.goto(f"http://127.0.0.1:{self.srv.server_address[1]}/app.html?nosb=1")
        pg.wait_for_function("typeof getP==='function'&&typeof _CV_PURGED_IDS!=='undefined'")
        pg.wait_for_timeout(800)
        return pg

NBA_EARLY_OPENER = ["2026-10-17_NY_PHI_NBA_NY+0.5", "2026-10-17_SA_OKC_NBA_SAML", "2026-10-17_SA_OKC_NBA_UNDER239.5"]
NBA_JOKIC_REB = ["prop_2026-10-22_NBA_NikolaJokic_REB_13.5_U"]      # removed 2026-10-22 (owner request): locked under the old prop rules, backup in data/purged/nba_jokic_reb_20261022_before.json
RAYO_ABANDONED = ["2026-10-10_Rayo Vallecano_Athletic Club_LIGA_RayoVallecanoWin"]   # removed 2026-10-23 (owner request): ESPN abandoned the game at 0-0, the pick had been graded a loss; backup in data/purged/rayo_abandoned_20261023_before.json
NBA_VOID_PROPS = [r["id"] for r in json.loads((ROOT / "data" / "purged" / "nba_void_props_20261102_before.json").read_text())]   # 8 voided NBA props removed 2026-11-02 (owner request: voided props are removed, not pushes)
LEDGER_DUPLICATES = [r["id"] for r in json.loads((ROOT / "data" / "purged" / "ledger_duplicates_20261023_before.json").read_text())]   # 17 rows recorded twice (owner-approved removal 2026-10-23)

MOVED_GAME = [r["id"] for r in json.loads((ROOT / "data" / "purged" / "oklahoma_ole_miss_moved_game_20261201_before.json").read_text())]   # OU v Ole Miss locked for 11-14, played 11-15, locked again under 11-15 (owner-approved removal 2026-12-01)


class Purged(Base):
    __test__ = True

    def test_backup_is_the_95_football_props(self):
        self.assertEqual(len(IDS), 95)
        self.assertTrue(all(r["raw"].get("betType") == "PROP" and r["raw"].get("sport") == "FOOTBALL" for r in BACKUP["rows"]))

    def test_app_carries_exactly_those_ids(self):
        pg = self.page()
        self.assertEqual(sorted(pg.evaluate("[..._CV_PURGED_IDS]")), sorted(IDS + NBA_EARLY_OPENER + NBA_JOKIC_REB + NBA_VOID_PROPS + LEDGER_DUPLICATES + RAYO_ABANDONED + MOVED_GAME))   # + the three Oct-20 NBA opener picks locked on Oct 17 with the wrong date (removed 2026-10-17, data/purged/nba_early_opener_20261017_before.json)
        self.assertTrue(pg.evaluate("i=>_getWipedIds().has(i)", IDS[0]))
        pg.close()

    def test_a_device_holding_them_drops_them_and_keeps_everything_else(self):
        pg = self.page()
        keep = {"id": "keepme_1", "sport": "NFL", "betType": "SPREAD", "betOn": "DAL -9.5", "hA": "DAL", "awA": "TB", "outcome": "win", "date": "2026-10-05", "lockedAt": 1790000000000, "winProb": 0.6, "decOdds": 1.9}
        gone = dict(next(r["raw"] for r in BACKUP["rows"]))
        n = pg.evaluate("([k,g])=>{localStorage.setItem('preds',JSON.stringify([k,g]));return getP().map(p=>p.id)}", [keep, gone])
        self.assertEqual(n, ["keepme_1"])
        stored = pg.evaluate("JSON.parse(localStorage.getItem('preds')).map(p=>p.id)")
        self.assertEqual(stored, ["keepme_1"])                      # the local copy is healed too, not just hidden
        pg.close()


RETAG = json.loads((ROOT / "data" / "purged" / "wnba_props_retag_20261009.json").read_text())


class Retagged(Base):
    __test__ = True
    """15 WNBA props that had been locked as sport 'NBA' (2026-10-09): the app heals a device's old copies on load so they never show under NBA > Locked."""
    def test_a_device_holding_old_nba_tagged_wnba_props_is_healed(self):
        pg = self.page()
        r = RETAG["rows"][0]["raw"]
        old = dict(r, sport="NBA", league="NBA")
        keep = {"id": "nbaprop_keep", "sport": "NBA", "betType": "PROP", "betOn": "Jalen Brunson PTS OVER 27.5", "hA": "SA", "awA": "NYK", "outcome": "win", "date": "2026-06-05", "lockedAt": 1790000000000}
        out = pg.evaluate("([a,b])=>{localStorage.setItem('preds',JSON.stringify([a,b]));getP();return JSON.parse(localStorage.getItem('preds')).map(p=>[p.id,p.sport,p.league])}", [old, keep])
        self.assertEqual(out[0], [old["id"], "WNBA", "WNBA"])
        self.assertEqual(out[1][0:2], ["nbaprop_keep", "NBA"])                       # a genuine NBA prop is untouched
        nba_locked = pg.evaluate("getP().filter(p=>p.sport==='NBA').map(p=>p.id)")
        self.assertNotIn(old["id"], nba_locked)
        pg.close()

    def test_backup_lists_15_wnba_props(self):
        self.assertEqual(len(RETAG["rows"]), 15)
        self.assertTrue(all(x["raw"]["betType"] == "PROP" for x in RETAG["rows"]))
        self.assertEqual(sorted(x["id"] for x in RETAG["rows"]), pg_ids(self))


class FixedOutcome(Base):
    __test__ = True
    """owner 2026-10-11: nfl_2026-09-14_KC_DEN_OU_OVER43.5 was stored as a win; OVER 43.5 loses (KC 31, DEN 10 = 41). The app heals a device's old local copy on load."""
    ID = "nfl_2026-09-14_KC_DEN_OU_OVER43.5"

    def test_a_device_holding_the_old_win_is_corrected_to_a_loss(self):
        pg = self.page()
        old = {"id": self.ID, "hA": "KC", "awA": "DEN", "sport": "FOOTBALL", "league": "NFL", "betType": "OU", "betOn": "OVER 43.5", "ou": 43.5, "winProb": 0.374, "outcome": "win",
               "date": "2026-09-14", "lockedAt": 1789430409373, "settledAt": 1789490954280, "decOdds": 1.909}
        other = dict(old, id="nfl_other_pick", betOn="UNDER 44.5", outcome="win")
        out = pg.evaluate("([a,b])=>{localStorage.setItem('preds',JSON.stringify([a,b]));getP();return JSON.parse(localStorage.getItem('preds')).map(p=>[p.id,p.outcome])}", [old, other])
        self.assertEqual(out[0], [self.ID, "loss"])
        self.assertEqual(out[1], ["nfl_other_pick", "win"])                           # only the listed pick is changed
        pg.close()

    def test_the_original_row_is_backed_up(self):
        before = json.loads((ROOT / "data" / "purged" / "nfl_kc_den_ou_fix_20261011_before.json").read_text())
        self.assertEqual(before[0]["id"], self.ID)
        self.assertEqual((before[0]["outcome"], before[0]["bet_on"]), ("win", "OVER 43.5"))


class CorrectedPrice(Base):
    """DAL ML 2026-11-15 was locked at -909 / 85.6% off a Polymarket price; the row is corrected on Supabase and an old local copy is healed on load (price fields only -- the win stays a win)."""
    __test__ = True
    ID = "2026-11-15_DAL_FLA_NHL_DALML"

    def test_old_local_copy_is_healed_and_nothing_else_is_touched(self):
        pg = self.page()
        old = dict(id=self.ID, date="2026-11-15", sport="NHL", hA="DAL", awA="FLA", betType="ML", betOn="DAL ML", ml="-909", decOdds=1.11, winProb=0.8562824613868405, marketProb=0.9001, outcome="win", wager=0)
        other = dict(id="some_other_pick", date="2026-11-15", sport="NHL", betType="ML", betOn="X ML", ml="-150", decOdds=1.67, winProb=0.62, outcome="loss", wager=0)
        out = pg.evaluate("([a,b])=>{localStorage.setItem('preds',JSON.stringify([a,b]));getP();return JSON.parse(localStorage.getItem('preds'))}", [old, other])
        fixed, untouched = out[0], out[1]
        self.assertEqual((fixed["ml"], fixed["decOdds"], fixed["outcome"]), ("-133", 1.75, "win"))
        self.assertAlmostEqual(fixed["winProb"], 0.5678, places=3)
        self.assertAlmostEqual(fixed["marketProb"], 0.5455, places=4)
        self.assertIn("-909", fixed["priceCorrected"]["from"]["ml"])
        self.assertNotIn("-909", fixed["reasoning"].split("CORRECTED 2026-11-17")[0])
        self.assertEqual((untouched["ml"], untouched["decOdds"], untouched["outcome"]), ("-150", 1.67, "loss"))
        pg.close()

    def test_a_copy_already_corrected_is_left_alone(self):
        pg = self.page()
        done = dict(id=self.ID, date="2026-11-15", sport="NHL", betType="ML", betOn="DAL ML", ml="-133", decOdds=1.75, winProb=0.5678, outcome="win", wager=0, custom="kept")
        out = pg.evaluate("([a])=>{localStorage.setItem('preds',JSON.stringify([a]));getP();return JSON.parse(localStorage.getItem('preds'))[0]}", [done])
        self.assertEqual(out.get("custom"), "kept")
        self.assertNotIn("priceCorrected", out)
        pg.close()

    def test_the_original_row_is_backed_up(self):
        before = json.loads((ROOT / "data" / "purged" / "dal_ml_price_fix_20261117_before.json").read_text())
        self.assertEqual(before[0]["id"], self.ID)
        self.assertEqual((before[0]["ml"], before[0]["dec_odds"], before[0]["outcome"]), ("-909", 1.11, "win"))


def pg_ids(case):
    pg = case.page()
    ids = sorted(pg.evaluate("[..._CV_RETAG_WNBA]"))
    pg.close()
    return ids


if __name__ == "__main__":
    unittest.main(verbosity=2)
