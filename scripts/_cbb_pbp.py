"""Everything read from ordered events: league constants for the simulator, situational team analytics, shot zones and lineup stints.

Needs pyarrow (the play-by-play is published as parquet).  Without it the pipeline still runs; the app says these sections are
unavailable and the simulator uses the labelled ASSUMED constants below.

The play-by-play file also carries ESPN's spread and win probability columns.  They are deliberately NOT read: nothing from a market
or an outside model may reach a prediction through this door.

Definitions (also in NCAAB.md):
  first five / last five  regulation only: first 5:00 of the first half, last 5:00 of the second half
  garbage time            second half or later with (margin >= 25 and <= 10:00 left) or (>= 20 and <= 5:00) or (>= 15 and <= 2:00),
                          judged at the START of each possession
  run                     10 or more unanswered points
  drought                 4:00 or more of game clock between a team's scores
  comeback                won after trailing by 10 or more;   lead held: won after leading by 10 or more
  blowout                 final margin of 20 or more
  late fouling            intentional or personal fouls by the trailing team (down 1-10) in the last 2:00 of the second half
  rim / short / mid       two-point attempts within 4 ft / 4-14 ft / beyond 14 ft
  corner three            three-point attempt within 14 ft of the baseline
"""
from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path

PBP_COLUMNS = [
    "game_id", "game_play_number", "period_number", "clock_minutes", "clock_seconds", "team_id", "offense_team_id", "possession_number",
    "home_team_id", "away_team_id", "home_score", "away_score", "score_value", "scoring_play", "points_attempted", "is_field_goal",
    "is_made_shot", "shot_distance", "coordinate_x", "coordinate_y", "is_free_throw", "ft_number", "ft_trip_kind", "foul_class",
    "is_intentional_foul", "is_offensive_rebound", "is_rebound", "is_turnover", "is_second_chance_possession", "is_transition",
    "seconds_into_possession", "is_substitution", "sub_in_player_id", "sub_out_player_id", "athlete_id_1",
]

# Used only when the play-by-play cannot be read.  These are modelling assumptions, not fitted values, and every output says so.
ASSUMED_LEAGUE = {
    "source": "assumed",
    "possessionSeconds": [5, 7, 8, 9, 10, 11, 13, 14, 15, 16, 17, 18, 20, 21, 22, 23, 25, 26, 28, 29, 30],
    "ftShootingShare": 0.6, "nonShootingFoulPerChance": 0.10, "andOnePerMake": 0.06, "orbAfterFt": 0.13,
    "late": {"trail3Mult": 1.3, "trailSecMult": 0.7, "leadSecMult": 1.3, "foulProb": 0.5},
    "pppVar": 1.3,
}

ZONES = ("rim", "short", "mid", "corner3", "arc3")


def read_columns(path: Path) -> dict | None:
    try:
        import pyarrow.parquet as pq
    except ImportError:
        return None
    return pq.read_table(path, columns=PBP_COLUMNS).to_pydict()


def read_player_box(path: Path) -> list[dict] | None:
    try:
        import pyarrow.parquet as pq
    except ImportError:
        return None
    t = pq.read_table(path, columns=["game_id", "team_id", "athlete_id", "athlete_display_name", "starter", "minutes", "points",
                                     "did_not_play"]).to_pydict()
    keys = list(t)
    return [dict(zip(keys, row)) for row in zip(*(t[k] for k in keys))]


def zone_of(distance, points, x) -> str | None:
    if distance is None or points not in (2, 3):
        return None
    if points == 3:
        return "corner3" if x is not None and abs(x) >= 33 else "arc3"
    return "rim" if distance <= 4 else "short" if distance <= 14 else "mid"


def is_garbage(period: int, remaining: float, margin: float) -> bool:
    m = abs(margin)
    return period >= 2 and ((m >= 25 and remaining <= 600) or (m >= 20 and remaining <= 300) or (m >= 15 and remaining <= 120))


def _quantiles(values: list[float], n: int = 21) -> list[float]:
    s = sorted(values)
    return [round(s[min(len(s) - 1, int(i / (n - 1) * (len(s) - 1) + 0.5))], 1) for i in range(n)]


def _bucket():
    return {"pts": 0, "poss": 0, "sec": 0.0}


def _add(b: dict, pts: int, sec: float):
    b["pts"] += pts
    b["poss"] += 1
    b["sec"] += sec


def _team_record():
    return {
        "off": defaultdict(_bucket), "def": defaultdict(_bucket),
        "zonesOff": defaultdict(lambda: [0, 0]), "zonesDef": defaultdict(lambda: [0, 0]), "fga": 0, "fgaLocated": 0,
        "source": defaultdict(int), "games": 0, "runsFor": 0, "runsAgainst": 0, "droughts": 0, "droughtsForced": 0,
        "trailed10": 0, "comebacks": 0, "led10": 0, "held10": 0, "blowoutW": 0, "blowoutL": 0, "otGames": 0, "lateFouls": 0,
        "half": {"h1For": 0, "h1Against": 0, "h2For": 0, "h2Against": 0},
    }


def analyze(cols: dict, game_ids: set[str], starters: dict[tuple[str, str], set] | None = None) -> dict:
    """cols = column lists (PBP_COLUMNS); only games in `game_ids` are used.  -> {league, teams, stints, coverage}."""
    rows_by_game: dict[str, list[int]] = defaultdict(list)
    for i, gid in enumerate(cols["game_id"]):
        g = str(gid)
        if g in game_ids:
            rows_by_game[g].append(i)

    teams: dict[str, dict] = defaultdict(_team_record)
    lineups: dict[str, dict] = defaultdict(lambda: defaultdict(lambda: {"sec": 0.0, "offPoss": 0, "defPoss": 0, "for": 0, "against": 0}))
    stint_ok = stint_all = 0
    durations: list[float] = []
    poss_pts: list[int] = []
    nsf = chances = and_one = makes = 0
    ft_trips = defaultdict(int)
    late = {"trail3A": 0, "trailFga": 0, "allFga": 0, "all3A": 0, "trailSec": [], "leadSec": [], "allSec": [], "foulOpp": 0, "fouled": 0}
    C = cols

    for gid, idx in rows_by_game.items():
        idx.sort(key=lambda i: C["game_play_number"][i] or 0)
        home = next((str(C["home_team_id"][i]) for i in idx if C["home_team_id"][i] is not None), None)
        away = next((str(C["away_team_id"][i]) for i in idx if C["away_team_id"][i] is not None), None)
        if not home or not away:
            continue
        other = {home: away, away: home}
        score = {home: 0, away: 0}
        last_score_at = {home: 0.0, away: 0.0}
        run_team, run_pts, run_counted = None, 0, False
        max_lead = {home: 0, away: 0}
        max_period = 1
        fouled_late: dict[str, int] = defaultdict(int)
        on: dict[str, set] = {t: set((starters or {}).get((gid, t), ())) for t in other}
        possessions: dict = {}          # number -> record
        order: list = []

        for i in idx:
            period = int(C["period_number"][i] or 1)
            max_period = max(max_period, period)
            mins, secs = C["clock_minutes"][i], C["clock_seconds"][i]
            remaining = (mins or 0) * 60 + (secs or 0)
            elapsed = (period - 1) * 1200 + (1200 - remaining) if period <= 2 else 2400 + (period - 3) * 300 + (300 - remaining)
            tid = None if C["team_id"][i] is None else str(C["team_id"][i])
            off = None if C["offense_team_id"][i] is None else str(C["offense_team_id"][i])
            pn = C["possession_number"][i]

            if C["is_substitution"][i]:
                if tid in on:
                    if C["sub_in_player_id"][i] is not None:
                        on[tid].add(C["sub_in_player_id"][i])
                    if C["sub_out_player_id"][i] is not None:
                        on[tid].discard(C["sub_out_player_id"][i])
                continue

            if pn is not None and off in other:
                p = possessions.get(pn)
                if p is None:
                    p = possessions[pn] = {"off": off, "pts": 0, "period": period, "startRem": remaining, "margin": score[off] - score[other[off]],
                                           "sec": 0.0, "second": False, "transition": False, "lineOff": frozenset(on[off]),
                                           "lineDef": frozenset(on[other[off]]), "startElapsed": elapsed}
                    order.append(pn)
                p["sec"] = max(p["sec"], float(C["seconds_into_possession"][i] or 0))
                p["second"] = p["second"] or bool(C["is_second_chance_possession"][i])
                p["transition"] = p["transition"] or bool(C["is_transition"][i])

            if C["is_field_goal"][i] and tid in other:
                z = zone_of(C["shot_distance"][i], C["points_attempted"][i], C["coordinate_x"][i])
                made = bool(C["is_made_shot"][i])
                teams[tid]["fga"] += 1
                if z:
                    teams[tid]["fgaLocated"] += 1
                    teams[tid]["zonesOff"][z][0] += made
                    teams[tid]["zonesOff"][z][1] += 1
                    teams[other[tid]]["zonesDef"][z][0] += made
                    teams[other[tid]]["zonesDef"][z][1] += 1
                makes += made
                three = C["points_attempted"][i] == 3
                late["allFga"] += 1
                late["all3A"] += three
                if period == 2 and remaining <= 120 and -10 <= score[tid] - score[other[tid]] < 0:
                    late["trailFga"] += 1
                    late["trail3A"] += three

            if C["is_free_throw"][i]:
                if C["ft_number"][i] == 1:
                    ft_trips[C["ft_trip_kind"][i]] += 1
                    and_one += C["ft_trip_kind"][i] == "and_one"

            fc = C["foul_class"][i]
            if fc == "personal" and tid in other and off in other and tid != off:
                nsf += 1
            if period == 2 and remaining <= 120 and tid in other and (fc == "personal" or C["is_intentional_foul"][i]):
                if -10 <= score[tid] - score[other[tid]] < 0:
                    teams[tid]["lateFouls"] += 1
                    fouled_late[pn] += 1

            new_home, new_away = C["home_score"][i], C["away_score"][i]
            if C["scoring_play"][i] and tid in other and new_home is not None and new_away is not None:
                value = int(C["score_value"][i] or 0)
                gap = elapsed - last_score_at[tid]
                if gap >= 240 and period <= 2:
                    teams[tid]["droughts"] += 1
                    teams[other[tid]]["droughtsForced"] += 1
                last_score_at[tid] = elapsed
                if run_team != tid:
                    run_team, run_pts, run_counted = tid, 0, False
                run_pts += value
                if run_pts >= 10 and not run_counted:
                    teams[tid]["runsFor"] += 1
                    teams[other[tid]]["runsAgainst"] += 1
                    run_counted = True
                score[home], score[away] = int(new_home), int(new_away)
                for t in other:
                    max_lead[t] = max(max_lead[t], score[t] - score[other[t]])
                if pn in possessions and possessions[pn]["off"] == tid:
                    p = possessions[pn]
                    p["pts"] += value
                    if value == 1:
                        teams[tid]["source"]["ft"] += 1
                    else:
                        z = zone_of(C["shot_distance"][i], value, C["coordinate_x"][i])
                        teams[tid]["source"]["three" if value == 3 else "rim" if z == "rim" else "mid"] += value
                    if p["second"]:
                        teams[tid]["source"]["secondChance"] += value
                    if p["transition"]:
                        teams[tid]["source"]["transition"] += value

        # ── possessions of this game ──
        for pn in order:
            p = possessions[pn]
            off, de = p["off"], other[p["off"]]
            period, rem, margin, sec = p["period"], p["startRem"], p["margin"], p["sec"]
            chances += 1
            poss_pts.append(p["pts"])
            keys = ["all", "h1" if period == 1 else "h2" if period == 2 else "ot",
                    "lead" if margin > 0 else "trail" if margin < 0 else "tied"]
            if period == 1 and rem > 900:
                keys.append("first5")
            if period == 2 and rem <= 300:
                keys.append("last5")
            if not is_garbage(period, rem, margin):
                keys.append("clean")
            for k in keys:
                _add(teams[off]["off"][k], p["pts"], sec)
            dkeys = [("trail" if k == "lead" else "lead" if k == "trail" else k) for k in keys]
            for k in dkeys:
                _add(teams[de]["def"][k], p["pts"], sec)
            if 0 < sec <= 45:
                if period == 2 and rem <= 120:
                    if -10 <= margin < 0:
                        late["trailSec"].append(sec)
                    elif 0 < margin <= 10:
                        if not fouled_late.get(pn):              # a fouled possession is cut short: it says nothing about pace
                            late["leadSec"].append(sec)
                        late["foulOpp"] += 1
                        late["fouled"] += bool(fouled_late.get(pn))
                else:
                    durations.append(sec)
                    late["allSec"].append(sec)
            for team, line, is_off in ((off, p["lineOff"], True), (de, p["lineDef"], False)):
                stint_all += 1
                if len(line) != 5:
                    continue
                stint_ok += 1
                s = lineups[team][line]
                if is_off:
                    s["offPoss"] += 1
                    s["for"] += p["pts"]
                else:
                    s["defPoss"] += 1
                    s["against"] += p["pts"]
                s["sec"] += sec
        # ── game-level results ──
        final = {home: score[home], away: score[away]}
        for t in other:
            rec = teams[t]
            o = other[t]
            rec["games"] += 1
            won = final[t] > final[o]
            margin = final[t] - final[o]
            if max_lead[o] >= 10:
                rec["trailed10"] += 1
                rec["comebacks"] += won
            if max_lead[t] >= 10:
                rec["led10"] += 1
                rec["held10"] += won
            if abs(margin) >= 20:
                rec["blowoutW" if margin > 0 else "blowoutL"] += 1
            rec["otGames"] += max_period > 2
        for t in other:
            for p in possessions.values():
                if p["period"] == 1 or p["period"] == 2:
                    half = "h1" if p["period"] == 1 else "h2"
                    teams[t]["half"][half + ("For" if p["off"] == t else "Against")] += p["pts"]

    league = _league(durations, poss_pts, ft_trips, nsf, chances, and_one, makes, late, cols, rows_by_game)
    return {
        "league": league,
        "teams": {t: _finish_team(r) for t, r in teams.items()},
        "stints": {t: _finish_lineups(v) for t, v in lineups.items()},
        "coverage": {
            "games": len(rows_by_game),
            "shotsLocated": round(sum(r["fgaLocated"] for r in teams.values()) / max(1, sum(r["fga"] for r in teams.values())), 4),
            "lineupPossessions": round(stint_ok / max(1, stint_all), 4),
        },
    }


def _league(durations, poss_pts, ft_trips, nsf, chances, and_one, makes, late, cols, rows_by_game) -> dict:
    if len(durations) < 2000 or not poss_pts:
        return dict(ASSUMED_LEAGUE)
    # offensive rebound share after a missed last free throw, counted from the events directly
    miss = orb = 0
    for idx in rows_by_game.values():
        pending = False
        for i in idx:
            if cols["is_free_throw"][i]:
                pending = not cols["scoring_play"][i]
            elif pending and cols["is_rebound"][i]:
                miss += 1
                orb += bool(cols["is_offensive_rebound"][i])
                pending = False
    shooting = ft_trips.get("shooting", 0)
    bonus = ft_trips.get("bonus", 0)
    mean = sum(poss_pts) / len(poss_pts)
    med = lambda v: sorted(v)[len(v) // 2] if v else None
    avg = lambda v: sum(v) / len(v) if v else None
    base_sec = avg(late["allSec"]) or 17.0
    base3 = late["all3A"] / max(1, late["allFga"])
    return {
        "source": "pbp-2026-27",
        "possessionSeconds": _quantiles(durations),
        "ftShootingShare": round(shooting / max(1, shooting + bonus), 4),
        "nonShootingFoulPerChance": round(nsf / max(1, chances), 4),
        "andOnePerMake": round(and_one / max(1, makes), 4),
        "orbAfterFt": round(orb / max(1, miss), 4),
        "late": {
            "trail3Mult": round((late["trail3A"] / max(1, late["trailFga"])) / max(1e-9, base3), 3),
            "trailSecMult": round((avg(late["trailSec"]) or base_sec) / base_sec, 3),
            "leadSecMult": round((avg(late["leadSec"]) or base_sec) / base_sec, 3),
            "foulProb": round(late["fouled"] / max(1, late["foulOpp"]), 3),
        },
        "pppVar": round(sum((p - mean) ** 2 for p in poss_pts) / len(poss_pts), 4),
    }


def _eff(b):
    return None if not b["poss"] else round(100 * b["pts"] / b["poss"], 1)


def _finish_team(r: dict) -> dict:
    out = {"games": r["games"]}
    for side in ("off", "def"):
        out[side] = {k: {"eff": _eff(b), "poss": b["poss"], "sec": round(b["sec"] / b["poss"], 1) if b["poss"] else None}
                     for k, b in r[side].items()}
    for side in ("zonesOff", "zonesDef"):
        total = sum(v[1] for v in r[side].values())
        out[side] = {z: {"fga": v[1], "fg": round(v[0] / v[1], 3), "share": round(v[1] / total, 3),
                         "eps": round(v[0] / v[1] * (3 if z.endswith("3") else 2), 3)}
                     for z, v in r[side].items() if v[1]}
    out["shotCoverage"] = round(r["fgaLocated"] / r["fga"], 3) if r["fga"] else None
    total = sum(v for k, v in r["source"].items() if k in ("rim", "mid", "three", "ft"))
    out["scoring"] = {k: round(v / total, 3) for k, v in r["source"].items()} if total else {}
    for k in ("runsFor", "runsAgainst", "droughts", "droughtsForced", "trailed10", "comebacks", "led10", "held10", "blowoutW",
              "blowoutL", "otGames", "lateFouls"):
        out[k] = r[k]
    out["half"] = {k: round(v / r["games"], 1) for k, v in r["half"].items()} if r["games"] else {}
    return out


def _finish_lineups(v: dict) -> list[dict]:
    rows = []
    for line, s in v.items():
        if s["offPoss"] + s["defPoss"] < 20:
            continue
        rows.append({"players": sorted(line, key=str), "min": round(s["sec"] / 60, 1), "offPoss": s["offPoss"], "defPoss": s["defPoss"],
                     "offEff": round(100 * s["for"] / s["offPoss"], 1) if s["offPoss"] else None,
                     "defEff": round(100 * s["against"] / s["defPoss"], 1) if s["defPoss"] else None})
    rows.sort(key=lambda x: -(x["offPoss"] + x["defPoss"]))
    for x in rows:
        x["netEff"] = None if x["offEff"] is None or x["defEff"] is None else round(x["offEff"] - x["defEff"], 1)
    return rows[:5]


def rotation(player_rows: list[dict], game_order: dict[str, str]) -> dict:
    """Per team: bench share of points and minutes (players who did not start), and rotation continuity -- the share of the last
    five games' minutes played by the season's top eight by minutes.  A missing appearance is never read as an injury."""
    by_team: dict[str, list[dict]] = defaultdict(list)
    for r in player_rows:
        if str(r["game_id"]) in game_order and not r.get("did_not_play") and r.get("minutes"):
            by_team[str(r["team_id"])].append(r)
    out = {}
    for team, rows in by_team.items():
        mins = sum(r["minutes"] for r in rows)
        pts = sum((r.get("points") or 0) for r in rows)
        per, names = defaultdict(float), {}
        for r in rows:
            per[r["athlete_id"]] += r["minutes"]
            names[r["athlete_id"]] = r.get("athlete_display_name")
        top8 = {a for a, _m in sorted(per.items(), key=lambda kv: -kv[1])[:8]}
        last5 = set(sorted({str(r["game_id"]) for r in rows}, key=lambda g: game_order[g])[-5:])
        recent = [r for r in rows if str(r["game_id"]) in last5]
        rm = sum(r["minutes"] for r in recent)
        out[team] = {
            "benchPts": round(sum((r.get("points") or 0) for r in rows if not r.get("starter")) / pts, 3) if pts else None,
            "benchMin": round(sum(r["minutes"] for r in rows if not r.get("starter")) / mins, 3) if mins else None,
            "continuity": round(sum(r["minutes"] for r in recent if r["athlete_id"] in top8) / rm, 3) if rm else None,
            "names": {str(a): names[a] for a in top8},
            "allNames": {str(a): n for a, n in names.items()},
        }
    return out
