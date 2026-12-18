"""Atlas intake: the one way a new brand observation enters the directory (POST /api/atlas/intake).

Why (Dec 2026 VPS audit): Hermes' Meta scan wrote drafts straight into Postgres with a DATABASE_URL, from a
checkout 423 commits behind main, so none of Atlas' identity, contact or provenance rules applied to it. Sources
now post what they observed; Atlas decides what is stored:
1. validate and normalize (name, site key, inbox kind; junk inboxes are dropped, never stored)
2. identity: services.atlas.identity.find_existing (site key, TikTok handle, core name)
3. known brand -> record the observation and fill BLANK fields only (never overwrite: weaker evidence never
   replaces what's there); new brand -> insert a draft (status 'draft', email 'unverified', verified_contact false)
4. every observation is kept in brand_sources with its source, reference and idempotency key; a retry with the
   same key returns the first answer and writes nothing
Publishing stays with services.brand_autopublish (Atlas rules); intake never publishes.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from services.atlas import contacts as C
from services.atlas.identity import find_existing, site_key

SOURCES = ("meta_ads_library", "tiktok_radar", "curated", "awin", "csv", "admin", "apify", "hermes", "discovered",
           "creator_request", "shopify")
MAX_BATCH = 100
FILL_BLANKS = ("website", "description", "instagram_handle", "tiktok_handle", "hero_product", "logo_url",
               "category")

DDL = """
CREATE TABLE IF NOT EXISTS brand_sources (
    id SERIAL PRIMARY KEY,
    brand_id INTEGER,
    source TEXT NOT NULL,
    source_ref TEXT,
    idempotency_key TEXT UNIQUE,
    outcome TEXT NOT NULL,
    observed JSONB NOT NULL DEFAULT '{}'::jsonb,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS brand_sources_brand ON brand_sources (brand_id);
"""


def ensure_table(conn) -> None:
    from services.db_ddl import ensure_columns
    cur = conn.cursor()
    cur.execute(DDL)
    ensure_columns(cur, "ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS web_rank INTEGER")
    conn.commit()


def _clean(value: Any, limit: int = 500) -> Optional[str]:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit] or None


def _handle(value: Any) -> Optional[str]:
    text = str(value or "").strip().lstrip("@").split("/")[-1].split("?")[0]
    return text[:100] or None


def validate(item: Dict[str, Any], source: str) -> Dict[str, Any]:
    """Normalized observation, or {'error': ...}. Pure."""
    if source not in SOURCES:
        return {"error": f"unknown source '{source}'"}
    name = _clean(item.get("brand_name") or item.get("name"), 200)
    if not name:
        return {"error": "brand_name is required"}
    website = _clean(item.get("website"), 500)
    if website and not site_key(website) and "." not in website:
        website = None
    email = (_clean(item.get("contact_email"), 200) or "").lower() or None
    kind, why = C.classify(email)
    dropped = None
    if kind == C.JUNK:
        dropped, email = {"email": email, "why": why}, None
    return {
        "brand_name": name, "website": website, "contact_email": email, "contact_kind": C.classify(email)[0],
        "dropped_email": dropped,
        "description": _clean(item.get("description"), 2000), "hero_product": _clean(item.get("hero_product"), 200),
        "instagram_handle": _handle(item.get("instagram_handle")), "tiktok_handle": _handle(item.get("tiktok_handle")),
        # Facebook / Instagram image links expire within weeks: never store one as a logo (Dec 2026).
        "logo_url": None if any(h in (item.get("logo_url") or "") for h in ("fbcdn.net", "cdninstagram.com"))
        else _clean(item.get("logo_url"), 1000), "category": (_clean(item.get("category"), 50) or "").lower() or None,
        "source_ref": _clean(item.get("source_ref") or item.get("source_url") or website, 500),
        "idempotency_key": _clean(item.get("idempotency_key"), 200),
        # Where the brand sells (pr_brands.regions labels) and its Tranco rank, when the source knows them.
        "regions": _regions(item.get("regions")), "web_rank": _rank(item.get("web_rank")),
    }


def _regions(value: Any) -> Optional[List[str]]:
    if not isinstance(value, (list, tuple)):
        return None
    out = [_clean(v, 40) for v in value if _clean(v, 40)]
    return out or None


def _rank(value: Any) -> Optional[int]:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _seen(cur, key: Optional[str]) -> Optional[Dict[str, Any]]:
    if not key:
        return None
    cur.execute("SELECT brand_id, outcome FROM brand_sources WHERE idempotency_key = %s", (key,))
    row = cur.fetchone()
    if not row:
        return None
    bid, outcome = (row["brand_id"], row["outcome"]) if isinstance(row, dict) else (row[0], row[1])
    return {"brand_id": bid, "outcome": "replayed", "first_outcome": outcome}


def _slug(cur, name: str) -> str:
    from services.brand_db_writer import create_slug
    slug = create_slug(name)
    cur.execute("SELECT 1 FROM pr_brands WHERE slug = %s", (slug,))
    return f"{slug}-{int(time.time() * 1000) % 10_000_000}" if cur.fetchone() else slug


def _note(item: Dict[str, Any], raw: Dict[str, Any], source: str) -> str:
    if source == "meta_ads_library":
        from services.brand_db_writer import build_outreach_note
        return build_outreach_note(raw, batch_date=datetime.now(timezone.utc).date().isoformat())
    return f"[ATLAS_INTAKE] source={source} {datetime.now(timezone.utc).date().isoformat()}"


def _insert(cur, item: Dict[str, Any], raw: Dict[str, Any], source: str) -> int:
    record = {
        "brand_name": item["brand_name"], "slug": _slug(cur, item["brand_name"]), "website": item["website"],
        "description": item["description"], "contact_email": item["contact_email"],
        "email_status": "unverified" if item["contact_email"] else None,
        "instagram_handle": item["instagram_handle"], "tiktok_handle": item["tiktok_handle"],
        "hero_product": item["hero_product"], "logo_url": item["logo_url"], "category": item["category"],
        "status": "draft", "source": source, "source_url": item["source_ref"],
        "discovered_at": datetime.now(timezone.utc), "verified_contact": False, "accepting_pr": True,
        "micro_friendly": bool(raw.get("micro_friendly")), "notes": _note(item, raw, source),
        "web_rank": item.get("web_rank"),
    }
    if item.get("regions"):
        from psycopg2.extras import Json
        record["regions"] = Json(item["regions"])
    cols = [k for k, v in record.items() if v is not None]
    cur.execute(f"""INSERT INTO pr_brands ({', '.join(cols)}, created_at, updated_at)
                    VALUES ({', '.join(['%s'] * len(cols))}, NOW(), NOW()) RETURNING id""",
                [record[c] for c in cols])
    row = cur.fetchone()
    return int(row["id"] if isinstance(row, dict) else row[0])


def _fill_blanks(cur, brand_id: int, item: Dict[str, Any]) -> List[str]:
    """Fill only empty columns. The contact is filled only when the brand has none."""
    cols = [c for c in FILL_BLANKS if item.get(c)]
    filled: List[str] = []
    for col in cols:
        cur.execute(f"UPDATE pr_brands SET {col} = %s, updated_at = NOW() WHERE id = %s "
                    f"AND NULLIF(TRIM(COALESCE({col}::text, '')), '') IS NULL", (item[col], brand_id))
        if cur.rowcount:
            filled.append(col)
    if item.get("contact_email"):
        cur.execute("""UPDATE pr_brands SET contact_email = %s, email_status = 'unverified', verified_contact = FALSE,
                           updated_at = NOW()
                       WHERE id = %s AND NULLIF(TRIM(COALESCE(contact_email, '')), '') IS NULL""",
                    (item["contact_email"], brand_id))
        if cur.rowcount:
            filled.append("contact_email")
    return filled


def _ad_signal(conn, brand_id: int, raw: Dict[str, Any]) -> None:
    """Live ads seen while discovering (services.meta_ads_signal). Optional and separate: the brand is already
    committed, so whatever happens here (its DDL commits, an error) can't lose it."""
    try:
        from services.meta_ads_signal import save_from_scrape
        save_from_scrape(conn, brand_id, raw)
        conn.commit()
    except Exception as err:  # noqa: BLE001
        print(f"[Atlas intake] ad signal skipped for {brand_id}: {err}")
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass


def submit(conn, raw: Dict[str, Any], source: str) -> Dict[str, Any]:
    """One observation -> {'brand_id', 'outcome': created|matched|replayed|rejected, ...}."""
    item = validate(raw, source)
    if item.get("error"):
        return {"outcome": "rejected", "error": item["error"], "brand_name": raw.get("brand_name")}
    cur = conn.cursor()
    seen = _seen(cur, item["idempotency_key"])
    if seen:
        return seen
    existing = find_existing(conn, item["brand_name"], item["website"], item["tiktok_handle"])
    filled: List[str] = []
    cur.execute("SAVEPOINT atlas_intake")
    try:
        if existing:
            brand_id, outcome = existing, "matched"
            filled = _fill_blanks(cur, brand_id, item)
        else:
            brand_id, outcome = _insert(cur, item, raw, source), "created"
        observed = {k: v for k, v in item.items() if v and k != "idempotency_key"}
        if filled:
            observed["filled"] = filled
        cur.execute("""INSERT INTO brand_sources (brand_id, source, source_ref, idempotency_key, outcome, observed)
                       VALUES (%s, %s, %s, %s, %s, %s::jsonb)""",
                    (brand_id, source, item["source_ref"], item["idempotency_key"], outcome,
                     json.dumps(observed, default=str)))
        cur.execute("RELEASE SAVEPOINT atlas_intake")
        conn.commit()  # the brand and its observation are stored before anything optional runs
    except Exception as err:  # noqa: BLE001
        try:
            cur.execute("ROLLBACK TO SAVEPOINT atlas_intake")
        except Exception:  # noqa: BLE001  the transaction already ended (nested commit): reject this brand, go on
            conn.rollback()
        return {"outcome": "rejected", "error": f"{type(err).__name__}: {err}"[:300], "brand_name": item["brand_name"]}
    if outcome == "created" and source == "meta_ads_library":
        _ad_signal(conn, brand_id, raw)
    out = {"brand_id": brand_id, "outcome": outcome, "brand_name": item["brand_name"]}
    if filled:
        out["filled"] = filled
    if item.get("dropped_email"):
        out["dropped_email"] = item["dropped_email"]["why"]
    return out


def submit_batch(conn, items: List[Dict[str, Any]], source: str) -> Dict[str, Any]:
    ensure_table(conn)
    if source == "meta_ads_library":
        # meta_ads_signal.ensure_table commits on a cold instance. Run it here, before any per-brand savepoint:
        # a commit inside submit() ends the transaction and drops the "atlas_intake" savepoint (500 on intake).
        from services.meta_ads_signal import ensure_table as ensure_signal_table
        ensure_signal_table(conn)
    results = []
    for it in items[:MAX_BATCH]:
        results.append(submit(conn, it if isinstance(it, dict) else {}, source))
        conn.commit()  # one brand at a time: a later failure never undoes an earlier brand
    counts: Dict[str, int] = {}
    for r in results:
        counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
    return {"results": results, "counts": counts, "truncated": max(len(items) - MAX_BATCH, 0)}


def known_sites(conn) -> List[str]:
    """Every brand's site key, so a scraper can skip brands we already have before spending on them."""
    cur = conn.cursor()
    cur.execute("SELECT website FROM pr_brands WHERE NULLIF(TRIM(website), '') IS NOT NULL")
    keys = {site_key(r["website"] if isinstance(r, dict) else r[0]) for r in cur.fetchall()}
    return sorted(k for k in keys if k)
