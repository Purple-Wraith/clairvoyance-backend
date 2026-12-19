"""Account-wide request budget for the keyed providers (The Odds API, CollegeBasketballData).

One ledger file for every sport that ever uses these accounts.  Credits are reserved atomically BEFORE a request is sent, then
reconciled from the provider's usage headers.  Retries are charged.  The ledger only knows about requests made through it: the
same key used on another machine is visible only once a response header reports the account's remaining balance.

Rules: nothing is allowed unless a sport has been given an allocation; a 10% reserve of that allocation is never spent; while the
provider's remaining balance is unverified only one request a day is allowed; a 429 blocks until Retry-After; an exhausted
account blocks until the month turns; identical queries are cached and concurrent ones coalesced.  API keys are never written.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import time
from calendar import monthrange
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SECRET_PARAMS = {"apikey", "api_key", "key", "token"}
INFLIGHT_SECONDS = 120
MAX_ATTEMPTS = 2


def query_key(provider: str, url: str, params: dict | None = None) -> str:
    """Normalized identity of a request: parameter order, case of names and the API key do not change it."""
    clean = sorted((str(k).lower(), ",".join(sorted(str(v).split(",")))) for k, v in (params or {}).items() if str(k).lower() not in SECRET_PARAMS)
    return hashlib.sha256(json.dumps([provider, url.rstrip("/"), clean]).encode()).hexdigest()[:24]


class Quota:
    def __init__(self, directory: Path, budgets: dict, *, clock=None):
        self.dir = Path(directory)
        self.budgets = budgets
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    # ── ledger ──
    @contextmanager
    def _ledger(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / "quota.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.dir / "quota.json"
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                data = {}
            yield data
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1))
            tmp.replace(path)

    def _month(self, data: dict, provider: str) -> dict:
        now = self.clock()
        month = now.strftime("%Y-%m")
        st = data.get(provider)
        if not st or st.get("month") != month:
            st = data[provider] = {"month": month, "used": 0, "remaining": None, "verifiedAt": None, "blockedUntil": None,
                                   "days": {}, "inflight": {}, "skipped": []}
        return st

    def limits(self, provider: str) -> dict:
        b = self.budgets[provider]
        allocation = min(b.get("cbbAllocation", 0), b.get("accountMonthlyCeiling", 0))
        reserve = math.ceil(allocation * b.get("reserveFraction", 0.1))
        return {"allocation": allocation, "reserve": reserve, "spendable": max(0, allocation - reserve)}

    def available(self, provider: str, st: dict) -> int:
        lim = self.limits(provider)
        left = lim["spendable"] - st["used"]
        if st["remaining"] is not None:                                # the lower of our allocation and what the account really has
            left = min(left, st["remaining"] - lim["reserve"])
        return max(0, left)

    def _daily_limit(self, provider: str, st: dict, cost: int) -> int:
        now = self.clock()
        days_left = monthrange(now.year, now.month)[1] - now.day + 1
        return max(cost, math.ceil((self.available(provider, st) + st["days"].get(now.strftime("%d"), 0)) / days_left))

    def reserve(self, provider: str, cost: int, key: str) -> tuple[bool, str]:
        with self._ledger() as data:
            st = self._month(data, provider)
            now = self.clock()
            day, ts = now.strftime("%d"), now.timestamp()
            reason = None
            if self.limits(provider)["allocation"] <= 0:
                reason = "no allocation"
            elif st["blockedUntil"] and ts < st["blockedUntil"]:
                reason = "blocked (rate limited or exhausted)"
            elif ts - st["inflight"].get(key, 0) < INFLIGHT_SECONDS:
                reason = "same request already in flight"
            elif cost > self.available(provider, st):
                reason = "budget exhausted"
            elif st["remaining"] is None and st["days"].get(day, 0) > 0:
                reason = "balance unverified: one request a day"
            elif st["days"].get(day, 0) + cost > self._daily_limit(provider, st, cost):
                reason = "daily pace reached"
            if reason:
                st["skipped"] = (st["skipped"] + [{"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "why": reason}])[-20:]
                return False, reason
            st["used"] += cost
            st["days"][day] = st["days"].get(day, 0) + cost
            st["inflight"][key] = ts
            return True, "reserved"

    def settle(self, provider: str, key: str, reserved: int, *, spent: int | None = None, remaining: int | None = None,
               blocked_seconds: float | None = None, exhausted: bool = False) -> None:
        with self._ledger() as data:
            st = self._month(data, provider)
            now = self.clock()
            st["inflight"].pop(key, None)
            if spent is not None and spent != reserved:                # reconcile with what the provider says it charged
                st["used"] = max(0, st["used"] + spent - reserved)
                d = now.strftime("%d")
                st["days"][d] = max(0, st["days"].get(d, 0) + spent - reserved)
            if remaining is not None:
                st["remaining"], st["verifiedAt"] = remaining, now.strftime("%Y-%m-%dT%H:%M:%SZ")
            if blocked_seconds:
                st["blockedUntil"] = now.timestamp() + blocked_seconds
            if exhausted:
                first_next = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
                st["blockedUntil"], st["remaining"] = first_next.timestamp(), 0

    def status(self, provider: str) -> dict:
        with self._ledger() as data:
            st = self._month(data, provider)
            return {"month": st["month"], "usedByUs": st["used"], "accountRemaining": st["remaining"], "verifiedAt": st["verifiedAt"],
                    "availableToSpend": self.available(provider, st), **self.limits(provider), "recentSkips": st["skipped"][-3:]}

    # ── cached, budgeted GET ──
    def get(self, provider: str, url: str, *, params=None, headers=None, cost=1, ttl=3600, transport, sleep=time.sleep) -> dict:
        """-> {data, cached, at, error}.  `transport(url, params, headers)` returns (status, headers, json_or_None)."""
        key = query_key(provider, url, params)
        cpath = self.dir / f"q_{key}.json"
        try:
            hit = json.loads(cpath.read_text())
        except (OSError, ValueError):
            hit = None
        if hit and self.clock().timestamp() - hit["ts"] < ttl:
            return {"data": hit["data"], "cached": True, "at": hit["at"], "error": None}
        stale = {"data": hit["data"] if hit else None, "cached": bool(hit), "at": hit["at"] if hit else None}
        for attempt in range(MAX_ATTEMPTS):
            ok, why = self.reserve(provider, cost, key)
            if not ok:
                return {**stale, "error": why}
            try:
                status, hdrs, body = transport(url, params or {}, headers or {})
            except Exception as exc:                                     # the request may have been billed: stays charged
                self.settle(provider, key, cost)
                if attempt + 1 < MAX_ATTEMPTS:
                    sleep(2)
                    continue
                return {**stale, "error": f"request failed: {type(exc).__name__}"}
            hdrs = {str(k).lower(): v for k, v in (hdrs or {}).items()}
            remaining = _int(hdrs.get("x-requests-remaining"))
            spent = _int(hdrs.get("x-requests-last"))
            if status == 429:
                wait = _int(hdrs.get("retry-after")) or 300
                self.settle(provider, key, cost, spent=spent, remaining=remaining, blocked_seconds=wait)
                return {**stale, "error": f"rate limited, retry after {wait}s"}
            if status in (401, 403):
                self.settle(provider, key, cost, spent=spent or 0, remaining=remaining, exhausted=remaining == 0)
                return {**stale, "error": f"refused ({status}): check the key or plan"}
            if status >= 500:
                self.settle(provider, key, cost, spent=spent, remaining=remaining)
                if attempt + 1 < MAX_ATTEMPTS:
                    sleep(2)
                    continue
                return {**stale, "error": f"provider error {status}"}
            if status != 200 or body is None:
                self.settle(provider, key, cost, spent=spent, remaining=remaining)
                return {**stale, "error": f"unexpected response {status}"}
            self.settle(provider, key, cost, spent=spent, remaining=remaining, exhausted=remaining == 0)
            at = self.clock().strftime("%Y-%m-%dT%H:%M:%SZ")
            self.dir.mkdir(parents=True, exist_ok=True)
            cpath.write_text(json.dumps({"ts": self.clock().timestamp(), "at": at, "data": body}))
            return {"data": body, "cached": False, "at": at, "error": None}
        return {**stale, "error": "gave up"}


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def requests_transport(url, params, headers):
    import requests
    r = requests.get(url, params=params, headers=headers, timeout=45)
    try:
        body = r.json() if r.status_code == 200 else None
    except ValueError:
        body = None
    return r.status_code, dict(r.headers), body
