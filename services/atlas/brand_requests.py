"""Brands creators ask for that we don't have ("I want Ksecret").

Dec 2026: Polly could only answer "paste their email". Now:
1. record()   Polly's search_directory misses a brand: the request is saved (one per creator and brand).
2. process()  the daily brand job looks for each requested brand: website and best inbox (its own site first, then
              Hunter inside the "publish" budget), sends it through Atlas intake (source creator_request, so
              duplicates match the brand we already have), verifies the inbox, and lets autopublish put it live
              once Atlas passes it.
3. notify()   when the brand is published, Polly tells every creator who asked, with a Pitch chip.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from psycopg2.extras import RealDictCursor

SOURCE = "creator_request"
PER_RUN = 8
RETRY_AFTER = timedelta(days=14)

DDL = """
CREATE TABLE IF NOT EXISTS brand_requests (
    id SERIAL PRIMARY KEY,
    creator_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    normalized TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | added | not_found
    brand_id INTEGER,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    tried_at TIMESTAMPTZ,
    notified_at TIMESTAMPTZ,
    UNIQUE (creator_id, normalized)
)
"""


def normalize(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def ensure_table(conn) -> None:
    conn.cursor().execute(DDL)
    conn.commit()


def record(conn, creator_id: int, name: str) -> Dict[str, Any]:
    """{'requested': True, 'others': n creators who asked too} or {'requested': False} for junk input."""
    clean = re.sub(r"\s+", " ", str(name or "")).strip()[:80]
    key = normalize(clean)
    if len(key) < 2 or not creator_id:
        return {"requested": False}
    ensure_table(conn)
    cur = conn.cursor()
    cur.execute("""INSERT INTO brand_requests (creator_id, name, normalized) VALUES (%s, %s, %s)
                   ON CONFLICT (creator_id, normalized) DO UPDATE SET requested_at = NOW(),
                       status = CASE WHEN brand_requests.status = 'not_found' THEN 'pending'
                                     ELSE brand_requests.status END""",
                (int(creator_id), clean, key))
    cur.execute("SELECT COUNT(*) FROM brand_requests WHERE normalized = %s AND creator_id <> %s", (key, int(creator_id)))
    row = cur.fetchone()
    conn.commit()
    others = int(row[0] if row and not isinstance(row, dict) else (row or {}).get("count") or 0)
    return {"requested": True, "others": others}


def _due(conn, limit: int, now: datetime) -> List[Dict[str, Any]]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT normalized, MIN(name) AS name, COUNT(*) AS asks
                   FROM brand_requests
                   WHERE status = 'pending' OR (status = 'not_found' AND tried_at < %s)
                   GROUP BY normalized ORDER BY COUNT(*) DESC, MIN(requested_at) LIMIT %s""",
                (now - RETRY_AFTER, limit))
    return [dict(r) for r in cur.fetchall()]


def _mark(conn, key: str, status: str, brand_id: Optional[int]) -> None:
    conn.cursor().execute("""UPDATE brand_requests SET status = %s, brand_id = COALESCE(%s, brand_id), tried_at = NOW()
                             WHERE normalized = %s AND status <> 'added'""", (status, brand_id, key))
    conn.commit()


def _locate(conn, name: str) -> Dict[str, str]:
    """{'website', 'email'}: Hunter finds the company's domain (budgeted), then its own site's inbox first."""
    from services.contact_repair import _spend
    from services.radar_contact import hunter_lookup, website_email

    if not _spend(conn, "request_company"):
        return {}
    domain, hunter_email, _rank = hunter_lookup(company=name)
    if not domain:
        return {}
    return {"website": f"https://{domain}", "email": website_email(domain) or hunter_email or ""}


def process(conn, limit: int = PER_RUN, now: Optional[datetime] = None, locate: Optional[Callable] = None,
            submit_fn: Optional[Callable] = None, verify_fn: Optional[Callable] = None) -> Dict[str, Any]:
    """Look for requested brands. Runs inside the daily brand job, billed to the Hunter "publish" purpose."""
    from services.atlas import budget
    from services.atlas.identity import find_existing

    now = now or datetime.now(timezone.utc)
    ensure_table(conn)
    out = {"checked": 0, "already_had": 0, "added": 0, "not_found": 0, "no_budget": 0}
    with budget.purpose(budget.PUBLISH):
        for req in _due(conn, limit, now):
            out["checked"] += 1
            existing = find_existing(conn, req["name"], "", "")
            if existing:
                _mark(conn, req["normalized"], "added", int(existing))
                out["already_had"] += 1
                continue
            found = (locate or _locate)(conn, req["name"])
            if found is None or found == {} and not budget.allowed(conn, "domain_search"):
                out["no_budget"] += 1
                break
            if not found.get("website"):
                _mark(conn, req["normalized"], "not_found", None)
                out["not_found"] += 1
                continue
            if submit_fn is None:
                from services.atlas.intake import submit as submit_fn
            res = submit_fn(conn, {"brand_name": req["name"], "website": found["website"],
                                   "contact_email": found.get("email") or None,
                                   "source_ref": f"request:{req['normalized']}"}, SOURCE)
            brand_id = res.get("brand_id")
            if not brand_id:
                _mark(conn, req["normalized"], "not_found", None)
                out["not_found"] += 1
                continue
            _mark(conn, req["normalized"], "added", int(brand_id))
            out["added"] += 1
            if found.get("email") and res.get("outcome") == "created":
                try:
                    (verify_fn or _verify)(conn, int(brand_id))
                except Exception as err:  # noqa: BLE001
                    print(f"[brand_requests] verify skipped for {brand_id}: {err}")
                    conn.rollback()
    return out


def _verify(conn, brand_id: int) -> None:
    from services.brand_autopublish import _DRAFT_COLS, _verify_inbox
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(f"SELECT {_DRAFT_COLS} FROM pr_brands b WHERE id = %s", (brand_id,))
    row = cur.fetchone()
    if row:
        _verify_inbox(conn, dict(row))


def notify(conn, post_fn: Optional[Callable] = None) -> int:
    """Tell each creator who asked, once the brand is live in the directory."""
    ensure_table(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT r.id, r.creator_id, r.name, b.id AS brand_id, b.brand_name
                   FROM brand_requests r JOIN pr_brands b ON b.id = r.brand_id
                   WHERE r.status = 'added' AND r.notified_at IS NULL AND b.status = 'published'
                   LIMIT 100""")
    rows = [dict(r) for r in cur.fetchall()]
    if post_fn is None:
        from services.polly_autopilot import post_thread_note as post_fn
    sent = 0
    for r in rows:
        name = r["brand_name"] or r["name"]
        text = (f"Good news: **{name}**, the brand you asked for, is in the directory now. "
                f"Want me to write your pitch?")
        chips = [{"id": "pitch_requested", "label": f"Pitch {name}", "action": "generate_pitch",
                  "brand_id": r["brand_id"], "brand_name": name}]
        try:
            post_fn(conn, r["creator_id"], text, chips, dedupe_key=f"brand_request:{r['brand_id']}",
                    within=timedelta(days=30))
        except Exception as err:  # noqa: BLE001
            print(f"[brand_requests] note skipped for creator {r['creator_id']}: {err}")
            conn.rollback()
            continue
        conn.cursor().execute("UPDATE brand_requests SET notified_at = NOW() WHERE id = %s", (r["id"],))
        conn.commit()
        sent += 1
    return sent


def summary(conn) -> Dict[str, Any]:
    """For the control room: requests by status, and the most asked-for brands still missing."""
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT to_regclass('brand_requests') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return {"counts": {}, "open": []}
    cur.execute("SELECT status, COUNT(DISTINCT normalized) AS n FROM brand_requests GROUP BY 1")
    counts = {r["status"]: int(r["n"]) for r in cur.fetchall()}
    cur.execute("""SELECT MIN(name) AS name, status, COUNT(*) AS asks, MAX(requested_at) AS last_asked,
                          MAX(brand_id) AS brand_id
                   FROM brand_requests GROUP BY normalized, status
                   ORDER BY (status = 'added'), COUNT(*) DESC, MAX(requested_at) DESC LIMIT 30""")
    return {"counts": counts, "open": [dict(r) for r in cur.fetchall()]}
