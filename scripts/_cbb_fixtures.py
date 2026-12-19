"""Made-up season used by the NCAAB tests (no network, no real teams' numbers)."""
from __future__ import annotations

import random

CONF = {"1": "23", "2": "23", "3": "7", "4": "7", "5": "2", "6": "2", "7": "", "8": "41", "9": "41"}   # 7 = not Division I, 8/9 = uncovered
NAMES = {"1": "Alder", "2": "Birch", "3": "Cedar", "4": "Dogwood", "5": "Elm", "6": "Fir", "7": "Gum College", "8": "Hazel", "9": "Ivy"}


def team(tid, score=None, periods=None):
    return {"id": tid, "name": NAMES[tid], "full": f"{NAMES[tid]} Owls", "abbr": NAMES[tid][:3].upper(), "conf": CONF[tid], "score": score,
            "periods": periods or []}


def game(gid, day, home, away, hs=None, as_=None, *, season="2027", season_type="2", neutral=False, note="", status=None, tournament=""):
    done = hs is not None
    return {"id": str(gid), "date": f"{day}T23:00:00Z", "day": day, "season": season, "seasonType": season_type, "tournamentId": tournament,
            "note": note, "neutral": neutral, "confGame": CONF[home] == CONF[away], "venue": "", "status": status or ("STATUS_FINAL" if done else "STATUS_SCHEDULED"),
            "state": "post" if done else "pre",
            "home": team(home, hs, [hs // 2, hs - hs // 2] if done else []), "away": team(away, as_, [as_ // 2, as_ - as_ // 2] if done else [])}


def box(pts, rng):
    fg3m, ftm = rng.randint(4, 10), rng.randint(8, 16)
    fg2m = max(5, (pts - ftm - 3 * fg3m) // 2)
    ftm = pts - 2 * fg2m - 3 * fg3m
    fgm = fg2m + fg3m
    return {"fgm": fgm, "fga": fgm + rng.randint(24, 34), "fg3m": fg3m, "fg3a": fg3m + rng.randint(9, 16), "ftm": ftm, "fta": ftm + rng.randint(2, 8),
            "orb": rng.randint(6, 13), "drb": rng.randint(20, 28), "ast": 13, "stl": 6, "blk": 3, "pf": 17, "pts": pts, "paint": 30, "fastbreak": 10,
            "tov": rng.randint(8, 16), "season": "2027"}


def season(rounds=4, seed=7, start_day=1):
    """Round-robin among the eight Division I teams.  -> (schedule, boxes)."""
    rng = random.Random(seed)
    ids = [t for t in CONF if CONF[t]]
    schedule, boxes, gid, day = [], {}, 100, start_day
    for r in range(rounds):
        for k in range(len(ids) - 1):
            order = ids[:1] + ids[1:][k:] + ids[1:][:k]
            for i in range(len(ids) // 2):
                h, a = order[i], order[-1 - i]
                if r % 2:
                    h, a = a, h
                hs = rng.randint(62, 84) + (6 if h == "1" else 0)
                as_ = rng.randint(60, 82)
                if hs == as_:
                    hs += 1
                gid += 1
                d = f"2026-11-{day:02d}" if day <= 30 else f"2026-12-{day - 30:02d}"
                schedule.append(game(gid, d, h, a, hs, as_))
                boxes[(str(gid), h)] = box(hs, rng)
                boxes[(str(gid), a)] = box(as_, rng)
            day += 1
    return schedule, boxes


PBP_LEAGUE = {"source": "pbp-2026-27", "possessionSeconds": [1, 4, 5, 7, 9, 11, 12, 14, 15, 16, 17, 19, 20, 21, 23, 24, 26, 28, 31, 35, 45],
              "ftShootingShare": 0.45, "nonShootingFoulPerChance": 0.08, "andOnePerMake": 0.063, "orbAfterFt": 0.094,
              "late": {"trail3Mult": 1.25, "trailSecMult": 0.75, "leadSecMult": 0.83, "foulProb": 0.18}, "pppVar": 1.38}
