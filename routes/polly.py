"""Polly chat API — Gemini brain over For You matching + PR package pitch."""

import re
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, request, session, current_app

from services.polly_usage import funnel_paywall_moment
from services.polly_manager import (
    away_brief_message,
    away_items,
    career_context,
    career_from_counts,
    career_snapshot,
    load_last_month,
    month_key,
    month_plan_message,
    pitch_cap_for,
    plan_open_note,
    unsent_drafts,
)
from services.polly import (
    credits_out_offer_due,
    credits_out_offer_message,
    followup_offer_due,
    followup_offer_message,
    coaching_moves,
    pitch_coaching_context,
    begin_polly_turn,
    build_profile_context,
    drop_pitched,
    empty_unlock_open,
    follow_brand_from_tracker,
    json_safe,
    llm_available,
    brand_lookup_names,
    asked_brand_query,
    leftover_is_prompt,
    candidate_looks_like_brand_name,
    allow_fuzzy_brand_lookup,
    is_casual_ack,
    resolve_pitch_location,
    mark_pitched,
    matched_waiting,
    unmark_pitched,
    out_of_free_unlocks,
    parse_location_reply,
    paywall_unlock_chips,
    public_profile_summary,
    sanitize_brand_card,
    unpack_view_result,
)
from services.polly_brain import BrainUnavailable, compose_reply, run_turn
from services.polly_fallback import run_fallback, template_reply
from services.polly_tools import batch_waits_on_location, run_tool
from services.polly_turn_state import TurnState
from services.polly_kit import kit_actions, kit_context, load_kit_snapshot, strip_kit_editor_paths
from services.polly_pain import diagnose_pain, stamp_pain
from services.polly_memory import load_thread, save_thread
from services.polly_prefs import filter_brands_by_prefs, gifted_only
from services.creator_niches import with_recorded_niches
from services.polly_discovery import (
    assign_track,
    bump_setup_continues,
    discovery_brief,
    discovery_complete,
    discovery_started,
    explain_newcollab,
    load_onboarding_survey,
    opener as discovery_opener,
    heal_seeded_niche,
    seed_from_survey,
    with_radar_chip,
    skip_discovery,
    is_weak_niche,
    onboarding_niches,
    starters_for,
    stated_niches,
    utc_now as utc_iso_now,
)
from services.polly_opener import (
    state_opener,
    with_location_ask,
)
from services.polly_persona import (
    creator_first_name,
    persona_ask_brand,
    persona_first_matches,
    persona_portfolio_review,
    persona_profile_audit,
    persona_rate_card,
    persona_week_plan,
    scrub_polly_voice,
    strip_embedded_pitch,
)
from services.polly_tracker import (
    drop_early_followups,
    early_followup_brands,
    apply_task_chip,
    backfill_from_notes,
    brand_timeline,
    _creator_applications as creator_applications,
    list_relationships,
    load_creator_context,
    maybe_bootstrap_nudge,
    morning_brief,
    record_pitch_sent,
    session_context_text,
)

polly_bp = Blueprint("polly", __name__, url_prefix="/api/polly")


class _StepTimer:
    """Per-request step timings, logged and sent as Server-Timing."""

    def __init__(self, name):
        self.name = name
        self.start = self.last = time.perf_counter()
        self.steps = []

    def mark(self, label):
        now = time.perf_counter()
        self.steps.append((label, (now - self.last) * 1000))
        self.last = now

    def finish(self, resp, extra=""):
        total = (time.perf_counter() - self.start) * 1000
        parts = " ".join(f"{label}={ms:.0f}" for label, ms in self.steps)
        print(f"[Polly timing] {self.name} total={total:.0f}ms {parts} {extra}".rstrip())
        try:
            header = ", ".join(f"{label};dur={ms:.0f}" for label, ms in self.steps)
            resp.headers["Server-Timing"] = (header + ", " if header else "") + f"total;dur={total:.0f}"
        except Exception:
            pass
        return resp


def _creator_auth():
    from pr_crm_routes import get_creator_id_from_session, get_db_connection
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return None, None, None
    from psycopg2.extras import RealDictCursor
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    cursor.execute(
        """
        SELECT c.id, c.user_id, c.niche, c.creator_niches,
               to_jsonb(c) -> 'shipping_address' AS shipping_address,
               u.first_name, u.last_name, u.country
        FROM creators c
        JOIN users u ON u.id = c.user_id
        WHERE c.id = %s
        """,
        (creator_id,),
    )
    creator = cursor.fetchone()
    return creator_id, conn, dict(creator) if creator else None


def _load_scrape(conn, user_id):
    if not user_id:
        return None
    try:
        from services.creator_profile_scraper import CreatorProfileScraper
        return CreatorProfileScraper(conn).get_creator_profile(user_id)
    except Exception as err:
        print(f"[Polly] scrape load skipped: {err}")
        return None


def _load_pitch_coaching(conn, creator_id, limit=5):
    """Stored fit coaching from recent PR packages, newest first."""
    if not conn or not creator_id:
        return []
    from psycopg2.extras import RealDictCursor
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute("SAVEPOINT polly_coaching")
        cursor.execute(
            """
            SELECT b.brand_name, p.ai_status, p.ai_coaching, p.ai_quick_wins
            FROM pr_packages p
            JOIN pr_brands b ON b.id = p.brand_id
            WHERE p.creator_id = %s
              AND (p.ai_coaching IS NOT NULL OR p.ai_quick_wins IS NOT NULL)
            ORDER BY p.id DESC
            LIMIT %s
            """,
            (creator_id, limit),
        )
        rows = [dict(r) for r in cursor.fetchall()]
        cursor.execute("RELEASE SAVEPOINT polly_coaching")
        return rows
    except Exception as err:
        print(f"[Polly] coaching load skipped: {err}")
        try:
            cursor.execute("ROLLBACK TO SAVEPOINT polly_coaching")
        except Exception:
            pass
        return []
    finally:
        cursor.close()


def _unlock_balance(creator_id, conn=None):
    from pr_crm_routes import get_creator_unlock_balance
    try:
        return get_creator_unlock_balance(creator_id, conn=conn) or {}
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return {}


def _persist_shipping_location(creator_id, city, country):
    """Save the ship-to city once so every later pitch (Polly or Directory) has it."""
    city = str(city or "").strip()[:80]
    country = str(country or "").strip()[:80]
    if not creator_id or not city:
        return False
    from pr_crm_routes import get_db_connection
    from psycopg2.extras import Json
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT to_jsonb(c) -> 'shipping_address' FROM creators c WHERE c.id = %s",
            (creator_id,),
        )
        row = cursor.fetchone()
        addr = row[0] if row and isinstance(row[0], dict) else {}
        addr = dict(addr)
        addr["city"] = city
        if country:
            addr["country"] = country
        cursor.execute(
            "UPDATE creators SET shipping_address = %s WHERE id = %s",
            (Json(addr), creator_id),
        )
        conn.commit()
        return True
    except Exception as err:
        print(f"[Polly] shipping location save skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        conn.close()


def _record_polly_draft(creator_id, brand_id, brand_name, credit_used=False):
    from pr_crm_routes import get_db_connection
    from services.polly_alerts import record_draft
    conn = get_db_connection()
    try:
        record_draft(conn, creator_id, brand_id, brand_name or "", credit_used=credit_used)
    except Exception as err:
        print(f"[Polly] draft record skipped: {err}")
    finally:
        conn.close()


def _cron_authorized():
    from services.admin_auth import cron_request_ok
    return cron_request_ok()


def _log_polly_event(creator_id, event, meta=None):
    """Analytics only — never on the reply's critical path."""
    if not creator_id:
        return

    def _write():
        try:
            from pr_crm_routes import get_db_connection
            from services.polly_usage import log_usage
            conn = get_db_connection()
            try:
                log_usage(conn, creator_id, event, meta=meta or {})
            finally:
                conn.close()
        except Exception as err:
            print(f"[Polly] usage log skipped: {err}")

    threading.Thread(target=_write, daemon=True).start()


def _pipeline_proof(tracker):
    """(distinct brands that opened the kit, pitches sent) from recent tracker events."""
    events = (tracker or {}).get("recent_timeline") or []
    viewed = {
        e.get("brand_id") or e.get("brand_name")
        for e in events
        if e.get("event_type") == "portfolio_viewed"
    }
    sent = sum(1 for e in events if e.get("event_type") == "pitch_sent")
    return len({v for v in viewed if v}), sent


def _after_send_empty_starters(notes, tracker, task_chips):
    """Follow-up + week only — Pro chip already sits on the send confirmation."""
    chips = []
    follow = follow_brand_from_tracker(tracker, notes)
    if follow and follow.get("name"):
        chips.append({
            "id": "draft_followup",
            "label": f"Draft {follow['name']} follow-up",
            "action": "generate_pitch",
            "brand_id": follow.get("id"),
            "brand_name": follow["name"],
            "is_followup": True,
        })
    has_pro = any((c or {}).get("action") == "unlock_pro" for c in (task_chips or []))
    if not has_pro:
        chips.extend(paywall_unlock_chips(follow))
    chips.append({
        "id": "week_plan",
        "label": "What should I do this week?",
        "action": "coach_week",
    })
    return chips[:3]


def _copy_session():
    return {key: session.get(key) for key in list(session.keys())}


_VAGUE_SCRAPE_NICHES = frozenset({"lifestyle", "home"})


def _match_scrape(scrape, notes, creator=None):
    """Scrape with the niches to match on: stated in chat, else a concrete scrape niche, else signup picks."""
    overlay = dict(scrape or {})
    stated = stated_niches(notes)
    scraped = str(overlay.get("primary_niche") or "other").strip().lower()
    if not stated and (is_weak_niche(scraped) or scraped in _VAGUE_SCRAPE_NICHES):
        stated = onboarding_niches(creator)
        if stated:
            overlay["secondary_niches"] = []
    if stated:
        overlay["primary_niche"] = stated[0]
        secondary = overlay.get("secondary_niches") or []
        if isinstance(secondary, str):
            secondary = [secondary]
        overlay["secondary_niches"] = list(dict.fromkeys(list(stated) + [s for s in secondary if s]))
    if notes.get("location"):
        overlay["location"] = notes.get("location")
    return overlay


def _hydrate_brand_cards(brands):
    """Fill logo/category/description when the client sent id/name/slug only."""
    rows = [dict(b) for b in (brands or []) if isinstance(b, dict)]
    meta = set()
    all_ids = []
    for brand in rows:
        try:
            all_ids.append(int(brand.get("id") or brand.get("brand_id") or 0))
        except (TypeError, ValueError):
            pass
    if any(all_ids):
        from pr_crm_routes import get_db_connection
        from services.hot_brands import meta_brand_ids
        _mc = get_db_connection()
        try:
            meta = meta_brand_ids(_mc, all_ids)
        finally:
            _mc.close()
    need = []
    for brand in rows:
        if brand.get("logo") or brand.get("logo_url"):
            continue
        try:
            bid = int(brand.get("id") or brand.get("brand_id") or 0)
        except (TypeError, ValueError):
            bid = 0
        if bid:
            need.append(bid)
    found = {}
    if need:
        from pr_crm_routes import get_db_connection
        from psycopg2.extras import RealDictCursor
        conn = get_db_connection()
        try:
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute(
                """
                SELECT id, slug, brand_name AS name, logo_url AS logo, description, category,
                       website, application_form_url
                FROM pr_brands
                WHERE id = ANY(%s)
                """,
                (list(dict.fromkeys(need)),),
            )
            found = {int(row["id"]): dict(row) for row in cursor.fetchall() if row.get("id")}
        except Exception as err:
            print(f"[Polly] brand hydrate skipped: {err}")
            found = {}
        finally:
            conn.close()
    out = []
    for brand in rows:
        try:
            bid = int(brand.get("id") or brand.get("brand_id") or 0)
        except (TypeError, ValueError):
            bid = 0
        extra = found.get(bid) or {}
        merged = dict(extra)
        merged.update({k: v for k, v in brand.items() if v not in (None, "")})
        if not (merged.get("logo") or merged.get("logo_url")):
            merged["logo"] = extra.get("logo")
            merged["logo_url"] = extra.get("logo") or extra.get("logo_url")
        if bid in meta:
            merged["meta_ads"] = True
        card = sanitize_brand_card(merged, source=brand.get("source") or "matched")
        if card:
            out.append(card)
    return out


def _pipeline_pitched_ids(creator_id):
    if not creator_id:
        return []
    from pr_crm_routes import get_db_connection
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT brand_id FROM creator_pipeline
            WHERE creator_id = %s
              AND brand_id IS NOT NULL
              AND (pitched_at IS NOT NULL OR send_confirmed IS TRUE)
            """,
            (creator_id,),
        )
        return [row[0] for row in cursor.fetchall() if row and row[0]]
    except Exception as err:
        print(f"[Polly] pipeline pitched skip: {err}")
        return []
    finally:
        conn.close()


def _coach_say(intent, profile_context, notes, scrape, kit=None, coach_moves=None):
    if intent == "explain_newcollab":
        return explain_newcollab()
    if intent == "coach_portfolio":
        return persona_portfolio_review(profile_context, kit)
    if intent == "coach_profile":
        return persona_profile_audit(
            profile_context, kit=kit, scrape=scrape, notes=notes, coaching=coach_moves,
        )
    if intent == "ask_brand":
        return persona_ask_brand()
    if intent == "coach_rates":
        followers = None
        try:
            followers = int((scrape or {}).get("follower_count") or 0) or None
        except (TypeError, ValueError):
            followers = None
        return persona_rate_card(followers)
    if intent == "coach_week":
        return persona_week_plan(profile_context, notes, coaching=coach_moves)
    return None



def _invoke_generate_pr_package(brand_id, slug=None, city="", country=""):
    from flask import session as flask_session
    from pr_crm_routes import generate_pr_package

    try:
        brand_id = int(brand_id) if brand_id not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        brand_id = None
    saved = _copy_session()
    headers = {}
    for key in ("Authorization", "Cookie", "X-CSRF-Token"):
        val = request.headers.get(key)
        if val:
            headers[key] = val
    payload = {
        "is_for_you_match": True,
        "source": "polly",
    }
    if brand_id is not None:
        payload["brand_id"] = brand_id
    if slug:
        payload["slug"] = slug
    if city:
        payload["city"] = city
    if country:
        payload["country"] = country
    with current_app.test_request_context(
        "/api/pr-crm/generate-pr-package",
        method="POST",
        json=payload,
        headers=headers,
    ):
        flask_session.update(saved)
        resp = generate_pr_package()
    status, data = unpack_view_result(resp)
    print(
        f"[Polly] generate-pr-package status={status} "
        f"success={data.get('success')} error={data.get('error')} paywall={data.get('paywall')}"
    )
    return status, data


def _invoke_generate_pr_packages(jobs, city="", country=""):
    """Several packages at once ({brand_id: (status, data)}). Credits stay safe: each
    call takes the creator row lock in attempt_unlock."""
    from concurrent.futures import ThreadPoolExecutor
    from flask import copy_current_request_context

    def task(job):
        @copy_current_request_context
        def run():
            return _invoke_generate_pr_package(job["id"], job.get("slug"), city=city, country=country)
        return run

    out = {}
    with ThreadPoolExecutor(max_workers=max(1, min(3, len(jobs)))) as pool:
        futures = {job["id"]: pool.submit(task(job)) for job in jobs}
    for brand_id, future in futures.items():
        try:
            out[brand_id] = future.result()
        except Exception as err:
            print(f"[Polly] batch package failed brand={brand_id}: {err}")
    return out


def _manual_pitch(creator_id, brand_name, city="", country=""):
    """Gifted-PR template for a brand outside the directory. No credit, no package row."""
    from psycopg2.extras import RealDictCursor
    from pr_crm_routes import _irresistible_pr_package_pitches, get_db_connection

    conn = get_db_connection()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            """
            SELECT c.*, u.first_name, u.last_name, u.email, u.country
            FROM creators c
            JOIN users u ON c.user_id = u.id
            WHERE c.id = %s
            """,
            (creator_id,),
        )
        creator = cursor.fetchone()
        if not creator:
            return None
        pitch, _slots = _irresistible_pr_package_pitches(
            {"name": brand_name}, dict(creator), city=city, country=country, cursor=cursor,
        )
        conn.rollback()
        return pitch
    except Exception as err:
        print(f"[Polly] manual pitch failed: {err}")
        conn.rollback()
        return None
    finally:
        conn.close()


def _invoke_generate_followup(brand_id, slug=None):
    from flask import session as flask_session
    from pr_crm_routes import generate_pitch as generate_pitch_view

    try:
        brand_id = int(brand_id) if brand_id not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        brand_id = None
    saved = _copy_session()
    headers = {}
    for key in ("Authorization", "Cookie", "X-CSRF-Token"):
        val = request.headers.get(key)
        if val:
            headers[key] = val
    payload = {
        "is_followup": True,
        "source": "polly",
    }
    if brand_id is not None:
        payload["brand_id"] = brand_id
    if slug:
        payload["slug"] = slug
    with current_app.test_request_context(
        "/api/pr-crm/generate-pitch",
        method="POST",
        json=payload,
        headers=headers,
    ):
        flask_session.update(saved)
        resp = generate_pitch_view()
    status, data = unpack_view_result(resp)
    print(
        f"[Polly] generate-followup status={status} "
        f"success={data.get('success')} error={data.get('error')} paywall={data.get('paywall')}"
    )
    return status, data


def _lookup_published_brand(conn, brand_id=None, brand_name=None):
    import re as _re
    from psycopg2.extras import RealDictCursor
    if not conn:
        return None
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    if brand_id not in (None, "", 0, "0"):
        try:
            bid = int(brand_id)
        except (TypeError, ValueError):
            bid = None
        if bid is not None:
            cursor.execute(
                """
                SELECT id, slug, brand_name AS name, logo_url AS logo, description, category, website,
                       application_form_url
                FROM pr_brands
                WHERE id = %s
                  AND slug IS NOT NULL
                  AND COALESCE(status, 'published') = 'published'
                """,
                (bid,),
            )
            row = cursor.fetchone()
            if row:
                return dict(row)
    name = (brand_name or "").strip()
    names = brand_lookup_names(name) if name else []
    if name and name not in names:
        names.insert(0, name)
    for candidate in names:
        if len(candidate) < 2:
            continue
        if is_casual_ack(candidate) or not candidate_looks_like_brand_name(candidate):
            continue
        slug = _re.sub(r"[^a-z0-9]+", "-", candidate.lower()).strip("-")
        compact = _re.sub(r"[^a-z0-9]+", "", candidate.lower())
        like = candidate if allow_fuzzy_brand_lookup(candidate) else None
        cursor.execute(
            """
            SELECT id, slug, brand_name AS name, logo_url AS logo, description, category, website,
                   application_form_url
            FROM pr_brands
            WHERE slug IS NOT NULL
              AND COALESCE(status, 'published') = 'published'
              AND (
                    LOWER(brand_name) = LOWER(%s)
                 OR LOWER(REPLACE(brand_name, '&', 'and')) = LOWER(%s)
                 OR LOWER(slug) = LOWER(%s)
                 OR LOWER(slug) = %s
                 OR regexp_replace(LOWER(brand_name), '[^a-z0-9]', '', 'g') = %s
                 OR (%s IS NOT NULL AND brand_name ILIKE %s)
              )
            ORDER BY
              CASE
                WHEN LOWER(brand_name) = LOWER(%s) THEN 0
                WHEN LOWER(slug) = %s THEN 1
                ELSE 2
              END,
              id
            LIMIT 1
            """,
            (
                candidate, candidate, candidate, slug, compact,
                like, f"%{candidate}%" if like else None,
                candidate, slug,
            ),
        )
        row = cursor.fetchone()
        if row:
            return dict(row)
    return None


_PRODUCT_HINTS = {
    "dell": ["computer", "laptop", "pc", "electronics", "monitor", "keyboard", "tech"],
    "hp": ["computer", "laptop", "printer", "electronics"],
    "lenovo": ["computer", "laptop", "pc", "electronics"],
    "asus": ["computer", "laptop", "electronics"],
    "apple": ["iphone", "mac", "electronics", "tech"],
    "samsung": ["phone", "electronics", "tv"],
    "logitech": ["keyboard", "mouse", "electronics", "tech"],
    "elgato": ["streaming", "capture", "electronics", "tech"],
}
_CROSS_FAMILY_SKIP = re.compile(
    r"\b(fitness|workout|strava|fitbit|skincare|beauty|makeup|fashion|food|coffee|wellness)\b",
    re.I,
)
_COMPUTERISH = re.compile(
    r"\b(dell|hp|lenovo|asus|acer|laptop|computer|\bpc\b|electronics|monitor|keyboard)\b",
    re.I,
)


def _product_tokens(query_name: str) -> list:
    if (
        leftover_is_prompt(query_name)
        or is_casual_ack(query_name)
        or not candidate_looks_like_brand_name(query_name or "")
    ):
        return []
    asked = asked_brand_query(query_name)
    toks = []
    for t in re.split(r"[^a-z0-9]+", (asked or "").lower()):
        if not t or t in {
            "fin", "find", "the", "and", "for", "thanks", "thank", "you",
            "more", "how", "get", "got", "can", "our", "your", "this", "that",
            "with", "from", "replies", "reply", "help", "please", "just",
            "not", "brand", "brands", "draft", "follow", "followup",
        }:
            continue
        if len(t) < 3:
            continue
        if len(t) < 4 and t not in _PRODUCT_HINTS:
            continue
        toks.append(t)
    extra = []
    for tok in toks:
        extra.extend(_PRODUCT_HINTS.get(tok, []))
    return list(dict.fromkeys(toks + extra))


def _fetch_brands_by_tokens(tokens, limit=60, exclude_ids=None):
    """Directory brands whose name, blurb, hero product or category contains one of the tokens (search only:
    the order the creator sees comes from Thanos in _lookup_similar_brands)."""
    toks = [str(t).lower().strip() for t in (tokens or []) if t and len(str(t)) >= 3]
    if not toks:
        return []
    skip = []
    for item in exclude_ids or []:
        try:
            skip.append(int(item))
        except (TypeError, ValueError):
            continue
    from pr_crm_routes import get_db_connection
    from psycopg2.extras import RealDictCursor
    conn = get_db_connection()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        likes = [f"%{t}%" for t in toks]
        clauses = " OR ".join(
            ["brand_name ILIKE %s OR COALESCE(description,'') ILIKE %s OR COALESCE(hero_product,'') ILIKE %s OR LOWER(COALESCE(category,'')) LIKE %s"]
            * len(toks)
        )
        params = []
        for like, tok in zip(likes, toks):
            params.extend([like, like, like, f"%{tok}%"])
        exclude_sql = ""
        if skip:
            exclude_sql = " AND NOT (id = ANY(%s))"
            params.append(skip)
        params.append(limit)
        cursor.execute(
            f"""
            SELECT id, slug, brand_name AS name, logo_url AS logo, description, category,
                   website, application_form_url, hero_product, target_audience
            FROM pr_brands
            WHERE slug IS NOT NULL
              AND COALESCE(status, 'published') = 'published'
              AND ({clauses})
              {exclude_sql}
            LIMIT %s
            """,
            params,
        )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as err:
        print(f"[Polly] token pool skipped: {err}")
        return []
    finally:
        conn.close()


def _thanos_order(creator_id, ids):
    """Thanos cards for these brands, best first. Brands Thanos would never show this creator are left out."""
    if not creator_id or not ids:
        return []
    from pr_crm_routes import get_db_connection
    from services.thanos import score_brands
    conn = get_db_connection()
    try:
        return score_brands(conn, int(creator_id), list(ids), surface="search").brands
    except Exception as err:
        print(f"[Polly] similar brands order skipped: {err}")
        return []
    finally:
        conn.close()


def _lookup_similar_brands(query_name, scrape=None, notes=None, creator=None, creator_id=None, exclude_ids=None, limit=3):
    """Same-product directory brands for an asked name that is not in the DB. Which brands match the name is
    search (tokens); which of them the creator sees first is Thanos."""
    if (
        leftover_is_prompt(query_name)
        or is_casual_ack(query_name)
        or not candidate_looks_like_brand_name(query_name or "")
    ):
        return []
    notes = notes or {}
    skip = list(exclude_ids or []) + list((notes or {}).get("pitched_brand_ids") or [])
    tokens = _product_tokens(query_name)
    if not tokens:
        return []
    pooled = _fetch_brands_by_tokens(tokens, limit=max(60, limit * 20), exclude_ids=skip)
    computerish = bool(_COMPUTERISH.search(query_name or "") or any(t in {"dell", "laptop", "computer"} for t in tokens))
    matched = {}
    for row in pooled:
        card = sanitize_brand_card(row, source="matched")
        if not card or card["id"] in matched:
            continue
        blob = " ".join([
            str(card.get("name") or ""),
            str(card.get("category") or ""),
            str(card.get("description") or ""),
            str(row.get("hero_product") or ""),
        ]).lower()
        if computerish and _CROSS_FAMILY_SKIP.search(blob):
            continue
        if not any(tok in blob for tok in tokens):
            continue
        matched[card["id"]] = card
    cid = creator_id or (creator or {}).get("id")
    out = []
    for scored in _thanos_order(cid, list(matched)):
        card = matched.get(int(scored["id"]))
        if card:
            out.append({**card, "match_score": scored.get("match_score"), "fit_tier": scored.get("fit_tier"),
                        "reply_band": scored.get("reply_band"), "reply_reason": scored.get("reply_reason")})
        if len(out) >= limit:
            break
    return out


def _deliver_credits_out_offer(conn, creator_id, first, balance, tracker, want_message=False):
    """Once a month, post the out-of-free-pitches card (upsell + waiting room) when a free creator has used all 3
    credits and at least one pitch went out. Runs on open, and right after the last free pitch is sent or the
    first out-of-credits ask (``tracker`` None there: the waiting room's own counts are used). Returns True, or the
    posted message with ``want_message``; False/None when nothing was posted."""
    nothing = None if want_message else False
    try:
        thread = load_thread(conn, creator_id)
        notes = dict(thread.get("notes") or {})
        month = month_key()
        if not credits_out_offer_due(notes, balance, month):
            return nothing
        room = _waiting_room(conn, creator_id, first, balance)
        if tracker is not None:
            views_n, sent_n = _pipeline_proof(tracker)
        else:
            mom = (room or {}).get("momentum") or {}
            views_n, sent_n = int(mom.get("opened") or 0), int(mom.get("sent") or 0)
        if not sent_n:
            # Credits went on pitches that aren't sent yet: let the creator send them first. The send summary
            # carries its own offer; this one waits for a later open.
            return nothing
        trial = False
        try:
            from services.quota_trial_test import checkout_trial_eligible as trial_eligible
            trial = trial_eligible(conn.cursor(), creator_id)
        except Exception as err:
            print(f"[Polly] trial check skipped: {err}")
            conn.rollback()
        message = credits_out_offer_message(
            first, balance, tracker, notes, kit_views=views_n, sent=sent_n, trial=trial,
            waiting=matched_waiting(thread),
        )
        message["kind"] = "upsell"
        # The card carries the offer; the chat line just marks the moment.
        message["content"] = (f"{first}, your" if first else "Your") + " free pitches are out. Here's how to keep going."
        message["upsell"] = _upsell_payload(conn, creator_id, balance, trial, sent_n, views_n)
        message["waiting_room"] = room
        message["id"] = f"credits-out-{month}"
        notes["credits_out_offer_month"] = month
        messages = list(thread.get("messages") or [])
        messages.append(json_safe(message))
        save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=notes)
        _log_polly_event(creator_id, "paywall_shown", {"moment": "credits_out", "trial": trial})
        return json_safe(message) if want_message else True
    except Exception as err:
        print(f"[Polly] credits-out offer skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return nothing


def _credits_out_followon(conn, creator_id, creator=None, first=None):
    """The out-of-free-pitches card to show right now, in the same response, or None. Used after the last free
    pitch is sent and after an ask the free plan can't cover, so the creator doesn't have to reload to see it."""
    try:
        from services.polly import out_of_free_unlocks
        balance = _unlock_balance(creator_id, conn=conn)
        if not out_of_free_unlocks(balance):
            return None
        if first is None and creator:
            first = creator_first_name(creator, None)
        return _deliver_credits_out_offer(conn, creator_id, first, balance, None, want_message=True)
    except Exception as err:
        print(f"[Polly] credits-out follow-on skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return None


def _quota_email(creator_id, why):
    """Send the "free pitches are out" email if the creator just used their 3rd (it checks the quota, skips Pro and
    sends once a month). Fired when a pitch goes out (Gmail send, Open email / Copy) or when they try a 4th brand."""
    try:
        from lifecycle_email_engine import trigger_quota_hit
        ok, msg = trigger_quota_hit(creator_id)
        if ok:
            print(f"[Polly] quota email sent ({why}) to creator {creator_id}")
    except Exception as err:
        print(f"[Polly] quota email ({why}) skipped: {err}")


def _waiting_room(conn, creator_id, first, balance):
    """The out-of-free-pitches view (services.waiting_room); None if it can't be built."""
    try:
        from services.polly import reset_label
        from services.waiting_room import build
        return build(conn, creator_id, first_name=first or "", reset=reset_label(balance))
    except Exception as err:
        print(f"[Polly] waiting room skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return None


def _upsell_payload(conn, creator_id, balance, trial, sent_n, views_n):
    """What the free creator gets by going Pro, from their own plan: the brands waiting (🔥 = Meta ads), their
    goal and days left, the hours of outreach Pro does, the trial, and how long until free pitches come back."""
    from services.polly import reset_label
    out = {"trial": bool(trial), "reset": reset_label(balance), "sent": int(sent_n or 0),
           "kit_views": int(views_n or 0), "waiting": [], "waiting_count": 0}
    try:
        from datetime import date as _date
        from services.creator_tracker import get_goal, month_bounds, planned_rows
        rows = [r for r in planned_rows(conn, creator_id) if r["planned_for"] >= _date.today()]
        out["waiting"] = [{"brand_id": int(r["brand_id"]), "brand_name": r.get("brand_name") or "Brand",
                           "logo": r.get("logo"), "offer": r.get("offer") or "gifted",
                           "meta_ads": bool(r.get("meta_ads"))} for r in rows[:4]]
        out["waiting_count"] = len(rows)
        out["hours"] = max(1, round(len(rows) * 12 / 60)) if rows else 0
        goal = get_goal(conn, creator_id)
        if goal:
            out["goal_cents"] = int(goal["amount_cents"])
        out["days_left"] = max(0, (month_bounds()[1] - datetime.now(timezone.utc)).days)
    except Exception as err:
        print(f"[Polly] upsell payload partial: {err}")
        conn.rollback()
    return out


def _stale_pitches(conn, creator_id):
    """Pitches with no reply after 7 days (last 60 days), newest first."""
    from psycopg2.extras import RealDictCursor

    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        """
        SELECT p.brand_id, b.brand_name AS name
        FROM creator_pipeline p
        JOIN pr_brands b ON b.id = p.brand_id
        WHERE p.creator_id = %s AND p.stage IN ('pitched', 'waiting')
          AND p.pitched_at < NOW() - INTERVAL '7 days'
          AND p.pitched_at > NOW() - INTERVAL '60 days'
        ORDER BY p.pitched_at DESC
        """,
        (creator_id,),
    )
    rows = [r for r in cur.fetchall() if r.get("name")]
    names = []
    for r in rows:
        if r["name"] not in names:
            names.append(r["name"])
    top = {"id": rows[0]["brand_id"], "name": rows[0]["name"]} if rows else None
    return {"names": names[:2], "count": len(names), "top": top}


def _deliver_followup_offer(conn, creator_id, first, balance):
    """Every two weeks, offer Pro follow-ups to a free creator whose pitches went quiet."""
    try:
        thread = load_thread(conn, creator_id)
        notes = dict(thread.get("notes") or {})
        stale = _stale_pitches(conn, creator_id)
        if not followup_offer_due(notes, balance, stale):
            return False
        trial = False
        try:
            from services.quota_trial_test import checkout_trial_eligible as trial_eligible
            trial = trial_eligible(conn.cursor(), creator_id)
        except Exception as err:
            print(f"[Polly] trial check skipped: {err}")
            conn.rollback()
        message = followup_offer_message(first, stale, trial=trial)
        notes["followup_offer_at"] = utc_iso_now()
        messages = list(thread.get("messages") or [])
        messages.append(message)
        save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=notes)
        _log_polly_event(creator_id, "paywall_shown", {
            "moment": "followup_offer", "trial": trial, "stale": stale.get("count"),
        })
        return True
    except Exception as err:
        print(f"[Polly] follow-up offer skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def _note_shown(conn, creator_id, key):
    """When a once-a-week/month Polly note was last posted. Kept in creator_milestones, not only thread notes:
    a Polly turn running at the same time saves the thread with its own copy of the notes and dropped the
    stamp, so the weekly report came back every time the creator switched tabs and returned."""
    try:
        from services.creator_tracker import milestone_at
        return milestone_at(conn, creator_id, key)
    except Exception:
        conn.rollback()
        return None


def _stamp_note(conn, creator_id, key, repeat=False):
    try:
        from services.creator_tracker import mark_milestone, touch_milestone
        (touch_milestone if repeat else mark_milestone)(conn, creator_id, key)
    except Exception as err:
        print(f"[Polly] note stamp skipped {key}: {err}")
        conn.rollback()


def _created_at(conn, creator_id):
    try:
        cur = conn.cursor()
        cur.execute("SELECT created_at FROM creators WHERE id = %s", (creator_id,))
        row = cur.fetchone()
        created = row[0] if row and not isinstance(row, dict) else (row or {}).get("created_at")
        if created and created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created
    except Exception:
        conn.rollback()
        return None


def _signup_week(conn, creator_id):
    """Joined this week: no weekly report yet (there is no 'last week' to report on)."""
    try:
        from services.pro_manager import week_start
        cur = conn.cursor()
        cur.execute("SELECT created_at FROM creators WHERE id = %s", (creator_id,))
        row = cur.fetchone()
        created = row[0] if row and not isinstance(row, dict) else (row or {}).get("created_at")
        if not created:
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created >= week_start()
    except Exception:
        conn.rollback()
        return False


def _deliver_manager_note(conn, creator_id, first, career, tracker, balance, queue):
    """Post the month plan (first open of the month) or a while-you-were-away brief into the thread."""
    try:
        thread = load_thread(conn, creator_id)
        notes = dict(thread.get("notes") or {})
        which = plan_open_note(notes, bool(thread.get("messages")))
        if which == "month":
            # Started this month (first-run choice): "new month: your free pitches are back" makes no sense.
            try:
                from services.creator_tracker import milestone_at
                started = milestone_at(conn, creator_id, "first_run_done")
            except Exception:
                conn.rollback()
                started = None
            if started and started.strftime("%Y-%m") == month_key():
                notes["month_plan_month"] = month_key()
                save_thread(conn, creator_id, messages=thread.get("messages") or [],
                            suggested=thread.get("suggested_brands") or [], notes=notes)
                return None
        if which == "month" and _note_shown(conn, creator_id, f"month_note:{month_key()}"):
            which = "away"
        if which == "month":
            # Joined this month: "new month: your free pitches are back" makes no sense to them.
            created = _created_at(conn, creator_id)
            if created and created.strftime("%Y-%m") == month_key():
                _stamp_note(conn, creator_id, f"month_note:{month_key()}")
                notes["month_plan_month"] = month_key()
                which = "away"
        if which == "away":
            from services.polly_manager import AWAY_BRIEF_GAP
            last_away = _note_shown(conn, creator_id, "away_brief")
            if last_away and datetime.now(timezone.utc) - last_away < AWAY_BRIEF_GAP:
                which = None
        if not which:
            return None
        is_pro = bool((balance or {}).get("is_unlimited"))
        now_iso = utc_iso_now()
        if which == "month":
            picks = [b for b in (queue or []) if isinstance(b, dict) and b.get("name")][:3]
            message = month_plan_message(
                first, career, load_last_month(conn, creator_id), is_pro,
                brands=picks, batch_chip=None if is_pro else _batch_chip(picks, balance),
            )
            notes["month_plan_month"] = month_key()
        else:
            from services.polly_activity import collect as collect_activity
            from services.polly_manager import away_activity_message

            message = away_activity_message(
                collect_activity(conn, creator_id, since=notes.get("away_brief_at"), tracker=tracker,
                                 drafts=unsent_drafts(conn, creator_id)),
                career,
            )
        notes["away_brief_at"] = now_iso
        if which == "month":
            _stamp_note(conn, creator_id, f"month_note:{month_key()}")
        _stamp_note(conn, creator_id, "away_brief", repeat=True)
        messages = list(thread.get("messages") or [])
        if message:
            messages.append(message)
        save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=notes)
        if not message:
            return None
        _log_polly_event(creator_id, "manager_note", {"kind": which, "stage": career.get("stage")})
        return which
    except Exception as err:
        print(f"[Polly] manager note skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return None


def _deliver_monday_board(conn, creator_id, first, kit, balance):
    """First open of each week: Polly's Brand Hotlist (services.weekly_hotlist), fresh brands in the creator's
    niche worth pitching now. It replaced "Your weekly report", which posted "no pitches went out" to creators
    who had done nothing. Once a week (milestone stamp), never in the signup week, never with fewer than 3 brands.
    """
    from services.pro_manager import board_due, week_key
    from services.weekly_hotlist import hotlist_message
    board_key = f"board:{week_key()}"
    if _note_shown(conn, creator_id, board_key):
        return False
    if _signup_week(conn, creator_id):
        _stamp_note(conn, creator_id, board_key)
        return False
    try:
        thread = load_thread(conn, creator_id)
        notes = dict(thread.get("notes") or {})
        if not board_due(notes):
            return False
        is_pro = bool((balance or {}).get("is_unlimited"))
        message = hotlist_message(conn, creator_id, first, is_pro=is_pro)
        notes["board_week"] = week_key()
        _stamp_note(conn, creator_id, board_key)
        messages = list(thread.get("messages") or [])
        if message:
            notes["away_brief_at"] = utc_iso_now()
            messages.append(json_safe(message))
        save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=notes)
        if not message:
            return False
        _log_polly_event(creator_id, "manager_note", {"kind": "hotlist", "brands": len(message["hotlist"]["brands"])})
        return True
    except Exception as err:
        print(f"[Polly] weekly hotlist skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def _hooks_reply(out):
    out = dict(out or {})
    out.pop("started", None)
    out.pop("matches", None)
    return out


@polly_bp.route("/hooks", methods=["POST"])
def creator_hooks_start():
    """Hooks that work in my niche: opening lines, formats and brands from creators the creator's size."""
    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        from routes.brand_scan import _redis
        from services import brand_insights as bi
        from services import creator_hooks as ch
        from services.creator_stats import pitch_stats

        creator = dict(creator or {})
        thread = load_thread(conn, creator_id)
        notes = dict(thread.get("notes") or {})
        niche = ch.creator_niche(creator)
        if not niche:
            return jsonify({"success": False, "error": "Add your niche in Pitch facts first, then I can scan it."}), 400
        pro = bool(_unlock_balance(creator_id, conn=conn).get("is_unlimited"))
        allow = ch.allowance(conn, creator_id, pro)
        if not allow["allowed"]:
            _log_polly_event(creator_id, "paywall_shown", {"moment": "creator_hooks"})
            return jsonify({"success": True, "gated": True, "message": ch.gate_message(allow), "allowance": allow})
        scrape = _load_scrape(conn, creator.get("user_id") or session.get("user_id")) or {}
        try:
            followers = int((pitch_stats(conn, creator_id, creator.get("user_id"), scrape, notes)["snap"] or {})
                            .get("followers") or 0)
        except Exception as err:
            conn.rollback()
            print(f"[Polly] hooks size lookup skipped: {err}")
            followers = 0
        band = bi.size_band(followers)
        # Retired chip: answers from stored videos only, never a new Apify run.
        out = bi.start(conn, "creator_hooks", niche, question=bi.creator_question(niche, band), band=band,
                       redis_client=_redis(), can_start=False)
        if out.get("status") not in ("ready", "empty", "searching") or not out.get("scan_id"):
            return jsonify({"success": False, "error": "TikTok search is busy right now. Try again in a few minutes."}), 503
        ch.record(conn, creator_id, out["scan_id"], niche, band, pro=pro)
        label = bi.niche_label(niche)
        messages = list(thread.get("messages") or []) + [
            {"role": "user", "content": ch.CHIP["label"].split(" ", 1)[1]},
            {"role": "assistant", "kind": "hooks", "content": f"Here's what's working for {label} creators with "
                                                              f"{band} followers right now.",
             "hooks": {"scan_id": out["scan_id"], "niche": niche, "band": band}},
        ]
        save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=notes)
        _log_polly_event(creator_id, "creator_hooks", {"niche": niche, "band": band, "pro": pro})
        return jsonify({"success": True, "scan": _hooks_reply(out), "allowance": ch.allowance(conn, creator_id, pro),
                        "messages": json_safe(messages[-2:])})
    except Exception as err:
        conn.rollback()
        print(f"[Polly] hooks failed: {type(err).__name__}: {err!r}")
        return jsonify({"success": False, "error": "Could not scan your niche. Try again."}), 500
    finally:
        conn.close()


@polly_bp.route("/hooks/<int:run_id>", methods=["GET"])
def creator_hooks_poll(run_id):
    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        from routes.brand_scan import _redis
        from services import brand_insights as bi
        from services import creator_hooks as ch

        if not ch.owns(conn, creator_id, run_id):
            return jsonify({"success": False, "error": "Not found"}), 404
        scan = bi.poll(conn, run_id, "creator_hooks", redis_client=_redis())
        if scan.get("status") in ("ready", "empty"):
            ch.mark_viewed(conn, creator_id, run_id)  # seen in chat: no "ready" email needed
        return jsonify({"success": True, "scan": json_safe(_hooks_reply(scan))})
    except Exception as err:
        conn.rollback()
        print(f"[Polly] hooks poll failed: {type(err).__name__}: {err!r}")
        return jsonify({"success": False, "error": "Could not load this scan."}), 500
    finally:
        conn.close()


@polly_bp.route("/radar/<int:run_id>", methods=["GET"])
def radar_poll(run_id):
    """Gifting Radar card polls this until the TikTok search is ingested, then gets the brands."""
    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        from services import gifting_radar
        from services.polly_tools import radar_ctx
        from services.polly_turn_state import TurnState

        thread = load_thread(conn, creator_id)
        notes = thread.get("notes") or {}
        scrape = _load_scrape(conn, (creator or {}).get("user_id") or session.get("user_id")) or {}
        state = TurnState(
            creator_id=creator_id, creator=creator or {}, first="", scrape=scrape, kit={}, profile_context="",
            coach_moves=[], balance=_unlock_balance(creator_id, conn=conn), notes=notes, messages=[],
            stored_messages=[], suggested=[], tracker_ctx={}, early_fu={}, career=None, user_text="", chip={},
            conn=conn,
        )
        ctx = radar_ctx(state)
        last = notes.get("radar_last") if isinstance(notes.get("radar_last"), dict) else {}
        if last.get("run_id") == run_id:
            ctx["offset"] = int(last.get("offset") or 0)
            ctx["signal_type"] = last.get("signal_type") or "any"
        out = gifting_radar.poll(conn, run_id, ctx)
        if out.get("status") == "not_found":
            return jsonify({"success": False, "error": "not_found"}), 404
        return jsonify({"success": True, "radar": json_safe(out)})
    except Exception as err:
        print(f"[Polly] radar poll failed: {err}")
        return jsonify({"success": False, "error": "Could not load the radar"}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/radar/contact", methods=["POST"])
def radar_contact():
    """'Find contact & pitch brand': an email to pitch, or the brand's TikTok and a DM to paste."""
    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        from services.polly_content import content_stats
        from services.polly_kit import load_kit_snapshot
        from services.radar_contact import dm_text, find_contact

        data = request.get_json(silent=True) or {}
        brand = int(data.get("discovered_brand_id") or 0)
        found = find_contact(conn, brand) if brand else None
        if not found:
            return jsonify({"success": False, "error": "not_found"}), 404
        _log_polly_event(creator_id, "radar_contact_requested",
                         {"discovered_brand_id": brand, "source": found.get("source")})
        if found.get("email"):
            return jsonify({"success": True, "kind": "email", "email": found["email"], "brand_name": found["name"]})
        handle = str(found.get("tiktok_handle") or "").lstrip("@")
        if not handle:
            return jsonify({"success": True, "kind": "none", "brand_name": found["name"]})
        scrape = _load_scrape(conn, (creator or {}).get("user_id") or session.get("user_id")) or {}
        kit = load_kit_snapshot(conn, creator_id, scrape)
        stats = content_stats(scrape)
        try:
            followers = int(scrape.get("follower_count") or 0)
        except (TypeError, ValueError):
            followers = 0
        from services.polly_tools import recorded_radar_niche
        niche = str(data.get("niche") or recorded_radar_niche(creator) or "")
        dm = dm_text(found["name"], niche, first_name=(creator or {}).get("first_name") or "",
                     followers=followers, median_views=int(stats.get("median_views") or 0),
                     kit_url=kit.get("url") if kit.get("published") else "")
        return jsonify({"success": True, "kind": "dm", "brand_name": found["name"], "handle": handle,
                        "profile_url": f"https://www.tiktok.com/@{handle}", "dm": dm})
    except Exception as err:
        print(f"[Polly] radar contact failed: {err}")
        return jsonify({"success": False}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/pitch-facts", methods=["GET", "POST"])
def pitch_facts_route():
    """The creator's pitch facts (free and Pro). POST {..edits, confirm: true} saves and confirms."""
    from services import pitch_facts

    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        if request.method == "GET":
            return jsonify({"success": True, "facts": json_safe(pitch_facts.load(conn, creator_id))})
        body = request.get_json(silent=True) or {}
        patch = {k: body[k] for k in ("followers", "show_engagement", "niches", "niche_label", "offer_type",
                                      "usage_rights_months", "city", "country") if k in body}
        out = pitch_facts.save(conn, creator_id, patch, confirm=bool(body.get("confirm")))
        return jsonify({"success": True, "facts": json_safe(out)})
    except ValueError as err:
        return jsonify({"success": False, "error": str(err)}), 400
    except Exception as err:
        conn.rollback()
        print(f"[Polly] pitch facts failed: {type(err).__name__}: {err}")
        return jsonify({"success": False, "error": "Could not save your pitch facts"}), 500
    finally:
        conn.close()


@polly_bp.route("/board", methods=["GET"])
def board():
    """Live Monday board (Pro). The card in the thread refreshes from here."""
    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        balance = _unlock_balance(creator_id, conn=conn)
        if not balance.get("is_unlimited"):
            return jsonify({"success": False, "error": "pro_required", "paywall": True}), 402
        from services.pro_manager import load_board
        scrape = _load_scrape(conn, (creator or {}).get("user_id") or session.get("user_id"))
        kit = load_kit_snapshot(conn, creator_id, scrape)
        return jsonify({"success": True, "board": json_safe(load_board(conn, creator_id, kit=kit))})
    except Exception as err:
        print(f"[Polly] board failed: {err}")
        return jsonify({"success": False, "error": "Could not load your board"}), 500
    finally:
        if conn:
            conn.close()


def _chat_locked(conn, creator_id) -> bool:
    try:
        from services.verification import chat_locked
        return chat_locked(conn, creator_id)
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] chat lock check skipped: {err}")
        return False


@polly_bp.route("/bootstrap", methods=["GET"])
def bootstrap():
    timer = _StepTimer("bootstrap")
    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        timer.mark("auth")
        scrape = _load_scrape(conn, (creator or {}).get("user_id") or session.get("user_id"))
        balance = _unlock_balance(creator_id, conn=conn)
        timer.mark("profile")
        kit = load_kit_snapshot(conn, creator_id, scrape)
        profile_context = build_profile_context(scrape, creator) + "\n\n" + kit_context(kit)
        first = creator_first_name(creator, scrape)
        thread = load_thread(conn, creator_id)
        timer.mark("kit_thread")
        notes = thread.get("notes") or {}
        seeded = not notes.get("survey_seeded_at")
        if seeded:
            notes = seed_from_survey(notes, load_onboarding_survey(conn, creator_id), scrape, creator)
        notes = with_recorded_niches(heal_seeded_niche(notes, scrape, creator), creator)
        notes = assign_track(notes, scrape)
        try:
            backfill_from_notes(conn, creator_id, notes)
        except Exception as err:
            print(f"[Polly] tracker backfill skipped: {err}")
        prior = {} if seeded else (thread.get("notes") or {})
        tracker = {}
        try:
            tracker = load_creator_context(conn, creator_id)
        except Exception as err:
            print(f"[Polly] tracker context skipped: {err}")
            tracker = {}
        timer.mark("tracker")
        pain = diagnose_pain(notes, tracker, kit, scrape)
        notes = stamp_pain(notes, pain)
        if pain:
            tracker["active_pain"] = pain
        if seeded or notes.get("active_pain") != prior.get("active_pain") or notes.get("polly_track") != prior.get("polly_track") or notes.get("polly_track_provisional") != prior.get("polly_track_provisional"):
            save_thread(
                conn,
                creator_id,
                messages=thread.get("messages") or [],
                suggested=thread.get("suggested_brands") or [],
                notes=notes,
            )
        queue = drop_pitched(thread.get("suggested_brands") or [], notes)
        greeting = discovery_opener(first)
        top_name = None
        for row in queue:
            if isinstance(row, dict) and row.get("name"):
                top_name = row.get("name")
                break
        brief = morning_brief(tracker, first)
        credit_open = None
        if out_of_free_unlocks(balance):
            credit_open = empty_unlock_open(first, tracker, notes)
            greeting = credit_open["greeting"]
            brief = credit_open["brief"]
            follow = credit_open.get("follow") or {}
            if follow.get("name") and not (isinstance(notes.get("paywall_brand"), dict) and notes["paywall_brand"].get("name")):
                notes["paywall_brand"] = {
                    "id": follow.get("id"),
                    "name": follow.get("name"),
                }
                try:
                    save_thread(
                        conn,
                        creator_id,
                        messages=thread.get("messages") or [],
                        suggested=thread.get("suggested_brands") or [],
                        notes=notes,
                    )
                except Exception as err:
                    print(f"[Polly] paywall_brand stamp skipped: {err}")
        starters = (
            credit_open["starters"]
            if credit_open
            else starters_for(notes, top_brand=top_name)
        )
        # Dec 2026: no "Got a reply from X?" starter. We never ask creators whether a brand replied.
        empty_thread = not (thread.get("messages") or [])
        auto_action = None
        if empty_thread:
            applications = []
            try:
                applications = creator_applications(conn, creator_id)
            except Exception as err:
                print(f"[Polly] opener applications skipped: {err}")
            opened = state_opener(first, kit, tracker, notes, applications=applications)
            if opened:
                greeting = opened["greeting"]
                starters = opened["starters"]
                if opened.get("state") == "kit_view" and out_of_free_unlocks(balance):
                    from services.polly_persona import PRO_VALUE_LINE
                    greeting = (
                        greeting
                        + "\n\nThe follow-up's on me. If you want more brands like this one looking, "
                        + PRO_VALUE_LINE
                    )
                    starters = list(starters) + [{
                        "id": "unlock_pro",
                        "label": "Put Polly to work · Pro",
                        "action": "unlock_pro",
                    }]
                    _log_polly_event(creator_id, "paywall_shown", {"moment": "kit_view"})
                _log_polly_event(creator_id, "state_opener", {"state": opened.get("state")})
            if (not opened or opened.get("state") == "kit_not_live") and not balance.get("is_unlimited"):
                # Message one is three matched gifted brands, written from the survey. Free creators only: Pro and
                # trial creators run on Autopilot, and its setup and Polly's recap replace this opener (Nov 2026).
                # The brands come from Thanos (surface "first_matches") when the client runs this action.
                auto_action = {
                    "action": "suggest_brands",
                    "starter": "first_matches",
                    "chip_id": "first_matches",
                    "deal": "gifted",
                    "skip_discovery": True,
                    # Brands only: credits are spent when the creator taps "Write all 3 pitches", never on open.
                }
            shipping = resolve_pitch_location(creator, scrape, notes)
            # Never ask for a city: pitches use the country when known and otherwise just "product + shipping".
            if False and not auto_action and shipping.get("needs_location") and not notes.get("location_asked_at"):
                greeting = with_location_ask(greeting)
                notes["location_asked_at"] = utc_iso_now()
                notes["awaiting_location"] = True
                try:
                    save_thread(
                        conn,
                        creator_id,
                        messages=thread.get("messages") or [],
                        suggested=thread.get("suggested_brands") or [],
                        notes=notes,
                    )
                except Exception as err:
                    print(f"[Polly] location ask stamp skipped: {err}")
        timer.mark("state")
        # First run: until the creator picks how to start, Polly shows one welcome (goal, lined-up brands, two
        # choices) and nothing else: no month note, recap, offers or auto-suggested brands.
        first_run = None
        try:
            from services.creator_tracker import first_run_payload, in_first_run, planned_rows
            if in_first_run(conn, creator_id, notes):
                if not planned_rows(conn, creator_id):
                    from routes.creator_tracker import _plan
                    _plan(conn, creator_id, creator)
                first_run = first_run_payload(conn, creator_id)
        except Exception as err:
            print(f"[Polly] first run skipped creator={creator_id}: {err}")
            conn.rollback()
            first_run = None
        if first_run:
            auto_action = None
            brief = None  # the welcome is the only thing on screen
            # Polly's own earlier notes (plan message from the goal step, month note...) would sit under the
            # welcome with competing buttons. Until the creator has said anything, the welcome stands alone.
            msgs = thread.get("messages") or []
            if msgs and not any(str(m.get("role")) == "user" for m in msgs if isinstance(m, dict)):
                try:
                    save_thread(conn, creator_id, messages=[], suggested=thread.get("suggested_brands") or [],
                                notes=notes)
                    thread = load_thread(conn, creator_id)
                except Exception as err:
                    print(f"[Polly] first-run thread reset skipped: {err}")
                    conn.rollback()
        checked_in = False  # login check-ins ("got any reply from X?") retired: the weekly report covers it
        offered = False
        if not checked_in and not first_run and (
            _deliver_credits_out_offer(conn, creator_id, first, balance, tracker)
            or _deliver_followup_offer(conn, creator_id, first, balance)
        ):
            offered = True
            thread = load_thread(conn, creator_id)
            brief = None
            auto_action = None
        career = career_snapshot(conn, creator_id, notes, balance)
        boarded = False
        if not checked_in and not offered and not empty_thread and not first_run:
            boarded = _deliver_monday_board(conn, creator_id, first, kit, balance)
            if boarded:
                thread = load_thread(conn, creator_id)
                brief = None
        if not checked_in and not offered and not empty_thread and not boarded and career and not first_run:
            posted = _deliver_manager_note(conn, creator_id, first, career, tracker, balance, queue)
            if posted:
                thread = load_thread(conn, creator_id)
                brief = None
        nudge = None
        try:
            nudge = None if first_run else maybe_bootstrap_nudge(conn, creator_id)
        except Exception as err:
            print(f"[Polly] nudge peek skipped: {err}")
        try:
            early_fu = early_followup_brands(conn, creator_id)
        except Exception as err:
            print(f"[Polly] early follow-up lookup skipped: {err}")
            conn.rollback()
            early_fu = {}
        starters = with_radar_chip(drop_early_followups(starters, early_fu))
        if brief and brief.get("chips"):
            brief = dict(brief, chips=drop_early_followups(brief["chips"], early_fu))
        timer.mark("opener")
        _log_polly_event(creator_id, "open")
        try:
            from services.verification import unlock_saved_pitches
            _msgs, unlocked = unlock_saved_pitches(conn, creator_id, thread.get("messages") or [], thread.get("notes"))
            if unlocked:
                save_thread(conn, creator_id, _msgs, thread.get("suggested_brands") or [], notes=thread.get("notes"))
                thread = dict(thread, messages=_msgs)
        except Exception as err:
            print(f"[Polly] unlock saved pitches skipped: {err}")
            conn.rollback()
        return timer.finish(jsonify({
            "success": True,
            "profile": public_profile_summary(scrape, creator),
            "credits": {
                "remaining": balance.get("remaining"),
                "limit": balance.get("limit"),
                "is_unlimited": bool(balance.get("is_unlimited")),
                "used": balance.get("used"),
            },
            "greeting": greeting,
            "opener": greeting,
            "starters": starters,
            "discovery": {
                "complete": discovery_complete(notes),
                "started": discovery_started(notes),
            },
            "messages": thread.get("messages") or [],
            "suggested_brands": queue,
            "tracker": {
                "due_soon": tracker.get("due_soon") or [],
                "active_count": len(tracker.get("active_tasks") or []),
            },
            # The "Polly brief" card (Your pipeline) is retired: it repeated open tasks on every open, untied to the
            # goal. Kit views, follow-ups due and replies live on the Tracker, the daily brief email and live toasts.
            "brief": None,
            "career": career,
            "nudge": nudge,
            "auto_action": auto_action,
            "first_run": json_safe(first_run) if first_run else None,
            "chat_locked": _chat_locked(conn, creator_id),
        }), extra=f"empty={int(empty_thread)} auto={int(bool(auto_action))}")
    finally:
        if conn:
            conn.close()


@polly_bp.route("/first-run", methods=["GET"])
def first_run_get():
    """The matches home asks this (not the whole bootstrap): {first_run: payload | null}. Same welcome data and
    start_choice arm Polly's bootstrap returns; the home shows the welcome flow while it's set."""
    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        from services.creator_tracker import first_run_payload, in_first_run, planned_rows
        notes = load_thread(conn, creator_id).get("notes") or {}
        payload = None
        if in_first_run(conn, creator_id, notes):
            if not planned_rows(conn, creator_id):
                from routes.creator_tracker import _plan
                _plan(conn, creator_id, creator)
            payload = first_run_payload(conn, creator_id)
        return jsonify(json_safe({"success": True, "first_run": payload}))
    except Exception as err:
        conn.rollback()
        print(f"[Polly] first-run get failed creator={creator_id}: {err}")
        return jsonify({"success": True, "first_run": None})
    finally:
        conn.close()


@polly_bp.route("/first-run", methods=["POST"])
def first_run_done():
    """The creator picked how to start ('gmail': Polly sends, 'manual': they pitch themselves, 'dismiss')."""
    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        choice = str((request.get_json(silent=True) or {}).get("choice") or "dismiss")[:20]
        thread = load_thread(conn, creator_id)
        notes = dict(thread.get("notes") or {})
        from services.creator_tracker import mark_milestone
        mark_milestone(conn, creator_id, "first_run_done")
        notes["first_run_done"] = utc_iso_now()
        notes["first_run_choice"] = choice
        # The welcome flow showed brands matched on the niches they picked at signup: those are confirmed, so the
        # old "What do you post about?" picker never shows again after it (Dec 2026).
        from services.pitch_facts import CONFIRMED_KEY
        notes.setdefault(CONFIRMED_KEY, utc_iso_now())
        from services.verification import RETURN_DONE, is_unverified
        if not is_unverified(conn, creator_id):
            mark_milestone(conn, creator_id, RETURN_DONE)  # the welcome after verification shows once
        # The month note would otherwise post on the next open ("new month: your free pitches are back").
        notes["month_plan_month"] = month_key()
        save_thread(conn, creator_id, messages=thread.get("messages") or [],
                    suggested=thread.get("suggested_brands") or [], notes=notes)
        _log_polly_event(creator_id, "first_run_choice", {"choice": choice})
        return jsonify({"success": True})
    finally:
        conn.close()


@polly_bp.route("/paywall-brands", methods=["GET"])
def paywall_brands():
    """Matched brands still waiting, so the upgrade modal can name them."""
    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        waiting = matched_waiting(load_thread(conn, creator_id), limit=3)
        return jsonify({"success": True, **json_safe(waiting)})
    except Exception as err:
        print(f"[Polly] paywall-brands failed: {err}")
        return jsonify({"success": True, "names": [], "count": 0})
    finally:
        if conn:
            conn.close()


@polly_bp.route("/gigs/more", methods=["POST"])
def more_gigs():
    """Append the next paid-UGC page without a new Polly turn."""
    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    data = request.get_json(silent=True) or {}
    exclude = data.get("exclude_ids") or []
    try:
        scrape = _load_scrape(conn, (creator or {}).get("user_id") or session.get("user_id"))
        stored = load_thread(conn, creator_id)
        notes = dict(stored.get("notes") or {})
        history = data.get("messages") if isinstance(data.get("messages"), list) else (stored.get("messages") or [])
        from services.polly_gigs import page_polly_gigs, mark_shown_gigs
        gigs, has_more, locked = page_polly_gigs(
            creator_id,
            scrape=scrape,
            notes=notes,
            exclude_ids=exclude,
            history=history,
        )
        notes["wanted_gigs"] = True
        if gigs:
            notes["saw_gigs"] = True
            notes = mark_shown_gigs(notes, gigs)
        save_thread(
            conn,
            creator_id,
            history,
            stored.get("suggested_brands") or [],
            notes=notes,
        )
        return jsonify({
            "success": True,
            "gigs": json_safe(gigs),
            "gigs_has_more": bool(has_more),
            "gigs_locked": int(locked or 0),
        })
    except Exception as err:
        print(f"[Polly] gigs/more failed: {err}")
        return jsonify({"success": False, "error": "Could not load more offers"}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/chat", methods=["POST"])
def chat():
    timer = _StepTimer("chat")
    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    # Being verified with the preview pitch used: no model call at all; the app shows the lock card.
    from services.verification import CHAT_LOCK_MESSAGE, VERIFICATION_REQUIRED, chat_locked
    if chat_locked(conn, creator_id):
        conn.close()
        return jsonify({**VERIFICATION_REQUIRED, "chat_locked": True, "message": CHAT_LOCK_MESSAGE}), 403
    begin_polly_turn()

    data = request.get_json(silent=True) or {}
    messages = data.get("messages") or []
    suggested = data.get("suggested_brands") or []
    explicit_action = (data.get("action") or "").strip().lower() or None
    explicit_brand_id = data.get("brand_id")
    user_text = ""
    for msg in reversed(messages):
        if (msg.get("role") or "").lower() == "user" and (msg.get("content") or "").strip():
            user_text = msg.get("content").strip()
            break
    if not user_text and not explicit_action and not explicit_brand_id:
        if conn:
            conn.close()
        return jsonify({"success": False, "error": "message required"}), 400

    state = None
    try:
        scrape = _load_scrape(conn, (creator or {}).get("user_id") or session.get("user_id"))
        kit = load_kit_snapshot(conn, creator_id, scrape)
        profile_context = build_profile_context(scrape, creator) + "\n\n" + kit_context(kit)
        coaching_rows = _load_pitch_coaching(conn, creator_id)
        coaching_block = pitch_coaching_context(coaching_rows)
        if coaching_block:
            profile_context += "\n\n" + coaching_block
        balance = _unlock_balance(creator_id, conn=conn)
        first = creator_first_name(creator, scrape)
        stored = load_thread(conn, creator_id)
        notes = dict(stored.get("notes") or {})
        career = career_snapshot(conn, creator_id, notes, balance)
        career_block = career_context(career)
        if career_block:
            profile_context += "\n\n" + career_block
        try:
            early_fu = early_followup_brands(conn, creator_id)
        except Exception as err:
            print(f"[Polly] early follow-up lookup skipped: {err}")
            conn.rollback()
            early_fu = {}
        if not notes.get("survey_seeded_at"):
            notes = seed_from_survey(notes, load_onboarding_survey(conn, creator_id), scrape, creator)
        notes = with_recorded_niches(heal_seeded_niche(notes, scrape, creator), creator)
        chip_id = str(data.get("starter") or data.get("chip_id") or "").strip()
        notes = bump_setup_continues(notes, user_text, chip_id, explicit_action)
        if data.get("skip_discovery"):
            notes = skip_discovery(notes)
        chip_deal = str(data.get("deal") or "").strip().lower()
        if chip_deal in ("gifted", "paid") and not (chip_deal == "paid" and gifted_only(notes)):
            notes["deal_intent"] = chip_deal
        notes = assign_track(notes, scrape)
        tracker_ctx = {}
        try:
            tracker_ctx = load_creator_context(conn, creator_id)
        except Exception as err:
            print(f"[Polly] tracker context skipped: {err}")
            conn.rollback()
        pain = diagnose_pain(notes, tracker_ctx, kit, scrape)
        notes = stamp_pain(notes, pain)
        if pain:
            tracker_ctx["active_pain"] = pain
        chip = {
            "id": chip_id or None,
            "action": explicit_action,
            "label": user_text if (chip_id or explicit_action) else None,
            "brand_id": explicit_brand_id,
            "brand_name": data.get("brand_name"),
            "is_followup": bool(data.get("is_followup")),
            "confirm_cold": bool(data.get("confirm_cold")),
            "deal": chip_deal or None,
        } if (chip_id or explicit_action or explicit_brand_id) else {}
        state = TurnState(
            creator_id=creator_id,
            creator=creator or {},
            first=first,
            scrape=scrape or {},
            kit=kit or {},
            profile_context=profile_context,
            coach_moves=coaching_moves(coaching_rows),
            balance=balance,
            notes=notes,
            messages=messages,
            stored_messages=list(stored.get("messages") or []),
            suggested=suggested,
            tracker_ctx=tracker_ctx,
            early_fu=early_fu,
            career=career,
            user_text=user_text,
            chip=chip,
            conn=conn,
        )
        timer.mark("load")
        # The chat language, from what the creator types (buttons don't count): server lines follow it too.
        if user_text and not chip_id:
            from services.polly_lang import remember as remember_lang
            remember_lang(state.notes, user_text)
        print(
            f"[Polly] turn creator={creator_id} gemini={'on' if llm_available() else 'off'} "
            f"msg={user_text[:80]!r} action={explicit_action} chip={chip_id or '-'}"
        )

        # "Email the team" / "talk to a human": answer with how to reach the team, nothing else in this turn.
        from services.polly_support import team_reply, wants_team
        if not (chip_id or explicit_action or explicit_brand_id) and wants_team(user_text):
            state.intent = "support"
            state.final_say = team_reply(first)
            timer.mark("brain")
            return _finish_turn(state, state.final_say, "server", timer, chip_id)

        prior = _run_chip(state, explicit_action, chip_id, data)
        if state.auth_failed:
            return jsonify({"success": False, "error": "Not authenticated"}), 401
        brain = "gemini"
        if state.final_say:
            say = state.final_say
            brain = "server"
        else:
            hint = (discovery_brief(state.notes) + " " + session_context_text(state.tracker_ctx)).strip()
            try:
                say = run_turn(state, discovery_hint=hint, prior_tools=prior)
            except BrainUnavailable as err:
                print(f"[Polly] brain unavailable, fallback: {err}")
                brain = "fallback"
                say = template_reply(state) if prior else run_fallback(state)
        if state.auth_failed:
            return jsonify({"success": False, "error": "Not authenticated"}), 401
        timer.mark("brain")
        return _finish_turn(state, say, brain, timer, chip_id)
    except Exception as err:
        print(f"[Polly] chat error: {err}")
        import traceback
        traceback.print_exc()
        try:
            from services.polly_usage import log_usage
            log_usage(conn, creator_id, "chat_error", ok=False, error=str(err)[:180])
        except Exception:
            pass
        return jsonify({"success": False, "error": "Polly hit a snag. Try again."}), 500
    finally:
        live = state.conn if state is not None else conn
        for c in {id(conn): conn, id(live): live}.values():
            if c and not getattr(c, "closed", 1):
                c.close()


_CHIP_COACH_TOPICS = {
    "coach_portfolio": "kit",
    "coach_profile": "profile",
    "coach_rates": "rates",
    "coach_week": "week",
    "explain_newcollab": "how_it_works",
}


def _kit_rates(conn, creator_id):
    """(follower count, kit already has rates)."""
    cur = conn.cursor()
    cur.execute(
        "SELECT social_follower_count, rates_reel, rates_tiktok, rates_photo FROM creators WHERE id = %s",
        (creator_id,),
    )
    row = cur.fetchone()
    if not row:
        return 0, False
    has = any(v not in (None, 0) for v in row[1:])
    return int(row[0] or 0), has


def _apply_suggested_rates(state):
    from services.polly_persona import rate_band

    conn = state.db()
    followers, has = _kit_rates(conn, state.creator_id)
    try:
        followers = int((state.scrape or {}).get("follower_count") or 0) or followers
    except (TypeError, ValueError):
        pass
    if has:
        return "Your kit already has rates, so I left them as they are. Change them any time in **My Kit**."
    band = rate_band(followers)
    if not band:
        return ("I can't see your follower count yet, so I won't guess a rate. "
                "Add it in **My Kit** when you're ready, and don't go below $50 a video.")
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE creators SET rates_tiktok = %s, rates_reel = %s, rates_photo = %s
        WHERE id = %s AND COALESCE(rates_tiktok, 0) = 0 AND COALESCE(rates_reel, 0) = 0
          AND COALESCE(rates_photo, 0) = 0
        """,
        (band["video_rate"], band["video_rate"], band["photo_rate"], state.creator_id),
    )
    conn.commit()
    state.notes["rates_set_at"] = utc_iso_now()
    return (f"Done. Your kit now shows **${band['video_rate']}** per TikTok or Reel and "
            f"**${band['photo_rate']}** per photo. That's what brands see when they open it. "
            "Change them any time in **My Kit**.")


def _creator_is_pro(conn, creator_id):
    try:
        cur = conn.cursor()
        cur.execute("SELECT unlocks_tier, subscription_tier FROM creators WHERE id = %s", (creator_id,))
        row = cur.fetchone()
    except Exception:
        conn.rollback()
        return False
    if not row:
        return False
    vals = list(row.values()) if isinstance(row, dict) else list(row)
    return any(str(v or "").lower() == "pro" for v in vals)


def _saved_label(n):
    return f"{n} saved brand{'s' if n != 1 else ''}"


def _pitch_targets_call(state, prior):
    """'Pitch my saved brands': the brands they saved from the Brands feed (+ Save).

    Free pitches left: write them now as a batch (same card as the first pitches). Pro: the same, and Autopilot
    sends the rest before its own picks. No free pitches left: their saved brands as cards plus the Pro offer.
    """
    from services.brand_feed import target_brands
    from services.polly import drop_pitched

    try:
        targets = drop_pitched(target_brands(state.db(), state.creator_id), state.notes,
                               extra_ids=list(_pipeline_pitched_ids(state.creator_id) or []))
    except Exception as err:
        print(f"[Polly] saved brands load failed creator={state.creator_id}: {err}")
        targets = []
    prior.append({"tool": "load_saved_brands", "result": {"count": len(targets)}})
    if not targets:
        state.final_say = ("You haven't saved any brands yet. In **Brands**, tap **+ Save** on the ones you like "
                           "and I'll pitch them for you.")
        return None
    balance = state.balance or {}
    pro = bool(balance.get("is_unlimited"))
    try:
        left = 99 if pro else max(int(balance.get("remaining") or 0), 0)
    except (TypeError, ValueError):
        left = 0
    n = len(targets)
    if not left:
        state.brands = [{"id": t["id"], "name": t.get("name"), "slug": t.get("slug"), "category": t.get("category")}
                        for t in targets[:6]]
        state.final_say = (
            f"Here are your **{_saved_label(n)}**, ready to pitch.\n\n"
            "Your free pitches are used this month. On **Pro ($19/mo)** I pitch all of them first, from your "
            "Gmail, then keep going: up to 20 brand pitches daily.")
        state.add_chips([{"id": "unlock_pro", "action": "unlock_pro",
                          "label": f"Pitch my {_saved_label(n)} · $19/mo"}])
        return None
    ids = [int(t["id"]) for t in targets][: min(3, left)]
    state._targets_rest = max(n - len(ids), 0) if pro else 0
    return ("draft_pitch_batch", {"brand_ids": ids})


def first_batch_say(first_name, items, balance=None):
    """What Polly says over the first batch: the job is done, one tap sends it, replies come to their inbox."""
    items = items or []
    n = len(items)
    names = ", ".join(f"**{i.get('brand_name')}**" for i in items if i.get("brand_name"))
    hi = f"{first_name}, " if first_name else ""
    free = not (balance or {}).get("is_unlimited")
    lead = (f"{hi}I picked the {n} brands that best fit a creator like you and wrote "
            f"{'your ' + str(n) + ' free pitches' if free else 'a pitch for each'}: {names}.")
    if any(i.get("needs_location") for i in items):
        return lead + "\n\nTell me your city and country first, so each pitch says where to ship."
    return (lead + "\n\nSend them from your Gmail in one tap, and I follow up for you on day 4 and day 10.")


def _batch_chip(brands, balance):
    """'Write all 3 pitches' under a brand list, capped to the pitches the credits cover."""
    shown = [b.get("id") for b in (brands or [])[:3] if b.get("id")]
    ids = shown
    balance = balance or {}
    if not balance.get("is_unlimited"):
        try:
            ids = shown[:max(int(balance.get("remaining") or 0), 0)]
        except (TypeError, ValueError):
            return None
    if len(ids) < 2:
        return None
    if len(ids) < len(shown):
        label = f"Write {len(ids)} pitches"
    else:
        label = "Write both pitches" if len(ids) == 2 else f"Write all {len(ids)} pitches"
    return {"id": "pitch_all", "label": label, "action": "pitch_batch", "brand_ids": ids}


_PITCH_ALL_RE = re.compile(
    r"\b(pitch|write|draft|contact|email)\b.{0,24}\b(all|them|these|those|both|three|3)\b"
    r"|\b(all|both)\s+(3|three|of them)\b",
    re.I,
)


def _last_shown_brand_ids(messages):
    for msg in reversed(messages or []):
        if (msg or {}).get("role") != "assistant":
            continue
        ids = []
        for b in msg.get("brands") or []:
            try:
                ids.append(int((b or {}).get("id")))
            except (TypeError, ValueError):
                continue
        if ids:
            return ids
    return []


# Email one-tap outcomes whose result Polly replays when the creator lands (see checkin_one_tap).
CHECKIN_RESULT_CHIPS = ("checkin_bounced",)


def _run_chip(state, action, chip_id, data):
    """A tapped button already says which tool to run. Run it before the brain writes the reply."""
    prior = []
    brand_id = data.get("brand_id")
    brand_name = data.get("brand_name")
    if action == "checkin_result":
        # The email tap already logged the outcome (and repaired the contact). Answer with what it did.
        notes = state.notes if isinstance(state.notes, dict) else {}
        stored = notes.pop("checkin_result", None) or {}
        name = stored.get("brand_name") or brand_name or "that brand"
        said = stored.get("say") or (f"Logged: your **{name}** email bounced. I've stopped that inbox.")
        state.add_chips(stored.get("chips") or [{"id": "line_up", "label": "Next brand", "action": "suggest_brands"}])
        prior.append({"tool": "task_button", "result": {"route": "chat", "said": said}})
        action = "chat"
    if action == "task_act":
        chip_res = apply_task_chip(
            state.db(), state.creator_id, chip_id,
            task_id=data.get("task_id"), brand_id=brand_id, brand_name=brand_name,
        )
        if chip_res.get("unmark_pitched"):
            state.notes = unmark_pitched(state.notes, {
                "id": chip_res.get("brand_id"), "name": chip_res.get("brand_name"),
            })
        state.add_chips(chip_res.get("chips") or [])
        brand_id = brand_id or chip_res.get("brand_id")
        if chip_res.get("is_followup"):
            data["is_followup"] = True
        prior.append({"tool": "task_button", "result": {
            "route": chip_res.get("route"), "said": chip_res.get("say") or "",
        }})
        route = chip_res.get("route") or "chat"
        action = route if route != "task_act" else "chat"
    call = None
    typed_location = None
    if action in (None, "", "chat") and not chip_id and batch_waits_on_location(state.notes):
        typed_location = parse_location_reply(state.user_text or "")
    typed_batch = []
    typed = state.user_text or ""
    if action in (None, "", "chat") and not chip_id and "?" not in typed and _PITCH_ALL_RE.search(typed):
        typed_batch = _last_shown_brand_ids(state.messages)
    if typed_location and typed_location.get("city") and typed_location.get("country"):
        call = ("save_profile_facts", {"city": typed_location["city"], "country": typed_location["country"]})
    elif len(typed_batch) >= 2:
        call = ("draft_pitch_batch", {"brand_ids": typed_batch[:3]})
    elif action == "generate_pitch" and (brand_id or brand_name):
        call = ("draft_pitch", {
            "brand_id": brand_id, "brand_name": brand_name,
            "followup": bool(data.get("is_followup")), "confirm_cold": bool(data.get("confirm_cold")),
            "sample_posts": data.get("sample_posts") or [],
            **({"radar": data["radar"]} if isinstance(data.get("radar"), dict) else {}),
            **({"to_email": data["to_email"]} if data.get("to_email") else {}),
        })
    elif action == "gifting_radar":
        call = ("find_gifting_brands", {
            "more": chip_id == "radar_more",
            **({"signal_type": data["signal_type"]} if data.get("signal_type") else {}),
            **({"niche": data["niche"]} if data.get("niche") else {}),
        })
    elif action == "save_rates":
        state.final_say = _apply_suggested_rates(state)
        return prior
    elif action == "pitch_batch":
        call = ("draft_pitch_batch", {"brand_ids": list(data.get("brand_ids") or [])[:3],
                                      **({"replace": data["replace_brand_id"]} if data.get("replace_brand_id") else {})})
    elif action == "show_brands":
        call = ("show_brands", {"brand_ids": list(data.get("brand_ids") or [])[:6]})
    elif action == "pitch_targets":
        call = _pitch_targets_call(state, prior)
        if not call:
            return prior
    elif action == "set_niche" and data.get("niche"):
        from services.creator_niches import save_creator_niches
        import json

        from services.niche_check import mark_answered, parse_choice

        recorded = save_creator_niches(state.db(), state.creator_id, parse_choice(data.get("niche")))
        if recorded:
            state.notes["niche"] = recorded
            state.notes = mark_answered(state.notes, recorded)
            state.creator = {**(state.creator or {}), "creator_niches": recorded, "niche": json.dumps(recorded)}
            prior.append({"tool": "set_niche", "result": {"saved": recorded,
                                                          "explain": "Saved as their niches. Say so in one line."}})
        call = ("suggest_brands", {})
    elif action == "suggest_brands":
        call = ("suggest_brands", {"deal": data.get("deal")} if data.get("deal") else {})
    elif action == "suggest_gigs":
        call = ("find_paid_gigs", {"more": chip_id == "more_gigs"})
    elif chip_id == "i_sent_it":
        call = ("log_pitch_sent", {"brand_id": brand_id, "brand_name": brand_name})
    elif action in ("paid_reply", "ad_usage") and (brand_id or brand_name):
        call = ("draft_brand_reply", {
            "brand_id": brand_id, "brand_name": brand_name or "",
            "moment": "posted" if action == "ad_usage" else "interested",
        })
    elif action == "board":
        call = ("get_coaching_facts", {"topic": "week"})
    elif action in _CHIP_COACH_TOPICS:
        call = ("get_coaching_facts", {"topic": _CHIP_COACH_TOPICS[action]})
    if not call:
        return prior
    result = run_tool(state, call[0], call[1])
    prior.append({"tool": call[0], "args": call[1], "result": result})
    rest = getattr(state, "_targets_rest", 0)
    if action == "pitch_targets" and rest and (result or {}).get("ok") and state.final_say:
        state.final_say += (f"\n\nYour other **{_saved_label(rest)}** go out first with Autopilot, "
                            "before any new matches.")
    if chip_id == "first_matches":
        # The first matches are this month's plan: no 'New month' note in the month they sign up.
        from services.polly_manager import month_key
        from services.pro_manager import week_key
        state.notes["month_plan_month"] = month_key()
        state.notes["board_week"] = week_key()  # nor a 'weekly report' (nothing happened yet) in the signup week
    if chip_id == "first_matches" and state.brands and not state.final_say:
        live = any((b or {}).get("source") in ("recruiting", "open_lists") for b in state.brands)
        niche = str(_match_scrape(state.scrape, state.notes, state.creator).get("primary_niche") or "")
        if is_weak_niche(niche):
            niche = ""
        batch = _batch_chip(state.brands, state.balance)
        if batch and data.get("then_batch"):
            # First session: the creator tapped "write my pitches" on the welcome card, so Polly writes the
            # pitches for the best matches right away instead of asking for another tap.
            shown = list(state.brands)
            drafted = run_tool(state, "draft_pitch_batch", {"brand_ids": batch["brand_ids"]})
            prior.append({"tool": "draft_pitch_batch", "args": {"brand_ids": batch["brand_ids"]}, "result": drafted})
            if drafted.get("status") == "drafted":
                state.final_say = first_batch_say(state.first, state.pitch_batch, state.balance)
                return prior
            if drafted.get("status") == "needs_location_first":
                return prior
            state.brands = shown
            state.final_say = ""
        if batch:
            state.task_chips.insert(0, batch)
        say = persona_first_matches(state.first, state.notes.get("survey"), state.brands,
                                    niche=niche.strip().lower(), live=live, batch=bool(batch))
        state.final_say = say  # no city question: pitches never wait on a location
    return prior


def parse_iso(raw):
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


REPLY_MOMENT_CHIPS = ("checkin_interested", "checkin_gifted", "checkin_paid", "checkin_question")
REPLY_MOMENT_GAP = timedelta(days=3)


def _reply_moment(state, say, task_chips, chip_id):
    """Free creator logs a brand reply (yes, paid, question): after helping, one line on what Pro does and a
    direct checkout chip. At most once every 3 days, never on top of a paywall."""
    if not (state.reply_logged or chip_id in REPLY_MOMENT_CHIPS):
        return say, task_chips
    if state.paywall or (state.balance or {}).get("is_unlimited") or not say:
        return say, task_chips
    if "$19" in say or "On Pro" in say:  # the turn already sells Pro (e.g. a drafted brand reply)
        return say, task_chips
    if any((c or {}).get("action") == "unlock_pro" for c in task_chips):
        return say, task_chips
    last = parse_iso((state.notes or {}).get("reply_moment_at"))
    if last and datetime.now(timezone.utc) - last < REPLY_MOMENT_GAP:
        return say, task_chips
    from services.polly_persona import persona_reply_moment

    brand = ((state.chip or {}).get("brand_name") if isinstance(state.chip, dict) else None) \
        or getattr(state, "reply_brand", None)
    state.notes["reply_moment_at"] = utc_iso_now()
    state.paywall_moment = {"moment": "reply"}
    chip = {"id": "unlock_pro", "label": "Put outreach on autopilot · Pro", "action": "unlock_pro"}
    return f"{say}\n\n{persona_reply_moment(brand)}", list(task_chips) + [chip]


def _finish_turn(state, say, brain, timer, chip_id):
    from services.polly_discovery import remaining_fields

    notes = state.notes
    if not discovery_complete(notes) and discovery_started(notes) and not remaining_fields(notes):
        notes["discovery_completed_at"] = utc_iso_now()
    say = compose_reply(state, scrub_polly_voice(say))
    if brain in ("server", "fallback"):
        # Server-written lines are English templates: translate them when the creator chats in another language.
        from services.polly_lang import localize
        say = localize(say, (notes or {}).get("chat_lang"))
    raw_say = say
    say = strip_kit_editor_paths(say)
    kit_cta = list(state.kit_actions or [])
    if not kit_cta and (
        say != raw_say
        or re.search(r"(?i)(open your kit|publish.{0,40}kit|my kit)", say or "")
    ):
        kit_cta = kit_actions(state.kit)
    pitch = state.pitch
    if pitch:
        say = strip_embedded_pitch(say) or say
    brands = filter_brands_by_prefs(_hydrate_brand_cards(state.brands), notes) if state.brands else []
    queue = filter_brands_by_prefs(
        _hydrate_brand_cards(drop_pitched(brands or state.suggested, notes)), notes,
    )
    task_chips = drop_early_followups(list(state.task_chips), state.early_fu)
    say, task_chips = _reply_moment(state, say, task_chips, chip_id)
    # "I'll pitch brands myself" (first run): one pitch per Contact, never a "write all 3" that spends every credit.
    hand_pick = (getattr(state, "chip", None) or {}).get("id") == "show_brands"
    if brands and not hand_pick and not state.pitch_batch and not any(
            c.get("action") == "pitch_batch" for c in task_chips):
        batch = _batch_chip(brands, state.balance)
        if batch:
            task_chips.insert(0, batch)
    balance = state.balance
    intent = state.intent
    payload = {
        "success": not state.error,
        "message": say,
        "intent": intent,
        "brands": json_safe(brands),
        "gigs": json_safe(state.gigs),
        "gigs_has_more": bool(state.gigs_has_more),
        "gigs_locked": int(getattr(state, "gigs_locked", 0) or 0),
        "suggested_brands": json_safe(queue),
        "pitch": json_safe(pitch),
        "pitch_update": json_safe(state.pitch_update),
        "kit_actions": json_safe(kit_cta),
        "task_chips": json_safe(task_chips),
        "paywall": state.paywall,
        "starters": (
            _after_send_empty_starters(notes, state.tracker_ctx, state.task_chips)
            if state.after_send_empty
            else (
                empty_unlock_open(state.first, state.tracker_ctx, notes)["starters"]
                if out_of_free_unlocks(balance)
                else starters_for(notes, top_brand=(queue[0]["name"] if queue else None))
            )
        ),
        "discovery": {
            "complete": discovery_complete(notes),
            "started": discovery_started(notes),
        },
        "credits": {
            "remaining": balance.get("remaining"),
            "limit": balance.get("limit"),
            "is_unlimited": bool(balance.get("is_unlimited")),
            "used": balance.get("used"),
        },
    }
    payload["starters"] = with_radar_chip(drop_early_followups(payload["starters"], state.early_fu))
    career = state.career
    if career and state.sent_now:
        totals = dict(career.get("totals") or {})
        totals["pitched"] = int(totals.get("pitched") or 0) + 1
        totals["pitched_month"] = int(totals.get("pitched_month") or 0) + 1
        career = career_from_counts(totals, notes, pitch_cap_for(balance))
    if career:
        payload["career"] = career
    if state.paywall_payload:
        payload["paywall_payload"] = state.paywall_payload
    if state.error:
        payload["error"] = state.error
    if state.pitch_batch:
        payload["pitch_batch"] = {"items": json_safe(state.pitch_batch), "status": "draft"}
    assistant = {
        "role": "assistant",
        "content": say,
        "brands": json_safe(brands) or [],
        "gigs": json_safe(state.gigs) or [],
        "gigs_has_more": bool(state.gigs_has_more),
        "pitch": json_safe(pitch),
        "kit_actions": json_safe(kit_cta) or [],
        "task_chips": json_safe(task_chips) or [],
    }
    if state.pitch_batch:
        assistant["pitch_batch"] = payload["pitch_batch"]
    if state.board:
        payload["board"] = json_safe(state.board)
        assistant["kind"] = "board"
        assistant["board"] = payload["board"]
    if state.radar:
        payload["radar"] = json_safe(state.radar)
        assistant["radar"] = payload["radar"]
    if state.paywall_payload and state.paywall_payload.get("preview"):
        assistant["locked_pitch"] = {
            "brand_name": state.paywall_payload.get("brand_name"),
            "lines": state.paywall_payload["preview"],
            "kind": state.paywall_payload.get("kind") or "pitch",
        }
    if brands or state.gigs:
        _log_polly_event(state.creator_id, "matches_shown", {
            "brands": len(brands or []), "gigs": len(state.gigs or []), "intent": intent,
        })
    paywall_moment = funnel_paywall_moment(
        state.paywall_moment, state.paywall, task_chips, payload.get("starters"),
    )
    if paywall_moment:
        _log_polly_event(state.creator_id, "paywall_shown", paywall_moment)
        if (paywall_moment or {}).get("moment") == "pitch":
            _quota_email(state.creator_id, "paywall")  # tried a 4th brand: the clearest moment to offer Pro
    tools = ",".join(e.get("name") for e in state.tool_log) or "-"
    try:
        persist_conn = state.db()
        save_thread(persist_conn, state.creator_id, list(state.messages or []) + [assistant], queue, notes=notes)
        try:
            from services.polly import last_polly_brain, last_polly_cost
            from services.polly_usage import log_usage
            used = last_polly_brain()
            cost = last_polly_cost()
            log_usage(
                persist_conn,
                state.creator_id,
                "chat",
                intent=intent,
                llm=used.get("provider") or brain,
                ok=not state.error,
                error=state.error or None,
                meta={
                    "model": cost.get("model") or used.get("model"),
                    "usd": cost.get("usd") or 0,
                    "input_tokens": cost.get("input_tokens") or 0,
                    "output_tokens": cost.get("output_tokens") or 0,
                    "calls": cost.get("calls") or 0,
                    "source": "response_usage",
                    "brain": brain,
                    "tools": tools,
                },
            )
        except Exception:
            pass
    except Exception as persist_err:
        print(f"[Polly] persist skipped: {persist_err}")
    timer.mark("persist")
    if state.paywall or (paywall_moment or {}).get("moment") not in (None, "reply"):
        # First ask the free plan can't cover this month: the waiting room follows the answer.
        try:
            offer = _credits_out_followon(state.db(), state.creator_id, first=state.first or None)
            if offer:
                payload["offer_message"] = offer
        except Exception as err:
            print(f"[Polly] chat follow-on offer skipped: {err}")
    tag = f"intent={intent} chip={chip_id or '-'} brain={brain} tools={tools}"
    if state.paywall:
        return timer.finish(jsonify(payload), extra=tag), 402
    return timer.finish(jsonify(payload), extra=tag)


@polly_bp.route("/chat/stream", methods=["POST"])
def chat_stream():
    """Same turn as /chat, as server-sent events: intent, say deltas, then the full payload."""
    import json
    import queue

    from flask import Response, copy_current_request_context
    from services.polly import clear_stream_sink, set_stream_sink, unpack_view_result

    events = queue.Queue()

    @copy_current_request_context
    def _run():
        set_stream_sink(events.put)
        try:
            status, body = unpack_view_result(chat())
        except Exception as err:
            print(f"[Polly] stream turn failed: {err}")
            status, body = 500, {"success": False, "error": "Polly hit a snag. Try again."}
        finally:
            clear_stream_sink()
        events.put({"type": "done", "status": status, "data": json_safe(body or {})})

    threading.Thread(target=_run, daemon=True).start()

    def _generate():
        # Padding nudges proxies to flush the first bytes immediately.
        yield ":" + " " * 2048 + "\n\n"
        while True:
            try:
                event = events.get(timeout=10)
            except queue.Empty:
                yield ": ping\n\n"
                continue
            yield f"data: {json.dumps(event, default=str)}\n\n"
            if event.get("type") == "done":
                return

    return Response(
        _generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@polly_bp.route("/thread", methods=["GET", "PUT"])
def thread():
    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        if request.method == "GET":
            data = load_thread(conn, creator_id)
            return jsonify({"success": True, **json_safe(data)})
        body = request.get_json(silent=True) or {}
        saved = save_thread(
            conn,
            creator_id,
            body.get("messages") or [],
            body.get("suggested_brands") or [],
        )
        return jsonify({"success": True, **json_safe(saved)})
    except Exception as err:
        print(f"[Polly] thread error: {err}")
        return jsonify({"success": False, "error": "Could not save chat"}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/activity/live", methods=["GET"])
def activity_live():
    """In-app only: kit views and replies since the page last checked, for a live toast. No email."""
    from services.polly_activity import live_events

    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        return jsonify({"success": True, "events": live_events(conn, creator_id, request.args.get("since")),
                        "now": utc_iso_now()})
    finally:
        if conn:
            conn.close()


def _manual_send_ok(conn, creator_id, item):
    """The send gate for "Send for me": swap in a verified inbox when the stored one went bad, block dead ones.
    A creator sending by hand may still send to an unverified inbox on a live domain."""
    try:
        from services.deliverability import gate
        check = gate(conn, item.get("brand_id"), item.get("email"), creator_id=creator_id, manual=True)
    except Exception as err:
        print(f"[Polly] send gate skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return True
    if check.get("send") and check.get("email"):
        if check["email"] != (item.get("email") or "").strip().lower():
            item["email"] = check["email"]
        return True
    item["blocked_reason"] = check.get("reason")
    return False


def _gmail_send_flow(load_items, store_items, usage_event, missing_error):
    """Send server-stored pitches from the creator's Gmail (the client never supplies content or inboxes),
    then answer with the 'pitches sent' summary. load_items(notes) returns the item dicts (edited in place);
    store_items(notes, items) returns the notes to save."""
    from services.polly import pitch_has_placeholder
    from services.polly_gmail import GmailError, gmail_configured, load_account, send_email
    from services.polly_memory import save_notes
    from services.polly_persona import rate_line
    from services.polly_tracker import record_pitch_sent

    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services.verification import VERIFICATION_REQUIRED, is_unverified
    if is_unverified(conn, creator_id):
        conn.close()
        return jsonify(VERIFICATION_REQUIRED), 403
    try:
        if not gmail_configured():
            return jsonify({"success": False, "error": "gmail_unavailable"}), 503
        from services.polly_gmail import NO_INBOX
        from services.pitch_relay import SEND_VIA_NEWCOLLAB, relay_available, send_via
        from services.pitch_relay import send_email as relay_send
        account = load_account(conn, creator_id)
        # A Google account with no Gmail inbox (made with an @aol/@icloud address) can never send from Gmail, and
        # asking it to reconnect loops. It sends via Newcollab instead (replies go to their own email), as do
        # creators who chose Send without Gmail (Nov 2026: these were most of the "chat errors").
        relay_mode = False
        if not account or account.get("revoked_at"):
            no_inbox = bool(account and account.get("last_error") == NO_INBOX)
            from services.verification import skipped_review
            if relay_available() and not skipped_review(conn, creator_id) and (
                    no_inbox or send_via(conn, creator_id) == SEND_VIA_NEWCOLLAB):
                relay_mode = True
            else:
                return jsonify({"success": False, "error": "gmail_not_connected"}), 409
        account = account or {}
        notes = load_thread(conn, creator_id).get("notes") or {}
        items = load_items(notes)
        if not items:
            return jsonify({"success": False, "error": missing_error}), 404
        creator = creator or {}
        from_name = " ".join(p for p in (creator.get("first_name"), creator.get("last_name")) if p).strip()
        results, revoked = [], False
        # One daily ceiling for everything that leaves their Gmail (Autopilot uses the same one).
        try:
            from services.polly_autopilot import send_room_today
            room = send_room_today(conn, creator_id)
        except Exception as err:
            print(f"[Polly] send cap check skipped: {err}")
            conn.rollback()
            room = None
        # Free: pitches written but not sent yet cost their credit now, when they go out.
        pending_ids, charged, limit = set(), 0, 0
        if not _creator_is_pro(conn, creator_id):
            try:
                from services.unlock_quota import count_delivered_unlocks_this_month, free_limit, pending_send_ids
                qcur = conn.cursor()
                pending_ids = pending_send_ids(qcur, creator_id)
                charged = count_delivered_unlocks_this_month(qcur, creator_id)
                limit = free_limit(qcur, creator_id)
            except Exception as err:
                print(f"[Polly] pending credits check skipped: {err}")
                conn.rollback()
        for item in items:
            name = item.get("brand_name") or "the brand"
            ref = {"id": item.get("brand_id"), "name": name}
            status = "sent"
            bid_int = int(item["brand_id"]) if str(item.get("brand_id") or "").isdigit() else None
            if item.get("sent_at"):
                status = "already_sent"
            elif bid_int in pending_ids and charged >= limit:
                status = "needs_pro"
            elif not item.get("email"):
                status = "no_inbox"
            elif room is not None and room <= 0:
                status = "daily_cap"
            elif False:
                status = "needs_location"
            elif revoked:
                status = "failed"
            elif not _manual_send_ok(conn, creator_id, item):
                status = "bad_inbox"
            else:
                try:
                    from services.kit_view_tracking import track_kit_links
                    from services.polly import drop_location_placeholder
                    item["body"] = drop_location_placeholder(item.get("body") or "")
                    from services.send_quality import fix_greeting
                    item["body"] = fix_greeting(item["body"], name if name != "the brand" else "",
                                                creator.get("first_name") or "")
                    from services.kit_guard import with_kit
                    item["body"] = track_kit_links(with_kit(conn, creator_id, item.get("body") or ""), creator_id,
                                                   item.get("brand_id"))
                    if relay_mode:
                        sent_ids = relay_send(conn, creator_id, item["email"], item.get("subject") or "",
                                              item.get("body") or "", from_name=from_name)
                    else:
                        try:
                            sent_ids = send_email(conn, creator_id, item["email"], item.get("subject") or "",
                                                  item.get("body") or "", from_name=from_name)
                        except GmailError as gerr:
                            if not ("no gmail inbox" in str(gerr).lower() and relay_available()):
                                raise
                            relay_mode = True  # this one and the rest go via Newcollab
                            sent_ids = relay_send(conn, creator_id, item["email"], item.get("subject") or "",
                                                  item.get("body") or "", from_name=from_name)
                    item["sent_at"] = utc_iso_now()
                    item["thread_id"] = (sent_ids or {}).get("thread_id") or ""
                    if room is not None:
                        room -= 1
                    if bid_int in pending_ids:
                        try:
                            from services.unlock_quota import charge_pending
                            charge_pending(conn.cursor(), creator_id, [bid_int])
                            conn.commit()
                            charged += 1
                        except Exception as err:
                            print(f"[Polly] credit charge skipped: {err}")
                            conn.rollback()
                    try:
                        from services.polly_alerts import record_handoff
                        record_handoff(conn, creator_id, item.get("brand_id"), "gmail")
                    except Exception as err:
                        print(f"[Polly] batch handoff skipped: {err}")
                        conn.rollback()
                    if item.get("brand_id"):
                        try:
                            from services.polly_autopilot import track_gmail_send
                            track_gmail_send(conn, creator_id, int(item["brand_id"]), name, item["email"],
                                             item.get("subject") or "", item.get("body") or "", sent_ids)
                        except Exception as err:
                            print(f"[Polly] batch follow-up tracking skipped: {err}")
                            conn.rollback()
                    notes = mark_pitched(notes, ref)
                    try:
                        record_pitch_sent(conn, creator_id, ref, drafted=False)
                    except Exception as err:
                        print(f"[Polly] batch tracker skipped: {err}")
                        conn.rollback()
                except GmailError as err:
                    print(f"[Polly] batch send failed creator={creator_id} brand={name}: {err}")
                    revoked = bool(err.revoked)
                    status = "failed"
            result = {"brand_id": item.get("brand_id"), "brand_name": name, "status": status}
            if status == "sent":
                from services.polly_activity import gmail_thread_url
                result["sent_at"] = item.get("sent_at")
                result["to"] = item.get("email")
                if not relay_mode:
                    result["gmail_url"] = gmail_thread_url(account.get("email") or "", item.get("thread_id") or "")
                else:
                    result["via"] = "newcollab"
            results.append(result)
        notes = store_items(notes, items)
        save_notes(conn, creator_id, notes)

        sent = [r["brand_name"] for r in results if r["status"] == "sent"]
        lines = []
        if sent:
            n = len(sent)
            lines.append(f"Done: {'your ' + str(n) + ' pitches are' if n > 1 else 'your pitch is'} out. "
                         "Your part is finished, I'll take it from here.")
            if relay_mode:
                from services.pitch_relay import creator_reply_to
                reply_to = creator_reply_to(conn, creator_id)
                lines.append("Your Google account has no Gmail inbox, so I sent "
                             f"{'them' if n > 1 else 'it'} as you via Newcollab. Brands reply straight to "
                             f"{reply_to or 'your email'}.")
        if revoked:
            lines.append("Gmail stopped letting me send. Reconnect it and tap send again.")
        elif any(r["status"] == "failed" for r in results):
            lines.append("One didn't go through. Tap send again and I'll retry it.")
        bad = [r["brand_name"] for r in results if r["status"] == "bad_inbox"]
        if bad:
            lines.append(f"I held back {', '.join(bad[:3])}: their inbox doesn't exist anymore and I couldn't find a "
                         "working one, so it would only bounce from your Gmail. I'll line up another brand.")
        held = [r["brand_name"] for r in results if r["status"] == "needs_pro"]
        if held:
            lines.append(f"{', '.join(held[:3])} {'is' if len(held) == 1 else 'are'} written and waiting: your free "
                         "pitches are used this month. Pro sends them for you.")
        capped = [r["brand_name"] for r in results if r["status"] == "daily_cap"]
        if capped:
            from services.polly_autopilot import MAX_SENDS_PER_DAY
            lines.append(f"{', '.join(capped[:3])}{' and more' if len(capped) > 3 else ''} "
                         f"{'is' if len(capped) == 1 else 'are'} written and waiting: {MAX_SENDS_PER_DAY} pitches a "
                         "day from your Gmail is the limit that keeps it out of spam folders. Tap send again "
                         "tomorrow and they'll go out.")
        if any(r["status"] == "needs_location" for r in results):
            lines.append("Tell me your city and country so I can finish the rest.")
        followers, has_rates = _kit_rates(conn, creator_id)
        chips = []
        summary = None
        is_pro = _creator_is_pro(conn, creator_id)
        if sent:
            # The win moment, as a card: what went out (with proof), what Polly does next (with dates), the one
            # thing to know when a brand answers, and (free) the offer to keep going.
            from datetime import datetime as _dt, timezone as _tz
            from services.polly_autopilot import FOLLOWUP_GAPS
            now = _dt.now(_tz.utc)
            day4 = now + FOLLOWUP_GAPS[0]
            summary = {
                "from": account.get("email"),
                "sent": [{k: r.get(k) for k in ("brand_id", "brand_name", "to", "gmail_url", "sent_at")}
                         for r in results if r["status"] == "sent"],
                "followups": [day4.isoformat(), (day4 + FOLLOWUP_GAPS[1]).isoformat()],
                "rates": rate_line(followers) or None,
                "rates_saved": bool(has_rates),
            }
            # Free pitches left: the next step is pitching more, not Pro. Pro shows once the last one is sent.
            left = None
            if not is_pro:
                try:
                    left = int((_unlock_balance(creator_id) or {}).get("remaining") or 0)
                except Exception:
                    left = 0
            summary["credits_left"] = left
            summary["pro_offer"] = (not is_pro) and not left
        if sent:
            # First pitches out: the calendar shows the rest of the plan (and ticks the getting-started list).
            try:
                from services.creator_tracker import milestones
                if "calendar_seen" not in milestones(conn, creator_id):
                    chips.append({"id": "open_tracker", "label": "See my calendar", "action": "link",
                                  "href": "/creator/dashboard/tracker"})
            except Exception as err:
                print(f"[Polly] calendar chip skipped: {err}")
                conn.rollback()
        if sent and not is_pro:
            try:
                from lifecycle_email_engine import trigger_quota_hit
                trigger_quota_hit(creator_id)  # deferred from drafting; once a month, only when the quota is hit
            except Exception as err:
                print(f"[Polly] quota_hit after send skipped: {err}")
        try:
            from services.polly_usage import log_usage
            # An error is a send that broke (Gmail refused it). Held pitches (free pitches used, daily limit,
            # already sent, dead inbox) are the product working, not errors.
            statuses = {}
            for r in results:
                statuses[r["status"]] = statuses.get(r["status"], 0) + 1
            log_usage(conn, creator_id, usage_event, ok=not statuses.get("failed"),
                      error=("send_failed" if statuses.get("failed") else None),
                      meta={"sent": len(sent), "total": len(results), "statuses": statuses,
                            "via": "newcollab" if relay_mode else "gmail"})
        except Exception:
            pass
        # Last free pitch out: the waiting room shows under the send summary.
        offer = _credits_out_followon(conn, creator_id, creator) if sent and not is_pro else None
        return jsonify({
            "offer_message": json_safe(offer) if offer else None,
            "success": bool(sent) or not revoked,
            "results": results,
            "sent": len(sent),
            "gmail_email": account.get("email"),
            "needs_reconnect": revoked,
            "message": "\n\n".join(lines),
            "task_chips": chips,
            "sent_summary": summary,
        })
    except Exception as err:
        print(f"[Polly] batch send error: {err}")
        return jsonify({"success": False, "error": "Could not send. Try again."}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/pitch-batch/edit", methods=["POST"])
def pitch_batch_edit():
    """Inline edit on a written, unsent batch pitch (first-pitches review): saved server-side, so the send (and a
    Gmail connect round trip) uses the creator's words."""
    from services.polly_memory import load_thread, save_notes
    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        body = request.get_json(silent=True) or {}
        brand_id = str(body.get("brand_id") or "")
        text = str(body.get("body") or "").strip()
        subject = body.get("subject")
        if not brand_id.isdigit() or not text:
            return jsonify({"success": False, "error": "brand_id and body required"}), 400
        if len(text) > 5000 or (subject is not None and len(str(subject)) > 200):
            return jsonify({"success": False, "error": "too long"}), 400
        notes = load_thread(conn, creator_id).get("notes") or {}
        batch = notes.get("pitch_batch") if isinstance(notes.get("pitch_batch"), dict) else {}
        items = [i for i in (batch.get("items") or []) if isinstance(i, dict)]
        hit = next((i for i in items if str(i.get("brand_id")) == brand_id and not i.get("sent_at")), None)
        if not hit:
            return jsonify({"success": False, "error": "not_found"}), 404
        hit["body"] = text
        if subject is not None and str(subject).strip():
            hit["subject"] = str(subject).strip()
        notes["pitch_batch"] = {**batch, "items": items}
        save_notes(conn, creator_id, notes)
        return jsonify({"success": True})
    finally:
        conn.close()


@polly_bp.route("/pitch-batch/send", methods=["POST"])
def pitch_batch_send():
    """Send the drafted batch from the creator's Gmail."""
    def load(notes):
        batch = notes.get("pitch_batch") if isinstance(notes.get("pitch_batch"), dict) else {}
        return [i for i in (batch.get("items") or []) if isinstance(i, dict)]

    def store(notes, items):
        batch = notes.get("pitch_batch") if isinstance(notes.get("pitch_batch"), dict) else {}
        notes["pitch_batch"] = {**batch, "items": items}
        return notes

    return _gmail_send_flow(load, store, "pitch_batch_send", "no_batch")


@polly_bp.route("/pitch/send", methods=["POST"])
def pitch_single_send():
    """'Send for me' on a single pitch card: the pitch Polly stored for that brand, from the creator's Gmail."""
    body = request.get_json(silent=True) or {}
    brand_id = str(body.get("brand_id") or "")
    # The Brands flow lets the creator edit the pitch before sending: the edited text is what goes out.
    edits = {k: str(body[k])[:20000] for k in ("subject", "body") if isinstance(body.get(k), str) and body[k].strip()}

    def load(notes):
        item = ((notes.get("pitch_outbox") or {}).get(brand_id)) if brand_id else None
        return [{**item, **edits}] if isinstance(item, dict) else []

    def store(notes, items):
        outbox = dict(notes.get("pitch_outbox") or {})
        if items:
            outbox[brand_id] = items[0]
        notes["pitch_outbox"] = outbox
        return notes

    return _gmail_send_flow(load, store, "pitch_single_send", "no_pitch")


@polly_bp.route("/pitch/report-email", methods=["POST"])
def pitch_report_email():
    """'Not working?' on a pitch card: the creator flags the brand's inbox. We check it, swap in a verified
    alternative when there is one (in the directory for everyone when the old one is dead, on this pitch either way)
    and update this creator's stored pitch so Send / Open email use the new address."""
    from services.contact_repair import report_contact
    from services.polly import build_mailto

    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        body = request.get_json(silent=True) or {}
        brand_id = str(body.get("brand_id") or "")
        if not brand_id.isdigit():
            return jsonify({"success": False, "error": "brand_id required"}), 400
        reported = str(body.get("email") or "").strip().lower()[:200]
        res = report_contact(conn, int(brand_id), reported, creator_id=creator_id)
        new = res.get("email")
        mailto = None
        if new:
            thread = load_thread(conn, creator_id)
            notes = thread.get("notes") or {}
            outbox = dict(notes.get("pitch_outbox") or {})
            item = outbox.get(brand_id)
            if isinstance(item, dict) and not item.get("sent_at"):
                outbox[brand_id] = {**item, "email": new,
                                    "mailto": build_mailto(new, item.get("subject") or "", item.get("body") or "")}
                notes["pitch_outbox"] = outbox
            batch = notes.get("pitch_batch") if isinstance(notes.get("pitch_batch"), dict) else None
            if batch:
                notes["pitch_batch"] = {**batch, "items": [
                    ({**i, "email": new} if str(i.get("brand_id")) == brand_id and not i.get("sent_at") else i)
                    for i in (batch.get("items") or []) if isinstance(i, dict)]}
            messages = thread.get("messages") or []
            for msg in reversed(messages):
                p = msg.get("pitch") if isinstance(msg, dict) else None
                if isinstance(p, dict) and str(p.get("brand_id")) == brand_id and not p.get("sent_via_gmail"):
                    p["email"] = new
                    p["mailto"] = mailto = build_mailto(new, p.get("subject") or "", p.get("body") or "")
                    break
            save_thread(conn, creator_id, messages, thread.get("suggested_brands"), notes)
        return jsonify({"success": True, "outcome": res.get("outcome"), "email": new, "mailto": mailto})
    except Exception as err:
        print(f"[Polly] report email error: {err}")
        return jsonify({"success": False, "error": "Could not report. Try again."}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/waiting-room", methods=["GET"])
def waiting_room_view():
    """The "No credits left" pill: the waiting room on demand (Pro creators get {"pro": true})."""
    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        balance = _unlock_balance(creator_id, conn=conn)
        if balance.get("is_unlimited"):
            return jsonify({"success": True, "pro": True})
        trial = False
        try:
            from services.quota_trial_test import checkout_trial_eligible as trial_eligible
            trial = bool(trial_eligible(conn.cursor(), creator_id))
        except Exception:
            conn.rollback()
        room = _waiting_room(conn, creator_id, creator_first_name(creator, None), balance)
        return jsonify(json_safe({"success": True, "pro": False, "trial": trial,
                                  "remaining": balance.get("remaining"), "waiting_room": room}))
    except Exception as err:
        print(f"[Polly] waiting room error: {err}")
        return jsonify({"success": False, "error": "Could not load"}), 500
    finally:
        if conn:
            conn.close()


WAITING_ROOM_ACTIONS = {"view", "followup", "checklist", "upgrade", "close"}
WAITING_ROOM_SOURCES = {"chat", "pill"}


@polly_bp.route("/waiting-room/event", methods=["POST"])
def waiting_room_event():
    """Funnel for the out-of-free-pitches view: view, follow-up, checklist item, upgrade, close (polly_usage_events
    event 'waiting_room', meta {action, source, item, followup_due})."""
    creator_id, conn, _creator = _creator_auth()
    if conn:
        conn.close()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or "")
    if action not in WAITING_ROOM_ACTIONS:
        return jsonify({"success": False, "error": "unknown action"}), 400
    meta = {"action": action, "source": body.get("source") if body.get("source") in WAITING_ROOM_SOURCES else "chat"}
    item = str(body.get("item") or "")[:20]
    if item:
        meta["item"] = item
    if "followup_due" in body:
        meta["followup_due"] = bool(body.get("followup_due"))
    _log_polly_event(creator_id, "waiting_room", meta)
    return jsonify({"success": True})


@polly_bp.route("/timeline", methods=["GET"])
def timeline_list():
    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        status = (request.args.get("status") or "all").strip().lower()
        notes = (load_thread(conn, creator_id) or {}).get("notes") or {}
        try:
            backfill_from_notes(conn, creator_id, notes)
        except Exception as err:
            print(f"[Polly] tracker backfill skipped: {err}")
        rows = list_relationships(conn, creator_id, status=status)
        return jsonify({"success": True, "relationships": json_safe(rows)})
    except Exception as err:
        print(f"[Polly] timeline list error: {err}")
        return jsonify({"success": False, "error": "Could not load timeline"}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/timeline/<int:brand_id>", methods=["GET"])
def timeline_brand(brand_id):
    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        data = brand_timeline(conn, creator_id, brand_id)
        if not data:
            return jsonify({"success": False, "error": "Brand not found"}), 404
        return jsonify({"success": True, **json_safe(data)})
    except Exception as err:
        print(f"[Polly] timeline brand error: {err}")
        return jsonify({"success": False, "error": "Could not load timeline"}), 500
    finally:
        if conn:
            conn.close()


def _log_send_on_open(conn, creator_id, brand_id, brand_name=None):
    """Open email counts as sent: log it and schedule the day-4 follow-up, so Polly asks
    'did they reply?' later instead of 'did you send it?' now."""
    try:
        bid = int(brand_id or 0)
    except (TypeError, ValueError):
        bid = 0
    if not bid:
        return False
    stored = load_thread(conn, creator_id)
    notes = dict(stored.get("notes") or {})
    from services.polly import pitched_id_set
    if bid in pitched_id_set(notes):
        return False
    brand = {"id": bid, "name": (brand_name or "").strip() or None}
    if not brand["name"]:
        pending = notes.get("pending_pitch") if isinstance(notes.get("pending_pitch"), dict) else {}
        brand["name"] = pending.get("name") or pending.get("brand_name")
    record_pitch_sent(conn, creator_id, brand, drafted=False)
    notes = mark_pitched(notes, brand)
    save_thread(
        conn,
        creator_id,
        messages=stored.get("messages") or [],
        suggested=stored.get("suggested_brands") or [],
        notes=notes,
    )
    return True


def _drawer_gmail(conn, creator_id):
    try:
        from services.polly_autopilot import gmail_connected_at
        return bool(gmail_connected_at(conn, creator_id))
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] pitch draft gmail check skipped: {err}")
        conn.rollback()
        return False


def _brand_held(conn, creator_id, brand_id):
    """True when the brand already has this creator's credit (written or sent) before this draft."""
    from services.unlock_quota import brand_already_delivered, pending_send_ids
    try:
        cur = conn.cursor()
        return int(brand_id) in pending_send_ids(cur, creator_id) or bool(brand_already_delivered(cur, creator_id, brand_id))
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] preview hold check failed creator={creator_id}: {err}")
        conn.rollback()
        return True  # unsure: never release a credit the creator may have used


def _release_preview(conn, creator_id, brand_id, state):
    from services.unlock_quota import release_unsent
    try:
        if release_unsent(conn.cursor(), creator_id, int(brand_id)):
            conn.commit()
            pending = (state.notes or {}).get("pending_pitch") or {}
            if str(pending.get("brand_id") or pending.get("id") or "") == str(brand_id):
                state.notes.pop("pending_pitch", None)
            state.balance = _unlock_balance(creator_id, conn=conn)
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] preview release skipped creator={creator_id}: {err}")
        conn.rollback()


def _drawer_swap(conn, creator_id, state, swap_out):
    """Pitch drawer: free creator swaps one written-but-unsent pitch for this brand (once a month, like chat)."""
    from services.polly_tools import free_swap_used, record_free_swap
    from services.unlock_quota import pending_send_ids, release_unsent
    try:
        old = int(swap_out or 0)
    except (TypeError, ValueError):
        old = 0
    if not old or free_swap_used(state.notes):
        return False
    try:
        cur = conn.cursor()
        if old not in pending_send_ids(cur, creator_id) or not release_unsent(cur, creator_id, old):
            conn.rollback()
            return False
        conn.commit()
        record_free_swap(state.notes)
        return True
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] drawer swap skipped creator={creator_id}: {err}")
        conn.rollback()
        return False


def _waiting_pitches(conn, creator_id, notes):
    from services.polly_tools import free_swap_used
    from services.unlock_quota import pending_send_ids
    try:
        cur = conn.cursor()
        ids = sorted(pending_send_ids(cur, creator_id))
        brands = []
        if ids:
            cur.execute("SELECT id, brand_name FROM pr_brands WHERE id = ANY(%s)", (ids,))
            names = {int(r[0] if not isinstance(r, dict) else r["id"]): (r[1] if not isinstance(r, dict) else r["brand_name"])
                     for r in cur.fetchall()}
            brands = [{"id": i, "name": names.get(i) or "a brand"} for i in ids]
        if not brands:
            return None  # a plain paywall: nothing written and waiting
        return {"brands": brands, "can_swap": not free_swap_used(notes)}
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] waiting pitches skipped creator={creator_id}: {err}")
        conn.rollback()
        return None


def _pitch_style(pitch, notes):
    """The tone and opening this pitch was written with, plus the choices the drawer offers."""
    from services.pitch_writer import profile_from_notes, style_options
    meta = (pitch or {}).get("pitch_meta") or {}
    prof = profile_from_notes(notes)
    return {**style_options(), "tone": meta.get("tone") or prof["tone"],
            "angle": meta.get("structure") or prof.get("structure") or "idea_first"}


@polly_bp.route("/pitch/offer", methods=["POST"])
def pitch_offer():
    """Welcome preview switch: the same pitch with a gifted or a paid UGC ask (the creator's own rate). Rewrites
    only the offer line and subject with the converters Autopilot uses: no AI call, no credit, nothing saved."""
    from services.polly import apply_gifted_ask_to_pitch, apply_paid_ask_to_pitch

    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        body = request.get_json(silent=True) or {}
        offer = str(body.get("offer") or "").lower()
        pitch = {"subject": str(body.get("subject") or "")[:300], "body": str(body.get("body") or "")[:6000]}
        if offer not in ("gifted", "paid") or not pitch["body"].strip():
            return jsonify({"success": False, "error": "bad_request"}), 400
        if offer == "paid":
            scrape = _load_scrape(conn, (creator or {}).get("user_id") or session.get("user_id")) or {}
            out = apply_paid_ask_to_pitch(pitch, kit=load_kit_snapshot(conn, creator_id, scrape), scrape=scrape)
        else:
            out = dict(apply_gifted_ask_to_pitch(pitch) or {})
            # Keep the creator's own subject unless it talks money (the gifted default subject is generic).
            if pitch["subject"] and not re.search(r"(?i)\b(paid|rate|fee)\b|\$", pitch["subject"]):
                out["subject"] = pitch["subject"]
        _log_polly_event(creator_id, "welcome_offer_switch", {"offer": offer})
        return jsonify({"success": True, "offer": offer,
                        "pitch": {"subject": (out or {}).get("subject") or pitch["subject"],
                                  "body": (out or {}).get("body") or pitch["body"]}})
    finally:
        conn.close()


@polly_bp.route("/pitch/draft", methods=["POST"])
def pitch_draft():
    """Brands directory, last step: Polly writes the pitch right there instead of sending the creator to chat.
    Same draft_pitch tool as the chat (same writer, credits, cold check, paywall, swap offer), and the draft is
    stored in Polly's notes so Send / Open email / sent-check and the chat all see it."""
    from services.polly_tools import run_tool
    from services.polly_turn_state import TurnState

    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        body = request.get_json(silent=True) or {}
        try:
            brand_id = int(body.get("brand_id") or 0)
        except (TypeError, ValueError):
            brand_id = 0
        if not brand_id:
            return jsonify({"success": False, "error": "brand_id required"}), 400
        thread = load_thread(conn, creator_id)
        notes = thread.get("notes") or {}
        scrape = _load_scrape(conn, (creator or {}).get("user_id") or session.get("user_id")) or {}
        state = TurnState(
            creator_id=creator_id, creator=creator or {}, first=(creator or {}).get("first_name") or "",
            scrape=scrape, kit={}, profile_context="", coach_moves=[],
            balance=_unlock_balance(creator_id, conn=conn), notes=notes, messages=[], stored_messages=[],
            suggested=[], tracker_ctx={}, early_fu={}, career=None, user_text="",
            chip={"confirm_cold": True} if body.get("confirm_cold") else {}, conn=conn,
        )
        args = {"brand_id": brand_id, "sample_posts": body.get("sample_posts") or []}
        if body.get("confirm_cold"):
            args["confirm_cold"] = True
        # Pitch drawer "Make it yours": a tone / opening for this pitch only (same writer as Autopilot).
        for key in ("tone", "angle"):
            if isinstance(body.get(key), str) and body[key]:
                args[key] = body[key]
        # Saved pitch / rewrite cap (services/drawer_pitch_cache): reopening a brand reuses what Polly wrote,
        # a new tone / opening counts as a rewrite, at most REWRITES_PER_DAY per brand.
        from services import drawer_pitch_cache as dpc
        rewrite = dpc.is_rewrite(body)
        plain = not body.get("preview") and not body.get("swap_out") and not body.get("confirm_cold")
        if plain and rewrite and dpc.rewrites_today(notes, brand_id) >= dpc.REWRITES_PER_DAY:
            hit = dpc.cached(notes, brand_id) or {}
            _log_polly_event(creator_id, "drawer_rewrite_limit", {"brand_id": brand_id})
            return jsonify(json_safe({
                "success": True, "status": "rewrite_limit", "message": dpc.REWRITE_LIMIT_MESSAGE,
                "pitch": hit.get("pitch"), "style": hit.get("style"), "balance": state.balance,
                "gmail_connected": _drawer_gmail(conn, creator_id),
            }))
        if plain and not rewrite:
            hit = dpc.cached(notes, brand_id)
            if hit and ((state.balance or {}).get("is_unlimited") or _brand_held(conn, creator_id, brand_id)):
                from services.polly import mark_draft_pending
                from services.polly_tools import remember_outbox
                cached_pitch = hit["pitch"]
                state.notes = mark_draft_pending(state.notes, {"id": brand_id, "name": cached_pitch.get("brand_name")})
                remember_outbox(state, cached_pitch, brand_id)
                save_thread(conn, creator_id, thread.get("messages") or [], thread.get("suggested_brands") or [],
                            notes=state.notes)
                _log_polly_event(creator_id, "directory_pitch_drafted",
                                 {"brand_id": brand_id, "status": "cached", "source": body.get("source")})
                return jsonify(json_safe({
                    "success": True, "status": "drafted", "cached": True, "pitch": cached_pitch,
                    "paywall": False, "cold": False, "alternatives": [], "message": "",
                    "gmail_connected": _drawer_gmail(conn, creator_id), "balance": state.balance,
                    "style": hit.get("style") or _pitch_style(cached_pitch, notes), "swapped": None,
                    "waiting": None, "verification_locked": False,
                }))
        swapped = _drawer_swap(conn, creator_id, state, body.get("swap_out"))
        # Welcome tour: a preview only. A credit this draft took is given back right away, so the creator keeps all
        # their free pitches for brands they choose (Dec 2026: the welcome's preview held one as "written, not sent").
        preview = bool(body.get("preview"))
        held_before = _brand_held(conn, creator_id, brand_id) if preview else True
        result = run_tool(state, "draft_pitch", args)
        if preview and not held_before and result.get("status") == "drafted":
            _release_preview(conn, creator_id, brand_id, state)
        pitch = state.pitch if result.get("status") == "drafted" else None
        if pitch and not preview:
            dpc.remember(state.notes, brand_id, pitch, _pitch_style(pitch, notes))
            if rewrite:
                dpc.count_rewrite(state.notes, brand_id)
        save_thread(conn, creator_id, thread.get("messages") or [], thread.get("suggested_brands") or [],
                    notes=state.notes)
        gmail = _drawer_gmail(conn, creator_id)
        _log_polly_event(creator_id, "directory_pitch_drafted",
                         {"brand_id": brand_id, "status": result.get("status"), "source": body.get("source")})
        return jsonify(json_safe({
            "success": bool(result.get("ok")),
            "status": result.get("status") or ("failed" if not result.get("ok") else ""),
            "pitch": pitch,
            "paywall": bool(state.paywall),
            "cold": result.get("status") == "cold_brand_warning",
            "alternatives": [{"id": b.get("id"), "name": b.get("name")} for b in (state.brands or [])][:3]
            if result.get("status") == "cold_brand_warning" else [],
            "message": state.final_say or "",
            "gmail_connected": gmail,
            "balance": state.balance,
            "style": _pitch_style(pitch, notes),
            "swapped": swapped,
            # Free creator whose pitches are all written and unsent: which brands, and whether one swap is left.
            "waiting": _waiting_pitches(conn, creator_id, state.notes)
            if str(result.get("status") or "").startswith("pitches_waiting") or state.paywall else None,
            # Being verified and the one preview pitch is used: the app shows the lock, not "try again".
            "verification_locked": result.get("status") == "preview_used",
        }))
    except Exception as err:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[Polly] pitch draft failed: {type(err).__name__}: {err}")
        return jsonify({"success": False, "error": "Could not write the pitch. Try again."}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/pitch/handoff", methods=["POST"])
def pitch_handoff():
    """Open email / Copy email / Copy pitch tapped — the draft left Polly."""
    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services.verification import VERIFICATION_REQUIRED, is_unverified
    if is_unverified(conn, creator_id):
        conn.close()
        return jsonify(VERIFICATION_REQUIRED), 403
    try:
        body = request.get_json(silent=True) or {}
        method = str(body.get("method") or "").strip().lower()
        if method not in ("open_email", "copy_email", "copy_pitch"):
            return jsonify({"success": False, "error": "unknown method"}), 400
        from services.polly_alerts import record_handoff
        from services.polly_usage import log_usage
        updated = record_handoff(conn, creator_id, body.get("brand_id"), method)
        if not body.get("is_followup") and str(body.get("brand_id") or "").isdigit():
            try:
                from services.unlock_quota import charge_pending
                charge_pending(conn.cursor(), creator_id, [int(body["brand_id"])])  # taken out of Polly: it counts
                conn.commit()
            except Exception as err:
                print(f"[Polly] credit charge on hand-off skipped: {err}")
                conn.rollback()
        log_usage(conn, creator_id, "pitch_handoff", intent=method, meta={"brand_id": body.get("brand_id")})
        if not body.get("is_followup"):
            _quota_email(creator_id, "handoff")  # a pitch went out by hand: same moment as a Gmail send
        logged = False
        if method == "open_email" and not body.get("is_followup"):
            logged = _log_send_on_open(conn, creator_id, body.get("brand_id"), body.get("brand_name"))
        return jsonify({"success": True, "recorded": updated, "logged_sent": logged})
    except Exception as err:
        print(f"[Polly] handoff log failed: {err}")
        return jsonify({"success": False, "error": "could not log"}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/pitch/sent-check", methods=["POST"])
def pitch_sent_check():
    """'Did it send?' after Open email / Copy on a pitch card. Yes logs the send (Open email already did, so it's
    a confirmation) and schedules the day-4/10 follow-ups; Not yet un-logs it, so Polly keeps it as a draft and
    reminds them instead of asking a brand that never got the email whether they replied."""
    creator_id, conn, _creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        body = request.get_json(silent=True) or {}
        try:
            brand_id = int(body.get("brand_id") or 0)
        except (TypeError, ValueError):
            brand_id = 0
        if not brand_id or not isinstance(body.get("sent"), bool):
            return jsonify({"success": False, "error": "brand_id and sent are required"}), 400
        sent = body["sent"]
        from services.verification import VERIFICATION_REQUIRED, is_unverified
        if sent and is_unverified(conn, creator_id):
            return jsonify(VERIFICATION_REQUIRED), 403
        name = str(body.get("brand_name") or "").strip()[:120] or None
        from services.polly_usage import log_usage
        if sent:
            newly = _log_send_on_open(conn, creator_id, brand_id, name)
            outcome = "logged" if newly else "confirmed"
        else:
            from services.polly_tracker import apply_lifecycle_intent
            apply_lifecycle_intent(conn, creator_id, {"intent": "pitch_not_sent", "brand_id": brand_id,
                                                      "brand": name}, {"id": brand_id, "name": name})
            stored = load_thread(conn, creator_id)
            notes = unmark_pitched(dict(stored.get("notes") or {}), {"id": brand_id, "name": name})
            save_thread(conn, creator_id, messages=stored.get("messages") or [],
                        suggested=stored.get("suggested_brands") or [], notes=notes)
            outcome = "not_sent"
        log_usage(conn, creator_id, "pitch_sent_check", intent="sent" if sent else "not_sent",
                  meta={"brand_id": brand_id, "method": str(body.get("method") or "")[:20]})
        # The last free pitch just went out: the waiting room shows now, not on the next visit.
        offer = _credits_out_followon(conn, creator_id, _creator) if sent else None
        return jsonify(json_safe({"success": True, "outcome": outcome, "offer_message": offer}))
    except Exception as err:
        print(f"[Polly] sent check failed: {err}")
        return jsonify({"success": False, "error": "could not save"}), 500
    finally:
        if conn:
            conn.close()


@polly_bp.route("/cron/autopilot-fill", methods=["GET", "POST"])
def cron_autopilot_fill():
    """Every 5 minutes: write Autopilot pitches ahead for Pro creators (up to 20 a weekday each). The 15-minute
    alerts run fills too; this one adds the capacity high-volume plans need, within a time budget."""
    if not _cron_authorized():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    from pr_crm_routes import get_db_connection
    from routes.polly_autopilot import auto_fill
    from services.polly_gmail import gmail_configured
    if not gmail_configured():
        return jsonify({"success": True, "skipped": "gmail_not_configured"})
    try:
        budget = max(1, min(12, int(request.args.get("budget") or 6)))
    except (TypeError, ValueError):
        budget = 6
    conn = get_db_connection()
    try:
        result = auto_fill(conn, budget=budget, seconds=150, gigs=False)
        return jsonify({"success": True, **json_safe(result)})
    except Exception as err:
        print(f"[Polly] cron autopilot fill error: {err}")
        return jsonify({"success": False, "error": "fill run failed"}), 500
    finally:
        conn.close()


@polly_bp.route("/cron/alerts", methods=["GET", "POST"])
def cron_alerts():
    """Due nudges in-thread + by email, kit-view emails."""
    if not _cron_authorized():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    from pr_crm_routes import get_db_connection
    from services.polly_alerts import run_alerts
    dry_run = str(request.args.get("dry_run") or "").lower() in ("1", "true", "yes")
    try:
        limit = max(1, min(200, int(request.args.get("limit") or 40)))
    except (TypeError, ValueError):
        limit = 40
    test_email = (request.args.get("test_email") or "").strip()
    conn = get_db_connection()
    try:
        result = run_alerts(conn, dry_run=dry_run, limit=limit, test_email=test_email)
        # The quota catch-up (old lifecycle "quota hit" email) is retired: email_paywall_followups covers it.
        return jsonify({"success": True, "dry_run": dry_run, **json_safe(result)})
    except Exception as err:
        print(f"[Polly] cron alerts error: {err}")
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": "alerts run failed"}), 500
    finally:
        conn.close()


@polly_bp.route("/cron/brand-tags", methods=["GET", "POST"])
def cron_brand_tags():
    """Every 5 minutes: Gemini tags the next brands with every niche they genuinely fit (Thanos matching)."""
    if not _cron_authorized():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    from pr_crm_routes import get_db_connection
    from services.thanos.brand_tags import run_batch
    conn = get_db_connection()
    try:
        return jsonify({"success": True, **run_batch(conn)})
    except Exception as err:
        conn.rollback()
        print(f"[Polly] cron brand-tags error: {err}")
        return jsonify({"success": False, "error": "tagging failed"}), 500
    finally:
        conn.close()


@polly_bp.route("/cron/gifting-sweep", methods=["GET", "POST"])
def cron_gifting_sweep():
    """Hourly: scan the next niche for brands giving out boxes (each niche once a day) and refresh which
    brands are gifting-confirmed."""
    if not _cron_authorized():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    from pr_crm_routes import get_db_connection
    from services.gifting_sweep import run as run_sweep
    dry_run = str(request.args.get("dry_run") or "").lower() in ("1", "true", "yes")
    conn = get_db_connection()
    try:
        return jsonify({"success": True, "dry_run": dry_run, **json_safe(run_sweep(conn, dry_run=dry_run))})
    except Exception as err:
        conn.rollback()
        print(f"[Polly] cron gifting-sweep error: {err}")
        return jsonify({"success": False, "error": "sweep failed"}), 500
    finally:
        conn.close()


@polly_bp.route("/cron/refresh-profiles", methods=["GET", "POST"])
def cron_refresh_profiles():
    """Re-scrape a few active creators whose Instagram/TikTok data has gone stale."""
    if not _cron_authorized():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    from pr_crm_routes import get_db_connection
    from services.profile_refresh import refresh_stale_profiles
    dry_run = str(request.args.get("dry_run") or "").lower() in ("1", "true", "yes")
    try:
        limit = max(1, min(10, int(request.args.get("limit") or 4)))
    except (TypeError, ValueError):
        limit = 4
    conn = get_db_connection()
    try:
        result = refresh_stale_profiles(conn, limit=limit, dry_run=dry_run)
        return jsonify({"success": True, "dry_run": dry_run, **json_safe(result)})
    except Exception as err:
        print(f"[Polly] cron refresh-profiles error: {err}")
        return jsonify({"success": False, "error": "refresh run failed"}), 500
    finally:
        conn.close()


_CHECKIN_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>Polly</title></head>
<body style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;background:#F7F5F0;text-align:center;padding:64px 16px;">
<form method="post"><input type="hidden" name="t" value="{token}"><input type="hidden" name="src" value="{src}">
<p style="font-size:16px;color:#374151;">Saving your update for Polly&hellip;</p>
<button type="submit" style="padding:12px 18px;border-radius:999px;border:0;background:#111827;color:#fff;font-weight:600;">Continue</button>
</form><script>document.forms[0].submit();</script></body></html>"""


def _checkin_already_applied(conn, token_id):
    cur = conn.cursor()
    cur.execute(
        "SELECT 1 FROM polly_usage_events WHERE event = 'checkin_tap' AND meta->>'token' = %s LIMIT 1",
        (token_id,),
    )
    return cur.fetchone() is not None


@polly_bp.route("/checkin", methods=["GET", "POST"])
def checkin_one_tap():
    """Signed email link: record the outcome (replied, quiet, PR arrived...) without a login."""
    from html import escape
    from flask import redirect
    from pr_crm_routes import get_db_connection
    from services.checkin_links import next_polly_url, read_token
    from services.polly_alerts import frontend_url
    from services.polly_usage import log_usage

    token = (request.values.get("t") or "").strip()
    src = re.sub(r"[^a-z0-9_]", "", (request.values.get("src") or "").lower())[:24]
    info = read_token(token)
    if not info:
        return redirect(f"{frontend_url()}/creator/dashboard/for-you", code=303)
    if request.method == "GET":
        page = _CHECKIN_PAGE.format(token=escape(token, quote=True), src=escape(src, quote=True))
        return page, 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}
    cid = info["creator_id"]
    conn = get_db_connection()
    try:
        if not _checkin_already_applied(conn, info["token_id"]):
            res = apply_task_chip(conn, cid, info["chip_id"], info["task_id"], info["brand_id"],
                                  info["brand_name"])
            keep_result = info["chip_id"] in CHECKIN_RESULT_CHIPS and bool(res.get("say"))
            if res.get("unmark_pitched") or keep_result:
                thread = load_thread(conn, cid)
                notes = thread.get("notes") or {}
                if res.get("unmark_pitched"):
                    notes = unmark_pitched(notes, {"id": info["brand_id"], "name": info["brand_name"]})
                if keep_result:
                    # Polly opens on chip=checkin_result and answers with this, instead of a generic brand list.
                    notes["checkin_result"] = {
                        "chip_id": info["chip_id"], "say": res.get("say"), "chips": res.get("chips") or [],
                        "brand_id": res.get("brand_id") or info["brand_id"],
                        "brand_name": res.get("brand_name") or info["brand_name"],
                    }
                save_thread(conn, cid, thread.get("messages"), thread.get("suggested_brands"), notes)
            log_usage(conn, cid, "checkin_tap", intent=info["chip_id"], meta={
                "token": info["token_id"], "src": src, "brand_id": info["brand_id"],
                "task_id": info["task_id"]})
            print(f"[Polly] one-tap checkin creator={cid} chip={info['chip_id']} src={src}")
    except Exception as err:
        print(f"[Polly] one-tap checkin failed creator={cid}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        conn.close()
    return redirect(next_polly_url(frontend_url(), info, src), code=303)


@polly_bp.route("/cron/nudges", methods=["GET", "POST"])
def cron_nudges():
    """Retired: per-brand nudges are replaced by the daily line and the weekly report."""
    if not _cron_authorized():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    return jsonify({"success": True, "sent": 0})


@polly_bp.route("/agent", methods=["GET"])
def agent_home_route():
    """Polly's home as a brand deal agent (services.polly_agent): before activation what Polly could do, after
    activation what Polly is doing. Read-only."""
    from services.polly_agent import agent_home

    creator_id, conn, creator = _creator_auth()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        is_pro = bool((_unlock_balance(creator_id) or {}).get("is_unlimited"))
        return jsonify({"success": True, "agent": json_safe(agent_home(conn, creator_id, creator, is_pro=is_pro))})
    finally:
        if conn:
            conn.close()
