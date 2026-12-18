"""Atlas Hunter budget: pace the monthly Hunter credits so creator sends never run dry.

Why (Dec 2026): one Hunter account (2,000 credits a month: a domain search costs 1, a verification 0.5) is shared
by creator pre-send checks (services.deliverability -> contact_repair), autopublish, contact repair and the Hermes
VPS enricher. The only limit was a flat 150 calls a day (~82 credits), more than the monthly pace of ~65, so the pool
ran out about a week before each reset: Meta drafts then stalled on "email unverified" and sends waited.

How:
- the real balance and reset date come from Hunter's account API (so VPS spend counts too), cached CACHE_MINUTES;
- today's allowance = credits left at the start of today / days until the reset;
- every Hunter call says what it's for (purpose(): "send" by default, "replace", "publish"):
    send     creator pre-send checks: may use up to SEND_X of today's allowance (they come first)
    replace  better contacts for brands creators pitch: at most REPLACE_SHARE of the allowance, only while
             today's total is under SPARE_UNTIL of it
    publish  new-brand enrichment / autopublish: at most PUBLISH_SHARE, same spare rule
- nothing spends once the account shows no credits left; HUNTER_DAILY_CAP stays as an absolute ceiling.
Without the account API (no key, network error) it falls back to HUNTER_MONTHLY_CREDITS and HUNTER_RESET_DAY.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

SEND, REPLACE, PUBLISH = "send", "replace", "publish"
PURPOSES = (SEND, REPLACE, PUBLISH)
COST = {"verify": 0.5}          # every other kind (domain_search, gig_company, gig_domain) costs 1 credit
SEND_X = 1.5
REPLACE_SHARE = 0.25
PUBLISH_SHARE = 0.30   # Dec 18 2026: 0.15 let ~5 new brands verify a day; sends still go first
SPARE_UNTIL = 0.85
CACHE_MINUTES = 30

_purpose: contextvars.ContextVar[str] = contextvars.ContextVar("hunter_purpose", default=SEND)
_account_cache: Dict[str, Any] = {}


@contextlib.contextmanager
def purpose(name: str):
    """with budget.purpose("publish"): ...  Every Hunter call inside is billed to that purpose."""
    token = _purpose.set(name if name in PURPOSES else SEND)
    try:
        yield
    finally:
        _purpose.reset(token)


def current_purpose() -> str:
    return _purpose.get()


def cost(kind: str) -> float:
    return COST.get(str(kind).split("@")[0], 1.0)


def usage_kind(kind: str) -> str:
    """hunter_usage.kind with the purpose: 'verify@send', 'domain_search@publish'."""
    return f"{kind}@{current_purpose()}"


def _monthly() -> float:
    try:
        return float(os.getenv("HUNTER_MONTHLY_CREDITS", "2000"))
    except ValueError:
        return 2000.0


def _next_reset(today: date) -> date:
    try:
        day = min(max(int(os.getenv("HUNTER_RESET_DAY", "3")), 1), 28)
    except ValueError:
        day = 3
    this = today.replace(day=day)
    if this > today:
        return this
    month = today.month % 12 + 1
    return this.replace(year=today.year + (1 if month == 1 else 0), month=month)


def account(now: Optional[datetime] = None, fetch: Optional[Callable[[], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """{'remaining': credits, 'reset': date, 'source': 'hunter'|'estimate'} — Hunter's own numbers when we can get
    them (cached), else None for remaining (callers then estimate from hunter_usage)."""
    now = now or datetime.now(timezone.utc)
    hit = _account_cache.get("v")
    if hit and hit["at"] > now - timedelta(minutes=CACHE_MINUTES) and fetch is None:
        return hit["data"]
    data: Dict[str, Any] = {"remaining": None, "reset": _next_reset(now.date()), "source": "estimate"}
    try:
        if fetch is None:
            from services.contact_repair import account_status
            fetch = account_status
        st = fetch() or {}
        credits = st.get("credits") or {}
        if credits.get("available") is not None:
            data["remaining"] = float(credits.get("available") or 0) - float(credits.get("used") or 0)
            data["source"] = "hunter"
        if st.get("reset_date"):
            data["reset"] = date.fromisoformat(str(st["reset_date"])[:10])
    except Exception as err:  # noqa: BLE001
        print(f"[Atlas budget] Hunter account unavailable, estimating: {err}")
    _account_cache["v"] = {"at": now, "data": data}
    return data


def _spent(conn, since: date, until: Optional[date] = None) -> Dict[str, float]:
    """Credits spent per purpose (and 'total') in hunter_usage between two days."""
    cur = conn.cursor()
    cur.execute("SELECT kind, SUM(calls) FROM hunter_usage WHERE day >= %s AND day <= %s GROUP BY kind",
                (since, until or date.max))
    out: Dict[str, float] = {"total": 0.0}
    for row in cur.fetchall():
        kind, calls = (row["kind"], row["sum"]) if isinstance(row, dict) else (row[0], row[1])
        credits = cost(kind) * float(calls or 0)
        who = str(kind).split("@")[1] if "@" in str(kind) else SEND
        out[who] = out.get(who, 0.0) + credits
        out["total"] += credits
    return out


def plan(conn, now: Optional[datetime] = None, acct: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Today's allowance and what's been spent, per purpose."""
    now = now or datetime.now(timezone.utc)
    today = now.date()
    acct = acct or account(now)
    reset = acct["reset"]
    days_left = max((reset - today).days, 1)
    today_spent = _spent(conn, today, today)
    remaining = acct.get("remaining")
    if remaining is None:  # estimate: monthly pool minus our own log since the last reset
        last_reset = reset - timedelta(days=30)
        remaining = _monthly() - _spent(conn, last_reset)["total"]
    start_of_day = max(float(remaining) + today_spent["total"], 0.0)
    allowance = start_of_day / days_left
    return {"remaining": max(float(remaining), 0.0), "reset": reset.isoformat(), "days_left": days_left,
            "allowance": round(allowance, 1), "spent_today": {k: round(v, 1) for k, v in today_spent.items()},
            "source": acct.get("source")}


def allowed(conn, kind: str, who: Optional[str] = None, now: Optional[datetime] = None,
            acct: Optional[Dict[str, Any]] = None) -> bool:
    """May one more `kind` call be made for this purpose right now?"""
    who = who or current_purpose()
    p = plan(conn, now=now, acct=acct)
    if p["remaining"] < cost(kind):
        return False
    spent, allowance = p["spent_today"], p["allowance"]
    total = spent.get("total", 0.0) + cost(kind)
    if who == SEND:
        return total <= allowance * SEND_X
    share = REPLACE_SHARE if who == REPLACE else PUBLISH_SHARE
    mine = spent.get(who, 0.0) + cost(kind)
    return mine <= allowance * share and total <= allowance * SPARE_UNTIL
