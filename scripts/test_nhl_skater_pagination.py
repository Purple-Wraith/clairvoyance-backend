#!/usr/bin/env python3
"""NHL skater-value pagination (2026-12-01 hockey audit, A3).  No network: the NHL stats API is faked by a server that behaves like the real one --
every skater/summary response is capped at 100 rows whatever `limit` says (limit=-1 included) and `start` is the offset.

    python3 scripts/test_nhl_skater_pagination.py
    /usr/bin/python3 scripts/test_nhl_skater_pagination.py     # also runs the wiring test through clairvoyance_update (needs bs4/lxml)

Before the fix scripts/clairvoyance_update.fetch_nhl_skater_value sent ONE request with limit=-1, so the skaterValue table held 61 players and the injury
adjustment matched 10 of 94 injured skaters.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _nhl_skaters as K  # noqa: E402
from _espn_injuries import norm_name  # noqa: E402

N_SKATERS = 246          # three pages: 100 + 100 + 46
CAP = 100


def make_rows(n=N_SKATERS, season="cur"):
    rows = []
    for i in range(n):
        pos = "D" if i % 4 == 0 else "C"
        # every one a regular: ~60 pts in 70 gp in the prior season, so build_skater_value keeps him
        rows.append({"playerId": 8470000 + i, "skaterFullName": f"Player {chr(65 + i // 26)}{chr(65 + i % 26)} Test", "positionCode": pos,
                     "teamAbbrevs": "AAA", "gamesPlayed": 70, "points": 70 if pos == "C" else 40})
    return rows


class FakeApi:
    """Behaves like api.nhle.com/stats/rest: caps a response at CAP rows, honours `start`, reports `total`."""
    def __init__(self, rows, with_total=True, reject_sort=False, fail_start=None, ignore_start=False):
        self.rows, self.with_total, self.reject_sort, self.fail_start, self.ignore_start = rows, with_total, reject_sort, fail_start, ignore_start
        self.calls = []

    def __call__(self, start, limit, sort):
        self.calls.append((start, limit, sort))
        if sort and self.reject_sort:
            return None
        if self.fail_start is not None and start >= self.fail_start:
            return None
        eff = 0 if self.ignore_start else start
        lim = CAP if (limit is None or limit < 0 or limit > CAP) else limit
        out = {"data": self.rows[eff:eff + lim]}
        if self.with_total:
            out["total"] = len(self.rows)
        return out


class Pagination(unittest.TestCase):
    def test_every_skater_is_collected_across_pages(self):
        api = FakeApi(make_rows())
        got = K.fetch_all_rows(api)
        self.assertEqual(len(got), N_SKATERS)
        self.assertEqual(len({r["playerId"] for r in got}), N_SKATERS)
        self.assertEqual([c[0] for c in api.calls], [0, 100, 200])           # start walks in page-size steps and stops at `total`
        self.assertTrue(all(c[1] == K.PAGE_SIZE and c[1] > 0 for c in api.calls))   # never limit=-1 (the API treats it as "100")

    def test_single_request_with_limit_minus_one_would_have_lost_most_players(self):
        """The regression itself: what the old call returned vs what the table needs."""
        old = FakeApi(make_rows())(0, -1, None)["data"]
        self.assertEqual(len(old), CAP)
        self.assertLess(len(K.build_skater_value(old, old)), N_SKATERS)
        new_rows = K.fetch_all_rows(FakeApi(make_rows()))
        self.assertEqual(len(K.build_skater_value(new_rows, new_rows)), N_SKATERS)

    def test_a_player_beyond_the_first_100_rows_is_matched_by_name(self):
        rows = make_rows()
        table = K.build_skater_value(K.fetch_all_rows(FakeApi(rows)), rows)
        late = rows[230]["skaterFullName"]                                   # row 231 of 246: invisible to a 100-row table
        self.assertIn(norm_name(late), table)

    def test_no_total_in_payload_stops_on_a_short_page(self):
        api = FakeApi(make_rows(), with_total=False)
        self.assertEqual(len(K.fetch_all_rows(api)), N_SKATERS)
        self.assertEqual(len(api.calls), 3)

    def test_exact_multiple_of_page_size_does_not_loop_forever(self):
        api = FakeApi(make_rows(200), with_total=False)                      # page 3 comes back empty
        self.assertEqual(len(K.fetch_all_rows(api)), 200)
        self.assertLessEqual(len(api.calls), 3)

    def test_server_that_ignores_start_is_stopped_by_the_dedupe_guard(self):
        api = FakeApi(make_rows(), with_total=False, ignore_start=True)
        got = K.fetch_all_rows(api)
        self.assertEqual(len(got), CAP)                                      # the same 100 rows again and again collapse to 100
        self.assertLessEqual(len(api.calls), 2)

    def test_rejected_sort_parameter_falls_back_to_the_unsorted_walk(self):
        api = FakeApi(make_rows(), reject_sort=True)
        self.assertEqual(len(K.fetch_all_rows(api)), N_SKATERS)
        self.assertTrue(any(c[2] is None for c in api.calls))

    def test_a_later_page_failure_keeps_the_pages_already_collected(self):
        api = FakeApi(make_rows(), fail_start=100)
        self.assertEqual(len(K.fetch_all_rows(api)), CAP)

    def test_total_failure_returns_empty(self):
        self.assertEqual(K.fetch_all_rows(lambda s, l, so: None), [])


HAVE_CU = importlib.util.find_spec("bs4") is not None and importlib.util.find_spec("lxml") is not None


@unittest.skipUnless(HAVE_CU, "clairvoyance_update needs bs4/lxml")
class Wiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("cu_skater_pagination_test", HERE / "clairvoyance_update.py")
        cls.cu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.cu)

    def test_fetch_nhl_skater_value_builds_the_table_from_moneypuck_for_the_current_season(self):
        # The NHL stats REST API this used to page through stopped answering (HTTP 400, mid-December 2026): the same table is now built from MoneyPuck's
        # skaters.csv, this season's file only since 2026-12-22 (more on the full path in test_nhl_edge_feed.py).  fetch_all_rows above stays as the generic pager.
        import tempfile
        from pathlib import Path
        cu = self.cu
        mp = [{"name": r["skaterFullName"], "position": r["positionCode"], "situation": "all", "games_played": str(r["gamesPlayed"]), "I_F_points": str(r["points"])}
              for r in make_rows()]
        seen = []

        def fake_csv(url, timeout=20):
            seen.append(url)
            return list(mp)

        with tempfile.TemporaryDirectory() as td, mock.patch.object(cu, "ROOT", Path(td)), mock.patch.object(cu, "fetch_csv_rows", fake_csv), \
                mock.patch.object(cu.time, "sleep", lambda s: None), mock.patch.object(cu, "_nhl_current_season_id", lambda: "20262027"), \
                mock.patch.object(cu, "_nhl_prior_season_id", lambda c: "20252026"):
            (Path(td) / "docs").mkdir()
            out = cu.fetch_nhl_skater_value()
        self.assertEqual(len(out["players"]), N_SKATERS)
        self.assertEqual([u.split("/seasonSummary/")[1].split("/")[0] for u in seen], ["2026"])          # last season's file is not requested

    def test_source_no_longer_calls_the_stats_api_for_skaters(self):
        src = (HERE / "clairvoyance_update.py").read_text()
        body = src.split("def fetch_nhl_skater_value", 1)[1].split("\ndef ", 1)[0]
        self.assertNotIn("skater/summary", body)
        self.assertNotIn("NHL_STATS", body)
        self.assertIn("_mp_load_skaters", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
