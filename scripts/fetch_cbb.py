#!/usr/bin/env python3
"""NCAA Division I men's basketball: synchronize the season and write the files the app reads.

  docs/cbb_schedule.json    covered games: results (with halves) and the coming week with DraftKings lines (first and last seen)
  docs/cbb_teams.json       league averages, opponent-adjusted ratings, season rates, splits, standings
  docs/cbb_analytics.json   situational play-by-play numbers, shot zones, lineup stints, rotation (needs pyarrow)
  docs/cbb_shadow.json      forward log: each game's FIRST projection and price are frozen, then graded when it ends

The app never calls a provider for this sport: opening a screen, changing a line or running trials reads only these files.

  python3 scripts/fetch_cbb.py --push
  python3 scripts/fetch_cbb.py --no-download --no-scoreboard --out-dir /tmp/x     # offline rebuild from the cache

Exit codes: 0 written (or the sport is off / out of season), 1 nothing usable could be built.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _api_quota import Quota                                                                      # noqa: E402
from _cbb_build import teams_doc                                                                    # noqa: E402
from _cbb_common import (ET, ROOT, atomic_write_json, covered_conferences, covered_team_ids, eligibility, iso_now,  # noqa: E402
                         load_config, log, parse_iso, sample_gate, season_ok)
from _cbb_keyed import fill_boxes, fill_odds                                                      # noqa: E402
from _cbb_pbp import ASSUMED_LEAGUE, analyze, read_columns, read_player_box, rotation               # noqa: E402
from _cbb_ratings import build_games, recent_results, team_splits                                   # noqa: E402
from _cbb_sources import download, fetch_core_odds, fetch_upcoming, load_schedule, load_team_box    # noqa: E402
from _cbb_trial import trial_update

FILES = ("cbb_schedule.json", "cbb_teams.json", "cbb_analytics.json", "cbb_shadow.json", "cbb_trial.json")
SPLIT_KEYS = ("n", "w", "l", "offEff", "defEff", "netEff", "tempo", "off", "def")


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def merge_odds(game: dict, previous: dict | None) -> None:
    """Keep the FIRST price this pipeline ever saw next to the latest one.  A run with no price keeps the last one, marked carried."""
    prev = previous or {}
    cur = game.get("odds")
    if cur:
        game["firstOdds"] = prev.get("firstOdds") or prev.get("odds") or {k: v for k, v in cur.items() if k != "open"}
    elif prev.get("odds"):
        game["odds"] = {**prev["odds"], "carried": True}
        game["firstOdds"] = prev.get("firstOdds")


def slim_game(g: dict, elig: str) -> dict:
    out = {"id": g["id"], "date": g["date"], "day": g["day"], "state": g["state"], "neutral": g["neutral"], "confGame": g["confGame"],
           "elig": elig, "home": g["home"]["id"], "away": g["away"]["id"]}
    if g.get("venue"):
        out["venue"] = g["venue"]
    if g.get("note"):
        out["note"] = g["note"]
    if g.get("status") and g["status"] not in ("STATUS_SCHEDULED", "STATUS_FINAL"):
        out["status"] = g["status"]
    if g["state"] == "post":
        out["hs"], out["as"] = g["home"]["score"], g["away"]["score"]
        out["hp"], out["ap"] = g["home"]["periods"], g["away"]["periods"]
    for k in ("odds", "firstOdds"):
        if g.get(k):
            out[k] = g[k]
    return out


def build_schedule(season_games: list[dict], live: list[dict], covered: set, cfg: dict, prev_doc: dict, failed_days: list, now: datetime) -> list[dict]:
    """Season file + scoreboard (newer) -> the games the app needs.  Eligibility 'skip' games are left out."""
    by_id = {g["id"]: dict(g) for g in season_games}
    for g in live:                                     # the scoreboard is newer for status, time, scores and lines
        by_id[g["id"]] = {**by_id.get(g["id"], {}), **g}
    prev = {g["id"]: g for g in (prev_doc.get("games") or [])}
    until = (now.astimezone(ET) + timedelta(days=cfg.get("upcomingDays", 7))).strftime("%Y-%m-%d")
    out = []
    for g in by_id.values():
        if not season_ok(g, cfg):
            continue
        elig = eligibility(g, covered)
        if elig == "skip":
            continue
        if g["state"] != "post" and g["day"] > until:
            continue
        if g["state"] != "post":
            merge_odds(g, prev.get(g["id"]))
        elif prev.get(g["id"], {}).get("odds"):       # a finished game keeps the last lines seen before tip-off
            g["odds"], g["firstOdds"] = prev[g["id"]]["odds"], prev[g["id"]].get("firstOdds")
        out.append(slim_game(g, elig))
    have = {g["id"] for g in out}
    for g in prev.values():                            # a failed day must not drop its games
        if g["id"] not in have and g.get("day") in failed_days:
            out.append({**g, "carried": True})
    out.sort(key=lambda g: (g["date"], g["id"]))
    return out


def name_missing(schedule_games: list[dict], source_games: list[dict], teams: dict) -> None:
    """An opponent with no entry in the team file (no finished Division I game yet, or not Division I) still needs a name on its card."""
    known = {}
    for g in source_games:
        for side in ("home", "away"):
            t = g[side]
            if t.get("id") and t.get("name"):
                known[t["id"]] = (t["name"], t.get("abbr") or "")
    for g in schedule_games:
        for side in ("home", "away"):
            if g[side] not in teams and g[side] in known:
                g[side + "Name"], g[side + "Abbr"] = known[g[side]]


def team_meta(all_games: list[dict]) -> dict:
    meta = {}
    for g in all_games:
        for side in ("home", "away"):
            t = g[side]
            if t["id"] and t["conf"] and t["id"] not in meta:
                meta[t["id"]] = {"name": t["name"], "full": t.get("full") or t["name"], "abbr": t["abbr"], "conf": t["conf"]}
    return meta


def build_teams(games: list[dict], sched: list[dict], covered: set, cfg: dict, pbp_league: dict, fitted: dict) -> dict:
    doc = teams_doc(games, cfg, pbp_league)          # every D-I team: a covered team's opponent is judged from its own season
    confs, meta = covered_conferences(cfg), team_meta(sched)
    for tid, t in doc["teams"].items():
        m = meta.get(tid, {"name": tid, "full": tid, "abbr": "", "conf": ""})
        t.update(m)
        t["covered"] = tid in covered
        w = l = cw = cl = 0
        for g in sched:
            if g["state"] != "post" or not season_ok(g, cfg):
                continue
            for side, other in (("home", "away"), ("away", "home")):
                if g[side]["id"] == tid and g[side]["score"] is not None and g[other]["score"] is not None:
                    won = g[side]["score"] > g[other]["score"]
                    w, l = w + won, l + (not won)
                    if g["confGame"]:
                        cw, cl = cw + won, cl + (not won)
        t["record"], t["confRecord"] = [w, l], [cw, cl]
        if t["covered"]:
            t["splits"] = {k: {x: v[x] for x in SPLIT_KEYS if x in v} for k, v in team_splits(games, tid).items()}
            t["recent"] = recent_results(games, tid)
    doc["conferences"] = confs
    doc["fitted"] = fitted
    return doc


# ── forward log ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def shadow_update(log_doc: dict, sched_games: list[dict], teams: dict, cfg: dict, now: datetime, run_engine=None) -> dict:
    """Freeze each eligible game's first projection (never overwritten), track the last price seen, grade finished games."""
    entries = log_doc.get("games") or {}
    todo = []
    for g in sched_games:
        gid = g["id"]
        e = entries.get(gid)
        tip = parse_iso(g["date"])
        if g["state"] == "pre" and tip and tip > now:
            h, a = teams["teams"].get(g["home"]), teams["teams"].get(g["away"])
            if not h or not a:
                continue
            gate = sample_gate(h["n"], a["n"], cfg)
            # freeze the projection WITH the first price (a like-for-like comparison), or on game day if no price ever appears
            due = bool(g.get("odds")) or g["day"] <= now.astimezone(ET).strftime("%Y-%m-%d")
            if e is None and gate != "collect" and due:
                todo.append((g, h, a, gate))
            elif e is not None and g.get("odds") and not g["odds"].get("carried"):
                e["lastPrice"] = {k: v for k, v in g["odds"].items() if k != "open"}
        elif g["state"] == "post" and e is not None and "final" not in e:
            e["final"] = [g.get("hs"), g.get("as")]
    if todo:
        results = (run_engine or node_engine)(cfg, teams, [g for g, _h, _a, _t in todo])
        for g, h, a, gate in todo:
            r = results.get(g["id"])
            if not r:
                continue
            entries[g["id"]] = {
                "day": g["day"], "tip": g["date"], "home": g["home"], "away": g["away"], "neutral": g["neutral"], "gate": gate,
                "madeAt": iso_now(now), "model": cfg["model"]["version"], "hash": r.get("hash"),
                "inputs": {s: {k: t[k] for k in ("adjO", "adjD", "adjT", "n")} for s, t in (("home", h), ("away", a))},
                "pHome": round(r["pHome"], 4), "margin": round(r["margin"], 2), "total": round(r["total"], 2),
                "firstPrice": {k: v for k, v in (g.get("odds") or {}).items() if k != "open"} or None,
            }
            if entries[g["id"]]["firstPrice"] and not g["odds"].get("carried"):
                entries[g["id"]]["lastPrice"] = dict(entries[g["id"]]["firstPrice"])
    return {"generated_at": iso_now(now), "season": cfg["seasonLabel"], "games": entries}


def node_engine(cfg: dict, teams: dict, games: list[dict]) -> dict:
    req = [{"id": g["id"], "day": "now", "home": g["home"], "away": g["away"], "neutral": g["neutral"],
            **({"trial": g["trial"]} if g.get("trial") else {})} for g in games]
    payload = json.dumps({"cfg": cfg, "fitted": teams.get("fitted") or {}, "trials": 10000, "docs": {"now": teams}, "games": req})
    try:
        r = subprocess.run(["node", str(ROOT / "scripts" / "cbb_node_runner.js")], input=payload, capture_output=True, text=True,
                           timeout=1800, check=True)
        return json.loads(r.stdout)["results"]
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        log(f"simulator unavailable, no new projections logged: {exc}")
        return {}


def closing_line(game_id: str) -> dict:
    """ESPN's recorded DraftKings close for a finished game ({} when unavailable: it is asked again on a later run)."""
    try:
        return fetch_core_odds(game_id).get("close") or {}
    except Exception as exc:
        log(f"closing line unavailable for {game_id}: {exc}")
        return {}


# ── orchestration ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def main(argv=None, *, now: datetime | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out-dir", default=str(ROOT / "docs"))
    ap.add_argument("--cache", default=str(ROOT / "data" / "cbb_cache"))
    ap.add_argument("--no-download", action="store_true", help="use the cached bulk files")
    ap.add_argument("--no-scoreboard", action="store_true", help="skip ESPN: no new lines or live status")
    ap.add_argument("--no-pbp", action="store_true")
    ap.add_argument("--no-shadow", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--push", action="store_true")
    a = ap.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    cfg = load_config()
    today = now.astimezone(ET).strftime("%Y-%m-%d")
    if not cfg.get("enabled"):
        log("disabled in docs/cbb_config.json -- nothing to do")
        return 0
    if not (cfg["firstDate"] <= today <= cfg["lastDate"]):
        log(f"outside the {cfg['seasonLabel']} season window -- nothing to do")
        return 0
    out, cache, season = Path(a.out_dir), Path(a.cache), cfg["season"]
    prev = {n: read_json(out / n, {}) for n in FILES}
    sources, skipped, stale = [], [], []

    wanted = ["schedule", "team_box"] + ([] if a.no_pbp else ["pbp", "player_box"])
    paths = {}
    from _cbb_sources import FILES as REMOTE
    for kind in wanted:
        name = REMOTE[kind][1].format(y=season)
        r = ({"path": cache / name if (cache / name).exists() else None, "changed": False, "lastModified": None, "error": None}
             if a.no_download else download(kind, season, cache))
        paths[kind] = r["path"]
        sources.append({"name": f"hoopR {kind}", "lastModified": r["lastModified"], "changed": r["changed"], "error": r["error"]})
        if r["error"]:
            stale.append(f"hoopR {kind}: {r['error']}")
    if not paths.get("schedule") or not paths.get("team_box"):
        log("no schedule or box scores (download failed and nothing cached) -- keeping the previous files")
        return 1

    sched = load_schedule(paths["schedule"])
    quota = Quota(cache, cfg["budgets"], clock=lambda: now)
    meta = team_meta(sched)
    names = {tid: {m["name"], m["full"], f"{m['name']} {m['full'].replace(m['name'], '').strip()}"} for tid, m in meta.items()}
    boxes = load_team_box(paths["team_box"])
    games = build_games(sched, boxes, season_ok, cfg)
    missing = [g for g in games if not g["home"]["box"] or not g["away"]["box"]]
    filled = fill_boxes(missing, names, quota, season)
    if filled:
        boxes.update({k: {**v, "season": season} for k, v in filled.items()})
        games = build_games(sched, boxes, season_ok, cfg)
    if not games:
        log("no finished Division I games for this season in the bulk files -- keeping the previous files")
        return 1
    covered = covered_team_ids(sched, cfg)
    latest = max(g["day"] for g in games)
    if latest < (now.astimezone(ET) - timedelta(days=4)).strftime("%Y-%m-%d"):
        stale.append(f"newest finished game in the bulk file is {latest}")
    quarantined = [g["id"] for g in games if g["quarantined"]]

    live, failed_days = [], []
    if not a.no_scoreboard:
        live, failed_days = fetch_upcoming(cfg.get("upcomingDays", 7), season, now)
        sources.append({"name": "ESPN scoreboard", "days": cfg.get("upcomingDays", 7) + 1, "failedDays": failed_days})
        if failed_days:
            stale.append(f"ESPN scoreboard failed for {len(failed_days)} day(s); previous entries kept")
        covered |= covered_team_ids(live, cfg)
    else:
        skipped.append("ESPN scoreboard (turned off for this run)")
    schedule_games = build_schedule(sched, live, covered, cfg, prev["cbb_schedule.json"], failed_days, now)
    odds_api = fill_odds(schedule_games, names, quota, now) if not a.no_scoreboard else {"error": "off for this run"}

    # ── play-by-play: situational analytics and the simulator's league constants ──
    pbp_league, analytics = dict(ASSUMED_LEAGUE), None
    old_league = (prev["cbb_teams.json"].get("league") or {}).get("pbp")
    cols = read_columns(paths["pbp"]) if paths.get("pbp") else None
    if cols:
        starters, players = {}, read_player_box(paths["player_box"]) if paths.get("player_box") else None
        for r in players or []:
            if r["starter"]:
                starters.setdefault((str(r["game_id"]), str(r["team_id"])), set()).add(r["athlete_id"])
        res = analyze(cols, {g["id"] for g in games}, starters)
        pbp_league = res["league"]
        rot = rotation(players or [], {g["id"]: g["date"] for g in games})
        names = {}
        for r in rot.values():
            names.update(r.pop("allNames"))
        analytics = {"generated_at": iso_now(now), "season": cfg["seasonLabel"], "coverage": res["coverage"],
                     "teams": {t: {**res["teams"].get(t, {}), "rotation": rot.get(t), "lineups": res["stints"].get(t, [])}
                               for t in covered if t in res["teams"]},
                     "players": {}}
        used = {str(p) for t in analytics["teams"].values() for line in t["lineups"] for p in line["players"]}
        analytics["players"] = {k: v for k, v in names.items() if k in used}
    else:
        if old_league and old_league.get("source", "").startswith("pbp"):
            pbp_league = old_league
            stale.append("play-by-play unavailable: league constants kept from the last good run")
        else:
            skipped.append("situational analytics and measured league constants (play-by-play unavailable)")

    fitted = (read_json(ROOT / "docs" / "cbb_validation.json", {}) or {}).get("fitted") or {}
    teams = build_teams(games, sched, covered, cfg, pbp_league, fitted)
    teams = {"generated_at": iso_now(now), "season": cfg["seasonLabel"], "throughDay": latest, **teams}
    name_missing(schedule_games, sched + live, teams["teams"])
    upcoming = [g for g in schedule_games if g["state"] == "pre"]
    schedule = {
        "generated_at": iso_now(now), "season": cfg["seasonLabel"],
        "status": {"sources": sources, "stale": stale, "skipped": skipped, "quarantinedBoxScores": quarantined,
                   "upcoming": len(upcoming), "priced": sum(1 for g in upcoming if g.get("odds")),
                   "keyed": {"theOddsApi": {**quota.status("oddsApi"), "lastRun": odds_api},
                             "collegeBasketballData": {**quota.status("cbbd"), "boxesFilled": len(filled)}}},
        "games": schedule_games,
    }
    if a.dry_run:
        log(f"dry run: {len(schedule_games)} games, {len(teams['teams'])} teams, {schedule['status']['priced']} priced")
        return 0
    atomic_write_json(out / "cbb_schedule.json", schedule)
    atomic_write_json(out / "cbb_teams.json", teams)
    written = ["cbb_schedule.json", "cbb_teams.json"]
    if analytics:
        atomic_write_json(out / "cbb_analytics.json", analytics)
        written.append("cbb_analytics.json")
    if not a.no_shadow:
        atomic_write_json(out / "cbb_shadow.json", shadow_update(prev["cbb_shadow.json"], schedule_games, teams, cfg, now))
        written.append("cbb_shadow.json")
        atomic_write_json(out / "cbb_trial.json", trial_update(prev["cbb_trial.json"], schedule_games, teams, cfg, now, node_engine, closing_line))
        written.append("cbb_trial.json")
    log(f"wrote {', '.join(written)}: {len(schedule_games)} games ({len(upcoming)} upcoming, {schedule['status']['priced']} priced), "
        f"{len(teams['teams'])} teams, through {latest}")
    for s in stale + skipped:
        log(f"  note: {s}")
    if a.push:
        from _git_publish import publish
        if not publish([str(out / n) for n in written], "chore: refresh NCAAB schedule, ratings and analytics", log=log):
            log("push failed; the workflow's publish step retries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
