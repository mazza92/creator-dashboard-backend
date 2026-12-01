"""Atlas store: brand_eligibility, one row per brand, recomputed from pr_brands on a schedule.

Recompute is cheap (one pass over ~7k rows, no network) and idempotent, so the cron simply recomputes everything;
a brand whose row changed is right again within one run. Thanos joins this table (services.thanos.engine).
"""

from __future__ import annotations

import json
import os
from collections import Counter
from typing import Any, Dict, List, Optional

from psycopg2.extras import RealDictCursor, execute_values

from services.atlas.eligibility import HIDDEN, PITCHABLE, evaluate
from services.atlas.identity import duplicate_map

DDL = """
CREATE TABLE IF NOT EXISTS brand_eligibility (
    brand_id INTEGER PRIMARY KEY,
    level TEXT NOT NULL,
    reasons JSONB NOT NULL DEFAULT '[]'::jsonb,
    contact_kind TEXT,
    duplicate_of INTEGER,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""
_READY = False


# Enforced since the Dec 1 2026 shadow run (3,271 published: 3,127 pitchable, 80 hidden, 64 directory; after the
# rule fixes no brand that ever replied to a creator is excluded). ATLAS_ENFORCE=0 switches Thanos back to ignoring
# Atlas without a deploy of code.
ENFORCE_DEFAULT = True


def enforced() -> bool:
    """Whether Thanos obeys Atlas levels. ATLAS_ENFORCE=1/0 overrides ENFORCE_DEFAULT either way."""
    raw = os.getenv("ATLAS_ENFORCE", "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return ENFORCE_DEFAULT


def ensure_table(conn) -> None:
    global _READY
    if _READY:
        return
    cur = conn.cursor()
    cur.execute(DDL)
    cur.execute("CREATE INDEX IF NOT EXISTS brand_eligibility_level ON brand_eligibility (level)")
    conn.commit()
    _READY = True


_ROWS_SQL = """
    SELECT b.id, b.brand_name, b.website, b.category, b.description, b.hero_product, b.contact_email,
           b.email_status, b.email_bounce_count, b.status, b.logo_url,
           COALESCE(p.n, 0) AS pitches
    FROM pr_brands b
    LEFT JOIN (SELECT brand_id, COUNT(*) AS n FROM polly_timeline_events
               WHERE event_type = 'pitch_sent' AND brand_id IS NOT NULL GROUP BY brand_id) p ON p.brand_id = b.id
"""


def compute_all(rows: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """brand_id -> evaluate() result, duplicates resolved across the whole directory. Pure."""
    dups = duplicate_map(rows)
    return {int(r["id"]): evaluate(r, duplicate_of=dups.get(int(r["id"])), override=r.get("override"))
            for r in rows}


def _overrides(conn) -> Dict[int, str]:
    """Admin approve / reject from the brand-quality admin, when that table exists."""
    cur = conn.cursor()
    cur.execute("SELECT to_regclass('brand_quality_checks') IS NOT NULL")
    row = cur.fetchone()
    if not (row and (list(row.values())[0] if isinstance(row, dict) else row[0])):
        return {}
    cur.execute("SELECT brand_id, override FROM brand_quality_checks WHERE override IN ('approved', 'rejected')")
    out = {}
    for r in cur.fetchall():
        bid, ov = (r["brand_id"], r["override"]) if isinstance(r, dict) else (r[0], r[1])
        out[int(bid)] = ov
    return out


def recompute(conn) -> Dict[str, Any]:
    """Recompute every brand. Returns counts and how many levels changed."""
    ensure_table(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(_ROWS_SQL)
    except Exception:  # polly_timeline_events missing (fresh DB): no pitch counts
        conn.rollback()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(_ROWS_SQL.split("LEFT JOIN")[0].replace("COALESCE(p.n, 0)", "0"))
    rows = [dict(r) for r in cur.fetchall()]
    overrides = _overrides(conn)
    for r in rows:
        r["override"] = overrides.get(int(r["id"]))
    results = compute_all(rows)
    cur.execute("SELECT brand_id, level FROM brand_eligibility")
    before = {int(r["brand_id"]): r["level"] for r in cur.fetchall()}
    changed = sum(1 for bid, res in results.items() if before.get(bid) != res["level"])
    values = [(bid, res["level"], json.dumps(res["reasons"]), res["contact_kind"], res["duplicate_of"])
              for bid, res in results.items()]
    execute_values(cur, """
        INSERT INTO brand_eligibility (brand_id, level, reasons, contact_kind, duplicate_of)
        VALUES %s
        ON CONFLICT (brand_id) DO UPDATE SET
            changed_at = CASE WHEN brand_eligibility.level <> EXCLUDED.level THEN NOW()
                              ELSE brand_eligibility.changed_at END,
            level = EXCLUDED.level, reasons = EXCLUDED.reasons, contact_kind = EXCLUDED.contact_kind,
            duplicate_of = EXCLUDED.duplicate_of, computed_at = NOW()
    """, values, template="(%s, %s, %s::jsonb, %s, %s)", page_size=1000)
    gone = [bid for bid in before if bid not in results]
    if gone:
        cur.execute("DELETE FROM brand_eligibility WHERE brand_id = ANY(%s)", (gone,))
    conn.commit()
    levels = Counter(r["level"] for r in results.values())
    return {"brands": len(results), "changed": changed, "levels": dict(levels)}


def summary(conn, examples: int = 5) -> Dict[str, Any]:
    """Published brands by level, contact kind and top reasons, for the admin."""
    ensure_table(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""
        SELECT e.level, e.contact_kind, e.reasons, e.duplicate_of, b.id, b.brand_name, b.contact_email
        FROM brand_eligibility e JOIN pr_brands b ON b.id = e.brand_id
        WHERE COALESCE(b.status, 'published') = 'published'
    """)
    rows = cur.fetchall()
    levels, kinds, reasons = Counter(), Counter(), Counter()
    samples: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        levels[r["level"]] += 1
        kinds[r["contact_kind"] or "?"] += 1
        for why in r["reasons"] or []:
            key = why.split(":")[0] if why.startswith(("unsafe", "duplicate")) else why
            key = "duplicate" if key.startswith("duplicate") else key
            reasons[key] += 1
            bucket = samples.setdefault(key, [])
            if len(bucket) < examples:
                bucket.append({"id": r["id"], "brand": r["brand_name"], "email": r["contact_email"]})
    cur.execute("SELECT MAX(computed_at) AS at FROM brand_eligibility")
    at = (cur.fetchone() or {}).get("at")
    publishing = _publish_decisions(cur)
    return {
        "published": len(rows),
        "levels": dict(levels),
        "contact_kinds": dict(kinds),
        "top_reasons": [{"reason": k, "brands": n, "examples": samples.get(k, [])} for k, n in reasons.most_common(15)],
        "computed_at": at.isoformat() if at else None,
        "enforced": enforced(),
        "publishing": publishing,
    }


def _publish_decisions(cur) -> Dict[str, Any]:
    """Autopublish decisions per source and mode (services.brand_autopublish), with sample brands to review."""
    cur.execute("SELECT to_regclass('atlas_publish_decisions') IS NOT NULL AS ok")
    if not (cur.fetchone() or {}).get("ok"):
        return {}
    cur.execute("""
        SELECT d.source, d.mode, d.would_publish, COUNT(*) AS n,
               (ARRAY_AGG(jsonb_build_object('id', b.id, 'brand', b.brand_name, 'missing', d.missing)
                          ORDER BY d.decided_at DESC))[1:5] AS examples
        FROM atlas_publish_decisions d JOIN pr_brands b ON b.id = d.brand_id
        WHERE b.status = 'draft'
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3 DESC
    """)
    out: Dict[str, Any] = {}
    for r in cur.fetchall():
        key = f"{r['source']}:{r['mode']}"
        out.setdefault(key, {})["would_publish" if r["would_publish"] else "waiting"] = {
            "brands": r["n"], "examples": r["examples"]}
    return out


def level_of(conn, brand_id: int) -> Optional[Dict[str, Any]]:
    ensure_table(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM brand_eligibility WHERE brand_id = %s", (int(brand_id),))
    row = cur.fetchone()
    return dict(row) if row else None


__all__ = ["DDL", "HIDDEN", "PITCHABLE", "compute_all", "enforced", "ensure_table", "level_of", "recompute",
           "summary"]
