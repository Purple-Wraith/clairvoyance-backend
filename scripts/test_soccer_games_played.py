#!/usr/bin/env python3
"""Soccer games-played lag (2026-12-01 audit, A3): ESPN's team-statistics endpoint reports W+D+L ("games played") on a lag while its goal totals are already complete, so the old
per-game rates (goals / lagging games) were inflated 17-30% and the prior-season weight (games / 10) was too high.  fetch_espn_soccer_league now takes games played from the team's own
match log (the schedule endpoint, equal to the standings' played column) and falls back to the statistics count only when the log is shorter.  Offline: ESPN is faked.

    python3 scripts/test_soccer_games_played.py
"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def load():
    spec = importlib.util.spec_from_file_location("cu_soccer_gp_test", HERE / "clairvoyance_update.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def stats_payload(w, d, l, goals, conceded):
    return {"splits": {"categories": [{"stats": [
        {"name": "wins", "value": w}, {"name": "draws", "value": d}, {"name": "losses", "value": l},
        {"name": "totalGoals", "value": goals}, {"name": "goalsConceded", "value": conceded},
        {"name": "goalAssists", "value": goals * 0.6}, {"name": "totalShots", "value": goals * 7},
        {"name": "shotsOnTarget", "value": goals * 2.4}, {"name": "possessionPct", "value": 52.0}]}]}}


def event(tid, opp_id, date, gf, ga, home=True, completed=True):
    me = {"team": {"id": str(tid), "displayName": "T%s" % tid}, "homeAway": "home" if home else "away", "score": {"value": gf}}
    op = {"team": {"id": str(opp_id), "displayName": "O%s" % opp_id}, "homeAway": "away" if home else "home", "score": {"value": ga}}
    return {"date": date, "competitions": [{"status": {"type": {"completed": completed}}, "competitors": [me, op]}]}


def season_games(tid, season, n, gf_each, ga_each):
    return [event(tid, 90 + i, "%d-%02d-%02dT15:00Z" % (season - (1 if i < 0 else 0), 8 + (i % 4), 1 + i % 27), gf_each, ga_each, home=(i % 2 == 0)) for i in range(n)]


class FakeEspn:
    """tid 1 'Alpha FC': 12 real games this season but the statistics endpoint only counts 10 (lag), goals complete (24 for / 12 against).
    tid 2 'Beta City': newly promoted -- no prior-season record (404), 5 real games, statistics say 3, goals complete (7 / 6)."""
    def __call__(self, url, params=None, **kw):
        if url.endswith("/standings"):
            return {"season": {"year": 2026}, "children": [{"standings": {"entries": [
                {"team": {"id": "1", "displayName": "Alpha FC"}}, {"team": {"id": "2", "displayName": "Beta City"}}]}}]}
        if "/statistics" in url:
            tid, year = url.split("/teams/")[1].split("/")[0], int(url.split("/seasons/")[1].split("/")[0])
            if (tid, year) == ("1", 2026):
                return stats_payload(6, 2, 2, 24, 12)          # W+D+L = 10, but 12 games really played
            if (tid, year) == ("1", 2025):
                return stats_payload(15, 10, 13, 57, 50)       # 38 games, complete
            if (tid, year) == ("2", 2026):
                return stats_payload(1, 1, 1, 7, 6)            # W+D+L = 3, but 5 games really played
            return None                                        # Beta City 2025: 404
        if "/schedule" in url:
            tid, season = url.split("/teams/")[1].split("/")[0], int((params or {}).get("season"))
            if (tid, season) == ("1", 2026):
                return {"events": season_games(1, 2026, 12, 2, 1)}           # 24 for / 12 against over 12 games
            if (tid, season) == ("1", 2025):
                return {"events": season_games(1, 2025, 38, 1, 1) }
            if (tid, season) == ("2", 2026):
                return {"events": season_games(2, 2026, 4, 1, 1) + [event(2, 95, "2026-11-30T15:00Z", 3, 2)] + [event(2, 96, "2026-12-30T15:00Z", 0, 0, completed=False)]}   # 5 completed (+1 future, ignored)
            return {"events": []}
        raise AssertionError("unexpected url " + url)


class GamesPlayed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cu = load()

    def run_league(self):
        with mock.patch.object(self.cu, "fetch_json", FakeEspn()), mock.patch.object(self.cu.time, "sleep", lambda *_: None), mock.patch.object(self.cu, "log", lambda *a, **k: None):
            return self.cu.fetch_espn_soccer_league("pl")

    def test_helper_prefers_the_match_log_and_never_goes_below_the_statistics_count(self):
        f = self.cu._games_played_from_log
        log = [{"season": 2026}] * 12 + [{"season": 2025}] * 38
        self.assertEqual(f(log, 2026, 10), 12)       # statistics lag
        self.assertEqual(f(log, 2025, 38), 38)
        self.assertEqual(f([], 2026, 7), 7)           # the match log failed to download -> the statistics count
        self.assertEqual(f(log, 2026, 15), 15)        # statistics ahead of the log -> the larger number
        self.assertEqual(f(None, 2026, 0), 0)

    def test_games_played_comes_from_the_match_log_not_the_lagging_statistics(self):
        t = self.run_league()["teams"]
        a, b = t["alpha fc"], t["beta city"]
        self.assertEqual(a["gamesPlayedThisSeason"], 12)
        self.assertEqual(a["statsGamesPlayed"], 10)
        self.assertEqual(a["mp"], 12)
        self.assertEqual(b["gamesPlayedThisSeason"], 5)
        self.assertEqual(b["statsGamesPlayed"], 3)

    def test_per_game_rates_use_the_real_game_count(self):
        t = self.run_league()["teams"]
        a, b = t["alpha fc"], t["beta city"]
        # 12 real games -> ramp = min(12, 10)/10 = 1 -> prior-season weight at its 15% floor
        gf_pg = 24 / 12 * 0.85 + 57 / 38 * 0.15
        ga_pg = 12 / 12 * 0.85 + 50 / 38 * 0.15
        self.assertAlmostEqual(a["gf"] / a["mp"], gf_pg, places=2)
        self.assertAlmostEqual(a["ga"] / a["mp"], ga_pg, places=2)
        # the old divisor (10 lagging games) would have given 2.4*.85 + 1.5*.15 = 2.265: 18% too high
        self.assertLess(a["gf"] / a["mp"], 2.0)
        # a newly promoted club (no prior-season record) runs on its own 5 real games: 7/5, not 7/3
        self.assertAlmostEqual(b["gf"] / b["mp"], 7 / 5, places=2)
        self.assertAlmostEqual(b["ga"] / b["mp"], 6 / 5, places=2)
        self.assertEqual(b["src"], "espn")

    def test_prior_season_weight_ramps_on_real_games(self):
        # 5 real games (3 reported): weight on last season = 1 - .85*(5/10) = .575, not 1 - .85*(3/10) = .745
        cu = self.cu

        class OneGame(FakeEspn):
            def __call__(self, url, params=None, **kw):
                if "/statistics" in url and "/teams/2/" in url and "/seasons/2025/" in url:
                    return stats_payload(10, 10, 18, 40, 55)   # give Beta a prior season so the blend applies
                if "/schedule" in url and "/teams/2/" in url and (params or {}).get("season") == 2025:
                    return {"events": season_games(2, 2025, 38, 1, 1)}
                return super().__call__(url, params, **kw)

        with mock.patch.object(cu, "fetch_json", OneGame()), mock.patch.object(cu.time, "sleep", lambda *_: None), mock.patch.object(cu, "log", lambda *a, **k: None):
            b = cu.fetch_espn_soccer_league("pl")["teams"]["beta city"]
        w_prev = 1 - 0.85 * (5 / 10)
        expect = 7 / 5 * (1 - w_prev) + 40 / 38 * w_prev
        self.assertAlmostEqual(b["gf"] / b["mp"], expect, places=2)

    def test_committed_data_still_has_the_shape_the_page_reads(self):
        d = json.loads((HERE.parent / "docs" / "soccer_fbref.json").read_text())
        for lk in ("pl", "liga", "ita", "cl"):
            for name, t in d[lk]["teams"].items():
                self.assertIn("gamesPlayedThisSeason", t, name)
                self.assertIn("matchLog", t, name)
                self.assertGreaterEqual(t["mp"], 1, name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
