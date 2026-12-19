#!/usr/bin/env python3
"""NCAAB request budget: atomic account-wide claims, reserve, pacing, 429, exhaustion, caching, pagination, missing keys, no key on
disk, and zero provider requests when nothing needs one.  Offline: every transport is a stub.

    python3 scripts/test_cbb_quota.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _cbb_keyed                                                                                   # noqa: E402
from _api_quota import Quota, query_key                                                             # noqa: E402
from _cbb_common import load_config                                                                 # noqa: E402

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def budgets(odds=150, cbbd=100):
    return {"oddsApi": {"accountMonthlyCeiling": 500, "cbbAllocation": odds, "reserveFraction": 0.1},
            "cbbd": {"accountMonthlyCeiling": 1000, "cbbAllocation": cbbd, "reserveFraction": 0.1}}


class Stub:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, url, params, headers):
        self.calls.append((url, params, headers))
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        return r


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = NOW

    def quota(self, **kw):
        return Quota(Path(self.tmp.name), budgets(**kw), clock=lambda: self.now)


class Budget(Base):
    def test_shipped_config_allocates_nothing(self):
        cfg = load_config()
        self.assertEqual([cfg["budgets"][p]["cbbAllocation"] for p in ("oddsApi", "cbbd")], [0, 0])
        self.assertLessEqual(cfg["budgets"]["oddsApi"]["accountMonthlyCeiling"], 500)
        self.assertLessEqual(cfg["budgets"]["cbbd"]["accountMonthlyCeiling"], 1000)
        q = Quota(Path(self.tmp.name), cfg["budgets"], clock=lambda: NOW)
        stub = Stub((200, {}, []))
        self.assertEqual(q.get("oddsApi", "https://x/odds", cost=3, transport=stub)["error"], "no allocation")
        self.assertEqual(stub.calls, [])

    def test_ten_percent_reserve_and_45_pull_maximum(self):
        q = self.quota()
        lim = q.limits("oddsApi")
        self.assertEqual((lim["allocation"], lim["reserve"], lim["spendable"], lim["spendable"] // 3), (150, 15, 135, 45))

    def test_allocation_cannot_exceed_the_account_ceiling(self):
        self.assertEqual(self.quota(odds=9999).limits("oddsApi")["allocation"], 500)

    def test_simultaneous_claims_never_overspend(self):
        q = self.quota(odds=40)                               # 36 spendable
        q.settle("oddsApi", "seed", 0, remaining=400)
        self.now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)   # last day: the whole balance is today's pace
        q.settle("oddsApi", "seed", 0, remaining=400)
        results = []
        threads = [threading.Thread(target=lambda i=i: results.append(q.reserve("oddsApi", 3, f"k{i}")[0])) for i in range(30)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(results), 12)
        self.assertEqual(q.status("oddsApi")["usedByUs"], 36)

    def test_the_same_request_in_flight_is_coalesced(self):
        q = self.quota()
        q.settle("oddsApi", "seed", 0, remaining=400)
        self.assertTrue(q.reserve("oddsApi", 3, "same")[0])
        self.assertEqual(q.reserve("oddsApi", 3, "same"), (False, "same request already in flight"))

    def test_unverified_balance_allows_one_request_a_day(self):
        q = self.quota()
        self.assertTrue(q.reserve("oddsApi", 3, "a")[0])
        self.assertIn("unverified", q.reserve("oddsApi", 3, "b")[1])

    def test_lower_of_allocation_and_real_balance_and_headers_reconcile(self):
        q = self.quota()
        stub = Stub((200, {"x-requests-remaining": "21", "x-requests-last": "3"}, []))
        self.assertIsNone(q.get("oddsApi", "https://x/odds", params={"a": 1}, cost=3, transport=stub)["error"])
        st = q.status("oddsApi")
        self.assertEqual((st["usedByUs"], st["accountRemaining"], st["availableToSpend"]), (3, 21, 6))     # 21 left - 15 reserve

    def test_429_blocks_until_retry_after(self):
        q = self.quota()
        stub = Stub((429, {"retry-after": "600"}, None), (200, {}, []))
        self.assertIn("rate limited", q.get("oddsApi", "https://x/1", cost=3, transport=stub)["error"])
        self.assertEqual(len(stub.calls), 1)                  # no immediate retry
        self.assertIn("blocked", q.get("oddsApi", "https://x/2", cost=3, transport=stub)["error"])
        self.assertEqual(len(stub.calls), 1)

    def test_exhausted_account_stops_until_next_month(self):
        q = self.quota()
        stub = Stub((200, {"x-requests-remaining": "0"}, []))
        q.get("oddsApi", "https://x/1", cost=3, transport=stub)
        self.now = NOW + timedelta(days=5)
        self.assertIsNotNone(q.get("oddsApi", "https://x/2", cost=3, transport=stub)["error"])
        self.assertEqual(len(stub.calls), 1)
        self.now = datetime(2027, 1, 2, tzinfo=timezone.utc)
        self.assertEqual(q.status("oddsApi")["usedByUs"], 0)

    def test_retries_are_capped_and_charged(self):
        q = self.quota()
        q.settle("cbbd", "seed", 0, remaining=900)
        stub = Stub(TimeoutError("slow"))
        with mock.patch.object(q, "_daily_limit", lambda *a: 100):
            r = q.get("cbbd", "https://x/1", cost=1, transport=stub, sleep=lambda s: None)
        self.assertIn("request failed", r["error"])
        self.assertEqual((len(stub.calls), q.status("cbbd")["usedByUs"]), (2, 2))

    def test_cache_hits_cost_nothing_and_stale_data_survives_a_failure(self):
        q = self.quota()
        stub = Stub((200, {"x-requests-remaining": "400"}, [1]), (500, {}, None))
        first = q.get("oddsApi", "https://x/odds", params={"markets": "h2h,totals", "apiKey": "SECRET"}, cost=3, ttl=3600, transport=stub)
        again = q.get("oddsApi", "https://x/odds", params={"apiKey": "OTHER", "markets": "totals,h2h"}, cost=3, ttl=3600, transport=stub)
        self.assertEqual((first["cached"], again["cached"], again["data"], len(stub.calls)), (False, True, [1], 1))
        self.now = NOW + timedelta(hours=2)
        with mock.patch.object(q, "_daily_limit", lambda *a: 100):
            later = q.get("oddsApi", "https://x/odds", params={"markets": "h2h,totals"}, cost=3, ttl=3600, transport=stub, sleep=lambda s: None)
        self.assertEqual((later["data"], later["cached"]), ([1], True))
        self.assertIsNotNone(later["error"])
        for f in Path(self.tmp.name).iterdir():
            self.assertNotIn("SECRET", f.read_text())

    def test_query_identity_ignores_order_and_key(self):
        self.assertEqual(query_key("p", "u/", {"b": "2", "a": "x,y", "apiKey": "1"}), query_key("p", "u", {"a": "y,x", "b": "2", "apikey": "2"}))


class Providers(Base):
    GAME = {"id": "1", "state": "pre", "date": "2026-12-01T23:00:00Z", "home": "h", "away": "a"}
    NAMES = {"h": {"Alder Owls"}, "a": {"Birch Owls"}}

    def test_missing_key_or_allocation_means_no_request(self):
        stub = Stub((200, {}, []))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_cbb_keyed.fill_odds([dict(self.GAME)], self.NAMES, self.quota(), NOW, transport=stub)["error"], "ODDS_API_KEY not set")
            self.assertEqual(_cbb_keyed.fill_boxes([{"day": "2026-11-05"}], {}, self.quota(), 2027, transport=stub), {})
        with mock.patch.dict(os.environ, {"ODDS_API_KEY": "k"}):
            self.assertEqual(_cbb_keyed.fill_odds([dict(self.GAME)], self.NAMES, self.quota(odds=0), NOW, transport=stub)["error"], "no allocation")
        self.assertEqual(stub.calls, [])

    def test_already_priced_or_empty_slate_spends_nothing(self):
        stub = Stub((200, {}, []))
        with mock.patch.dict(os.environ, {"ODDS_API_KEY": "k"}):
            for games in ([], [{**self.GAME, "odds": {"spread": 1}}], [{**self.GAME, "date": "2026-12-09T23:00:00Z"}]):
                self.assertEqual(_cbb_keyed.fill_odds(games, self.NAMES, self.quota(), NOW, transport=stub)["error"], "nothing to price")
        self.assertEqual(stub.calls, [])

    def test_one_slate_pull_one_region_three_markets(self):
        ev = {"home_team": "Alder Owls", "away_team": "Birch Owls", "commence_time": "2026-12-01T23:00:00Z", "bookmakers": [{"key": "draftkings", "title": "DraftKings", "markets": [
            {"key": "h2h", "outcomes": [{"name": "Alder Owls", "price": -200}, {"name": "Birch Owls", "price": 170}]}]}]}
        stray = {**ev, "home_team": "Nobody"}
        stub = Stub((200, {"x-requests-remaining": "497", "x-requests-last": "3"}, [ev, stray]))
        games = [dict(self.GAME)]
        with mock.patch.dict(os.environ, {"ODDS_API_KEY": "k"}):
            out = _cbb_keyed.fill_odds(games, self.NAMES, self.quota(), NOW, transport=stub)
        self.assertEqual((out["priced"], out["unmatched"], len(stub.calls)), (1, 1, 1))
        params = stub.calls[0][1]
        self.assertEqual((params["regions"], params["markets"]), ("us", "h2h,spreads,totals"))
        self.assertIn("basketball_ncaab", stub.calls[0][0])
        self.assertNotIn("historical", stub.calls[0][0])
        self.assertEqual(games[0]["odds"]["homeML"], -200)

    def test_a_capped_response_is_split_until_complete(self):
        q = self.quota()
        q.settle("cbbd", "seed", 0, remaining=900)
        calls = []

        def transport(url, params, headers):
            calls.append((params["startDateRange"], params["endDateRange"]))
            return 200, {}, [{}] * (3 if len(calls) == 1 else 1)

        with mock.patch.object(_cbb_keyed, "CBBD_PAGE_CAP", 3), mock.patch.object(q, "_daily_limit", lambda *a: 100):
            rows = _cbb_keyed._window(q, "k", 2027, "2026-11-01", "2026-11-09", transport)
        self.assertEqual(calls, [("2026-11-01", "2026-11-09"), ("2026-11-01", "2026-11-05"), ("2026-11-05", "2026-11-09")])
        self.assertEqual(len(rows), 2)

    def test_nothing_in_the_app_or_ci_calls_a_keyed_provider(self):
        root = Path(__file__).resolve().parent.parent
        for f in ("docs/cbb_ui.js", "docs/cbb_engine.js"):
            text = (root / f).read_text()
            self.assertNotIn("the-odds-api", text)
            self.assertNotIn("api.collegebasketballdata.com", text)
            self.assertNotRegex(text, r"api[_-]?key", f)
        for wf in (root / ".github" / "workflows").glob("*.yml"):
            text = "\n".join(l for l in wf.read_text().splitlines() if not l.strip().startswith("#"))
            self.assertNotIn("CBBD_API_KEY", text, wf.name)
            self.assertNotIn("ODDS_API_KEY", text, wf.name)


if __name__ == "__main__":
    unittest.main(verbosity=1)
