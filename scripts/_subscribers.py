"""
_subscribers.py — shared subscriber-list loader for segmented per-sport
locks emails, with 30-day access windows.

MVP: manually-edited data/subscribers.json, no payment automation yet.
Venmo is the payment method for now -- when someone pays, add them with
manage_subscribers.py (or call add_subscriber() directly) and commit the
resulting file. No webhook, no database; this is intentionally the
simplest thing that works for a manually-tracked MVP.

Schema: {"nfl": [{"email": "a@x.com", "added": "2026-08-23T00:00:00+00:00"},
...], ...} -- one list of timestamped entries per paid product. "added" is
the access-window start; recipients_for() only includes entries less than
EXPIRY_DAYS old, so a subscriber silently drops off the list 30 days after
they were added (or last renewed) without anyone having to remember to
remove them by hand. Re-adding an email that's already on a product's list
renews it -- resets "added" to now rather than creating a duplicate entry.

The account owner's own address is always included for every product
regardless of subscriber list state, so the personal daily reference
this was originally built for keeps working with zero paying subscribers.

5 paid products: nfl, cfb, nba, hockey, soccer (all leagues in a product
bundled as one purchase, not sold separately -- soccer originally bundled
6 leagues, the 5 European leagues + MLS; Bundesliga retired 2026-09-23
and MLS retired 2026-09-27, both explicit requests following real
settled-bet audits, so soccer is now just the 4 remaining European
leagues -- see PRODUCT_SPORTS' own comment in auto_lock_settle.py).

Current product contents (see PRODUCT_SPORTS in auto_lock_settle.py for the authoritative
list): hockey = NHL + Liiga + SHL + NLA + Extraliga (all sold, 2026-09-29); soccer = Champions
League, Premier League, La Liga, Serie A. KHL and NCAAH are owner-only (no stated plan to sell
them) and route to the owner-only "other" locks email. MLB, CBB and World Cup were removed from
the engine entirely (2026-09-08), so "mlb" is not a product any more -- PRODUCTS is the only
list of valid keys, and anything else found in data/subscribers.json is ignored.
"""
from __future__ import annotations
import json
import os
import subprocess
import threading
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gmail_email import send_email as _send_gmail  # noqa: E402

# WHERE THE SUBSCRIBER DATA LIVES. The list is personal data, so it is kept in a PRIVATE repo (Purple-Wraith/clairvoyance-private), not in this public
# one. Resolution order:
#   1. $CV_PRIVATE_DIR -- set by .github/actions/private-data in workflows (a checkout of the private repo);
#   2. ~/clairvoyance-private -- the local clone the admin tools (manage_subscribers.py / subscribers_admin.py) use;
#   3. data/ in this repo -- the legacy location, still read so nothing breaks before the move is finished.
# In GitHub Actions, if none of these holds a subscribers.json the list is UNAVAILABLE: see DATA_ERRORS (runs end red, and say so loudly).
_REPO = Path(__file__).resolve().parent.parent


def _resolve_data_dir() -> tuple[Path, str]:
    env = os.environ.get("CV_PRIVATE_DIR")
    if env:
        return Path(env), "private"
    local = Path.home() / "clairvoyance-private"
    if (local / "subscribers.json").exists() and not os.environ.get("GITHUB_ACTIONS"):
        return local, "private-local"
    return _REPO / "data", "legacy"


DATA_DIR, DATA_SOURCE = _resolve_data_dir()
SUBSCRIBERS_FILE = DATA_DIR / "subscribers.json"
EVENTS_FILE = DATA_DIR / "subscriber_events.json"
# The people who keep the ORIGINAL price ladder (owner 2026-12-01: "make note of who all the current payers are so their prices stay the same").  An explicit, named list -- not inferred from history --
# kept beside the subscriber list in the private repo: {"ladder": {...}, "since": ..., "emails": [...]}.  Edited by hand / on request, never by the admin tool, so it is not part of _SYNC_RELS.
LEGACY_PRICING_FILE = DATA_DIR / "legacy_pricing.json"
DATA_ERRORS: list[str] = []      # filled when the list cannot be read in Actions; callers turn a non-empty list into a red run
PRODUCTS = ("nfl", "cfb", "nba", "hockey", "soccer")
OWNER_EMAIL = os.environ.get("LOCKS_EMAIL_TO", "") or os.environ.get("SOCIAL_CARD_EMAIL_TO", "")
EXPIRY_DAYS = 30

# 30-day access price by number of simultaneous products, per the pricing
# table worked out for this MVP. Used only to ESTIMATE current recurring
# revenue from active subscription counts -- this is not a real payment
# ledger (Venmo payments aren't tracked here at all), just what someone
# following the standard pricing would owe for their current product count.
# Capped at 5 (len(PRODUCTS)) -- there is no 6th+ product to bundle anymore.
# Repriced 2026-09-09: flat $15/sport marginal cost from the 2nd product
# onward (was a $10/sport marginal, decreasing avg/sport as more were
# added) -- explicit decision not to engineer a bulk-bundle discount,
# each additional sport is charged for the real added value (more picks,
# more opportunity), not discounted to push full-package signups.
# Repriced again 2026-11-03 (explicit): $20 for the first sport, a flat +$15 for each one after it -- $20 / $35 / $50 / $65 / $80.
# Repriced 2026-12-01 (explicit): $30 / $50 / $70 / $90 / $100 (+$20 for the 2nd, 3rd and 4th sport, +$10 for the 5th / all access), for NEW SUBSCRIBERS ONLY.  Everyone who was paying on that day (the named list in legacy_pricing.json) keeps the
# ladder below (PRICING_BY_COUNT_BEFORE_20261201, $20 / $35 / $50 / $65 / $80) on every later renewal and add-on -- the named list is legacy_pricing.json in the private repo, see grandfathered_emails / pricing_at.
PRICING_BY_COUNT = {1: 30, 2: 50, 3: 70, 4: 90, 5: 100}
PRICING_BY_COUNT_BEFORE_20261201 = {1: 20, 2: 35, 3: 50, 4: 65, 5: 80}       # in force 2026-11-03 .. 2026-11-30; still the price of everyone who had paid before 2026-12-01
# The ladder this one replaced (in force 2026-09-09 .. 2026-11-02).  A payment is priced with the ladder that was in force when it was made, so repricing never rewrites
# the estimated money-in history (see pricing_at / payments_ledger).
PRICING_BY_COUNT_BEFORE_20261103 = {1: 20, 2: 30, 3: 45, 4: 60, 5: 75}
PRICING_CHANGED_AT_20261103 = datetime(2026, 11, 3, 7, 0, tzinfo=timezone.utc)        # 2026-11-03 00:00 Mountain
PRICING_CHANGED_AT = datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc)                  # 2026-12-01 00:00 Mountain: the new ladder starts here, for people who had not paid before it

# Hosted (not inline-attached) so it actually renders across mail clients --
# many strip inline/CID images or require an extra click, while a plain
# HTTPS <img src> is the standard transactional-email approach. Same
# GitHub Pages origin every other live asset (app.html, sport_
# performance.json) is already served from. docs/email_banner.jpg is a
# resized+recompressed copy of Desktop/bannerlogo2.png (1280px wide @
# JPEG q78 -- the source PNG was 843KB uncompressed at that width, too
# heavy for an email header; JPEG compresses its soft glow/gradient
# background far better than PNG does).
EMAIL_BANNER_URL = "https://purple-wraith.github.io/clairvoyance-backend/email_banner.jpg"


_MT = ZoneInfo("America/Denver")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def fmt_mt_date(dt: datetime) -> str:
    """'October 04, 2026' in Mountain time (UTC dates read a day ahead for an evening MT send)."""
    return dt.astimezone(_MT).strftime("%B %d, %Y")


def _parse(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _load_events() -> list[dict]:
    try:
        return json.loads(EVENTS_FILE.read_text())
    except Exception:
        return []


def _log_event(action: str, product: str, email: str, promo: bool = False) -> None:
    """Append-only history of add/renew/remove actions, the only source
    of real trend/churn data -- current-state files alone (subscribers.json)
    can't answer "how many joined this week" or "who lapsed", since a
    removal or expiry just deletes/filters an entry with no trace. Analytics
    that need history only see it from the point this logging started
    (event_history_since in analytics_summary()), not retroactively."""
    events = _load_events()
    ev = {"ts": _now().isoformat(), "action": action, "product": product, "email": email}
    if promo:
        ev["promo"] = True           # a free / promo month: never counted as revenue (see _reconstruct_periods)
    events.append(ev)
    EVENTS_FILE.write_text(json.dumps(events, indent=2) + "\n")


def load_subscribers() -> dict[str, list[dict]]:
    """Raw file contents -- every product's full entry list, expired or
    not. Callers that care about active-only access should use
    recipients_for()/active_subscribers() instead."""
    try:
        return json.loads(SUBSCRIBERS_FILE.read_text())
    except Exception as exc:
        if os.environ.get("GITHUB_ACTIONS") and not DATA_ERRORS:
            # An unreadable list must not look like "no subscribers": nobody would be emailed and nothing would say so.
            msg = (f"subscriber list unavailable ({SUBSCRIBERS_FILE}: {exc.__class__.__name__}) -- subscribers will NOT be emailed. "
                   f"Check the PRIVATE_REPO_TOKEN secret / the private-data step.")
            DATA_ERRORS.append(msg)
            print(f"::error::{msg}")
        return {}


def save_subscribers(data: dict[str, list[dict]]) -> None:
    SUBSCRIBERS_FILE.write_text(json.dumps(data, indent=2) + "\n")


# The git repo holding the data file, and the paths to commit inside it: the private repo's root, or data/ inside this repo (legacy).
REPO_ROOT = DATA_DIR if DATA_SOURCE != "legacy" else DATA_DIR.parent
_SYNC_RELS = ["subscribers.json", "subscriber_events.json"] if DATA_SOURCE != "legacy" else ["data/subscribers.json", "data/subscriber_events.json"]


GIT_LOCK = threading.RLock()        # one git operation (or list change) at a time: the admin server answers requests on several threads


def _git(*args: str) -> subprocess.CompletedProcess:
    """git in the data repo.  GIT_TERMINAL_PROMPT=0 so a credential/auth problem fails fast instead of waiting for input nobody will provide; a hung network
    call comes back as a failed command (never an exception that would leave the admin page with no answer)."""
    try:
        return subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, timeout=30, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"git {args[0]} timed out after 30 seconds")
    except OSError as exc:
        return subprocess.CompletedProcess(args, 127, "", f"git could not run: {exc}")


def refresh_subscribers_from_git() -> tuple[bool, str]:
    """Downloads the latest list BEFORE it is changed.  GitHub's workflows write to the same entries (reminder_sent, ended_sent), so a renewal made on a stale
    copy collided with them and never reached GitHub (2026-11-25).  Every tool that changes the list calls this first and changes nothing when it returns False.
    Only the private local clone is refreshed; anything else (the legacy file inside this repo, tests with their own files) is left alone."""
    if DATA_SOURCE == "legacy" or SUBSCRIBERS_FILE.parent != REPO_ROOT or not (REPO_ROOT / ".git").exists():
        return True, "no private clone to refresh"
    with GIT_LOCK:
        fetch = _git("fetch", "origin", "main")
        if fetch.returncode != 0:
            return False, f"could not download the latest list from GitHub: {fetch.stderr.strip()[:200]}"
        behind = _git("rev-list", "--count", "HEAD..origin/main")
        if behind.returncode != 0:
            return False, f"could not compare with GitHub: {behind.stderr.strip()[:200]}"
        if behind.stdout.strip() == "0":
            return True, "already current"
        if _git("status", "--porcelain", "--", *_SYNC_RELS).stdout.strip():
            return sync_subscribers_to_git("Sync pending subscriber changes")       # half-finished batch: commit it, then pull, then push
        pull = _git("pull", "--rebase", "--autostash", "origin", "main")
        if pull.returncode != 0:
            _git("rebase", "--abort")
            return False, f"an earlier local change clashes with GitHub and needs resolving by hand in {REPO_ROOT}: {pull.stderr.strip()[:200]}"
        return True, "downloaded the latest list"


def sync_subscribers_to_git(message: str) -> tuple[bool, str]:
    """Commits + pushes subscribers.json (and subscriber_events.json -- in the private repo, or data/ in this one while legacy;
    the add/remove/renew history add_subscriber()/remove_subscriber() also
    write locally) so an add/remove made locally (CLI or the web admin
    tool) actually reaches the GitHub Actions runs without a separate
    manual step -- this used to be a "don't forget to commit and push"
    step every caller had to remember by hand. The events file was left
    out of the first version of this function, which meant it silently
    accumulated uncommitted local history forever even after
    subscribers.json itself started auto-syncing -- caught during a
    session audit. Mirrors the same pull --rebase-then-push pattern
    send-expiry-reminders.yml already uses safely against subscribers.json
    (it flips reminder_sent daily), since that file is the only other
    writer either of these can collide with."""
    with GIT_LOCK:
        rels = _SYNC_RELS
        _git("add", *rels)
        diff = _git("diff", "--cached", "--quiet", "--", *rels)
        if diff.returncode == 0:
            return True, "no changes to sync"

        commit = _git("commit", "-m", message)
        if commit.returncode != 0:
            return False, f"commit failed: {commit.stderr.strip() or commit.stdout.strip()}"

        # --autostash: this repo almost always has *something* else dirty
        # (in-progress edits, or automation's own docs/version.json churn) --
        # without it, pull --rebase refuses to run at all over unrelated
        # uncommitted files, even though our commit only touched
        # subscribers.json. --autostash sets those aside and restores them
        # after, whether the rebase succeeds or gets aborted below.
        pull = _git("pull", "--rebase", "--autostash", "origin", "main")
        if pull.returncode != 0:
            _git("rebase", "--abort")
            return False, (
                "committed locally but couldn't sync with GitHub (pull --rebase failed) "
                f"-- resolve manually: {pull.stderr.strip()[:200]}"
            )

        push = _git("push", "origin", "main")
        if push.returncode != 0:
            return False, (
                f"committed locally but push failed -- run `git -C {REPO_ROOT} push` "
                f"manually: {push.stderr.strip()[:200]}"
            )
        return True, "synced to GitHub"


def _is_active(entry: dict, now: datetime) -> bool:
    added = _parse(entry.get("added", ""))
    return added is not None and now - added < timedelta(days=EXPIRY_DAYS)


def _entry_email(product: str, entry) -> str | None:
    """The usable address of one subscriber-list row, or None. A malformed row (not an object, no email, no '@') must never crash the loader --
    that would stop EVERY subscriber of the product from being emailed because of one bad line -- so it is skipped and reported loudly (a
    DATA_ERRORS entry, which ends the run red) instead. Reported once per row per process."""
    email = entry.get("email") if isinstance(entry, dict) else None
    if isinstance(email, str) and "@" in email and " " not in email.strip():
        return email.strip()
    key = f"{product}:{entry!r}"[:160]
    if key not in _BAD_ROWS_SEEN:
        _BAD_ROWS_SEEN.add(key)
        msg = f"malformed subscriber row skipped on {product!r}: {str(entry)[:80]} -- fix it in the private subscribers.json (everyone else is still emailed)"
        if os.environ.get("GITHUB_ACTIONS"):
            DATA_ERRORS.append(msg)
            print(f"::error::{msg}")
        else:
            print(f"WARNING: {msg}", file=sys.stderr)
    return None


_BAD_ROWS_SEEN: set[str] = set()


def active_subscribers(product: str) -> list[dict]:
    """Non-expired entries for this product, each with a computed
    days_left so callers (the CLI, mainly) don't have to redo the date
    math themselves."""
    now = _now()
    out = []
    for entry in load_subscribers().get(product, []):
        email = _entry_email(product, entry)
        if email is None:
            continue
        added = _parse(entry.get("added", ""))
        if added is None or now - added >= timedelta(days=EXPIRY_DAYS):
            continue
        days_left = EXPIRY_DAYS - (now - added).days
        out.append({
            "email": email, "added": entry["added"], "days_left": days_left,
            "reminder_sent": bool(entry.get("reminder_sent")),
            "promo": bool(entry.get("promo")),
        })
    return out


def paid_counts_by_email() -> dict[str, int]:
    """Active PAID list memberships per email. A free / promo month is a real, emailed membership but earns nothing, so every revenue figure
    counts only these (a person with one paid list and one promo list is priced as one list)."""
    counts: dict[str, int] = {}
    for product in PRODUCTS:
        for entry in active_subscribers(product):
            if not entry["promo"]:
                counts[entry["email"]] = counts.get(entry["email"], 0) + 1
    return counts


def recipients_for(product: str) -> list[str]:
    """Owner + every subscriber whose 30-day window hasn't expired,
    deduped (case-insensitively: the owner's own address may be typed with
    capitals), order preserved (owner first)."""
    subs = [e["email"] for e in active_subscribers(product)]
    seen: set[str] = set()
    out: list[str] = []
    for email in [OWNER_EMAIL, *subs]:
        if email and email.strip().lower() not in seen:
            seen.add(email.strip().lower())
            out.append(email.strip())
    return out


def add_subscriber(product: str, email: str, promo: bool = False) -> str:
    """Adds email to product with a fresh 30-day window, or renews it
    (resets "added" to now) if already present -- either way returns a
    short human-readable status string for CLI/caller use.

    promo=True marks the window a FREE / PROMO month (owner 2026-10-29: an occasional free month for one person): the person is emailed exactly like
    a paying subscriber, but the entry is flagged "promo" so no revenue figure counts it. A later normal add / renew of the same entry (they paid)
    clears the flag, which is how a free month turns into a paid one."""
    if product not in PRODUCTS:
        raise ValueError(f"Unknown product {product!r} -- must be one of {PRODUCTS}")
    email = email.strip().lower()
    data = load_subscribers()
    entries = data.setdefault(product, [])
    now_iso = _now().isoformat()
    for entry in entries:
        if entry.get("email", "").strip().lower() == email:
            entry["added"] = now_iso
            # Fresh 30-day window means a fresh reminder cycle -- otherwise
            # a renewal made mid-way through the old reminder period would
            # leave reminder_sent=True carried over and they'd never get
            # warned before the NEW window's own expiry.
            entry["reminder_sent"] = False
            entry.pop("ended_sent", None)            # a new window can end (and be told about) again
            if promo:
                entry["promo"] = True
            else:
                entry.pop("promo", None)
            save_subscribers(data)
            _log_event("renew", product, email, promo)
            return f"renewed {email} on {product} -- 30-day window reset from today" + (" (free / promo month)" if promo else "")
    row = {"email": email, "added": now_iso, "reminder_sent": False}
    if promo:
        row["promo"] = True
    entries.append(row)
    save_subscribers(data)
    _log_event("add", product, email, promo)
    return f"added {email} to {product} -- active for {EXPIRY_DAYS} days" + (" (free / promo month)" if promo else "")


def remove_subscriber(product: str, email: str) -> str:
    if product not in PRODUCTS:
        raise ValueError(f"Unknown product {product!r} -- must be one of {PRODUCTS}")
    email = email.strip().lower()
    data = load_subscribers()
    entries = data.get(product, [])
    before = len(entries)
    data[product] = [e for e in entries if e.get("email", "").strip().lower() != email]
    if len(data[product]) == before:
        return f"{email} was not on {product}'s list -- nothing removed"
    save_subscribers(data)
    _log_event("remove", product, email)
    return f"removed {email} from {product}"


REFERRAL_BONUS_DAYS = EXPIRY_DAYS      # a referral reward is one month (30 days) of one sport


def _has_entry(data: dict, email: str) -> bool:
    return any(isinstance(e, dict) and e.get("email", "").strip().lower() == email
               for p in PRODUCTS for e in (data.get(p) or []))


REFERRAL_CRITERIA = (
    "You must already be a Clairvoyance subscriber.",
    "The friend you refer must be a brand-new subscriber (never on any of our lists before) and must put your email address in the \"Referred by\" line of their sign-up email.",
    "You earn one free month for each new friend who joins, and you choose the sport.",
    f"If you already have that sport, the {REFERRAL_BONUS_DAYS} days are added after your current access ends; otherwise a free {REFERRAL_BONUS_DAYS}-day month of it starts the day you choose.",
)      # shown in the referrer's email; the landing page states the same rules in its own words (scripts/test_mailing_list.py checks the key phrases match)


def referral_problem(referrer: str, referred: str, reward_product: str | None = None) -> str | None:
    """Why this referral cannot be rewarded (a short sentence for the admin tab), or None when it can. `referrer` is the existing subscriber who gets the free month; `referred` is
    the new sign-up. Rules (owner 2026-10-31): the referrer must already be a subscriber; the person referred must be NEW (no entry on any list, ever -- an existing or lapsed
    subscriber is not a new sign-up); nobody refers themselves; and each referred person earns ONE reward, ever (whether it is still waiting for the referrer's sport or already given).
    `reward_product` is optional: left out, the reward waits until the referrer says which sport they want (see log_pending_referral)."""
    referrer, referred = (referrer or "").strip().lower(), (referred or "").strip().lower()
    if reward_product and reward_product not in PRODUCTS:
        return f"pick which sport the referrer gets free ({', '.join(PRODUCTS)})"
    if "@" not in referrer or " " in referrer:
        return "enter the referrer's email address"
    if referrer == referred:
        return "someone cannot refer themselves"
    data = load_subscribers()
    if not _has_entry(data, referrer):
        return f"{referrer} is not a subscriber, so there is nobody to reward"
    if _has_entry(data, referred):
        return f"{referred} is already on a list, so this is not a new sign-up"
    for e in _load_events():
        if e.get("action") in ("referral", "referral_pending") and str(e.get("referred", "")).strip().lower() == referred:
            return f"{referred} has already earned a referral reward"
    return None


def log_pending_referral(referrer: str, referred: str) -> None:
    """Records that `referrer` has earned a free month (for referring `referred`) but has not said which sport yet. It has no product, so it never touches access periods or revenue."""
    ev = _load_events()
    ev.append({"ts": _now().isoformat(), "action": "referral_pending", "product": "", "email": referrer.strip().lower(), "referred": referred.strip().lower()})
    EVENTS_FILE.write_text(json.dumps(ev, indent=2) + "\n")


def pending_referral_rewards() -> list[dict]:
    """Free months earned and not yet given: [{referrer, referred, ts}], newest first."""
    events = _load_events()
    done = {str(e.get("referred", "")).strip().lower() for e in events if e.get("action") == "referral"}
    out = [{"referrer": e.get("email", ""), "referred": e.get("referred", ""), "ts": e.get("ts", "")} for e in events
           if e.get("action") == "referral_pending" and str(e.get("referred", "")).strip().lower() not in done]
    return list(reversed(out))


def pending_referral_problem(referrer: str, referred: str, reward_product: str) -> str | None:
    """Why this waiting reward cannot be given now (None when it can): it must still be waiting, for this referrer, and the sport must be a real one."""
    referrer, referred = (referrer or "").strip().lower(), (referred or "").strip().lower()
    if reward_product not in PRODUCTS:
        return f"pick a sport ({', '.join(PRODUCTS)})"
    if not any(p["referrer"].strip().lower() == referrer and p["referred"].strip().lower() == referred for p in pending_referral_rewards()):
        return "that reward is not waiting (it may already have been given)"
    return None


def grant_referral_reward(referrer: str, referred: str, reward_product: str) -> str:
    """Gives `referrer` one free month of `reward_product` for referring `referred` (call referral_problem() first). If the referrer is ACTIVE on that sport the month is
    added after their current end date (their paid time is never shortened); otherwise it starts today as a free / promo month. Either way it is logged as a 'referral' event."""
    referrer, referred = referrer.strip().lower(), referred.strip().lower()
    data = load_subscribers()
    now = _now()
    for entry in data.get(reward_product) or []:
        if isinstance(entry, dict) and entry.get("email", "").strip().lower() == referrer:
            added = _parse(entry.get("added", ""))
            if added is not None and now - added < timedelta(days=EXPIRY_DAYS):
                entry["added"] = (added + timedelta(days=REFERRAL_BONUS_DAYS)).isoformat()      # the window now ends REFERRAL_BONUS_DAYS later
                entry["reminder_sent"] = False
                entry.pop("ended_sent", None)
                save_subscribers(data)
                ev = _load_events()
                ev.append({"ts": now.isoformat(), "action": "referral", "product": reward_product, "email": referrer, "referred": referred, "extended": True})
                EVENTS_FILE.write_text(json.dumps(ev, indent=2) + "\n")
                end = added + timedelta(days=EXPIRY_DAYS + REFERRAL_BONUS_DAYS)
                return f"referral reward: {referrer} gets {REFERRAL_BONUS_DAYS} extra days on {reward_product} (now through {fmt_mt_date(end)})"
    msg = add_subscriber(reward_product, referrer, promo=True)
    ev = _load_events()
    ev.append({"ts": now.isoformat(), "action": "referral", "product": reward_product, "email": referrer, "referred": referred, "extended": False})
    EVENTS_FILE.write_text(json.dumps(ev, indent=2) + "\n")
    return f"referral reward: {msg}"


def subscribers_needing_reminder(days_before: int = 3) -> list[dict]:
    """Active (product, email) pairs at or under `days_before` days left
    that haven't been sent an expiry reminder for their CURRENT window
    yet. reminder_sent resets on every add/renew (see add_subscriber()),
    so this only ever fires once per 30-day window -- checking <= rather
    than == means a subscriber still gets warned even if the reminder
    workflow misses a day and only catches them at, say, 2 days left
    instead of exactly 3."""
    out = []
    for product in PRODUCTS:
        for entry in active_subscribers(product):
            if entry["days_left"] <= days_before and not entry["reminder_sent"]:
                added = _parse(entry["added"])
                out.append({"product": product, "email": entry["email"], "days_left": entry["days_left"],
                            "expires": (added + timedelta(days=EXPIRY_DAYS)).isoformat()})
    return out


def mark_reminder_sent(product: str, email: str) -> None:
    email = email.strip().lower()
    data = load_subscribers()
    for entry in data.get(product, []):
        if entry.get("email", "").strip().lower() == email:
            entry["reminder_sent"] = True
    save_subscribers(data)


# ACCESS-ENDED NOTICE (owner 2026-11-24): one email when a 30-day window has run out -- paid or free month -- telling the person it has ended and how to start again.
# Only windows that ended in the last ENDED_NOTICE_WINDOW_DAYS days are considered: nothing prunes a lapsed row, so without this limit the first run would email everyone
# who ever lapsed.  `ended_sent` is the once-per-window flag (reset by every add / renew / referral extension, exactly like `reminder_sent`).
ENDED_NOTICE_WINDOW_DAYS = 3


def subscribers_needing_ended_notice(window_days: int = ENDED_NOTICE_WINDOW_DAYS) -> list[dict]:
    """[{product, email, ended (ISO end of the window), promo}] for every (product, email) whose 30-day window ended within the last `window_days` days and who has not been
    told yet.  Checking "within N days" (not "exactly today") means a run that misses a day still catches them.  The owner's own address is never emailed."""
    now = _now()
    owner = (OWNER_EMAIL or "").strip().lower()
    out = []
    for product in PRODUCTS:
        for entry in load_subscribers().get(product, []):
            email = _entry_email(product, entry)
            if email is None or email.strip().lower() == owner:
                continue
            added = _parse(entry.get("added", ""))
            if added is None or entry.get("ended_sent"):
                continue
            ends = added + timedelta(days=EXPIRY_DAYS)
            if now < ends or now - ends >= timedelta(days=window_days):
                continue
            out.append({"product": product, "email": email, "ended": ends.isoformat(), "promo": bool(entry.get("promo"))})
    return out


def mark_ended_sent(product: str, email: str) -> None:
    email = email.strip().lower()
    data = load_subscribers()
    for entry in data.get(product, []):
        if isinstance(entry, dict) and entry.get("email", "").strip().lower() == email:
            entry["ended_sent"] = True
    save_subscribers(data)


def list_subscribers(product: str | None = None) -> dict[str, list[dict]]:
    """Active subscribers (with days_left) for one product, or every
    product if none given."""
    products = [product] if product else list(PRODUCTS)
    return {p: active_subscribers(p) for p in products}


def _reconstruct_periods() -> tuple[dict[tuple[str, str], list[dict]], list[float]]:
    """Replays the event log per (email, product) pair into real access
    periods -- the only way to answer any historical question (revenue
    over time, retention, lifetime, renewal timing), since subscribers.json
    only ever holds current state with no trace of what came before it.

    A "renew" event only means add_subscriber() found this email already
    sitting in the file -- it does NOT mean they were still within their
    active window (nothing prunes a lapsed-but-never-manually-removed
    entry). So periods are reconstructed from real elapsed time between
    event timestamps, not trusted from the raw action label alone: a
    "renew" that lands after the running period's computed end is treated
    as a fresh period (a win-back), not an extension of the old one.

    Returns (periods_by_key, renewal_gap_days) where periods_by_key maps
    (email, product) -> ordered list of {start, end, cycles, removed, free_from, free_until}
    dicts (free_from..free_until is the stretch given as a free / promo month, else None), and renewal_gap_days is one signed value per real "renew"
    event: negative = renewed that many days before it would have expired
    (a true on-time renewal), positive = renewed that many days after it
    had already lapsed (a win-back, not a renewal)."""
    events = _load_events()
    by_key: dict[tuple[str, str], list[dict]] = {}
    for e in events:
        if e.get("action") == "referral_pending":
            continue                                   # a waiting reward has no product and no access period yet
        by_key.setdefault((e["email"], e["product"]), []).append(e)

    periods_by_key: dict[tuple[str, str], list[dict]] = {}
    renewal_gaps: list[float] = []
    for key, evs in by_key.items():
        periods: list[dict] = []
        current: dict | None = None
        for e in evs:
            ts = _parse(e.get("ts", ""))
            if ts is None:
                continue
            action = e.get("action")
            if action in ("add", "renew"):
                if current is not None:
                    gap_days = (ts - current["end"]).total_seconds() / 86400
                    if action == "renew":
                        renewal_gaps.append(gap_days)
                    if ts <= current["end"]:
                        current["end"] = ts + timedelta(days=EXPIRY_DAYS)
                        current["cycles"] += 1
                        if e.get("promo"):
                            current["free_from"] = current["free_from"] or ts
                            current["free_until"] = current["end"]
                        continue
                    periods.append(current)
                current = {"start": ts, "end": ts + timedelta(days=EXPIRY_DAYS), "cycles": 1, "removed": False,
                           "free_from": ts if e.get("promo") else None, "free_until": ts + timedelta(days=EXPIRY_DAYS) if e.get("promo") else None}
            elif action == "referral" and e.get("extended"):
                if current is not None:                    # a free month added after the paid time: the period runs longer, and that tail is not revenue
                    current["free_from"] = current["free_from"] or current["end"]
                    current["end"] = current["end"] + timedelta(days=REFERRAL_BONUS_DAYS)
                    current["free_until"] = current["end"]
            elif action == "remove":
                if current is not None:
                    if ts < current["end"]:
                        current["end"] = ts
                    current["removed"] = True
                    periods.append(current)
                    current = None
        if current is not None:
            periods.append(current)
        periods_by_key[key] = periods
    return periods_by_key, renewal_gaps


def grandfathered_emails() -> frozenset[str]:
    """The emails on the explicit keep-the-original-price list (LEGACY_PRICING_FILE): the people who were paying when the 2026-12-01 repricing happened.  They keep PRICING_BY_COUNT_BEFORE_20261201 on
    every later renewal and add-on.  A missing or unreadable file means nobody is on it (everyone then pays the new ladder), never a crash."""
    try:
        data = json.loads(LEGACY_PRICING_FILE.read_text())
        return frozenset(str(e).strip().lower() for e in data.get("emails", []) if str(e).strip())
    except Exception:
        return frozenset()


def pricing_at(ts: datetime, email: str | None = None, gf: frozenset | None = None) -> dict[int, int]:
    """The price ladder (products -> dollars per 30 days) in force at `ts` for `email` (None = a new customer).  `gf` = grandfathered_emails() when the caller has it already."""
    if ts < PRICING_CHANGED_AT_20261103:
        return PRICING_BY_COUNT_BEFORE_20261103
    if ts < PRICING_CHANGED_AT:
        return PRICING_BY_COUNT_BEFORE_20261201
    if email and str(email).strip().lower() in (grandfathered_emails() if gf is None else gf):
        return PRICING_BY_COUNT_BEFORE_20261201
    return PRICING_BY_COUNT


def ladder_for(email: str | None) -> dict[int, int]:
    """The ladder this person pays today: the new one, or their original one if they had paid before PRICING_CHANGED_AT."""
    return pricing_at(_now(), email)


def _ladder_price(ladder: dict[int, int], n: int) -> int:
    return 0 if n <= 0 else ladder.get(min(n, max(ladder)), 0)


def _active_value_at(periods_by_key: dict, cp: datetime) -> tuple[int, int]:
    """(active paying emails, standard 30-day price of everything paid-active at `cp`).  A free / promo month is not revenue."""
    counts_by_email: dict[str, int] = {}
    for (email, _product), periods in periods_by_key.items():
        if any(p["start"] <= cp < p["end"] and not (p["free_from"] and p["free_from"] <= cp < p["free_until"]) for p in periods):
            counts_by_email[email] = counts_by_email.get(email, 0) + 1
    gf = grandfathered_emails()
    return len(counts_by_email), sum(_ladder_price(pricing_at(cp, em, gf), n) for em, n in counts_by_email.items())


def revenue_timeline(weeks: int = 8) -> list[dict]:
    """ACTIVE VALUE at each weekly checkpoint going back up to `weeks` weeks, reconstructed from the event log: the standard 30-day price of everything that
    was paid-active at that moment.  This is a run-rate snapshot, NOT money received that week (see weekly_collected for that).  Only covers time since
    event logging started; empty until then."""
    periods_by_key, _ = _reconstruct_periods()
    if not periods_by_key:
        return []
    now = _now()
    earliest = min((p["start"] for periods in periods_by_key.values() for p in periods), default=now)

    checkpoints = []
    t = now
    for _ in range(weeks):
        if t < earliest:
            break
        checkpoints.append(t)
        t -= timedelta(days=7)
    checkpoints.reverse()

    out = []
    for cp in checkpoints:
        emails, revenue = _active_value_at(periods_by_key, cp)
        out.append({"week_of": cp.date().isoformat(), "active_emails": emails, "estimated_revenue": revenue})
    return out


# ── ESTIMATED MONEY IN (2026-11-03) ───────────────────────────────────────────────────────────────────────────────────────────────────
# Payment amounts are not recorded anywhere (Venmo is the rail), so "collected" is INFERRED from the event log: every paid add / renew is a payment, and what it
# was worth is the marginal price on the ladder: PRICE[paid lists after] - PRICE[paid lists already running].  A first sport = its ladder price; adding a second sport to
# a running plan = the difference ($50 - $30 = $20 on the new ladder, $35 - $20 = $15 on the original one); renewing both sports at once = the plan price.  Events for one email within PAYMENT_GROUP_MINUTES are ONE payment (the CLI / admin add
# several products back to back).  A free / promo month is never a payment.
PAYMENT_GROUP_MINUTES = 60
KIND_LABEL = {"new": "New customer", "addon": "Add-on sport", "renewal": "Renewal", "winback": "Win-back", "converted": "Free month to paid", "mixed": "Renewal + new sport"}

def _mt_week_start(ts: datetime):
    d = ts.astimezone(_MT).date()
    return d - timedelta(days=d.weekday())             # the Monday of that Mountain-time week


def payments_ledger() -> list[dict]:
    """Every inferred payment, oldest first: {ts, email, products, amount, kind, kind_label, others, week} (see the block comment above)."""
    evs = []
    for e in _load_events():
        ts = _parse(e.get("ts", ""))
        if ts is not None and e.get("action") in ("add", "renew", "remove", "referral"):
            evs.append((ts, e))
    evs.sort(key=lambda x: x[0])
    state: dict[tuple[str, str], dict] = {}
    ever_paid: set[str] = set()
    open_group: dict[str, dict] = {}
    groups: list[dict] = []
    span = timedelta(days=EXPIRY_DAYS)
    for ts, e in evs:
        email = (e.get("email") or "").strip().lower()
        product = e.get("product")
        if not email or product not in PRODUCTS:
            continue
        key = (email, product)
        cur = state.get(key)
        action = e["action"]
        if action in ("add", "renew"):
            if e.get("promo"):                                     # a free month: access, never a payment
                if cur is not None and ts <= cur["end"]:
                    cur["end"] = ts + span
                else:
                    state[key] = {"end": ts + span, "paid_end": None}
                continue
            if cur is None:
                kind = "new"
            elif ts > cur["end"]:
                kind = "winback"
            elif cur["paid_end"] and cur["paid_end"] > ts:
                kind = "renewal"
            else:
                kind = "converted"
            g = open_group.get(email)
            if g is None or ts - g["t0"] > timedelta(minutes=PAYMENT_GROUP_MINUTES):
                others = {p for (em, p), v in state.items() if em == email and p != product and v["paid_end"] and v["paid_end"] > ts}
                g = {"t0": ts, "email": email, "products": [], "kinds": [], "others": others, "first_paid": email not in ever_paid}
                open_group[email] = g
                groups.append(g)
            g["others"].discard(product)
            if product not in g["products"]:
                g["products"].append(product)
                g["kinds"].append(kind)
            state[key] = {"end": ts + span, "paid_end": ts + span}
            ever_paid.add(email)
        elif action == "referral" and e.get("extended"):
            if cur is not None and ts <= cur["end"]:
                cur["end"] += timedelta(days=REFERRAL_BONUS_DAYS)
        elif action == "remove" and cur is not None:
            cur["end"] = min(cur["end"], ts)
            if cur["paid_end"]:
                cur["paid_end"] = min(cur["paid_end"], ts)
    out = []
    gf = grandfathered_emails()
    for g in groups:
        ladder = pricing_at(g["t0"], g["email"], gf)
        n, k = len(g["products"]), len(g["others"])
        kinds = set(g["kinds"])
        if len(kinds) > 1:
            kind = "mixed"
        else:
            kind = kinds.pop()
            if kind == "new":
                kind = "new" if g["first_paid"] else ("addon" if g["others"] else "winback")      # a returning customer with nothing running is a win-back, not an add-on
        out.append({"ts": g["t0"].isoformat(), "email": g["email"], "products": g["products"], "others": sorted(g["others"]),
                    "amount": _ladder_price(ladder, n + k) - _ladder_price(ladder, k), "kind": kind, "kind_label": KIND_LABEL[kind],
                    "week": _mt_week_start(g["t0"]).isoformat()})
    return out


def weekly_collected(payments: list[dict], weeks: int = 12) -> list[dict]:
    """Estimated money in per Mountain-time week (Monday to Sunday), oldest first, zero weeks included, up to `weeks` weeks ending with the current one.
    Each week also carries the ACTIVE VALUE at the end of it (or now, for the current week) so the two can be drawn on one axis."""
    now = _now()
    this_week = _mt_week_start(now)
    first = min((_mt_week_start(_parse(p["ts"])) for p in payments), default=this_week)
    start = max(first, this_week - timedelta(days=7 * (weeks - 1)))
    periods_by_key, _ = _reconstruct_periods()
    out = []
    wk = start
    while wk <= this_week:
        mine = [p for p in payments if p["week"] == wk.isoformat()]
        by_kind: dict[str, int] = {}
        by_product: dict[str, float] = {}
        for p in mine:
            by_kind[p["kind"]] = by_kind.get(p["kind"], 0) + p["amount"]
            for prod in p["products"]:
                by_product[prod] = by_product.get(prod, 0) + p["amount"] / len(p["products"])
        end_excl = datetime.combine(wk + timedelta(days=7), datetime.min.time(), tzinfo=_MT)
        cp = min(now, end_excl - timedelta(seconds=1))
        emails, value = _active_value_at(periods_by_key, cp) if periods_by_key else (0, 0)
        out.append({"week_start": wk.isoformat(), "week_end": (wk + timedelta(days=6)).isoformat(), "collected": sum(p["amount"] for p in mine), "payments": len(mine),
                    "by_kind": by_kind, "by_product": {k: round(v, 2) for k, v in by_product.items()}, "active_value": value, "active_emails": emails,
                    "current": wk == this_week})
        wk += timedelta(days=7)
    return out


def per_product_revenue() -> dict[str, float]:
    """Current active revenue attributed to each product. When an email
    is on multiple products at once, their single bundle price is split
    evenly across those products -- there's no real separate per-product
    price once bundled, so this is an allocation for comparing products
    against each other, not a second ledger."""
    active_counts_by_email = paid_counts_by_email()
    active_by_product: dict[str, list[str]] = {p: [] for p in PRODUCTS}
    for product in PRODUCTS:
        for entry in active_subscribers(product):
            if not entry["promo"]:
                active_by_product[product].append(entry["email"])

    out = {p: 0.0 for p in PRODUCTS}
    for product, emails in active_by_product.items():
        for email in emails:
            n = active_counts_by_email[email]
            out[product] += _ladder_price(ladder_for(email), n) / n
    return {p: round(v, 2) for p, v in out.items()}


def multi_product_adoption() -> dict:
    """% of currently active subscribers on 2+ products at once -- the
    real test of whether the bundle discount curve is pulling people to
    buy more than a single product."""
    active_counts_by_email: dict[str, int] = {}
    for product in PRODUCTS:
        for entry in active_subscribers(product):
            active_counts_by_email[entry["email"]] = active_counts_by_email.get(entry["email"], 0) + 1
    total = len(active_counts_by_email)
    multi = sum(1 for n in active_counts_by_email.values() if n >= 2)
    return {
        "active_emails": total,
        "multi_product_emails": multi,
        "pct_multi": round(100 * multi / total) if total else None,
    }


def cohort_retention(weeks: int = 8) -> list[dict]:
    """For each weekly signup cohort that's old enough to have had a full
    30-day window to renew or lapse, what % were still active (renewed
    within that window, or already on a later period) past it. A cohort
    younger than EXPIRY_DAYS + 7 days simply isn't gradeable yet and is
    left out rather than shown with a misleading 0%/100%."""
    periods_by_key, _ = _reconstruct_periods()
    now = _now()
    cohorts: dict[str, dict] = {}
    for (_email, _product), periods in periods_by_key.items():
        if not periods:
            continue
        first = periods[0]
        cohort_start = (first["start"] - timedelta(days=first["start"].weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0)
        cohort_end = cohort_start + timedelta(days=7)
        if now < cohort_end + timedelta(days=EXPIRY_DAYS):
            continue
        key = cohort_start.date().isoformat()
        c = cohorts.setdefault(key, {"cohort_week": key, "signups": 0, "retained": 0})
        c["signups"] += 1
        if first["cycles"] > 1 or len(periods) > 1:
            c["retained"] += 1
    out = []
    for c in sorted(cohorts.values(), key=lambda x: x["cohort_week"])[-weeks:]:
        c["retention_pct"] = round(100 * c["retained"] / c["signups"]) if c["signups"] else None
        out.append(c)
    return out


def avg_customer_lifetime() -> dict:
    """Average number of consecutive 30-day cycles (and days) a
    subscription lasts, across every access period that has definitively
    ended -- either manually removed, or its window lapsed without a
    renewal. Excludes still-ongoing periods since their lifetime isn't
    over yet, which would bias the average down."""
    periods_by_key, _ = _reconstruct_periods()
    now = _now()
    closed = [p for periods in periods_by_key.values() for p in periods if p["removed"] or p["end"] < now]
    if not closed:
        return {"sample_size": 0, "avg_cycles": None, "avg_days": None}
    return {
        "sample_size": len(closed),
        "avg_cycles": round(sum(p["cycles"] for p in closed) / len(closed), 1),
        "avg_days": round(sum((p["end"] - p["start"]).total_seconds() / 86400 for p in closed) / len(closed), 1),
    }


def time_to_renewal() -> dict:
    """How early or late subscribers renew relative to their prior
    expiry. Negative avg = renews before expiring, on average (a real
    renewal habit); positive avg = typically comes back after already
    lapsing (a win-back pattern, worth a reminder nudge before expiry)."""
    _, gaps = _reconstruct_periods()
    if not gaps:
        return {"sample_size": 0, "avg_days_before_expiry": None, "on_time_count": 0, "late_count": 0}
    avg = sum(gaps) / len(gaps)
    return {
        "sample_size": len(gaps),
        "avg_days_before_expiry": round(-avg, 1),
        "on_time_count": sum(1 for g in gaps if g <= 0),
        "late_count": sum(1 for g in gaps if g > 0),
    }


def analytics_summary() -> dict:
    """Everything the admin page's Analytics card shows, computed fresh
    from current subscriber state + the event log. Two different kinds
    of number here, kept clearly separate:
      - state-derived (active counts, per-product breakdown, estimated
        revenue, expiring-soon): always accurate, no history needed.
      - event-derived (signups/renewals/removes in a window, renewal
        rate): only reflects activity SINCE event logging started
        (events_since) -- there's no way to retroactively know about
        adds/removes that happened before this file existed.
    "estimated_mrr" is exactly that -- an estimate from applying
    each person's price ladder (the new one, or their original one) to current active product counts per email, not a
    real payment ledger (no actual Venmo amounts are tracked anywhere)."""
    now = _now()
    all_data = load_subscribers()

    per_product_counts: dict[str, int] = {}
    active_counts_by_email: dict[str, int] = {}
    promo_memberships = 0
    promo_emails: set[str] = set()
    for product in PRODUCTS:
        actives = active_subscribers(product)
        per_product_counts[product] = len(actives)
        for entry in actives:
            active_counts_by_email[entry["email"]] = active_counts_by_email.get(entry["email"], 0) + 1
            if entry["promo"]:
                promo_memberships += 1
                promo_emails.add(entry["email"])

    # free / promo months are emailed like any subscription but earn nothing: priced on PAID lists only
    estimated_mrr = sum(_ladder_price(ladder_for(em), n) for em, n in paid_counts_by_email().items())

    expiring_soon = []
    for product in PRODUCTS:
        for entry in active_subscribers(product):
            if entry["days_left"] <= 5:
                expiring_soon.append({"product": product, "email": entry["email"], "days_left": entry["days_left"]})
    expiring_soon.sort(key=lambda r: r["days_left"])

    events = _load_events()
    events_since = events[0]["ts"] if events else None

    def _events_in(days: int) -> list[dict]:
        cutoff = now - timedelta(days=days)
        out = []
        for e in events:
            ts = _parse(e.get("ts", ""))
            if ts is not None and ts >= cutoff:
                out.append(e)
        return out

    def _window_counts(days: int) -> dict[str, int]:
        counts = {"add": 0, "renew": 0, "remove": 0}
        for e in _events_in(days):
            if e.get("action") in counts:
                counts[e["action"]] += 1
        return counts

    win7, win30 = _window_counts(7), _window_counts(30)
    renew_denom_30 = win30["renew"] + win30["remove"]
    renewal_rate_30d = round(100 * win30["renew"] / renew_denom_30) if renew_denom_30 else None

    recent_signups = [e for e in reversed(events) if e.get("action") == "add"][:8]

    # estimated money in (see the ESTIMATED MONEY IN block): inferred from the event log, not a payment ledger
    pays = payments_ledger()
    weekly = weekly_collected(pays)

    def _collected(days: int) -> int:
        cutoff = now - timedelta(days=days)
        return sum(x["amount"] for x in pays if _parse(x["ts"]) >= cutoff)
    cur_week = next((w for w in weekly if w["current"]), None)
    prev_week = weekly[-2] if len(weekly) > 1 else None
    pays30 = [x for x in pays if _parse(x["ts"]) >= now - timedelta(days=30)]

    paid_n = paid_counts_by_email()
    gf_now = grandfathered_emails()
    expiring_30d = []
    for product in PRODUCTS:
        for entry in active_subscribers(product):
            if entry["days_left"] <= 30:
                n_paid = paid_n.get(entry["email"], 0)
                ladder_now = pricing_at(now, entry["email"], gf_now)
                at_risk = 0 if entry["promo"] else _ladder_price(ladder_now, n_paid) - _ladder_price(ladder_now, n_paid - 1)
                expiring_30d.append({"product": product, "email": entry["email"], "days_left": entry["days_left"], "promo": entry["promo"], "at_risk": at_risk})
    expiring_30d.sort(key=lambda r: (r["days_left"], r["email"], r["product"]))

    return {
        "active_emails": len(active_counts_by_email),
        "active_subscriptions": sum(per_product_counts.values()),
        "per_product_counts": per_product_counts,
        "estimated_mrr": estimated_mrr,
        "promo_memberships": promo_memberships,
        "promo_emails": len(promo_emails),
        "referral_rewards_30d": sum(1 for e in _events_in(30) if e.get("action") == "referral"),
        "referral_rewards_total": sum(1 for e in events if e.get("action") == "referral"),
        "expiring_soon": expiring_soon,
        "events_since": events_since,
        "window_7d": win7,
        "window_30d": win30,
        "renewal_rate_30d": renewal_rate_30d,
        "recent_signups": recent_signups,
        "revenue_timeline": revenue_timeline(),
        "collected_this_week": cur_week["collected"] if cur_week else 0,
        "collected_last_week": prev_week["collected"] if prev_week else None,
        "collected_7d": _collected(7),
        "collected_30d": _collected(30),
        "collected_total": sum(x["amount"] for x in pays),
        "payments_30d": len(pays30),
        "payers_30d": len({x["email"] for x in pays30}),
        "weekly_collected": weekly,
        "payments": list(reversed(pays))[:300],
        "expiring_30d": expiring_30d,
        "per_product_revenue": per_product_revenue(),
        "multi_product_adoption": multi_product_adoption(),
        "cohort_retention": cohort_retention(),
        "avg_customer_lifetime": avg_customer_lifetime(),
        "time_to_renewal": time_to_renewal(),
    }


def products_for_email(email: str) -> list[dict]:
    """Reverse lookup: every product this email currently has active
    access to, each with days_left -- so you can add someone, then
    immediately check what they're actually going to receive. Includes
    expired entries too (flagged, not just silently omitted) so a lapsed
    subscriber's history doesn't just disappear from view."""
    email = email.strip().lower()
    now = _now()
    out = []
    for product, entries in load_subscribers().items():
        if product not in PRODUCTS:
            continue          # retired product keys (e.g. a leftover "mlb" list) never show up or get receipted
        for entry in entries:
            if entry.get("email", "").strip().lower() != email:
                continue
            added = _parse(entry.get("added", ""))
            if added is None:
                continue
            days_left = EXPIRY_DAYS - (now - added).days
            out.append({
                "product": product,
                "added": entry["added"],
                "days_left": days_left,
                "active": days_left > 0,
                "promo": bool(entry.get("promo")),
            })
    return out


def recently_renewed(email: str, minutes: int = 30) -> bool:
    """True when the event log shows a 'renew' for this address in the last `minutes` -- i.e. the receipt being sent now confirms a RENEWAL, not a first sign-up."""
    email = email.strip().lower()
    cutoff = _now() - timedelta(minutes=minutes)
    for e in reversed(_load_events()):
        ts = _parse(e.get("ts", ""))
        if ts is None or ts < cutoff:
            break
        if e.get("action") == "renew" and str(e.get("email", "")).strip().lower() == email:
            return True
    return False


def build_receipt_email(rows: list[dict], renewal: bool = False, email: str | None = None) -> tuple[str, str]:
    """(subject, html) of the access receipt for these ACTIVE product rows ({product, added, ...} as products_for_email() returns them).  Split out of send_receipt_email so a sample receipt can be
    rendered and sent to the owner without a real subscriber (scripts/send_demo_emails.py --only receipt)."""
    n = len(rows)
    n_paid = sum(1 for r in rows if not r.get("promo"))
    price = _ladder_price(ladder_for(email), n_paid)
    now = _now()
    expiry_rows = "".join(
        f'<div style="padding:14px 0;'
        f'{"border-bottom:1px solid #ececec;" if i < len(rows) - 1 else ""}'
        f'">'
        f'<div style="font-size:14px;color:#1a1a2e;font-weight:700;letter-spacing:.3px">{r["product"].upper()}</div>'
        f'<div style="color:#1a1a2e;font-size:12px;margin-top:3px;text-transform:uppercase;letter-spacing:.5px">'
        f'active through '
        f'{fmt_mt_date(_parse(r["added"]) + timedelta(days=EXPIRY_DAYS))}</div>'
        f'</div>'
        for i, r in enumerate(rows)
    )
    # A free / promo month shows FREE (no standard price) -- only the paid lists, if any, carry the reference price.
    n_promo = n - n_paid
    if n_paid == 0:
        price_big, price_note = "FREE", f"complimentary access for {n} product{'s' if n != 1 else ''} / {EXPIRY_DAYS} days"
    elif n_promo:
        price_big = f"${price}"
        price_note = f"standard price for {n_paid} paid product{'s' if n_paid != 1 else ''} / {EXPIRY_DAYS} days, plus {n_promo} complimentary"
    else:
        price_big, price_note = f"${price}", f"standard price for {n} product{'s' if n != 1 else ''} / {EXPIRY_DAYS} days"
    subject = f"Clairvoyance — {'Renewal' if renewal else 'Access'} confirmation: {n} product{'s' if n != 1 else ''} active"
    # Custom open (not the shared EMAIL_WRAP_OPEN) so the receipt can carry
    # its own bordered card instead of going flat-white right under a neon
    # header. Kept deliberately restrained (no background texture, no glow
    # shadows, no accent bar) -- a receipt reads as more professional with
    # a plain neutral border than any colored line under it.
    receipt_wrap_open = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;'
        'max-width:640px;margin:0 auto;background:#ffffff;color:#1a1a2e;'
        'border:1px solid #ececec;padding:28px 24px">'
    )
    # Black disclaimer here, not the shared magenta EMAIL_WRAP_CLOSE_DISCLOSED
    # (picks emails keep magenta, per the standing "disclaimer stays neon
    # magenta in all emails" instruction -- explicitly overridden for the
    # receipt only). Same copy, just recolored + closes the wrap div. Same
    # font-weight (400, i.e. unset/normal) as the "Confirmed" line above it.
    receipt_close = (
        '<div style="margin-top:28px;padding-top:14px;border-top:1px solid #e5e5e5;'
        'font-size:11px;line-height:1.5;color:#1a1a2e;font-weight:400">'
        'Clairvoyance Engine outputs are probabilistic projections for informational and '
        'analytical purposes only. Model outputs do not constitute financial or betting advice. '
        'Past model performance does not guarantee future results.'
        '</div></div>'
    )
    # Every "black" text element uses the same #1a1a2e shade (the brand's
    # near-black, already used for the headline/price) instead of a mix of
    # plain #000 and #1a1a2e.
    BLACK = '#1a1a2e'
    # Item rows and this price block are plain stacked (block-flow) markup,
    # not a side-by-side flex row -- deliberately NOT conditioned behind a
    # max-width media query, since a prior attempt at that (media query +
    # classes) rendered fine in a browser preview but still cramped in the
    # real send: several mobile mail clients (Gmail's app chief among them)
    # silently strip <style> blocks that aren't inside a proper <head>,
    # which this HTML-fragment email doesn't have. A layout that's simply
    # never side-by-side needs no client CSS support at all to render
    # correctly, on any screen width.
    body = (
        # Banner sits outside the padded wrap so it bleeds edge-to-edge
        # across the full 640px card width instead of sitting inset.
        f'<div style="max-width:640px;margin:0 auto"><img src="{EMAIL_BANNER_URL}" '
        f'alt="Clairvoyance Engine" width="640" '
        f'style="display:block;width:100%;max-width:640px;height:auto;border:0;'
        f'font-family:-apple-system,sans-serif;color:#999" /></div>' +
        receipt_wrap_open +
        f'<div style="font-size:11px;letter-spacing:2.5px;color:{BLACK};text-transform:uppercase;'
        f'font-weight:700;margin-bottom:14px">{"Renewal" if renewal else "Access"} Confirmation</div>'
        f'<div style="font-size:19px;font-weight:700;color:{BLACK};margin-bottom:6px;line-height:1.3">'
        f'{"Thanks for renewing Clairvoyance Engine." if renewal else "Thanks for subscribing to Clairvoyance Engine."}</div>'
        f'<div style="font-size:13px;color:{BLACK};margin-bottom:26px">Confirmed {fmt_mt_date(now)}</div>'
        f'<div style="background:#fafafa;border:1px solid #e8e8e8;border-radius:6px;'
        f'padding:4px 20px;margin-bottom:20px">{expiry_rows}</div>'
        f'<div style="background:#fafafa;border:1px solid #e8e8e8;border-radius:6px;'
        f'padding:18px 22px;margin-bottom:24px">'
        f'<div style="font-size:24px;font-weight:800;color:#f20cff">{price_big}<span '
        f'style="font-size:13px;font-weight:500;color:{BLACK};margin-left:6px">{price_note}</span></div></div>'
        f'<div style="font-size:13px;color:{BLACK};line-height:1.7">'
        'This confirms the access currently live on your account -- not a record of a specific '
        'Venmo payment (payments aren\'t processed or tracked here). Each product above is renewed '
        f'for {EXPIRY_DAYS} days from the day your next payment is recorded; reply to this email with any '
        'questions.' + (f' Complimentary access ends on the date shown above; reply to this email if you would like to keep it.' if n_promo else '') + '</div>' +
        receipt_close
    )
    return subject, body


def send_receipt_email(email: str) -> tuple[bool, str]:
    """Confirmation-of-access receipt, sent after add_subscriber() adds or
    renews a product for this email. Reflects the email's CURRENT full
    active bundle (via products_for_email()), not just the product(s)
    touched by whatever call triggered it -- Venmo is the actual payment
    rail and this system has zero visibility into what was charged, so
    this is deliberately a receipt of ACCESS (what's live right now, the
    standard reference price for that bundle size (this person's own ladder, see ladder_for), and
    each product's expiry date), not a claimed record of a specific
    payment amount.

    Safe to call after every single add/renew, including mid-batch: each
    send is independently accurate for the state at that moment, so a
    multi-product signup done one call at a time (e.g. the web admin
    tool, which only adds one product per request) still produces a
    correct, if incremental, trail of receipts -- callers doing a known
    single-email multi-product batch in one go (manage_subscribers.py's
    CLI `add`) should instead call this once after the whole batch
    completes, so the subscriber gets one receipt showing the final
    bundle instead of N ballooning ones.

    Returns (False, ...) without sending if the email has no active
    products at all (e.g. add_subscriber() was never actually called,
    or every entry already lapsed) -- there's nothing true to receipt."""
    rows = sorted((r for r in products_for_email(email) if r["active"]), key=lambda r: r["product"])
    if not rows:
        return False, f"{email} has no active products -- nothing to receipt"

    subject, body = build_receipt_email(rows, renewal=recently_renewed(email), email=email)     # a renewal just recorded (add_subscriber logged a 'renew') reads as one
    return _send_gmail(subject, email, body)


def build_referral_notice_email() -> tuple[str, str]:
    """(subject, html) of the note to a REFERRER whose friend just joined: they have earned a free month and should reply with the sport they want.  Same plain receipt look as build_receipt_email.
    It never names the friend (their address stays private) and carries the full criteria, so the referrer sees exactly how the offer works."""
    BLACK = '#1a1a2e'
    sports = "NFL · College Football · NBA · Hockey (NHL + European) · European Soccer"
    criteria = "".join(f'<li style="margin-bottom:6px">{c}</li>' for c in REFERRAL_CRITERIA)
    body = (
        f'<div style="max-width:640px;margin:0 auto"><img src="{EMAIL_BANNER_URL}" alt="Clairvoyance Engine" width="640" '
        f'style="display:block;width:100%;max-width:640px;height:auto;border:0;font-family:-apple-system,sans-serif;color:#999" /></div>'
        '<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;max-width:640px;margin:0 auto;background:#ffffff;color:#1a1a2e;border:1px solid #ececec;padding:28px 24px">'
        f'<div style="font-size:11px;letter-spacing:2.5px;color:{BLACK};text-transform:uppercase;font-weight:700;margin-bottom:14px">Referral reward</div>'
        f'<div style="font-size:19px;font-weight:700;color:{BLACK};margin-bottom:10px;line-height:1.3">A friend you referred just joined &mdash; you&rsquo;ve earned a free month.</div>'
        f'<div style="font-size:14px;color:{BLACK};line-height:1.7;margin-bottom:20px">Thank you for spreading the word. Your reward is <b>{REFERRAL_BONUS_DAYS} days free of any one sport</b>, '
        'and you pick which one.</div>'
        '<div style="background:#fafafa;border:1px solid #e8e8e8;border-radius:6px;padding:18px 22px;margin-bottom:20px">'
        f'<div style="font-size:15px;font-weight:700;color:#f20cff;margin-bottom:6px">Reply to this email with the sport you want</div>'
        f'<div style="font-size:13px;color:{BLACK};line-height:1.7">{sports}</div></div>'
        f'<div style="font-size:11px;letter-spacing:1.5px;color:{BLACK};text-transform:uppercase;font-weight:700;margin-bottom:8px">How the offer works</div>'
        f'<ul style="font-size:13px;color:{BLACK};line-height:1.6;padding-left:18px;margin:0 0 8px">{criteria}</ul>'
        '<div style="margin-top:28px;padding-top:14px;border-top:1px solid #e5e5e5;font-size:11px;line-height:1.5;color:#1a1a2e;font-weight:400">'
        'Clairvoyance Engine outputs are probabilistic projections for informational and analytical purposes only. Model outputs do not constitute financial or betting advice. '
        'Past model performance does not guarantee future results.</div></div>'
    )
    return "Clairvoyance — you've earned a free month", body


def send_referral_notice_email(email: str) -> tuple[bool, str]:
    """Emails a referrer the 'you have earned a free month -- reply with your sport' note (build_referral_notice_email)."""
    subject, body = build_referral_notice_email()
    return _send_gmail(subject, email, body)
