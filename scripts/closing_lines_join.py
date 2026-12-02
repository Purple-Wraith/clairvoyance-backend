#!/usr/bin/env python3
"""Join data/closing_lines.jsonl (scripts/log_closing_lines.py) to FINISHED games so the market anchors can be fitted and model-vs-market accuracy measured.

A record is finished when it carries `final` (written by the logger when it saw the game end) or when the game is 'post' with scores in a current schedule file (matched by sport, league and id).
Each row: sport, league, id, date, startMs, home, away, finalHome, finalAway, homeMargin, totalPoints, spreadFav, spreadLine (HOME handicap; negative = home favoured), totalLine,
mlHome, mlAway, mlDraw, mlFmt, late, plus the derived results homeCoverMargin (= homeMargin + spreadLine; > 0 home covered, < 0 away covered, 0 push) and overMargin (= totalPoints - totalLine).
Lines the record does not have are None.  Records whose game is not finished yet are left out of the rows (counted as pending in --summary).

Usage:  python3 scripts/closing_lines_join.py               one JSON row per line
        python3 scripts/closing_lines_join.py --summary     counts per sport/league and the share of records missing a spread / total / moneyline
        options: --sport nba  --league liiga  --no-late (drop records first seen after kickoff)  --file PATH  --docs-dir DIR
From Python: rows = closing_lines_join.join_rows(); closing_lines_join.summary(records, rows)."""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import log_closing_lines as L  # noqa: E402


def finished_index(docs_dir=L.DOCS):
    """{(sport, league, id): (homeScore, awayScore)} for every finished game in the current schedule files."""
    out = {}
    for g in L.iter_games(docs_dir):
        if g["state"] == "post" and g["homeScore"] is not None and g["awayScore"] is not None:
            out[L.key_of(g)] = (g["homeScore"], g["awayScore"])
    return out


def _final(rec, index):
    f = rec.get("final")
    if isinstance(f, dict) and L.num(f.get("home")) is not None and L.num(f.get("away")) is not None:
        return int(f["home"]), int(f["away"])
    return index.get(L.key_of(rec))


def row_for(rec, final):
    fh, fa = final
    sp, tot, ml = rec.get("spread") or {}, rec.get("total") or {}, rec.get("ml") or {}
    margin, points = fh - fa, fh + fa
    line, tline = L.num(sp.get("line")), L.num(tot.get("line"))
    return {"sport": rec.get("sport"), "league": rec.get("league"), "id": rec.get("id"), "date": rec.get("date"), "startMs": rec.get("startMs"),
            "home": rec.get("home"), "away": rec.get("away"), "finalHome": fh, "finalAway": fa, "homeMargin": margin, "totalPoints": points,
            "spreadFav": sp.get("fav"), "spreadLine": line, "totalLine": tline,
            "mlHome": ml.get("home"), "mlAway": ml.get("away"), "mlDraw": ml.get("draw"), "mlFmt": ml.get("fmt"), "late": bool(rec.get("late")),
            "homeCoverMargin": None if line is None else margin + line, "overMargin": None if tline is None else points - tline}


def join_rows(records=None, index=None, path=L.OUT, docs_dir=L.DOCS, sport=None, league=None, include_late=True):
    """Rows for every finished logged game, sorted by startMs then id.  `records` ({key: record} or list) and `index` default to the files on disk."""
    if records is None:
        records = L.load_records(path)
    recs = list(records.values()) if isinstance(records, dict) else list(records)
    if index is None:
        index = finished_index(docs_dir)
    rows = []
    for r in recs:
        if (sport and r.get("sport") != sport) or (league and r.get("league") != league) or (not include_late and r.get("late")):
            continue
        fin = _final(r, index)
        if fin is not None:
            rows.append(row_for(r, fin))
    rows.sort(key=lambda x: (x["startMs"], str(x["id"])))
    return rows


def summary(records, rows):
    """{(sport, league): {records, finished, pending, late, noSpread, noTotal, noML}} -- the three 'no' values are shares (0-1) of ALL that league's records."""
    recs = list(records.values()) if isinstance(records, dict) else list(records)
    done = {(r["sport"], r["league"], str(r["id"])) for r in rows}
    out = {}
    for r in recs:
        s = out.setdefault((r.get("sport"), r.get("league")), {"records": 0, "finished": 0, "pending": 0, "late": 0, "_ns": 0, "_nt": 0, "_nm": 0})
        s["records"] += 1
        fin = (r.get("sport"), r.get("league"), str(r.get("id"))) in done
        s["finished" if fin else "pending"] += 1
        s["late"] += 1 if r.get("late") else 0
        s["_ns"] += 0 if r.get("spread") else 1
        s["_nt"] += 0 if r.get("total") else 1
        s["_nm"] += 0 if r.get("ml") else 1
    for s in out.values():
        n = s["records"] or 1
        s["noSpread"], s["noTotal"], s["noML"] = round(s.pop("_ns") / n, 3), round(s.pop("_nt") / n, 3), round(s.pop("_nm") / n, 3)
    return out


def format_summary(summ):
    head = "%-9s %-10s %7s %8s %7s %5s %9s %8s %6s" % ("sport", "league", "records", "finished", "pending", "late", "noSpread", "noTotal", "noML")
    lines = [head]
    tot = {"records": 0, "finished": 0, "pending": 0, "late": 0}
    for (sport, league), s in sorted(summ.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
        lines.append("%-9s %-10s %7d %8d %7d %5d %8.0f%% %7.0f%% %5.0f%%" % (sport, league, s["records"], s["finished"], s["pending"], s["late"],
                                                                           s["noSpread"] * 100, s["noTotal"] * 100, s["noML"] * 100))
        for k in tot:
            tot[k] += s[k]
    lines.append("%-9s %-10s %7d %8d %7d %5d" % ("all", "", tot["records"], tot["finished"], tot["pending"], tot["late"]))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Join the closing-line log to finished games")
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--sport")
    ap.add_argument("--league")
    ap.add_argument("--no-late", action="store_true")
    ap.add_argument("--file", default=L.OUT)
    ap.add_argument("--docs-dir", default=L.DOCS)
    a = ap.parse_args(argv)
    records = L.load_records(a.file)
    recs = [r for r in records.values() if (not a.sport or r.get("sport") == a.sport) and (not a.league or r.get("league") == a.league)
            and not (a.no_late and r.get("late"))]
    rows = join_rows(recs, None, docs_dir=a.docs_dir, sport=a.sport, league=a.league, include_late=not a.no_late)
    if a.summary:
        print(format_summary(summary(recs, rows)) if recs else "no closing lines logged yet")
    else:
        for r in rows:
            print(json.dumps(r, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
