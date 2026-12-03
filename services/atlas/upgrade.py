"""Atlas contact upgrade: give support@-only brands a creator or marketing inbox.

Dec 3 2026, 120 days of pitches by contact kind: marketing 2.52% replies, creator/partnerships 2.10%, support 1.52%,
generic 1.32%, named person 1.23%, PR 1.02%. Support inboxes do answer, so they stay pitchable (no downgrade), but a
marketing or creator inbox on the same domain answers more often. This upgrades a few brands at a time:

- only pitchable brands whose contact is a support inbox, most pitched first, each tried at most once a month
- Hunter's domain search for the domain, keeping only creator / marketing inboxes (the two kinds that beat support)
- the first one Hunter verifies as sendable replaces the contact (logged in brand_contact_repairs); else nothing changes
- every Hunter call is billed to the Atlas "replace" purpose, so it only uses spare credits after creator sends
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from psycopg2.extras import RealDictCursor

from services.atlas import contacts as C

UPGRADE_KINDS = (C.CREATOR, C.MARKETING)
RETRY = timedelta(days=30)
PER_RUN = 1  # the hourly Atlas cron calls this: about 24 brands a day at most, fewer when the budget says no
REASON = "atlas_upgrade_support"

DDL = """
CREATE TABLE IF NOT EXISTS atlas_contact_upgrades (
    brand_id INTEGER PRIMARY KEY,
    tried_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    outcome TEXT NOT NULL,
    old_email TEXT,
    new_email TEXT
)
"""


def _due(conn, limit: int, now: datetime) -> List[Dict[str, Any]]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""
        SELECT b.id, b.brand_name, b.website, b.contact_email
        FROM brand_eligibility e
        JOIN pr_brands b ON b.id = e.brand_id
        LEFT JOIN atlas_contact_upgrades u ON u.brand_id = b.id
        LEFT JOIN (SELECT brand_id, COUNT(*) AS n FROM polly_timeline_events
                   WHERE event_type = 'pitch_sent' AND occurred_at > NOW() - INTERVAL '60 days'
                   GROUP BY brand_id) p ON p.brand_id = b.id
        WHERE e.level = 'pitchable' AND e.contact_kind = %s
          AND NULLIF(TRIM(b.website), '') IS NOT NULL
          AND (u.tried_at IS NULL OR u.tried_at < %s)
        ORDER BY COALESCE(p.n, 0) DESC, b.id
        LIMIT %s""", (C.SUPPORT, now - RETRY, limit))
    return [dict(r) for r in cur.fetchall()]


def _record(conn, brand_id: int, outcome: str, old: Optional[str], new: Optional[str]) -> None:
    conn.cursor().execute("""
        INSERT INTO atlas_contact_upgrades (brand_id, tried_at, outcome, old_email, new_email)
        VALUES (%s, NOW(), %s, %s, %s)
        ON CONFLICT (brand_id) DO UPDATE SET tried_at = NOW(), outcome = EXCLUDED.outcome,
            old_email = EXCLUDED.old_email, new_email = EXCLUDED.new_email""",
        (brand_id, outcome, old, new))
    conn.commit()


def upgrade_one(conn, brand: Dict[str, Any], http: Optional[Callable] = None) -> str:
    """'upgraded' | 'none_better' | 'no_budget'. Hunter calls and the contact swap go through contact_repair."""
    from services import contact_repair as cr
    from services.atlas import budget

    old = (brand.get("contact_email") or "").strip().lower() or None
    domain = cr.domain_of(brand.get("website")) or cr.domain_of((old or "@").split("@")[1])
    if not budget.allowed(conn, "domain_search"):
        return "no_budget"
    exclude = [e for e in [old, *cr.known_bad(conn, int(brand["id"]))] if e]
    candidates = cr.hunter_alternatives(conn, domain, exclude, http=http)
    better = [c for c in candidates if C.classify(c["email"])[0] in UPGRADE_KINDS]
    for cand in better[:cr.MAX_CANDIDATES]:
        status = cr.hunter_verify(conn, cand["email"], http=http)
        if status in ("valid", "catch-all"):
            cr._swap(conn, int(brand["id"]), old, cand["email"], status, REASON, None)
            _record(conn, int(brand["id"]), "upgraded", old, cand["email"])
            return "upgraded"
        if status is None:  # out of budget or Hunter down: try again next run
            return "no_budget"
    _record(conn, int(brand["id"]), "none_better", old, None)
    return "none_better"


def run(conn, limit: int = PER_RUN, now: Optional[datetime] = None, http: Optional[Callable] = None) -> Dict[str, Any]:
    from services.atlas import budget

    now = now or datetime.now(timezone.utc)
    conn.cursor().execute(DDL)
    conn.commit()
    out: Dict[str, Any] = {"tried": 0, "upgraded": 0, "none_better": 0, "no_budget": 0}
    with budget.purpose(budget.REPLACE):
        for brand in _due(conn, limit, now):
            result = upgrade_one(conn, brand, http=http)
            out[result] += 1
            if result == "no_budget":
                break
            out["tried"] += 1
    return out


def stats(conn) -> Dict[str, Any]:
    """For the brand control room: how many support-only brands are left, how many were upgraded."""
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT to_regclass('atlas_contact_upgrades') IS NOT NULL AS ok")
    done: Dict[str, int] = {}
    if cur.fetchone()["ok"]:
        cur.execute("SELECT outcome, COUNT(*) AS n FROM atlas_contact_upgrades GROUP BY outcome")
        done = {r["outcome"]: int(r["n"]) for r in cur.fetchall()}
    cur.execute("SELECT COUNT(*) AS n FROM brand_eligibility WHERE level = 'pitchable' AND contact_kind = %s",
                (C.SUPPORT,))
    return {"support_only_left": int(cur.fetchone()["n"]), "upgraded": done.get("upgraded", 0),
            "none_better": done.get("none_better", 0)}
