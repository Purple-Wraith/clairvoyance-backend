#!/usr/bin/env python3
"""Tests for scripts/log_closing_lines.py and scripts/closing_lines_join.py (no network; fixtures in a temp dir).  Run: python3 scripts/test_closing_lines.py"""
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import log_closing_lines as L  # noqa: E402
import closing_lines_join as J  # noqa: E402
import backfill_closing_lines as B  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
NOW = L.parse_ms("2026-12-02T00:00Z")
MIN = 60000


def at(minutes):
    """ISO start string `minutes` after NOW."""
    return L.iso(NOW + minutes * MIN)[:16] + "Z"


def nba(id, mins, home="POR", away="MEM", spread=-5.5, fav="POR", state="pre", **kw):
    g = {"id": id, "date": at(mins), "home": home, "away": away, "state": state, "homeScore": None, "awayScore": None, "homeML": -217, "awayML": 180,
         "spread": spread, "spreadFav": fav, "spreadHomeOdds": -105, "spreadAwayOdds": -115, "overUnder": 224.5, "ou": 224.5, "ouOver": -112, "ouUnder": -108,
         "oddsAt": L.iso(NOW - 5 * MIN)}
    g.update(kw)
    return g


def nhl(id, mins, home="UTA", away="WPG", hml=-135, aml=114, spread=-1.5, state="pre", **kw):
    g = {"id": id, "date": at(mins), "home": home, "away": away, "state": state, "homeScore": 0, "awayScore": 0, "homeML": hml, "awayML": aml, "spread": spread,
         "overUnder": 6.5, "ouOver": 110, "ouUnder": -130,
         "odds": {"ml": {"home": 1.74, "away": 2.14}, "ou": [{"line": 5.5, "over": 1.65, "under": 2.2}, {"line": 6.5, "over": 2.07, "under": 1.79}],
                  "pl": {"+1.5": {"home": 1.28, "away": 3.5}, "-1.5": {"home": 2.8, "away": 1.445}}, "fmt": "decimal", "at": L.iso(NOW - 10 * MIN)}}
    g.update(kw)
    return g


def football(id, mins, home, away, spread, details, ou=44.5, hml=-150, aml=130, state="pre"):
    return {"id": id, "date": at(mins), "home": home, "away": away, "homeName": home, "awayName": away, "homeScore": 0, "awayScore": 0, "spread": spread,
            "spreadDetails": details, "overUnder": ou, "homeML": hml, "awayML": aml, "state": state}


def euro(id, mins, ml=(2.05, 1.74), ou=5.5, pl=None, state="pre"):
    o = {"ml": {"home": ml[0], "away": ml[1]}, "ou": [{"line": 4.5, "over": 1.3, "under": 3.3}, {"line": 5.5, "over": 2.0, "under": 1.74}, {"line": 6.5, "over": 3.0, "under": 1.3}],
         "pl": pl if pl is not None else {"+1.5": {"home": 1.38, "away": 2.85}, "-1.5": {"home": 2.85, "away": 1.38}}, "fmt": "decimal", "at": L.iso(NOW - 3 * MIN)}
    g = {"id": id, "date": at(mins), "home": "idH", "homeName": "Assat", "away": "idA", "awayName": "JYP", "state": state, "homeScore": None, "awayScore": None, "odds": o}
    if ou is not None:
        g["ou"] = ou
    return g


def soccer(id, mins, status="pre", **kw):
    g = {"id": id, "home": "Coventry City", "away": "Ipswich Town", "hAbbr": "COV", "aAbbr": "IPS", "hScore": 0, "aScore": 0, "status": status, "clock": "0'",
         "date": at(mins), "ou": 2.5, "hML": 140, "aML": 195, "dML": 245}
    g.update(kw)
    return g


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.docs = os.path.join(self.tmp.name, "docs")
        os.makedirs(self.docs)
        self.out = os.path.join(self.tmp.name, "data", "closing_lines.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, obj):
        with open(os.path.join(self.docs, name), "w") as f:
            json.dump(obj, f)

    def put_games(self, nba_games=None, nhl_games=None, cfb=None, nfl=None, euro_games=None, soccer_leagues=None, tomorrow=None):
        if nba_games is not None:
            self.put("nba_schedule.json", {"games": nba_games})
        if nhl_games is not None:
            self.put("nhl_schedule.json", {"games": nhl_games})
        if cfb is not None:
            self.put("cfb_schedule.json", {"weeks": {"Week 1": cfb}})
        if nfl is not None:
            self.put("nfl_schedule.json", {"weeks": {"Week 1": nfl}})
        if euro_games is not None:
            self.put("liiga_schedule.json", {"games": euro_games})
        if soccer_leagues is not None:
            self.put("soccer_schedule.json", {"leagues": soccer_leagues})
        if tomorrow is not None:
            self.put("soccer_schedule_tomorrow.json", {"leagues": tomorrow})

    def run_at(self, now=NOW, **kw):
        return L.run(now, self.docs, self.out, **kw)

    def records(self):
        return L.load_records(self.out)

    def rec(self, sport, id, league=None):
        return self.records()[(sport, league or sport, id)]


class SpreadOrientation(Base):
    def test_nba_spread_is_the_home_handicap_with_spreadfav(self):
        self.put_games(nba_games=[nba("1", 30), nba("2", 40, home="CHI", away="NY", spread=8.5, fav="NY"), nba("3", 50, spread=0, fav=None)])
        self.run_at()
        a = self.rec("nba", "1")["spread"]
        self.assertEqual((a["fav"], a["favSide"], a["line"]), ("POR", "home", -5.5))
        self.assertEqual((a["homePrice"], a["awayPrice"], a["fmt"]), (-105, -115, "american"))
        b = self.rec("nba", "2")["spread"]
        self.assertEqual((b["fav"], b["favSide"], b["line"]), ("NY", "away", 8.5))            # home is the +8.5 underdog
        c = self.rec("nba", "3")["spread"]
        self.assertEqual((c["fav"], c["line"]), (None, 0))                                      # pick'em
        r = self.rec("nba", "1")
        self.assertEqual(r["total"], {"line": 224.5, "over": -112, "under": -108, "fmt": "american"})
        self.assertEqual(r["ml"], {"home": -217, "away": 180, "fmt": "american"})
        self.assertEqual(r["oddsAt"], L.iso(NOW - 5 * MIN))

    def test_nba_favourite_decides_the_sign_not_the_file_sign(self):
        # a file that stored the FAVOURITE's handicap (negative) while the favourite is the away side must not read as a home favourite
        self.put_games(nba_games=[nba("1", 30, home="CHI", away="NY", spread=-8.5, fav="NY")])
        self.run_at()
        s = self.rec("nba", "1")["spread"]
        self.assertEqual((s["favSide"], s["line"]), ("away", 8.5))

    def test_nfl_cfb_spread_details_and_home_handicap(self):
        self.put_games(nfl=[football("n1", 30, "JAX", "PIT", -7.0, "JAX -7", 42.5, -317, 257),
                            football("n2", 31, "BUF", "KC", 2.5, "KC -2.5", 47.5),
                            football("n3", 32, "DEN", "LV", None, "DEN -3", 40.5)],
                       cfb=[football("c1", 33, "ARMY", "NAVY", -1.5, "ARMY -1.5", 40.5, None, None), football("c2", 34, "OSU", "MICH", 0, "EVEN", 50.5, None, None)])
        self.run_at()
        n1, n2, n3 = (self.rec("nfl", i)["spread"] for i in ("n1", "n2", "n3"))
        self.assertEqual((n1["fav"], n1["favSide"], n1["line"]), ("JAX", "home", -7))
        self.assertEqual((n2["fav"], n2["favSide"], n2["line"]), ("KC", "away", 2.5))           # spread is the HOME handicap: +2.5
        self.assertEqual((n3["fav"], n3["line"]), ("DEN", -3))                                  # no spread value: magnitude from the details string
        self.assertEqual(self.rec("nfl", "n1")["total"], {"line": 42.5})
        self.assertEqual(self.rec("nfl", "n1")["ml"], {"home": -317, "away": 257, "fmt": "american"})
        c1, c2 = self.rec("cfb", "c1"), self.rec("cfb", "c2")
        self.assertEqual((c1["spread"]["fav"], c1["spread"]["line"]), ("ARMY", -1.5))
        self.assertNotIn("ml", c1)                                                              # nulls are omitted, not stored
        self.assertEqual(c2["spread"]["line"], 0)

    def test_nhl_puck_line_sign_comes_from_the_moneylines(self):
        self.put_games(nhl_games=[nhl("h1", 30), nhl("h2", 40, home="BOS", away="COL", hml=100, aml=-120, spread=1.5),
                                  nhl("h3", 50, home="SEA", away="DAL", hml=160, aml=-192, spread=-1.5)])        # file sign disagrees with the moneylines
        self.run_at()
        a, b, c = (self.rec("nhl", i) for i in ("h1", "h2", "h3"))
        self.assertEqual((a["spread"]["fav"], a["spread"]["line"]), ("UTA", -1.5))
        self.assertEqual((a["spread"]["homePrice"], a["spread"]["awayPrice"], a["spread"]["fmt"]), (2.8, 1.445, "decimal"))   # the "-1.5" pl row
        self.assertEqual((b["spread"]["fav"], b["spread"]["favSide"], b["spread"]["line"]), ("COL", "away", 1.5))
        self.assertEqual((c["spread"]["fav"], c["spread"]["line"]), ("DAL", 1.5))
        self.assertEqual(a["total"], {"line": 6.5, "over": 110, "under": -130, "fmt": "american"})
        self.assertEqual(a["ml"], {"home": -135, "away": 114, "fmt": "american"})

    def test_nhl_decimal_only_game_falls_back_to_the_odds_object(self):
        g = nhl("h1", 30, hml=None, aml=None, spread=None, overUnder=None, ouOver=None, ouUnder=None)
        self.put_games(nhl_games=[g])
        self.run_at()
        r = self.rec("nhl", "h1")
        self.assertEqual(r["ml"], {"home": 1.74, "away": 2.14, "fmt": "decimal"})
        self.assertEqual(r["total"], {"line": 6.5, "over": 2.07, "under": 1.79, "fmt": "decimal"})    # the row whose prices are closest to level
        self.assertNotIn("spread", r)

    def test_euro_hockey_decimal_shapes(self):
        self.put_games(euro_games=[euro("e1", 30), euro("e2", 40, ml=(1.5, 2.4), ou=None, pl={"-1.5": {"home": 2.45, "away": 1.52}}), euro("e3", 50, ml=(2.4, 1.5))])
        self.run_at()
        r = self.rec("euhockey", "e1", "liiga")
        self.assertEqual((r["home"], r["away"]), ("Assat", "JYP"))
        self.assertEqual(r["ml"], {"home": 2.05, "away": 1.74, "fmt": "decimal"})
        self.assertEqual(r["total"], {"line": 5.5, "over": 2, "under": 1.74, "fmt": "decimal"})
        self.assertEqual((r["spread"]["fav"], r["spread"]["line"], r["spread"]["homePrice"]), ("JYP", 1.5, 1.38))     # away is the favourite: home key +1.5
        r2 = self.rec("euhockey", "e2", "liiga")
        self.assertEqual((r2["spread"]["fav"], r2["spread"]["line"], r2["spread"]["homePrice"]), ("Assat", -1.5, 2.45))
        self.assertEqual(r2["total"]["line"], 5.5)                                                                       # no top-level ou: closest-to-level row
        self.assertEqual(self.rec("euhockey", "e3", "liiga")["spread"]["line"], 1.5)

    def test_euro_game_without_odds_is_not_logged(self):
        self.put_games(euro_games=[{"id": "x", "date": at(30), "home": "a", "homeName": "A", "away": "b", "awayName": "B", "state": "pre", "ou": None}])
        self.run_at()
        self.assertEqual(self.records(), {})

    def test_soccer_total_and_three_way_moneyline(self):
        self.put_games(soccer_leagues={"pl": [soccer("s1", 30)], "liga": [], "cl": []}, tomorrow={"pl": [soccer("s1", 30, ou=9.5), soccer("s2", 90, hML=-170, aML=425, dML=350)]})
        self.run_at()
        r = self.rec("soccer", "s1", "pl")
        self.assertEqual(r["ml"], {"home": 140, "away": 195, "draw": 245, "fmt": "american"})
        self.assertEqual(r["total"], {"line": 2.5})
        self.assertNotIn("spread", r)
        self.assertEqual((r["home"], r["away"]), ("Coventry City", "Ipswich Town"))
        self.assertEqual(self.rec("soccer", "s2", "pl")["ml"]["home"], -170)
        self.assertEqual(len(self.records()), 2)                                                                          # the duplicate id across today/tomorrow is one record, first file wins


class WindowAndSnapshots(Base):
    def test_120_minute_window(self):
        self.put_games(nba_games=[nba("in119", 119), nba("in120", 120), nba("out121", 121), nba("out600", 600), nba("soon", 1)])
        self.run_at()
        self.assertEqual(sorted(r["id"] for r in self.records().values()), ["in119", "in120", "soon"])

    def test_latest_snapshot_wins_before_kickoff(self):
        self.put_games(nba_games=[nba("1", 100)])
        self.run_at(NOW)
        self.put_games(nba_games=[nba("1", 100, spread=-6.5, oddsAt=L.iso(NOW + 29 * MIN))])
        s = self.run_at(NOW + 30 * MIN)
        self.assertEqual((s["added"], s["replaced"]), (0, 1))
        r = self.rec("nba", "1")
        self.assertEqual(r["spread"]["line"], -6.5)
        self.assertEqual(r["loggedAt"], L.iso(NOW + 30 * MIN))
        self.assertEqual(len(self.records()), 1)

    def test_no_overwrite_after_kickoff(self):
        self.put_games(nba_games=[nba("1", 40)])
        self.run_at(NOW + 5 * MIN)
        before = self.rec("nba", "1")
        # the game is live and the file now carries an in-play line
        self.put_games(nba_games=[nba("1", 40, spread=-12.5, state="in", oddsAt=L.iso(NOW + 60 * MIN))])
        s = self.run_at(NOW + 70 * MIN)
        self.assertEqual((s["added"], s["replaced"], s["late"]), (0, 0, 0))
        self.assertEqual(self.rec("nba", "1")["spread"], before["spread"])
        # still 'pre' in the file but past its start time: also frozen
        self.put_games(nba_games=[nba("1", 40, spread=-9.5)])
        self.run_at(NOW + 45 * MIN)
        self.assertEqual(self.rec("nba", "1")["spread"], before["spread"])

    def test_a_rescheduled_game_that_has_not_started_can_be_updated(self):
        self.put_games(nba_games=[nba("1", 30)])
        self.run_at()
        self.put_games(nba_games=[nba("1", 60 * 24 + 30, spread=-3.5)])                 # moved to tomorrow, still 'pre'
        self.run_at(NOW + 90 * MIN)                                                      # the old start has passed, the new one is a day away: outside the window, record stays
        self.assertEqual(self.rec("nba", "1")["spread"]["line"], -5.5)
        self.put_games(nba_games=[nba("1", 100 + 90, spread=-3.5)])                      # now 100 minutes away
        self.run_at(NOW + 90 * MIN)
        r = self.rec("nba", "1")
        self.assertEqual(r["spread"]["line"], -3.5)
        self.assertEqual(r["startMs"], NOW + 190 * MIN)

    def test_a_line_that_disappears_never_wipes_the_record(self):
        self.put_games(nba_games=[nba("1", 100)])
        self.run_at()
        g = nba("1", 100, spread=None, fav=None, homeML=None, awayML=None, overUnder=None, ou=None, ouOver=None, ouUnder=None, spreadHomeOdds=None, spreadAwayOdds=None)
        self.put_games(nba_games=[g])
        self.run_at(NOW + 30 * MIN)
        self.assertEqual(self.rec("nba", "1")["spread"]["line"], -5.5)

    def test_idempotent_and_deterministic(self):
        self.put_games(nba_games=[nba("b", 50), nba("a", 50, home="CHI", away="NY", spread=8.5, fav="NY"), nba("c", 10)], euro_games=[euro("e1", 20)],
                       soccer_leagues={"pl": [soccer("s1", 5)]})
        self.run_at()
        first = Path(self.out).read_bytes()
        s = self.run_at(NOW)
        self.assertFalse(s["changed"])
        self.assertEqual(Path(self.out).read_bytes(), first)
        s = self.run_at(NOW + 7 * MIN)                                                   # a later run with unchanged files: nothing is rewritten, loggedAt keeps its value
        self.assertFalse(s["changed"])
        self.assertEqual(Path(self.out).read_bytes(), first)
        keys = [(json.loads(x)["startMs"], json.loads(x)["id"]) for x in first.decode().splitlines()]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual([k[1] for k in keys], ["s1", "c", "e1", "a", "b"])              # startMs then id
        # a second ordering of the same files gives the same bytes
        os.remove(self.out)
        self.put_games(nba_games=[nba("c", 10), nba("a", 50, home="CHI", away="NY", spread=8.5, fav="NY"), nba("b", 50)])
        self.run_at()
        self.assertEqual(Path(self.out).read_bytes(), first)

    def test_dry_run_writes_nothing(self):
        self.put_games(nba_games=[nba("1", 30)])
        s = self.run_at(dry_run=True)
        self.assertEqual(s["added"], 1)
        self.assertFalse(os.path.exists(self.out))

    def test_prune_after_400_days(self):
        old = {"sport": "nba", "league": "nba", "id": "old", "startMs": NOW - 401 * 86400000, "home": "A", "away": "B", "spread": {"line": -1}}
        keep = {"sport": "nba", "league": "nba", "id": "keep", "startMs": NOW - 399 * 86400000, "home": "A", "away": "B", "spread": {"line": -1}}
        os.makedirs(os.path.dirname(self.out))
        Path(self.out).write_text(json.dumps(old) + "\n" + json.dumps(keep) + "\n")
        self.put_games(nba_games=[])
        s = self.run_at()
        self.assertEqual(s["pruned"], 1)
        self.assertEqual([r["id"] for r in self.records().values()], ["keep"])


class LateAndFinal(Base):
    def test_game_that_just_went_live_without_a_record_is_logged_flagged(self):
        self.put_games(nba_games=[nba("1", -20, state="in", oddsAt=None)])
        s = self.run_at()
        self.assertEqual(s["late"], 1)
        self.assertTrue(self.rec("nba", "1")["late"])

    def test_a_pre_start_odds_stamp_makes_a_late_read_a_normal_record(self):
        self.put_games(nba_games=[nba("1", -20, state="in", oddsAt=L.iso(NOW - 40 * MIN))])
        self.run_at()
        self.assertNotIn("late", self.rec("nba", "1"))

    def test_old_games_are_never_backfilled(self):
        self.put_games(nba_games=[nba("old", -60 * 7, state="post", homeScore=100, awayScore=90), nba("fin", -60 * 3, state="post", homeScore=100, awayScore=90)],
                       nhl_games=[nhl("nh", -60 * 24, state="post")])
        self.run_at()
        self.assertEqual([r["id"] for r in self.records().values()], ["fin"])

    def test_finished_game_without_lines_is_not_logged(self):
        self.put_games(nba_games=[nba("1", -30, state="post", homeScore=100, awayScore=90, spread=None, fav=None, homeML=None, awayML=None, overUnder=None, ou=None,
                                      ouOver=None, ouUnder=None, spreadHomeOdds=None, spreadAwayOdds=None)])
        self.run_at()
        self.assertEqual(self.records(), {})

    def test_final_score_is_attached_once_and_the_line_is_not_touched(self):
        self.put_games(nba_games=[nba("1", 30)])
        self.run_at()
        line = self.rec("nba", "1")["spread"]
        self.put_games(nba_games=[nba("1", 30, state="post", homeScore=110, awayScore=100, spread=None, fav=None)])
        s = self.run_at(NOW + 200 * MIN)
        self.assertEqual(s["finalised"], 1)
        r = self.rec("nba", "1")
        self.assertEqual((r["final"], r["spread"]), ({"home": 110, "away": 100}, line))
        self.put_games(nba_games=[nba("1", 30, state="post", homeScore=1, awayScore=2)])
        self.assertEqual(self.run_at(NOW + 300 * MIN)["finalised"], 0)
        self.assertEqual(self.rec("nba", "1")["final"], {"home": 110, "away": 100})


class Tolerance(Base):
    def test_missing_files_bad_json_and_junk_games(self):
        with open(os.path.join(self.docs, "nhl_schedule.json"), "w") as f:
            f.write("{not json")
        self.put("cfb_schedule.json", {"weeks": {"Week 1": [None, "x", {"id": None}, {"id": "5", "date": "garbage", "home": "A", "away": "B", "state": "pre", "spread": -3}]}})
        self.put("nfl_schedule.json", ["not", "a", "dict"])
        self.put_games(nba_games=[nba("tbd", 30, home="TBD", away="TBD"), nba("ok", 30), {"id": "bad", "date": at(30), "home": "A", "away": "B", "state": "pre", "spread": "x", "overUnder": "y"}])
        s = self.run_at()
        self.assertEqual(s["added"], 1)
        self.assertEqual([r["id"] for r in self.records().values()], ["ok"])

    def test_nothing_at_all_is_fine(self):
        self.assertEqual(self.run_at()["records"], 0)
        self.assertFalse(os.path.exists(self.out))

    def test_corrupt_lines_in_the_log_are_skipped(self):
        os.makedirs(os.path.dirname(self.out))
        Path(self.out).write_text('garbage\n\n{"id":"1"}\n' + json.dumps({"sport": "nba", "league": "nba", "id": "9", "startMs": NOW + 10 * MIN, "home": "A", "away": "B"}) + "\n")
        self.put_games(nba_games=[nba("1", 30)])
        self.run_at()
        self.assertEqual(sorted(r["id"] for r in self.records().values()), ["1", "9"])

    def test_main_prints_a_summary_and_exits_zero(self):
        self.put_games(nba_games=[nba("1", 30)])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = L.main(["--now", "2026-12-02T00:00Z", "--docs-dir", self.docs, "--out", self.out])
        self.assertEqual(rc, 0)
        self.assertIn("1 added", buf.getvalue())


class JoinHelper(Base):
    def test_join_uses_final_from_the_record_or_the_schedule_file(self):
        self.put_games(nba_games=[nba("1", 30), nba("2", 40, home="CHI", away="NY", spread=8.5, fav="NY")], nhl_games=[nhl("h1", 50)],
                       soccer_leagues={"pl": [soccer("s1", 20)]})
        self.run_at()
        # game 1 finished and still in the file; game 2 finished and carries final on the record; h1 not finished; s1 finished then rotated out of the file
        self.put_games(nba_games=[nba("1", 30, state="post", homeScore=110, awayScore=100)], soccer_leagues={"pl": []})
        self.run_at(NOW + 25 * MIN)                                                      # soccer game (start +20) is now started, so no 'final' is possible without the game in the file
        recs = self.records()
        recs[("nba", "nba", "2")]["final"] = {"home": 99, "away": 105}
        rows = J.join_rows(recs, J.finished_index(self.docs))
        by = {r["id"]: r for r in rows}
        self.assertEqual(sorted(by), ["1", "2"])
        r1 = by["1"]
        self.assertEqual((r1["finalHome"], r1["finalAway"], r1["homeMargin"], r1["totalPoints"]), (110, 100, 10, 210))
        self.assertEqual((r1["spreadFav"], r1["spreadLine"], r1["totalLine"], r1["mlHome"], r1["mlAway"]), ("POR", -5.5, 224.5, -217, 180))
        self.assertEqual((r1["homeCoverMargin"], r1["overMargin"]), (4.5, -14.5))        # home won by 10 giving 5.5: covered by 4.5; 210 vs 224.5: under
        r2 = by["2"]
        self.assertEqual((r2["spreadLine"], r2["homeCoverMargin"]), (8.5, 2.5))   # lost by 6 with +8.5: covered by 2.5
        self.assertEqual([r["id"] for r in rows], ["1", "2"])

    def test_join_row_for_soccer_has_the_draw_price(self):
        self.put_games(soccer_leagues={"pl": [soccer("s1", 20)]})
        self.run_at()
        recs = self.records()
        recs[("soccer", "pl", "s1")]["final"] = {"home": 2, "away": 2}
        row = J.join_rows(recs, {})[0]
        self.assertEqual((row["mlDraw"], row["spreadLine"], row["totalLine"], row["homeCoverMargin"], row["overMargin"]), (245, None, 2.5, None, 1.5))

    def test_no_late_and_sport_filters(self):
        self.put_games(nba_games=[nba("1", -20, state="in", oddsAt=None), nba("2", 30)])
        self.run_at()
        recs = self.records()
        for r in recs.values():
            r["final"] = {"home": 1, "away": 0}
        self.assertEqual(len(J.join_rows(recs, {})), 2)
        self.assertEqual([r["id"] for r in J.join_rows(recs, {}, include_late=False)], ["2"])
        self.assertEqual(J.join_rows(recs, {}, sport="nhl"), [])

    def test_summary_counts_and_missing_rates(self):
        self.put_games(nba_games=[nba("1", 30), nba("2", 40, spread=None, fav=None)], euro_games=[euro("e1", 20, ou=None, pl={})])
        self.run_at()
        recs = self.records()
        recs[("nba", "nba", "1")]["final"] = {"home": 100, "away": 90}
        rows = J.join_rows(recs, {})
        s = J.summary(recs, rows)
        n = s[("nba", "nba")]
        self.assertEqual((n["records"], n["finished"], n["pending"], n["noSpread"], n["noTotal"], n["noML"]), (2, 1, 1, 0.5, 0.0, 0.0))
        self.assertEqual(s[("euhockey", "liiga")]["noSpread"], 1.0)
        txt = J.format_summary(s)
        self.assertIn("nba", txt)
        self.assertIn("50%", txt)

    def test_cli_summary_and_rows(self):
        self.put_games(nba_games=[nba("1", 30)])
        self.run_at()
        buf = io.StringIO()
        with redirect_stdout(buf):
            J.main(["--summary", "--file", self.out, "--docs-dir", self.docs])
        self.assertIn("records", buf.getvalue())
        buf = io.StringIO()
        with redirect_stdout(buf):
            J.main(["--file", self.out, "--docs-dir", self.docs])
        self.assertEqual(buf.getvalue(), "")                                             # nothing finished yet
        empty = io.StringIO()
        with redirect_stdout(empty):
            J.main(["--summary", "--file", os.path.join(self.tmp.name, "none.jsonl"), "--docs-dir", self.docs])
        self.assertIn("no closing lines", empty.getvalue())


class RealFilesAndWiring(unittest.TestCase):
    def test_real_schedule_files_parse_without_error(self):
        games = list(L.iter_games(str(ROOT / "docs")))
        self.assertTrue(games)
        for g in games:
            self.assertIn(g["state"], ("pre", "in", "post"))
            for k in ("spread", "total", "ml"):
                self.assertTrue(g[k] is None or isinstance(g[k], dict))
            if g["spread"] and g["spread"]["line"] != 0:
                self.assertEqual(g["spread"]["favSide"], "home" if g["spread"]["line"] < 0 else "away")

    def test_live_tracker_workflow_runs_the_logger_before_the_publish_step_and_commits_the_file(self):
        text = (ROOT / ".github" / "workflows" / "live-tracker.yml").read_text()
        steps = re.sub(r"(?m)^\s*#.*$", "", text)
        self.assertIn("python3 scripts/log_closing_lines.py", steps)
        self.assertLess(steps.index("scripts/log_closing_lines.py"), steps.index("uses: ./.github/actions/publish"))
        pub = steps[steps.index("uses: ./.github/actions/publish"):]
        self.assertIn("data/closing_lines.jsonl", pub)
        self.assertIn("docs/live_data.json", pub)
        self.assertEqual(steps.count("uses: ./.github/actions/publish"), 1)             # still ends with ONE publish step
        # the logger step is fail-open: a logger bug must never stop the live scores from publishing
        i = steps.index("scripts/log_closing_lines.py")
        self.assertIn("continue-on-error: true", steps[steps.rindex("- name:", 0, i):i])

    def test_committed_log_is_valid_jsonl_in_order(self):
        recs = []
        p = ROOT / "data" / "closing_lines.jsonl"
        if p.exists():
            for line in p.read_text().splitlines():
                recs.append(json.loads(line))
        self.assertEqual(recs, sorted(recs, key=lambda r: (r["startMs"], str(r["id"]), str(r.get("league")))))
        self.assertEqual(len({(r["sport"], r["league"], r["id"]) for r in recs}), len(recs))


class Backfill(Base):
    """scripts/backfill_closing_lines.py: finished hockey games with a line and no record get one, marked backfilled, never touching a live record."""

    def games(self):
        return list(L.iter_games(self.docs))

    def test_finished_hockey_games_with_a_line_are_added_with_their_result(self):
        self.put_games(nhl_games=[nhl("n1", -3000, state="post", homeScore=4, awayScore=2), nhl("n2", 600)],
                       euro_games=[dict(euro("e1", -2000, state="post"), homeScore=3, awayScore=1)])
        recs = {}
        self.assertEqual(B.backfill(recs, self.games(), NOW), 2)
        n1 = recs[("nhl", "nhl", "n1")]
        self.assertTrue(n1["backfilled"]); self.assertEqual(n1["final"], {"home": 4, "away": 2})
        self.assertNotIn("oddsAt", n1); self.assertNotIn("late", n1)                    # never invent a timestamp
        self.assertEqual(n1["ml"], {"home": -135, "away": 114, "fmt": "american"})
        self.assertIn(("euhockey", "liiga", "e1"), recs)
        self.assertNotIn(("nhl", "nhl", "n2"), recs)                                      # an upcoming game is the live logger's job

    def test_other_sports_unscored_and_lineless_games_are_skipped(self):
        self.put_games(nba_games=[nba("b1", -3000, state="post", homeScore=100, awayScore=90)],
                       nhl_games=[nhl("n3", -3000, state="post", homeScore=None, awayScore=None),
                                  nhl("n4", -3000, state="post", homeScore=1, awayScore=0, hml=None, aml=None, spread=None, overUnder=None, ouOver=None, ouUnder=None, odds=None)])
        recs = {}
        self.assertEqual(B.backfill(recs, self.games(), NOW), 0)

    def test_an_existing_record_is_never_touched_and_a_rerun_adds_nothing(self):
        self.put_games(nhl_games=[nhl("n5", -3000, state="post", homeScore=2, awayScore=1)])
        live = {"sport": "nhl", "league": "nhl", "id": "n5", "date": at(-3000), "startMs": NOW - 3000 * MIN, "home": "UTA", "away": "WPG", "source": "nhl_schedule.json",
                "oddsAt": "2026-11-29T22:00:00Z", "ml": {"home": -150, "away": 125, "fmt": "american"}}
        recs = {("nhl", "nhl", "n5"): dict(live)}
        self.assertEqual(B.backfill(recs, self.games(), NOW), 0)
        self.assertEqual(recs[("nhl", "nhl", "n5")], live)
        fresh = {}
        self.assertEqual(B.backfill(fresh, self.games(), NOW), 1)
        self.assertEqual(B.backfill(fresh, self.games(), NOW), 0)                          # idempotent

    def test_cli_writes_the_logger_format_and_dry_run_writes_nothing(self):
        self.put_games(nhl_games=[nhl("n6", -3000, state="post", homeScore=3, awayScore=2), nhl("n7", -4000, state="post", homeScore=0, awayScore=1)])
        self.assertEqual(B.main(["--docs-dir", self.docs, "--out", self.out, "--dry-run"]), 0)
        self.assertFalse(os.path.exists(self.out))
        with redirect_stdout(io.StringIO()) as buf:
            B.main(["--docs-dir", self.docs, "--out", self.out])
        self.assertIn("2 record(s) added", buf.getvalue())
        recs = self.records()
        self.assertEqual(len(recs), 2)
        self.assertEqual(open(self.out).read(), L.serialize(recs))                         # same bytes the logger would write (sorted, compact)
        again = io.StringIO()
        with redirect_stdout(again):
            B.main(["--docs-dir", self.docs, "--out", self.out])
        self.assertIn("0 record(s) added", again.getvalue())
        self.assertEqual(open(self.out).read(), L.serialize(recs))


if __name__ == "__main__":
    unittest.main(verbosity=1)
