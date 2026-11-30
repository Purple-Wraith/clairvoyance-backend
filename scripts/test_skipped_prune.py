#!/usr/bin/env python3
"""The owner is only told a pick was "not locked before kickoff" when it really is open (prune_skipped), and a failed browser install fails its step. Offline.

    python3 scripts/test_skipped_prune.py
"""
from __future__ import annotations

import os, re, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import auto_lock_settle as A  # noqa: E402

START = 1795960800000.0
STARTED, SOON = "game already started 25m ago", "game starts in 6m (< 10m margin)"


def leg(label, why=STARTED, hA="DET", awA="CBJ"):
    return {"sport": "NHL", "game": f"{awA} @ {hA}", "leg": label, "hA": hA, "awA": awA, "side": "ml", "startMs": START, "why": why, "prob": 0.7, "tier": "OPTIMAL"}


class Prune(unittest.TestCase):
    def prune(self, legs, locked=(), games=()):
        with mock.patch.object(A, "leg_locked_in_ledger", lambda page, q, d: q["label"] in locked), \
             mock.patch.object(A, "game_has_pick", lambda page, q, d: q["hA"] in games):
            return [d["leg"] for d in A.prune_skipped(object(), legs)]

    def test_an_already_locked_leg_is_not_reported(self):
        self.assertEqual(self.prune([leg("DET ML"), leg("DET ML", SOON)], locked={"DET ML"}), [])

    def test_a_new_leg_on_a_started_game_with_picks_is_not_reported(self):
        self.assertEqual(self.prune([leg("OVER 4.5")], games={"DET"}), [])          # the real DET @ CBJ case

    def test_a_started_game_with_no_pick_at_all_is_still_reported(self):
        self.assertEqual(self.prune([leg("DET ML")]), ["DET ML"])

    def test_an_unlocked_leg_before_the_start_is_still_reported(self):
        self.assertEqual(self.prune([leg("OVER 4.5", SOON)], games={"DET"}), ["OVER 4.5"])

    def test_an_unreadable_ledger_keeps_the_alert(self):
        class Broken:
            def evaluate(self, *a, **k):
                raise RuntimeError("no ledger")
        self.assertEqual([d["leg"] for d in A.prune_skipped(Broken(), [leg("DET ML")])], ["DET ML"])

    def test_the_start_guard_records_what_the_check_needs(self):
        game = {"sport": "NHL", "hA": "DET", "awA": "CBJ", "startMs": START, "markets": [
            {"side": "mlHome", "label": "DET ML", "prob": 0.75, "tierN": 2, "hkLane": False, "evVal": 0.05, "ml": "-150", "dec": 1.66, "priceSource": "market"}],
            "mcSummary": "x", "best": None, "socFactors": None}
        stats: dict = {}
        A.build_qualifying({"gameLegs": [game], "propLegs": []}, now=START + 25 * 60000, guard_stats=stats)
        self.assertEqual([(d["hA"], d["awA"], d["side"]) for d in stats["detail"]], [("DET", "CBJ", "mlHome")])

    def test_every_lock_pass_report_prunes(self):
        src = (HERE / "auto_lock_settle.py").read_text()
        self.assertNotRegex(src, r'"skippedDetail": (seg_)?guard\.get')
        self.assertEqual(len(re.findall(r'"skippedDetail": prune_skipped\(', src)), 4)


class BrowserInstall(unittest.TestCase):
    def run_script(self, body):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "playwright"
            fake.write_text("#!/usr/bin/env bash\necho \"$*\" >> \"$CALLS\"\n" + body + "\n")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=f"{td}:{os.environ['PATH']}", CALLS=f"{td}/calls", RETRY_SLEEP="0")
            r = subprocess.run(["bash", str(HERE / "ci_install_browser.sh")], env=env, capture_output=True, text=True)
            return r.returncode, Path(f"{td}/calls").read_text().splitlines()

    def test_success_installs_once(self):
        self.assertEqual(self.run_script("exit 0"), (0, ["install --with-deps chromium"]))

    def test_apt_failure_falls_back_to_the_browser_alone(self):
        code, calls = self.run_script('[ "$2" = "--with-deps" ] && exit 100; exit 0')
        self.assertEqual((code, len(calls), calls[-1]), (0, 4, "install chromium"))

    def test_total_failure_fails_the_step(self):
        code, _ = self.run_script("exit 100")
        self.assertNotEqual(code, 0)

    def test_every_lock_workflow_uses_it(self):
        for name in ("auto-lock-settle", "lock-watchdog", "european-lock-early", "cfb-lock-early", "cfb-lock-evening", "soccer-lock-evening", "hockey-lock-evening"):
            self.assertIn("bash scripts/ci_install_browser.sh", (HERE.parent / ".github" / "workflows" / f"{name}.yml").read_text(), name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
