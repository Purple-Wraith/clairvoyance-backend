#!/usr/bin/env python3
"""One-off backfill of data/closing_lines.jsonl for FINISHED hockey games (owner 2026-12-02: "backfill hockey closing lines from the NHL and European schedule files").

WHY.  scripts/log_closing_lines.py only logs games it sees before they start, so the log begins on the day it was switched on.  The hockey schedule files (docs/nhl_schedule.json and the four
European leagues) still carry the odds of games already played, which no other sport's files do, so history can be recovered for hockey only.

HOW TRUSTWORTHY.  Those finished-game odds have NO timestamp (oddsAt is missing), so each backfilled record says so: it carries "backfilled": true and no "oddsAt", and the join / any fit should
treat it as "a pre-game-style line, read at an unknown time" rather than a verified closing line.  The check that they are pre-game and not in-play readings (2026-12-02): over the 431 finished NHL
games, the main total line minus the actual total averages -0.1 goals with a spread of 2.28 -- what genuine pre-game lines look like (an in-play reading would hug the final score).  The European leagues keep only about
30 games per file (12-17 finished with odds each), so they add little.

SAFE TO RE-RUN.  Only finished hockey games that have a line and NO record yet are added; an existing record (the live logger's own) is never touched, and the file is re-sorted exactly like the logger.

Usage: python3 scripts/backfill_closing_lines.py [--docs-dir DIR] [--out FILE] [--dry-run]
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import log_closing_lines as L  # noqa: E402

HOCKEY = ("nhl", "euhockey")


def backfill(records, games, now_ms):
    """Add one record per finished hockey game that has a line and no record yet (modifies `records`, a {key: record} dict). Returns the number added."""
    added = 0
    for g in games:
        if g["sport"] not in HOCKEY or g["state"] != "post" or g["homeScore"] is None or g["awayScore"] is None:
            continue
        if not any(g[x] is not None for x in ("spread", "total", "ml")):
            continue
        k = L.key_of(g)
        if k in records:
            continue
        rec = L.build_record(g, now_ms, False)
        rec.pop("oddsAt", None)                                   # none on a finished game's odds; never invent one
        rec["backfilled"] = True
        rec["final"] = {"home": g["homeScore"], "away": g["awayScore"]}
        records[k] = rec
        added += 1
    return added


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--docs-dir", default=L.DOCS)
    ap.add_argument("--out", default=L.OUT)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    records = L.load_records(a.out)
    before = L.serialize(records)
    added = backfill(records, list(L.iter_games(a.docs_dir)), int(time.time() * 1000))
    after = L.serialize(records)
    by = {}
    for r in records.values():
        if r.get("backfilled"):
            by[r["league"]] = by.get(r["league"], 0) + 1
    print(f"backfill: {added} record(s) added ({', '.join(f'{k} {v}' for k, v in sorted(by.items())) or 'none'}); {len(records)} total")
    if not a.dry_run and after != before:
        os.makedirs(os.path.dirname(a.out), exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(after)
    return 0


if __name__ == "__main__":
    sys.exit(main())
