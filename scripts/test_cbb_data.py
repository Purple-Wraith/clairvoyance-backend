#!/usr/bin/env python3
"""NCAAB data rules: one season only, no future information, eligibility and gates, honest missing values, quarantine, idempotent
syncs, frozen projections.  Offline, fixtures only.

    python3 scripts/test_cbb_data.py
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_cbb                                                                                    # noqa: E402
from _cbb_build import teams_doc                                                                    # noqa: E402
from _cbb_common import covered_team_ids, eligibility, load_config, sample_gate, season_ok         # noqa: E402
from _cbb_fixtures import CONF, PBP_LEAGUE, box, game, season                                      # noqa: E402
from _cbb_keyed import match_game, parse_cbbd_box, parse_event                                     # noqa: E402
from _cbb_pbp import PBP_COLUMNS, analyze, zone_of                                                  # noqa: E402
from _cbb_ratings import aggregate, build_games, rates, team_splits                                # noqa: E402
from _cbb_sources import american, parse_linescores, parse_odds                                    # noqa: E402

CFG = load_config()
CUT = "2026-11-20"


def doc_of(schedule, boxes, before=CUT):
    return teams_doc(build_games(schedule, boxes, season_ok, CFG), CFG, PBP_LEAGUE, before_day=before)


class SeasonAndLeakage(unittest.TestCase):
    def setUp(self):
        self.schedule, self.boxes = season()
        self.base = doc_of(self.schedule, self.boxes)

    def unchanged(self, extra, boxes=None):
        self.assertEqual(json.dumps(doc_of(self.schedule + extra, {**self.boxes, **(boxes or {})}), sort_keys=True), json.dumps(self.base, sort_keys=True))

    def test_future_games_cannot_change_a_past_prediction(self):
        g = game(9001, "2026-12-30", "1", "2", 120, 40)
        self.unchanged([g], {("9001", "1"): box(120, __import__("random").Random(1)), ("9001", "2"): box(40, __import__("random").Random(2))})

    def test_prior_season_preseason_and_exhibition_records_are_ignored(self):
        import random
        for i, g in enumerate((game(9002, "2026-11-10", "1", "2", 130, 30, season="2026"),        # last season, right date
                               game(9003, "2026-03-10", "1", "2", 130, 30),                          # right label, wrong date
                               game(9004, "2026-11-10", "1", "2", 130, 30, season_type="1"),         # preseason
                               game(9005, "2026-11-10", "1", "2", 130, 30, note="Exhibition"),
                               game(9006, "2026-11-10", "1", "7", 130, 30))):                        # opponent outside Division I
            self.unchanged([g], {(g["id"], g["home"]["id"]): box(130, random.Random(i)), (g["id"], g["away"]["id"]): box(30, random.Random(i + 9))})

    def test_season_guard_needs_both_the_label_and_the_date(self):
        self.assertTrue(season_ok(game(1, "2026-11-05", "1", "2", 70, 60), CFG))
        self.assertTrue(season_ok(game(1, "2027-03-20", "1", "2", 70, 60, season_type="3"), CFG))
        self.assertFalse(season_ok(game(1, "2027-11-05", "1", "2", 70, 60), CFG))
        self.assertFalse(season_ok(game(1, "2026-11-05", "1", "2", 70, 60, season="2028"), CFG))

    def test_postponed_cancelled_and_tied_rows_never_count(self):
        self.assertEqual(len(build_games(self.schedule + [game(9100, "2026-11-10", "1", "2", status="STATUS_POSTPONED"),
                                                          game(9101, "2026-11-10", "1", "2", 70, 70)], self.boxes, season_ok, CFG)),
                         len(build_games(self.schedule, self.boxes, season_ok, CFG)))

    def test_duplicate_rows_count_once(self):
        self.assertEqual(json.dumps(doc_of(self.schedule + self.schedule, self.boxes), sort_keys=True), json.dumps(self.base, sort_keys=True))


class Eligibility(unittest.TestCase):
    def test_covered_uncovered_skipped(self):
        covered = covered_team_ids([game(1, "2026-11-05", "1", "8"), game(2, "2026-11-05", "8", "9")], CFG)
        self.assertEqual(covered, {"1"})
        self.assertEqual(eligibility(game(1, "2026-11-05", "1", "2"), {"1", "2"}), "full")
        self.assertEqual(eligibility(game(1, "2026-11-05", "1", "8"), covered), "partial")
        self.assertEqual(eligibility(game(2, "2026-11-05", "8", "9"), covered), "skip")

    def test_tournament_field_is_covered_for_the_tournament(self):
        g = game(3, "2027-03-19", "8", "9", tournament="22", season_type="3")
        self.assertEqual(covered_team_ids([g], CFG), {"8", "9"})
        tbd = copy.deepcopy(g)
        tbd["home"]["id"] = "-1"
        self.assertEqual(covered_team_ids([tbd], CFG), {"9"})
        off = {**CFG, "tournament": {**CFG["tournament"], "includeAllParticipants": False}}
        self.assertEqual(covered_team_ids([g], off), set())

    def test_gates_use_the_smaller_sample(self):
        self.assertEqual([sample_gate(n, 30, CFG) for n in (0, 3, 4, 6, 7, 9, 10)],
                         ["collect", "collect", "experimental", "experimental", "review", "review", "evaluate"])


class Features(unittest.TestCase):
    def test_rates_come_from_summed_counts_and_guard_zero(self):
        own = {"fgm": 20, "fga": 50, "fg3m": 5, "fg3a": 20, "ftm": 8, "fta": 10, "orb": 10, "drb": 22, "tov": 12, "pts": 53}
        opp = {**own, "drb": 30, "orb": 8}
        r = rates(own, opp, 70)
        self.assertAlmostEqual(r["efg"], (20 + 2.5) / 50)
        self.assertAlmostEqual(r["ftr"], 10 / 50)
        self.assertAlmostEqual(r["orb"], 10 / (10 + 30))
        self.assertAlmostEqual(r["tov"], round(12 / (50 + 0.475 * 10 + 12), 4))
        zero = dict.fromkeys(own, 0)
        self.assertTrue(all(v is None for v in rates(zero, zero, 0).values()))

    def test_neutral_games_are_their_own_split_and_missing_box_is_not_zero(self):
        schedule, boxes = season(rounds=1)
        schedule[0]["neutral"] = True
        games = build_games(schedule, boxes, season_ok, CFG)
        tid = schedule[0]["home"]["id"]
        sp = team_splits(games, tid)
        self.assertEqual(sp["neutral"]["n"], 1)
        self.assertEqual(sp["season"]["n"], sp.get("home", {}).get("n", 0) + sp.get("away", {}).get("n", 0) + 1)
        no_box = {k: v for k, v in boxes.items() if k != (schedule[0]["id"], tid)}
        without = team_splits(build_games(schedule, no_box, season_ok, CFG), tid)["season"]
        self.assertEqual((without["n"], without["boxed"]), (sp["season"]["n"], sp["season"]["boxed"] - 1))
        self.assertIsNone(aggregate([]))

    def test_box_that_disagrees_with_the_score_is_quarantined(self):
        schedule, boxes = season(rounds=1)
        key = (schedule[0]["id"], schedule[0]["home"]["id"])
        boxes[key] = {**boxes[key], "pts": boxes[key]["pts"] + 9}
        row = next(g for g in build_games(schedule, boxes, season_ok, CFG) if g["id"] == schedule[0]["id"])
        self.assertEqual(row["quarantined"], ["home"])
        self.assertIsNone(row["poss"])

    def test_parsers_keep_unknown_as_unknown(self):
        self.assertIsNone(american("OFF"))
        self.assertEqual(american("EVEN"), 100)
        self.assertEqual(parse_linescores("[{'value': 30.0, 'period': 2.0}\n {'value': 41.0, 'period': 1.0}]"), [41, 30])
        self.assertEqual(parse_linescores(None), [])
        o = parse_odds({"spread": -3.5}, "close")
        self.assertIsNone(o["homeML"])
        self.assertIsNone(o["total"])
        self.assertIsNone(parse_cbbd_box({"teamStats": {"fieldGoals": {"made": 20}}}))

    def test_events_are_matched_only_when_unambiguous(self):
        games = [{"id": "a", "date": "2026-11-20T23:00:00Z", "home": "1", "away": "2"}]
        names = {"1": {"Alder", "Alder Owls"}, "2": {"Birch", "Birch Owls"}}
        self.assertEqual(match_game("Alder Owls", "Birch Owls", "2026-11-20T23:30:00Z", games, names)["id"], "a")
        self.assertIsNone(match_game("Birch Owls", "Alder Owls", "2026-11-20T23:30:00Z", games, names))
        self.assertIsNone(match_game("Alder Owls", "Birch Owls", "2026-11-21T23:00:00Z", games, names))
        self.assertIsNone(match_game("Alder Owls", "Birch Owls", "2026-11-20T23:00:00Z", games + [{**games[0], "id": "b"}], names))
        ev = {"home_team": "Alder Owls", "away_team": "Birch Owls", "bookmakers": [{"key": "draftkings", "title": "DraftKings", "markets": [
            {"key": "spreads", "outcomes": [{"name": "Alder Owls", "price": -110, "point": -4.5}, {"name": "Birch Owls", "price": -110, "point": 4.5}]}]}]}
        o = parse_event(ev, "2026-11-20T12:00:00Z")
        self.assertEqual((o["spread"], o["homeML"], o["total"]), (-4.5, None, None))


def pbp_row(**kw):
    row = dict.fromkeys(PBP_COLUMNS)
    row.update(game_id="1", period_number=1, clock_minutes=19, clock_seconds=0, home_team_id=1, away_team_id=2, is_field_goal=False,
               is_made_shot=False, is_substitution=False, is_turnover=False, is_free_throw=False, scoring_play=False, score_value=0,
               is_second_chance_possession=False, is_transition=False, is_rebound=False, is_offensive_rebound=False, is_intentional_foul=False)
    row.update(kw)
    return row


def columns(rows):
    return {k: [r[k] for r in rows] for k in PBP_COLUMNS}


class PlayByPlay(unittest.TestCase):
    def test_odds_and_win_probability_columns_are_never_read(self):
        self.assertFalse([c for c in PBP_COLUMNS if any(w in c for w in ("spread", "prob", "odds", "wp_", "over_under", "line"))])

    def test_missing_coordinates_and_broken_lineups_are_reported_not_invented(self):
        rows = []
        for n in range(1, 41):
            tid = 1 if n % 2 else 2
            rows.append(pbp_row(game_play_number=n, clock_minutes=19 - n // 3, team_id=tid, offense_team_id=tid, possession_number=n, is_field_goal=True,
                                is_made_shot=n % 3 == 0, points_attempted=2, shot_distance=None, coordinate_x=None, score_value=2 if n % 3 == 0 else 0,
                                scoring_play=n % 3 == 0, seconds_into_possession=14))
        res = analyze(columns(rows), {"1"}, starters={})
        self.assertEqual(res["coverage"]["shotsLocated"], 0)
        self.assertEqual(res["coverage"]["lineupPossessions"], 0)
        self.assertFalse(any(res["stints"].values()))
        self.assertIsNone(zone_of(None, 2, None))

    def test_only_requested_games_are_used(self):
        res = analyze(columns([pbp_row(game_play_number=1, team_id=1, offense_team_id=1, possession_number=1)]), {"other"})
        self.assertEqual(res["coverage"]["games"], 0)


class SyncAndFrozenLog(unittest.TestCase):
    def cache(self, root: Path, schedule, boxes):
        cache = root / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "mbb_schedule_2027.csv").write_text("x")
        (cache / "team_box_2027.csv").write_text("x")
        return cache

    def run_sync(self, root, schedule, boxes, live):
        cache = self.cache(root, schedule, boxes)
        with mock.patch.object(fetch_cbb, "load_schedule", lambda p: copy.deepcopy(schedule)), \
             mock.patch.object(fetch_cbb, "load_team_box", lambda p: dict(boxes)), \
             mock.patch.object(fetch_cbb, "fetch_upcoming", lambda *a, **k: (copy.deepcopy(live), [])), \
             mock.patch.object(fetch_cbb, "node_engine", lambda cfg, teams, games: {g["id"]: {"pHome": .6, "margin": 3, "total": 140, "hash": "h"} for g in games}):
            rc = fetch_cbb.main(["--out-dir", str(root / "out"), "--cache", str(cache), "--no-download", "--no-pbp"],
                                now=datetime(2026, 12, 1, 18, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        return {n: json.loads((root / "out" / n).read_text()) for n in ("cbb_schedule.json", "cbb_teams.json", "cbb_shadow.json")}

    def test_repeat_sync_is_idempotent_and_first_price_and_projection_never_move(self):
        schedule, boxes = season()
        odds = {"homeML": -150, "awayML": 130, "spread": -3.5, "spreadHomeOdds": -110, "spreadAwayOdds": -110, "total": 141.5, "overOdds": -110,
                "underOdds": -110, "provider": "Book", "at": "2026-12-01T12:00:00Z", "open": {}}
        live = [{**game(7000, "2026-12-01", "1", "3"), "date": "2026-12-02T01:00:00Z", "odds": odds}]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            one = self.run_sync(root, schedule, boxes, live)
            two = self.run_sync(root, schedule, boxes, live)
            self.assertEqual(one["cbb_schedule.json"]["games"], two["cbb_schedule.json"]["games"])
            self.assertEqual(one["cbb_shadow.json"]["games"], two["cbb_shadow.json"]["games"])
            moved = copy.deepcopy(live)
            moved[0]["odds"] = {**odds, "spread": -6.5, "at": "2026-12-01T20:00:00Z"}
            three = self.run_sync(root, schedule, boxes, moved)
            g = next(x for x in three["cbb_schedule.json"]["games"] if x["id"] == "7000")
            self.assertEqual((g["odds"]["spread"], g["firstOdds"]["spread"]), (-6.5, -3.5))
            e = three["cbb_shadow.json"]["games"]["7000"]
            self.assertEqual((e["firstPrice"]["spread"], e["lastPrice"]["spread"], e["margin"]), (-3.5, -6.5, 3))
            # a later correction to an old box score must not rewrite what was already projected
            key = next(iter(boxes))
            boxes[key] = {**boxes[key], "tov": 30}
            four = self.run_sync(root, schedule, boxes, moved)
            self.assertEqual(four["cbb_shadow.json"]["games"]["7000"]["inputs"], e["inputs"])
            gone = [{**live[0], "odds": None}]
            five = self.run_sync(root, schedule, boxes, gone)
            self.assertTrue(next(x for x in five["cbb_schedule.json"]["games"] if x["id"] == "7000")["odds"]["carried"])

    def test_disabled_and_out_of_season_write_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(fetch_cbb, "load_config", lambda: {**CFG, "enabled": False}):
                self.assertEqual(fetch_cbb.main(["--out-dir", d], now=datetime(2026, 12, 1, tzinfo=timezone.utc)), 0)
            self.assertEqual(fetch_cbb.main(["--out-dir", d], now=datetime(2027, 6, 1, tzinfo=timezone.utc)), 0)
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_nothing_usable_keeps_the_previous_files(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(fetch_cbb.main(["--out-dir", d, "--cache", d, "--no-download"], now=datetime(2026, 12, 1, tzinfo=timezone.utc)), 1)
            self.assertEqual(list(Path(d).iterdir()), [])


class Isolation(unittest.TestCase):
    def test_ncaab_stays_out_of_products_emails_and_public_figures(self):
        import auto_lock_settle as al
        self.assertNotIn("CBB", al.PRODUCT_SPORTS)
        self.assertNotIn("CBB", al.OTHER_ALLOWED_SPORTS)
        app = (Path(__file__).resolve().parent.parent / "docs" / "app.html").read_text()
        broad = app[app.index("function _broadSportOf"):app.index("function _broadSportOf") + 500]
        self.assertNotIn("CBB", broad)

    def test_every_covered_conference_has_an_id(self):
        ids = [c["id"] for t in ("primary", "secondary") for c in CFG["conferences"][t]]
        self.assertEqual(len(ids), 11)
        self.assertEqual(len(set(ids)), 11)


if __name__ == "__main__":
    unittest.main(verbosity=1)
