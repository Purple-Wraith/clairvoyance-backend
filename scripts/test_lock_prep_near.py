#!/usr/bin/env python3
"""scripts/lock_prep.py --only-near / jobs_near, and the capped odds step in .github/workflows/lock-watchdog.yml (owner 2026-12-03, the FLA @ NYI +1.5 miss of 2026-12-01).

On 12-01 every watchdog run first refreshed all four European leagues' odds; those scrapers were killed at 240 s each time, so the watchdog began ~5 minutes after its dispatch and the last pass for a 5:00 PM MT
puck drop started 5 minutes before it, inside the 10-minute start guard.  The fix: skip scrapers whose league has no game starting within the next 2 hours, and cap the rest at 120 s.

    python3 scripts/test_lock_prep_near.py
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import lock_prep as P  # noqa: E402

NOW = datetime(2026, 12, 2, 23, 30, tzinfo=timezone.utc)
HOURS = 3600


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%MZ")


class JobsNear(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.docs = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, games):
        (self.docs / name).write_text(json.dumps({"games": games}))

    def near(self, jobs, ahead=2.0, behind=3.0):
        return P.jobs_near(jobs, ahead, behind, now=NOW.timestamp(), docs=self.docs)

    def test_only_leagues_with_a_game_in_the_window_are_kept(self):
        self.put("nhl_schedule.json", [{"state": "pre", "date": iso(NOW + timedelta(minutes=30))}])
        self.put("liiga_schedule.json", [{"state": "pre", "date": iso(NOW + timedelta(hours=9))}])           # tomorrow morning: not worth a scrape now
        self.put("shl_schedule.json", [{"state": "pre", "date": iso(NOW + timedelta(hours=1, minutes=59))}])
        kept, skipped = self.near(["liiga", "shl", "nhl"])
        self.assertEqual(kept, ["shl", "nhl"]); self.assertEqual(skipped, ["liiga"])

    def test_finished_games_and_games_outside_the_window_do_not_count(self):
        self.put("nhl_schedule.json", [{"state": "post", "date": iso(NOW + timedelta(minutes=10))},           # finished (stale state) -> ignored
                                       {"state": "pre", "date": iso(NOW + timedelta(hours=2, minutes=5))},     # just past the 2 h look-ahead
                                       {"state": "pre", "date": iso(NOW - timedelta(hours=3, minutes=5))}])    # started more than 3 h ago
        kept, skipped = self.near(["nhl"])
        self.assertEqual((kept, skipped), ([], ["nhl"]))

    def test_a_game_that_started_recently_still_counts(self):
        self.put("nba_schedule.json", [{"state": "in", "date": iso(NOW - timedelta(hours=2))}])
        self.assertEqual(self.near(["nba"])[0], ["nba"])

    def test_jobs_without_a_schedule_file_are_always_kept(self):
        kept, skipped = self.near(["data-nhl", "soccer", "cfb"])
        self.assertEqual((kept, skipped), (["data-nhl", "soccer", "cfb"], []))

    def test_an_unreadable_or_missing_schedule_file_keeps_the_job(self):
        (self.docs / "nhl_schedule.json").write_text("{not json")
        kept, skipped = self.near(["nhl", "nba"])                                                             # nba file is missing altogether
        self.assertEqual((kept, skipped), (["nhl", "nba"], []))

    def test_order_is_preserved_and_a_bad_date_is_ignored(self):
        self.put("nla_schedule.json", [{"state": "pre", "date": "garbage"}, {"state": "pre", "date": iso(NOW + timedelta(minutes=5))}])
        self.put("extraliga_schedule.json", [{"state": "pre", "date": None}])
        kept, skipped = self.near(["extraliga", "nla"])
        self.assertEqual((kept, skipped), (["nla"], ["extraliga"]))


class WatchdogWorkflow(unittest.TestCase):
    def test_the_odds_step_is_capped_and_league_aware(self):
        y = (ROOT / ".github" / "workflows" / "lock-watchdog.yml").read_text()
        line = next(l for l in y.splitlines() if "scripts/lock_prep.py --jobs" in l)
        self.assertIn("--only-near 2", line)
        self.assertIn("--per-job-timeout 120", line); self.assertIn("--total-timeout 150", line)
        self.assertIn("timeout -k 10 180", line)                                                              # the OS-level kill stays, shorter than the step limit
        self.assertIn("--no-push", line)                                                                      # the watchdog never commits odds data
        self.assertIn("timeout-minutes: 4", y)

    def test_cli_flag_exists_and_a_dry_run_filters(self):
        import subprocess
        out = subprocess.run([sys.executable, str(ROOT / "scripts" / "lock_prep.py"), "--jobs", "data-nhl", "--only-near", "2", "--dry-run"], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("jobs: ['data-nhl']", out.stdout)                                                       # an always-kept job survives the filter


if __name__ == "__main__":
    unittest.main()
