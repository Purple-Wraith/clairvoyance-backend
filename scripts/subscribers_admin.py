#!/usr/bin/env python3
"""
subscribers_admin.py — local-only web UI for viewing/editing the paid
mailing list (subscribers.json, kept in the private repo -- ~/clairvoyance-private), a point-and-click alternative to
manage_subscribers.py for anyone who'd rather click than type.

Run:
  python3 scripts/subscribers_admin.py
Then open http://127.0.0.1:8899, or from a phone on the same Wi-Fi,
http://<this Mac's LAN IP>:8899 (find it with `ipconfig getifaddr en0`).

Binds to 0.0.0.0 -- reachable from any device on the same network. The Mac
itself needs no password; every other device does (set it with
--set-password; until then they are refused). Over plain http:// on a local
network the password is not encrypted -- prefer the Tailscale https address. Edits write straight to
subscribers.json on disk; nothing here talks to git, Supabase, or
email. After editing, the usual workflow still applies: the file has to
be committed and pushed for the change to actually reach the GitHub
Actions lock/email runs -- this tool only edits your local working copy,
same as manage_subscribers.py does.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subscribers import (
    PRODUCTS, add_subscriber, remove_subscriber, active_subscribers,
    products_for_email, analytics_summary, send_receipt_email, EXPIRY_DAYS,
    sync_subscribers_to_git, refresh_subscribers_from_git, GIT_LOCK, load_subscribers, referral_problem, grant_referral_reward, log_pending_referral, pending_referral_rewards, pending_referral_problem, send_referral_notice_email, _load_events, _parse, _now, PRICING_BY_COUNT, PRICING_BY_COUNT_BEFORE_20261201, ladder_for, _ladder_price, grandfathered_emails, OWNER_EMAIL,
)

# ── ENGINE APP "MAILING LIST" TAB (2026-10-25) ────────────────────────────────────────────────────────────────────────────────
# docs/app.html has a MAILING LIST tab that manages the list through THIS server (the subscriber data stays on this Mac / the private repo -- the public app only ever holds what it fetched into the open page,
# never in localStorage or Supabase). That means a web page is now allowed to call this API, so:
#   * CORS answers only for the engine app's own origins (APP_ORIGINS) and local pages (127.0.0.1 / localhost); every other origin gets no CORS headers and its POSTs are refused outright;
#   * a POST from a browser (it always carries an Origin header) is refused unless that origin is allowed or is this server's own page -- this also closes the old hole where any web page could blind-POST /api/add or /api/remove;
#   * the app sends the custom header X-CV-Admin so the browser makes a CORS preflight first, and the preflight answers Access-Control-Allow-Private-Network (Chrome's local-network rule).
# Extra origins: CV_ADMIN_ORIGINS="https://a.example,https://b.example".
APP_ORIGINS = {"https://purple-wraith.github.io"} | {o.strip() for o in os.environ.get("CV_ADMIN_ORIGINS", "").split(",") if o.strip()}
_LOCAL_ORIGIN = re.compile(r"^http://(127\.0\.0\.1|localhost)(:\d+)?$")
BACKEND_REPO = "Purple-Wraith/clairvoyance-backend"
_RECEIPT_EMAIL = re.compile(r"^[^\s@<>\"',;]+@[^\s@<>\"',;]+\.[^\s@<>\"',;]+$")


# ── PASSWORD FOR OTHER DEVICES (2026-11-25) ───────────────────────────────────────────────────────────────────────────────────
# A browser on this Mac talking to http://127.0.0.1 needs no password.  EVERYTHING else (another device on the network, or the HTTPS address Tailscale serves) must send the password in the
# X-CV-Admin-Key header on every /api/ request, and is refused while no password has been set.  Set or change it (no restart needed) with:
#     python3 scripts/subscribers_admin.py --set-password
# Only a salted hash is stored, outside the repo.
PASSWORD_FILE = Path(os.environ.get("CV_ADMIN_PASSWORD_FILE") or (Path.home() / ".clairvoyance_admin_password"))
MIN_PASSWORD = 8
_PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "Tailscale-User-Login")
_BAD_GUESS_LOCK = threading.Lock()
BAD_GUESS_DELAY = 1.0


def _hash_password(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)


def save_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"use at least {MIN_PASSWORD} characters")
    salt = os.urandom(16)
    PASSWORD_FILE.write_text(salt.hex() + ":" + _hash_password(password, salt).hex() + "\n")
    PASSWORD_FILE.chmod(0o600)


def stored_password() -> tuple[bytes, bytes] | None:
    try:
        salt, digest = PASSWORD_FILE.read_text().strip().split(":")
        return bytes.fromhex(salt), bytes.fromhex(digest)
    except (OSError, ValueError):
        return None


def password_matches(given: str) -> bool:
    rec = stored_password()
    return bool(rec and given) and hmac.compare_digest(_hash_password(given, rec[0]), rec[1])


def is_this_mac(client_ip: str, headers) -> bool:
    """True only for a direct loopback request: not forwarded by a proxy (Tailscale serve connects from 127.0.0.1) and addressed to a loopback name (so another site cannot rebind DNS onto it)."""
    host = (headers.get("Host") or "").strip().lower().rsplit(":", 1)[0]
    return client_ip in ("127.0.0.1", "::1") and host in ("127.0.0.1", "localhost", "[::1]") and not any(headers.get(h) for h in _PROXY_HEADERS)


def set_password_interactively() -> None:
    import getpass
    first = getpass.getpass("New admin password (typing stays hidden): ")
    if getpass.getpass("Type it again: ") != first:
        sys.exit("The two did not match -- nothing changed.")
    try:
        save_password(first)
    except ValueError as e:
        sys.exit(f"Not saved: {e}.")
    print("Saved. Other devices will now be asked for this password.")


def _gmail_ready() -> bool:
    try:
        import _gmail_email
        return bool(_gmail_email.GMAIL_APP_PASSWORD)
    except Exception:
        return False


def _run_gh(args: list[str]) -> tuple[bool, str]:
    exe = shutil.which("gh") or next((p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh") if Path(p).exists()), None)
    if not exe:
        return False, "the GitHub CLI (gh) was not found on this Mac"
    try:
        r = subprocess.run([exe, *args], capture_output=True, text=True, timeout=45)
    except Exception as exc:  # noqa: BLE001
        return False, f"gh failed: {exc}"
    return r.returncode == 0, (r.stderr.strip() or r.stdout.strip())[:200]


def deliver_receipt(email: str) -> tuple[bool, str]:
    """Emails one subscriber their access receipt.  With a Gmail password on this machine it sends directly; otherwise (the normal case: the password is a GitHub secret) it syncs the list to the private repo
    and dispatches .github/workflows/send-receipt.yml, which sends it from GitHub within a minute or two."""
    email = (email or "").strip().lower()
    if not _RECEIPT_EMAIL.match(email):
        return False, "that is not a valid email address"
    if _gmail_ready():
        return send_receipt_email(email)
    ok, msg = sync_subscribers_to_git(f"Sync before receipt for {email}")       # the workflow reads the list from the private repo, so it must be current
    if not ok:
        return False, f"could not sync the list to GitHub first ({msg})"
    ok, msg = _run_gh(["workflow", "run", "send-receipt.yml", "-R", BACKEND_REPO, "-f", f"email={email}"])
    return (True, "receipt queued -- GitHub emails it within a minute or two") if ok else (False, f"could not start the receipt email on GitHub ({msg})")


def deliver_referral_notice(email: str) -> tuple[bool, str]:
    """Emails a referrer 'you have earned a free month -- reply with your sport'.  Same two routes as deliver_receipt (send directly with a Gmail password here, else dispatch the GitHub workflow), but
    the note is the same for everyone, so there is nothing to sync first."""
    email = (email or "").strip().lower()
    if not _RECEIPT_EMAIL.match(email):
        return False, "that is not a valid email address"
    if _gmail_ready():
        return send_referral_notice_email(email)
    ok, msg = _run_gh(["workflow", "run", "send-receipt.yml", "-R", BACKEND_REPO, "-f", f"email={email}", "-f", "kind=referral"])
    return (True, "referral email queued -- GitHub sends it within a minute or two") if ok else (False, f"could not start the referral email on GitHub ({msg})")


PRODUCT_LABEL = {"nfl": "NFL", "cfb": "College Football", "nba": "NBA", "hockey": "Hockey (NHL + European)", "soccer": "European Soccer"}


def origin_allowed(origin: str | None) -> bool:
    return bool(origin) and (origin in APP_ORIGINS or bool(_LOCAL_ORIGIN.match(origin)))


def build_overview() -> dict:
    """Everything the app's MAILING LIST tab shows, in one call: every subscriber (grouped by email, expired entries included and flagged), the lists they are on with days left, plus the analytics and the latest activity."""
    now = _now()
    by_email: dict[str, dict] = {}
    for product, entries in load_subscribers().items():
        if product not in PRODUCTS or not isinstance(entries, list):
            continue
        for e in entries:
            email = (e.get("email") if isinstance(e, dict) else None) or ""
            email = email.strip().lower()
            added = _parse(e.get("added", "")) if isinstance(e, dict) else None
            if "@" not in email or added is None:
                continue
            exp = added + timedelta(days=EXPIRY_DAYS)
            days_left = (exp - now).total_seconds() / 86400
            row = by_email.setdefault(email, {"email": email, "products": []})
            row["products"].append({"product": product, "label": PRODUCT_LABEL.get(product, product), "added": added.isoformat(), "expires": exp.isoformat(),
                                    "days_left": math.ceil(days_left),
                                    "active": days_left > 0, "reminder_sent": bool(e.get("reminder_sent")), "promo": bool(e.get("promo"))})
    subs = []
    for row in by_email.values():
        row["products"].sort(key=lambda p: p["product"])
        act = [p for p in row["products"] if p["active"]]
        row["active_count"] = len(act)
        paid = [p for p in act if not p["promo"]]
        row["promo_count"] = len(act) - len(paid)
        row["price"] = _ladder_price(ladder_for(row["email"]), len(paid)) if paid else 0      # a free / promo month is not priced; each person on their own ladder
        row["legacy_price"] = bool(paid) and ladder_for(row["email"]) is not PRICING_BY_COUNT      # paid before the 2026-12-01 repricing: still on the original ladder
        row["soonest_days_left"] = min((p["days_left"] for p in act), default=None)
        row["status"] = "expired" if not act else ("expiring" if row["soonest_days_left"] <= 5 else "active")
        subs.append(row)
    order = {"expiring": 0, "active": 1, "expired": 2}
    subs.sort(key=lambda r: (order[r["status"]], r["soonest_days_left"] if r["soonest_days_left"] is not None else 9999, r["email"]))
    events = list(reversed(_load_events()))[:1000]      # the Activity tab filters and groups these client-side (it used to show only the newest 60)
    return {"now": now.isoformat(), "expiry_days": EXPIRY_DAYS, "products": [{"key": p, "label": PRODUCT_LABEL.get(p, p)} for p in PRODUCTS],
            "pricing": {str(k): v for k, v in PRICING_BY_COUNT.items()}, "pricing_legacy": {str(k): v for k, v in PRICING_BY_COUNT_BEFORE_20261201.items()}, "legacy_emails": sorted(grandfathered_emails()), "owner": OWNER_EMAIL or None, "subscribers": subs, "events": events, "pending_referrals": pending_referral_rewards(), "analytics": analytics_summary()}

PORT = 8899
# TextLogo.png (the "CLAIRVOYANCE" wordmark on the diamond-grid brand
# background) -- used ONLY for this admin page's own iOS home-screen add,
# deliberately separate from docs/icon-1080.png, which is the live main
# app's real icon and isn't touched here.
ICON_PATH = Path(__file__).resolve().parent.parent / "docs" / "text_logo_icon.png"

PAGE = r"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="CLAIRVOYANCE">
<meta name="theme-color" content="#020008">
<link rel="apple-touch-icon" sizes="500x500" href="/home-icon.png">
<title>Clairvoyance — Subscribers</title>
<link href="https://fonts.googleapis.com/css2?family=Share+Tech+Mono&family=Orbitron:wght@400;700;900&family=Exo+2:wght@300;400;600;700;800&display=swap" rel="stylesheet">
<style>
:root{
  --void:#010006;--b1:#04000c;--b2:#080014;--b3:#0c001e;--b4:#10002a;
  --w:#1a0035;--w2:#3a0065;--w3:#4e0090;
  --nc:#00f0ff;--nc2:#00c8e0;--n3:rgba(0,240,255,.12);
  --hc:#ff2090;--h2:#dd0070;--h3:rgba(255,32,144,.12);
  --vc:#bbff00;--v2:#99dd00;--v3:rgba(187,255,0,.10);
  --ic:#6690ff;--i2:#3360ee;--i3:rgba(102,144,255,.12);
  --pc:#f000ff;--p2:#f000ff;--p3:rgba(240,0,255,.14);
  --gc:#ffdd00;--g2:#ddaa00;--g3:rgba(255,221,0,.12);
  --mc:#ff7700;--m3:rgba(255,119,0,.12);
  --rc:#00ffaa;--r3:rgba(0,255,170,.12);
  --t:#f0f6ff;--t2:#c8d8f0;--t3:#9aabb8;
  --orb:'Orbitron',sans-serif;--mono:'Share Tech Mono',monospace;--ex:'Exo 2',sans-serif;
}
*{margin:0;padding:0;box-sizing:border-box;max-width:100%}
html{-webkit-text-size-adjust:100%}
body{
  font-family:var(--ex);font-size:16px;color:var(--t);background-color:#0d0d0d;
  background-image:repeating-linear-gradient(45deg,rgba(255,255,255,.04) 0px,rgba(255,255,255,.04) 1px,transparent 1px,transparent 50%),repeating-linear-gradient(-45deg,rgba(255,255,255,.04) 0px,rgba(255,255,255,.04) 1px,transparent 1px,transparent 50%),repeating-linear-gradient(0deg,rgba(0,0,0,.25) 0px,rgba(0,0,0,.25) 1px,transparent 1px,transparent 22px),repeating-linear-gradient(90deg,rgba(0,0,0,.25) 0px,rgba(0,0,0,.25) 1px,transparent 1px,transparent 22px),radial-gradient(ellipse at 0% 0%,rgba(240,0,255,.10) 0%,transparent 50%),radial-gradient(ellipse at 100% 0%,rgba(77,121,255,.08) 0%,transparent 45%),radial-gradient(ellipse at 50% 100%,rgba(0,240,255,.06) 0%,transparent 45%);
  background-size:22px 22px,22px 22px,22px 22px,22px 22px,100% 100%,100% 100%,100% 100%;
  background-attachment:fixed;
  min-height:100vh;padding:30px 20px 70px;overflow-x:hidden;
}
.wrap{max-width:880px;margin:0 auto}
.hdr{text-align:center;margin-bottom:30px}
.logo{font-family:var(--orb);font-weight:900;font-size:clamp(24px,6vw,36px);letter-spacing:6px;
  color:#f000ff;text-shadow:0 0 10px #f000ff,0 0 28px rgba(240,0,255,.75),0 0 60px rgba(240,0,255,.35);
  animation:logoPulse 4s ease-in-out infinite}
@keyframes logoPulse{0%,100%{text-shadow:0 0 10px #f000ff,0 0 28px rgba(240,0,255,.75),0 0 60px rgba(240,0,255,.35)}50%{text-shadow:0 0 16px #f000ff,0 0 42px rgba(240,0,255,.9),0 0 90px rgba(240,0,255,.55)}}
.subtitle{font-family:var(--mono);font-size:14px;letter-spacing:3px;color:var(--nc);text-transform:uppercase;
  margin-top:10px;text-shadow:0 0 8px rgba(0,240,255,.4)}
.card{
  background:rgba(10,4,22,0.92);backdrop-filter:blur(2px);border:1px solid rgba(77,40,120,.55);
  box-shadow:0 0 8px rgba(240,0,255,.05),inset 0 0 8px rgba(0,0,0,.3);border-radius:3px;
  padding:20px;margin-bottom:20px;position:relative;overflow:hidden;
  clip-path:polygon(0 0,calc(100% - 12px) 0,100% 12px,100% 100%,12px 100%,0 calc(100% - 12px));
}
.sh{font-family:var(--orb);font-size:19px;font-weight:700;letter-spacing:2px;text-transform:uppercase;
  margin:0 0 16px;padding-bottom:8px;border-bottom:1px solid rgba(240,0,255,.45);
  text-shadow:0 0 8px rgba(240,0,255,.4);color:var(--pc)}
label{display:block;font-family:var(--mono);font-size:13px;letter-spacing:1.5px;color:var(--t3);
  text-transform:uppercase;margin-bottom:7px}
input[type=email]{
  background:var(--b1);border:1px solid var(--w2);color:var(--t);border-radius:2px;padding:12px;
  font-family:var(--mono);font-size:16px;width:100%;box-sizing:border-box;transition:border-color .15s;
}
input[type=email]:focus{outline:none;border-color:var(--pc);box-shadow:0 0 8px rgba(240,0,255,.25)}
.row{display:flex;gap:10px;margin-bottom:14px;flex-wrap:wrap;align-items:flex-end}
.row > div{flex:1;min-width:200px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:16px}
.chip{
  font-family:var(--mono);font-size:14px;letter-spacing:1px;text-transform:uppercase;
  background:transparent;border:1px solid var(--w2);color:var(--t3);border-radius:2px;
  padding:7px 13px;cursor:pointer;user-select:none;transition:all .15s;
}
.chip.on{background:var(--p3);border-color:var(--pc);color:var(--pc);text-shadow:0 0 8px rgba(240,0,255,.5)}
.btn{
  display:inline-flex;align-items:center;justify-content:center;gap:4px;font-family:var(--mono);
  letter-spacing:1.5px;text-transform:uppercase;border:none;cursor:pointer;border-radius:2px;
  transition:all .15s;clip-path:polygon(0 0,calc(100% - 6px) 0,100% 6px,100% 100%,6px 100%,0 calc(100% - 6px));
  padding:12px 22px;font-size:15px;font-weight:700;
}
.btn:active{filter:brightness(1.25);transform:scale(.97)}
.btn-p{background:linear-gradient(135deg,var(--pc),var(--ic));color:#fff}
.btn-n{background:linear-gradient(135deg,var(--nc),var(--ic));color:#000}
.btn-h{background:var(--hc);color:#fff;padding:6px 12px;font-size:13px}
.msg{font-family:var(--mono);font-size:14px;margin-top:10px;min-height:16px;letter-spacing:.5px}
.msg.ok{color:var(--rc)}
.msg.err{color:var(--hc)}
.tablewrap{width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch}
table{width:100%;min-width:420px;border-collapse:collapse;font-family:var(--mono);font-size:15px}
th{text-align:left;color:var(--t3);font-weight:400;letter-spacing:1px;text-transform:uppercase;
  font-size:12px;padding:8px;border-bottom:1px solid rgba(240,0,255,.25);white-space:nowrap}
td{padding:9px 8px;border-bottom:1px solid rgba(255,255,255,.06);color:var(--t2);white-space:nowrap}
.empty{color:var(--t3);font-family:var(--mono);font-size:14px;padding:6px 8px}
.days{color:var(--gc);font-weight:700}
.days.low{color:var(--hc)}
.expired-note{font-family:var(--mono);font-size:13px;color:var(--t3);margin-top:10px;letter-spacing:.5px}
.count-note{font-family:var(--mono);font-size:13px;color:var(--t3);letter-spacing:.5px;margin:-6px 0 14px}
.emlist{display:flex;flex-direction:column}
.emrow{padding:14px 0;border-bottom:1px solid rgba(255,255,255,.06)}
.emrow:last-child{border-bottom:none;padding-bottom:0}
.emaddr{font-family:var(--mono);font-size:17px;color:var(--t);margin-bottom:9px;word-break:break-all}
.ptags{display:flex;flex-wrap:wrap;gap:8px}
.ptag{
  display:inline-flex;align-items:center;gap:8px;font-family:var(--mono);font-size:13px;
  letter-spacing:1px;text-transform:uppercase;background:var(--p3);border:1px solid var(--pc);
  color:var(--pc);border-radius:2px;padding:5px 10px;
}
.ptag.low{background:var(--h3);border-color:var(--hc);color:var(--hc)}
.ptag .x{cursor:pointer;opacity:.6;font-family:var(--ex);font-size:15px;line-height:1;transition:opacity .15s}
.ptag .x:hover{opacity:1}
.prodblock{margin-bottom:20px}
.prodblock:last-child{margin-bottom:0}
.prodblock h3{font-family:var(--orb);font-size:16px;color:var(--nc);margin:0 0 9px;
  text-transform:uppercase;letter-spacing:2px}
.stat-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px;margin-bottom:20px}
.stat{background:var(--b1);border:1px solid var(--w2);border-radius:2px;padding:14px}
.stat-val{font-family:var(--orb);font-size:30px;font-weight:700;color:var(--nc);text-shadow:0 0 10px rgba(0,240,255,.4)}
.stat-val.money{color:var(--gc);text-shadow:0 0 10px rgba(255,221,0,.4)}
.stat-lbl{font-family:var(--mono);font-size:12px;letter-spacing:1.5px;color:var(--t3);text-transform:uppercase;margin-top:5px}
.stat-note{font-family:var(--mono);font-size:11px;color:var(--t3);margin-top:2px}
.analytics-sub{font-family:var(--orb);font-size:15px;letter-spacing:1.5px;text-transform:uppercase;color:var(--t2);
  margin:22px 0 11px}
.analytics-sub:first-child{margin-top:0}
.bar-row{display:flex;align-items:center;gap:10px;margin-bottom:8px;font-family:var(--mono);font-size:14px}
.bar-label{width:75px;color:var(--t3);text-transform:uppercase;flex-shrink:0}
.bar-track{flex:1;background:var(--b1);border-radius:2px;height:16px;overflow:hidden;border:1px solid var(--w2)}
.bar-fill{height:100%;background:linear-gradient(90deg,var(--pc),var(--ic));border-radius:2px}
.bar-count{width:26px;text-align:right;color:var(--t2);flex-shrink:0}
.activity-row{display:flex;justify-content:space-between;font-family:var(--mono);font-size:15px;
  padding:7px 0;border-bottom:1px solid rgba(255,255,255,.06)}
.activity-row:last-child{border-bottom:none}
.activity-row span:last-child{color:var(--t2);font-weight:700}
.tracking-note{font-family:var(--mono);font-size:12px;color:var(--t3);margin-bottom:16px}

.rev-chart{display:flex;align-items:flex-end;gap:6px;height:130px;margin-bottom:8px;padding-top:20px}
.rev-bar-col{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;min-width:0}
.rev-bar-val{font-family:var(--mono);font-size:10px;color:var(--gc);margin-bottom:4px;white-space:nowrap}
.rev-bar{width:100%;background:linear-gradient(180deg,var(--gc),var(--g2));border-radius:2px 2px 0 0;min-height:2px}
.rev-bar-lbl{font-family:var(--mono);font-size:9px;color:var(--t3);margin-top:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.empty-note{font-family:var(--mono);font-size:13px;color:var(--t3);padding:8px 0}
.retn-good{color:var(--rc);font-weight:700}
.retn-bad{color:var(--hc);font-weight:700}
.retn-mid{color:var(--gc);font-weight:700}
.sync-status{font-family:var(--mono);font-size:12px;letter-spacing:1px;text-align:center;
  margin-top:10px;min-height:14px}
.sync-status.ok{color:var(--rc)}
.sync-status.err{color:var(--hc)}
</style>
</head>
<body>
<div class="wrap">
  <div class="hdr">
    <div class="logo">CLAIRVOYANCE</div>
    <div class="subtitle">SUBSCRIBER ACCESS</div>
    <div class="sync-status" id="syncStatus"></div>
  </div>

  <div class="card">
    <div class="sh">Add / Renew</div>
    <div class="row">
      <div>
        <label>Email</label>
        <input type="email" id="addEmail" placeholder="someone@example.com">
      </div>
    </div>
    <label>Products</label>
    <div class="chips" id="addChips"></div>
    <button class="btn btn-p" onclick="doAdd()">Add / Renew</button>
    <div class="msg" id="addMsg"></div>
  </div>

  <div class="card">
    <div class="sh">Check an Email</div>
    <div class="row">
      <div>
        <input type="email" id="checkEmail" placeholder="someone@example.com">
      </div>
      <button class="btn btn-n" onclick="doCheck()" style="flex:0 0 auto">Check</button>
    </div>
    <div id="checkResult"></div>
  </div>

  <div class="card">
    <div class="sh">All Active Subscribers</div>
    <div class="count-note" id="countNote"></div>
    <div id="allList"></div>
  </div>

  <div class="card">
    <div class="sh">Subscribers by Product</div>
    <div id="byProductList"></div>
  </div>

  <div class="card">
    <div class="sh">Analytics</div>
    <div class="tracking-note" id="trackingNote"></div>
    <div class="stat-grid" id="statGrid"></div>

    <div class="analytics-sub">Active Value Trend (weekly) &mdash; what running subscriptions are worth, not money received</div>
    <div id="revenueChart"></div>

    <div class="analytics-sub">Active by Product</div>
    <div id="barChart"></div>

    <div class="analytics-sub">Revenue by Product</div>
    <div id="revenueBarChart"></div>

    <div class="analytics-sub">Activity (7d / 30d)</div>
    <div id="activityBox"></div>

    <div class="analytics-sub" id="cohortHdr" style="display:none">Cohort Retention (30-day)</div>
    <div id="cohortBox"></div>

    <div class="analytics-sub" id="expiringHdr" style="display:none">Expiring Soon (&le;5 days)</div>
    <div id="expiringBox"></div>
  </div>
</div>

<script>
// On any device other than the Mac itself the server asks for the admin password; it is kept in this browser and sent with every /api/ request.
const _plainFetch = window.fetch.bind(window);
let _asking = null;
window.fetch = async function (url, opts) {
  if (!String(url).startsWith('/api/')) return _plainFetch(url, opts);
  const send = () => {
    const o = Object.assign({}, opts || {});
    o.headers = Object.assign({}, o.headers || {});
    const k = localStorage.getItem('cvAdminKey');
    if (k) o.headers['X-CV-Admin-Key'] = encodeURIComponent(k);
    return _plainFetch(url, o);
  };
  const used = localStorage.getItem('cvAdminKey');
  let res = await send();
  if (res.status === 403) {
    const j = await res.clone().json().catch(() => ({}));
    if (j.code === 'no_password' && !window._saidNoPassword) { window._saidNoPassword = true; alert(j.error); }
  }
  if (res.status !== 401) return res;
  if (localStorage.getItem('cvAdminKey') !== used) return send();          // another request already got a new password
  if (!_asking) _asking = Promise.resolve().then(() => {
    const k = prompt(used ? 'Wrong password. Admin password:' : 'Admin password:');
    if (k) localStorage.setItem('cvAdminKey', k);
    return !!k;
  }).finally(() => setTimeout(() => { _asking = null; }, 0));
  return (await _asking) ? send() : res;
};

let PRODUCTS = [];
let selectedProducts = new Set();

async function loadAll() {
  const res = await fetch('/api/subscribers');
  const data = await res.json();
  PRODUCTS = data.products;
  renderChips();
  renderAllList(data.data);
  renderByProduct(data.data);
  loadAnalytics();
}

async function loadAnalytics() {
  const res = await fetch('/api/analytics');
  const a = await res.json();

  const trackEl = document.getElementById('trackingNote');
  trackEl.textContent = a.events_since
    ? 'Activity tracked since ' + new Date(a.events_since).toLocaleDateString('sv-SE', {timeZone: 'America/Denver'}) + ' · estimated revenue is not a real payment ledger'
    : 'No activity tracked yet -- signup/renewal/removal trends start accumulating from today · estimated revenue is not a real payment ledger';

  const lt = a.avg_customer_lifetime, ttr = a.time_to_renewal, adopt = a.multi_product_adoption;
  document.getElementById('statGrid').innerHTML = `
    <div class="stat"><div class="stat-val">${a.active_emails}</div><div class="stat-lbl">Active Subscribers</div></div>
    <div class="stat"><div class="stat-val">${a.active_subscriptions}</div><div class="stat-lbl">Active Subscriptions</div></div>
    <div class="stat"><div class="stat-val money">$${a.collected_this_week}</div><div class="stat-lbl">Collected This Week</div><div class="stat-note">$${a.collected_30d} in the last 30 days (estimated)</div></div>
    <div class="stat"><div class="stat-val money">$${a.estimated_mrr}</div><div class="stat-lbl">Active Value (30 days)</div></div>
    <div class="stat"><div class="stat-val">${a.renewal_rate_30d === null ? '—' : a.renewal_rate_30d + '%'}</div><div class="stat-lbl">Renewal Rate (30d)</div><div class="stat-note">${a.renewal_rate_30d === null ? 'no renewals/removes yet' : ''}</div></div>
    <div class="stat"><div class="stat-val">${adopt.pct_multi === null ? '—' : adopt.pct_multi + '%'}</div><div class="stat-lbl">On 2+ Products</div><div class="stat-note">${adopt.pct_multi === null ? 'no active subscribers yet' : adopt.multi_product_emails + ' of ' + adopt.active_emails}</div></div>
    <div class="stat"><div class="stat-val">${lt.avg_cycles === null ? '—' : lt.avg_cycles}</div><div class="stat-lbl">Avg Lifetime (cycles)</div><div class="stat-note">${lt.avg_days === null ? 'no completed subscriptions yet' : lt.avg_days + ' days avg · n=' + lt.sample_size}</div></div>
    <div class="stat"><div class="stat-val">${ttr.avg_days_before_expiry === null ? '—' : (ttr.avg_days_before_expiry >= 0 ? ttr.avg_days_before_expiry + 'd early' : Math.abs(ttr.avg_days_before_expiry) + 'd late')}</div><div class="stat-lbl">Avg Renewal Timing</div><div class="stat-note">${ttr.sample_size === 0 ? 'no renewals yet' : ttr.on_time_count + ' on-time · ' + ttr.late_count + ' win-back'}</div></div>
  `;

  const revEl = document.getElementById('revenueChart');
  if (a.revenue_timeline.length) {
    const maxRev = Math.max(1, ...a.revenue_timeline.map(w => w.estimated_revenue));
    revEl.innerHTML = '<div class="rev-chart">' + a.revenue_timeline.map(w => {
      const h = Math.round((w.estimated_revenue / maxRev) * 100);
      const lbl = w.week_of.slice(5);
      return `<div class="rev-bar-col">
        <div class="rev-bar-val">$${w.estimated_revenue}</div>
        <div class="rev-bar" style="height:${Math.max(h, 2)}%"></div>
        <div class="rev-bar-lbl">${lbl}</div>
      </div>`;
    }).join('') + '</div>';
  } else {
    revEl.innerHTML = '<div class="empty-note">Not enough history yet -- this fills in as subscribers are added over time.</div>';
  }

  const maxCount = Math.max(1, ...Object.values(a.per_product_counts));
  document.getElementById('barChart').innerHTML = PRODUCTS.map(p => {
    const n = a.per_product_counts[p] || 0;
    const pct = Math.round((n / maxCount) * 100);
    return `<div class="bar-row">
      <div class="bar-label">${p}</div>
      <div class="bar-track"><div class="bar-fill" style="width:${pct}%"></div></div>
      <div class="bar-count">${n}</div>
    </div>`;
  }).join('');

  const maxRevP = Math.max(1, ...Object.values(a.per_product_revenue));
  document.getElementById('revenueBarChart').innerHTML = PRODUCTS.map(p => {
    const v = a.per_product_revenue[p] || 0;
    const pct = Math.round((v / maxRevP) * 100);
    return `<div class="bar-row">
      <div class="bar-label">${p}</div>
      <div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:linear-gradient(90deg,var(--gc),var(--g2))"></div></div>
      <div class="bar-count">$${Math.round(v)}</div>
    </div>`;
  }).join('');

  document.getElementById('activityBox').innerHTML = `
    <div class="activity-row"><span>New signups</span><span>${a.window_7d.add} / ${a.window_30d.add}</span></div>
    <div class="activity-row"><span>Renewals</span><span>${a.window_7d.renew} / ${a.window_30d.renew}</span></div>
    <div class="activity-row"><span>Removed</span><span>${a.window_7d.remove} / ${a.window_30d.remove}</span></div>
  `;

  const cohortHdr = document.getElementById('cohortHdr');
  const cohortBox = document.getElementById('cohortBox');
  if (a.cohort_retention.length) {
    cohortHdr.style.display = '';
    cohortBox.innerHTML = '<div class="tablewrap"><table><tr><th>Cohort Week</th><th>Signups</th><th>Retained</th><th>Retention</th></tr>' +
      a.cohort_retention.map(c => {
        const cls = c.retention_pct >= 70 ? 'retn-good' : c.retention_pct >= 40 ? 'retn-mid' : 'retn-bad';
        return `<tr><td>${c.cohort_week}</td><td>${c.signups}</td><td>${c.retained}</td><td class="${cls}">${c.retention_pct}%</td></tr>`;
      }).join('') + '</table></div>';
  } else {
    cohortHdr.style.display = '';
    cohortHdr.textContent = 'Cohort Retention (30-day)';
    cohortBox.innerHTML = '<div class="empty-note">No cohort is old enough to grade yet -- a signup needs a full 30 days to either renew or lapse before it counts.</div>';
  }

  const expHdr = document.getElementById('expiringHdr');
  const expBox = document.getElementById('expiringBox');
  if (a.expiring_soon.length) {
    expHdr.style.display = '';
    expBox.innerHTML = a.expiring_soon.map(r =>
      `<div class="activity-row"><span>${escapeHtml(r.email)} · ${r.product.toUpperCase()}</span><span class="${daysClass(r.days_left)}">${r.days_left}d</span></div>`
    ).join('');
  } else {
    expHdr.style.display = 'none';
    expBox.innerHTML = '';
  }
}

function renderChips() {
  const el = document.getElementById('addChips');
  el.innerHTML = PRODUCTS.map(p =>
    `<span class="chip${selectedProducts.has(p)?' on':''}" onclick="toggleChip('${p}')">${p.toUpperCase()}</span>`
  ).join('');
}

const daysClass = d => 'days' + (d <= 5 ? ' low' : '');

function toggleChip(p) {
  if (selectedProducts.has(p)) selectedProducts.delete(p); else selectedProducts.add(p);
  renderChips();
}

function groupByEmail(data) {
  const byEmail = {};
  for (const p of PRODUCTS) {
    for (const r of (data[p] || [])) {
      (byEmail[r.email] = byEmail[r.email] || []).push({ product: p, days_left: r.days_left, added: r.added });
    }
  }
  return Object.keys(byEmail).sort().map(email => ({
    email,
    products: byEmail[email].sort((a, b) => a.days_left - b.days_left),
  }));
}

function renderAllList(data) {
  const el = document.getElementById('allList');
  const grouped = groupByEmail(data);
  const noteEl = document.getElementById('countNote');
  if (!grouped.length) {
    el.innerHTML = '<div class="empty">No active subscribers.</div>';
    noteEl.textContent = '';
    return;
  }
  const totalSubs = grouped.reduce((n, g) => n + g.products.length, 0);
  noteEl.textContent = `${grouped.length} email${grouped.length === 1 ? '' : 's'} · ${totalSubs} active subscription${totalSubs === 1 ? '' : 's'}`;
  el.innerHTML = '<div class="emlist">' + grouped.map(g => `
    <div class="emrow">
      <div class="emaddr">${escapeHtml(g.email)}</div>
      <div class="ptags">${g.products.map(p => `
        <span class="ptag${p.days_left <= 5 ? ' low' : ''}">${p.product.toUpperCase()} · ${p.days_left}D
          <span class="x" onclick="doRemove('${p.product}','${escapeAttr(g.email)}')" title="Remove ${p.product}">×</span>
        </span>`).join('')}</div>
    </div>`).join('') + '</div>';
}

function renderByProduct(data) {
  const el = document.getElementById('byProductList');
  el.innerHTML = PRODUCTS.map(p => {
    const rows = data[p] || [];
    const body = rows.length
      ? `<div class="tablewrap"><table><tr><th>Email</th><th>Days left</th><th>Added</th><th></th></tr>` +
        rows.map(r => `<tr>
          <td>${escapeHtml(r.email)}</td>
          <td class="${daysClass(r.days_left)}">${r.days_left}</td>
          <td>${r.added.slice(0,10)}</td>
          <td><button class="btn btn-h" onclick="doRemove('${p}','${escapeAttr(r.email)}')">Remove</button></td>
        </tr>`).join('') + `</table></div>`
      : `<div class="empty">no active subscribers</div>`;
    return `<div class="prodblock"><h3>${p} (${rows.length})</h3>${body}</div>`;
  }).join('');
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function escapeAttr(s) {
  // Used inside onclick="doRemove('product','EMAIL')" -- a single-quoted
  // JS string literal nested inside a double-quoted HTML attribute. Both
  // boundaries need escaping: an unescaped ' breaks out of the JS string,
  // and an unescaped " breaks out of the HTML attribute entirely (a real
  // stored-XSS vector, since these emails are saved to subscribers.json
  // and re-rendered on every page load). & must be escaped before " so
  // the resulting &quot; doesn't itself get double-encoded.
  return s.replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/&/g, '&amp;').replace(/"/g, '&quot;');
}

async function doAdd() {
  const email = document.getElementById('addEmail').value.trim();
  const msgEl = document.getElementById('addMsg');
  if (!email || selectedProducts.size === 0) {
    msgEl.className = 'msg err';
    msgEl.textContent = 'Enter an email and pick at least one product.';
    return;
  }
  const results = [];
  const productList = [...selectedProducts];
  for (const product of productList) {
    const res = await fetch('/api/add', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({product, email})
    });
    const j = await res.json();
    results.push(j.message || j.error);
    if (res.status === 409) {          // the latest list could not be downloaded: nothing changed, keep the form filled
      msgEl.className = 'msg err';
      msgEl.textContent = results.join(' · ');
      loadAll();
      return;
    }
  }
  const receiptRes = await fetch('/api/receipt', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({email})
  });
  const receiptJ = await receiptRes.json();
  results.push(receiptJ.ok ? 'receipt sent' : `receipt not sent (${receiptJ.message})`);
  msgEl.className = 'msg ok';
  msgEl.textContent = results.join(' · ');
  selectedProducts.clear();
  document.getElementById('addEmail').value = '';
  renderChips();
  loadAll();
  await syncNow(`Add ${email} to ${productList.join(', ')}`, msgEl, results);
}

async function doRemove(product, email) {
  const res = await fetch('/api/remove', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({product, email})
  });
  loadAll();
  if (!res.ok) {
    const j = await res.json();
    const syncEl = document.getElementById('syncStatus');
    syncEl.className = 'sync-status err';
    syncEl.textContent = '⚠ ' + (j.error || 'not removed');
    return;
  }
  await syncNow(`Remove ${email} from ${product}`, null, null);
}

async function syncNow(message, displayEl, priorResults) {
  const res = await fetch('/api/sync', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({message})
  });
  const j = await res.json();
  const syncEl = document.getElementById('syncStatus');
  syncEl.className = 'sync-status ' + (j.ok ? 'ok' : 'err');
  syncEl.textContent = j.ok ? '✓ ' + j.message : '⚠ ' + j.message;
  if (priorResults && displayEl) {
    priorResults.push(j.ok ? 'synced to GitHub' : `sync failed (${j.message})`);
    displayEl.className = j.ok ? 'msg ok' : 'msg err';
    displayEl.textContent = priorResults.join(' · ');
  }
}

async function doCheck() {
  const email = document.getElementById('checkEmail').value.trim();
  const el = document.getElementById('checkResult');
  if (!email) { el.innerHTML = ''; return; }
  const res = await fetch('/api/check?email=' + encodeURIComponent(email));
  const j = await res.json();
  if (!j.rows.length) { el.innerHTML = `<div class="empty">Not on any product's list.</div>`; return; }
  const active = j.rows.filter(r => r.active);
  const expired = j.rows.filter(r => !r.active);
  let html = '';
  if (active.length) {
    html += '<div class="tablewrap"><table><tr><th>Product</th><th>Days left</th><th>Added</th></tr>' +
      active.map(r => `<tr><td>${r.product}</td><td class="${daysClass(r.days_left)}">${r.days_left}</td><td>${r.added.slice(0,10)}</td></tr>`).join('') +
      '</table></div>';
  } else {
    html += '<div class="empty">No active subscriptions.</div>';
  }
  if (expired.length) {
    html += '<div class="expired-note">Expired: ' + expired.map(r => r.product).join(', ') + '</div>';
  }
  el.innerHTML = html;
}

loadAll();
</script>
</body>
</html>
"""


VIEW_REFRESH_SECONDS = 60
_last_view_refresh = 0.0


def refresh_for_view() -> None:
    """Page loads show GitHub's current list too, at most once a minute.  Best effort: offline, the local copy is shown."""
    global _last_view_refresh
    if time.monotonic() - _last_view_refresh < VIEW_REFRESH_SECONDS and _last_view_refresh:
        return
    _last_view_refresh = time.monotonic()
    refresh_subscribers_from_git()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        origin = self.headers.get("Origin")
        if origin_allowed(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-CV-Admin, X-CV-Admin-Key")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Max-Age", "600")

    def _same_origin(self, origin: str) -> bool:
        host = self.headers.get("Host") or ""
        return bool(host) and origin in (f"http://{host}", f"https://{host}")

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        origin = self.headers.get("Origin")
        if not origin_allowed(origin):
            self._json({"error": "origin not allowed"}, 403)
            return
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _html(self, html: str):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _latest_list(self) -> bool:
        """Called before any change: False (and the refusal already sent) when GitHub's current list could not be downloaded."""
        ok, msg = refresh_subscribers_from_git()
        if not ok:
            self._json({"error": f"nothing was changed -- {msg}"}, 409)
        return ok

    def _allowed_in(self) -> bool:
        """False (and the refusal already sent) when this request needs the password and does not have it."""
        if is_this_mac(self.client_address[0], self.headers):
            return True
        if not stored_password():
            self._json({"error": "no password is set yet -- on the Mac run: python3 scripts/subscribers_admin.py --set-password", "code": "no_password"}, 403)
            return False
        given = unquote(self.headers.get("X-CV-Admin-Key") or "")
        if password_matches(given):
            return True
        if given:
            with _BAD_GUESS_LOCK:          # one wrong guess at a time, each costing a pause
                time.sleep(BAD_GUESS_DELAY)
        self._json({"error": "wrong password" if given else "password needed", "code": "password"}, 401)
        return False

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/") and not self._allowed_in():
            return
        if parsed.path in ("/api/subscribers", "/api/check", "/api/analytics", "/api/overview"):
            refresh_for_view()
        if parsed.path == "/":
            self._html(PAGE)
        elif parsed.path == "/home-icon.png":
            try:
                body = ICON_PATH.read_bytes()
            except Exception:
                self._json({"error": "icon not found"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/subscribers":
            self._json({
                "products": list(PRODUCTS),
                "data": {p: active_subscribers(p) for p in PRODUCTS},
                "expiry_days": EXPIRY_DAYS,
            })
        elif parsed.path == "/api/check":
            email = parse_qs(parsed.query).get("email", [""])[0]
            self._json({"email": email, "rows": products_for_email(email)})
        elif parsed.path == "/api/analytics":
            self._json(analytics_summary())
        elif parsed.path == "/api/overview":
            self._json(build_overview())
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        origin = self.headers.get("Origin")
        if origin and not (origin_allowed(origin) or self._same_origin(origin)):
            self._json({"error": "origin not allowed"}, 403)
            return
        if not self._allowed_in():
            return
        length = int(self.headers.get("Content-Length", 0) or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._json({"error": "bad json"}, 400)
            return
        product = body.get("product")
        email = (body.get("email") or "").strip()
        parsed = urlparse(self.path)
        with GIT_LOCK:          # download + change happen together, never interleaved with another request's git call
            self._route_post(parsed, body, product, email)

    def _route_post(self, parsed, body, product, email):
        if parsed.path == "/api/add":
            if product not in PRODUCTS or not email:
                self._json({"error": "invalid product/email"}, 400)
                return
            if not self._latest_list():
                return
            referred_by, reward = (body.get("referred_by") or "").strip(), body.get("reward") or None
            if referred_by:
                # a referred sign-up: refused (nothing added) unless the referral is valid, then the sign-up is added.  The REFERRER is rewarded: at once when a sport is given, otherwise the reward
                # waits (shown in the tab) and the referrer is emailed to choose their sport -- see _subscribers.referral_problem()
                problem = referral_problem(referred_by, email, reward)
                if problem:
                    self._json({"error": f"referral not applied -- {problem}"}, 400)
                    return
                message = add_subscriber(product, email)
                if reward:
                    message += " · " + grant_referral_reward(referred_by, email, reward)
                else:
                    log_pending_referral(referred_by, email)
                    sent, why = deliver_referral_notice(referred_by)
                    message += f" · {referred_by} earned a free month -- " + (why if sent else f"NOT emailed ({why}); ask them which sport they want, then grant it under REFERRAL REWARDS WAITING")
                self._json({"ok": True, "message": message})
                return
            self._json({"ok": True, "message": add_subscriber(product, email, promo=body.get("promo") is True)})
        elif parsed.path == "/api/referral/grant":
            # the referrer has told us their sport: give them the free month that was waiting
            referrer, referred, sport = (body.get("referrer") or "").strip().lower(), (body.get("referred") or "").strip().lower(), body.get("reward")
            if not self._latest_list():
                return
            problem = pending_referral_problem(referrer, referred, sport)
            if problem:
                self._json({"error": problem}, 400)
                return
            self._json({"ok": True, "message": grant_referral_reward(referrer, referred, sport)})
        elif parsed.path == "/api/remove":
            if product not in PRODUCTS or not email:
                self._json({"error": "invalid product/email"}, 400)
                return
            if not self._latest_list():
                return
            self._json({"ok": True, "message": remove_subscriber(product, email)})
        elif parsed.path == "/api/receipt":
            # Called once by the frontend after its whole add-loop
            # finishes (doAdd() can fire several /api/add calls in a row
            # for one multi-product signup) -- one receipt per "Add"
            # click, showing the final bundle, not one per product.
            if not email:
                self._json({"error": "invalid email"}, 400)
                return
            ok, msg = deliver_receipt(email)
            self._json({"ok": ok, "message": msg})
        elif parsed.path == "/api/sync":
            # Called once at the end of an add/remove batch so the change
            # actually reaches GitHub Actions -- see sync_subscribers_to_git()
            # docstring for why this used to be a manual step nobody wants
            # to remember.
            ok, msg = sync_subscribers_to_git(body.get("message") or "Update subscribers.json")
            self._json({"ok": ok, "message": msg})
        else:
            self._json({"error": "not found"}, 404)


def main() -> None:
    if "--set-password" in sys.argv:
        set_password_interactively()
        return
    url = f"http://127.0.0.1:{PORT}"
    try:
        # 0.0.0.0, not 127.0.0.1 -- deliberately reachable from other
        # devices (e.g. a phone); they must send the admin password.
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError:
        # Most likely cause: the LaunchAgent (see setup_launch_agent.sh) is
        # already running this in the background -- that's fine, the
        # bookmark still works. Only a real problem if nothing answers at
        # this URL at all.
        print(f"Port {PORT} is already in use -- probably already running "
              f"at {url}. If that URL doesn't load, something else has "
              f"the port; check with `lsof -i :{PORT}`.")
        return
    print(f"Subscriber admin running at {url} (and on the LAN)  (Ctrl+C to stop)")
    if "--open" in sys.argv:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
