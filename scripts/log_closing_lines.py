#!/usr/bin/env python3
"""Closing-line logger: keeps the LAST pre-kickoff betting line for every game, because nothing else in the repo does.

WHY.  The schedule files (docs/*_schedule.json) drop a game's spread / total / moneyline once it is played (0 of 891 finished CFB and 0 of 212 finished NFL games carry a line), so
the market-anchor weights and the model-vs-market comparison could never be fitted or measured from history.  This script runs on every live-tracker tick (every 30 minutes around game
times), looks at the committed schedule/odds files and, for each game that has not started and starts within the next WINDOW_MIN (120) minutes, writes ONE line per game to
data/closing_lines.jsonl.  A later run before kickoff REPLACES the earlier line for that game (so the survivor is the latest pre-kickoff snapshot, i.e. the closing line as far as the
refresh cadence allows); once the game has started the record is frozen.  No network, stdlib only, idempotent (re-running on unchanged files changes nothing, byte for byte).

RECORD (one JSON object per line, sorted by startMs then id):
  sport, league, id, date, startMs, home, away, loggedAt, source, [oddsAt], [late], [final],
  spread {fav, favSide, line, [homePrice, awayPrice, fmt]}
      line is ALWAYS the HOME handicap (negative = home is favoured, positive = home is the underdog, 0 = pick'em), whatever orientation the source file uses.
      fav is the favourite's team code/name and favSide is "home" or "away".  fav comes from spreadFav (NBA), the code in spreadDetails ("KC -2.5", CFB/NFL), or the shorter moneyline
      (NHL puck line, euro hockey puck line); the magnitude comes from the file's spread, so a file that stored the favourite's handicap instead of the home handicap cannot flip the sign.
  total  {line, [over, under, fmt]}      (prices only where the source has them; fmt is "american" or "decimal")
  ml     {home, away, [draw], fmt}
  late   true when the game had already started before any record existed AND the source's odds stamp is missing or not before the start (the numbers may be in-play prices -- filter
         these out when fitting).  A game first seen after it started whose odds stamp is BEFORE the start is logged as a normal record (a genuine pre-kickoff price, read late).  final {home, away} is added later, once, when a logged game is seen finished (so the join keeps working after the schedule file rotates the game out).
  loggedAt is when this snapshot was written (a snapshot identical to the stored one -- same lines, same source oddsAt -- is not rewritten, which is what makes a re-run a no-op); oddsAt is the
  source file's own odds timestamp, so loggedAt - oddsAt is the staleness of the line.

SOURCES (real field names): docs/nba_schedule.json (spread = HOME handicap + spreadFav, homeML/awayML, overUnder + ouOver/ouUnder prices, spreadHomeOdds/spreadAwayOdds, oddsAt);
nhl_schedule.json (homeML/awayML American, spread = puck line, overUnder + ouOver/ouUnder, odds.{ml,ou,pl} decimal fallback); cfb/nfl_schedule.json (weeks -> games, spread = home handicap,
spreadDetails "KC -2.5", overUnder, homeML/awayML); liiga/shl/nla/extraliga_schedule.json (odds.ml decimal, top-level ou = main total line, odds.ou list for its prices, odds.pl keyed by the HOME
handicap); soccer_schedule.json + soccer_schedule_tomorrow.json (leagues -> games with ou, hML/aML/dML American).  A missing or unreadable file is skipped.

HOW THE DATA WILL BE USED (scripts/closing_lines_join.py joins it to final scores; it needs a few hundred games per sport before any fit means anything):
  * fit the market-anchor weights: CFB_MKT_ANCHOR and NFL_MKT_ANCHOR (how far the model margin/total is pulled toward the spread/total), NBA_MKT_CAP (cap on model-vs-market disagreement), and
    the hockey blend alphas (NHL + euro hockey ML/total blends) -- regress the final margin / total on (model, closing line) and read off the optimal weight;
  * measure model-vs-market accuracy: Brier / log-loss of the model against the no-vig closing moneyline, ATS and over/under hit rates at the closing line;
  * measure closing-line value (CLV): compare the line a pick was locked at (data/bet_history) against the closing line recorded here.
Records older than PRUNE_DAYS (400) are dropped, so the file stays a few MB at most.

Usage: python3 scripts/log_closing_lines.py [--now ISO|epoch-ms] [--docs-dir DIR] [--out FILE] [--window-min N] [--dry-run]   (always exits 0 unless the arguments are wrong)"""
import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs")
OUT = os.path.join(ROOT, "data", "closing_lines.jsonl")

WINDOW_MIN = 120      # log a not-yet-started game once it starts within this many minutes
LATE_HOURS = 6        # a game that started at most this long ago and has no record yet may still be logged (flagged late); older history is never backfilled
PRUNE_DAYS = 400

# (file, sport, league or None = use the per-game league key)
FILES = [
    ("nba_schedule.json", "nba", "nba"),
    ("nhl_schedule.json", "nhl", "nhl"),
    ("cfb_schedule.json", "cfb", "cfb"),
    ("nfl_schedule.json", "nfl", "nfl"),
    ("liiga_schedule.json", "euhockey", "liiga"),
    ("shl_schedule.json", "euhockey", "shl"),
    ("nla_schedule.json", "euhockey", "nla"),
    ("extraliga_schedule.json", "euhockey", "extraliga"),
    ("soccer_schedule.json", "soccer", None),
    ("soccer_schedule_tomorrow.json", "soccer", None),
]


# ── small helpers ──────────────────────────────────────────────────────────────────────────────────────────────────
def num(x):
    """A finite float, or None (bools, NaN, junk strings and None all become None)."""
    if x is None or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def clean(v):
    """Whole floats print as ints (-110 not -110.0) so the file stays small and stable."""
    return int(v) if isinstance(v, float) and v == int(v) and abs(v) < 1e9 else v


def parse_ms(s):
    """'2026-12-06T03:00Z' / '...:00Z' / '+00:00' / epoch ms -> epoch ms, or None."""
    if isinstance(s, (int, float)) and not isinstance(s, bool):
        return int(s)
    if not isinstance(s, str) or not s:
        return None
    t = s.strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp() * 1000)


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_state(g):
    s = str(g.get("state") if g.get("state") is not None else g.get("status") or "").lower()
    if s in ("pre", "scheduled", "", "none"):
        return "pre"
    if s in ("post", "final", "ft", "full", "finished"):
        return "post"
    return "in"


def handicap_from(fav_side, mag):
    """Home handicap from the favourite's side and the magnitude (0 = pick'em)."""
    if mag is None:
        return None
    mag = abs(mag)
    if mag == 0:
        return 0.0
    return -mag if fav_side == "home" else mag


def make_spread(fav_side, mag, home, away, prices=None, fmt=None):
    line = handicap_from(fav_side, mag)
    if line is None:
        return None
    out = {"fav": (home if fav_side == "home" else away) if line != 0 else None,
           "favSide": fav_side if line != 0 else None, "line": clean(line)}
    if prices:
        hp, ap = num(prices[0]), num(prices[1])
        if hp is not None and ap is not None:
            out["homePrice"], out["awayPrice"], out["fmt"] = clean(hp), clean(ap), fmt
    return out


def ml_dict(home, away, draw=None, fmt="american"):
    h, a, d = num(home), num(away), num(draw)
    if h is None or a is None:
        return None
    out = {"home": clean(h), "away": clean(a)}
    if d is not None:
        out["draw"] = clean(d)
    out["fmt"] = fmt
    return out


def fav_side_from_prices(h, a, american):
    """'home'/'away' for the shorter price (more negative American, lower decimal), None when level or missing."""
    h, a = num(h), num(a)
    if h is None or a is None or h == a:
        return None
    return "home" if h < a else "away"


# ── per-sport parsers: each takes one raw game and returns (spread, total, ml) (any may be None) ───────────────────
_DETAILS = re.compile(r"^\s*(\S+)\s+([+-]?\d+(?:\.\d+)?)\s*$")


def us_spread(g):
    """NBA / NFL / CFB: `spread` is the HOME handicap; the favourite comes from spreadFav (NBA) or the code in spreadDetails ('KC -2.5')."""
    home, away = g.get("home"), g.get("away")
    sp = num(g.get("spread"))
    fav = g.get("spreadFav")
    det = num_det = None
    m = _DETAILS.match(g["spreadDetails"]) if isinstance(g.get("spreadDetails"), str) else None
    if m:
        det, num_det = m.group(1), float(m.group(2))
    if fav is None:
        fav = det
    mag = abs(sp) if sp is not None else (abs(num_det) if num_det is not None else None)
    if mag is None:
        return None
    if mag == 0:
        return make_spread("home", 0, home, away)
    if fav is not None and fav == home:
        side = "home"
    elif fav is not None and fav == away:
        side = "away"
    elif sp is not None:
        side = "home" if sp < 0 else "away"       # no usable favourite: trust the sign of the home handicap
    else:
        return None
    return make_spread(side, mag, home, away)


def parse_nba(g):
    sp = us_spread(g)
    if sp is not None and num(g.get("spreadHomeOdds")) is not None and num(g.get("spreadAwayOdds")) is not None:
        sp["homePrice"], sp["awayPrice"], sp["fmt"] = clean(num(g["spreadHomeOdds"])), clean(num(g["spreadAwayOdds"])), "american"
    return sp, total_dict(g.get("overUnder") if g.get("overUnder") is not None else g.get("ou"), g.get("ouOver"), g.get("ouUnder"), "american"), \
        ml_dict(g.get("homeML"), g.get("awayML"))


def parse_cfb_nfl(g):
    return us_spread(g), total_dict(g.get("overUnder"), None, None, None), ml_dict(g.get("homeML"), g.get("awayML"))


def total_dict(line, over, under, fmt):
    ln = num(line)
    if ln is None:
        return None
    out = {"line": clean(ln)}
    o, u = num(over), num(under)
    if o is not None and u is not None:
        out["over"], out["under"], out["fmt"] = clean(o), clean(u), fmt
    return out


def _pl_prices(pl, line):
    """The (home, away) decimal prices of the puck-line entry whose key (the HOME handicap) equals `line`."""
    if not isinstance(pl, dict):
        return None
    for k, v in pl.items():
        if num(k) is not None and abs(num(k) - line) < 1e-9 and isinstance(v, dict):
            return (v.get("home"), v.get("away"))
    return None


def main_total(odds, top_ou):
    """Euro/NHL decimal total: the main line is the file's top-level ou when it has one, else the odds.ou row whose two prices are closest to level."""
    rows = [r for r in (odds.get("ou") or []) if isinstance(r, dict) and num(r.get("line")) is not None]
    want = num(top_ou)
    row = None
    if want is not None:
        row = next((r for r in rows if abs(num(r["line"]) - want) < 1e-9), None)
        if row is None:
            return total_dict(want, None, None, None)
    elif rows:
        priced = [r for r in rows if num(r.get("over")) is not None and num(r.get("under")) is not None]
        if priced:
            row = min(priced, key=lambda r: abs(num(r["over"]) - num(r["under"])))
    if row is None:
        return None
    return total_dict(row["line"], row.get("over"), row.get("under"), "decimal")


def parse_nhl(g):
    odds = g.get("odds") if isinstance(g.get("odds"), dict) else {}
    home, away = g.get("home"), g.get("away")
    ml = ml_dict(g.get("homeML"), g.get("awayML"))
    if ml is not None:
        side = fav_side_from_prices(ml["home"], ml["away"], True)
    else:
        dm = odds.get("ml") if isinstance(odds.get("ml"), dict) else {}
        ml = ml_dict(dm.get("home"), dm.get("away"), fmt="decimal")
        side = fav_side_from_prices(ml["home"], ml["away"], False) if ml else None
    sp = num(g.get("spread"))
    spread = None
    if sp is not None:
        if side is None:
            side = "home" if sp < 0 else "away"      # level or missing prices: trust the file's home-handicap sign
        spread = make_spread(side, sp, home, away)
        if spread and spread["line"] != 0:
            spread_prices = _pl_prices(odds.get("pl"), spread["line"])
            if spread_prices:
                spread = make_spread(side, sp, home, away, spread_prices, "decimal")
    if g.get("overUnder") is not None:
        total = total_dict(g.get("overUnder"), g.get("ouOver"), g.get("ouUnder"), "american")
    else:
        total = main_total(odds, None)
    return spread, total, ml


def parse_euro(g):
    odds = g.get("odds") if isinstance(g.get("odds"), dict) else {}
    home, away = g.get("homeName") or g.get("home"), g.get("awayName") or g.get("away")
    dm = odds.get("ml") if isinstance(odds.get("ml"), dict) else {}
    ml = ml_dict(dm.get("home"), dm.get("away"), fmt="decimal")
    side = fav_side_from_prices(dm.get("home"), dm.get("away"), False)
    spread = None
    pl = odds.get("pl")
    if side and isinstance(pl, dict):
        # keys are the HOME handicap; the favourite lays the goals, so pick the key with the matching sign (closest to the standard 1.5)
        cands = [(abs(abs(num(k)) - 1.5), k) for k in pl if num(k) is not None and ((num(k) < 0) == (side == "home")) and num(k) != 0]
        if cands:
            k = min(cands)[1]
            spread = make_spread(side, num(k), home, away, _pl_prices(pl, num(k)), "decimal")
    return spread, main_total(odds, g.get("ou")), ml


def parse_soccer(g):
    ml = ml_dict(g.get("hML"), g.get("aML"), g.get("dML"))
    return None, total_dict(g.get("ou"), None, None, None), ml


PARSERS = {"nba": parse_nba, "nhl": parse_nhl, "cfb": parse_cfb_nfl, "nfl": parse_cfb_nfl, "euhockey": parse_euro, "soccer": parse_soccer}


def odds_at(sport, g):
    if sport == "nba":
        return g.get("oddsAt") if isinstance(g.get("oddsAt"), str) else None
    o = g.get("odds")
    return o.get("at") if isinstance(o, dict) and isinstance(o.get("at"), str) else None


# ── reading the schedule files ─────────────────────────────────────────────────────────────────────────────────────
def _raw_games(data, sport):
    """Yield (league-or-None, raw game) from one parsed schedule file, whatever its container shape."""
    if not isinstance(data, dict):
        return
    if sport in ("cfb", "nfl"):
        for wk in (data.get("weeks") or {}).values():
            for g in (wk if isinstance(wk, list) else []):
                yield None, g
    elif sport == "soccer":
        for lg, lst in (data.get("leagues") or {}).items():
            for g in (lst if isinstance(lst, list) else []):
                yield str(lg), g
    else:
        for g in (data.get("games") or []):
            yield None, g


def iter_games(docs_dir=DOCS):
    """Normalised games from every schedule file that can be read: dicts with sport, league, id, date, startMs, state, home, away, homeScore, awayScore, spread, total, ml, oddsAt, source."""
    for fname, sport, league in FILES:
        try:
            with open(os.path.join(docs_dir, fname), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        for lg, g in _raw_games(data, sport):
            if not isinstance(g, dict) or g.get("id") in (None, ""):
                continue
            start = parse_ms(g.get("date"))
            home, away = g.get("home"), g.get("away")
            if sport == "euhockey":
                home, away = g.get("homeName") or home, g.get("awayName") or away
            if start is None or not home or not away or "TBD" in (home, away):
                continue
            try:
                spread, total, ml = PARSERS[sport](g)
            except Exception:                                     # a malformed game must never stop the others
                spread = total = ml = None
            hs = num(g.get("homeScore") if sport != "soccer" else g.get("hScore"))
            as_ = num(g.get("awayScore") if sport != "soccer" else g.get("aScore"))
            yield {"sport": sport, "league": league or lg, "id": str(g["id"]), "date": g.get("date"), "startMs": start, "state": norm_state(g),
                   "home": home, "away": away, "homeScore": None if hs is None else int(hs), "awayScore": None if as_ is None else int(as_),
                   "spread": spread, "total": total, "ml": ml, "oddsAt": odds_at(sport, g), "source": fname}


# ── the log ────────────────────────────────────────────────────────────────────────────────────────────────────────
def key_of(r):
    return (r.get("sport"), r.get("league"), str(r.get("id")))


def load_records(path):
    """{key: record} from the jsonl file; a missing file is empty and a bad line is skipped."""
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("id") not in (None, "") and isinstance(r.get("startMs"), (int, float)):
                    out[key_of(r)] = r
    except OSError:
        pass
    return out


def serialize(records):
    rows = sorted(records.values(), key=lambda r: (r["startMs"], str(r["id"]), str(r.get("league"))))
    return "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)


def build_record(g, now_ms, late):
    r = {"sport": g["sport"], "league": g["league"], "id": g["id"], "date": g["date"], "startMs": g["startMs"], "home": g["home"], "away": g["away"],
         "loggedAt": iso(now_ms), "spread": g["spread"], "total": g["total"], "ml": g["ml"], "source": g["source"]}
    if g["oddsAt"]:
        r["oddsAt"] = g["oddsAt"]
    if late:
        r["late"] = True
    return {k: v for k, v in r.items() if v is not None}


def _same_line(a, b):
    """Equal apart from the bookkeeping fields (loggedAt / final)."""
    skip = ("loggedAt", "final")
    return {k: v for k, v in a.items() if k not in skip} == {k: v for k, v in b.items() if k not in skip}


def update(records, games, now_ms, window_min=WINDOW_MIN):
    """Apply one run to `records` (a {key: record} dict, modified in place). Returns {'added', 'replaced', 'late', 'finalised', 'pruned'} counts."""
    stats = {"added": 0, "replaced": 0, "late": 0, "finalised": 0, "pruned": 0}
    seen = set()
    for g in games:
        k = key_of(g)
        if k in seen:
            continue                                      # soccer today + tomorrow can list the same game twice: first wins
        seen.add(k)
        old = records.get(k)
        has_line = any(g[x] is not None for x in ("spread", "total", "ml"))
        started = g["state"] != "pre" or g["startMs"] <= now_ms
        if not started:
            if not has_line or g["startMs"] - now_ms > window_min * 60000:
                continue
            new = build_record(g, now_ms, False)
            if old is not None and _same_line(old, new):
                continue                                  # idempotent: unchanged line keeps its loggedAt
            records[k] = new
            stats["replaced" if old is not None else "added"] += 1
            continue
        # started: never touch an existing line; only add the result, or a flagged late record for a game that just began
        if old is not None:
            if "final" not in old and g["state"] == "post" and g["homeScore"] is not None and g["awayScore"] is not None:
                old["final"] = {"home": g["homeScore"], "away": g["awayScore"]}
                stats["finalised"] += 1
        elif has_line and g["startMs"] >= now_ms - LATE_HOURS * 3600000:
            # the line is still a genuine pre-kickoff price when the source stamped it before the start; with no stamp (or a later one) it may be in-play, so flag it
            stamp = parse_ms(g["oddsAt"]) if g["oddsAt"] else None
            rec = build_record(g, now_ms, stamp is None or stamp >= g["startMs"])
            if g["state"] == "post" and g["homeScore"] is not None and g["awayScore"] is not None:
                rec["final"] = {"home": g["homeScore"], "away": g["awayScore"]}
            records[k] = rec
            stats["late"] += 1
    cutoff = now_ms - PRUNE_DAYS * 86400000
    for k in [k for k, r in records.items() if r["startMs"] < cutoff]:
        del records[k]
        stats["pruned"] += 1
    return stats


def run(now_ms, docs_dir=DOCS, out=OUT, window_min=WINDOW_MIN, dry_run=False):
    records = load_records(out)
    before = serialize(records)
    stats = update(records, list(iter_games(docs_dir)), now_ms, window_min)
    after = serialize(records)
    changed = after != before
    if changed and not dry_run:
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        tmp = out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(after)
        os.replace(tmp, out)
    stats.update({"records": len(records), "changed": changed})
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description="Log the latest pre-kickoff betting line per game to data/closing_lines.jsonl")
    ap.add_argument("--now", help="ISO time or epoch ms (default: the clock)")
    ap.add_argument("--docs-dir", default=DOCS)
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--window-min", type=int, default=WINDOW_MIN)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    now_ms = int(time.time() * 1000)
    if a.now:
        now_ms = parse_ms(a.now) if parse_ms(a.now) is not None else (int(a.now) if a.now.isdigit() else None)
        if now_ms is None:
            ap.error("--now must be an ISO time or epoch milliseconds")
    s = run(now_ms, a.docs_dir, a.out, a.window_min, a.dry_run)
    print("closing lines: %d added, %d replaced, %d late, %d finalised, %d pruned -> %d records%s" % (
        s["added"], s["replaced"], s["late"], s["finalised"], s["pruned"], s["records"], " (dry run)" if a.dry_run else ("" if s["changed"] else " (no change)")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
