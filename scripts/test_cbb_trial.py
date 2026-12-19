#!/usr/bin/env python3
"""NCAAB trial run (owner 2026-12-14): recorded automatically, graded, and kept off the landing page and out of every email.
Fixtures only -- no network, no real ledger.  `node` is needed for the last class (the shared recommendation rules)."""
import json
import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import _cbb_trial as trial          # noqa: E402
import lock_timing                  # noqa: E402

NOW = datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc)     # 11:00 AM MT, 1:00 PM ET
CFG = {"seasonLabel": "2026-27", "model": {"version": "cbb-poss-1.0"}, "trial": {"enabled": True, "days": 10},
       "gates": {"collectBelow": 4, "experimentalBelow": 7, "reviewBelow": 10}}
TEAMS = {"teams": {"1": {"n": 11, "abbr": "HOM"}, "2": {"n": 12, "abbr": "AWY"}, "3": {"n": 5, "abbr": "NEW"}}}
ODDS = {"homeML": -150, "awayML": 130, "spread": -3.5, "spreadHomeOdds": -110, "spreadAwayOdds": -110, "total": 140.5, "overOdds": -110,
        "underOdds": -110, "at": "2026-12-15T17:55:00Z", "provider": "Draft Kings"}


def game(gid="g1", **kw):
    return {"id": gid, "date": "2026-12-16T00:00:00Z", "day": "2026-12-15", "state": "pre", "home": "1", "away": "2", "neutral": False,
            "odds": dict(ODDS), **kw}


def row(market, side, price=-110, **kw):
    return {"key": market + side, "market": market, "side": side, "line": {"ml": 0, "spread": -3.5, "total": 140.5}[market], "price": price,
            "p": .61, "ev": .05, "marketProb": .5, "grade": 1, **kw}


def engine(picks=(), leans=()):
    calls = []

    def run(cfg, teams, games):
        calls.append([g["id"] for g in games])
        return {g["id"]: {"picks": [dict(p) for p in picks], "leans": [dict(p) for p in leans]} for g in games}
    run.calls = calls
    return run


class Recording(unittest.TestCase):
    def test_a_lean_is_recorded_even_when_nothing_is_recommended_and_starts_the_ten_days(self):
        doc = trial.trial_update({}, [game()], TEAMS, CFG, NOW, engine(leans=[row("ml", "home", -150)]))
        self.assertEqual((doc["start"], doc["end"]), ("2026-12-15", "2026-12-24"))
        e = doc["games"]["g1"]
        self.assertEqual(e["picks"], {})
        self.assertEqual(e["leans"]["ml"]["price"], -150)
        self.assertNotIn("at", e["leans"]["ml"]["odds"])

    def test_the_first_price_stands_and_a_later_recommendation_is_added_beside_it(self):
        doc = trial.trial_update({}, [game()], TEAMS, CFG, NOW, engine(leans=[row("ml", "home", -150)]))
        later = engine(picks=[row("ml", "home", -135)], leans=[row("ml", "away", 115)])
        doc = trial.trial_update(doc, [game()], TEAMS, CFG, NOW, later)
        e = doc["games"]["g1"]
        self.assertEqual((e["leans"]["ml"]["side"], e["leans"]["ml"]["price"]), ("home", -150))
        self.assertEqual(e["picks"]["ml"]["price"], -135)

    def test_only_todays_unstarted_games_with_a_fresh_price_and_enough_games_are_priced(self):
        skip = [game("tomorrow", day="2026-12-16"), game("started", date="2026-12-15T17:00:00Z"), game("noodds", odds=None),
                game("carried", odds={**ODDS, "carried": True}), game("stale", odds={**ODDS, "at": "2026-12-15T12:00:00Z"}),
                game("off", status="STATUS_POSTPONED"), game("small", home="3"), game("unknown", home="99")]
        self.assertEqual([g["id"] for g, _ in trial.due({}, skip + [game("ok")], TEAMS, CFG, NOW)], ["ok"])

    def test_nothing_is_added_after_the_last_day_and_a_disabled_trial_records_nothing(self):
        run = engine(leans=[row("ml", "home")])
        doc = trial.trial_update({"start": "2026-12-01", "end": "2026-12-10"}, [game()], TEAMS, CFG, NOW, run)
        self.assertEqual((doc["games"], run.calls), ({}, []))
        doc = trial.trial_update({}, [game()], TEAMS, {**CFG, "trial": {"enabled": False}}, NOW, run)
        self.assertEqual((doc["start"], run.calls), (None, []))


class Grading(unittest.TestCase):
    def test_results_and_flat_stake_return(self):
        g = lambda market, side, line: trial.grade({"market": market, "side": side, "line": line}, 75, 70)
        self.assertEqual((g("ml", "home", 0), g("ml", "away", 0)), ("win", "loss"))
        self.assertEqual((g("spread", "home", -5), g("spread", "away", -5.5), g("spread", "home", -5.5)), ("push", "win", "loss"))
        self.assertEqual((g("total", "over", 144.5), g("total", "under", 144.5), g("total", "over", 145)), ("win", "loss", "push"))
        self.assertEqual([trial.profit("win", 150), trial.profit("win", -200), trial.profit("loss", -110), trial.profit("push", -110)],
                         [1.5, .5, -1.0, 0.0])

    def test_a_final_grades_both_lists_once_and_adds_closing_value(self):
        doc = trial.trial_update({}, [game()], TEAMS, CFG, NOW, engine(picks=[row("spread", "home")], leans=[row("ml", "home", -150)]))
        final = game(state="post", hs=80, **{"as": 70})
        asked = []

        def closing(gid):
            asked.append(gid)
            return {"homeML": -200, "awayML": 170, "spread": -5.5, "spreadHomeOdds": -110, "spreadAwayOdds": -110}
        for _ in range(2):
            doc = trial.trial_update(doc, [final], TEAMS, CFG, NOW + timedelta(days=1), engine(), closing)
        e = doc["games"]["g1"]
        self.assertEqual((e["final"], e["picks"]["spread"]["result"], e["leans"]["ml"]["result"]), ([80, 70], "win", "win"))
        self.assertGreater(e["leans"]["ml"]["clv"], 0)                    # took -150, closed -200
        self.assertEqual(e["picks"]["spread"]["linePts"], 2)              # took -3.5, closed -5.5
        self.assertEqual(asked, ["g1"])


class NotPublic(unittest.TestCase):
    PICK = {"id": "cbb1", "sport": "CBB", "league": "CBB", "betType": "ML", "betOn": "Duke", "hA": "Duke", "awA": "Kansas",
            "date": "2026-12-15", "outcome": "win"}

    def test_trial_leagues(self):
        self.assertTrue(lock_timing.is_trial(self.PICK))
        self.assertTrue(lock_timing.is_trial({"sport": "BASKETBALL", "league": "NCAAB"}))
        for p in ({"sport": "NBA"}, {"sport": "BASKETBALL"}, {"sport": "CFB"}, {"sport": "NCAAH"}, {}):
            self.assertFalse(lock_timing.is_trial(p), p)

    def test_landing_and_card_figures_never_see_an_ncaab_pick(self):
        import generate_social_cards as G
        nba = dict(self.PICK, id="nba1", sport="NBA", league="NBA")
        page = mock.Mock()
        page.evaluate.return_value = [self.PICK, nba]
        with mock.patch.object(G.lt, "load_index", return_value={}), mock.patch.object(G.lt, "summarize", return_value={"settled_unknown_timing_included": 0}):
            pf = G.public_filter(page)
        self.assertEqual(pf["ids"], ["cbb1"])
        self.assertEqual(pf["internal"], ["cbb1"])                        # the landing page files exclude exactly this list
        self.assertEqual([p["id"] for p in pf["rows"]], ["nba1"])

    def test_the_owner_results_email_leaves_ncaab_out(self):
        import auto_lock_settle as A
        page = mock.Mock()
        page.evaluate.return_value = [dict(self.PICK), dict(self.PICK, id="nba1", sport="NBA", league="NBA")]
        with mock.patch.object(A, "run_settle"), mock.patch.object(A.lock_timing, "load_index", return_value={}), \
                mock.patch.object(A, "send_settlement_email") as owner, mock.patch.object(A, "send_customer_settlement_emails") as customers:
            A.send_daily_settlement_digest(page, live=False)
        self.assertEqual([r["id"] for r in owner.call_args.args[0]], ["nba1"])
        self.assertEqual([r["id"] for r in customers.call_args.args[0]], ["nba1"])


@unittest.skipUnless(shutil.which("node"), "node is needed to run the simulator rules")
class SharedRules(unittest.TestCase):
    def assess(self, **kw):
        base = {"side": {"market": "ml", "side": "home", "betType": "ML", "line": 0, "price": -110, "other": -110},
                "gate": {"name": "evaluate", "n": 12}, "gates": {"collectBelow": 4}, "recommend": {"maxPriceAgeHours": 12, "maxModelMarketGap": .12}}
        js = ("const E=require(process.argv[1]);const x=JSON.parse(require('fs').readFileSync(0,'utf8'));"
              "const final={};final[70*E.KEY+60]=60;final[60*E.KEY+70]=40;x.dist={final,trials:100};console.log(JSON.stringify(E.assess(x)))")
        out = subprocess.run(["node", "-e", js, str(HERE.parent / "docs" / "cbb_engine.js")], input=json.dumps({**base, **kw}),
                             capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_a_close_market_edge_is_graded_and_the_blocks_apply(self):
        r = self.assess()
        self.assertEqual((round(r["p"], 2), r["grade"], r["why"]), (.6, 1, []))
        self.assertIn("older than", " ".join(self.assess(ageHours=13)["why"]))
        self.assertIn("flips under", " ".join(self.assess(flips=["Slower pace"])["why"]))
        self.assertIn("from the market", " ".join(self.assess(gate={"name": "review", "n": 8})["why"]))   # half the gap before 10 games


if __name__ == "__main__":
    unittest.main(verbosity=2)
