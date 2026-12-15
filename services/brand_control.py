"""Brand control room: one read of how the brand systems are doing, for the admin.

The path a brand takes, and what each step owns:
  sources (Hermes Meta Ads intake, TikTok Radar, gig scan, curated, Awin)  ->  Atlas (one record, level + reasons,
  contact kind)  ->  autopublish (Meta live, curated/Awin shadow)  ->  Thanos (who gets pitched)  ->  pitches, kit
  opens, replies.  Hunter credits are paced across all of it by services.atlas.budget.

overview()  status per system (ok / warn / down + why), the funnel, contacts, sources by day, Hunter budget, alerts
review()    what needs an admin decision: curated "would publish", brand leads, duplicates, brands hidden as unsafe
history()   one brand's whole story: where it came from, Atlas, publishing, contact changes, pitches and replies
decide()    approve (publish + Atlas override) or reject (Atlas hides it) a brand from the review queue
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from psycopg2.extras import RealDictCursor

OK, WARN, DOWN = "ok", "warn", "down"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _cur(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def _has(cur, table: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (table,))
    return bool(cur.fetchone()["ok"])


def _age_hours(at: Optional[datetime], now: datetime) -> Optional[float]:
    if not at:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return round((now - at).total_seconds() / 3600, 1)


def status_for(age_hours: Optional[float], warn_after: float, down_after: float) -> str:
    """ok / warn / down from how long ago a system last did something. Pure."""
    if age_hours is None or age_hours > down_after:
        return DOWN
    return WARN if age_hours > warn_after else OK


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------

def _sources(cur, now: datetime) -> Dict[str, Any]:
    out: Dict[str, Any] = {"last_at": None, "by_source": [], "by_day": [], "gigs_24h": 0, "radar_24h": 0}
    if _has(cur, "brand_sources"):
        cur.execute("""SELECT source, outcome, COUNT(*) AS n, MAX(received_at) AS last_at FROM brand_sources
                       WHERE received_at > %s GROUP BY 1, 2 ORDER BY 1, 2""", (now - timedelta(days=7),))
        out["by_source"] = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT received_at::date AS day, outcome, COUNT(*) AS n FROM brand_sources
                       WHERE received_at > %s GROUP BY 1, 2 ORDER BY 1""", (now - timedelta(days=7),))
        out["by_day"] = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT MAX(received_at) AS at FROM brand_sources")
        out["last_at"] = cur.fetchone()["at"]
    if _has(cur, "opportunities"):
        cur.execute("SELECT COUNT(*) AS n, MAX(created_at) AS at FROM opportunities WHERE created_at > %s",
                    (now - timedelta(hours=24),))
        row = cur.fetchone()
        out["gigs_24h"], out["gigs_last_at"] = int(row["n"]), row["at"]
    cur.execute("""SELECT COUNT(*) AS n FROM pr_brands WHERE source = 'tiktok_radar' AND created_at > %s""",
                (now - timedelta(hours=24),))
    out["radar_24h"] = int(cur.fetchone()["n"])
    return out


def _atlas(cur) -> Dict[str, Any]:
    out: Dict[str, Any] = {"last_at": None, "levels": {}, "contacts": {}, "duplicates": 0}
    if not _has(cur, "brand_eligibility"):
        return out
    cur.execute("SELECT level, COUNT(*) AS n, MAX(computed_at) AS at FROM brand_eligibility GROUP BY level")
    rows = cur.fetchall()
    out["levels"] = {r["level"]: int(r["n"]) for r in rows}
    out["last_at"] = max((r["at"] for r in rows if r["at"]), default=None)
    cur.execute("""SELECT contact_kind, COUNT(*) AS n FROM brand_eligibility WHERE level = 'pitchable'
                   GROUP BY 1 ORDER BY 2 DESC""")
    out["contacts"] = {r["contact_kind"] or "missing": int(r["n"]) for r in cur.fetchall()}
    cur.execute("SELECT COUNT(*) AS n FROM brand_eligibility WHERE duplicate_of IS NOT NULL")
    out["duplicates"] = int(cur.fetchone()["n"])
    cur.execute("""SELECT r AS reason, COUNT(*) AS n FROM brand_eligibility, jsonb_array_elements_text(reasons) r
                   WHERE level <> 'pitchable' GROUP BY 1 ORDER BY 2 DESC LIMIT 6""")
    out["top_reasons"] = [dict(r) for r in cur.fetchall()]
    return out


def _publishing(cur, now: datetime) -> Dict[str, Any]:
    out: Dict[str, Any] = {"last_at": None, "decisions": [], "waiting_reasons": [], "drafts": {}}
    cur.execute("""SELECT source, COUNT(*) AS n FROM pr_brands WHERE status = 'draft'
                   AND source IN ('meta_ads_library', 'curated', 'awin', 'tiktok_radar') GROUP BY 1""")
    out["drafts"] = {r["source"]: int(r["n"]) for r in cur.fetchall()}
    cur.execute("""SELECT 1 FROM information_schema.columns WHERE table_name = 'pr_brands'
                   AND column_name = 'published_at'""")
    if cur.fetchone():
        cur.execute("""SELECT published_at::date AS day, source, COUNT(*) AS n FROM pr_brands
                       WHERE status = 'published' AND published_at > %s GROUP BY 1, 2 ORDER BY 1 DESC, 2""",
                    (now - timedelta(days=7),))
        out["published_by_day"] = [dict(r) for r in cur.fetchall()]
        today = now.date()
        out["published_today"] = {}
        for r in out["published_by_day"]:
            if r["day"] == today:
                out["published_today"][r["source"]] = int(r["n"])
    if not _has(cur, "atlas_publish_decisions"):
        return out
    cur.execute("""SELECT source, mode, would_publish, COUNT(*) AS n, MAX(decided_at) AS at
                   FROM atlas_publish_decisions GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""")
    rows = [dict(r) for r in cur.fetchall()]
    out["decisions"] = rows
    out["last_at"] = max((r["at"] for r in rows if r["at"]), default=None)
    cur.execute("""SELECT split_part(m, ':', 1) AS reason, COUNT(*) AS n
                   FROM atlas_publish_decisions, jsonb_array_elements_text(missing) m
                   WHERE NOT would_publish GROUP BY 1 ORDER BY 2 DESC LIMIT 6""")
    out["waiting_reasons"] = [dict(r) for r in cur.fetchall()]
    return out


def _thanos(cur, now: datetime) -> Dict[str, Any]:
    out: Dict[str, Any] = {"last_sent_at": None}
    cur.execute("""SELECT COUNT(*) FILTER (WHERE status = 'sent' AND sent_at > %s) AS sent_24h,
                          COUNT(*) FILTER (WHERE status = 'approved' AND COALESCE(error, '') <> ''
                                           AND created_at > %s) AS held_24h,
                          MAX(sent_at) AS last_sent_at
                   FROM polly_autopilot_queue""", (now - timedelta(hours=24), now - timedelta(hours=24)))
    out.update(dict(cur.fetchone()))
    cur.execute("""SELECT COUNT(*) FILTER (WHERE event_type = 'pitch_sent') AS pitches,
                          COUNT(DISTINCT brand_id) FILTER (WHERE event_type = 'pitch_sent') AS brands,
                          COUNT(DISTINCT creator_id) FILTER (WHERE event_type = 'pitch_sent') AS creators,
                          COUNT(DISTINCT (creator_id, brand_id)) FILTER (WHERE event_type = 'portfolio_viewed') AS kit_opens,
                          COUNT(DISTINCT (creator_id, brand_id)) FILTER (WHERE event_type LIKE 'brand_replied%%') AS replies,
                          COUNT(DISTINCT (creator_id, brand_id))
                              FILTER (WHERE event_type = 'brand_replied_interested') AS interested
                   FROM polly_timeline_events WHERE occurred_at > %s""", (now - timedelta(days=7),))
    out["week"] = dict(cur.fetchone())
    return out


def _budget(conn) -> Dict[str, Any]:
    try:
        from services.atlas import budget
        return budget.plan(conn)
    except Exception as err:  # noqa: BLE001
        conn.rollback()
        return {"error": str(err)[:200]}


def _leads(cur) -> List[Dict[str, Any]]:
    if not _has(cur, "brand_outreach_tracking"):
        return []
    cur.execute("""SELECT t.brand_id, b.brand_name, t.stage, t.pipeline, t.next_action, t.next_action_at,
                          t.last_response_at, t.contact_email, t.intent
                   FROM brand_outreach_tracking t JOIN pr_brands b ON b.id = t.brand_id
                   WHERE t.stage IN ('interested', 'meeting') AND COALESCE(t.pipeline, '') <> 'legacy'
                   ORDER BY t.last_response_at DESC NULLS LAST LIMIT 30""")
    return [dict(r) for r in cur.fetchall()]


def alerts(data: Dict[str, Any]) -> List[Dict[str, str]]:
    """What deserves attention today, most urgent first. Pure: built from overview() data."""
    out: List[Dict[str, str]] = []
    for s in data.get("systems", []):
        if s["status"] == DOWN:
            out.append({"level": "down", "text": f"{s['label']}: {s['detail']}", "tab": s.get("tab", "overview")})
    leads = data.get("leads") or []
    if leads:
        out.append({"level": "warn", "text": f"{len(leads)} brand{'s' if len(leads) != 1 else ''} said yes and "
                    "wait on you", "tab": "review"})
    ready = sum(int(d["n"]) for d in data.get("publishing", {}).get("decisions", [])
                if d.get("mode") == "shadow" and d.get("would_publish"))
    if ready:
        out.append({"level": "info", "text": f"{ready} curated brand{'s' if ready != 1 else ''} ready to review",
                    "tab": "review"})
    for s in data.get("systems", []):
        if s["status"] == WARN:
            out.append({"level": "warn", "text": f"{s['label']}: {s['detail']}", "tab": s.get("tab", "overview")})
    return out


def overview(conn, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or _now()
    cur = _cur(conn)
    sources, atlas, publishing, thanos = _sources(cur, now), _atlas(cur), _publishing(cur, now), _thanos(cur, now)
    budget = _budget(conn)
    try:
        from services.atlas import upgrade
        upgrades = upgrade.stats(conn)
    except Exception:  # noqa: BLE001
        conn.rollback()
        upgrades = {}
    cur = _cur(conn)
    cur.execute("SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE status = 'published') AS published FROM pr_brands")
    totals = dict(cur.fetchone())

    src_age = _age_hours(sources.get("last_at"), now)
    atlas_age = _age_hours(atlas.get("last_at"), now)
    pub_age = _age_hours(publishing.get("last_at"), now)
    send_age = _age_hours(thanos.get("last_sent_at"), now)
    remaining = budget.get("remaining")
    systems = [
        {"key": "sources", "label": "Sources", "tab": "sources", "status": status_for(src_age, 26, 50),
         "last_at": sources.get("last_at"),
         "detail": (f"{sum(int(r['n']) for r in sources['by_source'])} brands in 7 days, "
                    f"{sources['gigs_24h']} gigs today" if src_age is not None else "no brands received yet")},
        {"key": "atlas", "label": "Atlas scoring", "tab": "brands", "status": status_for(atlas_age, 2, 6),
         "last_at": atlas.get("last_at"),
         "detail": f"{atlas['levels'].get('pitchable', 0):,} pitchable, {atlas['levels'].get('directory', 0):,} "
                   f"directory, {atlas['levels'].get('hidden', 0):,} hidden"},
        {"key": "publishing", "label": "Autopublish", "tab": "sources", "status": status_for(pub_age, 26, 50),
         "last_at": publishing.get("last_at"),
         "detail": (f"{sum((publishing.get('published_today') or {}).values())} brands published today"
                    + (", curated waits for you" if pub_age is not None else ""))},
        {"key": "thanos", "label": "Thanos sends", "tab": "overview", "status": status_for(send_age, 6, 24),
         "last_at": thanos.get("last_sent_at"),
         "detail": f"{int(thanos.get('sent_24h') or 0)} pitches sent today"},
        {"key": "hunter", "label": "Hunter credits", "tab": "sources",
         "status": (DOWN if remaining is not None and remaining < 1 else WARN if remaining is not None
                    and remaining < 100 else OK),
         "last_at": None,
         "detail": (f"{int(remaining):,} left, {budget.get('allowance', 0)} a day until {budget.get('reset')}"
                    if remaining is not None else "unknown")},
    ]
    data = {"generated_at": now, "totals": totals, "systems": systems, "sources": sources, "atlas": atlas,
            "publishing": publishing, "thanos": thanos, "budget": budget, "upgrades": upgrades,
            "leads": _leads(_cur(conn))}
    data["funnel"] = [
        {"key": "brands", "label": "Brands", "n": int(totals["total"])},
        {"key": "pitchable", "label": "Pitchable", "n": atlas["levels"].get("pitchable", 0)},
        {"key": "published", "label": "Published", "n": int(totals["published"])},
        {"key": "pitched", "label": "Pitched this week", "n": int(thanos["week"].get("brands") or 0)},
        {"key": "kit_opens", "label": "Kit opens", "n": int(thanos["week"].get("kit_opens") or 0)},
        {"key": "replies", "label": "Replies", "n": int(thanos["week"].get("replies") or 0)},
    ]
    data["alerts"] = alerts(data)
    return data


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------

_BRAND_COLS = """b.id, b.brand_name, b.website, b.category, b.description, b.logo_url, b.contact_email,
                 b.email_status, b.source, b.status, e.level, e.contact_kind, e.reasons"""


def review(conn, limit: int = 40) -> Dict[str, Any]:
    cur = _cur(conn)
    out: Dict[str, Any] = {"ready": [], "leads": _leads(cur), "duplicates": [], "unsafe": []}
    if _has(cur, "atlas_publish_decisions"):
        # A brand the admin already decided (Reject / Keep hidden) leaves the queue even when an older publishing
        # decision still says "ready" (Dec 2026: rejected brands stayed under "Curated, ready to publish").
        decided = ("AND NOT EXISTS (SELECT 1 FROM brand_quality_checks q WHERE q.brand_id = b.id "
                   "AND q.override IN ('approved', 'rejected'))") if _has(cur, "brand_quality_checks") else ""
        cur.execute(f"""SELECT {_BRAND_COLS}, d.decided_at FROM atlas_publish_decisions d
                        JOIN pr_brands b ON b.id = d.brand_id
                        LEFT JOIN brand_eligibility e ON e.brand_id = b.id
                        WHERE d.would_publish AND d.mode = 'shadow' AND b.status = 'draft' {decided}
                        ORDER BY d.decided_at DESC LIMIT %s""", (limit,))
        out["ready"] = [dict(r) for r in cur.fetchall()]
    if _has(cur, "brand_eligibility"):
        cur.execute(f"""SELECT {_BRAND_COLS}, e.duplicate_of, d.brand_name AS duplicate_name
                        FROM brand_eligibility e JOIN pr_brands b ON b.id = e.brand_id
                        LEFT JOIN pr_brands d ON d.id = e.duplicate_of
                        WHERE e.duplicate_of IS NOT NULL ORDER BY e.changed_at DESC NULLS LAST LIMIT %s""", (limit,))
        out["duplicates"] = [dict(r) for r in cur.fetchall()]
        cur.execute(f"""SELECT {_BRAND_COLS} FROM brand_eligibility e JOIN pr_brands b ON b.id = e.brand_id
                        WHERE e.level = 'hidden' AND e.duplicate_of IS NULL AND b.status = 'published'
                        ORDER BY e.changed_at DESC NULLS LAST LIMIT %s""", (limit,))
        out["unsafe"] = [dict(r) for r in cur.fetchall()]
    try:
        from services.atlas.brand_requests import summary as request_summary
        out["requests"] = request_summary(conn)
    except Exception as err:  # noqa: BLE001
        conn.rollback()
        print(f"[brand_control] brand requests skipped: {err}")
        out["requests"] = {"counts": {}, "open": []}
    out["counts"] = {k: len(v) for k, v in out.items() if isinstance(v, list)}
    return out


def decide(conn, brand_id: int, action: str, note: Optional[str] = None, by: Optional[str] = None) -> Dict[str, Any]:
    """approve: Atlas override 'approved' and publish the draft; reject: override 'rejected' (Atlas hides it);
    clear: remove the override. Atlas is recomputed for the brand at once."""
    from services.brand_quality_gate import set_override

    decision = {"approve": "approved", "reject": "rejected", "clear": None}
    if action not in decision:
        raise ValueError("action must be approve, reject or clear")
    set_override(conn, brand_id, decision[action], note=note, by=by)
    if action == "approve":
        try:
            conn.cursor().execute("UPDATE pr_brands SET status = 'published', updated_at = NOW(), published_at = NOW() "
                                  "WHERE id = %s AND status = 'draft'", (int(brand_id),))
        except Exception:  # noqa: BLE001 -- published_at arrives with the first autopublish run
            conn.rollback()
            conn.cursor().execute("UPDATE pr_brands SET status = 'published', updated_at = NOW() "
                                  "WHERE id = %s AND status = 'draft'", (int(brand_id),))
        conn.commit()
    _rescore(conn, brand_id)
    return history(conn, brand_id)


def _rescore(conn, brand_id: int) -> None:
    """Recompute one brand's Atlas level now instead of waiting for the hourly run."""
    try:
        from services.atlas import store
        cur = _cur(conn)
        cur.execute(store._ROWS_SQL + " WHERE b.id = %s", (int(brand_id),))
        row = cur.fetchone()
        if not row:
            return
        row = dict(row)
        row["override"] = store._overrides(conn).get(int(brand_id))
        level = store.compute_all([row]).get(int(brand_id))
        if not level:
            return
        import json
        conn.cursor().execute(
            """UPDATE brand_eligibility SET level = %s, reasons = %s::jsonb, contact_kind = %s, computed_at = NOW(),
                   changed_at = CASE WHEN level <> %s THEN NOW() ELSE changed_at END
               WHERE brand_id = %s""",
            (level["level"], json.dumps(level["reasons"]), level["contact_kind"], level["level"], int(brand_id)))
        conn.commit()
    except Exception as err:  # noqa: BLE001 -- the hourly recompute catches up
        print(f"[brand_control] rescore {brand_id} failed: {err}")
        conn.rollback()


# ---------------------------------------------------------------------------
# One brand's story
# ---------------------------------------------------------------------------

def history(conn, brand_id: int) -> Dict[str, Any]:
    cur = _cur(conn)
    cur.execute("""SELECT id, brand_name, website, category, description, logo_url, contact_email, email_status,
                          email_verified_at, source, status, created_at, updated_at, instagram_handle, tiktok_handle,
                          hero_product
                   FROM pr_brands WHERE id = %s""", (int(brand_id),))
    brand = cur.fetchone()
    if not brand:
        return {}
    out: Dict[str, Any] = {"brand": dict(brand), "atlas": None, "publish": None, "sources": [], "contacts": [],
                           "events": [], "pitching": {}, "outreach": None, "upgrade": None}
    checks = [("brand_eligibility", "atlas", "SELECT * FROM brand_eligibility WHERE brand_id = %s", True),
              ("atlas_publish_decisions", "publish", "SELECT * FROM atlas_publish_decisions WHERE brand_id = %s", True),
              ("brand_sources", "sources", "SELECT source, outcome, received_at, source_ref FROM brand_sources "
               "WHERE brand_id = %s ORDER BY received_at DESC LIMIT 20", False),
              ("brand_contact_repairs", "contacts", "SELECT * FROM brand_contact_repairs WHERE brand_id = %s "
               "ORDER BY 1 DESC LIMIT 20", False),
              ("brand_outreach_tracking", "outreach", "SELECT stage, pipeline, reply_count, last_contacted_at, "
               "last_response_at, next_action, intent FROM brand_outreach_tracking WHERE brand_id = %s", True),
              ("atlas_contact_upgrades", "upgrade", "SELECT * FROM atlas_contact_upgrades WHERE brand_id = %s", True),
              ("brand_quality_checks", "override", "SELECT override, override_note, override_at FROM "
               "brand_quality_checks WHERE brand_id = %s", True)]
    for table, key, sql, one in checks:
        if _has(cur, table):
            cur.execute(sql, (int(brand_id),))
            if one:
                row = cur.fetchone()
                out[key] = dict(row) if row else None
            else:
                out[key] = [dict(r) for r in cur.fetchall()]
    cur.execute("""SELECT COUNT(*) FILTER (WHERE event_type = 'pitch_sent') AS pitches,
                          COUNT(DISTINCT creator_id) FILTER (WHERE event_type = 'pitch_sent') AS creators,
                          COUNT(*) FILTER (WHERE event_type = 'portfolio_viewed') AS kit_opens,
                          COUNT(*) FILTER (WHERE event_type LIKE 'brand_replied%%') AS replies,
                          MAX(occurred_at) FILTER (WHERE event_type = 'pitch_sent') AS last_pitch_at
                   FROM polly_timeline_events WHERE brand_id = %s""", (int(brand_id),))
    out["pitching"] = dict(cur.fetchone())
    cur.execute("""SELECT event_type, occurred_at, creator_id FROM polly_timeline_events
                   WHERE brand_id = %s AND event_type IN ('pitch_sent', 'portfolio_viewed', 'brand_replied_interested',
                         'brand_replied_question', 'brand_replied_rejected', 'pr_shipped', 'pr_received')
                   ORDER BY occurred_at DESC LIMIT 25""", (int(brand_id),))
    out["events"] = [dict(r) for r in cur.fetchall()]
    return out


# ---------------------------------------------------------------------------
# Brand list (the Brands tab): one search box, filter chips, server-side paging
# ---------------------------------------------------------------------------

SORTS = {
    "newest": "b.created_at DESC NULLS LAST, b.id DESC",
    "pitched": "COALESCE(p.pitches, 0) DESC, b.id DESC",
    "replies": "COALESCE(p.replies, 0) DESC, COALESCE(p.pitches, 0) DESC, b.id DESC",
    "name": "LOWER(b.brand_name) ASC, b.id",
}
MISSING_SQL = {
    "logo": "NULLIF(TRIM(b.logo_url), '') IS NULL OR b.logo_url LIKE '%%google.com/s2/favicons%%'",
    "description": "LENGTH(COALESCE(TRIM(b.description), '')) < 40",
    "contact": "NULLIF(TRIM(b.contact_email), '') IS NULL",
    "category": "NULLIF(TRIM(b.category), '') IS NULL OR LOWER(b.category) IN ('general', 'other')",
}
PER_PAGE_MAX = 100


def missing_of(row: Dict[str, Any]) -> List[str]:
    """What a brand still lacks before it looks right in the directory. Pure; mirrors MISSING_SQL."""
    out = []
    logo = (row.get("logo_url") or "").strip()
    if not logo or "google.com/s2/favicons" in logo:
        out.append("logo")
    if len((row.get("description") or "").strip()) < 40:
        out.append("description")
    if not (row.get("contact_email") or "").strip():
        out.append("contact")
    if not (row.get("category") or "").strip() or (row.get("category") or "").strip().lower() in ("general", "other"):
        out.append("category")
    return out


def search_brands(conn, *, q: str = "", status: str = "", level: str = "", source: str = "", missing: str = "",
                  kind: str = "", sort: str = "newest", page: int = 1, per: int = 50) -> Dict[str, Any]:
    where, params = ["TRUE"], []
    if q:
        where.append("(b.brand_name ILIKE %s OR b.website ILIKE %s OR b.contact_email ILIKE %s)")
        params += [f"%{q.strip()}%"] * 3
    if status in ("published", "draft", "gig"):
        where.append("b.status = %s")
        params.append(status)
    if level in ("pitchable", "directory", "hidden"):
        where.append("e.level = %s")
        params.append(level)
    elif level == "unscored":
        where.append("e.level IS NULL")
    if source:
        where.append("b.source = %s")
        params.append(source)
    if missing in MISSING_SQL:
        where.append(f"({MISSING_SQL[missing]})")
    if kind:
        where.append("e.contact_kind = %s")
        params.append(kind)
    per = max(1, min(PER_PAGE_MAX, int(per or 50)))
    page = max(1, int(page or 1))
    base = f"""
        FROM pr_brands b
        LEFT JOIN brand_eligibility e ON e.brand_id = b.id
        LEFT JOIN (SELECT brand_id,
                          COUNT(*) FILTER (WHERE event_type = 'pitch_sent') AS pitches,
                          COUNT(DISTINCT creator_id) FILTER (WHERE event_type LIKE 'brand_replied%%') AS replies
                   FROM polly_timeline_events WHERE brand_id IS NOT NULL GROUP BY brand_id) p ON p.brand_id = b.id
        WHERE {' AND '.join(where)}"""
    cur = _cur(conn)
    cur.execute("SELECT COUNT(*) AS n " + base, params)
    total = int(cur.fetchone()["n"])
    cur.execute(f"""SELECT b.id, b.brand_name, b.slug, b.website, b.logo_url, b.category, b.description,
                           b.contact_email, b.email_status, b.source, b.status, b.created_at, b.hero_product,
                           b.instagram_handle, b.tiktok_handle,
                           e.level, e.reasons, e.contact_kind,
                           COALESCE(p.pitches, 0) AS pitches, COALESCE(p.replies, 0) AS replies
                    {base} ORDER BY {SORTS.get(sort, SORTS['newest'])} LIMIT %s OFFSET %s""",
                params + [per, (page - 1) * per])
    items = []
    for r in cur.fetchall():
        row = dict(r)
        row["missing"] = missing_of(row)
        items.append(row)
    return {"items": items, "total": total, "page": page, "per": per}
