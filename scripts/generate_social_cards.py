#!/usr/bin/env python3
"""
generate_social_cards.py — automated export of the social-tab canvas cards
(Track Record, Sport Performance, League Performance, and — when a known
event window is configured — Event Performance), emailed daily for easy
same-day posting.

The cards themselves are rendered client-side by JS canvas code in
docs/app.html (_genCombinedTrackGraphic, _genSportPerfGraphic,
_genLeaguePerfGraphic, _exportEventPerfCard) — there's no server-side
equivalent, and duplicating that drawing logic in Python would just be a
second thing to keep in sync with every visual tweak made to the real
cards. Instead this drives a headless Chromium (Playwright, already a
project dependency for Linemate scraping) against the LIVE deployed app,
so whatever the cards actually look like in the browser is exactly what
gets emailed.

Two problems a naive "just load the page and click export" approach hits,
both handled below:
  1. A fresh headless browser has empty localStorage — the real bet ledger
     only exists in Supabase (mirrored from the user's own browser) and in
     whichever browser they've actually used the app in. Fixed by fetching
     the real ledger from Supabase's REST API (in-page, using the same
     publishable/anon key already embedded in app.html) and replaying it
     into localStorage via the page's own saveP() before rendering.
  2. The export functions trigger a real browser file download
     (_saveCanvas creates an <a download> and clicks it). _saveCanvas
     itself lives inside a closure, not on window, so it can't be
     monkey-patched from outside. So instead of fighting that, this just
     lets the real download happen and captures it via Playwright's
     native download interception.

Cadence — one run per day, but the day's date decides what extra content
rides along with the standard daily post:
  - Every day:      Track Record + Sport/League Performance (YESTERDAY),
                     all 3 as static cards, plus a daily stats-reveal video
                     (rotates visual style by weekday) and a Sport
                     Performance breakdown video — the breakdown video only
                     sends when there's real per-sport data to show
                     (relevancy guard: no data, no video, rather than an
                     empty/misleading one).
  - Sundays:        + a weekly recap (ROLLING 7D) — bigger "7-day roundup"
  - 1st of month:   + a monthly recap (LAST MONTH)
  - January 1st:    + a year-in-review post covering Jan 1 - Dec 31 of the
                     year that just ended. Computed directly from the real
                     ledger's date field (the underlying app has no
                     built-in "calendar year" period the way it has
                     YESTERDAY/ROLLING 7D/LAST MONTH, so this bypasses that
                     system and filters bets by date range itself) - video
                     only, no static cards (same reason).
  - Every 5th day:  + one bonus content video, cycling through the
                     ROTATION_CONTENT list (grading system, subscription
                     tiers, and the 3 educational topics) - deterministic
                     from the calendar date, not stored state, so it can't
                     drift or double-fire.
  - Configured event end dates (see EVENTS below): + an Event Performance
    card for that tournament/season, the day after it ends

EVENTS is empty by default — Event Performance cards need a real
tournament name/date window, and there's no way to auto-detect "this
tournament just ended" from the data alone. Add entries as they're known
(see the EVENTS docstring below for the exact shape).

Usage:
  python3 scripts/generate_social_cards.py            # generate + email
  python3 scripts/generate_social_cards.py --no-email # generate only, save to /tmp
"""
from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gmail_email import send_email as _send_gmail  # noqa: E402
from _gmail_email import EMAIL_WRAP_OPEN as _EMAIL_WRAP_OPEN, EMAIL_WRAP_CLOSE as _EMAIL_WRAP_CLOSE  # noqa: E402
import lock_timing as lt  # noqa: E402  -- the ONE known-late classifier every public figure shares (see its docstring)

APP_URL = "https://purple-wraith.github.io/clairvoyance-backend/app.html"
SOCIAL_CARD_EMAIL_TO = os.environ.get("SOCIAL_CARD_EMAIL_TO", "")
ROOT = Path(__file__).resolve().parent.parent

# Known tournament/season windows to auto-post an Event Performance card
# for, the day after they end. Add entries as they're known — each is
# {"name": <exact string to show on the card>, "start": "YYYY-MM-DD",
# "end": "YYYY-MM-DD", "leagues": [<league filter labels, matching
# LEAGUE_FILTER_LABELS in app.html, or [] for no filter / all activity>]}.
EVENTS: list[dict] = [
    # Wimbledon/Cincinnati Open/US Open entries removed 2026-09-08 (tennis
    # engine retired -- tennis was never in the public/subscriber bet feed
    # these cards read from, so these three never matched anything anyway).
    # WORLD CUP 2026 entry removed 2026-09-08 (World Cup retired the same
    # day, same reasoning -- MLB and CBB were retired then too but never
    # had an EVENTS entry to begin with).
    # Still needed, not guessed: end
    # of NFL/CFB season, start of NHL/NBA seasons aren't "end of window"
    # events so don't belong here. Add each with real dates once known.
]

# Bonus content that isn't tied to daily performance data — cycles once
# every 5 calendar days, deterministically (days-since-epoch // 5), so it
# never needs stored state and can't double-fire or drift out of sync.
ROTATION_EPOCH = datetime(2026, 7, 1, tzinfo=timezone.utc)
# "subscription" ("Choose Your Tier") cut from rotation per explicit
# request, 2026-09-03 -- record_subscription_tiers_reveal()/
# build_subscription_caption() are left in place (generate_video_reveal.py
# still has a standalone --type subscription CLI entry for manual use),
# just no longer auto-generated/emailed every 5th day.
ROTATION_CONTENT = ["grading", "covers"]
# Static "what Clairvoyance covers" asset — a real pre-made card (not
# generated), attached as-is rather than turned into a video.
COVERS_CARD_PATH = ROOT / "scripts" / "assets" / "covers_card.png"
ROTATION_DAYS = 5


def get_rotation_item(today_mt: datetime) -> str | None:
    days_since = (today_mt.date() - ROTATION_EPOCH.date()).days
    if days_since < 0 or days_since % ROTATION_DAYS != 0:
        return None
    idx = (days_since // ROTATION_DAYS) % len(ROTATION_CONTENT)
    return ROTATION_CONTENT[idx]


CARD_JOBS = [
    ("cv-track-record-", "_genCombinedTrackGraphic()", "Track Record"),
    ("cv-sport-perf-",   "_genSportPerfGraphic()",     "Sport Performance"),
    ("cv-league-perf-",  "_genLeaguePerfGraphic()",    "League Performance"),
]


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _mt_now() -> datetime:
    # Real bug, found auditing this file 2026-10-02: this used to be a
    # fixed UTC-6 offset (the old comment claimed "this project's other
    # scheduled workflows are all pinned to MDT (UTC-6)", which is no
    # longer true -- auto_lock_settle.py/daily_health_check.py/
    # weekly_health_digest.py/generate_pick_of_day_social.py all already
    # do real DST-aware America/Denver conversion via zoneinfo). A fixed
    # UTC-6 offset is only correct during MDT (mid-March to early
    # November); once DST ends and America/Denver becomes MST (UTC-7),
    # every is_sunday/is_first_of_month/is_new_year/is_biweekly cadence
    # decision in run() below would silently compute against a clock an
    # hour ahead of real MT. This cron fires mid-morning MT (15:52 UTC),
    # not near a midnight boundary, so the practical blast radius was
    # low -- but correctness here shouldn't depend on happening to run
    # far from the one hour a day it would actually flip a day-boundary
    # decision. Real zoneinfo conversion matches the convention every
    # other script in this pipeline already uses.
    return datetime.now(timezone.utc).astimezone(ZoneInfo("America/Denver"))


# Matches SPORT_LEAGUES in docs/app.html's Sport Performance card exactly
# — shown as the sub-line under each sport row in the breakdown videos.
# Bundesliga dropped 2026-09-23, retired -- see docs/app.html's own copy.
# MLS dropped 2026-09-27, retired -- same treatment.
SPORT_LEAGUES = {
    "BASKETBALL": "NBA",
    "FOOTBALL": "NFL, CFB",
    "HOCKEY": "NHL, SHL, LIIGA, NLA, EXTRALIGA",
    "SOCCER": "Champions League, La Liga, Premier League, Serie A",
}


def _breakdown_rows(stats: dict) -> list[dict]:
    """Builds populateRows()-shaped rows (label/sub/record/pct/units) from
    a stats dict's bySport list, with a TOTAL row appended — shared by
    daily/weekly/monthly/yearly so they all look identical."""
    by_sport = stats.get("bySport") or []
    rows = [
        {"label": s["label"], "sub": SPORT_LEAGUES.get(s["label"], ""),
         "record": f"{s['w']}W-{s['l']}L", "pct": _fmt_pct(s.get("pct")),
         "units": _fmt_units(s.get("units")), "isTotal": False}
        for s in by_sport
    ]
    rows.append({"label": "TOTAL", "record": f"{stats['w']}W-{stats['l']}L", "pct": _fmt_pct(stats.get("pct")),
                 "units": _fmt_units(stats.get("units")), "isTotal": True})
    return rows


def _fmt_date_range(start: datetime, end: datetime) -> str:
    """"July 26 – August 1, 2026" style range, correct whether the span
    stays inside one month or crosses a month/year boundary. The old
    inline version always used the start date's month for both ends
    (f"{start:%B %-d}–{end:%-d, %Y}"), which reads fine for a same-month
    week ("July 26–31, 2026") but silently mangled any week spanning two
    months into something like "July 26 – 1, 2026" (missing "August"
    entirely) instead of "July 26 – August 1, 2026"."""
    if start.year != end.year:
        return f"{start.strftime('%B %-d, %Y')} – {end.strftime('%B %-d, %Y')}"
    if start.month != end.month:
        return f"{start.strftime('%B %-d')} – {end.strftime('%B %-d, %Y')}"
    return f"{start.strftime('%B %-d')}–{end.strftime('%-d, %Y')}"


def _fmt_units(units: float | None) -> str:
    if units is None:
        return "N/A"
    return f"{'+' if units >= 0 else ''}{units:.1f}u"


def _fmt_pct(pct: float | None) -> str:
    return f"{pct*100:.1f}%" if pct is not None else "N/A"


# ── PUBLIC FIGURES = PRE-START LOCKS ONLY (2026-10-02) ─────────────────────────────────────────────────────────────────────
# Every figure this script publishes (the 3 landing-page JSONs, the Track Record / Sport Performance / League Performance /
# Event cards, the caption and video numbers) is computed on picks NOT known to have been locked after their game started.
# The classifier is scripts/lock_timing.py (shared with auto_lock_settle.py, clairvoyance_update.py, the digests); this
# module only asks it for the ids to drop and hands them to the in-page JS. Unknown-timing picks stay included.
TALLY_NOTE = "Excludes picks known to have been locked after game start."


def public_filter(page) -> dict:
    """Classify the headless page's whole ledger. -> {"ids": [known-late pick ids], "rows": [picks], "idx_size": n}.
    Raises if a known-late pick has no id (it could not be excluded), so a publish can never silently include one."""
    rows = page.evaluate("() => getP()")
    idx = lt.load_index()
    late = [p for p in rows if lt.is_known_late(p, idx)]
    if any(not p.get("id") for p in late):
        raise RuntimeError("known-late pick without an id -- cannot exclude it from public figures")
    # Adjusted-line picks of every kind count in every public figure, the landing page included (owner 2026-10-25: "make them applied"): the lean picks moved to an adjusted line AND the best-adjusted-line
    # locks (altLine.bestOfGame), the ones made before they were emailed (2026-10-24/25) as well. (Only the email catch-up still skips those older ones: they were never sent, so nothing is owed.)
    internal: list = []
    ids = sorted(set(p["id"] for p in late) | set(internal))
    log(f"Public-figure basis: {len(late)} known-late pick(s) + {len(internal)} internal best-adjusted pick(s) excluded of {len(rows)} ({lt.BASIS}); "
        f"{lt.summarize(rows, idx)['settled_unknown_timing_included']} settled unknown-timing pick(s) included")
    return {"ids": ids, "rows": rows, "idx": idx, "internal": internal}


def inject_public_exclusions(page, pf: dict) -> None:
    """Make the in-app Social-tab renderer (renderTrackRecord -> every exported card) honour the Python verdict instead of
    its own JS mirror: window._CV_PUBLIC_EXCLUDE_IDS is read by _pubDrop() in docs/app.html."""
    page.evaluate("(ids) => { window._CV_PUBLIC_EXCLUDE_IDS = new Set(ids); }", pf["ids"])


# Landing-page JSONs include picks locked AFTER the game started (owner decision 2026-10-03). Set False to restore the pre-start-only basis (lock_timing.BASIS).
LANDING_INCLUDES_LATE = True
LANDING_BASIS = "all locks (including picks locked after the game started)"
LANDING_BASIS_NOTE = ("Figures count every settled pick in scope, including picks locked after the game had started. "
                      "basis_detail shows how many of those there are.")


def _landing_basis(b: dict) -> dict:
    """Relabel lt.basis_fields() output for a JSON that no longer drops known-late picks, so the file never claims a basis it does not use."""
    d = b.get("basis_detail", {})
    return {"basis": LANDING_BASIS, "basis_note": LANDING_BASIS_NOTE, "classifier": b.get("classifier"),
            "basis_detail": {"settled_pre_start": d.get("settled_pre_start"),
                             "settled_locked_after_start_included": d.get("settled_excluded_late"),
                             "settled_unknown_timing_included": d.get("settled_unknown_timing_included"),
                             "unknown_timing_by_league": d.get("unknown_timing_by_league")}}


def _scoped_basis(pf: dict, keep) -> dict:
    """basis fields for a JSON whose figures cover only the picks `keep(p)` accepts (its own scope)."""
    scoped = [p for p in pf["rows"] if not lt.is_parlay(p) and keep(p)]   # parlays never count (owner decision 2026-10-04)
    return lt.basis_fields(scoped, pf["idx"])


def basis_for_engine(pf):
    return _scoped_basis(pf, lambda p: True)


def basis_for_subscriber(pf):
    return _scoped_basis(pf, lambda p: lt.norm_sport(p) in lt.IN_SCOPE_CODES)


def basis_for_sport(pf):
    return _scoped_basis(pf, lambda p: lt.norm_sport(p) in lt.LEAGUE_MAP_CODES)


def _tally_line(stats: dict | None) -> str:
    """The "Final tally" caption line, shared by every caption builder, with the pre-start basis note."""
    if stats and stats.get("w") is not None:
        return (
            f"Final tally: {stats['w']}W-{stats['l']}L · {_fmt_pct(stats.get('pct'))} win rate · "
            f"{_fmt_units(stats.get('units'))}\n{TALLY_NOTE}\n\n"
        )
    return ""


def generate_cards(page, out_dir: Path, period: str, prefix_extra: str = "") -> tuple[list[Path], dict | None]:
    """Generate the standard 3-card set for a given period ('YESTERDAY',
    'ROLLING 7D', 'LAST MONTH', etc). prefix_extra distinguishes filenames
    across multiple generations in the same run (e.g. daily + weekly on a
    Sunday)."""
    saved: list[Path] = []
    page.evaluate(
        f"() => {{ renderTrackRecord._sportPeriod = '{period}'; renderTrackRecord._leaguePeriod = '{period}'; }}"
    )
    for _, js_call, label in CARD_JOBS:
        log(f"Rendering {label} card ({period})…")
        with page.expect_download(timeout=15000) as download_info:
            page.evaluate(f"async () => {{ await {js_call}; }}")
        download = download_info.value
        fname = f"{prefix_extra}{download.suggested_filename}" if prefix_extra else download.suggested_filename
        path = out_dir / fname
        download.save_as(str(path))
        saved.append(path)
        log(f"  saved {path} ({path.stat().st_size/1024:.0f} KB)")

    stats = page.evaluate(
        """
        () => {
          // The PUBLIC (pre-start-only, _PUB_SPORTS-scoped) dataset -- the very data the exported cards are drawn from -- so a
          // caption/video number can never disagree with the card it accompanies or include a late manual lock.
          const d = window._cvSportPeriodDataPub;
          if (!d || !d.totalP) return null;
          // d.bySport[sport] is the RAW array of bet objects for that
          // sport, not a pre-computed summary — the card renderer computes
          // w/l/pct inline via its own cP() closure, which isn't reachable
          // from here, so replicate that same win/loss/settled-only logic
          // directly against the raw array.
          //
          // lockedCount previously summed bets.length (every bet in the
          // window, including pending/void) instead of only settled ones --
          // so it never matched w+l the way the card's own PICKS LOCKED
          // label implies. It should equal the total settled count for the
          // period (same number w+l always sums to), not the raw count of
          // everything that happened to be locked in that window regardless
          // of whether it ever resolved.
          let lockedCount = 0;
          const bySport = (d.sportList || []).map(s => {
            const bets = (d.bySport && d.bySport[s]) || [];
            const settled = bets.filter(p => p.outcome === 'win' || p.outcome === 'loss');
            lockedCount += settled.length;
            const w = settled.filter(p => p.outcome === 'win').length;
            const l = settled.length - w;
            const units = settled.reduce((a, p) => {
              if (p.outcome === 'win') return a + (parseFloat(p.decOdds) || 2) - 1;
              if (p.outcome === 'loss') return a - 1;
              return a;
            }, 0);
            return { label: s, w, l, n: settled.length, pct: settled.length ? w / settled.length : null, units };
          }).filter(s => s.n);
          return {
            w: d.totalP.w, l: d.totalP.l, pct: d.totalP.pct, units: d.totalP.units,
            lockedCount, bySport,
          };
        }
        """
    )
    return saved, stats


def generate_event_card(page, out_dir: Path, event: dict) -> Path | None:
    log(f"Rendering Event Performance card for {event['name']}…")
    leagues_js = json.dumps(event.get("leagues") or [])
    page.evaluate(
        f"""
        () => {{
          renderTrackRecord._eventName = {json.dumps(event['name'])};
          renderTrackRecord._eventStart = {json.dumps(event['start'])};
          renderTrackRecord._eventEnd = {json.dumps(event['end'])};
          renderTrackRecord._eventFilters = {leagues_js};
        }}
        """
    )
    page.wait_for_timeout(200)
    try:
        with page.expect_download(timeout=15000) as download_info:
            page.evaluate("async () => { await _exportEventPerfCard(); }")
    except Exception as exc:
        log(f"  Event Performance card for {event['name']} failed to generate: {exc}")
        return None
    download = download_info.value
    path = out_dir / download.suggested_filename
    download.save_as(str(path))
    log(f"  saved {path} ({path.stat().st_size/1024:.0f} KB)")
    return path


def get_event_stats(page) -> dict | None:
    """Win/loss/pct/units for the event window just rendered by
    generate_event_card() — reads window._cvEventPeriodData.totalP, which
    the card renderer already computed and left on the page. Note: the
    cP() in scope here (docs/app.html ~line 18044) names the units field
    "units", not "u" like the other cP() defined near line 11609 — they're
    separate closures, easy to mix up (this was a real bug: reading t.u
    silently returned undefined -> "N/A" in every event caption/video)."""
    return page.evaluate(
        """
        () => {
          const d = window._cvEventPeriodData;
          if (!d || !d.totalP) return null;
          const t = d.totalP;
          return { w: t.w, l: t.l, n: t.n, pct: t.pct, units: t.units };
        }
        """
    )


def get_year_stats(page, year: int, pf: dict | None = None) -> dict:
    """Win/loss/pct/units for a full calendar year, computed directly from
    the real ledger's date field. The underlying app has no "calendar
    year" period option (only YESTERDAY/ROLLING 7D/LAST MONTH/etc via
    renderTrackRecord._sportPeriod), so this bypasses that system entirely
    rather than trying to force a year-long window through it. Same unit-
    normalized pnl convention as everywhere else (win: decOdds-1, loss:
    -1) so the units figure is directly comparable to daily/weekly/
    monthly numbers."""
    pf = pf or public_filter(page)
    return page.evaluate(
        """
        ([year, lateIds]) => {
          const L = new Set(lateIds || []);
          const start = year + '-01-01', end = year + '-12-31';
          // same scope as every other published figure (recognised leagues only; no parlays; no retired MLS/Bundesliga) so the TOTAL row equals the sum of its rows
          const inScope = window._cvScoped || (p => { const t = window._normSport(p); const bt = String(p.betType || '').toUpperCase(); return !(bt === 'PARLAY' || bt === 'PL_PARLAY' || p.hA === 'PARLAY' || p.hA === 'NBA-PARLAY') && window._broadSportOf(t) !== null && !['MLS', 'BUND', 'BL'].includes(t); });
          const inYear = getP().filter(p => p.date && p.date >= start && p.date <= end && !L.has(p.id) && inScope(p));
          const settled = inYear.filter(p => p.outcome === 'win' || p.outcome === 'loss');
          const w = settled.filter(p => p.outcome === 'win').length;
          const l = settled.length - w;
          const units = settled.reduce((a, p) => {
            if (p.outcome === 'win') return a + (parseFloat(p.decOdds) || 2) - 1;
            if (p.outcome === 'loss') return a - 1;
            return a;
          }, 0);
          // Same 6-broad-sport grouping the Sport Performance card itself
          // uses (_normSport is the app's own helper, confirmed reachable
          // globally). _broadSportOf is NOT reliably reachable from an
          // external page.evaluate() — on the live page it ends up nested
          // inside a scope that only the app's own internal functions can
          // see (confirmed via typeof check: _normSport is a global
          // function, _broadSportOf is undefined from outside) — so its
          // mapping table is inlined here instead of calling it directly.
          const _broadSport = (tag) => {
            const t = (tag || '').toUpperCase().trim();
            if (t === 'NBA') return 'BASKETBALL';
            if (['NFL','CFB'].includes(t)) return 'FOOTBALL';
            if (['NHL','KHL','SHL','LIIGA','NLA','EXTRALIGA','NCAAH'].includes(t)) return 'HOCKEY';
            if (['PL','LIGA','SERIEA','CL','CH'].includes(t)) return 'SOCCER'; // BUND/BL excluded 2026-09-23, MLS excluded 2026-09-27, history removed from all displays
            return null;
          };
          const SPORT_ORDER = ['BASKETBALL','FOOTBALL','HOCKEY','SOCCER'];
          const bucket = {}; SPORT_ORDER.forEach(s => bucket[s] = []);
          inYear.forEach(b => { const s = _broadSport(_normSport(b)); if (s && bucket[s]) bucket[s].push(b); });
          const bySport = SPORT_ORDER.map(s => {
            const bets = bucket[s];
            const settledS = bets.filter(p => p.outcome === 'win' || p.outcome === 'loss');
            const wS = settledS.filter(p => p.outcome === 'win').length;
            const lS = settledS.length - wS;
            const unitsS = settledS.reduce((a, p) => {
              if (p.outcome === 'win') return a + (parseFloat(p.decOdds) || 2) - 1;
              if (p.outcome === 'loss') return a - 1;
              return a;
            }, 0);
            return { label: s, w: wS, l: lS, n: settledS.length, pct: settledS.length ? wS / settledS.length : null, units: unitsS };
          }).filter(s => s.n);
          // Same fix as generate_cards()'s stats block -- lockedCount must
          // be the settled count (what PICKS LOCKED implies), not every
          // bet locked in the window regardless of whether it resolved.
          return { w, l, n: settled.length, pct: settled.length ? w / settled.length : null, units, lockedCount: settled.length, bySport };
        }
        """,
        [year, pf["ids"]],
    )


# Shared by get_engine_performance / get_engine_performance_subscriber: the six period tiles on PRE-START picks only.
# `lateIds` (from public_filter) are dropped from every period; each period also reports excluded_late = how many SETTLED
# picks that dropped from it (so the JSON is auditable). Period windows are byte-for-byte what they were before the filter.
_PERIOD_TILES_JS = """
        async ({lateIds, subscriber}) => {
          const L = new Set(lateIds || []);
          // The generator loads the DEPLOYED app, which can lag a push by a few minutes: fall back to the same rule inline (keep in sync with _cvScoped in docs/app.html).
          const inScope = window._cvScoped || (p => { const t = window._normSport(p); return window._broadSportOf(t) !== null && !['MLS', 'BUND', 'BL'].includes(t); });
          // parlays never count (owner decision 2026-10-04); same fallback reasoning as inScope (the deployed app can lag a push)
          const isPar = window._isParlay || (p => { const bt = String(p.betType || '').toUpperCase(); return bt === 'PARLAY' || bt === 'PL_PARLAY' || p.hA === 'PARLAY' || p.hA === 'NBA-PARLAY'; });
          const scope = p => !isPar(p) && (!subscriber || inScope(p));
          const allRaw = getP().filter(scope);
          const allBets = allRaw.filter(p => !L.has(p.id));
          const now = Date.now();
          const yd = yesterday();
          const nowD = getMSTNow();
          const wk7ts = now - 7 * 86400000;
          const firstOfMonth = mstFirstOfMonth(nowD);
          const firstOfLastMonth = mstFirstOfMonth(new Date(nowD.getFullYear(), nowD.getMonth() - 1, 1));
          const thisMonthLbl = nowD.toLocaleDateString('en-US', {month:'short',year:'numeric'}).toUpperCase();
          const lastMonthLbl = firstOfLastMonth.toLocaleDateString('en-US', {month:'short',year:'numeric'}).toUpperCase();

          const hCalc = bets => {
            const s = bets.filter(p => p.outcome !== 'pending');
            const w = s.filter(p => p.outcome === 'win').length;
            const l = s.filter(p => p.outcome === 'loss').length;
            const u = s.reduce((a, p) => {
              if (p.outcome === 'win') return a + (parseFloat(p.decOdds) || 2) - 1;
              if (p.outcome === 'loss') return a - 1;
              return a;
            }, 0);
            return { w, l, n: s.length, pct: s.length ? w / s.length : null, units: u };
          };

          const todayStr = today();
          const windows = [
            ['TODAY', 'TODAY', '', p => p.date === todayStr],
            ['YESTERDAY', 'YESTERDAY', '', p => p.date === yd],
            ['ROLLING_7D', 'ROLLING 7D', '', p => p.lockedAt && p.lockedAt >= wk7ts],
            ['THIS_MONTH', 'THIS MONTH', thisMonthLbl, p => p.lockedAt && p.lockedAt >= firstOfMonth.getTime()],
            ['LAST_MONTH', 'LAST MONTH', lastMonthLbl, p => p.lockedAt && p.lockedAt >= firstOfLastMonth.getTime() && p.lockedAt < firstOfMonth.getTime()],
            ['ALL_TIME', 'ALL TIME', '', p => true],
          ];
          // ROLLING 7D is a SLIDING window: a figure frozen at this file's build time disagrees with the engine terminal a few hours later (the window drops old picks as the clock moves).
          // So the file also carries the picks that can fall inside any rolling window of the next ~2 days -- [lockedAtMs, 1=win|0=loss, units] -- and the landing page recomputes ROLLING 7D
          // from them with the VIEWER'S clock, using exactly the rule above (lockedAt >= now - 7 days). Same pick set as every period here (allBets), pushes excluded.
          window.__rolling7Series = allBets
            .filter(p => p.lockedAt && p.lockedAt >= now - 9 * 86400000 && (p.outcome === 'win' || p.outcome === 'loss'))
            .sort((a, b) => a.lockedAt - b.lockedAt)
            .map(p => [p.lockedAt, p.outcome === 'win' ? 1 : 0, p.outcome === 'win' ? +(((parseFloat(p.decOdds) || 2) - 1)).toFixed(4) : -1]);
          return windows.map(([key, label, sub, f]) => {
            const perf = hCalc(allBets.filter(f));
            const full = hCalc(allRaw.filter(f));
            return { key, label, sub, w: perf.w, l: perf.l, n: perf.n, pct: perf.pct, units: perf.units,
                     excluded_late: full.n - perf.n };
          });
        }
        """


def get_engine_performance(page, pf: dict | None = None) -> dict | None:
    """Today/Yesterday/Rolling 7D/This Month/Last Month/All Time win-loss-
    units, computed with the exact same hCalc() logic as the home page's
    Engine Performance boxes (docs/app.html renderHomePage), on PRE-START
    picks only (known-late manual locks dropped -- see public_filter /
    scripts/lock_timing.py). Written to docs/engine_performance.json so the
    landing page (a separate static site with no Supabase access of its
    own) can mirror these numbers without duplicating the whole
    ledger/auth setup -- it just fetches this JSON, which gets refreshed by
    this same automated run."""
    pf = pf or public_filter(page)
    return page.evaluate(_PERIOD_TILES_JS, {"lateIds": pf["ids"], "subscriber": False})


def get_engine_performance_subscriber(page, pf: dict | None = None) -> dict | None:
    """Same Today/Yesterday/Rolling 7D/This Month/Last Month/All Time
    hCalc() logic as get_engine_performance() above, pre-filtered to match
    the home page's own "// ENGINE PERFORMANCE" card (docs/app.html
    renderHomePage's keptBets) EXACTLY, via the same
    window._broadSportOf(window._normSport(p))!==null predicate that card
    already uses, instead of a separately-maintained sport-code list.

    Previously filtered to a hand-maintained SUBSCRIBER_CODES set (the 5
    paid products: nfl/cfb/nba/nhl/soccer's 6 leagues) that deliberately
    excluded the personal-use hockey leagues (KHL/SHL/LIIGA/College
    Hockey) renderHomePage's keptBets DOES include -- explicit request,
    2026-09-16: the two pages' ALL TIME (and every other period) numbers
    were confirmed live to disagree by exactly that gap (674-305 on the
    home page vs 627-253 published here), and the user wants
    clairvoyanceengine.info to always match the home page exactly, not
    stay narrower. Reusing the home page's own predicate (rather than
    updating SUBSCRIBER_CODES to add the missing codes by hand) means the
    two can never silently drift apart again the way they just did --
    whatever renderHomePage's keptBets counts, this now counts too, since
    it calls the exact same functions rather than a second copy of the
    same logic.

    2026-10-02: now also pre-start-locks-only (see get_engine_performance), so
    it equals the Home tiles' PRE-START companion line, not the headline tiles.

    2026-10-03: retired MLS / Bundesliga picks are no longer counted (window._cvScoped in docs/app.html / lt.IN_SCOPE_CODES) -- explicit owner decision; the Home and Overall cards
    use the same predicate, so the app, the landing page and these JSONs agree."""
    pf = pf or public_filter(page)
    return page.evaluate(_PERIOD_TILES_JS, {"lateIds": pf["ids"], "subscriber": True})


def get_sport_performance(page, pf: dict | None = None) -> dict | None:
    """Today / Last Month / This Month / All Time win-loss-units, broken
    down by league, computed with the exact same leagueMap categorization
    and calc logic as the home page's own "// PERIOD PERFORMANCE — LEAGUE"
    table (docs/app.html renderHomePage) -- THIS MONTH matches that table's
    own default toggle (window._homeLgPerfPeriod defaults to 'month', i.e.
    current month-to-date, not the prior completed month), TODAY matches
    that table's 'today' toggle (p.date === todayStr, the real-world game
    date, same as the home page's own TODAY summary card), and LAST MONTH
    matches the same firstOfLastMonth/firstOfMonth window
    get_engine_performance() above already uses for its own LAST_MONTH
    bucket. Written to docs/sport_performance.json for the same reason
    engine_performance.json exists -- so the landing page can mirror these
    numbers without its own Supabase access. PRE-START picks only (2026-10-02,
    see public_filter); each section reports excluded_late."""
    pf = pf or public_filter(page)
    return page.evaluate(
        """
        async (lateIds) => {
          const L = new Set(lateIds || []);
          const isPar = window._isParlay || (p => { const bt = String(p.betType || '').toUpperCase(); return bt === 'PARLAY' || bt === 'PL_PARLAY' || p.hA === 'PARLAY' || p.hA === 'NBA-PARLAY'; });
          const allRaw = getP().filter(p => !isPar(p));   // parlays never count (owner decision 2026-10-04)
          const allBets = allRaw.filter(p => !L.has(p.id));
          const nowD = getMSTNow();
          const firstOfMonth = mstFirstOfMonth(nowD);
          const firstOfLastMonth = mstFirstOfMonth(new Date(nowD.getFullYear(), nowD.getMonth() - 1, 1));
          const thisMonthLbl = nowD.toLocaleDateString('en-US', {month:'short',year:'numeric'}).toUpperCase();
          const lastMonthLbl = firstOfLastMonth.toLocaleDateString('en-US', {month:'short',year:'numeric'}).toUpperCase();

          // Deliberate copy of renderOverall's own leagueMap (docs/app.html)
          // -- no shared constant between the two, so if a league is ever
          // added/renamed there, update both or they'll silently drift on
          // which leagues this snapshot covers. World Cup deliberately
          // dropped from THIS copy even before it was retired 2026-09-08
          // -- not a real recurring league on a Last Month/All Time
          // snapshot the way the other rows are. MLB/WNBA/CBB removed
          // 2026-09-08 when all three were retired from the engine
          // entirely; KHL added the same day to match the real app.html
          // leagueMap, which already had it.
          //
          // Real bug, found and fixed 2026-09-24: this matched on the raw
          // p.sport field directly (p.sport.toUpperCase()===code), but a
          // large share of NFL bets (and some CFB) are stored with the
          // broad/ambiguous sport:'FOOTBALL' plus the specific league in a
          // separate league:'NFL' field -- neither 'NFL' nor 'FB' equals
          // 'FOOTBALL', so every one of those bets silently matched no
          // leagueMap entry at all and vanished from this breakdown.
          // Confirmed live: NFL showed 17W-18L here vs the home page's own
          // real 83W-61L (112 real NFL bets tagged sport:'FOOTBALL' were
          // being dropped); CFB was off by a smaller but real amount too.
          // The home page's own League Performance table (docs/app.html,
          // both renderOverall's and renderHomePage's copies) never had
          // this bug -- it classifies via p._spUC, precomputed as
          // window._normSport(p), which already resolves the FOOTBALL/
          // BASKETBALL/HOCKEY/SOCCER ambiguity by preferring the league
          // field when the sport tag is one of those broad buckets. Since
          // this script's page.evaluate runs against the same loaded
          // app.html, window._normSport is available here too -- switched
          // to it directly instead of maintaining a second, weaker
          // classifier that can silently diverge from the one true one.
          const leagueMap = [
            {lbl:'NFL',code:'NFL'},{lbl:'CFB',code:'CFB'},
            {lbl:'NHL',code:'NHL'},{lbl:'College Hockey',code:'NCAAH'},
            {lbl:'SHL',code:'SHL'},{lbl:'LIIGA',code:'LIIGA'},{lbl:'NLA',code:'NLA'},{lbl:'EXTRALIGA',code:'EXTRALIGA'},{lbl:'KHL',code:'KHL'},
            {lbl:'NBA',code:'NBA'},
            {lbl:'Champions League',code:'CL'},
            {lbl:'Premier League',code:'PL'},{lbl:'La Liga',code:'LIGA'},
            {lbl:'Serie A',code:'SERIEA'},
          ];

          const byLeague = bets => leagueMap.map(lm => {
            const lb = bets.filter(p => window._normSport(p) === lm.code);
            if (!lb.length) return null;
            const w = lb.filter(p => p.outcome === 'win').length, l = lb.filter(p => p.outcome === 'loss').length;
            const u = lb.reduce((a, p) => {
              if (p.outcome === 'win') return a + (parseFloat(p.decOdds) || 2) - 1;
              if (p.outcome === 'loss') return a - 1;
              return a;
            }, 0);
            return { lbl: lm.lbl, w, l, n: lb.length, pct: lb.length ? w / lb.length : null, units: u };
          }).filter(Boolean).sort((a, b) => b.n - a.n);
          // settled picks that fall in a covered league (what byLeague counts) -- for excluded_late
          const nCovered = bets => bets.filter(p => leagueMap.some(lm => window._normSport(p) === lm.code)).length;

          const settledOf = bs => bs.filter(p => p.outcome !== 'pending');
          const win = {
            thisMonth: p => p.lockedAt && p.lockedAt >= firstOfMonth.getTime(),
            lastMonth: p => p.lockedAt && p.lockedAt >= firstOfLastMonth.getTime() && p.lockedAt < firstOfMonth.getTime(),
            // Matches p.date, not lockedAt -- same real-world game date the
            // home page's own 'today' toggle and TODAY summary card use, not
            // a "locked in the last 24h" count.
            today: p => p.date === today(),
            // 2026-10-09 (owner): ROLLING 7D by league -- same rule as the home page's ROLLING 7D card (lockedAt within the last 7 days).
            rolling7: p => p.lockedAt && p.lockedAt >= Date.now() - 7 * 86400000,
            all: p => true,
          };
          const section = (label, f) => {
            const kept = settledOf(allBets).filter(f), full = settledOf(allRaw).filter(f);
            return { label, leagues: byLeague(kept), excluded_late: nCovered(full) - nCovered(kept) };
          };
          // ROLLING 7D is a SLIDING window, so a section frozen at this file's build time drifts from the engine terminal as the clock moves. The file therefore also carries, per league label,
          // the picks that can fall inside any rolling 7-day window over the next ~2 days -- [lockedAtMs, 1=win|0=loss, units] -- and the landing page recomputes ROLLING 7D per league from them
          // with the viewer's clock (same pick set as every section here: allBets, covered leagues only, pushes excluded).
          const rolling7_series = {};
          const nowMs = Date.now();
          settledOf(allBets).forEach(p => {
            if (!p.lockedAt || p.lockedAt < nowMs - 9 * 86400000 || (p.outcome !== 'win' && p.outcome !== 'loss')) return;
            const lm = leagueMap.find(x => window._normSport(p) === x.code);
            if (!lm) return;
            (rolling7_series[lm.lbl] = rolling7_series[lm.lbl] || []).push([p.lockedAt, p.outcome === 'win' ? 1 : 0, p.outcome === 'win' ? +(((parseFloat(p.decOdds) || 2) - 1)).toFixed(4) : -1]);
          });
          Object.values(rolling7_series).forEach(a => a.sort((x, y) => x[0] - y[0]));
          return {
            today: section('TODAY', win.today),
            lastMonth: section(lastMonthLbl, win.lastMonth),
            thisMonth: section(thisMonthLbl, win.thisMonth),
            rolling7: section('ROLLING 7D', win.rolling7),
            allTime: section('ALL TIME', win.all),
            rolling7_series,
          };
        }
        """,
        pf["ids"],
    )


def write_landing_json(page, now_mt: datetime, pf: dict | None = None, out_dir: Path | None = None) -> dict:
    """Compute and write the 3 landing-page JSONs (engine_performance.json, engine_performance_subscriber.json,
    sport_performance.json) on PRE-START picks only -- the ONE writer, called by both this script's run() and
    auto_lock_settle.write_landing_performance(), so the two can never diverge. Each file carries a machine-readable
    "basis" (+ basis_note and basis_detail counts: picks excluded as known-late, unknown-timing picks included, by league).
    A failure in one file is logged and does not stop the others (same as before). Returns the pf dict for reuse."""
    out_dir = out_dir or (ROOT / "docs")
    stamp = now_mt.strftime("%Y-%m-%d %H:%M MT")
    pf = pf or public_filter(page)
    # Owner decision 2026-10-03: the LANDING page figures include picks locked after the game started (the exported Social-tab cards stay pre-start-only; `pf` is
    # left untouched for them). Dropping the known-late ids here is the whole change; the basis fields below say so honestly.
    land_pf = dict(pf, ids=list(pf.get("internal") or [])) if LANDING_INCLUDES_LATE else pf     # the landing page keeps known-late picks
    for name, fn, basis_fn, wrap in (
        ("engine_performance.json", get_engine_performance, basis_for_engine, lambda r: {"periods": r}),
        ("engine_performance_subscriber.json", get_engine_performance_subscriber, basis_for_subscriber, lambda r: {"periods": r}),
        ("sport_performance.json", get_sport_performance, basis_for_sport, lambda r: dict(r)),
    ):
        try:
            res = fn(page, land_pf)
            if res:
                basis = _landing_basis(basis_fn(pf)) if LANDING_INCLUDES_LATE else basis_fn(pf)
                extra = {}
                if name.startswith("engine_performance"):
                    # the sliding-window source for ROLLING 7D (see _PERIOD_TILES_JS); [] if the page could not provide it, and the landing page then uses the precomputed period
                    try:
                        extra = {"rolling7_series": page.evaluate("() => window.__rolling7Series || []")}
                    except Exception:
                        extra = {"rolling7_series": []}
                (out_dir / name).write_text(json.dumps({"generated_at": stamp, **basis, **wrap(res), **extra}, separators=(",", ":") if extra else None, indent=None if extra else 2))
                log(f"Wrote {out_dir / name}")
        except Exception as e:
            log(f"WARNING: {name} snapshot failed: {e}")
    return pf


def run(out_dir: Path, force: set[str] | None = None, json_only: bool = False) -> dict:
    """json_only=True stops right after writing engine_performance.json/
    sport_performance.json (skips card/video generation and email
    entirely) -- lets refresh_landing_performance.py reuse this same
    browser-launch + Supabase-load + snapshot logic for a lightweight,
    frequent-cadence refresh, without duplicating any of it or paying
    for card/video work nothing needs on that cadence."""
    from playwright.sync_api import sync_playwright

    force = force or set()
    out_dir.mkdir(parents=True, exist_ok=True)
    now_mt = _mt_now()
    yesterday_mt = now_mt - timedelta(days=1)
    # `force` (from --force, review-only) bypasses the date gate for a
    # given period without touching the real cadence for every other
    # day — e.g. forcing "weekly" for a one-off review doesn't also
    # force monthly/yearly, and doesn't change what fires on a normal
    # unforced run.
    is_sunday = now_mt.weekday() == 6 or "weekly" in force
    is_first_of_month = now_mt.day == 1 or "monthly" in force
    is_new_year = (now_mt.month == 1 and now_mt.day == 1) or "yearly" in force
    # Deterministic, days-since-epoch cadence (same pattern as
    # get_rotation_item) — no stored state, can't drift or double-fire.
    is_biweekly = (now_mt.date() - ROTATION_EPOCH.date()).days % 14 == 0 or "alltime" in force

    result = {"daily": None, "weekly": None, "monthly": None, "yearly": None, "events": [], "alltime": None}

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 1400, "height": 1000}, accept_downloads=True)
        page = context.new_page()
        log(f"Loading {APP_URL} …")
        # ?nologo=1: the in-app team-logo feature (docs/app.html _teamLogoHTML) must never reach an exported/public graphic.
        # ?nobootpull=1: this script loads the ledger itself just below, so the app's own boot pull (a complete raw ledger download, ~5 MB) would be a pure duplicate (see auto_lock_settle.NOBOOT_QS).
        page.goto(APP_URL + ("&" if "?" in APP_URL else "?") + "nologo=1&nobootpull=1", wait_until="load", timeout=60000)
        page.wait_for_timeout(3000)

        # The ledger comes from the committed backup first (2026-11-04, Supabase egress): it is the same ledger -- every lock / settle run that changes it writes it -- and costs no Supabase egress,
        # where the complete raw pull below was ~5 MB on every daily run. Supabase stays as the fallback when the backup is missing or unreadable.
        from_backup = False
        bet_count = None
        try:
            _bk = json.loads((ROOT / "docs" / "picks_backup.json").read_text())
            if isinstance(_bk, list) and _bk:
                page.evaluate("(preds) => { saveP(preds); }", _bk)
                bet_count = len(_bk)
                from_backup = True
        except Exception as exc:
            log(f"docs/picks_backup.json not usable ({exc}) -- pulling the ledger from Supabase instead")

        bet_count = bet_count if bet_count is not None else page.evaluate(
            """
            async () => {
              // PostgREST caps a single response at 1000 rows by default —
              // the real ledger is already past that, so an unpaginated
              // fetch here would silently undercount getP() (which feeds
              // both the cards and the milestone streak/count check).
              // Page through with the Range header until a batch comes
              // back short.
              const rows = [];
              let offset = 0;
              const page_size = 1000;
              while (true) {
                // outcome=neq._removed excludes soft-deleted rows (real
                // DELETEs are blocked by RLS, see _deleteBetsFromSupabase
                // in docs/app.html -- removal is a PATCH to outcome:
                // '_removed' on the row's own column, not inside raw,
                // which this headless pull never touched before, so a
                // "removed" test/bad bet kept showing up in every daily
                // video/breakdown indefinitely even after being wiped in
                // the live app.
                const r = await fetch(SUPABASE_URL + '/rest/v1/bets?select=raw&order=date.desc&outcome=neq._removed', {
                  headers: {
                    apikey: SUPABASE_KEY, Authorization: 'Bearer ' + SUPABASE_KEY,
                    Range: offset + '-' + (offset + page_size - 1),
                  }
                });
                if (!r.ok) return -1;
                const batch = await r.json();
                rows.push(...batch);
                if (batch.length < page_size) break;
                offset += page_size;
              }
              const preds = rows.map(x => x.raw).filter(Boolean);
              saveP(preds);
              return preds.length;
            }
            """
        )
        if bet_count is None or bet_count < 0:
            # Supabase unreadable (quota restriction / outage): use the committed backup (docs/picks_backup.json, kept current by the lock/settle workflows)
            # so the cards, captions and landing JSON still build from the last known ledger instead of the whole run failing.
            try:
                backup = json.loads((ROOT / "docs" / "picks_backup.json").read_text())
            except Exception as exc:
                raise RuntimeError(f"Failed to load bet ledger from Supabase in-page AND docs/picks_backup.json unreadable: {exc}")
            page.evaluate("(preds) => { saveP(preds); }", backup)
            bet_count = len(backup)
            log(f"WARNING: Supabase unavailable -- built from docs/picks_backup.json ({bet_count} bets)")
        else:
            log(f"Loaded {bet_count} real bets from docs/picks_backup.json (no Supabase pull) into headless session" if from_backup
                else f"Loaded {bet_count} real bets from Supabase into headless session")

        # Pre-start-locks-only basis (2026-10-02): classify the whole ledger with the shared classifier, and hand the verdict to
        # the in-page renderer BEFORE anything renders, so every exported card, caption number and JSON agrees.
        pf = public_filter(page)
        inject_public_exclusions(page, pf)

        page.evaluate("() => { try { renderTrackRecord(); } catch(e) {} }")
        page.wait_for_timeout(400)
        page.evaluate("async () => { if (document.fonts && document.fonts.ready) await document.fonts.ready; }")

        # Engine Performance / subscriber Engine Performance / Sport Performance JSON snapshots -- feed the landing page's
        # Live Track Record + Sport Performance sections via a plain fetch (it has no Supabase access of its own). Pre-start
        # locks only; see write_landing_json.
        write_landing_json(page, now_mt, pf)

        if json_only:
            browser.close()
            return result

        # Safety: the exported cards are drawn by the DEPLOYED app.html. If Pages still serves a version that predates the
        # pre-start filter (_pubDrop), its cards would still count late locks while the JSONs above do not -- refuse to render
        # (and email) public cards rather than publish figures on two different bases.
        if not page.evaluate("() => typeof _pubDrop === 'function'"):
            raise RuntimeError("deployed app.html predates the pre-start-locks-only filter (_pubDrop missing) -- refusing to "
                               "render public cards; re-run once the Pages deploy of the new app.html has finished")

        # Daily (always)
        cards, stats = generate_cards(page, out_dir, "YESTERDAY")
        result["daily"] = {"cards": cards, "stats": stats}

        # Weekly (Sundays)
        if is_sunday:
            cards, stats = generate_cards(page, out_dir, "ROLLING 7D", prefix_extra="weekly-")
            result["weekly"] = {"cards": cards, "stats": stats}

        # Monthly (1st of month — covers the month that just ended)
        if is_first_of_month:
            cards, stats = generate_cards(page, out_dir, "LAST MONTH", prefix_extra="monthly-")
            result["monthly"] = {"cards": cards, "stats": stats}

        # Year in review (Jan 1 — covers the year that just ended)
        if is_new_year:
            year_stats = get_year_stats(page, now_mt.year - 1, pf)
            result["yearly"] = {"stats": year_stats}

        # All Time (every 14 days) — a real period the app itself already
        # supports (renderTrackRecord._sportPeriod), generated the exact
        # same way as weekly/monthly. Since Launch retired (redundant
        # with All Time for this app's purposes).
        if is_biweekly:
            cards, stats = generate_cards(page, out_dir, "ALL TIME", prefix_extra="alltime-")
            result["alltime"] = {"cards": cards, "stats": stats}

        # Events — the day after a configured window ends
        for event in EVENTS:
            end_date = datetime.strptime(event["end"], "%Y-%m-%d").date()
            if yesterday_mt.date() == end_date:
                path = generate_event_card(page, out_dir, event)
                if path:
                    event_stats = get_event_stats(page)
                    result["events"].append({"event": event, "card": path, "stats": event_stats})

        browser.close()

    return result


def build_daily_caption(stats: dict | None, date_ref: datetime) -> dict[str, str]:
    # date_ref is always yesterday relative to the run — callers must pass
    # the actual reporting date (not "today"), so this line stays accurate
    # regardless of when the workflow happens to fire.
    date_str = date_ref.strftime("%B %-d, %Y")
    tally_line = _tally_line(stats)
    ig = (
        f"Yesterday's Performance\n\n{date_str}\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"Every pick graded. Every line evaluated for edge. No guesswork.\n\n"
        f"Follow for daily signals, subscribe for exclusive graded picks, and intelligence briefs.\n\n"
        f"clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        f"#foryou #sportsbetting #bettingtips #bettingpicks"
    )
    x = (
        f"Yesterday's Performance\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"clairvoyanceengine.info\n\n#sportsbetting #bettingtips #bettingpicks"
    )
    return {"instagram": ig, "x": x}


def build_weekly_caption(stats: dict | None, week_end: datetime) -> dict[str, str]:
    week_start = week_end - timedelta(days=6)
    range_str = _fmt_date_range(week_start, week_end)
    tally_line = _tally_line(stats)
    ig = (
        f"This Week in Review — {range_str}\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"Seven days. Every pick graded, every line evaluated for edge. No guesswork.\n\n"
        f"Follow for daily signals, subscribe for exclusive graded picks, and intelligence briefs.\n\n"
        f"clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        f"#foryou #sportsbetting #bettingtips #bettingpicks #weeklyrecap"
    )
    x = (
        f"This Week in Review — {range_str}\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"Seven days. Every pick graded, every line evaluated for edge.\n\n"
        f"clairvoyanceengine.info\n\n#sportsbetting #bettingtips #weeklyrecap"
    )
    return {"instagram": ig, "x": x}


def build_alltime_caption(stats: dict | None) -> dict[str, str]:
    tally_line = _tally_line(stats)
    ig = (
        f"All Time — The Full Record\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"The full track record, tracked and graded in public from day one.\n\n"
        f"Follow for daily signals, subscribe for exclusive graded picks, and intelligence briefs.\n\n"
        f"clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        f"#foryou #sportsbetting #bettingtips #bettingpicks"
    )
    x = (
        f"All Time — The Full Record\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"The full track record, public from day one.\n\n"
        f"clairvoyanceengine.info\n\n#sportsbetting #bettingpicks"
    )
    return {"instagram": ig, "x": x}


def build_monthly_caption(stats: dict | None, month_ref: datetime) -> dict[str, str]:
    last_month = (month_ref.replace(day=1) - timedelta(days=1))
    month_str = last_month.strftime("%B %Y")
    tally_line = _tally_line(stats)
    ig = (
        f"{month_str} in the Books\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"A full month tracked, graded, and public.\n\n"
        f"Follow for daily signals, subscribe for exclusive graded picks, and intelligence briefs.\n\n"
        f"clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        f"#foryou #sportsbetting #bettingtips #bettingpicks #monthlyrecap"
    )
    x = (
        f"{month_str} in the Books\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"A full month tracked, graded, and public.\n\n"
        f"clairvoyanceengine.info\n\n#sportsbetting #bettingpicks #monthlyrecap"
    )
    return {"instagram": ig, "x": x}


def build_yearly_caption(stats: dict | None, year: int) -> dict[str, str]:
    tally_line = _tally_line(stats)
    ig = (
        f"{year} in the Books\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"A full year tracked, graded, and public.\n\n"
        f"Follow for daily signals, subscribe for exclusive graded picks, and intelligence briefs.\n\n"
        f"clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        f"#foryou #sportsbetting #bettingtips #bettingpicks #yearinreview"
    )
    x = (
        f"{year} in the Books\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"A full year tracked, graded, and public.\n\n"
        f"clairvoyanceengine.info\n\n#sportsbetting #bettingpicks #yearinreview"
    )
    return {"instagram": ig, "x": x}


def build_event_caption(event: dict, stats: dict | None = None) -> dict[str, str]:
    event_hashtag = "#" + "".join(w.capitalize() for w in event["name"].split())
    tally_line = _tally_line(stats)
    ig = (
        f"{event['name']} is in the books.\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"Every pick tracked. Every result public. No guesswork.\n\n"
        f"Follow for daily signals, subscribe for exclusive graded picks, and intelligence briefs.\n\n"
        f"clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        f"#foryou #sportsbetting #bettingtips #bettingpicks {event_hashtag}"
    )
    x = (
        f"{event['name']} is in the books.\n\nThis is Clairvoyance.\n\n{tally_line}"
        f"Clairvoyance Engine doesn't miss. 🎯\n\n"
        f"#SportsBetting {event_hashtag}"
    )
    return {"instagram": ig, "x": x}


def build_grading_caption() -> dict[str, str]:
    ig = (
        "Not all picks are created equal.\n\nThis is Clairvoyance.\n\n"
        "Every signal gets graded before it goes public — some clear the bar, some don't make the cut at all. "
        "That's the point. We're not chasing volume, we're chasing quality.\n\n"
        "No hype. No \"lock of the century.\" Just picks that clear the bar, and ones that don't get thrown out.\n\n"
        "Follow for daily signals, subscribe for exclusive graded picks, and intelligence briefs.\n\n"
        "clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        "#foryou #sportsbetting #bettingtips #bettingpicks"
    )
    x = (
        "Not all picks are created equal.\n\nEvery signal gets graded before it goes public. "
        "If the numbers don't clear our bar, it doesn't get posted.\n\n"
        "clairvoyanceengine.info\n\n#sportsbetting #bettingpicks #handicapping"
    )
    return {"instagram": ig, "x": x}


def build_subscription_caption() -> dict[str, str]:
    # Copy is data-driven from ad_coverage.py (pinned to the real pricing/leagues by scripts/test_ad_coverage.py).
    # The old Base/Plus/Insider/Day-Pass/Weekend-Pass tiers were retired 2026-09-09: pricing is now 1-5 sport
    # products, $30-$100 per 30 days.
    import ad_coverage as ac
    ig = (
        "Full access. No guesswork.\n\nThis is Clairvoyance.\n\n"
        f"Pick any combination of sports -- NFL, CFB, NBA, soccer, hockey -- and get {ac.CORE_COPY}. "
        f"${ac.PRICE_FROM} to ${ac.PRICE_ALL} for {ac.ACCESS_DAYS} days. The more sports you add, the less you pay per sport.\n\n"
        "clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        "#foryou #sportsbetting #bettingtips #bettingpicks"
    )
    x = (
        "Full access. No guesswork.\n\n"
        f"1-5 sports, ${ac.PRICE_FROM} to ${ac.PRICE_ALL} per {ac.ACCESS_DAYS} days. Pick any combination.\n\n"
        "clairvoyanceengine.info\n\n#sportsbetting #bettingpicks"
    )
    return {"instagram": ig, "x": x}


def build_educational_caption(topic: dict) -> dict[str, str]:
    body = " ".join(topic["lines"])
    ig = (
        f"{topic['title']}\n\nThis is Clairvoyance.\n\n{body}\n\n"
        f"Follow for daily signals, subscribe for exclusive graded picks, and intelligence briefs.\n\n"
        f"clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        f"#foryou #sportsbetting #bettingtips #bettingpicks"
    )
    x = f"{topic['title']}\n\n{body}\n\nclairvoyanceengine.info\n\n#sportsbetting #bettingpicks"
    return {"instagram": ig, "x": x}


def build_covers_caption() -> dict[str, str]:
    # League list / counts come from ad_coverage.py (pinned to auto_lock_settle.PRODUCT_SPORTS by
    # scripts/test_ad_coverage.py) so this caption can't keep advertising a retired league again --
    # it kept saying MLS after MLS retired (found 2026-10-02) and "5 sports" when the landing page
    # says 4.  History: MLB/WNBA/tennis/CBB/World Cup retired 2026-09-08, Bundesliga 2026-09-23,
    # MLS 2026-09-27; Liiga/SHL/NLA/Extraliga joined the sold Hockey product 2026-09-23/29.
    import ad_coverage as ac
    blurb = ac.coverage_blurb()
    ig = (
        "One engine. Every sport that matters.\n\nThis is Clairvoyance.\n\n"
        f"{blurb}, picks graded and results tracked publicly -- model outputs, not gut feelings.\n\n"
        "Follow for daily signals, subscribe for exclusive graded picks, and intelligence briefs.\n\n"
        "clairvoyanceengine.info\nIG @clairvoyanceengine\nX @clairvoyanceeng\n\n"
        "#foryou #sportsbetting #bettingtips #bettingpicks"
    )
    x = (
        f"One engine. Every sport that matters.\n\n{ac.LEAGUE_COUNT} leagues, every pick graded.\n\n"
        "clairvoyanceengine.info\n\n#sportsbetting #bettingpicks"
    )
    return {"instagram": ig, "x": x}


def _caption_block(title: str, text: str) -> str:
    html_text = text.replace("\n", "<br>")
    return (
        f'<h3 style="margin-bottom:4px;color:#1a1a2e">{title}</h3>'
        f'<div style="background:#14001f;border-radius:6px;padding:12px 16px;color:#eee;'
        f'font-family:monospace;font-size:13px;white-space:pre-wrap;margin-bottom:20px">{html_text}</div>'
    )


SEND_FAILURES: list[str] = []


BUNDLE_DIR: Path | None = None      # set by --bundle-dir: queue sections for the single daily "Social content" email (social_bundle.py) instead of sending one email each


def send_email(subject: str, cards: list[Path], captions: dict[str, str], intro: str = "") -> None:
    if not SOCIAL_CARD_EMAIL_TO:
        log(f"No recipient set (SOCIAL_CARD_EMAIL_TO) — skipping send for: {subject}")
        return
    filename_list_html = "".join(f"<li>{p.name}</li>" for p in cards)
    section_html = (
        f"<p>{intro}</p>"
        f"<p>Cards attached:</p><ul>{filename_list_html}</ul>"
        f"<p>Captions below, ready to copy-paste:</p>"
        f"{_caption_block('Instagram caption', captions['instagram'])}"
        f"{_caption_block('X caption', captions['x'])}"
    )
    if BUNDLE_DIR is not None:
        import social_bundle
        social_bundle.add_section(BUNDLE_DIR, subject.replace("Clairvoyance — ", "", 1), section_html, cards)
        log(f"Queued for the Social content email: {subject} ({len(cards)} attachment(s))")
        return
    body_html = _EMAIL_WRAP_OPEN + section_html + _EMAIL_WRAP_CLOSE
    ok, msg = _send_gmail(subject, SOCIAL_CARD_EMAIL_TO, body_html, attachments=cards)
    if not ok:
        # Recorded, not raised: a Gmail hiccup on the daily email must not abort the weekly / monthly / rotation emails queued behind it. main() ends the run RED if any send failed.
        log(f"ERROR: Gmail send failed for '{subject}': {msg}")
        SEND_FAILURES.append(subject)
        return
    log(f"Email sent: {subject} ({len(cards)} attachment(s))")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-email", action="store_true", help="generate cards only, skip sending")
    parser.add_argument("--out-dir", default="/tmp/cv_social_cards")
    parser.add_argument("--force", default="", help="comma-separated periods to force past today's date "
                         "gate for review (weekly,monthly,yearly,alltime) — does not affect the real "
                         "cadence for anything not explicitly listed")
    parser.add_argument("--bundle-dir", default="", help="queue every email as a section in this directory instead of sending (one combined email via send_social_bundle.py)")
    parser.add_argument("--json-only", action="store_true",
                         help="refresh docs/engine_performance.json + docs/sport_performance.json only -- "
                              "skips card/video generation and email entirely. For a lightweight, frequent "
                              "intraday refresh separate from the once-daily full run (see "
                              "landing-performance-refresh.yml).")
    args = parser.parse_args()
    global BUNDLE_DIR
    BUNDLE_DIR = Path(args.bundle_dir) if args.bundle_dir else None

    out_dir = Path(args.out_dir)
    now_mt = _mt_now()
    yesterday_mt = now_mt - timedelta(days=1)
    force = {p.strip() for p in args.force.split(",") if p.strip()}

    if args.json_only:
        run(out_dir, force=force, json_only=True)
        return

    result = run(out_dir, force=force)

    # Daily
    daily = result["daily"]
    captions = build_daily_caption(daily["stats"], yesterday_mt)
    log("Daily captions:\n--- IG ---\n" + captions["instagram"] + "\n--- X ---\n" + captions["x"])

    # IG gets the video, X gets a still of the same fully-settled content —
    # Track Record/Sport Perf/League Perf PNG cards are no longer attached
    # at all (superseded by the video+still pair).
    daily_attachments = []
    stats = daily["stats"] or {}
    if stats.get("w") is not None:
        try:
            from generate_video_reveal import record_stats_reveal, record_stats_still, record_breakdown_reveal, record_breakdown_still, STATS_VARIANT_NAMES
            # Rotate the visual style by weekday (same index basis as the
            # caption hook rotation) so consecutive daily videos don't all
            # look identical.
            variant = STATS_VARIANT_NAMES[yesterday_mt.weekday() % len(STATS_VARIANT_NAMES)]
            video_path = out_dir / f"cv-reveal-{yesterday_mt.strftime('%Y%m%d')}.mp4"
            record_stats_reveal(
                headline="YESTERDAY'S PERFORMANCE",
                record=f"{stats['w']}W-{stats['l']}L",
                pct=_fmt_pct(stats.get("pct")),
                units=_fmt_units(stats.get("units")),
                locked=str(stats.get("lockedCount", "—")),
                out_path=video_path,
                variant=variant,
                date_str=yesterday_mt.strftime("%B %-d, %Y"),
            )
            log(f"Daily video variant: {variant}")
            daily_attachments.append(video_path)
            log(f"Video reveal generated: {video_path}")

            still_path = out_dir / f"cv-reveal-still-{yesterday_mt.strftime('%Y%m%d')}.png"
            record_stats_still(
                headline="YESTERDAY'S PERFORMANCE",
                record=f"{stats['w']}W-{stats['l']}L",
                pct=_fmt_pct(stats.get("pct")),
                units=_fmt_units(stats.get("units")),
                locked=str(stats.get("lockedCount", "—")),
                out_path=still_path,
                variant=variant,
                date_str=yesterday_mt.strftime("%B %-d, %Y"),
            )
            daily_attachments.append(still_path)
            log(f"Stats still generated: {still_path}")

            if stats.get("bySport"):
                rows = _breakdown_rows(stats)
                breakdown_path = out_dir / f"cv-breakdown-{yesterday_mt.strftime('%Y%m%d')}.mp4"
                record_breakdown_reveal("SPORT PERFORMANCE", rows, breakdown_path)
                daily_attachments.append(breakdown_path)
                log(f"Breakdown video generated: {breakdown_path}")

                breakdown_still_path = out_dir / f"cv-breakdown-still-{yesterday_mt.strftime('%Y%m%d')}.png"
                record_breakdown_still("SPORT PERFORMANCE", rows, breakdown_still_path)
                daily_attachments.append(breakdown_still_path)
                log(f"Breakdown still generated: {breakdown_still_path}")
        except Exception as exc:
            # Video is a bonus on top of the cards, not a hard requirement
            # for the daily post — don't let a video-pipeline hiccup (e.g.
            # ffmpeg conversion issue) block the cards/captions email that
            # actually matters every day.
            log(f"Video reveal generation failed (non-fatal, skipping): {exc}")

    if not args.no_email and (stats.get("w") or 0) + (stats.get("l") or 0) == 0:
        log("No settled picks yesterday -- daily social post skipped (nothing to show).")
    elif not args.no_email:
        send_email(
            f"Clairvoyance — Daily Social Cards ({yesterday_mt.strftime('%B %d, %Y')})",
            daily_attachments, captions,
            intro="Today's social cards are attached, ready to post:",
        )

    # Weekly
    if result["weekly"]:
        captions = build_weekly_caption(result["weekly"]["stats"], yesterday_mt)
        log("Weekly captions:\n--- IG ---\n" + captions["instagram"])
        weekly_attachments = []
        w_stats = result["weekly"]["stats"] or {}
        if w_stats.get("w") is not None:
            try:
                from generate_video_reveal import record_big_recap_reveal, record_big_recap_still
                week_start = yesterday_mt - timedelta(days=6)
                range_str = _fmt_date_range(week_start, yesterday_mt)
                recap_path = out_dir / f"cv-weekly-recap-{yesterday_mt.strftime('%Y%m%d')}.mp4"
                record_big_recap_reveal(
                    tag="WEEKLY RECAP", date_range=range_str,
                    record=f"{w_stats['w']}W-{w_stats['l']}L", pct=_fmt_pct(w_stats.get("pct")),
                    units=_fmt_units(w_stats.get("units")), extra_val=str(w_stats.get("lockedCount", "—")), extra_lbl="PICKS LOCKED",
                    out_path=recap_path,
                )
                weekly_attachments.append(recap_path)
                log(f"Weekly recap video generated: {recap_path}")

                w_still_path = out_dir / f"cv-weekly-recap-still-{yesterday_mt.strftime('%Y%m%d')}.png"
                record_big_recap_still(
                    tag="WEEKLY RECAP", date_range=range_str,
                    record=f"{w_stats['w']}W-{w_stats['l']}L", pct=_fmt_pct(w_stats.get("pct")),
                    units=_fmt_units(w_stats.get("units")), extra_val=str(w_stats.get("lockedCount", "—")), extra_lbl="PICKS LOCKED",
                    out_path=w_still_path,
                )
                weekly_attachments.append(w_still_path)
                log(f"Weekly recap still generated: {w_still_path}")
            except Exception as exc:
                log(f"Weekly recap video generation failed (non-fatal, skipping): {exc}")
            if w_stats.get("bySport"):
                try:
                    from generate_video_reveal import record_breakdown_reveal, record_breakdown_still
                    rows = _breakdown_rows(w_stats)
                    w_breakdown_path = out_dir / f"cv-breakdown-weekly-{yesterday_mt.strftime('%Y%m%d')}.mp4"
                    w_range_str = _fmt_date_range(yesterday_mt - timedelta(days=6), yesterday_mt).upper()
                    record_breakdown_reveal("SPORT PERFORMANCE — ROLLING 7D", rows, w_breakdown_path, date_range=w_range_str)
                    weekly_attachments.append(w_breakdown_path)
                    log(f"Weekly breakdown video generated: {w_breakdown_path}")

                    w_bd_still_path = out_dir / f"cv-breakdown-weekly-still-{yesterday_mt.strftime('%Y%m%d')}.png"
                    record_breakdown_still("SPORT PERFORMANCE — ROLLING 7D", rows, w_bd_still_path, date_range=w_range_str)
                    weekly_attachments.append(w_bd_still_path)
                    log(f"Weekly breakdown still generated: {w_bd_still_path}")
                except Exception as exc:
                    log(f"Weekly breakdown video generation failed (non-fatal, skipping): {exc}")
        if not args.no_email:
            send_email(
                f"Clairvoyance — Weekly Recap ({yesterday_mt.strftime('%B %d, %Y')})",
                weekly_attachments, captions,
                intro="It's Sunday — here's the 7-day roundup, good pinned-post material:",
            )

    # Monthly
    if result["monthly"]:
        m_stats = result["monthly"]["stats"] or {}
        captions = build_monthly_caption(m_stats, now_mt)
        log("Monthly captions:\n--- IG ---\n" + captions["instagram"])
        monthly_attachments = []
        last_month_end = now_mt.replace(day=1) - timedelta(days=1)
        if m_stats.get("w") is not None:
            try:
                from generate_video_reveal import record_big_recap_reveal, record_big_recap_still
                recap_path = out_dir / f"cv-monthly-recap-{last_month_end.strftime('%Y%m')}.mp4"
                record_big_recap_reveal(
                    tag="MONTHLY RECAP", date_range=last_month_end.strftime("%B %Y").upper(),
                    record=f"{m_stats['w']}W-{m_stats['l']}L", pct=_fmt_pct(m_stats.get("pct")),
                    units=_fmt_units(m_stats.get("units")), extra_val=str(m_stats.get("lockedCount", "—")), extra_lbl="PICKS LOCKED",
                    out_path=recap_path,
                )
                monthly_attachments.append(recap_path)
                log(f"Monthly recap video generated: {recap_path}")

                m_still_path = out_dir / f"cv-monthly-recap-still-{last_month_end.strftime('%Y%m')}.png"
                record_big_recap_still(
                    tag="MONTHLY RECAP", date_range=last_month_end.strftime("%B %Y").upper(),
                    record=f"{m_stats['w']}W-{m_stats['l']}L", pct=_fmt_pct(m_stats.get("pct")),
                    units=_fmt_units(m_stats.get("units")), extra_val=str(m_stats.get("lockedCount", "—")), extra_lbl="PICKS LOCKED",
                    out_path=m_still_path,
                )
                monthly_attachments.append(m_still_path)
                log(f"Monthly recap still generated: {m_still_path}")
            except Exception as exc:
                log(f"Monthly recap video generation failed (non-fatal, skipping): {exc}")
            if m_stats.get("bySport"):
                try:
                    from generate_video_reveal import record_breakdown_reveal, record_breakdown_still
                    rows = _breakdown_rows(m_stats)
                    m_breakdown_path = out_dir / f"cv-breakdown-monthly-{last_month_end.strftime('%Y%m')}.mp4"
                    record_breakdown_reveal("SPORT PERFORMANCE — LAST MONTH", rows, m_breakdown_path,
                                             date_range=last_month_end.strftime("%B %Y").upper())
                    monthly_attachments.append(m_breakdown_path)
                    log(f"Monthly breakdown video generated: {m_breakdown_path}")

                    m_bd_still_path = out_dir / f"cv-breakdown-monthly-still-{last_month_end.strftime('%Y%m')}.png"
                    record_breakdown_still("SPORT PERFORMANCE — LAST MONTH", rows, m_bd_still_path,
                                            date_range=last_month_end.strftime("%B %Y").upper())
                    monthly_attachments.append(m_bd_still_path)
                    log(f"Monthly breakdown still generated: {m_bd_still_path}")
                except Exception as exc:
                    log(f"Monthly breakdown video generation failed (non-fatal, skipping): {exc}")
        if not args.no_email:
            send_email(
                f"Clairvoyance — Monthly Recap ({last_month_end.strftime('%B %Y')})",
                monthly_attachments, captions,
                intro="First of the month — last month's recap is ready:",
            )

    # Year in review (Jan 1 — video only, no static cards, since the
    # underlying app has no calendar-year period to render them against)
    if result["yearly"]:
        prior_year = now_mt.year - 1
        y_stats = result["yearly"]["stats"] or {}
        captions = build_yearly_caption(y_stats, prior_year)
        log(f"Yearly captions ({prior_year}):\n--- IG ---\n" + captions["instagram"])
        yearly_attachments = []
        if y_stats.get("w") is not None:
            try:
                from generate_video_reveal import record_big_recap_reveal, record_big_recap_still
                recap_path = out_dir / f"cv-yearly-recap-{prior_year}.mp4"
                record_big_recap_reveal(
                    tag="YEAR IN REVIEW", date_range=f"JANUARY 1 – DECEMBER 31, {prior_year}",
                    record=f"{y_stats['w']}W-{y_stats['l']}L", pct=_fmt_pct(y_stats.get("pct")),
                    units=_fmt_units(y_stats.get("units")), extra_val=str(y_stats.get("lockedCount", "—")), extra_lbl="PICKS LOCKED",
                    out_path=recap_path, duration_s=8.0,
                )
                yearly_attachments.append(recap_path)
                log(f"Yearly recap video generated: {recap_path}")

                y_still_path = out_dir / f"cv-yearly-recap-still-{prior_year}.png"
                record_big_recap_still(
                    tag="YEAR IN REVIEW", date_range=f"JANUARY 1 – DECEMBER 31, {prior_year}",
                    record=f"{y_stats['w']}W-{y_stats['l']}L", pct=_fmt_pct(y_stats.get("pct")),
                    units=_fmt_units(y_stats.get("units")), extra_val=str(y_stats.get("lockedCount", "—")), extra_lbl="PICKS LOCKED",
                    out_path=y_still_path, duration_s=8.0,
                )
                yearly_attachments.append(y_still_path)
                log(f"Yearly recap still generated: {y_still_path}")
            except Exception as exc:
                log(f"Yearly recap video generation failed (non-fatal, skipping): {exc}")
            if y_stats.get("bySport"):
                try:
                    from generate_video_reveal import record_breakdown_reveal, record_breakdown_still
                    rows = _breakdown_rows(y_stats)
                    y_breakdown_path = out_dir / f"cv-breakdown-yearly-{prior_year}.mp4"
                    record_breakdown_reveal(f"SPORT PERFORMANCE — {prior_year}", rows, y_breakdown_path,
                                             date_range=f"JANUARY 1 – DECEMBER 31, {prior_year}")
                    yearly_attachments.append(y_breakdown_path)
                    log(f"Yearly breakdown video generated: {y_breakdown_path}")

                    y_bd_still_path = out_dir / f"cv-breakdown-yearly-still-{prior_year}.png"
                    record_breakdown_still(f"SPORT PERFORMANCE — {prior_year}", rows, y_bd_still_path,
                                            date_range=f"JANUARY 1 – DECEMBER 31, {prior_year}")
                    yearly_attachments.append(y_bd_still_path)
                    log(f"Yearly breakdown still generated: {y_bd_still_path}")
                except Exception as exc:
                    log(f"Yearly breakdown video generation failed (non-fatal, skipping): {exc}")
        if yearly_attachments and not args.no_email:
            send_email(
                f"Clairvoyance — {prior_year} Year In Review",
                yearly_attachments, captions,
                intro=f"Happy New Year — here's the full {prior_year} recap:",
            )
        elif not yearly_attachments:
            log(f"Year-end recap skipped: no settled bets found for {prior_year}")

    # All Time (every 14 days)
    if result["alltime"]:
        at_stats = result["alltime"]["stats"] or {}
        captions = build_alltime_caption(at_stats)
        log("All Time captions:\n--- IG ---\n" + captions["instagram"])
        at_attachments = []
        if at_stats.get("bySport"):
            try:
                from generate_video_reveal import record_breakdown_reveal, record_breakdown_still
                rows = _breakdown_rows(at_stats)
                at_breakdown_path = out_dir / f"cv-breakdown-alltime-{now_mt.strftime('%Y%m%d')}.mp4"
                record_breakdown_reveal("SPORT PERFORMANCE — ALL TIME", rows, at_breakdown_path)
                at_attachments.append(at_breakdown_path)

                at_still_path = out_dir / f"cv-breakdown-alltime-still-{now_mt.strftime('%Y%m%d')}.png"
                record_breakdown_still("SPORT PERFORMANCE — ALL TIME", rows, at_still_path)
                at_attachments.append(at_still_path)
            except Exception as exc:
                log(f"All Time breakdown video generation failed (non-fatal, skipping): {exc}")
        if not args.no_email:
            send_email(
                "Clairvoyance — All Time Track Record",
                at_attachments, captions,
                intro="Full all-time track record, good pinned-post material:",
            )

    # Events
    for ev in result["events"]:
        captions = build_event_caption(ev["event"], ev.get("stats"))
        log(f"Event captions ({ev['event']['name']}):\n--- IG ---\n" + captions["instagram"])
        event_attachments = [ev["card"]]
        ev_stats = ev.get("stats") or {}
        if ev_stats.get("w") is not None:
            try:
                from generate_video_reveal import record_stats_reveal, record_stats_still
                slug = re.sub(r"[^a-z0-9]+", "-", ev["event"]["name"].lower()).strip("-")
                event_video_path = out_dir / f"cv-event-{slug}-{yesterday_mt.strftime('%Y%m%d')}.mp4"
                record_stats_reveal(
                    headline=ev["event"]["name"].title(),
                    record=f"{ev_stats['w']}W-{ev_stats['l']}L",
                    pct=_fmt_pct(ev_stats.get("pct")),
                    units=_fmt_units(ev_stats.get("units")),
                    locked=str(ev_stats.get("n", "—")),
                    out_path=event_video_path,
                    variant="glitch",
                )
                event_attachments.append(event_video_path)
                log(f"Event glitch video generated: {event_video_path}")

                event_still_path = out_dir / f"cv-event-{slug}-still-{yesterday_mt.strftime('%Y%m%d')}.png"
                record_stats_still(
                    headline=ev["event"]["name"].title(),
                    record=f"{ev_stats['w']}W-{ev_stats['l']}L",
                    pct=_fmt_pct(ev_stats.get("pct")),
                    units=_fmt_units(ev_stats.get("units")),
                    locked=str(ev_stats.get("n", "—")),
                    out_path=event_still_path,
                    variant="glitch",
                )
                event_attachments.append(event_still_path)
                log(f"Event still generated: {event_still_path}")
            except Exception as exc:
                log(f"Event video generation failed (non-fatal, skipping): {exc}")
        if not args.no_email:
            send_email(
                f"Clairvoyance — {ev['event']['name']} Wrap-Up",
                event_attachments, captions,
                intro=f"{ev['event']['name']} just wrapped — final performance card is ready:",
            )

    # Rotation content (grading system, educational series) — every 5th day
    # since launch, deterministic from the date. "subscription" (Choose
    # Your Tier) cut from this rotation 2026-09-03 -- see ROTATION_CONTENT.
    rotation_item = get_rotation_item(now_mt)
    if rotation_item:
        log(f"Rotation content today: {rotation_item}")
        try:
            from generate_video_reveal import (
                record_grading_tiers_reveal,
                record_educational_reveal, EDUCATIONAL_TOPICS,
            )
            if rotation_item == "covers":
                # Static pre-made asset, not a generated video — attach as-is.
                subject = "Clairvoyance — What We Cover"
                intro = "Rotation content — What Clairvoyance covers, ready to post:"
                captions = build_covers_caption()
                log(f"Rotation asset (static image): {COVERS_CARD_PATH}")
                if not args.no_email:
                    send_email(subject, [COVERS_CARD_PATH], captions, intro=intro)
            else:
                rotation_path = out_dir / f"cv-rotation-{rotation_item}-{now_mt.strftime('%Y%m%d')}.mp4"
                if rotation_item == "grading":
                    record_grading_tiers_reveal(rotation_path)
                    subject = "Clairvoyance — Pick Grading System"
                    intro = "Rotation content — Pick Grading System, ready to post:"
                    captions = build_grading_caption()
                else:
                    topic = EDUCATIONAL_TOPICS[rotation_item]
                    record_educational_reveal(topic["tag"], topic["title"], topic["lines"], rotation_path)
                    subject = f"Clairvoyance — Educational: {topic['title']}"
                    intro = "Rotation content — educational post, ready to post:"
                    captions = build_educational_caption(topic)
                log(f"Rotation video generated: {rotation_path}")
                if not args.no_email:
                    send_email(subject, [rotation_path], captions, intro=intro)
        except Exception as exc:
            log(f"Rotation content generation failed (non-fatal, skipping): {exc}")

    log("Done.")
    if SEND_FAILURES:
        raise SystemExit(f"{len(SEND_FAILURES)} email(s) failed to send: {SEND_FAILURES}")


if __name__ == "__main__":
    main()
