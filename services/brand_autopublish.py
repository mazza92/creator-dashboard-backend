"""Auto-publish Meta-ads brands the scanner (Hermes, scripts/crawl_meta_ads.py) adds as drafts.

Runs first in the daily hotlist cron. For each draft, newest first, within a time budget:
1. inbox:   verify the contact email with Hunter, or find the brand's best inbox when there's none
            (contact_repair's Hunter daily cap)
2. logo:    find a logo when it's missing (on-page logo, then logo.dev / unavatar)
3. profile: AI profile from the brand's site when the category isn't checked or the description is thin
4. gate:    run the quality gate (active ads, category, verified inbox, safety, real store)
Published only when the gate passes AND it has a real logo and a real description. Everything else stays a draft
and is retried on later runs (at most MAX_TRIES times; an admin reject is never published).

Every source (Dec 2026, services.atlas Stage A). Meta drafts keep the Meta gate above (live ads etc.). Drafts from
other sources (curated, Awin) are judged by Atlas instead: pitchable (real store, safe, usable inbox, not a
duplicate), a checked creator-niche category, a real logo and description. Their inbox must already be verified
valid / catch-all: the first cohort (~500 curated drafts) needs no Hunter credit at all. Each source runs in a mode:
    live    publish
    shadow  decide and record the decision in atlas_publish_decisions, publish nothing (review first)
DEFAULT_MODES below; ATLAS_AUTOPUBLISH_LIVE=curated,awin switches sources to live without a deploy and
ATLAS_AUTOPUBLISH_SHADOW=shopify puts one back to shadow.

Dec 18 2026: curated, Awin and Shopify go live, for high-confidence drafts only. In 14 days 7 new brands went live
while ~850 drafts that already passed Atlas waited, so Autopilot kept pitching the same ~3,200 brands (Tower 28: 31
pitches in 30 days). Non-Meta drafts no longer need a verified inbox to be picked up: the free checks run first
(Atlas level, support inbox, Shopify market and size), then the inbox is verified inside the "publish" Hunter
budget, and only a verified inbox (valid / catch-all) publishes. Support / customer-care / complaint inboxes never
publish from here (services.atlas.upgrade looks for a better contact first). At most MAX_LIVE_PER_DAY non-Meta
brands go live a day, so the pool grows steadily.
All Hunter calls made here are billed to the "publish" purpose of the Atlas budget (services.atlas.budget).
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

from psycopg2.extras import RealDictCursor

MIN_DESCRIPTION = 40
MAX_TRIES = 6  # the daily cron fires twice: about 3 days of retries
LOW_RES_LOGO = ("google.com/s2/favicons",)
# Dec 16 2026: Facebook / Instagram image links are signed and expire (403 within weeks), so they're not a logo.
EXPIRING_LOGO_HOSTS = ("fbcdn.net", "cdninstagram.com")
EXPIRING_REPAIRS_PER_RUN = 8
UNVERIFIED = ("", "unverified", "unknown")
SENDABLE = ("valid", "catch-all")

_COLS_DDL = """ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS autopublish_tries INTEGER DEFAULT 0;
ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ"""
META = "meta_ads_library"
LIVE, SHADOW = "live", "shadow"
RADAR = "tiktok_radar"
# Dec 3 2026: TikTok Radar brands (seen gifting creators on TikTok) publish live once Atlas passes them, like Meta.
# creator_request: brands creators asked Polly for (services.atlas.brand_requests), live like Meta and Radar.
# shopify (Dec 2026, services.atlas.shopify_source): shadow first, so new Shopify brands land in the admin review queue
# until the first batches look right; ATLAS_AUTOPUBLISH_LIVE=shopify switches it on without a deploy.
DEFAULT_MODES = {META: LIVE, RADAR: LIVE, "creator_request": LIVE, "curated": LIVE, "awin": LIVE,
                 "shopify": LIVE}
MAX_LIVE_PER_DAY = 40      # non-Meta brands published per day (Meta and Radar keep their own pace)
RADAR_CONTACTS_PER_RUN = 15  # website first (free), Hunter inside the "publish" budget
# An unverified inbox only means Hunter hasn't checked it yet (Dec 2026: 92 Meta brands ran out of tries while
# Hunter had no credits). Those runs don't count as a try.
_WAITING_ON_HUNTER = ("inbox: email status unverified", "inbox: email status unknown", "inbox: no contact email")
# Meta drafts go first but may use only this share of a run's time and AI profiles, so every other source
# (curated, awin) is still reached: before this, Meta used the whole run and curated was never judged.
META_SHARE = 0.5
DECISIONS_DDL = """
CREATE TABLE IF NOT EXISTS atlas_publish_decisions (
    brand_id INTEGER PRIMARY KEY,
    source TEXT,
    mode TEXT NOT NULL,
    would_publish BOOLEAN NOT NULL,
    missing JSONB NOT NULL DEFAULT '[]'::jsonb,
    decided_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""


def modes() -> Dict[str, str]:
    """Source -> live / shadow. ATLAS_AUTOPUBLISH_LIVE (comma list) turns sources live."""
    import os
    out = dict(DEFAULT_MODES)
    for src in (os.getenv("ATLAS_AUTOPUBLISH_LIVE") or "").split(","):
        if src.strip():
            out[src.strip()] = LIVE
    for src in (os.getenv("ATLAS_AUTOPUBLISH_SHADOW") or "").split(","):
        if src.strip():
            out[src.strip()] = SHADOW
    return out


def expiring_logo(url: Optional[str]) -> bool:
    return any(host in (url or "") for host in EXPIRING_LOGO_HOSTS)


def has_logo(url: Optional[str]) -> bool:
    url = (url or "").strip()
    return bool(url) and not any(bad in url for bad in LOW_RES_LOGO) and not expiring_logo(url)


def repair_expiring_logos(conn, limit: int = EXPIRING_REPAIRS_PER_RUN, scrape=None) -> int:
    """Brands (published first) whose logo is an expiring Facebook/Instagram link: take the logo from their website,
    or clear it so the app shows initials instead of a broken image. Returns how many were fixed."""
    if scrape is None:
        from services.brand_image_scraper import scrape_brand_images as scrape
    cur = conn.cursor()
    cur.execute("""SELECT id, website FROM pr_brands
                   WHERE logo_url ILIKE ANY(%s)
                   ORDER BY (status = 'published') DESC, id LIMIT %s""",
                ([f"%{h}%" for h in EXPIRING_LOGO_HOSTS], limit))
    fixed = 0
    for row in cur.fetchall():
        bid, site = (row["id"], row["website"]) if isinstance(row, dict) else (row[0], row[1])
        logo = None
        if site:
            try:
                logo = (scrape(site, logo_only=False) or {}).get("logo_url")
            except Exception as err:
                print(f"[autopublish] logo repair scrape failed for brand {bid}: {err}")
        conn.cursor().execute("UPDATE pr_brands SET logo_url = %s, updated_at = NOW() WHERE id = %s",
                              (logo if has_logo(logo) else None, int(bid)))
        conn.commit()
        fixed += 1
    return fixed


def has_description(text: Optional[str]) -> bool:
    return len((text or "").strip()) >= MIN_DESCRIPTION


def publish_ready(gate: Dict[str, Any], brand: Dict[str, Any]) -> List[str]:
    """Why it can't be published yet ([] = publish)."""
    missing = []
    if gate.get("override") == "rejected":
        return ["admin rejected"]
    if not gate.get("pass"):
        missing += gate.get("reasons") or ["quality gate"]
    if not has_logo(brand.get("logo_url")):
        missing.append("logo: missing")
    if not has_description(brand.get("description")):
        missing.append("description: missing or too short")
    missing += identity_problems(brand)
    return missing


def identity_problems(brand: Dict[str, Any]) -> List[str]:
    """The name must belong to the website: intake once stored "SHEIN" with masonhome.in (Dec 2026). Pure."""
    from services.brand_identity import mismatch_reason
    reason = mismatch_reason(brand)
    return [reason] if reason else []


_DRAFT_COLS = """id, brand_name, website, contact_email, email_status, email_bounce_count, logo_url, description,
                 category, hero_product, source, to_jsonb(b) ->> 'category_checked_at' AS category_checked_at,
                 to_jsonb(b) ->> 'category_confidence' AS category_confidence,
                 to_jsonb(b) -> 'regions' AS regions, to_jsonb(b) ->> 'web_rank' AS web_rank"""


def _drafts(conn, limit: int) -> List[Dict[str, Any]]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(f"""SELECT {_DRAFT_COLS}
                    FROM pr_brands b
                    WHERE source = 'meta_ads_library' AND status = 'draft'
                      AND NULLIF(TRIM(website), '') IS NOT NULL
                      AND COALESCE(autopublish_tries, 0) < {MAX_TRIES}
                    ORDER BY created_at DESC LIMIT %s""", (limit,))
    return [dict(r) for r in cur.fetchall()]


def _other_drafts(conn, limit: int, mode_by_source: Dict[str, str]) -> List[Dict[str, Any]]:
    """Non-Meta drafts Atlas calls pitchable, verified inboxes first (they need no Hunter credit), then the newest.
    Unverified inboxes are verified during the run, after the free checks pass. Shadow sources skip brands already
    decided 'would publish' (they wait for the switch to live instead of being re-checked every run)."""
    sources = [s for s in mode_by_source if s != META]
    if not sources:
        return []
    shadow = [s for s in sources if mode_by_source[s] == SHADOW] or ["__none__"]
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(f"""SELECT {_DRAFT_COLS}
                    FROM pr_brands b
                    WHERE status = 'draft' AND source = ANY(%s)
                      AND LOWER(COALESCE(email_status, '')) IN ('valid', 'catch-all', 'unverified', 'unknown', '')
                      AND NULLIF(TRIM(contact_email), '') IS NOT NULL
                      AND NULLIF(TRIM(website), '') IS NOT NULL
                      AND EXISTS (SELECT 1 FROM brand_eligibility e WHERE e.brand_id = b.id AND e.level = 'pitchable')
                      AND COALESCE(autopublish_tries, 0) < {MAX_TRIES}
                      AND NOT (source = ANY(%s) AND EXISTS (
                          SELECT 1 FROM atlas_publish_decisions d
                          WHERE d.brand_id = b.id AND d.would_publish AND d.mode = 'shadow'))
                    ORDER BY (LOWER(COALESCE(email_status, '')) IN ('valid', 'catch-all')) DESC, id DESC
                    LIMIT %s""", (sources, shadow, limit))
    return [dict(r) for r in cur.fetchall()]


def precheck(brand: Dict[str, Any]) -> List[str]:
    """Free checks for a non-Meta draft, run before any Hunter credit or AI profile is spent ([] = go on). Pure."""
    from services.atlas import contacts as C

    missing = []
    kind, _why = C.classify(brand.get("contact_email"))
    if kind == C.SUPPORT:
        missing.append("inbox: customer support inbox, waiting for a better contact")
    if brand.get("source") == "shopify":
        missing += shopify_problems(brand)
    return missing


def shopify_problems(brand: Dict[str, Any]) -> List[str]:
    """Shopify drafts sell in a target market and aren't a giant retailer (services.atlas.shopify_source). Drafts
    from before Dec 18 wait until the scan's backfill has set web_rank and regions. Pure."""
    from services.atlas.shopify_source import MARKETS, too_big

    regions, rank = brand.get("regions"), brand.get("web_rank")
    if regions is None or rank in (None, ""):
        return ["shopify: market and size not checked yet"]
    out = []
    if not (isinstance(regions, list) and any(r in set(MARKETS.values()) for r in regions)):
        out.append("shopify: outside target markets")
    if too_big(rank):
        out.append("shopify: large retailer (rarely answers creators)")
    return out


def inbox_ready(brand: Dict[str, Any]) -> List[str]:
    """Non-Meta drafts publish only with a verified inbox. Pure."""
    status = str(brand.get("email_status") or "").strip().lower()
    return [] if status in SENDABLE else [f"inbox: email status {status or 'unverified'}"]


def atlas_ready(brand: Dict[str, Any], stored_level: Optional[Dict[str, Any]] = None) -> List[str]:
    """Why a non-Meta draft can't be published yet ([] = publish). Pure: Atlas level + category + logo + text."""
    from services.atlas.eligibility import PITCHABLE, evaluate
    from services.brand_quality_gate import evaluate_row

    missing: List[str] = []
    level = stored_level or evaluate(brand)
    if level.get("level") != PITCHABLE:
        missing += [f"atlas: {r}" for r in (level.get("reasons") or [level.get("level")])]
    category = evaluate_row(brand)["checks"]["category"]
    if not category["ok"]:
        missing.append(f"category: {category['detail']}")
    if not has_logo(brand.get("logo_url")):
        missing.append("logo: missing")
    if not has_description(brand.get("description")):
        missing.append("description: missing or too short")
    missing += identity_problems(brand)
    return missing


def _record(conn, brand: Dict[str, Any], mode: str, missing: List[str]) -> None:
    import json
    cur = conn.cursor()
    cur.execute(DECISIONS_DDL)
    cur.execute("""INSERT INTO atlas_publish_decisions (brand_id, source, mode, would_publish, missing, decided_at)
                   VALUES (%s, %s, %s, %s, %s::jsonb, NOW())
                   ON CONFLICT (brand_id) DO UPDATE SET source = EXCLUDED.source, mode = EXCLUDED.mode,
                       would_publish = EXCLUDED.would_publish, missing = EXCLUDED.missing, decided_at = NOW()""",
                (int(brand["id"]), brand.get("source"), mode, not missing, json.dumps(missing)))
    conn.commit()


def _stored_level(conn, brand_id: int) -> Optional[Dict[str, Any]]:
    try:
        from services.atlas.store import level_of
        return level_of(conn, brand_id)
    except Exception:  # noqa: BLE001
        conn.rollback()
        return None


def _verify_inbox(conn, brand: Dict[str, Any]) -> Optional[str]:
    """Verify the scanner's email; when there's none (or it isn't sendable), ask Hunter for the brand's best inbox.
    Both stay inside contact_repair's Hunter daily cap. Returns the new status when something changed."""
    from services.contact_repair import _save_status, _swap, find_replacement, hunter_verify
    email = (brand.get("contact_email") or "").strip()
    status = str(brand.get("email_status") or "").strip().lower()
    changed = None
    if email and status in UNVERIFIED:
        fresh = hunter_verify(conn, email)
        if fresh is None:
            return None  # no Hunter budget left today: try again next run
        _save_status(conn, int(brand["id"]), fresh)
        brand["email_status"] = status = changed = fresh
    if email and status in SENDABLE:
        return changed
    found = find_replacement(conn, brand, [email] if email else [])
    if not found:
        return changed
    _swap(conn, int(brand["id"]), email or None, found["email"], found["status"], "autopublish", None)
    brand["contact_email"], brand["email_status"] = found["email"], found["status"]
    return found["status"]


def _find_logo(conn, brand: Dict[str, Any]) -> Optional[str]:
    if has_logo(brand.get("logo_url")):
        return None
    from services.brand_image_scraper import scrape_brand_images
    logo = (scrape_brand_images(brand["website"], logo_only=False) or {}).get("logo_url")
    if has_logo(logo):
        conn.cursor().execute("UPDATE pr_brands SET logo_url = %s, updated_at = NOW() WHERE id = %s",
                              (logo, int(brand["id"])))
        conn.commit()
        brand["logo_url"] = logo
        return logo
    return None


def _profile(conn, brand: Dict[str, Any]) -> bool:
    if brand.get("category_checked_at") and has_description(brand.get("description")):
        return False
    from services import brand_profile_ai as bp
    cur = conn.cursor()
    bp.ensure_profile_columns(cur)
    res = bp.enrich(conn, brand)
    updates = res.get("updates") or {}
    if not res.get("profile"):
        return False
    bp.write_updates(cur, int(brand["id"]), updates)
    conn.commit()
    brand.update(updates)
    return True


def _publish(conn, brand_id: int) -> None:
    conn.cursor().execute("""UPDATE pr_brands SET status = 'published', updated_at = NOW(), published_at = NOW()
                             WHERE id = %s AND status = 'draft'""", (brand_id,))
    conn.commit()


def waiting_on_hunter(missing: List[str], hunter_ok: bool) -> bool:
    """True when the only thing missing is an inbox check Hunter couldn't run today. Pure."""
    return bool(missing) and not hunter_ok and all(m.startswith(_WAITING_ON_HUNTER) for m in missing)


def _hunter_ok(conn) -> bool:
    try:
        from services.atlas import budget
        return budget.allowed(conn, "verify")
    except Exception:  # noqa: BLE001
        conn.rollback()
        return True


def _radar_drafts(conn, limit: int) -> List[Dict[str, Any]]:
    """TikTok Radar drafts with no contact yet, the brands most creators were gifted by first. The draft columns are
    read in a subquery: discovered_brands has the same column names (Dec 4 2026: "id is ambiguous" stopped the run)."""
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(f"""SELECT x.*, db.id AS discovered_id
                    FROM (SELECT {_DRAFT_COLS}
                          FROM pr_brands b
                          WHERE b.source = %s AND b.status = 'draft' AND NULLIF(TRIM(b.contact_email), '') IS NULL
                            AND NOT EXISTS (SELECT 1 FROM brand_eligibility e
                                            WHERE e.brand_id = b.id AND e.level = 'hidden')) x
                    JOIN discovered_brands db ON db.brand_id = x.id
                    LEFT JOIN (SELECT discovered_brand_id, COUNT(DISTINCT tiktok_id) AS n FROM brand_signals
                               GROUP BY 1) s ON s.discovered_brand_id = db.id
                    WHERE db.contact_checked_at IS NULL OR db.contact_checked_at < NOW() - INTERVAL '30 days'
                    ORDER BY COALESCE(s.n, 0) DESC, x.id DESC LIMIT %s""", (RADAR, limit))
    return [dict(r) for r in cur.fetchall()]


def _radar_contacts(conn, out: Dict[str, Any], limit: int, deadline: Callable[[], bool]) -> None:
    """Find a contact for Radar drafts (their website first, then Hunter) and verify it, so the brand can publish
    through the normal Atlas checks on this run or the next."""
    from services.radar_contact import find_contact
    for brand in _radar_drafts(conn, limit):
        if deadline():
            out["stopped_early"] = True
            return
        out["radar_checked"] += 1
        try:
            found = find_contact(conn, int(brand["discovered_id"])) or {}
        except Exception as err:  # noqa: BLE001
            print(f"[autopublish] radar contact failed for brand {brand['id']}: {err}")
            conn.rollback()
            continue
        email = (found.get("email") or "").strip().lower()
        if not email:
            continue
        conn.cursor().execute("""UPDATE pr_brands SET contact_email = %s, email_status = 'unverified',
                                     website = COALESCE(NULLIF(website, ''), %s), updated_at = NOW()
                                 WHERE id = %s""", (email, found.get("website"), int(brand["id"])))
        conn.commit()
        out["radar_contacts"] += 1
        brand.update(contact_email=email, email_status="unverified", website=brand.get("website") or found.get("website"))
        try:
            if _verify_inbox(conn, brand) in SENDABLE:
                out["radar_verified"] += 1
        except Exception as err:  # noqa: BLE001
            print(f"[autopublish] radar verify failed for brand {brand['id']}: {err}")
            conn.rollback()


def _published_today(conn) -> int:
    """Non-Meta brands autopublish made live today (UTC)."""
    cur = conn.cursor()
    cur.execute("""SELECT COUNT(*) FROM atlas_publish_decisions d JOIN pr_brands b ON b.id = d.brand_id
                   WHERE d.mode = 'live' AND d.would_publish AND b.status = 'published'
                     AND b.published_at >= date_trunc('day', NOW())""")
    row = cur.fetchone()
    return int(row[0] if not isinstance(row, dict) else list(row.values())[0])


def _tried(conn, brand_id: int) -> None:
    conn.cursor().execute("UPDATE pr_brands SET autopublish_tries = COALESCE(autopublish_tries, 0) + 1 WHERE id = %s",
                          (brand_id,))
    conn.commit()


def run(conn, *, limit: int = 60, profiles: int = 25, budget: float = 120.0,
        clock: Callable[[], float] = time.monotonic, others: int = 60) -> Dict[str, Any]:
    from services.atlas import budget as hunter_budget

    with hunter_budget.purpose(hunter_budget.PUBLISH):
        return _run(conn, limit=limit, profiles=profiles, budget=budget, clock=clock, others=others)


def _enrich(conn, brand: Dict[str, Any], out: Dict[str, Any], profiles: int) -> None:
    bid = int(brand["id"])
    for name, step in (("verified", lambda: _verify_inbox(conn, brand)),
                       ("logos", lambda: _find_logo(conn, brand)),
                       ("profiled", lambda: out["profiled"] < profiles and _profile(conn, brand))):
        try:
            if step():
                out[name] += 1
        except Exception as err:
            print(f"[autopublish] {name} failed for brand {bid}: {err}")
            conn.rollback()


def _wait(out: Dict[str, Any], missing: List[str]) -> None:
    for reason in missing:
        key = reason.split(":")[0]
        out["waiting"][key] = out["waiting"].get(key, 0) + 1


def _run(conn, *, limit: int, profiles: int, budget: float, clock: Callable[[], float],
         others: int) -> Dict[str, Any]:
    from services.brand_quality_gate import evaluate
    from services.db_ddl import ensure_columns

    ensure_columns(conn.cursor(), _COLS_DDL)
    conn.cursor().execute(DECISIONS_DDL)
    conn.commit()
    start = clock()
    out: Dict[str, Any] = {"drafts": 0, "published": [], "verified": 0, "logos": 0, "profiled": 0, "prechecked_out": 0,
                           "daily_cap_reached": False,
                           "waiting": {}, "stopped_early": False, "shadow_would_publish": 0, "other_drafts": 0,
                           "waiting_on_hunter": 0, "radar_checked": 0, "radar_contacts": 0, "radar_verified": 0}
    mode_by_source = modes()
    try:
        out["expiring_logos_fixed"] = repair_expiring_logos(conn)
    except Exception as err:
        print(f"[autopublish] expiring logo repair skipped: {err}")
        conn.rollback()
    meta_budget = budget * META_SHARE
    meta_profiles = profiles - int(profiles * (1 - META_SHARE))  # the rest is kept for the other sources
    for brand in _drafts(conn, limit) if mode_by_source.get(META) == LIVE else []:
        if clock() - start > meta_budget:
            out["meta_stopped_early"] = True
            break
        out["drafts"] += 1
        bid = int(brand["id"])
        _enrich(conn, brand, out, meta_profiles)
        try:
            gate = evaluate(conn, bid)  # reads the fresh row, stores the result
        except Exception as err:
            print(f"[autopublish] gate failed for brand {bid}: {err}")
            conn.rollback()
            continue
        missing = publish_ready(gate, brand)
        if missing:
            if waiting_on_hunter(missing, _hunter_ok(conn)):
                out["waiting_on_hunter"] += 1
            else:
                _tried(conn, bid)
            _wait(out, missing)
        else:
            _publish(conn, bid)
            out["published"].append({"id": bid, "brand_name": brand.get("brand_name"), "source": META})

    # TikTok Radar: find and verify a contact, so the brands creators are gifted by can publish (Dec 2026).
    if mode_by_source.get(RADAR) == LIVE:
        try:
            _radar_contacts(conn, out, RADAR_CONTACTS_PER_RUN, lambda: clock() - start > budget)
        except Exception as err:  # noqa: BLE001 -- never stop curated/other sources from being judged
            print(f"[autopublish] radar contacts failed: {err}")
            conn.rollback()
            out["radar_error"] = f"{type(err).__name__}: {err}"[:200]

    # Every other source, judged by Atlas (live or shadow per source).
    live_left = MAX_LIVE_PER_DAY - _published_today(conn)
    for brand in _other_drafts(conn, others, mode_by_source):
        if clock() - start > budget:
            out["stopped_early"] = True
            break
        mode = mode_by_source.get(brand.get("source"), SHADOW)
        if mode == LIVE and live_left <= 0:
            out["daily_cap_reached"] = True
            break
        bid = int(brand["id"])
        early = precheck(brand)
        if early:  # free checks failed: no Hunter credit or AI profile spent on it
            out["prechecked_out"] += 1
            _record(conn, brand, mode, early)
            if not all(m.endswith("not checked yet") for m in early):
                _tried(conn, bid)  # a real "no" (market, size, support inbox): drops out after MAX_TRIES runs
            _wait(out, early)
            continue
        needs_profile = not (brand.get("category_checked_at") and has_description(brand.get("description")))
        if needs_profile and out["profiled"] >= profiles:
            continue  # this run's AI profiles are used up: wait for the next run, don't spend a try
        out["other_drafts"] += 1
        _enrich(conn, brand, out, profiles)
        try:
            missing = atlas_ready(brand, _stored_level(conn, bid)) + inbox_ready(brand) + precheck(brand)
        except Exception as err:
            print(f"[autopublish] atlas check failed for brand {bid}: {err}")
            conn.rollback()
            continue
        _record(conn, brand, mode, missing)
        if missing:
            if waiting_on_hunter(missing, _hunter_ok(conn)):
                out["waiting_on_hunter"] += 1
            else:
                _tried(conn, bid)
            _wait(out, missing)
        elif mode == LIVE:
            live_left -= 1
            _publish(conn, bid)
            out["published"].append({"id": bid, "brand_name": brand.get("brand_name"), "source": brand.get("source")})
        else:
            out["shadow_would_publish"] += 1
    out["published_count"] = len(out["published"])
    out["modes"] = mode_by_source
    return out
