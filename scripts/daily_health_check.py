#!/usr/bin/env python3
"""
daily_health_check.py — durable replacement for what used to be a
session-only "check the daily jobs actually ran" reminder. Runs once a
day via .github/workflows/daily-health-check.yml, checks every other
scheduled daily workflow in this repo for two failure modes a human
watching casually would otherwise have to notice themselves:

  1. MISSING -- no run at all in the last ~26 hours (the real 2026-08-06
     incident this project already has on record: two Playwright-heavy
     jobs landing ~22min apart queue-starved each other so badly one of
     them never got a runner at all -- GitHub never "fails" that, it just
     silently never runs).
  2. FAILED -- the most recent run happened, but its conclusion wasn't
     "success".

Added 2026-10-03 (data-freshness audit): the DATA REFRESH workflows used to be unmonitored -- a refresh could fail or land 17h late
with every dashboard still green.  Two new checks (both fail-open, unit-tested offline in test_health_freshness.py):

  3. REFRESH WORKFLOWS (REFRESH_MONITORED): last-SUCCESS age + consecutive failures per refresh workflow (scheduled-refresh,
     daily-schedules-refresh, the four hockey refreshes, opta, cfb/nfl stats, live-tracker, daily-player-stats-refresh...).
  4. DATA FILE STAMPS (FRESHNESS_FILES): reads the generated-at stamp inside the key docs/*.json files and compares it with
     warn/stale thresholds = refresh cadence + the 3-6h GitHub cron delay (same numbers as docs/app.html's _FRESH_SRC header line).
     STALE emails; AGING is logged (and shown in the email when one is sent anyway) but a warn-only day sends nothing.

Deliberately silent on a clean day (matches "hands-off" -- nobody wants a
daily "all good" email); only sends anything when there's a real finding.
Uses the repo's own default GITHUB_TOKEN (Actions API read access), not a
personal one -- nothing extra to configure.
"""
from __future__ import annotations
import os
import re
import sys
import urllib.request
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gmail_email import send_email  # noqa: E402
import watchdog_legs  # noqa: E402

REPO = "Purple-Wraith/clairvoyance-backend"
ROOT = Path(__file__).resolve().parent.parent
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
ALERT_TO = os.environ.get("SOCIAL_CARD_EMAIL_TO", "") or os.environ.get("LOCKS_EMAIL_TO", "")

# (workflow filename, human label, how many hours old a run can be before
# it's considered "missing" -- a bit more than 24h to absorb normal
# schedule jitter, per this repo's own documented pattern of GH delaying
# scheduled runs 30-90+ minutes past nominal cron time). Real gap, found
# and fixed: this 26h window is fine for once-a-day, not-time-critical
# jobs, but for CFB/soccer's early locks it meant a genuinely late run
# (or a fully-dropped schedule, confirmed to happen live 2026-08-29)
# wouldn't get flagged until up to 26h after the fact -- long past
# useful for a same-day catch. Those two are checked by
# check_lock_markers() below instead (the real ground-truth marker
# files cfb-lock-early.yml/soccer-lock-early.yml's own catch-up logic
# uses, not a guess from run recency), on a tighter, earlier schedule.
# Kept in MONITORED (at 26h) too as a backup signal for genuinely
# missing runs, since the marker check alone can't tell "workflow never
# ran" apart from "ran, found 0 qualifying legs, correctly wrote today's
# date anyway" -- both look the same to the marker file.
MONITORED = [
    # Label corrected 2026-10-02 (was "all 8 products", stale from before
    # MLB/WNBA/CBB/tennis/World Cup were retired) -- there are only 5 real
    # paid products now (nfl/cfb/nba/hockey/soccer, see PRODUCT_SPORTS in
    # auto_lock_settle.py). Cosmetic only -- this is a human-readable
    # label, not a check condition.
    ("auto-lock-settle.yml", "Main Auto-Lock (5 products)", 26),
    ("european-lock-early.yml", "European Early Lock (Soccer + SHL/Liiga)", 26),
    ("cfb-lock-early.yml", "CFB Early Lock", 26),
    ("send-expiry-reminders.yml", "Expiry Reminders", 26),
    ("social-cards-daily.yml", "Social Content Daily (cards + top picks)", 26),      # pick-of-day AM/PM emails merged into it 2026-10-27
    # Real gap found in a 2026-09-09 audit: the evening ("tomorrow's
    # slate") locks are the same subscriber-facing/paid-product locking
    # logic as their early-lock counterparts above, writing their own
    # last_cfb_evening_lock_date.txt/last_soccer_evening_lock_date.txt
    # markers -- but neither workflow was in this list or in
    # LOCK_MARKERS below, so a silent failure or dropped schedule on
    # either would have gone completely undetected. Added at the same
    # 26h backup-signal age as the early locks; not yet given a tighter
    # LOCK_MARKERS entry like the early locks have, since this script's
    # own two daily runs (see daily-health-check.yml) both fire before
    # these evening locks' own ~10:30-11:30pm MT catch-up window closes
    # -- would need a third, later scheduled run to check that marker
    # meaningfully same-night, which this pass didn't add.
    ("cfb-lock-evening.yml", "CFB Evening Lock (Tomorrow's Slate)", 26),
    ("soccer-lock-evening.yml", "Soccer Evening Lock (Tomorrow's Slate)", 26),
    # Added 2026-09-18 alongside the new SHL/Liiga evening-prior lock --
    # same backup-signal treatment as its CFB/soccer siblings above.
    # Label updated 2026-09-23: same workflow/file, now also covers
    # NLA/Extraliga's personal-use safety-net lock (see
    # EARLY_HOCKEY_SPORTS_PERSONAL in auto_lock_settle.py) alongside the
    # original paid SHL/Liiga product.
    ("hockey-lock-evening.yml", "Hockey Evening Lock — SHL/Liiga/NLA/Extraliga (Tomorrow's Slate)", 26),
    # Added 2026-10-10 (email audit): these three send owner emails and had no watcher of their own, so a dead watchdog (the only thing that says "a pick is
    # about to start unlocked") or a skipped weekly digest / lock-workflow verification went unnoticed. The watchdog fires every ~2h (plus Worker sweeps), so
    # 8h; the weekly digest is Mondays only (7 days + the observed 7h GitHub delay).
    ("lock-watchdog.yml", "Pre-kickoff watchdog", 8),
    ("verify-lock-workflows.yml", "Lock-workflow verification", 26),
    ("weekly-health-digest.yml", "Weekly health digest", 7 * 24 + 12),
]

# (marker file, human label, cutoff hour in MT past which today's date
# should already be recorded). Matches each workflow's own catch-up
# window with headroom: soccer's last catch-up is 6:45am MT (earliest
# kickoff 7:00am), CFB's is 10:00am MT (earliest kickoff 10:00am) -- both
# cutoffs here sit right after those, so a real miss is caught the same
# morning, not up to a day later.
#
# last_pick_of_day_{am,pm}_checked.txt (2026-10-04: was ..._date.txt, which now means "an email actually went out" and is
# deliberately NOT written on a quiet no-pick day; ..._checked.txt is written by every run that completes, so it still proves
# the slate ran) added after a real rigorous audit
# (2026-09-03) found this exact gap: MONITORED's check_workflow() below
# only checks "did a run happen recently and succeed" -- a run that hits
# the workflow's own "already sent" skip gate ALSO reports success, so a
# day where the real primary trigger silently never fired (confirmed via
# real run history: happened on 4 of the last 4 real days) still looked
# "healthy" as long as some later fallback or a manual dispatch
# eventually caught it. This marker check is the same date-specific
# ground truth the soccer/CFB checks already use -- it catches "still
# missing" AND "took until a very late fallback," not just "never ran at
# all."
#
# Split into two markers, 2026-09-17, when pick-of-day-social-daily.yml
# itself split into an AM slate and a PM slate (a single daily run
# structurally favored whichever sports lock earliest and disregarded
# NFL/NBA/NHL -- see that workflow's own schedule comment) -- each slate
# writes its own marker file now, so a dropped AM run can't be masked by
# a healthy PM run or vice versa.
#
# AM cutoff moved 13 -> 10 (1pm -> 10am MT), 2026-09-18, when the AM
# slate's own schedule moved from 10:40/11:10/11:40am MT to
# 6:50/7:07/7:50am MT (SHL's real ~7:15am MT kickoffs meant the old
# timing was already too late to catch it before the kickoff-time
# filter excludes it as started -- see pick-of-day-social-daily.yml's
# own schedule comment). Cutoff 10 (10am MT) sits comfortably after the
# AM slate's own new last fallback (7:50am MT nominal) with headroom
# for GitHub's own documented scheduling delay.
#
# PM cutoff moved 18 -> 16 (6pm -> 4pm MT), same day, when the PM
# slate's own schedule shifted 2 hours earlier to 2:00/2:30/3:00pm MT --
# sits after that slate's new last fallback (3:00pm MT nominal) with the
# same headroom. NOTE, not yet fixed: this script's own two scheduled
# runs (daily-health-check.yml, ~11:15am and ~2:33pm MT) both fire
# BEFORE 4pm MT, so this specific marker can't actually be evaluated by
# either of them same-day -- only a later manual/triggered run of this
# script would see it. A third daily-health-check.yml pass after 4pm MT
# would close that gap; not added here since it wasn't asked for.
# 2026-11-02 (owner: "find common health issues ... try to have none"): the marker is written by the LAST layer of each lock, and GitHub lands that workflow hours after its nominal slot -- observed
# 7:03-11:45 AM MT over the last three weeks, 9:38-10:28 AM on every weekday of the last two.  The old 8 AM cutoff for the European lock was missed on most weekdays, and since the clocks changed (health pass
# at 10:10 AM MT) the false alarm was set to repeat daily.  Cutoffs now sit after the observed envelope, and a marker that has not landed yet is NOT a problem while an EARLIER layer of the same lock
# (the evening / pre-dawn passes, LOCK_LAYERS) has already succeeded today: the picks are locked by those, and the watchdog separately reports any leg that is really still open before kickoff.
LOCK_MARKERS = [
    (ROOT / "data" / "last_soccer_lock_date.txt", "European Early Lock (Soccer + SHL/Liiga)", 11),
    (ROOT / "data" / "last_cfb_lock_date.txt", "CFB Early Lock", 12),
    # 2026-10-27: the pick-of-day AM/PM markers are gone -- the picks ride in the single daily Social content email (social-cards-daily.yml), watched through MONITORED above.
]


# Workflows that are layers of the same lock as a marker: a successful run of ANY of them today (Mountain date) counts as proof that the day's lock ran when the last layer's marker has not landed yet.
LOCK_LAYERS = {
    "European Early Lock (Soccer + SHL/Liiga)": ["european-lock-early.yml", "soccer-lock-evening.yml", "hockey-lock-evening.yml"],
    "CFB Early Lock": ["cfb-lock-early.yml", "cfb-lock-evening.yml"],
}


def _lock_layer_ran_today(label: str, today_mt: str, api_get) -> str | None:
    """The first layer workflow of `label`'s lock with a successful run created today (Mountain date), else None (also None when the API cannot be read: the caller then keeps the old verdict)."""
    for wf in LOCK_LAYERS.get(label) or []:
        try:
            runs = (api_get(f"/repos/{REPO}/actions/workflows/{wf}/runs?status=success&per_page=10") or {}).get("workflow_runs") or []
        except Exception:
            continue
        for r in runs:
            try:
                made = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).astimezone(ZoneInfo("America/Denver"))
            except Exception:
                continue
            if made.strftime("%Y-%m-%d") == today_mt and r.get("conclusion") == "success":
                return wf
    return None


# Which pass checks which marker (daily-health-check.yml runs three times a day: early ~11:15 MT, full ~14:33 MT, late ~17:15 MT).
# The PM pick-of-day cutoff (16:00 MT) is after the early and full passes, so before the late pass existed that marker was never
# actually evaluated same-day. 'late' = cutoff >= 16; 'early' = the rest; 'full' (manual dispatch / the main pass) checks all of them.
LATE_CUTOFF_HOUR = 16


def check_lock_markers(which: str = "full", now_mt: datetime | None = None, api_get=None) -> list[str]:
    now_mt = now_mt or datetime.now(ZoneInfo("America/Denver"))
    if api_get is None and GITHUB_TOKEN:
        api_get = _api_get
    today_mt = now_mt.strftime("%Y-%m-%d")
    problems = []
    for path, label, cutoff_hour in LOCK_MARKERS:
        if which == "late" and cutoff_hour < LATE_CUTOFF_HOUR:
            continue
        if which == "early" and cutoff_hour >= LATE_CUTOFF_HOUR:
            continue
        if now_mt.hour < cutoff_hour:
            continue  # too early in the day to expect this yet
        recorded = ""
        # The pick-of-day slates moved from ..._date.txt to ..._checked.txt (2026-10-04); a send still counts as proof the slate ran,
        # so either marker equal to today clears the check (also covers the one day the two schemes overlap).
        for cand in (path, path.with_name(path.name.replace("_checked.txt", "_date.txt"))):
            try:
                recorded = cand.read_text().strip()
            except Exception:
                continue
            if recorded == today_mt:
                break
        if recorded != today_mt and api_get is not None and _lock_layer_ran_today(label, today_mt, api_get):
            continue         # the last layer's marker has not landed yet, but an earlier layer of this lock already ran successfully today
        if recorded != today_mt:
            problems.append(
                f"{label}: no successful live lock recorded for {today_mt} as of "
                f"{now_mt.strftime('%H:%M')} MT (marker shows {recorded or 'nothing'}) -- "
                f"the dedicated workflow's own catch-up slots and the live-tracker "
                f"watchdog may all have missed today"
            )
    return problems


PENDING_PATH = ROOT / "data" / "email_pending.json"


def check_pending_emails(path: Path | None = None, now_mt: datetime | None = None) -> list[str]:
    """data/email_pending.json (written by scripts/auto_lock_settle.py when a LIVE subscriber email reached nobody): every record still on file means the
    retry on the next lock pass has not got through either. One alert-level line per record (today or yesterday, Mountain date); older records are
    stale slates and ignored. The run that sent the failed email also ends red, but a later green run used to hide it; this keeps it visible."""
    path = path or PENDING_PATH
    now_mt = now_mt or datetime.now(ZoneInfo("America/Denver"))
    try:
        data = json.loads(path.read_text())
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    cutoff = (now_mt - timedelta(days=1)).strftime("%Y-%m-%d")
    out = []
    for label, rec in sorted(data.items()):
        date = str((rec or {}).get("date") or "") if isinstance(rec, dict) else ""
        if date and date >= cutoff:
            out.append(f"Subscriber email still undelivered: {label} (first failed {date}) -- the picks are locked but the email has not reached subscribers; "
                       f"the next lock pass retries it, check GMAIL_APP_PASSWORD / the Gmail daily limit if this persists")
    return out


def _api_get(path: str) -> dict:
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def check_workflow(filename: str, label: str, max_age_hours: int) -> str | None:
    """Returns a short problem description, or None if this workflow looks
    healthy (a real run within the window, and it succeeded)."""
    try:
        data = _api_get(f"/repos/{REPO}/actions/workflows/{filename}/runs?per_page=5")
    except Exception as exc:
        return f"{label}: couldn't check ({exc})"

    # cancelled / skipped runs (concurrency groups, a newer run superseding an older one) are normal, not failures
    runs = [r for r in (data.get("workflow_runs") or []) if r.get("conclusion") not in ("cancelled", "skipped")]
    if not runs:
        return f"{label}: no runs found at all"

    latest = runs[0]
    created = datetime.fromisoformat(latest["created_at"].replace("Z", "+00:00"))
    age_hours = (datetime.now(timezone.utc) - created).total_seconds() / 3600
    if age_hours > max_age_hours:
        return f"{label}: last run was {age_hours:.1f}h ago (expected within {max_age_hours}h) -- may have been queue-starved or the schedule didn't fire"

    if latest.get("status") == "completed" and latest.get("conclusion") != "success":
        return f"{label}: most recent run {latest.get('conclusion')} ({latest.get('html_url')})"

    return None


# ── Refresh-workflow monitoring (2026-10-03) ──────────────────────────────────────────────────────────────────────────────
# (workflow file, label, max hours since the last SUCCESSFUL run, consecutive failed runs that count as "failing").
# Limits = cadence + the 3-6h GitHub cron delay observed in the 2026-10-02 run-history audit.  cancelled/skipped runs (concurrency
# groups) are ignored, they are normal.
REFRESH_MONITORED = [
    ("scheduled-refresh.yml", "Main data refresh (data.json) 3x/day", 20, 1),
    ("daily-schedules-refresh.yml", "Daily schedules refresh", 20, 1),
    ("soccer-refresh.yml", "Soccer refresh (tomorrow schedule + Opta stats)", 36, 1),
    # failures_to_alert 2 (2026-11-02): 4 failed runs in 100 (Oct 16 - Nov 2), every one a single failure that the next scheduled run (3 a day) cleared 2.8-4 h later; one alert per blip was noise. Two failures in a row,
    # or no success inside the 20 h limit, still alerts, and the schedule-file freshness stamps (17 h warn / 28 h stale) back it up.
    ("hockey-euro-refresh.yml", "European hockey refresh (Liiga/SHL/NLA/Extraliga)", 20, 2),
    ("daily-player-stats-refresh.yml", "Daily player & prop stats refresh", 36, 1),
    ("cfb-refresh.yml", "CFB stats + rankings", 36, 1),
    ("cfb-roster-monthly.yml", "CFB rosters (monthly)", 35 * 24, 1),
    ("nfl-weekly-refresh.yml", "NFL weekly refresh (stats, standings, players; roster every 2 weeks)", 9 * 24, 1),
    # Scheduled every 30 min 12:00-05:00 UTC, but GitHub really starts it 2-3 times a day with gaps of 13h+ (observed Nov 2026): alert on no success in 26h, or 3 failures in a row.
    ("live-tracker.yml", "Live tracker (live_data.json)", 26, 3),
    # NCAAB (2026-12): runs at least daily all year (the script itself exits outside its season), so no season exception is needed here.
    ("cbb-refresh.yml", "NCAAB refresh", 36, 2),
]

# (docs file, label, stamp key, warn hours, stale hours).  data.json / schedules / euro hockey = the app header line's _FRESH_SRC
# numbers.  Daily producers get 30/54h; weekly / monthly producers get cadence + slack.
FRESHNESS_FILES = [
    ("data.json", "Engine data (data.json)", "generated", 17, 26),
    ("nhl_schedule.json", "NHL schedule/odds", "generated_at", 24, 36),
    ("cfb_schedule.json", "CFB schedule", "generated_at", 24, 36),
    ("nfl_schedule.json", "NFL schedule", "generated_at", 24, 36),
    ("nba_schedule.json", "NBA schedule/lines", "generated_at", 24, 36),
    ("soccer_schedule.json", "Soccer schedule", "generated_at", 24, 36),
    ("shl_schedule.json", "SHL schedule/odds", "generated_at", 17, 28),
    ("liiga_schedule.json", "Liiga schedule/odds", "generated_at", 17, 28),
    ("nla_schedule.json", "NLA schedule/odds", "generated_at", 17, 28),
    ("extraliga_schedule.json", "Extraliga schedule/odds", "generated_at", 17, 28),
    ("live_data.json", "Live feed (live_data.json)", "ts", 1.5, 4),           # special-cased in check_data_freshness
    ("cfb_team_stats.json", "CFB team stats", "generated_at", 30, 54),
    ("nfl_injuries.json", "NFL injuries", "generated_at", 30, 54),
    ("nfl_transactions.json", "NFL transactions", "generated_at", 30, 54),
    ("player_stats.json", "Player stats", "generatedAt", 30, 54),
    ("cfb_power.json", "CFB power rankings", "generated_at", 9 * 24, 16 * 24),
    ("nfl_team_stats.json", "NFL team stats", "generated_at", 9 * 24, 16 * 24),
    ("nfl_standings.json", "NFL standings", "generated_at", 9 * 24, 16 * 24),
    ("nfl_player_stats.json", "NFL player stats", "generated_at", 9 * 24, 16 * 24),
    ("cbb_schedule.json", "NCAAB schedule/lines", "generated_at", 24, 36),   # only checked in season (see _cbb_idle)
]
# live_data.json is only rewritten while the live-tracker cron runs (12:00-05:00 UTC); off-window it is legitimately idle.
LIVE_TRACKER_IDLE_UTC_HOURS = range(6, 12)
# When no game is live the feed is only a deadman for the tracker itself.
LIVE_IDLE_WARN_H, LIVE_IDLE_STALE_H = 14, 26


def parse_stamp(v) -> datetime | None:
    """A file stamp -> aware UTC datetime.  Understands ISO-8601 (with Z / offset) and 'YYYY-MM-DD HH:MM UTC' (same tolerance as
    docs/app.html's _parseGenAt: any 'YYYY-MM-DD HH:MM' is read as UTC).  None if unusable."""
    if not v or not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    m = re.search(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})", v)
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# Which workflow refreshes each stamped file -- used to put a one-click "Run workflow" link next to every stale / aging item in the alert email (2026-10-03, owner's request: when
# something is stale, offer a way to trigger the update).  Opening the link lands on the workflow's page, where GitHub's own "Run workflow" button starts it; nothing is triggered by the email.
WORKFLOW_FOR_FILE = {
    "data.json": "scheduled-refresh.yml",
    "nhl_schedule.json": "daily-schedules-refresh.yml", "cfb_schedule.json": "daily-schedules-refresh.yml",
    "nfl_schedule.json": "daily-schedules-refresh.yml", "soccer_schedule.json": "daily-schedules-refresh.yml",
    "shl_schedule.json": "hockey-euro-refresh.yml", "liiga_schedule.json": "hockey-euro-refresh.yml",
    "nla_schedule.json": "hockey-euro-refresh.yml", "extraliga_schedule.json": "hockey-euro-refresh.yml",
    "live_data.json": "live-tracker.yml", "nba_schedule.json": "daily-schedules-refresh.yml",
    "cfb_team_stats.json": "cfb-refresh.yml", "nfl_team_stats.json": "nfl-weekly-refresh.yml",
    "nfl_injuries.json": "nfl-weekly-refresh.yml", "nfl_transactions.json": "nfl-weekly-refresh.yml",
    "nfl_player_stats.json": "nfl-weekly-refresh.yml", "nfl_standings.json": "nfl-weekly-refresh.yml",
    "cfb_power.json": "cfb-refresh.yml", "player_stats.json": "daily-player-stats-refresh.yml", "cbb_schedule.json": "cbb-refresh.yml",
}


def run_link(workflow: str | None) -> str:
    """HTML 'Run workflow now' link for a workflow file, '' when unknown."""
    if not workflow:
        return ""
    return f' -- <a href="https://github.com/{REPO}/actions/workflows/{workflow}">Run workflow now</a>'


def _fmt_age(h: float) -> str:
    return f"{max(1, round(h * 60))}m" if h < 1 else (f"{round(h)}h" if h < 48 else f"{round(h / 24)}d")


def _cbb_idle(docs_dir: Path, now: datetime) -> bool:
    """NCAAB's files are only rewritten between the dates in cbb_config.json (and only while it is switched on)."""
    try:
        cfg = json.loads((docs_dir / "cbb_config.json").read_text())
    except (OSError, ValueError):
        return True
    return not cfg.get("enabled") or not cfg.get("firstDate", "") <= now.strftime("%Y-%m-%d") <= cfg.get("lastDate", "")


def check_data_freshness(docs_dir: Path | None = None, now: datetime | None = None, files=None) -> list[tuple[str, str]]:
    """-> [(level, message)], level 'alert' (older than the stale threshold) or 'note' (older than warn, or unreadable).
    Pure file reads (the checkout's docs/), never raises."""
    docs_dir = docs_dir or (ROOT / "docs")
    now = now or datetime.now(timezone.utc)
    out: list[tuple[str, str]] = []
    for fname, label, key, warn_h, stale_h in (files if files is not None else FRESHNESS_FILES):
        if fname == "cbb_schedule.json" and _cbb_idle(docs_dir, now):
            continue
        try:
            raw = (docs_dir / fname).read_text()
        except Exception as exc:
            out.append(("note", f"{label}: {fname} unreadable ({exc.__class__.__name__})"))
            continue
        try:
            obj = json.loads(raw)
            val = obj.get(key) if isinstance(obj, dict) else None
        except Exception:
            m = re.search(r'"' + re.escape(key) + r'"\s*:\s*"([^"]+)"', raw[:4000])
            obj, val = {}, (m.group(1) if m else None)
        stamp = parse_stamp(val)
        if stamp is None:
            out.append(("note", f"{label}: no readable '{key}' stamp in {fname}"))
            continue
        if fname == "live_data.json":
            if now.hour in LIVE_TRACKER_IDLE_UTC_HOURS:
                continue
            if not (isinstance(obj, dict) and obj.get("hasLiveGames")):
                warn_h, stale_h = LIVE_IDLE_WARN_H, LIVE_IDLE_STALE_H
        age_h = (now - stamp).total_seconds() / 3600
        if age_h >= stale_h:
            # live_data.json is only the app's fallback (scores come from the in-browser ESPN layer) and GitHub runs the tracker 2-3 times a day, so an old stamp is a note; a dead tracker still alerts through MONITORED
            out.append(("note" if fname == "live_data.json" else "alert", f"{label}: STALE -- {fname} stamp is {_fmt_age(age_h)} old (stale at {_fmt_age(stale_h)})" + run_link(WORKFLOW_FOR_FILE.get(fname))))
        elif age_h >= warn_h:
            out.append(("note", f"{label}: aging -- {fname} stamp is {_fmt_age(age_h)} old (warn at {_fmt_age(warn_h)})" + run_link(WORKFLOW_FOR_FILE.get(fname))))
    return out


def check_refresh_workflow(filename: str, label: str, max_success_age_h: float, failures_to_alert: int = 1,
                           api_get=None, now: datetime | None = None) -> tuple[str, str] | None:
    """Last-success age + consecutive-failure check for one refresh workflow.  -> (level, message) or None when healthy.
    Looks at the last 10 COMPLETED runs, ignoring cancelled/skipped ones.  An API error is only a 'note' (a transient 5xx must not
    email), a missing/old success or failing streak is an 'alert'."""
    api_get = api_get or _api_get
    now = now or datetime.now(timezone.utc)
    try:
        data = api_get(f"/repos/{REPO}/actions/workflows/{filename}/runs?status=completed&per_page=10")
    except Exception as exc:
        return ("note", f"{label}: couldn't check runs ({exc})")
    runs = [r for r in (data.get("workflow_runs") or []) if r.get("conclusion") not in ("cancelled", "skipped", "neutral", None)]
    if not runs:
        # A note, not an alert: right after a workflow is created / merged / renamed it has no history yet, and that must not email. A workflow that
        # really never runs shows up through the data-file freshness stamps (check_data_freshness) once its files age.
        return ("note", f"{label}: no completed runs found yet (new or renamed workflow?)")
    msgs: list[str] = []
    streak = 0
    for r in runs:
        if r.get("conclusion") == "success":
            break
        streak += 1
    if streak >= failures_to_alert:
        msgs.append(f"last {streak} run(s) FAILED ({runs[0].get('html_url')})")
    success = next((r for r in runs if r.get("conclusion") == "success"), None)
    if success is None:
        msgs.append(f"no successful run among the last {len(runs)}")
    else:
        stamp = parse_stamp(success.get("updated_at") or success.get("created_at"))
        if stamp is not None:
            age_h = (now - stamp).total_seconds() / 3600
            if age_h > max_success_age_h:
                msgs.append(f"last SUCCESS was {_fmt_age(age_h)} ago (limit {_fmt_age(max_success_age_h)})")
    return ("alert", f"{label}: " + "; ".join(msgs) + run_link(filename)) if msgs else None


def check_refresh_health(now: datetime | None = None, api_get=None) -> list[tuple[str, str]]:
    out = []
    for fname, label, max_h, fails in REFRESH_MONITORED:
        try:
            res = check_refresh_workflow(fname, label, max_h, fails, api_get=api_get, now=now)
        except Exception as exc:  # fail-open
            res = ("note", f"{label}: check crashed ({exc})")
        if res:
            out.append(res)
    return out


ARCHIVE_TAGS = {"MLB", "WNBA", "WTA", "ATP", "WC", "TEN", "XP", "MLS", "BUND"}  # mirror of _ARCH_TAGS in docs/app.html
ARCHIVE_ANY_AGE = {"MLS", "BUND"}  # mirror of _ARCH_ANY_AGE: archived whatever their age


PAGES_STUCK_H = 1.5               # a Pages deploy run that is still waiting/queued/pending after this long is stuck: it blocks every deploy behind it (they get cancelled), so the live site stops updating
PAGES_MAX_SUCCESS_AGE_H = 9.0     # a normal day has a successful (or no-op skipped) Pages run at least every 4 h (the fallback cron); older than this means deploys are not landing


def check_pages_deploy(api_get=None, now: datetime | None = None) -> list[tuple[str, str]]:
    """The LIVE site only changes when 'Deploy Pages' succeeds.  2026-10-06 incident: one run sat in 'waiting' (GitHub-side, no reviewers) for 17 hours, every newer run was cancelled
    behind it, and the site served ~18 h old data while all the other checks stayed green.  Alerts on (1) a run stuck waiting/queued/pending, (2) no successful run for too long.
    An API failure is only a note."""
    api_get = api_get or _api_get
    now = now or datetime.now(timezone.utc)
    out: list[tuple[str, str]] = []
    try:
        runs = api_get(f"/repos/{REPO}/actions/workflows/pages-deploy.yml/runs?per_page=50").get("workflow_runs") or []
    except Exception as exc:
        return [("note", f"Pages deploy check skipped ({exc.__class__.__name__})")]

    def age_h(r) -> float:
        return (now - datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))).total_seconds() / 3600

    stuck = [r for r in runs if r.get("status") in ("waiting", "queued", "pending") and age_h(r) > PAGES_STUCK_H]
    if stuck:
        old = max(stuck, key=age_h)
        out.append(("alert", f"Pages deploy stuck: a 'Deploy Pages' run has been {old['status']} for {age_h(old):.1f}h, which blocks every newer deploy (the live site stops updating) -- "
                             f"cancel it in Actions: {old.get('html_url') or run_link('pages-deploy.yml')}"))
    ok = [r for r in runs if r.get("conclusion") == "success"]
    if not ok:
        out.append(("alert", "Pages deploy: no successful 'Deploy Pages' run in the last 50 runs -- the live site may not be updating"))
    elif age_h(ok[0]) > PAGES_MAX_SUCCESS_AGE_H:
        out.append(("alert", f"Pages deploy: last successful deploy was {age_h(ok[0]):.1f}h ago (expected within {PAGES_MAX_SUCCESS_AGE_H:g}h) -- the live site is serving old data"))
    return out


MOBILE_REPO = "Purple-Wraith/Clairvoyance-backend-mobile"
MOBILE_APP_GRACE_H = 2.0          # app.html on the mobile site may lag a fresh backend commit by this long (the sync runs per push, GitHub's queue can add delay)
MOBILE_DATA_LAG_H = 3.0           # mobile data.json older than the backend's by more than this => the sync is stuck


def _git_blob_sha(b: bytes) -> str:
    import hashlib
    return hashlib.sha1(b"blob %d\0" % len(b) + b).hexdigest()


def check_mobile_sync(api_get=None, root: Path | None = None, now: datetime | None = None, transform=None, fetch_raw=None) -> list[tuple[str, str]]:
    """The mobile site (Clairvoyance-backend-mobile, built by mobile-sync.yml / scripts/mobile_sync.py) must be a COMPLETE mirror of docs/: (1) every backend docs file present on the mobile repo
    (the old workflow copied 8 files and ~64 data files 404'd on mobile), (2) mobile app.html == the mobile transform of the backend's app.html (grace for a fresh commit), (3) mobile data.json
    not stale vs the backend's. Alerts; an API failure is only a note."""
    api_get = api_get or _api_get
    root = root or Path(__file__).resolve().parent.parent
    now = now or datetime.now(timezone.utc)
    out: list[tuple[str, str]] = []
    try:
        mob = {e["name"]: e for e in api_get(f"/repos/{MOBILE_REPO}/contents/docs")}
    except Exception as exc:
        return [("note", f"mobile sync check skipped (mobile repo unreadable: {exc.__class__.__name__})")]
    want = sorted(p.name for p in (root / "docs").iterdir() if p.name != "CNAME")
    missing = [n for n in want if n not in mob]
    if missing:
        out.append(("alert", f"Mobile site is missing {len(missing)} backend docs file(s): {', '.join(missing[:8])}{' ...' if len(missing) > 8 else ''} -- check Sync to Mobile Repo "
                             f"(https://github.com/{REPO}/actions/workflows/mobile-sync.yml)"))
    # app.html parity
    try:
        import subprocess, tempfile
        tmp = Path(tempfile.mkdtemp()) / "m.html"
        if transform:
            expected = transform((root / "docs" / "app.html").read_bytes())
        else:
            subprocess.run([sys.executable, str(root / "scripts" / "mobile_transform.py"), str(root / "docs" / "app.html"), str(tmp)], check=True, capture_output=True)
            expected = tmp.read_bytes()
        mob_app = mob.get("app.html")
        if mob_app and mob_app.get("sha") != _git_blob_sha(expected):
            last = api_get(f"/repos/{REPO}/commits?path=docs/app.html&per_page=1")
            ts = parse_stamp(last[0]["commit"]["committer"]["date"]) if last else None
            age_h = (now - ts).total_seconds() / 3600 if ts else 99
            if age_h > MOBILE_APP_GRACE_H:
                out.append(("alert", f"Mobile app.html is out of date: it differs from the mobile transform of the backend's app.html, which last changed {_fmt_age(age_h)} ago"))
            else:
                out.append(("note", "mobile app.html differs from the backend's latest transform (a recent commit; the sync is probably still running)"))
    except Exception as exc:
        out.append(("note", f"mobile app.html parity check skipped ({exc.__class__.__name__})"))
    # data freshness
    try:
        import urllib.request
        def stamp_of(raw: bytes):
            m = re.search(rb'"generated"\s*:\s*"([^"]+)"', raw[:4000])
            return parse_stamp(m.group(1).decode()) if m else None
        mob_raw = (fetch_raw or (lambda u: urllib.request.urlopen(u, timeout=20).read()))(f"https://raw.githubusercontent.com/{MOBILE_REPO}/main/docs/data.json")
        a, b = stamp_of((root / "docs" / "data.json").read_bytes()), stamp_of(mob_raw)
        if a and b and (a - b).total_seconds() / 3600 > MOBILE_DATA_LAG_H:
            out.append(("alert", f"Mobile data.json is {_fmt_age((a - b).total_seconds() / 3600)} behind the backend's -- the mobile sync looks stuck"))
    except Exception as exc:
        out.append(("note", f"mobile data freshness check skipped ({exc.__class__.__name__})"))
    return out


ODDS_FILES = ("nhl_schedule.json", "shl_schedule.json", "liiga_schedule.json", "nla_schedule.json", "extraliga_schedule.json")
ODDS_OVERROUND_OK = (1.0, 1.15)


NHL_FEED_MIN_TEAMS = 24      # of 32: a partial read is tolerated, an (almost) empty one is an outage
NHL_FEED_MONTHS = (10, 11, 12, 1, 2, 3, 4)


def check_nhl_feed(docs_dir: Path | None = None, now_mt: datetime | None = None) -> list[tuple[str, str]]:
    """In the NHL regular season (October-April) the model and cards need real goalie, team-rate and special-teams numbers.  When the NHL's stats REST API
    stopped answering (mid-December 2026) nhl.edge went to {goalies: 0, teamRates: 0} and nothing said so for days.  -> [(level, message)]: an 'alert' for
    every table that is (almost) empty, nothing when they are all filled or when the league is not in season.  Fail-open: unreadable data.json is a note."""
    docs_dir = docs_dir or ROOT / "docs"
    now_mt = now_mt or datetime.now(ZoneInfo("America/Denver"))
    if now_mt.month not in NHL_FEED_MONTHS:
        return []
    try:
        d = json.loads((docs_dir / "data.json").read_text())
    except Exception as exc:
        return [("note", f"NHL feed check skipped (data.json unreadable: {exc.__class__.__name__})")]
    nhl = d.get("nhl") or {}
    standings = nhl.get("standings") or {}
    if len(standings) < 28 or sum((t.get("w") or 0) + (t.get("l") or 0) + (t.get("otl") or 0) for t in standings.values()) < 28 * 3:
        return []                                  # no real standings yet (season not started): nothing to compare against
    edge = nhl.get("edge") or {}
    rates = edge.get("teamRates") or {}
    low = []
    # The skater table is built from the current season alone, so few players clear its cut until teams are ~20 games in: before that only "empty" alerts.
    avg_gp = sum((t.get("w") or 0) + (t.get("l") or 0) + (t.get("otl") or 0) for t in standings.values()) / len(standings)
    skater_need = 250 if avg_gp >= 20 else 1
    for label, n, need in (("goalies", len(edge.get("goalies") or {}), NHL_FEED_MIN_TEAMS),
                           ("team goals for/against", sum(1 for r in rates.values() if r.get("gf60") is not None and r.get("ga60") is not None), NHL_FEED_MIN_TEAMS),
                           ("power play / penalty kill", sum(1 for r in rates.values() if r.get("pp") is not None and r.get("pk") is not None), NHL_FEED_MIN_TEAMS),
                           ("skater points table", len((nhl.get("skaterValue") or {}).get("players") or {}), skater_need),
                           ("MoneyPuck teams", len((d.get("mp") or {}).get("teams") or {}), NHL_FEED_MIN_TEAMS)):
        if n < need:
            low.append(f"{label}: {n} (expected {need}+)")
    if not low:
        return []
    return [("alert", "NHL data feed is short: " + "; ".join(low) + " -- the model falls back to neutral values for the missing parts. "
                      "Check the NHL core refresh log (clairvoyance_update.py --only-nhl-core) and MoneyPuck / api-web.nhle.com availability.")]


def check_odds_sanity(docs_dir: Path | None = None) -> list[tuple[str, str]]:
    """The hockey price display (units / ROI on real-priced picks) is only as good as the scraped prices, so check them every day: for every game with odds in the schedule files, each two-way
    market (ML, puck line, the near-even O/U rung) must sum to an overround inside 1.00-1.15 and no price may be <= 1.0. Anything outside is an ALERT (a corrupt price would be locked and shown
    as real); an empty file / no games with odds is only a note (odds are posted close to game time)."""
    docs_dir = docs_dir or Path(__file__).resolve().parent.parent / "docs"
    out: list[tuple[str, str]] = []
    lo, hi = ODDS_OVERROUND_OK
    for fname in ODDS_FILES:
        try:
            games = [g for g in json.loads((docs_dir / fname).read_text()).get("games", []) if g.get("odds")]
        except Exception as exc:
            out.append(("note", f"odds sanity: {fname} unreadable ({exc.__class__.__name__})"))
            continue
        bad: list[str] = []
        def two_way(label: str, g: dict, a, b) -> None:
            if not (a and b):
                return
            if a <= 1.0 or b <= 1.0 or not (lo <= 1 / a + 1 / b <= hi):
                bad.append(f"{g.get('awayName', '?')} @ {g.get('homeName', '?')} {label} {a}/{b} (overround {1 / a + 1 / b:.3f})")
        for g in games:
            o = g["odds"]
            two_way("ML", g, (o.get("ml") or {}).get("home"), (o.get("ml") or {}).get("away"))
            for k, v in (o.get("pl") or {}).items():
                two_way("PL " + k, g, v.get("home"), v.get("away"))
            for line in o.get("ou") or []:
                if line.get("over") and line.get("under") and abs(line["over"] - line["under"]) < 0.9:      # the near-even rungs; far alt-line rungs are priced lopsidedly by design
                    two_way(f"O/U {line.get('line')}", g, line["over"], line["under"])
        if bad:
            out.append(("alert", f"Odds sanity: {fname}: {len(bad)} price(s) outside a normal two-way market -- {'; '.join(bad[:3])}"))
        elif not games:
            out.append(("note", f"odds sanity: {fname} has no games with odds right now"))
    return out


def check_unlocked_legs(root: Path | None = None, now_mt: datetime | None = None) -> list[tuple[str, str]]:
    """Yesterday's count of qualifying legs that were still unlocked when the watchdog saw them (owner 2026-11-02: "add the daily health check count of unlocked legs").  The watchdog (scripts/watchdog_legs.py)
    records every such leg and what became of it; since it stopped emailing about legs held on purpose, legs the lock passes do not qualify, and games that already started, this count is where they stay visible.
      alert: 'missed' legs -- qualified and still unlocked at their last pre-kickoff look, then the game started (the passes should have locked them);
      note:  everything else (held on purpose / not qualified by the passes / first seen only after kickoff), including 'none' on a clean day."""
    root = Path(root) if root else ROOT
    now_mt = now_mt or datetime.now(ZoneInfo("America/Denver"))
    day = (now_mt - timedelta(days=1)).strftime("%Y-%m-%d")
    path = root / watchdog_legs.STATE_REL
    if not path.exists():
        return [("note", f"Unlocked legs on {day}: no watchdog record yet (data/watchdog_legs.json is created by the first live watchdog run that sees an unlocked leg)")]
    s = watchdog_legs.summary(watchdog_legs.load(path), day)
    detail = (f"{s['held']} held by the lineup gate on purpose, {s['unqualified']} not qualified by the lock passes' own run, "
              f"{s['late']} first seen only after kickoff, {s['missed']} missed")
    if s["missed"]:
        listed = "; ".join(s["legs"]["missed"][:6]) + (" ..." if s["missed"] > 6 else "")
        return [("alert", f"Unlocked legs on {day}: {s['missed']} qualifying leg(s) started without a lock after being open before kickoff -- {listed} ({detail}).  "
                          f"Find out why the lock passes did not lock them (watchdog logs: 'UNLOCKED' lines and 'not alerted:' reasons)")]
    if not s["total"]:
        return [("note", f"Unlocked legs on {day}: none -- every qualifying leg the watchdog saw was locked")]
    return [("note", f"Unlocked legs on {day}: {s['total']} qualifying leg(s) were seen unlocked, none missed ({detail})")]


def check_ledger_archive(docs_dir: Path | None = None, now: datetime | None = None) -> list[tuple[str, str]]:
    """docs/ledger_archive.json is a static snapshot (see scripts/build_ledger_archive.py).  Note (never an email) when docs/picks_backup.json holds settled,
    >21-day-old picks of a retired league that the archive does not have: a stale archive would leave those picks in neither place on a slimmed device."""
    docs_dir = docs_dir or Path(__file__).resolve().parent.parent / "docs"
    now = now or datetime.now(timezone.utc)
    try:
        backup = json.loads((docs_dir / "picks_backup.json").read_text())
        have = {p.get("id") for p in json.loads((docs_dir / "ledger_archive.json").read_text()).get("picks", [])}
    except Exception as exc:
        return [("note", f"ledger archive check skipped ({exc.__class__.__name__})")]
    cut = (now - timedelta(days=21)).strftime("%Y-%m-%d")
    def _par(p):  # mirror of _isParlay(): settled parlays are archived whatever their sport or age
        return str(p.get("betType") or "").upper() in ("PARLAY", "PL_PARLAY") or p.get("hA") in ("PARLAY", "NBA-PARLAY")
    missing = [p.get("id") for p in backup if p.get("outcome") in ("win", "loss", "push") and p.get("id") not in have
               and (_par(p) or (str(p.get("sport") or "").upper() in ARCHIVE_TAGS
                                and (str(p.get("sport") or "").upper() in ARCHIVE_ANY_AGE or (p.get("date") or "9999") < cut)))]
    if missing:
        return [("note", f"ledger archive is stale: {len(missing)} settled retired-league pick(s) in picks_backup.json are not in ledger_archive.json "
                         f"(run scripts/build_ledger_archive.py) -- e.g. {missing[0]}")]
    return []


def main() -> int:
    which = "full"
    if "--pass" in sys.argv:
        which = sys.argv[sys.argv.index("--pass") + 1]
    problems = check_lock_markers(which)
    problems += check_pending_emails()
    notes: list[str] = []
    if which != "full":
        return _report(problems, notes)      # early / late passes only look at the lock markers

    if not GITHUB_TOKEN:
        print("GITHUB_TOKEN not set -- can't check Actions API, skipping workflow-run checks.")
    else:
        problems += [p for p in (check_workflow(f, l, h) for f, l, h in MONITORED) if p]
        for level, msg in check_refresh_health():
            (problems if level == "alert" else notes).append(msg)

    # Data-file stamps need no token: they read the checked-out docs/.
    try:
        for level, msg in check_data_freshness():
            (problems if level == "alert" else notes).append(msg)
    except Exception as exc:  # fail-open
        notes.append(f"data freshness check crashed ({exc})")

    if GITHUB_TOKEN:
        try:
            for level, msg in check_mobile_sync():
                (problems if level == "alert" else notes).append(msg)
        except Exception as exc:  # fail-open
            notes.append(f"mobile sync check crashed ({exc})")
        try:
            for level, msg in check_pages_deploy():
                (problems if level == "alert" else notes).append(msg)
        except Exception as exc:  # fail-open
            notes.append(f"pages deploy check crashed ({exc})")

    try:
        for level, msg in check_odds_sanity():
            (problems if level == "alert" else notes).append(msg)
    except Exception as exc:  # fail-open
        notes.append(f"odds sanity check crashed ({exc})")

    try:
        for level, msg in check_nhl_feed():
            (problems if level == "alert" else notes).append(msg)
    except Exception as exc:  # fail-open
        notes.append(f"NHL feed check crashed ({exc})")

    try:
        for level, msg in check_unlocked_legs():
            (problems if level == "alert" else notes).append(msg)
    except Exception as exc:  # fail-open
        notes.append(f"unlocked legs check crashed ({exc})")

    try:
        for _lvl, msg in check_ledger_archive():
            notes.append(msg)
    except Exception as exc:  # fail-open
        notes.append(f"ledger archive check crashed ({exc})")

    # NBA props 20-game mark (owner 2026-10-28): ONE email, ever, when the median team reaches 20 games -- the point where the prop emails were to resume. Fail-open; the state file
    # (data/nba_props_milestone.json) is committed by the publish step so it can never repeat.
    try:
        import nba_props_report
        out = nba_props_report.check_milestone(ROOT, to=ALERT_TO)
        print(f"NBA props 20-game milestone: {out}")
        if out == "failed":
            notes.append("NBA props 20-game milestone email failed to send (will retry on the next full pass)")
    except Exception as exc:
        notes.append(f"NBA props milestone check crashed ({exc})")

    # Calibration WATCH (alert-only, never blocks a lock -- see scripts/calibration_watch.py): recompute docs/calibration_watch.json. It never sends this email on its own (owner 2026-11-29: it was
    # 6 of the 10 health emails in 12 days); the Monday weekly digest lists every key in WATCH and marks the week's new ones. The workflow's publish step commits the JSON.
    watch_new: list[str] = []
    try:
        import calibration_watch
        _doc, w_problems, w_notes, watch_new = calibration_watch.update_watch(ROOT)
        notes += w_problems + w_notes
        print(f"calibration watch: {len(_doc['watch'])} key(s) in WATCH ({len(watch_new)} new, {len(_doc['watch']) - len(watch_new)} already known)")
    except Exception as exc:  # fail-open: a broken watch must never hide or delay the real health alerts
        notes.append(f"calibration watch crashed ({exc})")
        watch_new = []

    rc = _report(problems, notes)
    if watch_new and rc == 0:
        # logged (and listed under "also watching" if an email went out): stamp the keys so the "(new)" label shows once. A failed alert send (rc != 0) leaves them un-stamped.
        try:
            calibration_watch.mark_notified(watch_new, datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d"), ROOT / "docs" / "calibration_watch.json")
        except Exception as exc:
            print(f"::warning::could not stamp calibration-watch keys as notified ({exc}) -- tomorrow's pass may repeat them")
    return rc


ALERT_STATE_PATH = ROOT / "data" / "health_alert_state.json"


def _problem_key(msg: str) -> str:
    """Stable identity for a problem across passes: ages / times / run URLs change every pass ("stamp is 20h old"), the problem does not."""
    return re.sub(r"#+", "#", re.sub(r"https?://\S+|[\d.:]+", "#", msg)).strip()


def _sent_today(path: Path, today: str) -> set[str]:
    try:
        d = json.loads(path.read_text())
    except Exception:
        return set()
    return set(d.get("sent") or []) if d.get("date") == today else set()


def _record_sent(path: Path, today: str, keys: set[str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"date": today, "sent": sorted(_sent_today(path, today) | keys)}, indent=2))
    except Exception as exc:
        print(f"::warning::could not record alert state ({exc}) -- the next pass may repeat today's alert")


def _report(problems: list[str], notes: list[str], state_path: Path | None = None, today: str | None = None) -> int:
    """Prints, emails when there is an alert-level problem.  Returns the process exit code: non-zero when a problem could NOT be delivered
    (no recipient configured / send failed), so a broken alert path turns the run red instead of silently swallowing the alert."""
    for n in notes:
        print(f"::warning::{n}")
    if not problems:
        print("All monitored workflows and data files healthy -- no alert sent." if not notes else
              f"No alert-level issue ({len(notes)} watch item(s) logged above) -- no alert sent.")
        return 0

    print(f"{len(problems)} issue(s) found:")
    for p in problems:
        print(f"  - {p}")

    # Each distinct problem is emailed at most once per Mountain day (the workflow runs three passes a day; a persistent problem used to
    # re-send on every one). A new problem appearing later in the day still goes out, alone. Recorded only after a successful send.
    state_path = state_path or ALERT_STATE_PATH
    today = today or datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")
    already = _sent_today(state_path, today)
    fresh = [p for p in problems if _problem_key(p) not in already]
    if not fresh:
        print(f"All {len(problems)} issue(s) were already emailed today ({today}) -- not repeating.")
        return 0
    problems = fresh

    if not ALERT_TO:
        print("::error::No alert recipient configured (SOCIAL_CARD_EMAIL_TO/LOCKS_EMAIL_TO unset) -- can't email this.")
        return 1

    body = (
        '<div style="font-family:monospace;font-size:14px;color:#1a1a2e">'
        '<p><strong>Daily health check found issue(s):</strong></p>'
        '<ul>' + "".join(f"<li>{p}</li>" for p in problems) + '</ul>'
        + ('<p>Also watching (not alert-level yet):</p><ul>' + "".join(f"<li>{n}</li>" for n in notes) + '</ul>' if notes else '')
        + '</div>'
    )
    ok, msg = send_email("Clairvoyance -- daily health check found an issue", ALERT_TO, body)
    print(f"Alert email sent to {ALERT_TO}" if ok else f"::error::Alert email FAILED: {msg}")
    if ok:
        _record_sent(state_path, today, {_problem_key(p) for p in problems})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
