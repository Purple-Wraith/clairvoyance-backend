"""Shared rules for the NCAA Division I men's basketball pipeline (sport key CBB).

Everything that decides WHICH data may be used lives here, so ingestion, features, ratings, validation and the app file all apply the
same rules: one season only (2026-27, ESPN/hoopR/CBBD call it 2027), regular season and postseason only, Division I opponents only for
the ratings graph, and the coverage list of conferences.

Note: "ncaab" elsewhere in this repo means college BASEBALL. College basketball is "cbb" / "CBB" everywhere.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "docs" / "cbb_config.json"
ET = ZoneInfo("America/New_York")
ISO = "%Y-%m-%dT%H:%M:%SZ"

REGULAR, POSTSEASON = "2", "3"


def load_config(path: Path | None = None) -> dict:
    return json.loads(Path(path or CONFIG_PATH).read_text())


def iso_now(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(ISO)


def parse_iso(s) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def et_date(iso: str) -> str:
    """Eastern-time calendar day of a UTC timestamp -- the day US college games are listed under."""
    d = parse_iso(iso)
    return d.astimezone(ET).strftime("%Y-%m-%d") if d else str(iso)[:10]


def covered_conferences(cfg: dict) -> dict[str, dict]:
    out = {}
    for tier in ("primary", "secondary"):
        for c in cfg["conferences"].get(tier, []):
            out[str(c["id"])] = {"name": c["name"], "tier": tier}
    return out


def season_ok(game: dict, cfg: dict) -> bool:
    """The season guard.  A game is usable only when the provider says it belongs to the configured season AND its date falls inside
    that season's window AND it is regular season or postseason AND it is not an exhibition.  Both checks must pass: a provider
    mislabelling a season is caught by the date, and a stray date is caught by the label."""
    if str(game.get("season")) != str(cfg["season"]):
        return False
    day = str(game.get("day") or et_date(game.get("date") or ""))[:10]
    if not (cfg["firstDate"] <= day <= cfg["lastDate"]):
        return False
    if str(game.get("seasonType")) not in (REGULAR, POSTSEASON):
        return False
    return "exhibition" not in str(game.get("note") or "").lower()


def is_d1(team: dict) -> bool:
    """ESPN gives every Division I team a conference id; lower-division opponents have none."""
    return bool(str(team.get("conf") or "").strip())


def covered_team_ids(games: list[dict], cfg: dict) -> set[str]:
    """Teams in a covered conference, plus -- while the official field is known -- every NCAA tournament participant."""
    confs = covered_conferences(cfg)
    ids: set[str] = set()
    t = cfg.get("tournament") or {}
    for g in games:
        in_field = bool(t.get("includeAllParticipants")) and str(g.get("tournamentId") or "") == str(t.get("tournamentId"))
        for side in ("home", "away"):
            team = g.get(side) or {}
            tid = str(team.get("id") or "")
            # ESPN uses non-positive ids for unfilled bracket slots ("TBD")
            if tid and not tid.startswith("-") and tid != "0" and (str(team.get("conf")) in confs or (in_field and is_d1(team))):
                ids.add(tid)
    return ids


def eligibility(game: dict, covered: set[str]) -> str:
    """'full' (both teams covered), 'partial' (one covered -- the other is judged from its season record), 'skip' (neither)."""
    n = sum(str((game.get(s) or {}).get("id")) in covered for s in ("home", "away"))
    return "full" if n == 2 else "partial" if n == 1 else "skip"


def sample_gate(n_home: int, n_away: int, cfg: dict) -> str:
    """Gate from the SMALLER team sample: collect (0-3) / experimental (4-6) / review (7-9) / evaluate (10+)."""
    n = min(int(n_home or 0), int(n_away or 0))
    g = cfg["gates"]
    if n < g["collectBelow"]:
        return "collect"
    if n < g["experimentalBelow"]:
        return "experimental"
    if n < g["reviewBelow"]:
        return "review"
    return "evaluate"


def atomic_write_json(path: Path, doc, *, compact: bool = True) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    kw = {"separators": (",", ":")} if compact else {"indent": 2}
    tmp.write_text(json.dumps(doc, ensure_ascii=False, **kw) + "\n")
    os.replace(tmp, path)


def log(msg: str) -> None:
    print(f"[cbb] {msg}", flush=True)
